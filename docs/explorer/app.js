/* ARGUS Code Explorer: system map -> parts -> modules -> files, plus step-by-step flows.
   Data: data.js (built from spec.json by build.py). No libraries: opens offline from file://. */
"use strict";
const D = window.ARGUS_CODEMAP;
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const PART = Object.fromEntries(D.parts.map((p) => [p.id, p]));
const EXT = Object.fromEntries(D.externals.map((e) => [e.id, e]));
const ZONE_COLOR = { outside: "#868e96", laptop: "#5b8def", hyperstack: "#be4bdb", aws: "#f76707" };
const PART_W = 250, PART_H = 118, EXT_W = 180, EXT_H = 74;

/* ---------- code links ---------- */
const target = $("#target");
target.value = localStorage.getItem("argus-target") || (location.protocol === "file:" ? "vscode" : "github");
target.onchange = () => localStorage.setItem("argus-target", target.value);
function repoRoot() {
  let p = decodeURIComponent(location.pathname).replace(/\/docs\/explorer\/[^/]*$/, "");
  if (/^\/[A-Za-z]:/.test(p)) p = p.slice(1);
  return p;
}
function codeUrl(path, line) {
  if (!path || /[*?[]/.test(path)) return null;
  const dir = path.endsWith("/");
  if (target.value === "vscode" && location.protocol === "file:")
    return encodeURI(`vscode://file/${repoRoot()}/${path}${line && !dir ? ":" + line : ""}`);
  const base = dir ? D.repo.replace("/blob/", "/tree/") : D.repo;
  return base + path + (line && !dir ? `#L${line}` : "");
}
function openCode(path, line) {
  const u = codeUrl(path, line);
  if (!u) return;
  if (u.startsWith("vscode:")) location.href = u; else window.open(u, "_blank", "noopener");
}
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-path]");
  if (a) { e.stopPropagation(); openCode(a.dataset.path, +a.dataset.line || null); }
});
const codeAttr = (path, line) => `data-path="${esc(path)}" data-line="${line || ""}" title="Open ${esc(path)}${line ? ":" + line : ""}"`;

