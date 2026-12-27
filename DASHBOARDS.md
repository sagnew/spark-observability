# Monitoring Dashboard Guide — donatello (DGX Spark)

Grafana: `http://localhost:3000` (or via Tailscale) · login `admin`, password in `~/monitoring/.env`
Two dashboards live in the **DGX Spark** folder. Prometheus keeps **365 days** of history
(retention flags confirmed against the running box, Dec 2026).

**Where the numbers come from** (mentioned per panel as a source):
- **vLLM** — the inference server publishes ~450 metrics at `:8000/metrics`; Prometheus collects them every 15s.
- **node_exporter** — standard Linux host metrics (CPU, RAM, disk, network).
- **DCGM** — NVIDIA's GPU telemetry for the GB10 (utilization, temp, power).

**Jargon-free cheat sheet**
- **p50 / p95 / p99** — "95% of requests are faster than this." p99 is the bad-day line; watch it, not the average.
- **TTFT** — time to first token: how long you stare at the cursor after hitting enter.
- **TPOT / inter-token latency** — time between tokens once text starts flowing: the "typing speed" feeling.
- **Prefill** — reading your prompt (compute-heavy, happens once). **Decode** — generating the answer (happens token by token, forever-ish).

---

## Quick "I'm back, is everything OK?" check (10 seconds)

1. **Waiting requests = 0** and **KV cache usage < 70%** → the engine is relaxed.
2. **TTFT p95** low single-digit seconds, **TPOT p50** around 40 ms (~25 tok/s) → feels normal.
3. **GPU temp < 75 °C**, **RAM used < 90%** → the box is comfortable.
4. Nothing red on the dashboards → go back to your life.

---

## Dashboard 1 — vLLM (the model server)

### The top row: instant vitals

| Panel | What it measures | Why it matters |
|---|---|---|
| **Generation tokens/s** | How fast the model is writing answers, summed across all chats (counter of generated tokens, measured per second). | THE headline "how fast does it feel" number. This build runs ~25–30 t/s for one user; a big drop while you're chatting means something is fighting for the GPU. |
| **Prompt tokens/s** | How fast it's *reading* incoming prompts. | Spikes are normal (big files, screenshots). Sustained high values = something is feeding it huge prompts repeatedly. |
| **Running requests** | Requests actively being generated right now. | You're usually 1. Up near 8 (`--max-num-seqs 8`) means full capacity. |
| **Waiting requests** | Requests queued because there's no room. | Any nonzero number means overload: requests are literally in line. Should sit at 0 under normal use. |
| **KV cache usage** | How full the "working memory" of the conversation store is. The KV cache holds the model's short-term memory of every active chat so it doesn't re-read history each token. | The #1 early-warning gauge. >80% = long conversations are pushing it out; near 100% = new chats wait and old ones get preempted (forced re-reads). |
| **Prefix cache hit rate** | % of prompt tokens reused from cache instead of recomputed — when a new request starts with text the model already read (agent sessions resend context constantly). | High (60%+) = big speedups on repeated prompts. Low = every request pays full "reading" cost; a sudden drop can mean the cache got flushed by a restart or memory pressure. |
| **Spec decode acceptance (MTP)** | The model drafts 4 next-tokens cheaply, then verifies them in one pass; this is the % of drafted tokens that stuck. | The trick making it feel 2× faster. High acceptance = the speculation is paying off; a collapse means the drafter is guessing badly (different workload, or spec decode got disabled). |
| **Requests/min** | Completed requests per minute. | Activity level. Quiet when you're away — which is exactly what you want to see. |

### Latency rows: how it *feels*

| Panel | What it measures | Why it matters |
|---|---|---|
| **Time to first token** | p50/p95/p99 wait between sending a message and the first word appearing (vLLM histogram). | Prefill health. Big spikes = a huge prompt (giant file read) hogging the reader, or the box swapping. p50 of 1–2 s is normal for big contexts. |
| **Inter-token latency (TPOT)** | p50/p95/p99 gap between successive words (inverse of tokens/s, per request). | Decode smoothness. If p99 spikes while others chat or images are prefilling, that's the moment the output stutters. |
| **End-to-end request latency** | p50/p95/p99 total time for a whole request, start to finish. | The number your agent experiences per step. Roughly queue + prefill + generation. |

