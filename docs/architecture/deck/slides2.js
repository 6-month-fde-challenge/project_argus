// Slides 3-10: scenarios, the two ways to production, network, a scoring request, the GPU host, the stream, training.
const { C } = require("./lib");

// a panel of short facts on the right (title + bullet lines)
function facts(d, s, x, y, w, h, title, lines, o = {}) {
  s.addShape(d.S.RECTANGLE, { x, y, w, h, fill: { color: o.fill || C.paper }, line: { color: o.fill || C.paper } });
  d.text(s, title, x + 0.15, y + 0.1, w - 0.3, 0.3, { fontSize: 11, bold: true, color: o.color || C.ink });
  s.addText(lines.map((t, i) => ({ text: t, options: { bullet: { indent: 10 }, breakLine: i < lines.length - 1 } })),
    { x: x + 0.12, y: y + 0.42, w: w - 0.25, h: h - 0.5, fontFace: "Calibri", fontSize: o.fs || 9.5, color: C.text,
      valign: "top", margin: 0, paraSpaceAfter: 3, isTextBox: true });
}

// ------------------------------------------------------------------ 3. where each part runs
function scenarios(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Four ways to run it", "The same code everywhere; only where training and serving happen changes");
  const cols = [
    { id: "S1", name: "Laptop only", color: C.local, icons: ["laptop", "docker", "nvidia"],
      rows: [["Trains", "laptop GPU, smoke profile (~1 h)"], ["Serves", "laptop: Fraud Model API, vLLM, Redis"],
        ["AWS", "none"], ["Stream", "Kinesis on Floci"], ["Cost", "₹0"]],
      cmd: ".\\argus.ps1 train smoke\n.\\argus.ps1 serve smoke" },
    { id: "S2", name: "Laptop + AWS rehearsal", color: "00A4A6", icons: ["laptop", "floci-mark", "terraform"],
      rows: [["Trains", "laptop (or reuse S1)"], ["Serves", "laptop, as in S1"], ["AWS", "the real Terraform on Floci; rehearses S4a (up --keep) and S4b (training)"],
        ["Stream", "the AWS stream task, on Floci"], ["Cost", "₹0"]],
      cmd: ".\\argus.ps1 aws-local up [--keep]\n.\\argus.ps1 aws-local training" },
    { id: "S3", name: "Hyperstack training,\nlocal serving", color: C.hs, icons: ["laptop", "hyperstack-mark", "floci-mark"],
      rows: [["Trains", "Hyperstack A100, prod profile (~6-8 h, an estimate)"], ["Serves", "laptop (the distilled students, ~2 GB)"],
        ["AWS", "Floci rehearsal, optional"], ["Stream", "Floci"], ["Cost", "≈ ₹700-1,000 (Hyperstack only)"]],
      cmd: "python deploy/hyperstack/hs.py\n  pipeline --profile prod" },
    { id: "S4", name: "Hyperstack + real AWS\n(S4a or S4b)", color: "ED7100", icons: ["hyperstack-mark", "aws-cloud-plain", "users"],
      rows: [["Trains", "Hyperstack: S4a started here (hs.py), S4b from the console"], ["Serves", "AWS GPU host (g6.xlarge, L4), once promoted"],
        ["AWS", "the whole stack, ap-south-1"], ["Stream", "Kinesis, Firehose, S3 audit"], ["Cost", "≈ $1.2/h (≈ ₹105/h) + training"]],
      cmd: "S4a: hs.py pipeline, ops.py up,\n     hs.py handover <run>\nS4b: ops.py up; console Launch" },
  ];
  const w = 2.95, gap = 0.2, x0 = 0.4, y0 = 1.25;
  cols.forEach((c, i) => {
    const x = x0 + i * (w + gap);
    s.addShape(d.S.RECTANGLE, { x, y: y0, w, h: 5.6, fill: { color: C.white }, line: { color: c.color, width: 1.25 } });
    s.addShape(d.S.RECTANGLE, { x, y: y0, w, h: 0.75, fill: { color: c.color }, line: { color: c.color } });
    d.text(s, c.id, x + 0.15, y0 + 0.1, 0.6, 0.55, { fontSize: 22, bold: true, color: C.white, valign: "middle" });
    d.text(s, c.name, x + 0.8, y0 + 0.08, w - 0.9, 0.6, { fontSize: 12.5, bold: true, color: C.white, valign: "middle" });
    c.icons.forEach((ic, k) => d.icon(s, ic, x + 0.3 + k * 0.85, y0 + 0.95, 0.55));
    c.rows.forEach(([k, v], r) => {
      const ry = y0 + 1.75 + r * 0.6;
      d.text(s, k.toUpperCase(), x + 0.15, ry, w - 0.3, 0.2, { fontSize: 8, bold: true, color: c.color, charSpacing: 1 });
      d.text(s, v, x + 0.15, ry + 0.2, w - 0.3, 0.4, { fontSize: 10 });
    });
    s.addShape(d.S.RECTANGLE, { x: x + 0.12, y: y0 + 4.85, w: w - 0.24, h: 0.62, fill: { color: "F2F3F4" }, line: { color: "F2F3F4" } });
    d.text(s, c.cmd, x + 0.2, y0 + 4.88, w - 0.4, 0.58, { fontSize: 9, fontFace: "Consolas", color: C.ink, valign: "middle" });
  });
  d.footer(s, n, "SETUP.md, \"The four scenarios\"; S4a and S4b: the next slide");
}

