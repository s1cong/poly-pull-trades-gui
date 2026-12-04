#!/usr/bin/env python3
"""
Polymarket trade dashboard (local).

    pip install requests
    python server.py             # opens http://localhost:8765

Pages (re-read from disk on every load, so UI changes only need a refresh):
  /            index.html  trade table + per-market analysis
  /pm.html     Polymarket-style probability lines
  /kline.html  exchange-style candles built from trades

Paste an event URL or slug, pick a PT time range, hit Fetch.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
PT = ZoneInfo("America/Los_Angeles")
PAGE, MAX_OFFSET = 1000, 10000
HERE = Path(__file__).resolve().parent
SERVER_VERSION = 3
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765


# ---------------- Polymarket ----------------
def get_json(url, params, tries=4):
    for i in range(tries):
        r = requests.get(url, params=params, timeout=20)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(float(r.headers.get("Retry-After") or 1.5 * (i + 1)))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code} from {url}: {r.text[:300]}")
        return r.json()
    raise RuntimeError(f"{r.status_code} from {url} after {tries} tries: {r.text[:300]}")


def clean_slug(s):
    return s.strip().rstrip("/").split("/")[-1].split("?")[0].split("#")[0]


def load_event(slug):
    evs = get_json(f"{GAMMA}/events", {"slug": clean_slug(slug)})
    if not evs:
        raise ValueError(f"No event for slug '{clean_slug(slug)}'")
    ev = evs[0]
    def js(v):   # gamma returns some lists as JSON strings
        return json.loads(v) if isinstance(v, str) else (v or [])
    mkts = [{"id": m["conditionId"],
             "label": m.get("groupItemTitle") or m.get("question"),
             "question": m.get("question", ""),
             "closed": bool(m.get("closed")),
             "end": m.get("endDate") or "",
             "start": m.get("startDate") or m.get("createdAt") or ev.get("startDate") or "",
             "outcomes": js(m.get("outcomes")),
             "tokens": js(m.get("clobTokenIds"))}
            for m in ev.get("markets", [])]
    mkts.sort(key=lambda m: m["end"])   # nearest expiry first
    return {"title": ev.get("title", ""), "markets": mkts, "server_version": SERVER_VERSION}


def pt_epoch(s):
    s = s.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=PT).timestamp())
        except ValueError:
            pass
    raise ValueError(f"bad time {s}")


MAX_PAGES = 500  # safety cap: 500 x 1000 rows


def fetch_trades(cids, start, end, taker_only=True):
    """Data API v2 /v2/trades. For market filters it ignores start/end, so walk the
    cursor from newest to oldest and stop once a whole page is older than `start`."""
    seen, rows = set(), []
    for i in range(0, len(cids), 20):           # max 20 condition ids per request
        base = {"condition": ",".join(cids[i:i + 20]),
                "taker_only": str(taker_only).lower(), "filter_amount": 0}
        cursor = None
        for _ in range(MAX_PAGES):
            params = dict(base, cursor=cursor) if cursor else dict(base, limit=PAGE)
            page = get_json(f"{DATA}/v2/trades", params) or {}
            batch = page.get("data", [])
            for t in batch:
                ts = int(t["timestamp"])
                k = (t.get("transaction_hash"), t.get("token_id"), t.get("proxy_wallet"),
                     t.get("side"), t.get("size"), t.get("price"), ts)
                if k not in seen and start <= ts <= end:
                    seen.add(k)
                    rows.append(t)
            cursor = (page.get("pagination") or {}).get("next_cursor")
            if not cursor or not batch:
                break
            if max(int(t["timestamp"]) for t in batch) < start:   # gone past the window
                break
    rows.sort(key=lambda t: int(t["timestamp"]))
    return rows


def trades_payload(q):
    ev = load_event(q["slug"])
    labels = {m["id"]: m["label"] for m in ev["markets"]}
    want = [c for c in q.get("markets", "").split(",") if c] or list(labels)
    start = pt_epoch(q["start"])
    end = pt_epoch(q["end"]) if q.get("end") else int(time.time())
    rows = fetch_trades(want, start, end, q.get("all") != "1")
    out = []
    for t in rows:
        size, price = float(t["size"]), float(t["price"])
        ts = int(t["timestamp"])
        out.append({
            "ts": ts,
            "time": datetime.fromtimestamp(ts, PT).strftime("%Y-%m-%d %H:%M:%S"),
            "type": labels.get(t.get("condition_id"), t.get("title", "")),
            "outcome": t.get("outcome", ""),
            "side": t.get("side", ""),
            "price": price,
            "size": size,
            "usdc": size * price,
            "trader": t.get("name") or t.get("pseudonym") or "",
            "wallet": t.get("proxy_wallet", ""),
            "tx": t.get("transaction_hash", ""),
        })
    return {"title": ev["title"], "order": [m["label"] for m in ev["markets"]], "rows": out}


MAX_SPAN = 14 * 86400   # prices-history rejects windows longer than 15 days


def _prices_window(token, start, end, bucket=None):
    params = {"token_id": token, "start": int(start), "end": int(end)}
    if bucket:
        params["bucket_seconds"] = bucket
    pts, cursor = [], None
    for _ in range(50):
        page = get_json(f"{DATA}/v2/prices-history", dict(params, cursor=cursor) if cursor else params) or {}
        pts += [(int(p["timestamp"]), float(p["price"])) for p in page.get("data", [])]
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    return pts


def _prices(token, start, end, bucket=None):
    """Split [start, end] into <=14-day windows and fetch them in parallel."""
    wins, lo = [], int(start)
    while lo < end:
        hi = min(int(end), lo + MAX_SPAN)
        wins.append((lo, hi))
        lo = hi
    with ThreadPoolExecutor(max_workers=6) as ex:
        parts = ex.map(lambda w: _prices_window(token, w[0], w[1], bucket), wins)
    return [p for part in parts for p in part]


def prices_payload(q):
    """Full history for one outcome token, finest grain Polymarket keeps for each age:
    1-min for the last 7 days, 5-min to 60 days, 30-min to 90 days, then whatever is stored."""
    token, now = q["token"], int(time.time())
    start = int(q.get("start") or now - 365 * 86400)
    tiers = [(now - 7 * 86400, now + 1, 60), (now - 60 * 86400, now - 7 * 86400, 300),
             (now - 90 * 86400, now - 60 * 86400, 1800), (start, now - 90 * 86400, None)]
    merged = {}
    for lo, hi, b in tiers:
        lo = max(lo, start)
        if lo >= hi:
            continue
        for t, p in _prices(token, lo, hi, b):
            merged[t] = p
    return {"points": [{"t": t, "p": p} for t, p in sorted(merged.items())]}


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            # pages are read from disk on every request: edit a .html file, then just refresh
            if u.path == "/" or (u.path.endswith(".html") and "/" not in u.path[1:]):
                f = HERE / ("index.html" if u.path == "/" else u.path[1:])
                if f.exists():
                    return self.send(200, f.read_text(encoding="utf-8"), "text/html")
            if u.path == "/api/event":
                return self.send(200, json.dumps(load_event(q["slug"])))
            if u.path == "/api/prices":
                return self.send(200, json.dumps(prices_payload(q)))
            if u.path == "/api/trades":
                return self.send(200, json.dumps(trades_payload(q)))
            self.send(404, '{"error":"not found"}')
        except Exception as e:
            self.send(400, json.dumps({"error": str(e)}))




if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    url = f"http://localhost:{PORT}"
    print(f"Dashboard at {url}  (Ctrl+C to stop)")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
