/* Shared charts on TradingView Lightweight Charts (Apache-2.0, see /static/NOTICE.txt).
   OC.chart(el, opts) -> w; w.set({key, candles, lines, markers, segs, levels, info}); w.empty(text). opts.onClick({time, key, price}) on a click.
   Mouse wheel / pinch zooms, drag pans, hover shows the values; +, − and Fit buttons; double-click fits. */
(function () {
  const LW = window.LightweightCharts;
  const probe = document.createElement('i');
  probe.style.display = 'none';
  function css(name) { (document.body || document.documentElement).appendChild(probe); probe.style.color = `var(${name})`; const c = getComputedStyle(probe).color; probe.remove(); return c; }
  const KEYS = ['bg', 'ink', 'mu', 'rule', 'g', 'gt', 'r', 'e9', 'e21', 'mist'];
  let TH = null;
  const theme = () => TH || (TH = Object.fromEntries(KEYS.map(k => [k, css('--' + k)])));
  const col = c => (c && theme()[c]) || c || theme().ink;
  const fade = (c, a) => { const m = String(c).match(/\d+(\.\d+)?/g); return m && m.length >= 3 ? `rgba(${m[0]},${m[1]},${m[2]},${a})` : c; };
  const all = new Set();
  const mq = matchMedia('(prefers-color-scheme: dark)');
  (mq.addEventListener ? mq.addEventListener.bind(mq, 'change') : mq.addListener.bind(mq))(() => { TH = null; all.forEach(w => w.retheme()); });

  const st = document.createElement('style');
  st.textContent = `.oc{position:relative;width:100%;height:100%;min-height:inherit}.oc-host{position:absolute;inset:0}
.oc-leg{position:absolute;left:8px;top:6px;z-index:3;pointer-events:none;font:12px/1.45 Inter,system-ui,sans-serif;color:var(--ink);background:color-mix(in srgb,var(--bg) 82%,transparent);padding:3px 6px;border-radius:6px;max-width:calc(100% - 140px)}
.oc-leg b{font-weight:600}.oc-leg .m{color:var(--mu)}.oc-leg span{margin-right:8px;white-space:nowrap;display:inline-block}.oc-leg .x{display:block;white-space:normal}
.oc-tb{position:absolute;right:74px;top:6px;z-index:3;display:flex;gap:4px}.oc-tb button{font:600 13px Inter,system-ui,sans-serif;min-width:30px;height:28px;border-radius:6px;border:1px solid var(--rule);background:var(--bg);color:var(--ink);cursor:pointer;padding:0 8px}
.oc-line .oc-tb{top:auto;bottom:34px}.oc-tb button:hover{background:var(--mist)}.oc-tb button:focus-visible{outline:2px solid var(--e9)}
.oc-msg{position:absolute;inset:0;display:grid;place-items:center;color:var(--mu);font:14px Inter,system-ui,sans-serif;z-index:2;pointer-events:none;text-align:center;padding:12px}
@media(max-width:600px){.oc-tb{right:58px}.oc-leg{font-size:11px;max-width:calc(100% - 120px)}}`;
  document.head.appendChild(st);

  const fmt2 = v => v == null ? '–' : Number(v).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const pad = n => String(n).padStart(2, '0');
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function tkey(t) { return typeof t === 'object' ? `${t.year}-${pad(t.month)}-${pad(t.day)}` : t; }
  function tnum(t) { return typeof t === 'number' ? t : typeof t === 'string' ? Date.parse(t + 'T00:00:00Z') / 1000 : Date.UTC(t.year, t.month - 1, t.day) / 1000; }
  function dlabel(t, intraday) {               // times are wall-clock stored as UTC
    const d = new Date(tnum(t) * 1000), day = `${d.getUTCDate()} ${MON[d.getUTCMonth()]} ${String(d.getUTCFullYear()).slice(2)}`;
    return intraday ? `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}` : day;
  }
  // sort by time, keep the last of duplicates, drop empty values
  function clean(a, val) {
    const m = new Map();
    for (const p of a || []) { if (p && p.time != null && (val ? p.value != null && isFinite(p.value) : p.close != null)) m.set(tkey(p.time), p); }
    return [...m.values()].sort((x, y) => tnum(x.time) - tnum(y.time));
  }

  function chart(el, o = {}) {
    o = Object.assign({ intraday: false, fmt: fmt2, bars: 120, kind: 'candle' }, o);
    el.classList.add('oc');
    if (o.kind === 'line') el.classList.add('oc-line');
    el.innerHTML = '<div class="oc-host"></div><div class="oc-leg" aria-live="off"></div><div class="oc-tb"><button type="button" data-z="in" title="Zoom in" aria-label="Zoom in">+</button><button type="button" data-z="out" title="Zoom out" aria-label="Zoom out">−</button><button type="button" data-z="fit" title="Show everything" aria-label="Show everything">Fit</button></div><div class="oc-msg" hidden></div>';
    const host = el.querySelector('.oc-host'), leg = el.querySelector('.oc-leg'), msg = el.querySelector('.oc-msg');
    const xf = o.xfmt || (t => dlabel(t, o.intraday));
    const c = LW.createChart(host, {
      autoSize: true,
      handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
      handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true, axisDoubleClickReset: true },
      crosshair: { mode: LW.CrosshairMode.Normal },
      localization: { priceFormatter: o.fmt, timeFormatter: t => o.xfmt ? o.xfmt(t) : o.intraday ? dlabel(t, true) : dlabel(t, false) },
      timeScale: { timeVisible: o.intraday, secondsVisible: false, rightOffset: 3, ...(o.xfmt ? { tickMarkFormatter: t => o.xfmt(t) } : {}) },
      rightPriceScale: { scaleMargins: { top: 0.12, bottom: 0.08 } },
    });
    const w = { c, o, lines: new Map(), segs: [], pls: [], key: undefined, n: 0, last: null, info: null };
    function retheme() {
      const t = theme();
      c.applyOptions({ layout: { background: { type: 'solid', color: t.bg }, textColor: t.mu, fontFamily: 'Inter,system-ui,sans-serif', fontSize: 12 },
        grid: { vertLines: { color: t.rule, style: LW.LineStyle.Dotted }, horzLines: { color: t.rule } },
        rightPriceScale: { borderColor: t.rule }, timeScale: { borderColor: t.rule },
        crosshair: { vertLine: { color: t.mu, labelBackgroundColor: t.ink }, horzLine: { color: t.mu, labelBackgroundColor: t.ink } } });
      if (w.cs) w.cs.applyOptions({ upColor: t.g, downColor: t.r, wickUpColor: t.g, wickDownColor: t.r, borderVisible: false });
      if (w.last) { const a = w.last; w.last = null; w.lines.forEach(s => c.removeSeries(s)); w.lines.clear(); w.segs.forEach(s => c.removeSeries(s)); w.segs = []; w.set(a, true); }
    }
    w.retheme = retheme;
    w.crossKey = () => w.cross == null ? null : tkey(w.cross);
    if (o.kind === 'candle') w.cs = c.addCandlestickSeries({ priceLineVisible: true, lastValueVisible: true });
    if (o.volBars) {                           // volume as bars along the bottom, on its own scale
      w.vs = c.addHistogramSeries({ priceScaleId: 'vol', priceFormat: { type: 'volume' }, priceLineVisible: false, lastValueVisible: false });
      c.priceScale('vol').applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
      c.priceScale('right').applyOptions({ scaleMargins: { top: 0.08, bottom: 0.24 } });
    }
    retheme();

    function zoom(k) {
      const ts = c.timeScale(), r = ts.getVisibleLogicalRange();
      if (!r) return;
      const span = Math.max(8, (r.to - r.from) * k), to = r.to;
      ts.setVisibleLogicalRange({ from: to - span, to });
    }
    el.querySelector('.oc-tb').addEventListener('click', e => {
      const b = e.target.closest('button'); if (!b) return;
      if (b.dataset.z === 'fit') c.timeScale().fitContent(); else zoom(b.dataset.z === 'in' ? 0.6 : 1.6);
    });
    if (!o.onClick) host.addEventListener('dblclick', () => c.timeScale().fitContent());

    function legend(p) {
      const data = w.last; if (!data) { leg.innerHTML = ''; return; }
      let t = p && p.time, h = '';
      if (t != null) w.cross = t;             // the candle under the crosshair, for a "mark here" button
      const main = w.cs || w.lines.values().next().value;
      if (t == null) {                       // not hovering: show the latest candle / point
        const src = w.cs ? w.cdata : (w.ldata[0] || []);
        const lp = src[src.length - 1]; if (!lp) { leg.innerHTML = ''; return; }
        t = lp.time;
      }
      const k = tkey(t);
      h += `<span class="m">${xf(t)}</span>`;
      if (w.cs) {
        const b = (p && p.seriesData && p.seriesData.get(w.cs)) || w.cmap.get(k);
        if (b) {
          const ch = b.close - b.open, pct = b.open ? ch / b.open * 100 : 0, cl = ch >= 0 ? 'var(--gt)' : 'var(--r)';
          h += `<span><span class="m">O</span> ${o.fmt(b.open)}</span><span><span class="m">H</span> ${o.fmt(b.high)}</span><span><span class="m">L</span> ${o.fmt(b.low)}</span><span><span class="m">C</span> <b style="color:${cl}">${o.fmt(b.close)}</b> <span style="color:${cl}">${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(2)}%</span></span>`;
          if (b.volume != null && o.vol) h += `<span><span class="m">Vol</span> ${o.vol(b.volume)}</span>`;
        }
      }
      (data.lines || []).forEach((L, i) => {
        if (L.legend === false) return;
        const v = w.lmaps[i] && w.lmaps[i].get(k);
        if (v == null) return;
        h += `<span><span style="color:${col(L.color)}">■</span> <span class="m">${L.name || ''}</span> <b>${(L.fmt || o.fmt)(v)}</b></span>`;
      });
      const extra = data.info && data.info(k, t);
      if (extra) h += `<span class="x">${extra}</span>`;
      leg.innerHTML = h;
    }
    c.subscribeCrosshairMove(legend);
    if (o.onClick) {                           // every tap or click on a candle, not a drag or a long press. The library cancels touches
      let last = null;                          // (no click event on phones) and drops a quick second mouse click, so: touch events for
      const fire = (cx, cy) => {                // fingers, pointer events for the mouse and pen, one mark per tap
        const now = performance.now();
        if (last && now - last[0] < 450 && Math.hypot(cx - last[1], cy - last[2]) < 24) return;
        const r = host.getBoundingClientRect(), x = cx - r.left, y = cy - r.top, ts = c.timeScale();
        if (x < 0 || x > ts.width() || y < 0 || y > r.height - ts.height()) return;      // on the price or time axis
        const lg = ts.coordinateToLogical(x);
        if (lg == null || !w.cdata || !w.cdata.length) return;
        const k = Math.round(lg);
        if (k < 0 || k >= w.cdata.length) return;
        last = [now, cx, cy];
        const t = w.cdata[k].time;
        o.onClick({ time: t, key: tkey(t), price: w.cs ? w.cs.coordinateToPrice(y) : null });
      };
      let td = null, pd = null;
      const opt = { capture: true, passive: true };
      host.addEventListener('touchstart', e => { td = e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY, performance.now()] : null; }, opt);
      host.addEventListener('touchmove', e => { if (td && e.touches[0] && Math.hypot(e.touches[0].clientX - td[0], e.touches[0].clientY - td[1]) > 14) td = null; }, opt);
      host.addEventListener('touchcancel', () => { td = null; }, opt);
      host.addEventListener('touchend', e => {
        const d = td; td = null; const t = e.changedTouches[0];
        if (d && t && Math.hypot(t.clientX - d[0], t.clientY - d[1]) <= 14 && performance.now() - d[2] < 700) fire(t.clientX, t.clientY);
      }, opt);
      host.addEventListener('pointerdown', e => { pd = e.isPrimary && (e.pointerType !== 'mouse' || e.button === 0) ? [e.clientX, e.clientY, performance.now(), e.pointerId] : null; }, true);
      host.addEventListener('pointercancel', () => { pd = null; }, true);
      host.addEventListener('pointerup', e => {
        const d = pd; pd = null;
        if (!d || e.pointerId !== d[3] || Math.hypot(e.clientX - d[0], e.clientY - d[1]) > (e.pointerType === 'mouse' ? 6 : 14) || performance.now() - d[2] > 700) return;
        fire(e.clientX, e.clientY);
      }, true);
    }

    w.view = () => {                         // the starting view: everything, or the latest bars
      const n = w.n, ts = c.timeScale();
      const nb = Math.min(o.bars, Math.max(30, Math.floor((host.clientWidth || 800) / 5)));   // about 5 px a candle at most
      if (o.fit || !w.cs || n <= nb) ts.fitContent(); else ts.setVisibleLogicalRange({ from: n - nb, to: n + 2 });
    };
    w.shown = host.clientWidth > 10;
    new ResizeObserver(() => {               // a chart drawn while its tab was hidden gets its view once it is seen
      const vis = host.clientWidth > 10;
      if (vis && !w.shown && w.n) requestAnimationFrame(() => w.view());
      w.shown = vis;
    }).observe(host);
    w.empty = text => { msg.hidden = !text; msg.textContent = text || ''; if (text) { w.set({ key: w.key, candles: [], lines: [] }); } };
    w.set = (a, force) => {
      const ts = c.timeScale(), before = ts.getVisibleLogicalRange(), n0 = w.n;
      const newKey = a.key !== w.key; w.key = a.key;
      if (!force) msg.hidden = true;
      // candles
      w.cdata = clean(a.candles);
      w.cmap = new Map(w.cdata.map(b => [tkey(b.time), b]));
      if (w.cs) w.cs.setData(w.cdata);
      if (w.vs) { const t = theme(); w.vs.setData(w.cdata.filter(b => b.volume != null).map(b => ({ time: b.time, value: b.volume, color: fade(b.close >= b.open ? t.g : t.r, 0.45) }))); }
      // lines
      const want = new Set();
      w.ldata = []; w.lmaps = [];
      (a.lines || []).forEach((L, i) => {
        const id = L.id || L.name || String(i); want.add(id);
        let s = w.lines.get(id);
        const opt = { color: col(L.color), lineWidth: L.width || 2, lineStyle: L.dash ? LW.LineStyle.Dashed : LW.LineStyle.Solid,
          priceLineVisible: false, lastValueVisible: L.last === true || (L.last !== false && o.kind !== 'candle'), crosshairMarkerVisible: L.marker !== false, title: L.title || '' , ...(L.noScale ? { autoscaleInfoProvider: () => null } : {}) };
        if (!s) { s = c.addLineSeries(opt); w.lines.set(id, s); } else s.applyOptions(opt);
        const d = clean(L.data, true);
        s.setData(d);
        w.ldata.push(d); w.lmaps.push(new Map(d.map(p => [tkey(p.time), p.value])));
      });
      [...w.lines.keys()].forEach(id => { if (!want.has(id)) { c.removeSeries(w.lines.get(id)); w.lines.delete(id); } });
      // entry -> exit segments (a reused pool of 2-point dashed lines)
      const segs = (a.segs || []).filter(s => tnum(s.a.time) < tnum(s.b.time)).slice(-80);
      while (w.segs.length < segs.length) w.segs.push(c.addLineSeries({ lineWidth: 1.5, lineStyle: LW.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null }));
      while (w.segs.length > segs.length) c.removeSeries(w.segs.pop());
      segs.forEach((s, i) => { w.segs[i].applyOptions({ color: col(s.color) }); w.segs[i].setData([{ time: s.a.time, value: s.a.value }, { time: s.b.time, value: s.b.value }]); });
      // markers (on the candles, or the first line)
      const ms = (a.markers || []).map(m => ({ time: m.time, position: m.position || 'aboveBar', shape: m.shape || 'circle', color: col(m.color), text: m.text || '', size: m.size || 1 }))
        .sort((x, y) => tnum(x.time) - tnum(y.time));
      const host2 = w.cs || w.lines.values().next().value;
      if (host2) host2.setMarkers(ms);
      // horizontal levels
      if (w.cs) { w.pls.forEach(p => w.cs.removePriceLine(p)); w.pls = (a.levels || []).filter(l => l.price != null).map(l => w.cs.createPriceLine({ price: l.price, color: col(l.color), lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true, title: l.title || '' })); }
      w.last = a; w.info = a.info;
      const n = w.cs ? w.cdata.length : Math.max(0, ...w.ldata.map(d => d.length));
      w.n = n;
      // the view: a new stock starts on its latest bars; live updates keep the user's zoom, following the right edge
      if (newKey || !before || !n0 || !w.shown) w.view();
      else if (n !== n0) {
        const atEnd = before.to >= n0 - 2;
        if (atEnd) ts.setVisibleLogicalRange({ from: before.from + (n - n0), to: before.to + (n - n0) });
        else ts.setVisibleLogicalRange(before);
      }
      legend(null);
    };
    all.add(w);
    if (!document.querySelector('.oc-attr')) {          // the library's attribution notice and link
      const n = document.createElement('p');
      n.className = 'oc-attr';
      n.style.cssText = 'font:12px Inter,system-ui,sans-serif;color:var(--mu);text-align:center;margin:18px 0 10px';
      n.innerHTML = 'Charts: <a href="https://www.tradingview.com/" target="_blank" rel="noopener" style="color:inherit">TradingView</a> Lightweight Charts™, © TradingView, Inc. (<a href="/static/NOTICE.txt" style="color:inherit">notice</a>)';
      (document.querySelector('main') || document.body).appendChild(n);
    }
    return w;
  }
  // helpers for the pages
  const SMA = (v, n) => { const o = []; let s = 0; v.forEach((x, i) => { s += x; if (i >= n) s -= v[i - n]; o.push(i >= n - 1 ? s / n : null); }); return o; };
  const EMA = (v, n) => { const o = [], k = 2 / (n + 1); let e = null; v.forEach((x, i) => { e = e == null ? x : x * k + e * (1 - k); o.push(i >= n - 1 ? e : null); }); return o; };
  window.OC = { chart, SMA, EMA, dlabel, theme };
})();