// ------------------------------------------------------------------ 4. S4: the two ways to production
function paths(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Two ways to production: S4a and S4b", "Both end in the same S3 hand-over; from there the registrar, the console and the GPU host do the rest");
  const A = C.local, B = C.req, M = C.model;
  const lane = (y, items, col, fill) => items.forEach(([t, dt], i) => {
    const x = 0.65 + i * 2.05;
    d.card(s, x, y, 1.85, 0.95, t, dt, { color: col, fill, fs: 9.5, dfs: 7.5 });
    if (i < items.length - 1) d.arrow(s, [[x + 1.85, y + 0.475], [x + 2.05, y + 0.475]], { color: col, width: 1 });
  });
  // the hand-over both lanes reach
  d.group(s, 10.95, 1.15, 2.0, 3.4, "S3 models bucket", { color: "7AA116", icon: "s3", fs: 9 });
  d.icon(s, "s3-bucket-with-objects", 11.67, 1.6, 0.55);
  d.text(s, "handover/<run>/", 11.0, 2.25, 1.9, 0.25, { fontSize: 10, bold: true, fontFace: "Consolas", align: "center" });
  d.text(s, "upload-only key (PutObject on handover/* only); bundle.json last.\nS4b also writes live/ every minute: the console's Runs page",
    11.05, 2.55, 1.8, 1.4, { fontSize: 8, color: C.muted, align: "center" });
  // S4a
  d.step(1);
  d.group(s, 0.4, 1.15, 10.35, 1.5, "S4a: training started from this machine (AWS may not exist yet)", { color: A, icon: "laptop", fs: 10 });
  lane(1.5, [["hs.py pipeline", "--profile prod; a VM\nargus-laptop-<run>"], ["Hyperstack VM trains", "the 17-stage ladder,\nfollowed over SSH"],
    ["Laptop copy", "training/outputs/<run>,\nchecked; the VM deleted"], ["ops.py up", "then ops.py handover-env\n--write (upload-only key)"],
    ["hs.py handover <run>", "the last command:\nthe copy → S3"]], A, C.localFill);
  d.arrow(s, [[10.7, 1.975], [10.95, 1.975]], { color: M, width: 1.25 });
  // S4b
  d.step(2);
  d.group(s, 0.4, 2.8, 10.35, 1.75, "S4b: AWS first, then everything from the console", { color: B, icon: "aws-cloud-plain", fs: 10 });
  lane(3.15, [["ops.py up", "the last command; the\nHyperstack key → Secrets\nManager (ops.py secrets)"], ["Launch → Train\non Hyperstack", "console (mlops): profile,\nsize, overrides, resume"],
    ["Retrain Lambda", "Hyperstack API: one VM;\nthe key stays in\nSecrets Manager"], ["Hyperstack VM", "cloud-init: presigned\ncode, dataset, .env with\nthe upload-only key"],
    ["Trains, uploads", "progress → live/;\nthe bundle →\nhandover/<run>/"]], B, "EAF2FB");
  d.arrow(s, [[10.7, 3.625], [10.95, 3.625]], { color: M, width: 1.25 });
  d.text(s, "The reaper (every 30 min) deletes the VM once its bundle is in S3, a FAILED marker is there, or it overruns.",
    0.65, 4.17, 10.0, 0.25, { fontSize: 8.5, italic: true, color: C.muted });
  // both, then
  d.step(3);
  d.group(s, 0.4, 4.95, 12.55, 1.45, "Both, then: after the hand-over everything is done in the console", { color: M, icon: "browser", fs: 10 });
  d.arrow(s, [[11.95, 4.55], [11.95, 4.75], [0.25, 4.75], [0.25, 5.82], [0.55, 5.82]], { color: M, kind: "event",
    label: "S3 event: handover/<run>/bundle.json", seg: 1, lw: 2.6, lh: 0.18, dy: -0.1 });
  [["Registrar Lambda", "sha256 of every file;\ncopies to models/<run>/"], ["MLflow argus-fraud", "a new version, tags run\n+ status; SNS e-mail"],
    ["Registry → Promote", "console, mlops;\na candidate only"], ["Approvals page", "a second signed-in\nperson approves"],
    ["SSM active-run", "+ SendCommand:\nrefresh.sh models"], ["GPU host g6.xlarge", "syncs models/<run>/, checks\nthe bundle, serves; MLflow\nalias production → it"]].forEach(([t, dt], i) => {
    const x = 0.55 + i * 2.07;
    d.card(s, x, 5.3, 1.9, 0.95, t, dt, { color: M, fill: "FEF5E7", fs: 9.5, dfs: 7.5 });
    if (i < 5) d.arrow(s, [[x + 1.9, 5.775], [x + 2.07, 5.775]], { color: M, width: 1 });
  });
  d.endStep();
  d.text(s, "Only a candidate (measured, GO on the holdout) goes live: test (smoke), rejected and unverified runs are refused on every path " +
    "(console, the GPU host, the API, ops.py). A rejected hand-over: Registry → Register again.", 0.4, 6.5, 12.55, 0.45, { fontSize: 9.5, color: C.ink });
  d.footer(s, n, "deploy/hyperstack/hs.py, deploy/ops.py, modules/functions/src/retrain.py, registrar.py");
}

// ------------------------------------------------------------------ 4. network and security
function network(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "AWS network and security", "One VPC of its own; the internet reaches only the load balancer, and only from allowed addresses");
  const inet = d.icon(s, "internet", 0.55, 2.3, 0.5, "Internet\n(allowed_cidrs only)", { fs: 8.5, lw: 1.3 });
  d.icon(s, "users", 0.55, 3.75, 0.5, "Console users\n(browser, MFA)", { fs: 8.5 });
  d.group(s, 1.85, 1.15, 7.4, 5.85, "Region ap-south-1", { color: C.region, icon: "aws-region", dash: "dash" });
  d.group(s, 2.0, 1.5, 7.1, 4.25, "VPC 10.50.0.0/16 (flow logs on)", { color: C.vpc, icon: "vpc" });
  ["Availability Zone a", "Availability Zone b"].forEach((az, i) => {
    const x = 2.15 + i * 3.5;
    d.group(s, x, 1.85, 3.35, 3.8, az, { color: C.az, dash: "dash", fs: 8.5 });
    d.group(s, x + 0.1, 2.15, 3.15, 1.95, "Public subnet 10.50." + i + ".0/24", { color: C.pub, icon: "public-subnet", fill: C.pubFill, fs: 8 });
    d.group(s, x + 0.1, 4.2, 3.15, 1.35, "Private subnet 10.50." + (10 + i) + ".0/24", { color: C.priv, icon: "private-subnet", fill: C.privFill, fs: 8 });
  });
  // the load balancer spans both public subnets
  s.addShape(d.S.ROUNDED_RECTANGLE, { x: 2.4, y: 2.52, w: 6.45, h: 0.44, rectRadius: 0.05, fill: { color: C.white }, line: { color: C.vpc, width: 1 } });
  d.icon(s, "alb", 2.48, 2.56, 0.36);
  d.text(s, "WAF (AWS managed rules, rate limit) + load balancer in both public subnets: 443 (TLS 1.3); Cognito on every rule",
    2.92, 2.52, 5.9, 0.44, { fontSize: 8.5, valign: "middle", bold: true, color: C.ink });
  const igw = d.icon(s, "internet-gateway", 1.78, 2.55, 0.4);
  d.arrow(s, [[inet.r, inet.cy], [igw.x, igw.cy]], { color: C.req, label: "HTTPS", lw: 0.5, dy: -0.13 });
  d.arrow(s, [[igw.r, igw.cy - 0.01], [2.4, igw.cy - 0.01]], { color: C.req });
  // app tiers (default nat_mode = none): public subnets, public IP, no inbound rule from the internet
  d.icon(s, "fargate", 2.5, 3.1, 0.4, "Fargate: console,\nMLflow, stream", { fs: 7.5, lw: 1.1 });
  d.icon(s, "ec2-instance", 3.75, 3.1, 0.4, "GPU host\ng6.xlarge", { fs: 7.5, lw: 0.9 });
  d.icon(s, "nat-gateway", 4.75, 3.1, 0.4, "NAT (optional:\ninstance, gateway)", { fs: 7.5, lw: 1.1 });
  d.icon(s, "fargate", 6.0, 3.1, 0.4, "Fargate tasks\n(second AZ)", { fs: 7.5, lw: 1.1 });
  d.icon(s, "rds-instance", 2.5, 4.55, 0.4, "RDS PostgreSQL 17\n(single-AZ)", { fs: 7.5, lw: 1.1 });
  d.icon(s, "lambda-function", 3.75, 4.55, 0.4, "Registrar\nLambda", { fs: 7.5, lw: 0.9 });
  d.icon(s, "vpc-endpoints", 4.75, 4.55, 0.4, "SNS interface\nendpoint", { fs: 7.5, lw: 1.0 });
  d.text(s, "RDS subnet group and the registrar Lambda span both private subnets", 5.85, 4.6, 3.1, 0.6, { fontSize: 8, color: C.muted, italic: true });
  d.text(s, "Shown for the default nat_mode = none: the app tiers run in the public subnets with a public IP and no inbound rule " +
    "from the internet. With a NAT they move to the private subnets.", 2.1, 5.8, 6.9, 0.45, { fontSize: 8.5, color: C.muted, italic: true });
  // regional, outside the VPC
  d.icon(s, "s3", 2.3, 6.3, 0.4, "S3 (gateway\nendpoint, free)", { fs: 7.5, lw: 1.1 });
  [["kinesis-data-streams", "Kinesis"], ["lambda", "Retrain, reaper,\nweekly (no VPC)"], ["secrets-manager", "Secrets Manager"],
    ["ssm-session-manager", "SSM"], ["cloudwatch", "CloudWatch"], ["cognito", "Cognito"]].forEach(([ic, l], i) =>
    d.icon(s, ic, 3.55 + i * 0.95, 6.3, 0.36, l, { fs: 7, lw: 0.95 }));
  // security groups (from the Terraform)
  const sx = 9.5;
  d.text(s, "Security groups: who may talk to whom", sx, 1.2, 3.6, 0.3, { fontSize: 12, bold: true, color: C.ink });
  const rows = [["From", "To", "Port"], ["allowed_cidrs", "load balancer", "443 (80→443)"], ["load balancer", "console", "80"],
    ["load balancer", "MLflow  /mlflow/*", "5000"], ["load balancer", "stream  /live/*", "8003"], ["console", "MLflow, stream", "5000, 8003"],
    ["console", "GPU host: API, explainer", "8080, 8000"], ["stream", "GPU host: API", "8080"], ["registrar", "MLflow", "5000"],
    ["MLflow, dataset λ", "RDS", "5432"], ["VPC", "SNS endpoint", "443"], ["internet", "GPU host, tasks, RDS", "nothing"]];
  s.addTable(rows.map((r, i) => r.map(t => ({ text: t, options: { bold: i === 0, color: i === 0 ? C.white : (i === rows.length - 1 ? "C0392B" : C.text),
    fill: { color: i === 0 ? C.ink : (i % 2 ? C.white : C.paper) } } }))),
    { x: sx, y: 1.55, w: 3.55, colW: [1.1, 1.65, 0.8], fontFace: "Calibri", fontSize: 8.5, rowH: 0.27,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 4, 2, 4] });
  facts(d, s, sx, 5.0, 3.55, 1.95, "Access without SSH", [
    "No SSH anywhere on AWS: the GPU host is reached through SSM Session Manager.",
    "ECS Exec for the Fargate tasks (debugging).",
    "Outbound only: AWS APIs, ECR, Hugging Face (GPU host), through the internet gateway or the NAT.",
  ], { fs: 9 });
  d.footer(s, n, "deploy/terraform/modules/network, modules/edge");
}