### Requests & scheduling row

| Panel | What it measures | Why it matters |
|---|---|---|
| **Request completions by finish reason** | Why requests ended: normally `stop` (model finished), `length` (hit token limit), `abort` (client left). | A tide of `length` = prompts asking for essays longer than `max_tokens`. `abort` spikes = you're hitting ESC a lot / the harness is timing out. |
| **Queue time** | How long requests sat waiting for a slot (p95/p99). | Pure contention signal. Should be ~0. Anything persistent = too much concurrent load for one GPU. |
| **Running / waiting / preemptions** | The scheduler's three stress states, over time. **Preemption** = vLLM ran out of KV room and threw away an active conversation's memory to make space; it must re-read when rescheduled. | Preemptions are the "thrashing" alarm. A rare one is fine; a staircase means conversations exceed available KV memory — shorten contexts or reduce concurrency. |

### Throughput & caching row

| Panel | What it measures | Why it matters |
|---|---|---|
| **Token throughput** | Generation and prompt reading speeds over time, plus tokens served free from prefix cache. | Your daily history: when it was busy, when the cache was doing the heavy lifting (green line riding the blue one = efficient). |
| **KV cache usage** (timeseries) | The same working-memory-fullness gauge, as a timeline with threshold lines. | Trends matter: slow climb all day = long-running agents never releasing context. Drops = vLLM restarts. |

### Speculative decoding row

| Panel | What it measures | Why it matters |
|---|---|---|
| **Draft vs accepted tokens** | Tokens the MTP drafter guessed per second vs the ones that survived verification (and how many draft rounds ran). | The gap between the two lines is wasted speculation. Draft high, accepted low = the feature is burning cycles for nothing — worth lowering `num_speculative_tokens`. |
| **Accepted tokens per draft position** | How often position 1, 2, 3, 4 of each 4-token draft survives verification. | Normally declines with position (position 1 most trusted). If position 3–4 never stick, you could cut to 2 speculative tokens and save work. |

### Vision traffic row (new — image/screenshot requests)

| Panel | What it measures | Why it matters |
|---|---|---|
| **Multi-modal cache queries / hits** | Every time an image arrives, vLLM checks a cache of already-processed images first. This is check rate vs hit rate. | A hit means the image is *not* re-analyzed from pixels — the whole point of the cache. Queries with no hits in a long agent session = the same screenshots aren't deduping (wasted compute). |
| **MM cache hit rate** | Hits ÷ queries since vLLM started. | High = image-heavy agent loops are nearly free. Low = every turn re-runs the vision encoder. |
| **Prompt tokens by source** | Where prompt tokens came from: freshly computed (`local_compute`) vs served from cache (`local_cache_hit`). | A screenshot's tokens land in `local_compute` the first time, then move to `local_cache_hit` on every resend. Mostly-compute for repeated chats = prefix caching isn't catching something. |

---

## Dashboard 2 — Host & GPU (the machine itself)

### Stat row

| Panel | What it measures | Why it matters |
|---|---|---|
| **GPU utilization** | % of time the GPU's compute units were busy (DCGM). | 0% when idle, 90%+ while generating. Low *while* you're chatting = something's stalled on CPU or memory. |
| **GPU temperature** | GB10 package temp. | Green < 75 °C, warning 75+, danger 88+ — the dashboard red is a heads-up; the alert rule fires earlier, at 85 °C sustained 2 min. The Spark is fan-cooled and quiet; sustained highs mean blocked vents or a hot room. |
| **Board power** | Live power draw of the GPU package (~35 W idle, ~100–150 W under load). | Quick sanity: 35 W with no jobs = normal idle; 140 W with nobody using it = find the job. Note: this is the chip sensor, **not wall power** (whole-system watts need a metering smart plug). |
| **CPU utilization** | % of the 20 Arm cores doing work (Linux, via node_exporter). | Should be modest — inference runs on the GPU. High CPU while the GPU idles = a runaway process or the OS starved of cores. |
| **RAM used (unified pool)** | % of the 121 GB pool in use. **Crucial quirk:** the GB10 has one memory pool shared by CPU and GPU, so vLLM's model weights and KV cache show up here. | This is *also* your GPU-memory gauge. ~90% with vLLM loaded is **expected and fine** — it's a pre-allocated pool, not a leak. What you never want to see is swap growing (see Memory panel). |
| **Disk used (/)** | % of the 1.9 TB NVMe used. | Prometheus caps itself at 100 GB / 365-day retention, so the usual suspect for growth is model downloads. |

