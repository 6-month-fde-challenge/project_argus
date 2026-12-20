// Drawing helpers for the ARGUS architecture deck (pptxgenjs). Every shape stays native and editable.
const path = require("path");
const fs = require("fs");

const ICONS = process.env.ARGUS_ICONS || path.join(__dirname, "..", "icons");

// AWS diagram colours (AWS Architecture Icons guide) + one colour per flow
const C = {
  ink: "232F3E", text: "1B2631", muted: "5D6D7E", line: "AAB7B8", white: "FFFFFF", paper: "F7F9FA",
  cloud: "232F3E", region: "00A4A6", vpc: "8C4FFF", pub: "7AA116", pubFill: "F2F8EC", priv: "00A4A6", privFill: "E6F6F7",
  az: "147EBA", ext: "7D8998", extFill: "F4F6F7", local: "2E4053", localFill: "F4F6F7", hs: "6C3BD1", hsFill: "F3EEFC",
  // flows
  req: "147EBA", stream: "8C4FFF", train: "2E8540", model: "ED7100", ops: "E7157B", ctl: "5D6D7E",
};

function iconPath(name) {
  const p = path.join(ICONS, name + ".png");
  if (!fs.existsSync(p)) throw new Error("missing icon " + name);
  return p;
}

// size of a PNG (to keep the aspect ratio of wide logos)
function pngSize(file) {
  const b = fs.readFileSync(file);
  return { w: b.readUInt32BE(16), h: b.readUInt32BE(20) };
}

// Line styles (one meaning each, shown in every diagram's legend):
//   solid  = a request or data sent on;  dash = a reply or an asynchronous event;  dot = control, schedule, logs, metrics
const DASH = { req: "solid", data: "solid", resp: "dash", event: "dash", ctl: "sysDot" };

class Deck {
  constructor(pres) { this.pres = pres; this.S = pres.shapes; this.anim = null; }

  // shapes drawn while an animation step is open are named "anim:<step>:..." and appear on that click
  // (build.js turns the names into PowerPoint entrance animations; the static slide always shows everything)
  step(n) { this.anim = n; }
  endStep() { this.anim = null; }
  name(kind) { return this.anim == null ? undefined : `anim:${this.anim}:${kind}`; }

  text(s, str, x, y, w, h, o = {}) {
    s.addText(str, { x, y, w, h, fontFace: "Calibri", fontSize: 10, color: C.text, margin: 0, isTextBox: true,
      valign: "top", objectName: this.name("text"), ...o });
  }

  // an icon with its label underneath (label width wider than the icon, centred)
  icon(s, name, x, y, size = 0.5, label = "", o = {}) {
    const f = iconPath(name);
    const { w, h } = pngSize(f);
    let iw = size, ih = size;
    if (w > h * 1.2) { ih = size * 0.55; iw = ih * w / h; }
    s.addImage({ path: f, x: x + (size - iw) / 2, y: y + (size - ih) / 2, w: iw, h: ih, altText: label || name });
    if (label) {
      const lw = o.lw || Math.max(1.3, size + 0.8);
      this.text(s, label, x + size / 2 - lw / 2, y + size + 0.03, lw, o.lh || 0.42,
        { align: "center", fontSize: o.fs || 9, color: o.color || C.text, bold: !!o.bold });
    }
    return { x, y, w: size, h: size, cx: x + size / 2, cy: y + size / 2, r: x + size, b: y + size };
  }

  // a group box in the AWS style: coloured border, small icon top-left, title
  group(s, x, y, w, h, title, o = {}) {
    s.addShape(this.S.RECTANGLE, { x, y, w, h, fill: { color: o.fill || C.white },
      line: { color: o.color || C.cloud, width: o.lw || 1, dashType: o.dash || "solid" } });
    let tx = x + 0.08;
    if (o.icon) {
      s.addImage({ path: iconPath(o.icon), x, y, w: 0.3, h: 0.3, altText: title });
      tx = x + 0.36;
    }
    this.text(s, title, tx, y + 0.04, w - (tx - x) - 0.05, 0.25,
      { fontSize: o.fs || 9.5, bold: true, color: o.tcolor || o.color || C.cloud });
  }