// ------------------------------------------------------------------ 4b. security groups, opened up
function secgroups(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Security groups, opened up: inbound and outbound", "Every inbound rule names another security group as its source; only the load balancer faces the internet");
  const SG = "DD344C";
  // a security group: red outline, no fill (AWS style), its name, the components inside
  const sg = (x, y, w, h, name, items) => {
    s.addShape(d.S.RECTANGLE, { x, y, w, h, fill: { color: C.white }, line: { color: SG, width: 1.25 } });
    d.text(s, "SG " + name, x + 0.07, y + 0.03, w - 0.1, 0.2, { fontSize: 8, bold: true, color: SG });
    return items.map(([ic, label, dx, lw]) => d.icon(s, ic, x + (dx ?? (w - 0.38) / 2), y + 0.3, 0.38, label, { fs: 7.5, lw: lw || 1.1, lh: 0.32 }));
  };
  const inet = d.icon(s, "internet", 0.35, 3.05, 0.5, "Internet:\nallowed_cidrs\nonly", { fs: 8, lw: 1.0, lh: 0.45 });
  // the load balancer and its WAF
  s.addShape(d.S.RECTANGLE, { x: 1.45, y: 2.65, w: 1.85, h: 1.55, fill: { color: C.white }, line: { color: SG, width: 1.25 } });
  d.text(s, "SG alb", 1.52, 2.68, 1.0, 0.2, { fontSize: 8, bold: true, color: SG });
  s.addShape(d.S.ROUNDED_RECTANGLE, { x: 1.55, y: 2.98, w: 0.55, h: 0.42, rectRadius: 0.06, fill: { color: "FDEDEC" }, line: { color: SG, width: 1 } });
  d.text(s, "WAF", 1.55, 2.98, 0.55, 0.42, { fontSize: 9, bold: true, color: SG, align: "center", valign: "middle" });
  const alb = d.icon(s, "alb", 2.55, 2.98, 0.42);
  d.arrow(s, [[2.1, 3.19], [2.55, 3.19]], { color: C.req, width: 1 });
  d.text(s, "managed rules, rate limit;\nCognito sign-in, MFA", 1.52, 3.55, 1.75, 0.4, { fontSize: 7.5, color: C.muted });
  d.step(1);
  d.arrow(s, [[inet.r, 3.25], [1.45, 3.25]], { color: C.req, label: "443\n(80 → 443)", lw: 0.6, lh: 0.32 });
  d.endStep();
  // app tier
  const [con] = sg(4.3, 1.3, 1.85, 1.05, "console", [["fargate", "nginx :80 → platform", undefined, 1.6]]);
  const [str] = sg(4.3, 2.95, 1.85, 1.05, "stream", [["fargate", "stream :8003", undefined, 1.2]]);
  const [mlf] = sg(4.3, 4.6, 1.85, 1.05, "mlflow", [["mlflow", "MLflow :5000", undefined, 1.2]]);
  sg(7.7, 1.3, 2.05, 1.6, "gpu (GPU host)", [["fastapi", "API :8080", 0.15, 0.85], ["vllm", "explainer :8000", 1.15, 1.0]]);
  d.text(s, "vllm-scorer and Redis: no port opened (compose network only)", 7.77, 2.4, 1.95, 0.45, { fontSize: 7, color: C.muted, italic: true });
  sg(7.7, 4.6, 1.85, 1.05, "lambda", [["lambda-function", "registrar Lambda", undefined, 1.3]]);
  sg(1.45, 5.95, 1.85, 1.05, "dataset", [["lambda-function", "dataset Lambda", undefined, 1.3]]);
  sg(4.3, 5.95, 1.85, 1.05, "rds (private)", [["rds-instance", "PostgreSQL :5432", undefined, 1.3]]);
  // inbound rules: one arrow each, labelled with the port (solid: the connection is opened that way)
  d.step(2);
  d.arrow(s, [[3.3, 2.85], [3.65, 2.85], [3.65, 1.75], [4.3, 1.75]], { color: C.req, label: "80", lw: 0.4, seg: 2 });
  d.arrow(s, [[3.3, 3.4], [4.3, 3.4]], { color: C.req, label: "8003 /live", lw: 0.75 });
  d.arrow(s, [[3.3, 3.95], [3.65, 3.95], [3.65, 5.05], [4.3, 5.05]], { color: C.req, label: "5000\n/mlflow", lw: 0.55, lh: 0.32, seg: 2 });
  d.step(3);
  d.arrow(s, [[4.75, 2.35], [4.75, 2.95]], { color: C.req, label: "8003", lw: 0.45 });
  d.arrow(s, [[6.15, 2.1], [6.35, 2.1], [6.35, 4.85], [6.15, 4.85]], { color: C.req, label: "5000", lw: 0.45, seg: 1, dx: 0.27, dy: 0.6 });
  d.step(4);
  d.arrow(s, [[6.15, 1.6], [7.7, 1.6]], { color: C.req, label: "8080 API, 8000 health", lw: 1.35 });
  d.arrow(s, [[6.15, 3.35], [7.15, 3.35], [7.15, 2.6], [7.7, 2.6]], { color: C.stream, label: "8080 score", lw: 0.7, seg: 0, dx: 0.1 });
  d.step(5);
  d.arrow(s, [[7.7, 5.25], [6.15, 5.25]], { color: C.model, label: "5000 register", lw: 0.9, dy: 0.13 });
  d.arrow(s, [[5.0, 5.65], [5.0, 5.95]], { color: C.ctl, label: "5432", lw: 0.45 });
  d.arrow(s, [[3.3, 6.45], [4.3, 6.45]], { color: C.train, label: "5432 COPY", lw: 0.8 });
  d.endStep();
  // outbound, at a glance
  d.arrow(s, [[9.75, 2.1], [10.0, 2.1], [10.0, 1.15]], { color: C.ctl, kind: "ctl", noHead: false });
  d.text(s, "outbound (all SGs but alb, rds): AWS APIs, ECR, Hugging Face (GPU host), via the IGW or the NAT",
    6.6, 0.95, 3.35, 0.35, { fontSize: 7.5, color: C.ctl, align: "right" });
  // the rules, as a table
  const rows = [["SG", "inbound from", "outbound"],
    ["alb", "allowed_cidrs 80, 443", "VPC only"], ["console", "alb 80", "all"], ["stream", "alb, console 8003", "all"],
    ["mlflow", "alb, console, lambda 5000", "all"], ["gpu", "stream, console 8080;\nconsole 8000", "all"],
    ["lambda", "nothing", "all"], ["dataset", "nothing", "all"], ["rds", "mlflow, dataset 5432", "nothing"],
    ["endpoints", "VPC CIDR 443", "-"], ["default", "nothing (emptied)", "nothing"]];
  s.addTable(rows.map((r, i) => r.map(t => ({ text: t, options: { bold: i === 0, color: i === 0 ? C.white : C.text,
    fill: { color: i === 0 ? SG : (i % 2 ? C.white : C.paper) } } }))),
    { x: 10.15, y: 1.3, w: 2.85, colW: [0.7, 1.45, 0.7], fontFace: "Calibri", fontSize: 7.5, rowH: 0.25,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [1, 3, 1, 3] });
  facts(d, s, 7.7, 5.95, 5.3, 1.05, "Around the security groups", [
    "WAF logs (BLOCK and COUNT, auth headers redacted) and VPC flow logs (ALL) → CloudWatch, KMS-encrypted.",
    "No port 22 anywhere: SSM Session Manager and ECS Exec. Retrain and weekly-report Lambdas run outside the VPC.",
  ], { fs: 8.5 });
  d.lineLegend(s, 10.4, 4.6);
  d.footer(s, n, "deploy/terraform/modules/network (ingress_rules, egress_all), modules/edge (WAF)");
}

