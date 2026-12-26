"use strict";
// Stampede admin page. Plain JS, no libraries, works with no internet.
// Every bit of text from the server goes in through textContent, never as HTML.

// ------------------------------------------------------------------ tiny DOM helpers
const $ = (s, r = document) => r.querySelector(s);
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  add(el, kids);
  return el;
}
function add(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    el.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}
const NS = "http://www.w3.org/2000/svg";
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, v);
  for (const k of kids.flat()) if (k !== null && k !== undefined && k !== false && k !== "") el.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  return el;
}

// ------------------------------------------------------------------ formatting
const fmt = {
  bytes(n, d = 1) {
    if (n === null || n === undefined) return "—";
    const u = ["B", "KB", "MB", "GB", "TB", "PB"];
    let i = 0;
    while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i === 0 ? 0 : d)} ${u[i]}`;
  },
  rate(n) { return n === null || n === undefined ? "—" : fmt.bytes(n) + "/s"; },
  dur(sec) {
    if (sec === null || sec === undefined) return "—";
    sec = Math.max(0, Math.floor(sec));
    const d = Math.floor(sec / 86400), hr = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
    if (d) return `${d}d ${hr}h`;
    if (hr) return `${hr}h ${m}m`;
    if (m) return `${m}m`;
    return `${sec}s`;
  },
  ago(ts) {
    if (!ts) return "—";
    const d = Date.now() / 1000 - ts;
    if (d < 10) return "just now";
    if (d < 90) return `${Math.round(d)} s ago`;
    if (d < 5400) return `${Math.round(d / 60)} min ago`;
    if (d < 172800) return `${Math.round(d / 3600)} h ago`;
    return `${Math.round(d / 86400)} days ago`;
  },
  when(ts) {
    return new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  },
  num(v, d = 0, unit = "") { return v === null || v === undefined ? "—" : `${Number(v).toFixed(d)}${unit}`; },
};

function signalInfo(dbm) {
  if (dbm === null || dbm === undefined) return { bars: 0, label: "No signal", level: "bad" };
  if (dbm >= -55) return { bars: 4, label: "Excellent", level: "ok" };
  if (dbm >= -65) return { bars: 3, label: "Good", level: "ok" };
  if (dbm >= -70) return { bars: 2, label: "Fair", level: "ok" };
  if (dbm >= -80) return { bars: 1, label: "Weak", level: "warn" };
  return { bars: 1, label: "Very weak", level: "bad" };
}
function level(v, warn, bad) {
  if (v === null || v === undefined) return "";
  return v >= bad ? "bad" : v >= warn ? "warn" : "ok";
}

// ------------------------------------------------------------------ API
const state = { status: null, hist: {}, range: "6h", events: [], containers: null, page: "overview", ready: false };
const TH = { temp_warn: 70, temp_bad: 80, disk_warn: 80, disk_bad: 90, mem_warn: 85, mem_bad: 95 };

async function api(path, body) {
  const opts = { credentials: "same-origin", headers: {} };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.headers["X-Stampede"] = "1";
    opts.body = JSON.stringify(body);
  }
  let r;
  try { r = await fetch(path, opts); } catch (e) { return { ok: false, error: "Can't reach the Pi" }; }
  let d;
  try { d = await r.json(); } catch (e) { d = { ok: false, error: `HTTP ${r.status}` }; }
  if (r.status === 401 && path !== "/api/login") showLogin();
  return d;
}

function toast(msg, bad) {
  const t = h("div", { class: "toast" + (bad ? " bad" : "") }, msg);
  document.body.appendChild(t);
  setTimeout(() => t.remove(), bad ? 5000 : 3000);
}

// ------------------------------------------------------------------ charts
function niceTicks(lo, hi, n = 4) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw) || raw;
  const out = [];
  for (let v = Math.floor(lo / step) * step; ; v += step) {
    out.push(+v.toFixed(10));
    if (v >= hi - step * 0.001 || out.length > 12) break;
  }
  return out;
}

/** Line chart. opts: {t, series:[{v, color, label}], fmt, min, max, short, refLines:[{y,cls}]} */
function lineChart(opts) {
  const box = h("div", { class: "chart" + (opts.short ? " short" : "") });
  const tip = h("div", { class: "tip hidden" });
  box.appendChild(tip);
  const draw = () => {
    const W = box.clientWidth, H = box.clientHeight;
    if (!W) return;
    box.querySelector("svg")?.remove();
    const svg = s("svg", { viewBox: `0 0 ${W} ${H}` });
    box.insertBefore(svg, tip);
    const t = opts.t || [];
    const all = opts.series.flatMap(x => x.v).filter(v => v !== null && v !== undefined);
    if (!all.length) {
      svg.appendChild(s("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "empty" }, "No data yet"));
      return;
    }
    let lo = opts.min ?? Math.min(...all), hi = opts.max ?? Math.max(...all);
    if (opts.min === undefined && opts.max === undefined) {
      const flat = hi - lo <= Math.abs(hi) * 0.002;
      const pad = flat ? (Math.abs(hi) * 0.01 || 1) : (hi - lo) * 0.1;
      lo -= pad; hi += pad;
    }
    else if (opts.max === undefined) hi = Math.max(hi * 1.1, lo + 1);
    else if (opts.min === undefined) lo = Math.min(lo - (hi - lo) * 0.1, hi - 1);
    const ticks = niceTicks(lo, hi);
    lo = Math.min(lo, ticks[0]); hi = Math.max(hi, ticks[ticks.length - 1]);
    const L = 52, R = 6, T = 6, B = 18;
    const t0 = opts.start ?? t[0], t1 = opts.end ?? t[t.length - 1];
    const X = v => L + (W - L - R) * ((v - t0) / Math.max(1, t1 - t0));
    const Y = v => T + (H - T - B) * (1 - (v - lo) / (hi - lo || 1));
    const f = opts.fmt || (v => v);
    let labels = ticks.map(v => String(f(v, true)));
    if (new Set(labels).size < labels.length) labels = ticks.map(v => String(f(v, false)));
    ticks.forEach((v, i) => {
      svg.appendChild(s("line", { x1: L, x2: W - R, y1: Y(v), y2: Y(v), class: "grid-l" }));
      svg.appendChild(s("text", { x: L - 6, y: Y(v) + 3, "text-anchor": "end", class: "ax" }, labels[i]));
    });
    const span = t1 - t0;
    for (let i = 0; i <= 3; i++) {
      const tv = t0 + span * (i / 3);
      const d = new Date(tv * 1000);
      const label = span > 2 * 86400 ? d.toLocaleDateString([], { month: "short", day: "numeric" })
        : d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      svg.appendChild(s("text", { x: X(tv), y: H - 3, "text-anchor": i === 0 ? "start" : i === 3 ? "end" : "middle", class: "ax" }, label));
    }
    for (const r of opts.refLines || []) {
      if (r.y > lo && r.y < hi) svg.appendChild(s("line", { x1: L, x2: W - R, y1: Y(r.y), y2: Y(r.y), stroke: r.color, "stroke-dasharray": "4 4", "stroke-width": 1, opacity: .7 }));
    }
    // a gap longer than 3 buckets breaks the line
    const gap = (opts.bucket || 60) * 3;
    for (const ser of opts.series) {
      let d = "", area = "", runStart = null, prevT = null;
      const close = () => { if (runStart !== null) area += `L${X(prevT)},${Y(lo)}L${X(runStart)},${Y(lo)}Z`; };
      ser.v.forEach((v, i) => {
        if (v === null || v === undefined) { close(); runStart = null; prevT = null; return; }
        const jump = prevT !== null && t[i] - prevT > gap;
        if (runStart === null || jump) { if (jump) close(); d += `M${X(t[i])},${Y(v)}`; area += `M${X(t[i])},${Y(v)}`; runStart = t[i]; }
        else { d += `L${X(t[i])},${Y(v)}`; area += `L${X(t[i])},${Y(v)}`; }
        prevT = t[i];
      });
      close();
      if (opts.series.length === 1) svg.appendChild(s("path", { d: area, fill: ser.color, class: "area" }));
      svg.appendChild(s("path", { d, stroke: ser.color, class: "line" }));
    }
    const cross = s("line", { y1: T, y2: H - B, class: "cross", visibility: "hidden" });
    const dots = opts.series.map(ser => s("circle", { r: 3.5, fill: ser.color, visibility: "hidden" }));
    svg.appendChild(cross); dots.forEach(d => svg.appendChild(d));
    const move = ev => {
      const rect = svg.getBoundingClientRect();
      const x = ev.clientX - rect.left;
      let best = -1, bd = Infinity;
      t.forEach((tv, i) => { const dx = Math.abs(X(tv) - x); if (dx < bd) { bd = dx; best = i; } });
      if (best < 0) return;
      const px = X(t[best]);
      cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("visibility", "visible");
      tip.replaceChildren(h("div", { class: "muted" }, fmt.when(t[best])));
      opts.series.forEach((ser, k) => {
        const v = ser.v[best];
        if (v === null || v === undefined) { dots[k].setAttribute("visibility", "hidden"); return; }
        dots[k].setAttribute("cx", px); dots[k].setAttribute("cy", Y(v)); dots[k].setAttribute("visibility", "visible");
        tip.appendChild(h("div", {}, ser.label ? `${ser.label}: ` : "", h("b", {}, f(v))));
      });
      tip.classList.remove("hidden");
      tip.style.left = Math.min(Math.max(px, 70), W - 70) + "px";
      tip.style.top = T + 8 + "px";
    };
    const leave = () => { tip.classList.add("hidden"); cross.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); };
    svg.addEventListener("pointermove", move);
    svg.addEventListener("pointerdown", move);
    svg.addEventListener("pointerleave", leave);
  };
  new ResizeObserver(() => draw()).observe(box);
  return box;
}

/** Up/down strip: one block per stretch of time, red if anything was down in it. */
function upStrip(t, v, start, end, blocks = 72) {
  const strip = h("div", { class: "uptime-strip" });
  const span = (end - start) / blocks;
  const agg = Array.from({ length: blocks }, () => null);
  t.forEach((tv, i) => {
    if (v[i] === null || v[i] === undefined) return;
    const b = Math.min(blocks - 1, Math.max(0, Math.floor((tv - start) / span)));
    agg[b] = agg[b] === null ? v[i] : Math.min(agg[b], v[i]);
  });
  agg.forEach((a, i) => {
    const from = fmt.when(start + i * span);
    strip.appendChild(h("i", { class: a === null ? "none" : a < 1 ? "down" : "", title: from + (a === null ? " · no data" : a < 1 ? " · down" : " · up") }));
  });
  return strip;
}
function upPercent(v) {
  const vals = v.filter(x => x !== null && x !== undefined);
  if (!vals.length) return "—";
  return (100 * vals.reduce((a, b) => a + b, 0) / vals.length).toFixed(vals.every(x => x === 1) ? 0 : 1) + "% up";
}

// ------------------------------------------------------------------ building blocks
const card = (title, right, ...body) => h("div", { class: "card" }, h("h3", {}, title, right ? h("span", { class: "right" }, right) : null), body);
const kv = rows => h("dl", { class: "kv" }, rows.filter(Boolean).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
const pill = (lvl, text) => h("span", { class: "pill " + lvl }, h("span", { class: "dot " + lvl }), text);
const dot = lvl => h("span", { class: "dot " + (lvl || "") });
function meter(pct, lvl) {
  const i = h("i", { class: lvl || "" });
  i.style.width = Math.max(0, Math.min(100, pct || 0)) + "%";
  return h("div", { class: "meter" }, i);
}
function bars(dbm) {
  const si = signalInfo(dbm);
  return h("span", { class: "bars " + si.level }, [1, 2, 3, 4].map(n => h("i", { class: n <= si.bars ? "on" : "" })));
}
const big = (val, unit, cls) => h("div", { class: "big " + (cls ? cls + "-t" : "") }, val, unit ? h("small", {}, unit) : null);
function chartCard(title, chart, legend) {
  return h("div", { class: "card" }, h("h3", {}, title, legend ? h("span", { class: "right" }, legend) : null), chart);
}
function legend(items) {
  return h("span", { class: "legend" }, items.map(([c, l]) => { const i = h("i"); i.style.background = c; return h("span", {}, i, l); }));
}
const C = { a: "var(--c1)", b: "var(--c2)", c: "var(--c3)", d: "var(--c4)", warn: "var(--warn)", bad: "var(--bad)" };

function nasLevel(n, st) { return st && st.maintenance ? "maint" : n.state === "mounted" ? "ok" : "bad"; }
function ncLevel(nc, st) {
  if (st && st.maintenance) return "maint";
  const c = (nc.container || {}).state;
  if (c !== "running") return "bad";
  if (!(nc.http || {}).answering) return "bad";
  if ((nc.http || {}).maintenance) return "warn";
  return "ok";
}
function areaLevel(st, area) {
  const ps = (st.problems || []).filter(p => p.area === area || (area === "pi" && p.area === "power"));
  if (ps.some(p => p.level === "bad")) return "bad";
  if (ps.length) return "warn";
  if ((area === "nas" || area === "nextcloud") && st.maintenance) return "maint";
  return "ok";
}
const MAINT_KIND = { upgrade: "before an upgrade", emergency: "after an emergency detach" };

/** Buttons for slow actions: show what's happening while the agent works. */
function slowButton(label, cls, workingText, action, confirmOpts) {
  const b = h("button", { class: "btn " + cls, type: "button" }, label);
  const go = async () => {
    b.disabled = true;
    b.replaceChildren(h("span", { class: "spin" }), workingText);
    await act(action);
    b.disabled = false;
    b.replaceChildren(label);
  };
  // close the confirmation right away; the button itself shows the progress
  b.addEventListener("click", () => confirmOpts ? confirmBox({ ...confirmOpts, onOk: () => { go(); } }) : go());
  return b;
}
function onlineButton(small) {
  return slowButton("Bring back online", "primary" + (small ? " small" : ""), "Mounting, starting Nextcloud… (up to 2 min)", "online");
}

// ------------------------------------------------------------------ action helpers
async function act(action, target, confirm) {
  const r = await api("/api/action", { action, target, confirm });
  if (r.ok) toast(r.message || "Done"); else toast(r.error || "Failed", true);
  await refreshStatus();
  if (state.page === "docker") loadContainers();
  return r;
}
function confirmBox({ title, text, typeToConfirm, button, danger, onOk }) {
  const input = typeToConfirm ? h("input", { placeholder: typeToConfirm, autocomplete: "off", autocapitalize: "off", spellcheck: "false" }) : null;
  const ok = h("button", { class: "btn " + (danger ? "danger solid" : "primary"), type: "button", disabled: typeToConfirm ? true : null }, button);
  const bg = h("div", { class: "modal-bg" });
  const close = () => bg.remove();
  if (input) input.addEventListener("input", () => { ok.disabled = input.value !== typeToConfirm; });
  ok.addEventListener("click", async () => { ok.disabled = true; await onOk(input ? input.value : undefined); close(); });
  bg.addEventListener("click", e => { if (e.target === bg) close(); });
  bg.appendChild(h("div", { class: "modal" }, h("h3", {}, title), h("p", {}, text), input,
    h("div", { class: "btns" }, h("button", { class: "btn", type: "button", onclick: close }, "Cancel"), ok)));
  document.body.appendChild(bg);
  (input || ok).focus();
}

// ------------------------------------------------------------------ pages
const ICONS = {
  overview: "M3 13h8V3H3zm0 8h8v-6H3zm10 0h8V11h-8zm0-18v6h8V3z",
  network: "M2 9a15 15 0 0 1 20 0M5 12.5a10 10 0 0 1 14 0M8.5 16a5 5 0 0 1 7 0M12 19.5h.01",
  nas: "M4 4h16v6H4zM4 14h16v6H4zM8 7h.01M8 17h.01",
  nextcloud: "M7 18a5 5 0 1 1 1-9.9A6 6 0 0 1 19.5 10 4 4 0 0 1 18 18z",
  pi: "M6 6h12v12H6zM9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4",
  docker: "M3 12h18l-1 4a7 7 0 0 1-7 5H8a5 5 0 0 1-5-5zM6 8h3v3H6zM10 8h3v3h-3zM10 4h3v3h-3zM14 8h3v3h-3z",
  events: "M4 6h16M4 12h16M4 18h10",
};
function icon(id) {
  return s("svg", { viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round" }, s("path", { d: ICONS[id] }));
}

const PAGES = [
  { id: "overview", label: "Overview", charts: true, area: null },
  { id: "network", label: "Network", charts: true, area: "network" },
  { id: "nas", label: "NAS", charts: true, area: "nas" },
  { id: "nextcloud", label: "Nextcloud", charts: true, area: "nextcloud" },
  { id: "pi", label: "Pi", charts: true, area: "pi" },
  { id: "docker", label: "Docker", charts: false, area: null },
  { id: "events", label: "Events", charts: false, area: null },
];

// ---- Overview
function overviewCards(st) {
  const probs = st.problems || [];
  const onlyMaint = probs.length && probs.every(p => p.area === "maintenance");
  const lvl = onlyMaint ? "maint" : st.overall;
  const head = { ok: ["💠", "All systems operational", "All monitored services are healthy."],
    maint: ["🛠️", "Maintenance mode", "Nextcloud and the share are down on purpose. Everything else is fine."],
    warn: ["⚠️", "Attention required", "One or more monitored services report a warning."],
    bad: ["🚨", "Something needs attention", "Your NAS isn't fully working right now."] }[lvl];
  const banner = h("div", { class: "banner " + lvl }, h("span", { class: "ico" }, head[0]),
    h("div", {}, h("h3", {}, head[1]), h("div", { class: "muted" }, head[2]),
      probs.length ? h("ul", {}, probs.map(p => p.area === "maintenance"
        ? h("li", {}, dot("maint"), p.text, (st.actions || {}).maintenance ? onlineButton(true) : null)
        : h("li", {}, dot(p.level), p.text))) : null));

  const net = st.network || {}, wifi = net.wifi, nas = st.nas || {}, nc = st.nextcloud || {}, pi = st.pi || {}, boot = st.boot || {};
  const ts = net.tailscale || {};
  let netCard;
  if (net.kind === "wifi" && wifi) {
    const si = signalInfo(wifi.connected ? wifi.signal_dbm : null);
    netCard = card("WiFi", pill(areaLevel(st, "network"), wifi.connected ? "Connected" : "Down"),
      big(h("span", {}, bars(wifi.connected ? wifi.signal_dbm : null), si.label)),
      kv([["Signal", wifi.connected ? fmt.num(wifi.signal_dbm, 0, " dBm") : "—"], ["Network", wifi.ssid || "—"], ["Address", net.ip || "—"],
        ["Tailscale", h("span", { class: ts.state === "connected" ? "ok-t" : "warn-t" }, ts.state || "—")]]));
  } else {
    netCard = card("Network", pill(areaLevel(st, "network"), net.iface ? "Wired" : "Down"), big(net.ip || "—"),
      kv([["Interface", net.iface || "—"], ["Tailscale", ts.state || "—"]]));
  }
  const u = nas.usage;
  const nasCard = card("NAS share", pill(nasLevel(nas, st), st.maintenance ? "maintenance" : nas.state),
    u ? big(fmt.bytes(u.free), "free")
      : st.maintenance ? big("Unmounted", null, "maint")
      : big(nas.state === "stale" ? "Stuck" : "Offline", null, "bad"),
    u ? meter(u.percent, level(u.percent, 80, 90)) : null,
    kv([["Used", u ? `${fmt.bytes(u.used)} (${fmt.num(u.percent, 0, "%")})` : "—"],
      ["LinkStation", nas.reachable ? h("span", { class: "ok-t" }, nas.ping_ms !== null && nas.ping_ms !== undefined ? fmt.num(nas.ping_ms, 1, " ms") : "answering") : h("span", { class: "bad-t" }, "not answering")]]));
  const http = nc.http || {}, cont = nc.container || {};
  const ncCard = card("Nextcloud", pill(ncLevel(nc, st), st.maintenance && !http.answering ? "paused" : cont.state || "unknown"),
    big(http.answering ? "Online" : st.maintenance ? "Paused" : "Offline", null, http.answering ? "ok" : st.maintenance ? "maint" : "bad"),
    kv([["Version", http.version || "—"], ["Response", http.answering ? fmt.num(http.ms, 0, " ms") : "—"], ["Memory", fmt.bytes(nc.mem)],
      (nc.updates || {}).server ? ["Update", h("span", { class: "warn-t" }, nc.updates.server + " available")] : null]));
  const tl = level(pi.temp, TH.temp_warn, TH.temp_bad), ml = level((pi.mem || {}).percent, TH.mem_warn, TH.mem_bad);
  const piCard = card("Pi", pill(areaLevel(st, "pi"), areaLevel(st, "pi") === "ok" ? "Healthy" : "Check"),
    big(fmt.num(pi.temp, 1), "°C", tl),
    kv([["CPU", fmt.num(pi.cpu, 0, "%")], ["Memory", `${fmt.num((pi.mem || {}).percent, 0, "%")} of ${fmt.bytes((pi.mem || {}).total, 0)}`],
      ["SSD", `${fmt.num((pi.disk || {}).percent, 0, "%")} used`],
      ["Up for", boot.last_boot_clean === false ? h("span", { class: "warn-t" }, `${fmt.dur(pi.uptime)} (after power cut)`) : fmt.dur(pi.uptime)]]));
  return [banner, h("div", { class: "grid overview" }, netCard, nasCard, ncCard, piCard)];
}
function overviewCharts(H) {
  const S = H.series;
  return h("div", { class: "grid wide" },
    chartCard("WiFi signal", lineChart({ ...base(H), series: [{ v: S.wifi_dbm, color: C.b, label: "Signal" }], fmt: (v, ax) => ax ? v : `${v.toFixed(0)} dBm`, refLines: [{ y: -70, color: "var(--warn)" }] })),
    chartCard("CPU temperature", lineChart({ ...base(H), series: [{ v: S.temp, color: C.a, label: "Temp" }], fmt: (v, ax) => ax ? v + "°" : `${v.toFixed(1)} °C` })),
    h("div", { class: "card" },
      h("h3", {}, "NAS reachable", h("span", { class: "right" }, upPercent(S.nas_up))), upStrip(S.t, S.nas_up, H.start, H.end),
      h("h3", { class: "pad-top" }, "Nextcloud answering", h("span", { class: "right" }, upPercent(S.nc_up))), upStrip(S.t, S.nc_up, H.start, H.end)),
    chartCard("CPU usage", lineChart({ ...base(H), series: [{ v: S.cpu, color: C.c, label: "CPU" }], min: 0, max: 100, fmt: (v, ax) => ax ? v + "%" : `${v.toFixed(1)}%` })));
}
const base = H => ({ t: H.series.t, start: H.start, end: H.end, bucket: H.bucket });

// ---- Network
function networkCards(st) {
  const net = st.network || {}, wifi = net.wifi || {}, ts = net.tailscale || {};
  const out = [];
  if (net.kind === "wifi") {
    const si = signalInfo(wifi.connected ? wifi.signal_dbm : null);
    const band = wifi.freq_mhz ? (wifi.freq_mhz > 5900 ? "6 GHz" : wifi.freq_mhz > 4900 ? "5 GHz" : "2.4 GHz") : "—";
    out.push(card("WiFi", pill(wifi.connected ? si.level : "bad", wifi.connected ? si.label : "Disconnected"),
      big(h("span", {}, bars(wifi.connected ? wifi.signal_dbm : null), wifi.connected ? fmt.num(wifi.signal_dbm, 0) : "—"), "dBm"),
      kv([["Network", wifi.ssid || "—"], ["Band", band], ["Link speed", fmt.num(wifi.tx_mbit, 0, " Mbit/s")],
        ["Link quality", wifi.quality !== undefined ? `${wifi.quality}/70` : "—"], ["Access point", wifi.bssid || "—"]]),
      wifi.connected && wifi.signal_dbm <= -70 ? h("div", { class: "hint" },
        "For reference, -50 is great, -67 is fine for streaming, -70 and lower is where drops start. Moving the Pi closer to the Slate, or running a cable to it, fixes this for good.") : null));
  }
  out.push(card("Address", null, big(net.ip || "—"), kv([["Interface", net.iface || "—"], ["Type", net.kind || "—"], ["Gateway", net.gateway || "—"]])));
  out.push(card("Traffic", null,
    kv([["Down now", fmt.rate(net.rx_bps)], ["Up now", fmt.rate(net.tx_bps)], ["Down since boot", fmt.bytes(net.rx_total)], ["Up since boot", fmt.bytes(net.tx_total)]])));
  out.push(card("Tailscale", pill(ts.state === "connected" ? "ok" : ts.state === "not installed" ? "" : "warn", ts.state || "—"),
    big(ts.ip || "—"), h("div", { class: "muted" }, "Remote access from anywhere on your tailnet")));
  const wifiEv = state.events.filter(e => e.kind === "wifi").slice(0, 6);
  out.push(h("div", { class: "span2" }, card("Recent WiFi drops", null, wifiEv.length ? wifiEv.map(evRow) : h("div", { class: "muted" }, "None logged yet."))));
  return h("div", { class: "grid" }, out);
}
function networkCharts(H) {
  const S = H.series;
  return h("div", { class: "grid wide" },
    chartCard("Signal strength", lineChart({ ...base(H), series: [{ v: S.wifi_dbm, color: C.b, label: "Signal" }], fmt: (v, ax) => ax ? v : `${v.toFixed(0)} dBm`, refLines: [{ y: -70, color: "var(--warn)" }, { y: -80, color: "var(--bad)" }] })),
    chartCard("Link speed", lineChart({ ...base(H), series: [{ v: S.wifi_mbit, color: C.d, label: "Speed" }], min: 0, fmt: (v, ax) => ax ? v : `${v.toFixed(0)} Mbit/s` })),
    chartCard("Traffic", lineChart({ ...base(H), series: [{ v: S.rx_bps, color: C.c, label: "Down" }, { v: S.tx_bps, color: C.a, label: "Up" }], min: 0, fmt: (v, ax) => ax ? fmt.bytes(v, 0) : fmt.rate(v) }),
      legend([[C.c, "Down"], [C.a, "Up"]])));
}

// ---- NAS
function nasCards(st) {
  const n = st.nas || {}, u = n.usage, A = st.actions || {}, M = st.maintenance;
  const btn = A.remount && !M ? h("div", { class: "btns" }, h("button", { class: "btn" + (n.state === "mounted" ? "" : " primary"), type: "button",
    onclick: e => { e.target.disabled = true; act("remount").finally(() => { e.target.disabled = false; }); } },
    n.state === "stale" ? "Force remount" : n.state === "mounted" ? "Remount (check)" : "Mount share")) : null;
  const cards = [
    card("Share", pill(nasLevel(n, st), M ? "maintenance" : n.state), big(n.mount || "—"),
      kv([["Source", n.source || "—"], ["Type", n.fstype ? `${n.fstype}${n.smb_version ? " · SMB " + n.smb_version : ""}` : "—"]]),
      n.state === "stale" && !M ? h("div", { class: "hint" }, "The share is still mounted but has stopped answering. That usually means the LinkStation or the WiFi blipped. Force remount detaches it and mounts it again.") : null,
      n.fstab_hint ? h("div", { class: "hint" }, "💡 ", n.fstab_hint) : null, btn),
    card("Space", null, big(u ? fmt.bytes(u.free) : "—", u ? "free" : ""), u ? meter(u.percent, level(u.percent, 80, 90)) : null,
      kv([["Used", u ? fmt.bytes(u.used) : "—"], ["Total", u ? fmt.bytes(u.total) : "—"], ["Full", u ? fmt.num(u.percent, 1, "%") : "—"]])),
    card("LinkStation", pill(n.reachable ? "ok" : "bad", n.reachable ? "Answering" : "Not answering"),
      big(fmt.num(n.ping_ms, 1), n.ping_ms !== null && n.ping_ms !== undefined ? "ms" : ""),
      kv([["Address", n.host || "—"], ["Ping", n.ping_ms !== null && n.ping_ms !== undefined ? "replies" : "no reply"],
        ["File sharing (SMB)", n.smb_open ? h("span", { class: "ok-t" }, "open") : h("span", { class: "bad-t" }, "closed")]])),
  ];
  if (A.maintenance) cards.push(maintenanceCard(st));
  const out = [h("div", { class: "grid" }, cards)];
  if (A.maintenance) out.push(h("div", { class: "card danger-zone" }, h("h3", {}, "Danger zone"),
    h("div", { class: "muted" }, "Emergency detach lazily unmounts the share, for when it's stuck or the NAS can't be reached (like in GhostAP's AP mode). Nextcloud is left alone. Use it before running apt or installers while the share is unreachable, so they can't freeze the Pi."),
    h("div", { class: "btns" }, slowButton("Emergency detach", "danger", "Detaching…", "detach", {
      title: "Detach the NAS share?", text: "Nextcloud won't see the photos until you bring it back online.", button: "Detach", danger: true }))));
  return out;
}
function maintenanceCard(st) {
  const M = st.maintenance;
  if (!M) {
    return card("Maintenance", pill("ok", "Off"),
      h("div", {}, "Before an upgrade that includes NetworkManager, take the share down safely: this stops Nextcloud, then unmounts the share."),
      h("div", { class: "btns" }, slowButton("Prepare for upgrade", "", "Stopping Nextcloud, unmounting…", "prepare", {
        title: "Prepare for upgrade?", text: "Nextcloud will be offline until you bring it back online (or reboot).", button: "Prepare" })),
      h("div", { class: "muted pad-top" }, "From the terminal: stampede nas prepare"));
  }
  return card("Maintenance", pill("maint", "On"),
    big(fmt.dur(Date.now() / 1000 - M.since), "so far", "maint"),
    kv([["Started", fmt.when(M.since)], ["Why", MAINT_KIND[M.mode] || M.mode], ["By", M.who || "—"]]),
    h("div", { class: "hint" }, M.mode === "upgrade"
      ? "Nextcloud is stopped and the share is unmounted. Run your upgrade, then bring it back online. A reboot also ends maintenance."
      : "The share is detached. Bring it back online once the NAS is reachable again, or reboot."),
    h("div", { class: "btns" }, onlineButton(false)),
    h("div", { class: "muted pad-top" }, "From the terminal: stampede nas online"));
}
function nasCharts(H) {
  const S = H.series;
  return h("div", { class: "grid wide" },
    chartCard("Ping to LinkStation", lineChart({ ...base(H), series: [{ v: S.nas_ms, color: C.b, label: "Ping" }], min: 0, fmt: (v, ax) => ax ? v : `${v.toFixed(1)} ms` })),
    h("div", { class: "card" },
      h("h3", {}, "LinkStation answering", h("span", { class: "right" }, upPercent(S.nas_up))), upStrip(S.t, S.nas_up, H.start, H.end),
      h("h3", { class: "pad-top" }, "Share mounted", h("span", { class: "right" }, upPercent(S.nas_mounted))), upStrip(S.t, S.nas_mounted, H.start, H.end)),
    chartCard("Space used", lineChart({ ...base(H), series: [{ v: S.nas_used, color: C.a, label: "Used" }], fmt: (v, ax) => fmt.bytes(v, ax ? 1 : 2) })));
}

// ---- Nextcloud
function nextcloudCards(st) {
  const nc = st.nextcloud || {}, c = nc.container || {}, http = nc.http || {}, up = nc.updates || {}, A = st.actions || {};
  const started = c.started_at && !c.started_at.startsWith("0001") ? Date.parse(c.started_at) / 1000 : null;
  return h("div", { class: "grid" },
    card("Container", pill(c.state === "running" ? "ok" : "bad", c.state || "unknown"), big(nc.name || "nextcloud"),
      kv([["Image", c.image || "—"], ["Up for", started && c.state === "running" ? fmt.dur(Date.now() / 1000 - started) : "—"],
        ["Restarts", String(c.restart_count ?? "—")], ["Health check", c.health || "none"], ["Memory", fmt.bytes(nc.mem)],
        c.oom_killed ? ["Out of memory", h("span", { class: "bad-t" }, "was killed")] : null]),
      A.docker ? h("div", { class: "btns" },
        c.state === "running"
          ? h("button", { class: "btn", type: "button", onclick: () => confirmBox({ title: "Restart Nextcloud?", text: "Uploads in progress will fail and the app will be offline for about 30 seconds.", button: "Restart", onOk: () => act("restart", nc.name) }) }, "Restart")
          : h("button", { class: "btn primary", type: "button", onclick: () => act("start", nc.name) }, "Start")) : null),
    card("Web page", pill(http.answering ? (http.maintenance ? "warn" : "ok") : "bad", http.answering ? (http.maintenance ? "Maintenance" : "Answering") : "Not answering"),
      big(http.answering ? fmt.num(http.ms, 0) : "—", http.answering ? "ms" : ""),
      kv([["Version", http.version || "—"], ["HTTP code", http.code ? String(http.code) : "—"], ["Maintenance mode", http.answering ? (http.maintenance ? "on" : "off") : "—"]])),
    card("Updates", null,
      up.error ? h("div", { class: "bad-t" }, up.error)
        : big(up.server ? up.server : up.checked_at ? "Up to date" : "Not checked yet", null, up.server ? "warn" : up.checked_at ? "ok" : ""),
      up.apps && up.apps.length ? kv(up.apps.map(a => [a.app, a.version])) : null,
      h("div", { class: "muted pad-top" }, up.checked_at ? `Checked ${fmt.ago(up.checked_at)}` : ""),
      h("div", { class: "btns" }, h("button", { class: "btn small", type: "button", onclick: () => act("check_updates") }, "Check now"))));
}
function nextcloudCharts(H) {
  const S = H.series;
  return h("div", { class: "grid wide" },
    chartCard("Response time", lineChart({ ...base(H), series: [{ v: S.nc_ms, color: C.c, label: "Response" }], min: 0, fmt: (v, ax) => ax ? v : `${v.toFixed(0)} ms` })),
    h("div", { class: "card" }, h("h3", {}, "Answering", h("span", { class: "right" }, upPercent(S.nc_up))), upStrip(S.t, S.nc_up, H.start, H.end)),
    chartCard("Container memory", lineChart({ ...base(H), series: [{ v: S.nc_mem, color: C.d, label: "Memory" }], min: 0, fmt: (v, ax) => fmt.bytes(v, ax ? 0 : 1) })));
}

// ---- Pi
function piCards(st) {
  const pi = st.pi || {}, m = pi.mem || {}, d = pi.disk || {}, thr = pi.throttled || {}, A = st.actions || {}, boot = st.boot || {};
  const flags = thr.flags || [];
  const cards = [
    card("CPU", null, big(fmt.num(pi.cpu, 0), "%"), meter(pi.cpu, level(pi.cpu, 75, 90)),
      kv([["Speed", fmt.num(pi.freq_mhz, 0, " MHz")], ["Load (1/5/15 min)", (pi.load || []).map(x => x.toFixed(2)).join("  ") || "—"]])),
    card("Temperature", null, big(fmt.num(pi.temp, 1), "°C", level(pi.temp, TH.temp_warn, TH.temp_bad)), meter((pi.temp || 0) / 85 * 100, level(pi.temp, TH.temp_warn, TH.temp_bad)),
      h("div", { class: "muted pad-top" }, "The Pi starts slowing itself down at 80 °C.")),
    card("Memory", null, big(fmt.bytes(m.used), `of ${fmt.bytes(m.total, 0)}`), meter(m.percent, level(m.percent, TH.mem_warn, TH.mem_bad)),
      kv([["Used", fmt.num(m.percent, 0, "%")], ["Swap", m.swap_total ? `${fmt.bytes(m.swap_used)} of ${fmt.bytes(m.swap_total, 0)}` : "none"]])),
    card("SSD", null, big(fmt.bytes(d.free), "free"), meter(d.percent, level(d.percent, TH.disk_warn, TH.disk_bad)),
      kv([["Used", `${fmt.bytes(d.used)} (${fmt.num(d.percent, 0, "%")})`], ["Size", fmt.bytes(d.total, 0)]])),
    card("Power", pill(thr.value & 1 ? "bad" : flags.length ? "warn" : "ok", thr.value === null || thr.value === undefined ? "unknown" : flags.length ? "Issues" : "Steady"),
      flags.length ? h("ul", { class: "muted" }, flags.map(f => h("li", {}, f))) : h("div", { class: "muted" }, thr.value === null || thr.value === undefined ? "vcgencmd not available" : "No under-voltage or throttling since boot."),
      flags.length ? h("div", { class: "hint" }, "Under-voltage usually means the power supply or cable is too weak. The Argon ONE plus an SSD wants a proper 3 A (official) supply.") : null),
    card("System", null, kv([["Name", st.hostname], ["Board", pi.model || "—"], ["OS", pi.os || "—"], ["Stampede", st.version]])),
    card("Uptime", null, big(fmt.dur(pi.uptime)),
      kv([["Last start", boot.last_boot_clean === true ? h("span", { class: "ok-t" }, "clean shutdown") : boot.last_boot_clean === false ? h("span", { class: "warn-t" }, "power cut / crash") : "—"],
        ["Restarts (30 days)", String(boot.boots_30d ?? "—")],
        ["Power cuts (30 days)", h("span", { class: boot.unclean_30d ? "warn-t" : "" }, String(boot.unclean_30d ?? "—"))]]),
      boot.unclean_30d ? h("div", { class: "hint" }, "Cutting power (like the smart plug trick) works, but every hard cut is a small risk to the SSD. Use Reboot below when the Pi is still reachable.") : null),
  ];
  const grid = h("div", { class: "grid" }, cards);
  if (!A.reboot) return grid;
  const dz = h("div", { class: "card danger-zone" }, h("h3", {}, "Danger zone"),
    h("div", { class: "muted" }, "Restarts the whole Pi. Nextcloud and the NAS share will be offline for a minute or two."),
    h("div", { class: "btns" }, h("button", { class: "btn danger", type: "button", onclick: () => confirmBox({
      title: "Reboot the Pi?", text: `Type ${st.hostname} to confirm.`, typeToConfirm: st.hostname, button: "Reboot", danger: true,
      onOk: v => act("reboot", null, v) }) }, "Reboot Pi")));
  return [grid, dz];
}
function piCharts(H) {
  const S = H.series;
  return h("div", { class: "grid wide" },
    chartCard("CPU usage", lineChart({ ...base(H), series: [{ v: S.cpu, color: C.c, label: "CPU" }], min: 0, max: 100, fmt: (v, ax) => ax ? v + "%" : `${v.toFixed(1)}%` })),
    chartCard("Temperature", lineChart({ ...base(H), series: [{ v: S.temp, color: C.a, label: "Temp" }], fmt: (v, ax) => ax ? v + "°" : `${v.toFixed(1)} °C`, refLines: [{ y: 80, color: "var(--bad)" }] })),
    chartCard("Memory", lineChart({ ...base(H), series: [{ v: S.mem_pct, color: C.d, label: "Memory" }], min: 0, max: 100, fmt: (v, ax) => ax ? v + "%" : `${v.toFixed(1)}%` })),
    chartCard("Load average", lineChart({ ...base(H), series: [{ v: S.load1, color: C.b, label: "Load" }], min: 0, fmt: (v, ax) => ax ? v : v.toFixed(2) })));
}

// ---- Docker
function dockerPage(st) {
  const A = st ? st.actions || {} : {};
  if (state.containers === null) return card("Containers", null, h("div", { class: "muted" }, "Loading…"));
  if (state.containers.error) return card("Containers", null, h("div", { class: "bad-t" }, state.containers.error));
  const rows = state.containers.map(c => {
    const running = c.state === "running";
    const btns = A.docker ? h("div", { class: "btns" }, running
      ? [h("button", { class: "btn small", type: "button", onclick: () => confirmBox({ title: `Restart ${c.name}?`, text: "It will be briefly offline.", button: "Restart", onOk: () => act("restart", c.name) }) }, "Restart"),
         h("button", { class: "btn small danger", type: "button", onclick: () => confirmBox({ title: `Stop ${c.name}?`, text: "It stays off until you start it again.", button: "Stop", danger: true, onOk: () => act("stop", c.name) }) }, "Stop")]
      : h("button", { class: "btn small primary", type: "button", onclick: () => act("start", c.name) }, "Start")) : null;
    return h("div", { class: "ctr" },
      h("div", { class: "ctr-head" }, h("b", {}, c.name), pill(running ? "ok" : "bad", c.state)),
      kv([["Image", c.image], ["Ports", c.ports.join(", ") || "none"], ["Status", c.status]]), btns);
  });
  return card("Containers", h("button", { class: "btn small", type: "button", onclick: loadContainers }, "Refresh"),
    rows.length ? rows : h("div", { class: "muted" }, "No containers."));
}

// ---- Events
function evRow(e) {
  const lvl = e.level === "info" ? "" : e.level;
  return h("div", { class: "ev" }, dot(lvl), h("div", {}, h("div", {}, e.message),
    h("div", { class: "kind" }, `${fmt.when(e.ts)} · ${fmt.ago(e.ts)} · ${e.kind}`)));
}
let evFilter = "all";
function eventsPage() {
  const list = state.events.filter(e => evFilter === "all" || (e.level === "bad" || e.level === "warn"));
  const seg = h("span", { class: "seg" }, [["all", "All"], ["problems", "Problems"]].map(([k, l]) =>
    h("button", { type: "button", class: evFilter === k ? "on" : "", onclick: () => { evFilter = k; renderPage(); } }, l)));
  return card("Event log", seg, list.length ? list.map(evRow) : h("div", { class: "muted" }, "Nothing logged yet."));
}

// ------------------------------------------------------------------ page plumbing
const RENDER = {
  overview: [overviewCards, overviewCharts], network: [networkCards, networkCharts], nas: [nasCards, nasCharts],
  nextcloud: [nextcloudCards, nextcloudCharts], pi: [piCards, piCharts], docker: [dockerPage, null], events: [eventsPage, null],
};
const topEl = h("div"), chartEl = h("div");

function renderNav() {
  const st = state.status;
  $("#nav").replaceChildren(...PAGES.map(p => h("li", {}, h("button", { type: "button", class: p.id === state.page ? "on" : "",
    onclick: () => go(p.id) }, icon(p.id), p.label, st && p.area ? dot(areaLevel(st, p.area)) : null))));
}
function renderTop() {
  const st = state.status;
  const f = RENDER[state.page][0];
  if (!st && state.page !== "events" && state.page !== "docker") { topEl.replaceChildren(card("Waiting for data", null, h("div", { class: "muted" }, "Loading…"))); return; }
  topEl.replaceChildren(...[f(st)].flat());
}
function renderCharts() {
  const f = RENDER[state.page][1];
  const H = state.hist[state.range];
  if (!f) { chartEl.replaceChildren(); return; }
  if (!H) { chartEl.replaceChildren(h("div", { class: "muted" }, "Loading history…")); return; }
  chartEl.replaceChildren(f(H));
}
function renderRange() {
  const slot = $("#range-slot");
  if (!PAGES.find(p => p.id === state.page).charts) { slot.replaceChildren(); return; }
  slot.replaceChildren(h("span", { class: "seg" }, ["1h", "6h", "24h", "7d", "30d"].map(r =>
    h("button", { type: "button", class: r === state.range ? "on" : "", onclick: () => { state.range = r; renderRange(); loadHistory(); } }, r))));
}
function renderPage() {
  $("#title").textContent = PAGES.find(p => p.id === state.page).label;
  renderNav(); renderRange(); renderTop(); renderCharts();
  $("#page").replaceChildren(topEl, chartEl);
}
function go(id) {
  state.page = id;
  location.hash = id;
  $("#side").classList.remove("open");
  renderPage();
  if (id === "docker") loadContainers();
  if (id === "events" || id === "network") loadEvents();
  if (PAGES.find(p => p.id === id).charts) loadHistory();
  window.scrollTo(0, 0);
}

function updatedLabel() {
  const st = state.status;
  const el = $("#updated");
  if (!st) { el.textContent = ""; return; }
  const age = Date.now() / 1000 - st.ts;
  el.textContent = age > 30 ? `⚠ data is ${fmt.dur(age)} old (is the agent running?)` : `Updated ${fmt.ago(st.ts)}`;
  el.className = age > 30 ? "sub stale-note" : "sub";
}

async function refreshStatus() {
  const r = await api("/api/status");
  if (!r.ok) { $("#updated").textContent = r.error || "Can't load status"; $("#updated").className = "sub stale-note"; return; }
  if (!r.status || !r.status.ts) { $("#updated").textContent = "Agent is starting…"; return; }
  state.status = r.status;
  $("#brand-host").textContent = r.status.hostname;
  $("#foot-ver").textContent = "Stampede " + r.status.version;
  document.title = `${r.status.overall === "ok" ? "" : r.status.overall === "bad" ? "🔴 " : "🟡 "}Stampede · ${r.status.hostname}`;
  renderNav();
  if (!document.querySelector(".modal-bg")) renderTop();
  updatedLabel();
}
async function loadHistory() {
  const r = await api("/api/history?range=" + state.range);
  if (r.ok) { state.hist[state.range] = r.history; renderCharts(); }
}
async function loadEvents() {
  const r = await api("/api/events?limit=300");
  if (r.ok) { state.events = r.events; if (state.page === "events" || state.page === "network") renderTop(); }
}
async function loadContainers() {
  const r = await api("/api/containers");
  state.containers = r.ok ? r.containers : { error: r.error || "Can't list containers" };
  if (state.page === "docker") renderTop();
}

// ------------------------------------------------------------------ login / startup
let timers = [];
function showLogin(msg) {
  timers.forEach(clearInterval); timers = [];
  $("#app").classList.add("hidden");
  $("#login").classList.remove("hidden");
  if (msg) $("#login-err").textContent = msg;
  $("#pw").focus();
}
function showApp() {
  $("#login").classList.add("hidden");
  $("#app").classList.remove("hidden");
  const want = location.hash.slice(1);
  go(PAGES.find(p => p.id === want) ? want : "overview");
  refreshStatus();
  timers.forEach(clearInterval);
  timers = [
    setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000),
    setInterval(() => { if (!document.hidden && PAGES.find(p => p.id === state.page).charts) loadHistory(); }, 60000),
    setInterval(() => { if (!document.hidden && (state.page === "events" || state.page === "network")) loadEvents(); }, 30000),
    setInterval(updatedLabel, 1000),
  ];
}

$("#login-form").addEventListener("submit", async e => {
  e.preventDefault();
  $("#login-err").textContent = "";
  const r = await api("/api/login", { password: $("#pw").value });
  if (r.ok) { $("#pw").value = ""; showApp(); } else $("#login-err").textContent = r.error || "Sign-in failed";
});
$("#logout").addEventListener("click", async () => { await api("/api/logout", {}); showLogin(); });
$("#menu").addEventListener("click", () => $("#side").classList.toggle("open"));
document.addEventListener("visibilitychange", () => { if (!document.hidden && !$("#app").classList.contains("hidden")) { refreshStatus(); } });

(async () => {
  const r = await api("/api/session");
  if (r.authed) showApp();
  else showLogin(r.has_password === false ? "No password set yet. On the Pi run: sudo stampede password" : "");
})();
