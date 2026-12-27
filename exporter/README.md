# Metric rollup exporter

Daily, permanent summaries of cumulative metrics, written outside the Prometheus
TSDB so they survive the 365-day retention window.

## Where the data lives, and why not here

```
~/monitoring/exporter/         <- code and units, belongs with the stack
~/monitoring-archive/          <- the data, deliberately NOT here
    rollups/2026/12.jsonl         <- append-only, one JSON object per metric/day
    .rollup-state.json            <- resume point
```

The archive's entire job is to outlive the Prometheus that produces it. Putting
the only long-term copy of the data inside `~/monitoring` means the
directory you reach for when rebuilding the stack (`rm -rf`, fresh clone,
`docker compose down -v`) is also the thing that deletes your history. So code
lives with the stack, data lives beside it.

Size at current cardinality: **~59 records/day, ~20 KB/day, ~7 MB/year.** Backup
is `tar czf` of a directory that fits in an email attachment.

`prometheus-data` is a named Docker volume, not a bind mount, so the archive is
intentionally not colocated with it either — a `down -v` cannot take both.

## Install

```bash
sudo cp ~/monitoring/exporter/prometheus-metrics-rollup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now prometheus-metrics-rollup.timer
```

Verify:

```bash
systemctl list-timers prometheus-metrics-rollup.timer
sudo systemctl start prometheus-metrics-rollup.timer    # run now
journalctl -u prometheus-metrics-rollup.service -n 30
```

Fires at 00:10 local, plus 5 min after boot, with `Persistent=true` so an
activation missed while the box was off still runs.

Seed the first run by hand (the timer only ever moves forward one day at a
time from wherever the state file says you are):

```bash
python3 rollup.py --backfill-days 30    # capped at whatever Prometheus still has
```

## Operations

| Command | Does |
| --- | --- |
| `python3 rollup.py` | Run any pending windows |
| `python3 rollup.py --dry-run` | Query and print, write nothing |
| `python3 rollup.py --check` | Validate archive: corrupt lines, holes, duplicates, low coverage |
| `python3 rollup.py --dedupe` | Collapse byte-identical duplicates left by a replayed window |
| `python3 rollup.py --last 20` | Print the most recent records |
| `python3 rollup.py --reset-state` | Forget the resume point |

Querying the archive with plain shell, no tooling required:

```bash
# daily GPU energy, Wh
jq -r 'select(.metric=="DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL")
       | [.ts, (.value/3600)] | @tsv' ~/monitoring-archive/rollups/*/*.jsonl

# cumulative SSD writes, latest value
jq -r 'select(.metric=="node_disk_written_bytes_total")
       | [.ts, .labels.device, .value] | @tsv' .../rollups/*/*.jsonl | tail -1
```

Grafana can read these files too, via the internal `grafana-json-datasource` /
Infinity plugin, but the archive is meant as a durable record rather than a
dashboard source. For dashboards over a year, raise retention (already done:
365d) and query Prometheus.

## How it decides what to write

Windows are calendar-day aligned and derived from the **previous run's end**, not
from wall clock. Miss three days and the next run emits three correct,
non-overlapping 1-day windows. The exact timer fire time therefore cannot affect
the data.

- **Counters use `increase()`, never raw values.** Every counter here resets to
  zero on process restart — a vLLM reload zeroes `vllm:prompt_tokens_total` — so
  raw deltas would go negative and silently corrupt the series.
- **Aggregation is `sum by (job, instance, ...)`.** That is also what keeps the
  archive stable across years: it drops volatile labels like DCGM's `hostname`
  (a container ID that changes on every recreate) and vLLM's `model_name`
  (changes when you swap models). Grouping keys stay valid forever.
- **Each record carries `coverage` and `samples`** against
  `window_seconds / SCRAPE_INTERVAL`, so a quiet day is distinguishable from
  "the exporter was down". This is the only defence available once the raw
  samples are gone.
- **Records are fsynced before the state file advances.** A crash between the
  two re-emits one window; replays are byte-identical (verified), and `--check`
  reports the duplicates. `--dedupe` collapses them, keeping the first
  occurrence verbatim. Anything with the same key but a *different* value is a
  real conflict: it is kept and flagged, never silently collapsed.
- **Non-finite values are dropped**, so the archive stays parseable by strict
  JSON readers.
- **If Prometheus is unreachable the script exits 2 without touching state**, so
  the next run picks the same window up. Verified: 4 retries over ~45s, state
  and archive both unchanged.

## Adding a metric

Append to `ROLLUPS` in `rollup.py`:

```python
{"metric": "node_network_receive_bytes_total", "kind": "increase",
 "by": ["device", "proto"], "unit": "bytes", "filter": 'device!~"veth.*"'},
```

`kind` is one of `increase` (counters) | `avg` | `max` | `min` (gauges). `by`
adds grouping labels beyond `job` and `instance`; `filter` is a Prometheus
selector. **Verify the metric actually returns series before adding it** —
`DCGM_FI_DEV_GPU_TEMP` and `DCGM_FI_DEV_FB_USED` look obvious but return nothing
on this box:

```bash
curl -s 'localhost:9090/api/v1/query?query=up{job="dcgm"}' | jq '.data.result | length'
```

A rollup that matches nothing writes zero records and does not block the archive,
but it does advance the resume point.

## Not currently collected

- GPU temperature and framebuffer usage — absent from the DCGM allowlist on this
  GB10. Extend `dcgm-exporter`'s csv to get them.
- Per-request latency distributions beyond daily mean. Keep the raw histograms
  in Prometheus (365d now) and query when needed.

## Related

`../docker-compose.yml` sets `retention.time=365d` and `retention.size=100GB`.
The size cap is a runaway guard, not the real limit — but if it is ever set below
about a year of ingest it silently becomes retention instead. Measured cost is
~92 MB/day, so a year is ~34 GB.