// ------------------------------------------------------------------ 5. one scoring request
function request(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "One scoring request, step by step", "POST /v1/fraud/score: 250 ms deadline in production (alarm at p99 > 250 ms)");
  // callers
  const brw = d.icon(s, "browser", 0.45, 1.45, 0.45, "Console user\n(Scoring page)", { fs: 8.5 });
  const str = d.icon(s, "fargate", 0.45, 2.85, 0.45, "Stream service\n(every transaction)", { fs: 8.5 });
  const alb = d.icon(s, "alb", 1.9, 1.45, 0.45, "Load balancer\n+ Cognito", { fs: 8.5 });
  const con = d.icon(s, "fargate", 3.2, 1.45, 0.45, "Console: nginx →\nplatform :8090", { fs: 8.5, lw: 1.3 });
  d.arrow(s, [[brw.r, brw.cy], [alb.x, alb.cy]], { color: C.req });
  d.arrow(s, [[alb.r, alb.cy], [con.x, con.cy]], { color: C.req });
  // the API box
  d.group(s, 4.4, 1.2, 8.55, 2.4, "Fraud Model API :8080 on the GPU host (FastAPI)", { color: "ED7100", icon: "fastapi", fs: 10 });
  const steps = [["Token", "bearer: 401\nbefore anything"], ["Validate", "schema, ±15 min\ntime window"], ["Hard rules", "blocked device\n→ BLOCK, no model"],
    ["Features", "Redis, one round\ntrip, 15 ms"], ["Scorer", "vLLM FP8 logit\nor XGBoost;\n200 ms"], ["Calibrate", "the run's\ncalibrator"],
    ["Policy", "thresholds per\nMCC, allowlist"], ["Explain", "REVIEW/BLOCK:\nup to 220 ms"]];
  steps.forEach(([t, dt], i) => {
    const x = 4.55 + i * 1.04;
    d.card(s, x, 1.62, 0.95, 1.0, t, dt, { color: "F5B041", fill: "FEF5E7", fs: 9, dfs: 7.5 });
    if (i < steps.length - 1) d.arrow(s, [[x + 0.95, 2.12], [x + 1.04, 2.12]], { color: "ED7100", width: 1 });
  });
  d.text(s, "OUT → the caller: ALLOW / REVIEW / BLOCK, probability, up to 3 reason codes, explanation, feature_source",
    4.55, 2.72, 3.45, 0.4, { fontSize: 8.5, bold: true, color: C.ink });
  d.text(s, "after the reply (background): this attempt → Redis (history); the decision, its features and the " +
    "explanation → audit.jsonl, shipped to the S3 audit bucket every 5 min. The stream sends its copy on to Kinesis → Firehose → S3 audit.",
    4.55, 3.1, 3.45, 0.6, { fontSize: 8, color: C.muted });
  d.step(1);
  d.arrow(s, [[con.r, con.cy - 0.06], [4.4, con.cy - 0.06]], { color: C.req, label: "POST :8080", lw: 0.6 });
  d.arrow(s, [[str.r, str.cy - 0.06], [4.0, str.cy - 0.06], [4.0, 2.4], [4.4, 2.4]], { color: C.stream, label: "POST, 0.3 s timeout", lw: 1.2, seg: 0 });
  d.step(3);
  d.arrow(s, [[4.4, con.cy + 0.08], [con.r, con.cy + 0.08]], { color: C.req, kind: "resp", label: "decision", lw: 0.6, dy: 0.13 });
  d.arrow(s, [[4.4, 2.52], [3.88, 2.52], [3.88, str.cy + 0.08], [str.r, str.cy + 0.08]], { color: C.stream, kind: "resp",
    label: "decision (or 503 → fail open)", lw: 1.7, seg: 2, dy: 0.13 });
  d.endStep();
  // dependencies under the API
  const red = d.icon(s, "redis", 6.95, 4.15, 0.5, "Redis: live features\n(90-day history, failures,\ncustomers per device)", { fs: 8.5, lw: 1.8, lh: 0.6 });
  const vs = d.icon(s, "vllm", 8.95, 4.15, 0.5, "vLLM scorer\nQwen2.5-0.5B student, FP8\nmicro-batch 10 ms / 64", { fs: 8.5, lw: 1.8, lh: 0.6 });
  const ve = d.icon(s, "vllm", 11.0, 4.15, 0.5, "vLLM explainer\nQwen2.5-1.5B student, AWQ\nJSON, grounded, checked", { fs: 8.5, lw: 1.8, lh: 0.6 });
  // each dependency: the request down (solid), what it returns up (dashed)
  const pair = (col, ic, req, resp) => {
    const cx = 4.55 + col * 1.04 + 0.47;
    d.arrow(s, [[cx - 0.07, 2.62], [cx - 0.07, 3.88], [ic.cx - 0.07, 3.88], [ic.cx - 0.07, ic.y]], { color: "ED7100", width: 1 });
    d.arrow(s, [[ic.cx + 0.07, ic.y], [ic.cx + 0.07, 3.8], [cx + 0.07, 3.8], [cx + 0.07, 2.62]], { color: "ED7100", width: 1, kind: "resp" });
    d.text(s, [{ text: req + "\n", options: { color: "ED7100" } }, { text: resp, options: { color: "ED7100", italic: true } }],
      ic.cx + 0.14, ic.y - 0.3, 1.25, 0.3, { fontSize: 7 });
  };
  d.step(2);
  pair(3, red, "↓ customer, device", "↑ history (3 sorted sets)");
  pair(4, vs, "↓ prompts (batched)", "↑ 9 logits");
  pair(7, ve, "↓ prompt + JSON schema", "↑ explanation JSON");
  d.endStep();
  // what goes wrong and what happens
  facts(d, s, 0.4, 3.85, 5.95, 3.15, "When something fails", [
    "Redis slow or down: features from the request alone, feature_source = FEATURES_DEGRADED.",
    "Scorer error: HTTP 503; the stream fails open (ALLOW, counted, alarm scoring-unreachable).",
    "Explainer slow or invalid: the reason-code template is returned; ALLOW explanations are written later to the audit log.",
    "Guard on every explanation: valid JSON, every number found in the input, codes agree with the scorer.",
    "Only a run with status candidate is served in production; bundle.json and the feature version are checked first.",
  ], { fs: 9.5 });
  facts(d, s, 6.55, 5.6, 6.4, 1.4, "Tokens and audit", [
    "Service token (stream, console) and admin token (thresholds, lists, activation): Secrets Manager argus-prod/app.",
    "Every decision: audit.jsonl on the GPU host, shipped to the S3 audit bucket (scoring-audit/) every 5 min; the stream's decisions go there too (decisions/). Object Lock.",
  ], { fs: 9.5 });
  d.lineLegend(s, 10.5, 0.3);
  d.footer(s, n, "scoring_api/argus_api, README section 6");
}

