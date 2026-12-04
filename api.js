// Browser port of server.py's /api/* routes, so the pages work as a static site
// (GitHub Pages). Polymarket's gamma-api and data-api both send
// Access-Control-Allow-Origin: *, so we call them straight from the browser.
// Loaded before each page's own script; it intercepts fetch('/api/...').
(() => {
  const GAMMA = 'https://gamma-api.polymarket.com';
  const DATA = 'https://data-api.polymarket.com';
  const PAGE = 1000, MAX_PAGES = 500, MAX_SPAN = 14 * 86400, SERVER_VERSION = 3;
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const realFetch = window.fetch.bind(window);

  async function getJson(url, params, tries = 4) {
    const u = url + '?' + new URLSearchParams(params);
    let r;
    for (let i = 0; i < tries; i++) {
      r = await realFetch(u);
      if (r.status === 429 || r.status >= 500) {
        await sleep(1000 * (parseFloat(r.headers.get('Retry-After')) || 1.5 * (i + 1)));
        continue;
      }
      if (r.status >= 400) throw new Error(`${r.status} from ${url}: ${(await r.text()).slice(0, 300)}`);
      return r.json();
    }
    throw new Error(`${r.status} from ${url} after ${tries} tries`);
  }

  // ---------- Pacific time helpers ----------
  const fmt = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/Los_Angeles', hourCycle: 'h23',
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit'
  });
  function ptParts(epoch) {
    const p = {};
    for (const { type, value } of fmt.formatToParts(new Date(epoch * 1000))) p[type] = value;
    return p;
  }
  function ptOffset(epoch) {   // seconds PT is ahead of UTC (negative)
    const p = ptParts(epoch);
    return Date.UTC(+p.year, p.month - 1, +p.day, +p.hour, +p.minute, +p.second) / 1000 - epoch;
  }
  function ptEpoch(s) {
    const m = String(s).replace('T', ' ').match(/^(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d)(?::(\d\d))?$/);
    if (!m) throw new Error(`bad time ${s}`);
    const naive = Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000;
    let e = naive - ptOffset(naive);
    e = naive - ptOffset(e);   // settle DST edges
    return e;
  }
  function ptStr(epoch) {
    const p = ptParts(epoch);
    return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
  }

  // ---------- Polymarket ----------
  const cleanSlug = s => s.trim().replace(/\/+$/, '').split('/').pop().split('?')[0].split('#')[0];
  const js = v => typeof v === 'string' ? JSON.parse(v) : (v || []);

  async function loadEvent(slug) {
    const evs = await getJson(`${GAMMA}/events`, { slug: cleanSlug(slug) });
    if (!evs || !evs.length) throw new Error(`No event for slug '${cleanSlug(slug)}'`);
    const ev = evs[0];
    const markets = (ev.markets || []).map(m => ({
      id: m.conditionId,
      label: m.groupItemTitle || m.question,
      question: m.question || '',
      closed: !!m.closed,
      end: m.endDate || '',
      start: m.startDate || m.createdAt || ev.startDate || '',
      outcomes: js(m.outcomes),
      tokens: js(m.clobTokenIds),
    }));
    markets.sort((a, b) => a.end < b.end ? -1 : a.end > b.end ? 1 : 0);   // nearest expiry first
    return { title: ev.title || '', markets, server_version: SERVER_VERSION };
  }

  async function fetchTrades(cids, start, end, takerOnly = true) {
    const seen = new Set(), rows = [];
    for (let i = 0; i < cids.length; i += 20) {   // max 20 condition ids per request
      const base = { condition: cids.slice(i, i + 20).join(','), taker_only: String(takerOnly), filter_amount: 0 };
      let cursor = null;
      for (let n = 0; n < MAX_PAGES; n++) {
        const params = cursor ? { ...base, cursor } : { ...base, limit: PAGE };
        const page = (await getJson(`${DATA}/v2/trades`, params)) || {};
        const batch = page.data || [];
        for (const t of batch) {
          const ts = +t.timestamp;
          const k = [t.transaction_hash, t.token_id, t.proxy_wallet, t.side, t.size, t.price, ts].join('|');
          if (!seen.has(k) && ts >= start && ts <= end) { seen.add(k); rows.push(t); }
        }
        cursor = (page.pagination || {}).next_cursor;
        if (!cursor || !batch.length) break;
        if (Math.max(...batch.map(t => +t.timestamp)) < start) break;   // gone past the window
      }
    }
    rows.sort((a, b) => a.timestamp - b.timestamp);
    return rows;
  }

  async function tradesPayload(q) {
    const ev = await loadEvent(q.slug);
    const labels = Object.fromEntries(ev.markets.map(m => [m.id, m.label]));
    const want = (q.markets || '').split(',').filter(Boolean);
    const start = ptEpoch(q.start);
    const end = q.end ? ptEpoch(q.end) : Math.floor(Date.now() / 1000);
    const rows = await fetchTrades(want.length ? want : Object.keys(labels), start, end, q.all !== '1');
    return {
      title: ev.title,
      order: ev.markets.map(m => m.label),
      rows: rows.map(t => {
        const size = +t.size, price = +t.price, ts = +t.timestamp;
        return {
          ts, time: ptStr(ts),
          type: labels[t.condition_id] ?? (t.title || ''),
          outcome: t.outcome || '', side: t.side || '',
          price, size, usdc: size * price,
          trader: t.name || t.pseudonym || '',
          wallet: t.proxy_wallet || '', tx: t.transaction_hash || '',
        };
      }),
    };
  }

  async function pricesWindow(token, start, end, bucket) {
    const params = { token_id: token, start: Math.floor(start), end: Math.floor(end) };
    if (bucket) params.bucket_seconds = bucket;
    const pts = [];
    let cursor = null;
    for (let i = 0; i < 50; i++) {
      const page = (await getJson(`${DATA}/v2/prices-history`, cursor ? { ...params, cursor } : params)) || {};
      for (const p of page.data || []) pts.push([+p.timestamp, +p.price]);
      cursor = (page.pagination || {}).next_cursor;
      if (!cursor) break;
    }
    return pts;
  }

  async function prices(token, start, end, bucket) {   // <=14-day windows, 6 at a time
    const wins = [];
    for (let lo = Math.floor(start); lo < end;) { const hi = Math.min(Math.floor(end), lo + MAX_SPAN); wins.push([lo, hi]); lo = hi; }
    const out = new Array(wins.length);
    let next = 0;
    await Promise.all(Array.from({ length: Math.min(6, wins.length) }, async () => {
      while (next < wins.length) { const i = next++; out[i] = await pricesWindow(token, wins[i][0], wins[i][1], bucket); }
    }));
    return out.flat();
  }

  async function pricesPayload(q) {
    const token = q.token, now = Math.floor(Date.now() / 1000);
    const start = +(q.start || now - 365 * 86400);
    const tiers = [[now - 7 * 86400, now + 1, 60], [now - 60 * 86400, now - 7 * 86400, 300],
                   [now - 90 * 86400, now - 60 * 86400, 1800], [start, now - 90 * 86400, null]];
    const merged = new Map();
    for (let [lo, hi, b] of tiers) {
      lo = Math.max(lo, start);
      if (lo >= hi) continue;
      for (const [t, p] of await prices(token, lo, hi, b)) merged.set(t, p);
    }
    return { points: [...merged.entries()].sort((a, b) => a[0] - b[0]).map(([t, p]) => ({ t, p })) };
  }

  const routes = { '/api/event': q => loadEvent(q.slug), '/api/trades': tradesPayload, '/api/prices': pricesPayload };

  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.url;
    const u = new URL(url, location.href);
    const route = u.pathname.match(/\/api\/\w+$/) && routes[u.pathname.slice(u.pathname.lastIndexOf('/api/'))];
    if (u.origin !== location.origin || !route) return realFetch(input, init);
    const q = Object.fromEntries(u.searchParams);
    let body, status = 200;
    try { body = await route(q); } catch (e) { body = { error: String(e.message || e) }; status = 400; }
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  };
})();