/* ---------- routing: #map, #part/<id>, #group/<id>/<g>[/<f>], #flow/<id>/<step> ---------- */
function go(hash) { if (location.hash !== "#" + hash) location.hash = hash; else route(); }
window.addEventListener("hashchange", route);
function route() {
  const [kind, a, b, c] = location.hash.replace(/^#/, "").split("/");
  if (kind === "flow") return showFlows(a, +b || 0);
  showTab("map");
  if (kind === "part" && PART[a]) return showPart(PART[a]);
  if (kind === "group" && PART[a] && PART[a].groups[+b]) return showGroup(PART[a], +b, c === undefined ? null : +c);
  showMap();
}
function showTab(v) {
  document.querySelectorAll(".tabs button").forEach((t) => t.classList.toggle("active", t.dataset.view === v));
  $("#map-view").hidden = v !== "map";
  $("#flows-view").hidden = v !== "flows";
  if (v !== "map") panel(false);
}
document.querySelectorAll(".tabs button").forEach((t) => (t.onclick = () => go(t.dataset.view === "map" ? "map" : `flow/${D.flows[0].id}/0`)));
function crumbs(items) {
  $("#crumbs").innerHTML = items.map(([label, hash]) => (hash ? `<a onclick="go('${hash}')">${esc(label)}</a>` : `<b>${esc(label)}</b>`))
    .join('<span class="sep">›</span>');
}
const fileCount = (p) => p.groups.reduce((n, g) => n + g.files.length, 0);

/* ---------- level 1: the system map ---------- */
function box(id) {
  if (PART[id]) return { x: PART[id].x, y: PART[id].y, w: PART_W, h: PART_H };
  const e = EXT[id];
  return { x: e.x, y: e.y, w: EXT_W, h: EXT_H };
}
function anchor(b, toward) {
  const cx = b.x + b.w / 2, cy = b.y + b.h / 2, dx = toward.x - cx, dy = toward.y - cy;
  if (Math.abs(dx) * b.h > Math.abs(dy) * b.w) return { x: dx > 0 ? b.x + b.w : b.x, y: cy, h: true };
  return { x: cx, y: dy > 0 ? b.y + b.h : b.y, h: false };
}
function edgePath(fromId, toId) {
  const A = box(fromId), B = box(toId);
  const ca = { x: A.x + A.w / 2, y: A.y + A.h / 2 }, cb = { x: B.x + B.w / 2, y: B.y + B.h / 2 };
  const p = anchor(A, cb), q = anchor(B, ca);
  const k = 0.45;
  const c1 = p.h ? { x: p.x + (q.x - p.x) * k, y: p.y } : { x: p.x, y: p.y + (q.y - p.y) * k };
  const c2 = q.h ? { x: q.x - (q.x - p.x) * k, y: q.y } : { x: q.x, y: q.y - (q.y - p.y) * k };
  return { d: `M${p.x},${p.y} C${c1.x},${c1.y} ${c2.x},${c2.y} ${q.x},${q.y}`, mx: (p.x + q.x) / 2, my: (p.y + q.y) / 2 };
}
function showMap() {
  crumbs([["System map", null]]);
  const zones = D.zones.map((z) => `<g class="zone"><rect x="${z.x}" y="${z.y}" width="${z.w}" height="${z.h}" rx="16"
    stroke="${ZONE_COLOR[z.id]}"/><text x="${z.x + 16}" y="${z.y + 26}" fill="${ZONE_COLOR[z.id]}">${esc(z.name)}</text></g>`).join("");
  const edges = D.edges.map(([a, b, label], i) => {
    const e = edgePath(a, b);
    return `<g class="edge" data-a="${a}" data-b="${b}"><path id="e${i}" d="${e.d}" marker-end="url(#arr)"/>
      <text x="${e.mx}" y="${e.my - 4}" text-anchor="middle">${esc(label)}</text></g>`;
  }).join("");
  const parts = D.parts.map((p) => `<div class="node part" data-id="${p.id}" style="left:${p.x}px;top:${p.y}px;--c:${p.color}"
      onclick="go('part/${p.id}')"><span class="count">${p.groups.length} modules · ${fileCount(p)} files</span>
      <h3>${esc(p.name)}</h3><div class="folder">${esc(p.folder)}</div><div class="sum">${esc(p.summary)}</div></div>`).join("");
  const exts = D.externals.map((e) => `<div class="node ext" data-id="${e.id}" style="left:${e.x}px;top:${e.y}px">
      <h3 style="font-size:14px">${esc(e.name)}</h3><div class="folder">${esc(e.sub)}</div></div>`).join("");
  $("#stage").innerHTML = `<div class="map-wrap"><div class="map"><svg viewBox="0 0 1400 800" width="1400" height="800">
      <defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
      <path d="M0,0 L10,5 L0,10 z" fill="#8a97c9"/></marker></defs>${zones}${edges}</svg>${parts}${exts}</div></div>
      <p class="hint">Click a box to open its modules · hover to see what it talks to · dashes move the way data flows · <kbd>/</kbd> search · <kbd>F</kbd> full screen · <kbd>Esc</kbd> back</p>`;
  fitMap();
  document.querySelectorAll(".node").forEach((n) => {
    n.onmouseenter = () => hot(n.dataset.id);
    n.onmouseleave = () => hot(null);
  });
  panel(false);
}
function fitMap() {
  const wrap = document.querySelector(".map-wrap");
  if (!wrap) return;
  // Fit both ways: the whole map is visible without scrolling, centred in the space.
  const room = window.innerHeight - wrap.getBoundingClientRect().top + window.scrollY - 60;
  const k = Math.max(0.4, Math.min(1.25, wrap.clientWidth / 1400, room / 800));
  const map = wrap.querySelector(".map");
  map.style.transform = `scale(${k})`;
  map.style.left = Math.max(0, (wrap.clientWidth - 1400 * k) / 2) + "px";
  wrap.style.height = 800 * k + "px";
}
window.addEventListener("resize", fitMap);
function hot(id) {
  const near = new Set(id ? [id] : []);
  document.querySelectorAll(".edge").forEach((e) => {
    const on = id && (e.dataset.a === id || e.dataset.b === id);
    if (on) { near.add(e.dataset.a); near.add(e.dataset.b); }
    e.classList.toggle("hot", !!on);
    e.classList.toggle("dim", !!id && !on);
  });
  document.querySelectorAll(".node").forEach((n) => n.classList.toggle("dim", !!id && !near.has(n.dataset.id)));
}

/* ---------- level 2: a part's modules ---------- */
function hero(p) {
  const entries = p.entries.map((e) => `<span class="chip" ${codeAttr(e.path, e.line)}>▶ ${esc(e.label)}
      <span class="ln">${e.line ? ":" + e.line : ""}</span></span>`).join("");
  return `<div class="hero" style="--c:${p.color}"><h2>${esc(p.name)} <span class="mono" style="color:var(--dim);font-size:14px">${esc(p.folder)}</span></h2>
    <div>${esc(p.summary)}</div><div class="runs">Runs on: ${esc(p.runs)}</div>
    <div class="k" style="margin-top:12px;color:var(--faint);font-size:11px;letter-spacing:.7px">WHERE THE CODE STARTS</div><div class="entries">${entries}</div></div>`;
}
function showPart(p) {
  crumbs([["System map", "map"], [p.name, null]]);
  const cards = p.groups.map((g, i) => `<div class="gcard" style="--c:${p.color}" onclick="go('group/${p.id}/${i}')">
      <span class="n">${g.files.length} files</span><h4>${esc(g.name)}</h4><p>${esc(g.summary)}</p>
      <div class="files">${g.files.slice(0, 5).map((f) => esc(f.path.split("/").filter(Boolean).pop())).join(" · ")}${g.files.length > 5 ? " …" : ""}</div></div>`).join("");
  $("#stage").innerHTML = hero(p) + `<div class="grid">${cards}</div>`;
  panel(false);
}

/* ---------- level 3: a module's files ---------- */
function showGroup(p, gi, fi) {
  const g = p.groups[gi];
  crumbs([["System map", "map"], [p.name, `part/${p.id}`], [g.name, null]]);
  const rows = g.files.map((f, i) => {
    const parts = f.path.split("/"), name = f.path.endsWith("/") ? parts.slice(-2).join("/") : parts.pop();
    const dir = f.path.endsWith("/") ? parts.slice(0, -2).join("/") : parts.join("/");
    const fns = f.fns.map((x) => `<span class="chip" ${codeAttr(f.path, x.line)}>${esc(x.label)} <span class="ln">:${x.line ?? "?"}</span></span>`).join("");
    return `<div class="frow${i === fi ? " sel" : ""}" style="--c:${p.color}" onclick="go('group/${p.id}/${gi}/${i}')">
      <div class="i">${String(i + 1).padStart(2, "0")}</div><div class="p"><b>${esc(name)}</b> <span class="dir">${esc(dir)}</span>
      <div class="pur">${esc(f.purpose)}</div>${fns ? `<div class="fns">${fns}</div>` : ""}</div></div>`;
  }).join("");
  $("#stage").innerHTML = `<div class="hero" style="--c:${p.color}"><h2>${esc(g.name)}</h2><div>${esc(g.summary)}</div>
    <div class="runs">${esc(p.name)} · ${g.files.length} files · click a file for details, a chip to open the code</div></div>
    <div class="flist">${rows}</div>`;
  if (fi !== null && g.files[fi]) panelFile(p, g, g.files[fi]); else panel(false);
}

/* ---------- side panel ---------- */
function flowsUsing(path) {
  const out = [];
  D.flows.forEach((fl) => fl.steps.forEach((s, i) => { if (s.path === path) out.push([fl, i, s]); }));
  return out;
}
function panel(show) {
  $("#panel").hidden = !show;
  $("main").style.gridTemplateColumns = show ? "1fr 380px" : "1fr";
  requestAnimationFrame(fitMap);
}
function panelFile(p, g, f) {
  panel(true);
  const fns = f.fns.map((x) => `<div class="fn" ${codeAttr(f.path, x.line)}><span>${esc(x.label)}</span><span class="ln">line ${x.line ?? "?"}</span></div>`).join("");
  const used = flowsUsing(f.path).map(([fl, i, s]) => `<li><a style="cursor:pointer" onclick="go('flow/${fl.id}/${i}')">${esc(fl.title)}</a>, step ${i + 1}: ${esc(s.title)}</li>`).join("");
  const link = codeUrl(f.path);
  $("#panel").innerHTML = `<div class="k" style="margin-top:0">${esc(p.name)} › ${esc(g.name)}</div><h3 class="mono">${esc(f.path)}</h3>
    <p>${esc(f.purpose)}</p>${link ? `<button class="btn" ${codeAttr(f.path, 1)}>Open the file</button>` : `<p class="hint">A group of files: search for its name.</p>`}
    ${fns ? `<div class="k">Key places in this file</div>${fns}` : ""}
    ${used ? `<div class="k">Appears in these flows</div><ul>${used}</ul>` : ""}`;
}

/* ---------- flows ---------- */
let flow = null, cur = 0, timer = null;
function showFlows(id, step) {
  showTab("flows");
  flow = D.flows.find((f) => f.id === id) || D.flows[0];
  cur = Math.max(0, Math.min(step, flow.steps.length - 1));
  $("#flow-list").innerHTML = D.flows.map((f) => `<div class="fl${f === flow ? " active" : ""}" onclick="go('flow/${f.id}/0')">
      <b>${esc(f.title)}</b><small>${f.steps.length} steps</small></div>`).join("");
  $("#flow-head").innerHTML = `<h2>${esc(flow.title)}</h2>
    <div class="ctrls"><button onclick="step(-99)" title="First">⏮</button><button onclick="step(-1)" title="Previous (←)">◀</button>
    <span class="ctr">${cur + 1} / ${flow.steps.length}</span><button onclick="step(1)" title="Next (→)">▶</button>
    <button id="play" onclick="togglePlay()" title="Play (Space)">${timer ? "⏸ Pause" : "▶ Play"}</button></div>
    <div class="trig">Starts from: ${esc(flow.trigger)}</div>`;
  drawSeq();
  const s = flow.steps[cur];
  const link = codeUrl(s.path, s.line);
  $("#narr").innerHTML = `<div class="t">${cur + 1}. ${esc(s.title)}</div><div class="d">${esc(s.detail)}</div>
    <div class="code">Code: ${link ? `<a ${codeAttr(s.path, s.line)} style="cursor:pointer">${esc(s.path)}:${s.line}</a>` : esc(s.path)}</div>`;
}
function drawSeq() {
  const A = flow.actors, colW = Math.max(150, Math.min(210, (($("#seq-wrap").clientWidth || 1000) - 40) / A.length));
  const top = 60, rowH = 50, W = colW * A.length, H = top + flow.steps.length * rowH + 30;
  const X = Object.fromEntries(A.map((a, i) => [a.id, i * colW + colW / 2]));
  const active = new Set([flow.steps[cur].from, flow.steps[cur].to]);
  let svg = A.map((a) => `<line class="life" x1="${X[a.id]}" y1="${top - 14}" x2="${X[a.id]}" y2="${H - 10}"/>`).join("");
  svg += A.map((a) => `<g class="actor${active.has(a.id) ? " on" : ""}"><rect x="${X[a.id] - colW / 2 + 8}" y="6" width="${colW - 16}" height="38" rx="9"/>
      <text x="${X[a.id]}" y="30" text-anchor="middle">${esc(a.name)}</text></g>`).join("");
  flow.steps.forEach((s, i) => {
    const y = top + i * rowH + 26, x1 = X[s.from], x2 = X[s.to];
    const cls = i < cur ? "done" : i === cur ? "cur" : "";
    let d, tx;
    if (s.from === s.to) { d = `M${x1},${y - 8} C${x1 + 60},${y - 22} ${x1 + 60},${y + 18} ${x1 + 4},${y + 6}`; tx = x1 + 66; }
    else { d = `M${x1},${y} L${x2},${y}`; tx = (x1 + x2) / 2; }
    svg += `<g class="step ${cls}" onclick="go('flow/${flow.id}/${i}')"><path id="s${i}" d="${d}" marker-end="url(#sarr${i === cur ? "c" : ""})"/>
      <text x="${s.from === s.to ? tx : tx}" y="${y - 8}" text-anchor="${s.from === s.to ? "start" : "middle"}">${esc(s.title)}</text>
      <text class="num" x="6" y="${y + 4}">${i + 1}</text></g>`;
    if (i === cur) svg += `<circle class="dot" r="6"><animateMotion dur="1.6s" repeatCount="indefinite"><mpath href="#s${i}"/></animateMotion></circle>`;
  });
  $("#seq").setAttribute("width", W + 20);
  $("#seq").setAttribute("height", H);
  $("#seq").innerHTML = `<defs>
    <marker id="sarr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#7d8bc0"/></marker>
    <marker id="sarrc" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#fab005"/></marker>
    </defs><g transform="translate(14,0)">${svg}</g>`;
  const row = top + cur * rowH;
  const wrap = $("#seq-wrap");
  if (row < wrap.scrollTop || row > wrap.scrollTop + wrap.clientHeight - 80) wrap.scrollTop = row - 60;
}
function step(n) {
  if (!flow) return;
  const next = n === -99 ? 0 : Math.min(cur + n, flow.steps.length - 1);
  go(`flow/${flow.id}/${Math.max(0, next)}`);
}
function togglePlay() {
  if (timer) { stopPlay(); showFlows(flow.id, cur); return; }
  if (cur >= flow.steps.length - 1) go(`flow/${flow.id}/0`);
  timer = setInterval(() => {
    if (!flow || cur >= flow.steps.length - 1) { stopPlay(); if (flow) showFlows(flow.id, cur); }
    else step(1);
  }, 3200);
  showFlows(flow.id, cur);
}
function stopPlay() { clearInterval(timer); timer = null; }
window.addEventListener("hashchange", () => { if (!location.hash.startsWith("#flow")) stopPlay(); });

/* ---------- search ---------- */
const INDEX = [];
D.parts.forEach((p) => {
  INDEX.push({ kind: "part", label: p.name, sub: p.summary, hash: `part/${p.id}` });
  p.groups.forEach((g, gi) => {
    INDEX.push({ kind: "module", label: g.name, sub: `${p.name} · ${g.summary}`, hash: `group/${p.id}/${gi}` });
    g.files.forEach((f, fi) => INDEX.push({ kind: "file", label: f.path, sub: f.purpose, hash: `group/${p.id}/${gi}/${fi}`,
      extra: f.fns.map((x) => x.label).join(" ") }));
  });
});
D.flows.forEach((fl) => {
  INDEX.push({ kind: "flow", label: fl.title, sub: fl.trigger, hash: `flow/${fl.id}/0` });
  fl.steps.forEach((s, i) => INDEX.push({ kind: "flow step", label: s.title, sub: `${fl.title} · ${s.path}`, hash: `flow/${fl.id}/${i}` }));
});
const q = $("#q"), results = $("#results");
let hits = [], sel = 0;
q.oninput = () => {
  const terms = q.value.toLowerCase().split(/\s+/).filter(Boolean);
  // Matches in the name come first, then matches only in the description.
  const base = (it) => it.label.split("/").pop().toLowerCase();
  const rank = (it) => (terms.every((t) => base(it).includes(t)) ? 0 : terms.every((t) => it.label.toLowerCase().includes(t)) ? 1 : 2);
  hits = terms.length ? INDEX.filter((it) => terms.every((t) => `${it.label} ${it.sub} ${it.extra || ""}`.toLowerCase().includes(t)))
    .map((it, i) => [rank(it), i, it]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map((x) => x[2]).slice(0, 14) : [];
  sel = 0;
  renderHits();
};
function renderHits() {
  results.hidden = !hits.length;
  results.innerHTML = hits.map((h, i) => `<div class="r${i === sel ? " sel" : ""}" onmousedown="pick(${i})"><div class="k">${h.kind}</div>
    <div>${esc(h.label)}</div><div style="color:var(--dim);font-size:12px">${esc(h.sub)}</div></div>`).join("");
}
function pick(i) { const h = hits[i]; if (!h) return; q.value = ""; hits = []; renderHits(); q.blur(); go(h.hash); }
q.onkeydown = (e) => {
  if (e.key === "ArrowDown") { sel = Math.min(sel + 1, hits.length - 1); renderHits(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); renderHits(); e.preventDefault(); }
  else if (e.key === "Enter") pick(sel);
  else if (e.key === "Escape") { q.value = ""; hits = []; renderHits(); q.blur(); }
};
q.onblur = () => setTimeout(() => (results.hidden = true), 150);

/* ---------- keys and full screen ---------- */
function fullscreen() { document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen(); }
$("#fs").onclick = fullscreen;
document.addEventListener("keydown", (e) => {
  if (e.target === q || e.target.tagName === "SELECT") return;
  if (e.key === "/") { q.focus(); e.preventDefault(); }
  else if (e.key === "f" || e.key === "F") fullscreen();
  else if (!$("#flows-view").hidden && e.key === "ArrowRight") step(1);
  else if (!$("#flows-view").hidden && e.key === "ArrowLeft") step(-1);
  else if (!$("#flows-view").hidden && e.key === " ") { togglePlay(); e.preventDefault(); }
  else if (e.key === "Escape") history.length > 1 ? history.back() : go("map");
});

route();