// ------------------------------------------------------------------ 6. the GPU host
function gpuhost(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "The GPU serving host, opened up", "EC2 g6.xlarge (NVIDIA L4, 24 GB), Deep Learning AMI; no SSH; it keeps itself up to date from S3 and SSM");
  d.group(s, 3.3, 1.2, 6.6, 5.0, "EC2 g6.xlarge: Docker Compose at /opt/argus (written by Terraform user data)", { color: "ED7100", icon: "ec2-instance", fs: 9.5 });
  const api = d.icon(s, "fastapi", 3.65, 1.75, 0.5, "scoring\nFraud Model API :8080", { fs: 8.5, lw: 1.5 });
  const vs = d.icon(s, "vllm", 5.35, 1.75, 0.5, "vllm-scorer (FP8)\ninternal only", { fs: 8.5, lw: 1.4 });
  const ve = d.icon(s, "vllm", 6.95, 1.75, 0.5, "explainer (AWQ)\n:8000", { fs: 8.5, lw: 1.3 });
  const rd = d.icon(s, "redis", 8.55, 1.75, 0.5, "redis 7.4.2\nAOF, password", { fs: 8.5, lw: 1.2 });
  d.arrow(s, [[api.r, api.cy - 0.06], [vs.x, api.cy - 0.06]], { color: C.model, width: 1, label: "prompts", lw: 0.7 });
  d.arrow(s, [[vs.x, api.cy + 0.08], [api.r, api.cy + 0.08]], { color: C.model, width: 1, kind: "resp", label: "9 logits", lw: 0.7, dy: 0.13 });
  d.arrow(s, [[api.cx - 0.1, api.y], [api.cx - 0.1, 1.62], [ve.cx, 1.62], [ve.cx, ve.y]], { color: C.model, width: 1,
    label: "prompt → explanation JSON", seg: 1, lw: 1.5, dx: 0.55, dy: 0.1 });
  d.arrow(s, [[api.cx + 0.1, api.y], [api.cx + 0.1, 1.55], [rd.cx, 1.55], [rd.cx, rd.y]], { color: C.req, width: 1,
    label: "read history,\nwrite the attempt", seg: 1, lw: 0.95, lh: 0.3, dx: 1.72, dy: 0.27 });
  d.io(s, 3.45, 2.6, 6.3, "transactions from the stream and the console (:8080); models/ and code from S3",
    "the decision → the caller; every decision → audit.jsonl → S3 audit (every 5 min) and daily drift (PSI) → CloudWatch", { h: 0.3, fs: 8 });
  d.text(s, "systemd units", 3.5, 2.95, 3, 0.25, { fontSize: 10, bold: true, color: C.ink });
  [["argus-serving.service", "at every boot: refresh.sh boot"], ["argus-models.timer", "every 5 min: refresh.sh models"],
    ["argus-drift.timer", "daily 00:30 UTC: drift --publish (PSI)"]].forEach(([t, dt], i) =>
    d.card(s, 3.5 + i * 2.1, 3.25, 1.95, 0.6, t, dt, { color: C.line, fs: 8.5, dfs: 7.5 }));
  d.text(s, "refresh.sh, in order", 3.5, 4.0, 3, 0.25, { fontSize: 10, bold: true, color: C.ink });
  d.steps(s, [
    [1, "ED7100", "New code version in SSM /<name>/code? Download the tarball from S3, docker build argus-training, then argus-scoring."],
    [2, "ED7100", "The dataset archive (data bucket) → data/ when it changed; aws s3 sync models/ → outputs/ (registered runs only)."],
    [3, "ED7100", "promote(): MLflow's production alias moved to a candidate → SSM active-run; the version is tagged promotion (active or refused)."],
    [4, "ED7100", "Read SSM /<name>/active-run; write .env from Secrets Manager (tokens, Redis password)."],
    [5, "ED7100", "docker compose up: the scorer and explainer profiles only if the run's bundle has them."],
    [6, "ED7100", "Publish the CloudWatch metric LiveModel (alarm no-live-model when it drops)."],
  ], 3.5, 4.3, 6.3, 0.32, 8.5);
  // outside
  const s3 = d.icon(s, "s3-bucket-with-objects", 0.6, 1.5, 0.5, "S3: code/ models/;\nthe dataset archive", { fs: 8.5, lw: 1.6 });
  const ssm = d.icon(s, "ssm-parameter-store", 0.6, 2.85, 0.5, "SSM parameters:\nactive-run, code", { fs: 8.5, lw: 1.5 });
  const sm = d.icon(s, "secrets-manager", 0.6, 4.2, 0.5, "Secrets Manager\nargus-prod/app", { fs: 8.5, lw: 1.5 });
  const sess = d.icon(s, "ssm-session-manager", 0.6, 5.5, 0.5, "Session Manager\n(operator shell)", { fs: 8.5, lw: 1.5 });
  [[s3, "every 5 min"], [ssm, "boot, 5 min"], [sm, "boot, 5 min"], [sess, "on demand"]].forEach(([ic, l]) =>
    d.arrow(s, [[ic.r + 0.05, ic.cy], [3.3, ic.cy]], { color: C.model, kind: ic === sess ? "ctl" : undefined, label: l, lw: 0.8, dy: -0.13 }));
  const cwl = d.icon(s, "cloudwatch-logs", 10.55, 1.5, 0.5, "CloudWatch Logs\n/ec2/<name>/gpu-host\n(awslogs driver)", { fs: 8.5, lw: 1.6, lh: 0.6 });
  const cwm = d.icon(s, "cloudwatch-alarm", 10.55, 2.95, 0.5, "Metrics: LiveModel,\nDriftPSI*; alarms", { fs: 8.5, lw: 1.6 });
  const con = d.icon(s, "fargate", 10.55, 4.25, 0.5, "Console: Promote, Activate\n(SSM + SendCommand)", { fs: 8.5, lw: 1.7 });
  const st = d.icon(s, "fargate", 10.55, 5.45, 0.5, "Stream service\nscores :8080", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[9.9, cwl.cy], [cwl.x, cwl.cy]], { color: C.ops, kind: "ctl", label: "container logs", lw: 0.8, dx: -0.06, dy: -0.13 });
  d.arrow(s, [[9.9, cwm.cy], [cwm.x, cwm.cy]], { color: C.ops, kind: "ctl", label: "metrics", lw: 0.6, dy: -0.13 });
  d.arrow(s, [[con.x, con.cy], [9.9, con.cy]], { color: C.req, kind: "ctl", label: "SSM: refresh.sh\nmodels now", lw: 0.85, lh: 0.3, dx: -0.1, dy: -0.22 });
  d.arrow(s, [[st.x, st.cy - 0.06], [9.9, st.cy - 0.06]], { color: C.stream, label: "transaction", lw: 0.8 });
  d.arrow(s, [[9.9, st.cy + 0.08], [st.x, st.cy + 0.08]], { color: C.stream, kind: "resp", label: "decision", lw: 0.8, dy: 0.13 });
  d.text(s, "A new model goes live only when its run is registered (models/<run>/bundle.json), is a candidate and is made the active run " +
    "(console Promote, or MLflow's production alias): within 5 minutes, or at once when the console sends the command.", 3.3, 6.35, 6.6, 0.55,
    { fontSize: 9, color: C.muted, italic: true });
  d.lineLegend(s, 10.5, 0.3);
  d.footer(s, n, "deploy/terraform/modules/gpu_host (+ templates/gpu_*.tftpl)");
}