### GPU row

| Panel | What it measures | Why it matters |
|---|---|---|
| **GPU utilization** (timeseries) | Utilization history. | Shows when the box actually worked while you were away. |
| **Power (board sensor vs energy-counter rate)** | Two independent power readings on one chart: the live sensor vs watts derived from the cumulative energy counter. They measure different rails on the chip — the sensor includes more of the package, so the sensor typically reads higher. | If the two ever *diverge wildly*, one of the sensors is lying or the driver glitched — it's a self-check, not a workload metric. |
| **SM clock / temperature** | GPU core clock (GHz) against temperature over time. | The throttling detector: clock dipping while temp spikes = thermal throttling = slower answers. Steady 2.4–2.5 GHz is healthy. |
| **GPU energy (selected range)** | Total energy the GPU chip used in whatever time window the dashboard is set to (Wh), from DCGM's joule counter. | "How much did today's grinding cost?" Set range to 24 h; ~2–3 kWh/day of full use ≈ a few cents. Chip-level, not wall-level. |

### Host row

| Panel | What it measures | Why it matters |
|---|---|---|
| **CPU utilization** (timeseries) | Busy % and I/O-wait % (cores idling *because* they're waiting on disk). | iowait climbing = the NVMe is the bottleneck, unusual on this box. |
| **Load average** | 1/5/15-minute queue-of-work depth. Compare to 20 cores: sustained load >20 means everyone's waiting. | The 15-min line tells you what happened while you were gone, smoothed. |
| **Memory (unified CPU+GPU pool)** | Absolute GB: total, used (includes vLLM's GPU allocations), and **swap used**. | Swap is the red line. vLLM at ~106 GB resident is by design; swap creeping above ~1–2 GB means the OS and the GPU pool are fighting and everything will get mushy. |
| **Network throughput** | Bytes in/out across real interfaces (excludes loopback and Docker internals). | Big sustained inbound = something's downloading (model pulls). Steady traffic when you're away = check what's connected (Tailscale?). |
| **Disk I/O (/)** | Read/write rates on the NVMe. | Read bursts at vLLM startup = model loading. Random heavy writes when idle = unexpected (logs, swaps). |

---

## Known quirks (so nothing surprises you)

- **N/A GPU memory in `nvidia-smi`** — unified-memory quirk; the RAM panel *is* the memory picture.
- **"Board power" ≠ wall power** — chip sensors only; whole-system needs a metering plug (Shelly etc., can be added later).
- **Otari (the gateway) has no metrics of its own** — anything users experience flows through vLLM panels anyway.
- **Feature-gated panels**: spec-decode row needs `--speculative-config`; prefix-cache panels need `--enable-prefix-caching`; vision row only moves for image requests. "No data" on those just means the feature wasn't in play — not breakage.
- **Counters reset on vLLM restarts** — a line dropping to zero and climbing = vLLM was restarted, not data loss. (DCGM energy counter resets on *reboot*.)

## Where things live

| Thing | Path |
|---|---|
| Compose stack | `~/monitoring/docker-compose.yml` (`docker compose ps` there to manage) |
| Prometheus config | `~/monitoring/prometheus/prometheus.yml` |
| Dashboard JSON (edits auto-load in 60 s) | `~/monitoring/grafana/dashboards/` |
| Grafana password | `~/monitoring/.env` |
| Prometheus UI (raw queries) | `http://localhost:9090` (on the box only) |
