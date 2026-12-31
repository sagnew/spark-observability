# spark-observability

Self-hosted, keyless observability for a local LLM box (built for a DGX Spark
running vLLM, but the only NVIDIA-specific piece is the DCGM exporter — drop
it on any Linux host running [vLLM](https://github.com/vllm-project/vllm)).

```
                 ┌─────────────── your phone (ntfy app) ──────────────┐
                 │   🔥 FIRING · GB10 GPU temperature above 85C        │
                 └────────────────────────▲────────────────────────────┘
                                          │ clean pushes
   vLLM :8000 ─┐                     ┌────┴─────┐      ┌──────────┐
   node  :9100 ─┼─ scrape ─► Prometheus ─► Grafana ─► webhook ─► ntfy-relay
   DCGM  :9400 ─┘           (365d TSDB)   (alerting)             (stdlib)
```

## What you get

- **Prometheus** (365 d retention, memory-capped) scraping vLLM's `/metrics`,
  `node_exporter`, and NVIDIA `dcgm-exporter` (GB10 verified).
- **Grafana** with two file-provisioned dashboards:
  - `vllm` — tokens/s, queue depth, KV-cache pressure, TTFT/TPOT percentiles,
    speculative-decoding acceptance, multimodal-traffic panels
  - `host-gpu` — GPU temp/power/clock vs CPU, unified memory pool, disk, net
  (see [DASHBOARDS.md](DASHBOARDS.md) for a plain-English tour of every panel)
- **Alerting with zero accounts or API keys**: rules route through a tiny
  webhook→[ntfy](https://ntfy.sh) relay so your phone gets
  `🔥 FIRING · GB10 GPU temperature above 85C` — human text, priority,
  tap-through to the dashboard — instead of raw Alertmanager JSON.
- **Three shipped alert rules**: GPU overheat (85 °C/2 min), vLLM metrics
  blackout (10 min, catches crashes), smart-plug power loss (optional).
- **A vLLM metrics rollup helper** (`exporter/`, systemd timer) that
  archives cheap hourly rollups so token/cost history survives the
  Prometheus retention window.

## Quick start

```bash
git clone <this repo> && cd spark-observability
cp .env.example .env          # set GRAFANA_ADMIN_PASSWORD + NTFY_TOPIC
openssl rand -hex 8           # good NTFY_TOPIC value
docker compose up -d
# install the ntfy app on your phone, subscribe to your topic
```

Prometheus on `127.0.0.1:9090`, Grafana on `:3000` (admin / your password).
Fire a test alert: `curl -d "hello from prometheus" https://ntfy.sh/<your-topic>` (the topic you set as `NTFY_TOPIC` in `.env`).

The vLLM scrape targets `host.docker.internal:8000/metrics` — if vLLM listens
elsewhere, edit `prometheus/prometheus.yml` (and comment out the `kasa` job
if you're not using the plug integration).

## The smart-plug witness (optional)

Clone [kasa-power-exporter](https://github.com/sagnew/kasa-power-exporter)
beside this repo and `docker compose --profile kasa up -d` to put a TP-Link
Kasa strip on the stack: per-outlet state over the LAN, watts via the cloud
channel, and the `spark-outlet-power-loss` rule — an independent witness
that tells you why metrics went dark, from the same alert pipeline
that dies when the machine does.

## Hot-swapping models on vLLM

vLLM cannot swap a base model in-process (only LoRA adapters are
runtime-swappable), so a model change is a new container — name it
`vllm-<model>` and give it its own port. To keep the stack observable
across swaps:

1. Register **one scrape target per model container** in
   `prometheus/prometheus.yml` (host-network ports, `instance` label per
   model). Stopped models showing `up=0` is expected, not an alert.
2. The blackout rule evaluates `max(up{job="vllm"})`, so it fires only
   when **no** model is serving — a healthy swap never pages you.
3. Dashboards query bare metric names and expose a **Model dropdown**
   (template variable over the `instance` label), so they follow whichever
   model is live — and can isolate one model's history for comparison.
4. Best swap order: start the new container, health-gate it
   (`until curl -sf .../health`), *then* stop the old one. With
   `gpu-memory-utilization` at 0.75 two models can't coexist anyway, so
   stop-then-start is normal — just keep the gap under the rule's fuse.

## Gotchas that came from real scenarios

These are why the provisioning files look the way they do:

1. **Threshold expression rules die silently.** File-provisioned Grafana
   rules using a `threshold` expression node need both the legacy
   `conditions` block and the SSE `expression: "A"` string. Without it,
   evaluation fails with `sse.parseError: no variable specified to reference
   for refId B` and your alerts are quietly dead. Templates included.
2. **Rule edits apply on Grafana restart only.** File provisioning updates
   and *never deletes*, and change detection runs at startup — edit YAML,
   then `docker compose restart grafana`.
3. **`ntfy` is not a Grafana contact-point type** (13.x rejects it), and
   webhooks can't template their body — hence the relay container.
4. **Check alert truth via `/api/annotations?type=alerting`**, not the ruler
   API (which reports `state: None` for provisioned rules).
5. **Retention size caps are silent.** Set the size guard above your time
   horizon or it becomes the real retention.

## Layout

```
prometheus/prometheus.yml          scrape targets
grafana/provisioning/
  datasources/prometheus.yml
  dashboards/dashboards.yml        file provider, 60s reload
  alerting/contactpoints.yml       webhook → ntfy-relay
  alerting/policies.yml            group_wait/repeat_interval
  alerting/rules-*.yml             the three rules
grafana/dashboards/*.json          vllm + host-gpu
ntfy-relay/relay.py                Grafana webhook → readable ntfy pushes
exporter/                          vLLM metrics rollup (systemd timer)
```

## Credits

- [ntfy](https://ntfy.sh) by Philipp Heckel — the keyless push channel
- [python-kasa](https://github.com/python-kasa/python-kasa) and
  [tplink-cloud-api](https://github.com/piekstra/tplink-cloud-api) for the
  plug side (in the sibling repo)

MIT licensed. No affiliation with TP-Link, Grafana Labs, or NVIDIA.

## How this was made

Vibe coded by a local AI coding agent, running on the machine it monitors:
every panel was authored while the served model generated the tokens that
built the panel, and the GPU-overheat alert was load-tested by the very box
whose 92 °C thermal crash it now warns about, ahead of the hardware's own cutoff,
which is what actually prevents the damage. Reviewed and production-worn
by Sam Agnew.