// ------------------------------------------------------------------ 7. real-time stream
function stream(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Real-time stream", "Every transaction scored and kept: Kinesis in, the Fraud Model API, Kinesis out, Firehose to a locked audit bucket");
  d.group(s, 2.25, 1.45, 4.2, 2.6, "Stream service (ECS Fargate, 0.5 vCPU / 1 GB)", { color: C.stream, icon: "fargate", fs: 9.5 });
  const inj = d.icon(s, "browser", 0.55, 1.85, 0.5, "Console: start, stop,\ninject a transaction", { fs: 8.5, lw: 1.6 });
  const src = d.icon(s, "s3-bucket", 0.55, 3.1, 0.5, "S3 data: holdout/\n(replayed)", { fs: 8.5, lw: 1.3 });
  d.card(s, 2.45, 1.85, 3.8, 0.7, "/live API :8003 (behind /live/* on the load balancer)", "producer control (X-Control-Key); analytics rebuilt " +
    "from the decisions stream after a restart", { color: C.stream, fill: C.white });
  d.card(s, 2.45, 2.95, 1.6, 0.8, "Producer", "holdout, synthetic or mix;\nstamped with the time now", { color: C.stream, fill: "F4ECFF" });
  d.card(s, 4.6, 2.95, 1.65, 0.8, "Processor", "reads, scores in batches,\nwrites decisions", { color: C.stream, fill: "F4ECFF" });
  d.arrow(s, [[inj.r, inj.cy - 0.06], [2.45, inj.cy - 0.06]], { color: C.req, label: "control (key)", lw: 0.85 });
  d.arrow(s, [[2.45, inj.cy + 0.08], [inj.r, inj.cy + 0.08]], { color: C.req, kind: "resp", label: "state, events", lw: 0.85, dy: 0.13 });
  d.arrow(s, [[src.r, src.cy], [2.45, src.cy]], { color: C.stream });
  d.arrow(s, [[3.25, 2.55], [3.25, 2.95]], { color: C.ctl, width: 1 });
  const kt = d.icon(s, "kinesis-data-streams", 2.98, 4.75, 0.55, "Kinesis transactions\n1+ shards or ON_DEMAND", { fs: 8.5, lw: 1.5 });
  const kd = d.icon(s, "kinesis-data-streams", 6.6, 4.75, 0.55, "Kinesis decisions\n24 h, KMS", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[3.25, 3.75], [3.25, kt.y]], { color: C.stream, label: "PutRecords", lw: 0.75, dx: -0.45 });
  d.arrow(s, [[kt.r, kt.cy], [4.95, kt.cy], [4.95, 3.75]], { color: C.stream, label: "GetRecords", lw: 0.75, seg: 1, dx: -0.45, dy: 0.15 });
  d.arrow(s, [[5.85, 3.75], [5.85, kd.cy], [kd.x, kd.cy]], { color: C.stream, label: "every decision", lw: 0.95, seg: 0, dx: 0.5, dy: 0.25 });
  const api = d.icon(s, "fastapi", 8.2, 2.95, 0.55, "Fraud Model API :8080\n(GPU host)", { fs: 8.5, lw: 1.4 });
  d.arrow(s, [[6.25, 3.12], [api.x, 3.12]], { color: C.stream, label: "score (0.3 s timeout); outcomes", lw: 1.7, dy: -0.13 });
  d.arrow(s, [[api.x, 3.4], [6.25, 3.4]], { color: C.stream, kind: "resp", label: "decision (503 → fail open)", lw: 1.5, dy: 0.14 });
  const fh = d.icon(s, "data-firehose", 9.0, 4.75, 0.55, "Firehose\n60 s or 5 MB, gzip", { fs: 8.5, lw: 1.4 });
  const s3a = d.icon(s, "s3-bucket", 11.3, 4.75, 0.55, "S3 audit: decisions/\nkept 5 years, Object Lock\n(GOVERNANCE by default)", { fs: 8.5, lw: 1.8, lh: 0.6 });
  d.arrow(s, [[kd.r, kd.cy], [fh.x, fh.cy]], { color: C.stream });
  d.arrow(s, [[fh.r, fh.cy], [s3a.x, s3a.cy]], { color: C.stream });
  const sns = d.icon(s, "sns", 9.4, 1.6, 0.5, "SNS fraud-actions\n(every BLOCK)", { fs: 8.5, lw: 1.4 });
  const cw = d.icon(s, "cloudwatch", 11.4, 1.6, 0.5, "CloudWatch Argus/prod\nmetrics every 60 s", { fs: 8.5, lw: 1.6 });
  d.arrow(s, [[6.0, 2.95], [6.0, 2.75], [6.7, 2.75], [6.7, 1.3], [cw.cx, 1.3], [cw.cx, cw.y]], { color: C.ops, kind: "ctl", label: "counts, latency", lw: 0.9, seg: 4, dx: 0.5 });
  d.arrow(s, [[sns.cx, 1.3], [sns.cx, sns.y]], { color: C.ops, kind: "event", label: "BLOCK", lw: 0.5, dx: 0.35 });
  facts(d, s, 9.45, 2.75, 3.5, 1.4, "Alarms on the stream", [
    "kinesis-lag (iterator age > 60 s), kinesis-throttled (shards full), scoring-unreachable (fail-open), scoring-auth, missed-fraud, block-rate anomaly.",
  ], { fs: 9 });
  facts(d, s, 0.4, 6.1, 7.0, 0.85, "On the laptop", [
    "The same stream service on Kinesis in Floci (compose profile stream), scoring against the local API: .\\argus.ps1 stream.",
  ], { fs: 9 });
  facts(d, s, 7.6, 6.1, 5.35, 0.85, "Festive peak (README 16b)", [
    "kinesis_shards ≥ 3 (2,800 TPS) or kinesis_mode = ON_DEMAND; the reader follows a reshard within a minute.",
  ], { fs: 9 });
  d.lineLegend(s, 10.5, 0.3);
  d.footer(s, n, "stream/argus_stream, deploy/terraform/modules/streaming");
}

