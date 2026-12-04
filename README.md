# Polymarket trade dashboard

Live site: GitHub Pages (see repo "About"). Runs entirely in the browser — `api.js`
calls Polymarket's public gamma/data APIs directly (they allow CORS).

- `index.html` — trade table + per-market analysis
- `pm.html` — Polymarket-style probability lines
- `kline.html` — candles built from trades

Local alternative: `pip install requests && python server.py`.
