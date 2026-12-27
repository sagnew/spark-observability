#!/usr/bin/env python3
"""
Daily metric rollup for the monitoring stack.

Reads cumulative (counter) and gauge metrics out of Prometheus and appends a
compact, permanent summary to an append-only JSONL archive that outlives the
Prometheus TSDB itself.

Why this exists
---------------
Prometheus keeps ~365d of raw 15s samples and then deletes them. Anything not
rolled up before deletion is gone for good, so this runs daily rather than
monthly: a missed monthly run is a permanent 30d hole, a missed daily run is
one day.

Design notes, in order of how much they matter:

1. Counters go through increase(), never raw values. Every metric here resets
   to zero when its process restarts (a vLLM reload zeroes vllm:prompt_tokens_total).
   Storing raw counter values would make the next delta go negative and
   silently poison the series. increase() handles resets for us.

2. Windows are calendar-day aligned and derived from the previous run's end,
   not from wall-clock "now". If the box is off for four days, the next run
   emits four separate correct windows and the archive stays gap-free and
   non-overlapping. Nothing is ever double counted.

3. Each record carries its window boundaries and a coverage ratio, so a quiet
   day is distinguishable from "the exporter was down". Without this you
   cannot tell the two apart after the raw samples are deleted.

4. Records are fsynced before the state file advances. A crash between the two
   re-emits one window, so duplicate records are possible and cheap to
   collapse at read time on (metric, kind, window.end, labels). `--check`
   reports them.

Usage
-----
    rollup.py                  run any pending windows
    rollup.py --dry-run        query and print, write nothing
    rollup.py --backfill-days 30   seed the archive on first run
    rollup.py --last 20        print the last 20 records
    rollup.py --check          validate the archive, report holes + duplicates
    rollup.py --dedupe         collapse byte-identical duplicates from a replay
    rollup.py --reset-state    forget where we got to (next run re-reads 1d)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

PROM_URL = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
ARCHIVE_DIR = Path(os.environ.get("ARCHIVE_DIR", "/home/sam/monitoring-archive"))

# Must match global.scrape_interval in prometheus/prometheus.yml; used only to
# compute the coverage ratio, so a mismatch makes coverage pessimistic rather
# than wrong.
SCRAPE_INTERVAL = int(os.environ.get("SCRAPE_INTERVAL", "15"))

# Must track --storage.tsdb.retention.time. Windows ending before this horizon
# have no raw samples left to read and cannot be reconstructed.
RETENTION_SECONDS = int(os.environ.get("RETENTION_SECONDS", str(365 * 86400)))

DAY = 86400
MAX_WINDOWS_PER_RUN = 400  # runaway guard
HTTP_RETRIES = 4
HTTP_RETRY_DELAY = 15      # seconds; covers Prometheus still starting at boot

# Metrics to roll up. Every name here was verified live against this box.
#
#   kind    increase | avg | max | min
#             increase -> sum by (group)(increase(m[w]))   counters only
#             avg|max|min -> aggregate over *_over_time(m[w])  gauges
#   by      extra labels to group on, beyond job and instance
#   filter  selector applied to the metric, e.g. 'fstype="ext4"'
#
# Aggregating with `by` is what keeps the archive small and stable: it drops
# volatile labels (DCGM's hostname is the container ID and changes on every
# recreate; vllm's model_name changes when you swap models) so historical
# records keep grouping against the same keys for years.
ROLLUPS = [
    # --- host ---------------------------------------------------------------
    {"metric": "node_cpu_seconds_total", "kind": "increase",
     "by": ["mode"], "unit": "seconds", "note": "CPU time by mode"},
    {"metric": "node_disk_read_bytes_total", "kind": "increase",
     "by": ["device"], "unit": "bytes"},
    {"metric": "node_disk_written_bytes_total", "kind": "increase",
     "by": ["device"], "unit": "bytes",
     "note": "cumulative writes; the reason to keep this past TSDB retention"},
    {"metric": "node_network_receive_bytes_total", "kind": "increase",
     "by": ["device"], "unit": "bytes"},
    {"metric": "node_network_transmit_bytes_total", "kind": "increase",
     "by": ["device"], "unit": "bytes"},
    {"metric": "node_memory_MemAvailable_bytes", "kind": "min",
     "unit": "bytes", "note": "daily low-water mark"},
    {"metric": "node_filesystem_avail_bytes", "kind": "min",
     "by": ["mountpoint", "fstype"], "unit": "bytes",
     "filter": 'fstype!~"tmpfs|overlay|squashfs"'},

    # --- GPU (dcgm-exporter, GB10) -----------------------------------------
    # DCGM_FI_DEV_GPU_TEMP and DCGM_FI_DEV_FB_USED return no series on this
    # box; add them only if they appear in the exporter's csv allowlist.
    {"metric": "DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL", "kind": "increase",
     "by": ["gpu"], "unit": "joules", "note": "daily Wh = value / 3600"},
    {"metric": "DCGM_FI_DEV_GPU_UTIL_RATIO", "kind": "avg",
     "by": ["gpu"], "unit": "ratio", "note": "daily mean utilisation"},
    {"metric": "DCGM_FI_DEV_GPU_UTIL_RATIO", "kind": "max",
     "by": ["gpu"], "unit": "ratio", "note": "daily peak utilisation"},
    {"metric": "DCGM_FI_DEV_BOARD_POWER_WATTS", "kind": "avg",
     "by": ["gpu"], "unit": "watts"},
    {"metric": "DCGM_FI_DEV_BOARD_POWER_WATTS", "kind": "max",
     "by": ["gpu"], "unit": "watts"},
    {"metric": "DCGM_FI_DEV_SM_CLOCK_HERTZ", "kind": "max",
     "by": ["gpu"], "unit": "hertz", "note": "peak clock; watch for thermal throttling"},

    # --- inference (vLLM) ---------------------------------------------------
    {"metric": "vllm:prompt_tokens_total", "kind": "increase",
     "unit": "tokens"},
    {"metric": "vllm:generation_tokens_total", "kind": "increase",
     "unit": "tokens"},
    {"metric": "vllm:request_success_total", "kind": "increase",
     "by": ["finished_reason"], "unit": "requests"},
    {"metric": "vllm:num_preemptions_total", "kind": "increase",
     "unit": "preemptions", "note": "nonzero means KV cache pressure"},
    {"metric": "vllm:prefix_cache_hits_total", "kind": "increase",
     "unit": "tokens"},
    {"metric": "vllm:prefix_cache_queries_total", "kind": "increase",
     "unit": "tokens"},
    # Histogram _sum/_count rolled up separately; divide daily sums to get the
    # day's mean latency without keeping 50k raw observations.
    {"metric": "vllm:e2e_request_latency_seconds_sum", "kind": "increase",
     "unit": "seconds", "note": "divide by the _count rollup for daily mean"},
    {"metric": "vllm:e2e_request_latency_seconds_count", "kind": "increase",
     "unit": "requests"},
]


# --------------------------------------------------------------------------
# Prometheus client (stdlib only, no dependencies)
# --------------------------------------------------------------------------

class PromError(RuntimeError):
    pass


def prom_query(url: str, expr: str, at: int):
    """Instant query evaluated at time `at`. Retries briefly so a Prometheus
    that is still coming up at boot does not cost us a day."""
    qs = urllib.parse.urlencode({"query": expr, "time": at})
    last = None
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            with urllib.request.urlopen(f"{url}/api/v1/query?{qs}", timeout=60) as resp:
                payload = json.loads(resp.read())
            if payload.get("status") != "success":
                raise PromError(payload.get("error", "unknown query error"))
            return payload["data"]["result"]
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, PromError) as exc:
            last = exc
            if attempt < HTTP_RETRIES:
                print(f"  query failed ({exc}); retry {attempt}/{HTTP_RETRIES - 1} "
                      f"in {HTTP_RETRY_DELAY}s", file=sys.stderr)
                time.sleep(HTTP_RETRY_DELAY)
    raise PromError(f"Prometheus unreachable at {url}: {last}")


def selector(metric: str, flt: str | None) -> str:
    return f'{metric}{{{flt}}}' if flt else metric


def agg_expr(entry: dict, window: int) -> str:
    group = ",".join(["job", "instance"] + entry.get("by", []))
    sel = selector(entry["metric"], entry.get("filter"))
    span = f"{window}s"
    kind = entry["kind"]
    if kind == "increase":
        return f"sum by ({group}) (increase({sel}[{span}]))"
    if kind == "avg":
        return f"avg by ({group}) (avg_over_time({sel}[{span}]))"
    if kind == "max":
        return f"max by ({group}) (max_over_time({sel}[{span}]))"
    if kind == "min":
        return f"min by ({group}) (min_over_time({sel}[{span}]))"
    raise ValueError(f"unknown kind {kind!r} for {entry['metric']}")


def coverage_expr(entry: dict, window: int) -> str:
    """Highest per-(job,instance) sample count seen in the window. Compared
    against window/scrape_interval to spot a collector that was offline."""
    sel = selector(entry["metric"], entry.get("filter"))
    return f"max by (job,instance) (count_over_time({sel}[{window}s]))"


# --------------------------------------------------------------------------
# Archive layout
# --------------------------------------------------------------------------

def state_path() -> Path:
    return ARCHIVE_DIR / ".rollup-state.json"


def rollup_file(window_end: int) -> Path:
    """rollups/YYYY/MM.jsonl, bucketed by the window's end date."""
    d = datetime.fromtimestamp(window_end)
    return ARCHIVE_DIR / "rollups" / f"{d:%Y}" / f"{d:%m}.jsonl"


