"""Tiny Grafana-webhook -> ntfy relay.

Grafana's webhook contact point posts a fixed Alertmanager-style JSON blob,
which ntfy would display verbatim. This relay parses it and publishes a clean
ntfy message (title + summary, sensible priority, click-through to Grafana).

Stdlib only. Runs on the monitoring compose network as `ntfy-relay:8080`.
"""
import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_JSON_URL = "https://ntfy.sh/"
GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://donatello:3000/")


def publish(title: str, message: str, priority: int) -> None:
    payload = {
        "topic": TOPIC,
        "title": title,
        "message": message,
        "priority": priority,
        "click": GRAFANA_URL,
    }
    req = urllib.request.Request(
        NTFY_JSON_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        print(f"sent [{priority}] {title}", flush=True)
    except Exception as exc:  # noqa: BLE001 - keep the server alive
        print(f"send failed: {exc}", flush=True)


def describe(alert: dict, batch_status: str | None) -> None:
    labels = alert.get("labels") or {}
    ann = alert.get("annotations") or {}
    status = (alert.get("status") or batch_status or "firing").lower()
    name = labels.get("alertname", "alert")
    detail = ann.get("summary") or ann.get("description") or ""
    sev = (labels.get("severity") or "").lower()
    if status.startswith("resolv"):
        publish(f"\u2705 resolved \u00b7 {name}", detail, 3)
    elif status.startswith("pend"):
        publish(f"\u23f8\ufe0f pending \u00b7 {name}", detail, 4)
    else:
        icon = "\U0001f525" if sev == "critical" else "\u26a0\ufe0f"
        publish(f"{icon} FIRING \u00b7 {name}", detail, 5)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw) if raw else {}
            if isinstance(body, dict):
                alerts = body.get("alerts") or [body]
                batch_status = body.get("status")
            else:
                alerts = body
                batch_status = None
            if not isinstance(alerts, list):
                alerts = [alerts]
            for alert in alerts:
                if isinstance(alert, dict):
                    describe(alert, batch_status)
        except Exception as exc:  # noqa: BLE001
            print(f"unparsed payload: {exc}", flush=True)
        # Always 200: a payload we can't parse should not make Grafana retry forever.
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:  # quiet
        pass


if __name__ == "__main__":
    if not TOPIC:
        raise SystemExit("NTFY_TOPIC is not set")
    print(f"ntfy-relay listening on :8080 -> topic {TOPIC[:12]}...", flush=True)
    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