// ------------------------------------------------------------------ 7b. the Live stream page, animated
function streamPage(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "The Live stream page: every transaction, animated", "Our pipeline as it runs: Kinesis shards, the stream scorer, the API's steps, the decision; the same on Floci and on AWS");
  const ALLOW = "1E8449", REVIEW = "B7950B", BLOCK = "C0392B", GREY = "AAB7B8";
  d.card(s, 0.4, 2.55, 1.35, 0.95, "Producer", "holdout, synthetic,\nattack waves", { color: C.stream, fill: "F4ECFF", fs: 9.5, dfs: 8 });
  d.group(s, 2.05, 1.3, 3.35, 3.45, "Kinesis argus-transactions", { color: C.stream, icon: "kinesis-data-streams", fs: 9.5 });
  const lanes = [["shard …0000", "310/s · lag 40 ms · seq …8412", false], ["shard …0001", "295/s · lag 35 ms · seq …9077", false],
    ["shard …0002 (closed by a reshard)", "0/s · its children carry on", true]];
  lanes.forEach(([t, dt, closed], i) => {
    const y = 1.8 + i * 0.95;
    s.addShape(d.S.ROUNDED_RECTANGLE, { x: 2.2, y, w: 3.05, h: 0.7, rectRadius: 0.06, fill: { color: closed ? C.white : "F4ECFF" },
      line: { color: C.stream, width: 0.75, dashType: closed ? "dash" : "solid" } });
    d.text(s, t, 2.3, y + 0.05, 2.9, 0.22, { fontSize: 8.5, bold: true });
    d.text(s, dt, 2.3, y + 0.27, 2.9, 0.2, { fontSize: 7.5, color: C.muted });
    if (!closed) [0, 1, 2].forEach((k) => s.addShape(d.S.OVAL, { x: 2.45 + k * 0.85 + i * 0.3, y: y + 0.5, w: 0.13, h: 0.13,
      fill: { color: GREY }, line: { color: GREY } }));
  });
  d.arrow(s, [[1.75, 3.02], [2.05, 3.02]], { color: C.stream });
  d.card(s, 5.7, 2.55, 1.35, 0.95, "Stream scorer", "reads every shard,\nscores in batches", { color: C.stream, fill: "F4ECFF", fs: 9.5, dfs: 8 });
  d.arrow(s, [[5.4, 3.02], [5.7, 3.02]], { color: C.stream });
  d.group(s, 7.35, 1.3, 2.3, 2.95, "Fraud Model API", { color: C.req, icon: "fastapi", fs: 9.5 });
  [["hard rule", "blocked devices (FR-RE-02)"], ["Redis features", "the customer's history"], ["scorer", "LLM (vLLM) or XGBoost"]].forEach(([t, dt], i) =>
    d.card(s, 7.5, 1.75 + i * 0.78, 2.0, 0.62, t, dt, { color: C.req, fill: "EAF2FB", fs: 9, dfs: 7.5 }));
  d.arrow(s, [[7.05, 3.02], [7.35, 3.02]], { color: C.stream });
  d.arrow(s, [[6.38, 3.5], [6.38, 4.55], [9.95, 4.55]], { color: C.ctl, dash: "dash", width: 1, label: "API down (breaker open): fail-open, ALLOW < ₹10,000, else REVIEW", lw: 3.6, seg: 1, dy: -0.14 });
  const bins = [["ALLOW", ALLOW, "1,842"], ["REVIEW", REVIEW, "203"], ["BLOCK", BLOCK, "57"]];
  bins.forEach(([t, col, cnt], i) => {
    const y = 1.45 + i * 0.95;
    d.card(s, 10.05, y, 1.25, 0.75, t, cnt, { color: col, fill: C.white, tcolor: col, fs: 10, dfs: 9, lw: 1.25 });
    d.arrow(s, [[9.65, y + 0.37], [10.05, y + 0.37]], { color: col, width: 1 });
    s.addShape(d.S.OVAL, { x: 9.72, y: y + 0.3, w: 0.14, h: 0.14, fill: { color: col }, line: { color: i === 2 ? C.white : col, width: 1.5 } });
  });
  const kd = d.icon(s, "kinesis-data-streams", 11.85, 1.55, 0.45, "decisions\nwritten / throttled", { fs: 8, lw: 1.3 });
  const s3a = d.icon(s, "s3-bucket", 11.85, 3.15, 0.45, "S3 audit\n(Firehose)", { fs: 8, lw: 1.1 });
  d.arrow(s, [[11.3, 1.8], [kd.x, kd.cy]], { color: C.stream, width: 1 });
  d.arrow(s, [[kd.cx, 2.45], [kd.cx, s3a.y]], { color: C.stream, width: 1 });
  d.text(s, "SNS: every BLOCK", 11.45, 4.2, 1.5, 0.25, { fontSize: 8, color: BLOCK, italic: true, align: "center" });
  facts(d, s, 0.4, 5.0, 4.1, 1.95, "What moves", [
    "One token per decided transaction, in its own shard's lane.",
    "Grey until decided, then the decision's colour; a white ring marks a true fraud.",
    "Click a token or a feed row: that transaction's trace (shard, sequence, steps, latency).",
  ], { fs: 9 });
  facts(d, s, 4.65, 5.0, 4.1, 1.95, "Where the numbers come from", [
    "The stream's /live state: per shard records, lag and sequence from the reader; open and closed shards from DescribeStreamSummary.",
    "Decisions written and throttled from the producer. Nothing is simulated in the browser.",
  ], { fs: 9 });
  facts(d, s, 8.9, 5.0, 4.05, 1.95, "Same everywhere", [
    "Locally on Floci (.\\argus.ps1 stream) and on AWS (Fargate + Kinesis).",
    "Motion stops when the system asks for reduced motion.",
    "frontend/src/features/stream/PipelineFlow.tsx, flow.ts.",
  ], { fs: 9 });
  d.footer(s, n, "stream/argus_stream/processor.py (state.kinesis), frontend/src/features/stream");
}