  // a small rounded card (a container, a process) with a title and optional detail lines
  card(s, x, y, w, h, title, detail = "", o = {}) {
    s.addShape(this.S.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.06, fill: { color: o.fill || C.white },
      line: { color: o.color || C.line, width: o.lw || 0.75 }, objectName: this.name("card") });
    const runs = [{ text: title, options: { bold: true, fontSize: o.fs || 9, color: o.tcolor || C.text, breakLine: !!detail } }];
    if (detail) runs.push({ text: detail, options: { fontSize: o.dfs || 8, color: C.muted } });
    s.addText(runs, { x: x + 0.05, y: y + 0.02, w: w - 0.1, h: h - 0.04, fontFace: "Calibri", margin: 0,
      align: o.align || "center", valign: o.valign || "middle", isTextBox: true, objectName: this.name("card-text") });
  }

  // an arrow from (x1,y1) to (x2,y2) through optional elbow points; label at the middle of a chosen segment
  arrow(s, pts, o = {}) {
    const color = o.color || C.ctl;
    const dash = o.dash || DASH[o.kind] || "solid";
    pts = pts.map(p => [...p]);
    const gap = o.gap ?? 0.03;                       // the head stops just short of the shape: always visible
    if (!o.noHead && gap) {
      const a = pts[pts.length - 2], b = pts[pts.length - 1];
      const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
      if (len > gap * 3) { b[0] -= (b[0] - a[0]) / len * gap; b[1] -= (b[1] - a[1]) / len * gap; }
    }
    for (let i = 0; i < pts.length - 1; i++) {
      const [x1, y1] = pts[i], [x2, y2] = pts[i + 1];
      const last = i === pts.length - 2, first = i === 0;
      s.addShape(this.S.LINE, {
        x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.max(Math.abs(x2 - x1), 0.0001), h: Math.max(Math.abs(y2 - y1), 0.0001),
        flipH: x2 < x1, flipV: y2 < y1, objectName: this.name("line"),
        line: { color, width: o.width || 1.25, dashType: dash,
          endArrowType: last && !o.noHead ? "triangle" : undefined,
          beginArrowType: first && o.both ? "triangle" : undefined },
      });
    }
    if (o.label) {
      const seg = o.seg ?? Math.floor((pts.length - 1) / 2);
      const [x1, y1] = pts[seg], [x2, y2] = pts[seg + 1];
      const lw = o.lw || 1.2, lh = o.lh || 0.22;
      const vertical = Math.abs(x2 - x1) < Math.abs(y2 - y1);
      // beside the middle of the segment, never on it: above a horizontal line, right of a vertical one
      const dx = o.dx ?? (vertical ? lw / 2 + 0.05 : 0), dy = o.dy ?? (vertical ? 0 : -(lh / 2 + 0.02));
      const mx = (x1 + x2) / 2 + dx, my = (y1 + y2) / 2 + dy;
      const opts = { x: mx - lw / 2, y: my - lh / 2, w: lw, h: lh, fontFace: "Calibri", fontSize: o.fs || 8,
        color, align: o.align || (vertical && o.dx == null ? "left" : "center"), valign: "middle", margin: 0.01,
        isTextBox: true, objectName: this.name("label") };
      if (o.lfill) opts.fill = { color: o.lfill };
      s.addText(o.label, opts);
    }
    if (o.step) this.badge(s, o.step, pts[0][0] + (o.bdx ?? 0), pts[0][1] + (o.bdy ?? 0), color);
  }

  // what goes in and what comes out of a component, and where the output goes: two short lines under it
  io(s, x, y, w, inp, out, o = {}) {
    const runs = [];
    if (inp) runs.push({ text: "IN  ", options: { bold: true, color: C.req } }, { text: inp, options: { breakLine: !!out } });
    if (out) runs.push({ text: "OUT ", options: { bold: true, color: C.model } }, { text: out });
    s.addText(runs, { x, y, w, h: o.h || 0.4, fontFace: "Calibri", fontSize: o.fs || 7.5, color: C.text, margin: 0,
      valign: "top", align: o.align || "left", isTextBox: true, objectName: o.name });
  }

  // the line-style legend every diagram carries
  lineLegend(s, x, y, o = {}) {
    const rows = [["solid", "request / data sent on"], ["dash", "reply, or an event (asynchronous)"],
      ["sysDot", "control, schedule, logs, metrics"]];
    const w = o.w || 2.35;
    rows.forEach(([dash, t], i) => {
      const cy = y + i * 0.2;
      s.addShape(this.S.LINE, { x, y: cy + 0.09, w: 0.4, h: 0, line: { color: C.muted, width: 1.25, dashType: dash, endArrowType: "triangle" } });
      this.text(s, t, x + 0.47, cy, w - 0.47, 0.19, { fontSize: 8, valign: "middle", color: C.muted });
    });
  }

  // a numbered circle (flow step)
  badge(s, n, cx, cy, color, d = 0.24) {
    s.addShape(this.S.OVAL, { x: cx - d / 2, y: cy - d / 2, w: d, h: d, fill: { color }, line: { color: C.white, width: 1 },
      objectName: this.name("badge") });
    s.addText(String(n), { x: cx - d / 2, y: cy - d / 2, w: d, h: d, fontFace: "Calibri", fontSize: 9, bold: true,
      color: C.white, align: "center", valign: "middle", margin: 0, isTextBox: true, objectName: this.name("badge-n") });
  }

  title(s, t, sub = "") {
    this.text(s, t, 0.4, 0.22, 12.5, 0.5, { fontSize: 24, bold: true, color: C.ink, fontFace: "Calibri" });
    if (sub) this.text(s, sub, 0.4, 0.72, 12.5, 0.3, { fontSize: 12, color: C.muted });
  }

  footer(s, n, note = "") {
    this.text(s, "ARGUS architecture" + (note ? "  ·  " + note : ""), 0.4, 7.18, 9, 0.2, { fontSize: 8, color: C.muted });
    this.text(s, String(n), 12.43, 7.18, 0.5, 0.2, { fontSize: 8, color: C.muted, align: "right" });
  }

  // a legend row: coloured line + text
  legend(s, items, x, y, colW = 2.0, rowH = 0.22, cols = 1) {
    items.forEach(([color, label, dash], i) => {
      const cx = x + (i % cols) * colW, cy = y + Math.floor(i / cols) * rowH;
      s.addShape(this.S.LINE, { x: cx, y: cy + 0.1, w: 0.35, h: 0, line: { color, width: 2, dashType: dash || "solid", endArrowType: "triangle" } });
      this.text(s, label, cx + 0.42, cy, colW - 0.45, rowH, { fontSize: 8.5, valign: "middle" });
    });
  }

  // a numbered step list (legend for badges)
  steps(s, items, x, y, w, rowH = 0.3, fs = 8.5) {
    items.forEach(([n, color, t], i) => {
      this.badge(s, n, x + 0.12, y + i * rowH + 0.12, color, 0.22);
      this.text(s, t, x + 0.3, y + i * rowH, w - 0.3, rowH, { fontSize: fs, valign: "top" });
    });
  }
}

module.exports = { Deck, C, iconPath, DASH };