def load_state() -> dict | None:
    try:
        return json.loads(state_path().read_text())
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError) as exc:
        raise PromError(f"state file {state_path()} is unreadable: {exc}")


def save_state(state: dict) -> None:
    path = state_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    with open(tmp, "r+b") as fh:
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def append_records(records: list[dict]) -> Path:
    """Append then fsync. Durable *before* the state file advances."""
    target = rollup_file(records[0]["window"]["end"])
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a") as fh:
        for rec in records:
            fh.write(json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return target


# --------------------------------------------------------------------------
# Core
# --------------------------------------------------------------------------

def midnight(ts: int) -> int:
    """Local midnight starting at or before ts. Windows align to this so days
    are calendar days in the box's timezone."""
    d = datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def build_window(url: str, start: int, end: int) -> list[dict]:
    window = end - start
    expected = max(1, int(window / SCRAPE_INTERVAL))
    records: list[dict] = []
    skipped = 0

    for entry in ROLLUPS:
        result = prom_query(url, agg_expr(entry, window), end)
        cov: dict[tuple[str, str], int] = {}
        try:
            for s in prom_query(url, coverage_expr(entry, window), end):
                key = (s["metric"].get("job", ""), s["metric"].get("instance", ""))
                cov[key] = max(cov.get(key, 0), int(float(s["value"][1])))
        except PromError:
            pass  # coverage is diagnostic only; never block a rollup on it

        group_keys = ["job", "instance"] + entry.get("by", [])
        for series in result:
            labels = series["metric"]
            try:
                value = float(series["value"][1])
            except (IndexError, TypeError, ValueError):
                skipped += 1
                continue
            if not math.isfinite(value):
                # Empty or all-NaN aggregation; writing NaN would make the
                # archive unparseable for strict JSON readers.
                skipped += 1
                continue
            observed = cov.get((labels.get("job", ""), labels.get("instance", "")))
            records.append({
                "ts": datetime.fromtimestamp(end).isoformat(timespec="seconds"),
                "metric": entry["metric"],
                "kind": entry["kind"],
                "unit": entry.get("unit"),
                "labels": {k: labels[k] for k in group_keys if k in labels},
                "value": value,
                "window": {"start": start, "end": end, "seconds": window},
                "coverage": round(min(1.0, observed / expected), 4) if observed else 0.0,
                "samples": observed,
                "expected_samples": expected,
            })
        if not result:
            skipped += 1
    records.sort(key=lambda r: (r["metric"], r["kind"], sorted(r["labels"].items())))
    return records


def run(url: str, dry_run: bool, backfill_days: int) -> int:
    now = int(time.time())
    target = midnight(now)

    state = load_state()
    if state is None:
        floor = now - RETENTION_SECONDS
        last_end = max(target - backfill_days * DAY, midnight(floor))
        print(f"first run: seeding archive from {datetime.fromtimestamp(last_end):%Y-%m-%d %H:%M}")
    else:
        last_end = int(state["last_end"])
        floor = now - RETENTION_SECONDS
        if last_end < floor:
            print(f"warning: state is {datetime.fromtimestamp(last_end):%Y-%m-%d}, past the "
                  f"{RETENTION_SECONDS // 86400}d retention horizon; raw samples before "
                  f"{datetime.fromtimestamp(midnight(floor)):%Y-%m-%d} no longer exist",
                  file=sys.stderr)
            last_end = midnight(floor)

    if last_end >= target:
        print(f"up to date: everything through {datetime.fromtimestamp(last_end):%Y-%m-%d %H:%M} "
              f"is already in the archive")
        return 0

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    total_records = 0
    windows = 0
    iterations = 0

    while last_end < target and iterations < MAX_WINDOWS_PER_RUN:
        iterations += 1
        start, end = last_end, min(last_end + DAY, target)
        records = build_window(url, start, end)
        span = f"{end - start}s"
        if dry_run:
            print(f"[dry-run] {datetime.fromtimestamp(start):%Y-%m-%d %H:%M} -> "
                  f"{datetime.fromtimestamp(end):%Y-%m-%d %H:%M} ({span}): "
                  f"{len(records)} records -> {rollup_file(end)}")
            for rec in records[:8]:
                print(f"    {rec['metric']} {rec['kind']} {rec['labels']} = "
                      f"{rec['value']:.4g} {rec['unit'] or ''} (coverage {rec['coverage']})")
            if len(records) > 8:
                print(f"    ... {len(records) - 8} more")
        else:
            if records:
                dest = append_records(records).relative_to(ARCHIVE_DIR)
            else:
                dest = "nothing (no series matched)"
            state = {
                "last_end": end,
                "windows": int((state or {}).get("windows", 0)) + 1,
                "records": int((state or {}).get("records", 0)) + len(records),
                "runs": int((state or {}).get("runs", 0)) + 1,
                "updated": datetime.now().isoformat(timespec="seconds"),
                "rollup_count": len(ROLLUPS),
            }
            save_state(state)
            print(f"wrote {len(records):4d} records for {datetime.fromtimestamp(start):%Y-%m-%d} "
                  f"({span}) -> {dest}")
        total_records += len(records)
        windows += 1
        last_end = end

    if iterations >= MAX_WINDOWS_PER_RUN and last_end < target:
        print(f"stopped at the {MAX_WINDOWS_PER_RUN}-window cap; rerun to continue",
              file=sys.stderr)
        return 1

    verb = "would write" if dry_run else "wrote"
    print(f"{verb} {total_records} records across {windows} window(s) "
          f"through {datetime.fromtimestamp(last_end):%Y-%m-%d %H:%M}")
    return 0


# --------------------------------------------------------------------------
# Inspection
# --------------------------------------------------------------------------

def iter_records():
    for path in sorted((ARCHIVE_DIR / "rollups").glob("*/*.jsonl")):
        with open(path) as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    yield path, lineno, json.loads(line)
                except json.JSONDecodeError as exc:
                    yield path, lineno, {"_corrupt": str(exc), "_raw": line[:200]}


def show_last(n: int) -> int:
    files = sorted((ARCHIVE_DIR / "rollups").glob("*/*.jsonl"))
    if not files:
        print("archive is empty")
        return 1
    lines = [l for l in files[-1].read_text().splitlines() if l.strip()]
    for line in lines[-n:]:
        rec = json.loads(line)
        print(f"{rec['ts']}  {rec['metric']:<42} {rec['kind']:<9} "
              f"{rec['value']:>16.6g} {rec['unit'] or '':<8} {rec['labels']}")
    print(f"\n{len(lines)} records in {files[-1].name}")
    return 0


def check() -> int:
    """Verify the archive parses, has no duplicate windows, and has no holes."""
    if not (ARCHIVE_DIR / "rollups").exists():
        print("no archive yet")
        return 1
    total = corrupt = 0
    seen: dict[tuple, int] = {}
    starts: set[int] = set()
    metrics: dict[str, set[int]] = {}
    low_coverage: list[dict] = []

    for path, lineno, rec in iter_records():
        total += 1
        if "_corrupt" in rec:
            corrupt += 1
            print(f"CORRUPT {path}:{lineno}: {rec['_corrupt']}")
            continue
        key = (rec["metric"], rec["kind"], rec["window"]["end"],
               tuple(sorted(rec["labels"].items())))
        seen[key] = seen.get(key, 0) + 1
        starts.add(rec["window"]["start"])
        metrics.setdefault(f"{rec['metric']}/{rec['kind']}", set()).add(rec["window"]["end"])
        if rec.get("coverage", 1.0) < 0.5:
            low_coverage.append(rec)

    dupes = {k: c for k, c in seen.items() if c > 1}
    print(f"records        : {total}")
    print(f"corrupt lines  : {corrupt}")
    print(f"distinct groups: {len(metrics)}")
    print(f"duplicates     : {len(dupes)}")
    for key, count in list(dupes.items())[:10]:
        metric, kind, end, labels = key
        print(f"  x{count} {metric} {kind} @{datetime.fromtimestamp(end):%Y-%m-%d} {dict(labels)}")

    day_grid = sorted({midnight(s) for s in starts})
    if len(day_grid) > 1:
        lo, hi = day_grid[0], day_grid[-1]
        expected_days = len(range(lo, hi + DAY, DAY))
        missing = sorted(set(range(lo, hi + DAY, DAY)) - set(day_grid))
        print(f"days covered   : {len(day_grid)} of {expected_days} "
              f"({datetime.fromtimestamp(lo):%Y-%m-%d} .. {datetime.fromtimestamp(hi):%Y-%m-%d})")
        print(f"missing days   : {len(missing)}")
        for day in missing[:15]:
            print(f"  {datetime.fromtimestamp(day):%Y-%m-%d}")

    if low_coverage:
        print(f"low coverage     : {len(low_coverage)} records under 50% "
              f"(collector was down for part of that window)")
        for rec in sorted(low_coverage, key=lambda r: r["coverage"])[:10]:
            print(f"  {rec['ts']} {rec['metric']} coverage={rec['coverage']} "
                  f"samples={rec['samples']}/{rec['expected_samples']} {rec['labels']}")

    # A window shorter than a day is legitimate (catch-up split), but a
    # suspiciously long one means the box was off.
    for path, _, rec in iter_records():
        if "_corrupt" in rec:
            continue
        if rec["window"]["seconds"] > DAY:
            print(f"WIDE WINDOW {rec['ts']} {rec['metric']}: "
                  f"{rec['window']['seconds'] // 3600}h -- was the host down?")
            break
    return 1 if corrupt else 0


# --------------------------------------------------------------------------

def dedupe() -> int:
    """Collapse duplicate records left behind by a replayed window.

    Safe because a replay is byte-identical to the original (the same instant
    query over the same frozen samples). Anything that is NOT byte-identical is
    a genuine conflict -- same key, different value -- and is kept and reported
    rather than guessed away. Corrupt lines are never dropped.
    """
    files = sorted((ARCHIVE_DIR / "rollups").glob("*/*.jsonl"))
    if not files:
        print("no archive yet")
        return 1
    removed = 0
    for path in files:
        seen: dict[tuple, str] = {}
        kept: list[str] = []
        dropped = conflicts = 0
        with open(path) as fh:
            for line in fh:
                raw = line.rstrip("\n")
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    kept.append(raw)  # keep corrupt lines for --check to surface
                    continue
                key = (rec.get("metric"), rec.get("kind"),
                       rec.get("window", {}).get("end"),
                       tuple(sorted(rec.get("labels", {}).items())))
                prior = seen.get(key)
                if prior is None:
                    seen[key] = raw
                    kept.append(raw)
                elif prior == raw:
                    dropped += 1
                else:
                    conflicts += 1
                    kept.append(raw)
        if dropped:
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(kept) + "\n")
            with open(tmp, "r+b") as fh:
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            removed += dropped
            print(f"{path.name}: collapsed {dropped} duplicate record(s)")
        if conflicts:
            print(f"{path.name}: {conflicts} CONFLICTING record(s) kept -- same key, "
                  f"different value. Investigate before trusting that window.",
                  file=sys.stderr)
    # Reconcile the running tally in the state file, which would otherwise be
    # left counting records that no longer exist.
    if state_path().exists():
        state = load_state() or {}
        actual = sum(1 for p in files for line in open(p) if line.strip())
        recorded = state.get("records")
        if recorded != actual:
            state["records"] = actual
            save_state(state)
            print(f"state tally reconciled: records {recorded} -> {actual}")
    print(f"done: {removed} duplicate record(s) removed")
    return 0