// ------------------------------------------------------------------ 8. training on Hyperstack
function training(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Training on Hyperstack: two ways to start", "One VM per run (1, 2 or 4 A100s), created for it and deleted after; the same scripts run on the VM either way");
  // lane A
  d.group(s, 0.4, 1.2, 12.55, 2.45, "A (S3, S4a). From the operator's machine: hs.py pipeline (local UI: Operations → Train on Hyperstack)", { color: C.local, icon: "laptop", fs: 10 });
  const a = [["Create", "VM argus-laptop-<run>\n(--flavor: 1, 2 or 4 A100s),\nSSH 22 from your /32 only"], ["Push", "code + dataset as a tar\nover SSH; HF key via\nstdin into .env (600)"],
    ["Set up", "setup_vm.sh: Docker,\nNVIDIA toolkit, image,\ndata, model download"], ["Train", "train.sh in tmux: the\n17-stage ladder; the log\nfollowed every minute"],
    ["Download", "tar over SSH, checked\nagainst bundle.json; a failed\nrun too (--resume later)"], ["Delete", "the VM, on every exit\n(kept with --keep-vm, or\nif the run is only there)"]];
  a.forEach(([t, dt], i) => {
    const x = 0.65 + i * 2.05;
    d.card(s, x, 1.7, 1.8, 1.05, t, dt, { color: C.local, fill: C.localFill, fs: 10, dfs: 8 });
    if (i < a.length - 1) d.arrow(s, [[x + 1.8, 2.22], [x + 2.05, 2.22]], { color: C.train });
  });
  d.text(s, "This machine should stay awake: it follows the run and deletes the VM. If it sleeps, check warns and the AWS reaper deletes the VM once the run is in S3 (never --keep-vm).",
    0.65, 2.95, 12.2, 0.3, { fontSize: 9, color: C.muted, italic: true });
  d.text(s, [{ text: "S4a, AWS up later: ", options: { bold: true } }, { text: "python deploy/ops.py up, then ops.py handover-env --write, then hs.py handover <run> sends the laptop copy to S3 " +
    "handover/<run>/. With the hand-over key already in .env, the VM uploads the bundle itself (train.sh)." }],
    0.65, 3.22, 12.2, 0.3, { fontSize: 9, color: C.text });
  // lane B
  d.group(s, 0.4, 3.8, 12.55, 2.45, "B (S4b). From AWS: the console's Launch page (Train on Hyperstack), or the monthly / quarterly schedule", { color: "ED7100", icon: "aws-cloud-plain", fs: 10 });
  const b = [["Start", "retrain Lambda: profile,\nsize, overrides, resume;\none VM at a time"], ["Create", "Hyperstack API: VM\nargus-train-<run> with\ncloud-init (no SSH)"],
    ["Boot", "presigned S3 URLs (6 h):\ncode tarball and .env;\nsetup_vm.sh"], ["Train", "train.sh: the ladder;\nprogress to S3 live/\nevery minute"],
    ["Upload", "upload-only key: bundle,\nbundle.json last; failed:\npartial.tar to resume"], ["Reaper", "every 30 min: done, FAILED,\nERROR or > 30 h; laptop VMs\nonce their run is in S3"]];
  b.forEach(([t, dt], i) => {
    const x = 0.65 + i * 2.05;
    d.card(s, x, 4.3, 1.8, 1.05, t, dt, { color: "ED7100", fill: "FEF5E7", fs: 10, dfs: 8 });
    if (i < b.length - 1) d.arrow(s, [[x + 1.8, 4.82], [x + 2.05, 4.82]], { color: C.train });
  });
  d.text(s, "Nothing on the laptop: the console starts it (or ops.py retrain start); the Hyperstack key stays in Secrets Manager. Watch it live (Runs); a failure e-mails the last 100 log lines.",
    0.65, 5.55, 12.2, 0.3, { fontSize: 9, color: C.muted, italic: true });
  // the VM's sources
  [["git-repository", "The dataset: in the code\n(argus_sample_data/)"], ["hugging-face", "Hugging Face: Qwen2.5,\nMistral (ungated)"],
    ["docker", "Docker Hub, PyPI:\nthe training image"], ["hyperstack-mark", "A100 80 GB, CANADA-1,\nUbuntu 22.04 + CUDA"]].forEach(([ic, l], i) =>
    d.icon(s, ic, 0.75 + i * 3.1, 6.35, 0.42, "", {}) && d.text(s, l, 1.25 + i * 3.1, 6.38, 2.5, 0.42, { fontSize: 8.5 }));
  d.footer(s, n, "deploy/hyperstack/hs.py, deploy/terraform/modules/functions/src/retrain.py");
}

module.exports = { scenarios, paths, network, secgroups, request, gpuhost, stream, streamPage, training, facts };