# --------------------------------------------------------------------------

def main() -> int:
    global ARCHIVE_DIR
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prom-url", default=PROM_URL)
    ap.add_argument("--archive", default=str(ARCHIVE_DIR))
    ap.add_argument("--dry-run", action="store_true", help="query and print, write nothing")
    ap.add_argument("--backfill-days", type=int, default=1,
                    help="how far back to seed on the very first run (capped at retention)")
    ap.add_argument("--last", type=int, metavar="N", help="print the last N records and exit")
    ap.add_argument("--check", action="store_true", help="validate the archive and exit")
    ap.add_argument("--dedupe", action="store_true",
                    help="collapse byte-identical duplicate records and exit")
    ap.add_argument("--reset-state", action="store_true", help="forget the resume point")
    args = ap.parse_args()

    ARCHIVE_DIR = Path(args.archive)

    if args.reset_state:
        try:
            state_path().unlink()
            print(f"cleared {state_path()}")
        except FileNotFoundError:
            print("no state file")
        if not (args.last or args.check or args.dedupe):
            return 0
    if args.last:
        return show_last(args.last)
    if args.check:
        return check()
    if args.dedupe:
        return dedupe()

    try:
        return run(args.prom_url, args.dry_run, max(1, args.backfill_days))
    except PromError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
