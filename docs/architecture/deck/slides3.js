// Slides 12-23: the ladder, the hand-over, model approval, S3, identity, logs, CI/CD, the local stack, the rehearsal, the UIs, setup.
const { C } = require("./lib");
const { facts } = require("./slides2");

// ------------------------------------------------------------------ 9. the training ladder
function ladder(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Inside a training run: 17 stages", "training/argus_ft/pipeline.py; the same ladder on a laptop GPU (smoke) and on the A100 (prod)");
  const G = "2E8540", GF = "EAF5EC", O = "ED7100", OF = "FEF5E7", P = C.vpc, PF = "F4ECFF";
  const chip = (x, y, num, name, what, col, fill) => d.card(s, x, y, 1.42, 0.78, num + "  " + name, what, { color: col, fill, fs: 9, dfs: 7.5 });
  // row 1: data and the baseline
  d.text(s, "DATA", 0.4, 1.3, 1.5, 0.2, { fontSize: 8, bold: true, color: G, charSpacing: 2 });
  const r1 = [["0", "data_checks", "leakage, time order,\nquality report"], ["0b", "features", "replay through the\nlive feature code"],
    ["0c", "redact", "PII masking, dedup,\nleak audit"], ["1", "xgboost", "the baseline to\nbeat (FR-ML-01)"], ["2", "pilot", "3 models × 2 formats,\nshort LoRA runs"]];
  r1.forEach(([a, b, c], i) => { chip(0.4 + i * 1.62, 1.55, a, b, c, G, GF); if (i < 4) d.arrow(s, [[1.82 + i * 1.62, 1.94], [2.02 + i * 1.62, 1.94]], { color: G, width: 1 }); });
  // the gate
  s.addShape(d.S.DIAMOND, { x: 8.55, y: 1.45, w: 1.6, h: 1.0, fill: { color: "FFF4CC" }, line: { color: "B7950B", width: 1 } });
  d.text(s, "week-8 gate\nLLM − XGBoost\nPR-AUC ≥ 0.03?", 8.6, 1.6, 1.5, 0.7, { fontSize: 8, bold: true, align: "center", valign: "middle" });
  d.arrow(s, [[8.3, 1.94], [8.55, 1.94]], { color: G, width: 1 });
  d.card(s, 10.7, 1.55, 2.25, 0.78, "no → HYBRID", "XGBoost scores, the LLM explains;\nthe LLM scorer stages are skipped", { color: "B7950B", fill: "FFF9E6", fs: 9, dfs: 7.5 });
  d.arrow(s, [[10.15, 1.94], [10.7, 1.94]], { color: "B7950B", width: 1, label: "no", lw: 0.3, dy: -0.12 });
  d.arrow(s, [[9.35, 2.45], [9.35, 2.6], [1.1, 2.6], [1.1, 3.3]], { color: "B7950B", width: 1, label: "yes: the LLM path", seg: 1, lw: 1.3, dy: -0.12 });
  // row 2: teachers
  d.text(s, "TEACHERS (7B class)", 2.4, 3.05, 2.5, 0.2, { fontSize: 8, bold: true, color: O, charSpacing: 2 });
  const r2 = [["3", "cpt", "continued pre-training\non the fraud corpus"], ["4a", "sft_scorer", "fraud head + 8\nreason heads"], ["4b", "sft_explainer", "JSON reason codes\n+ explanation"],
    ["5", "dpo", "explainer preference\ntuning, kept if better"]];
  r2.forEach(([a, b, c], i) => { chip(0.4 + i * 1.62, 3.3, a, b, c, O, OF); if (i < 3) d.arrow(s, [[1.82 + i * 1.62, 3.69], [2.02 + i * 1.62, 3.69]], { color: O, width: 1 }); });
  d.arrow(s, [[5.97, 4.08], [5.97, 4.3], [1.1, 4.3], [1.1, 4.7]], { color: O, width: 1 });
  // row 3: students and checks
  d.text(s, "STUDENTS AND CHECKS", 2.4, 4.45, 3, 0.2, { fontSize: 8, bold: true, color: P, charSpacing: 2 });
  const r3 = [["6a", "distill_scorer", "Qwen2.5-0.5B student\n(soft targets, T = 2)"], ["6b", "distill_explainer", "Qwen2.5-1.5B student\non the DPO teacher"],
    ["7", "quantize", "FP8 scorer,\nAWQ 4-bit explainer"], ["7b", "memorisation", "verbatim probes\n(FR-ML-13)"], ["8", "calibrate", "Platt / isotonic, ECE,\nthresholds, fairness"]];
  r3.forEach(([a, b, c], i) => { chip(0.4 + i * 1.62, 4.7, a, b, c, P, PF); if (i < 4) d.arrow(s, [[1.82 + i * 1.62, 5.09], [2.02 + i * 1.62, 5.09]], { color: P, width: 1 }); });
  // row 4: verdict and registry
  d.arrow(s, [[7.59, 5.48], [7.59, 5.9], [1.9, 5.9], [1.9, 6.2]], { color: P, width: 1 });
  d.card(s, 0.4, 6.2, 3.0, 0.78, "9  acceptance (untouched holdout)", "the served scorer + frozen calibrator → GO / NO-GO;\nthe drift reference", { color: "C0392B", fill: "FDEDEC", fs: 9, dfs: 7.5 });
  d.arrow(s, [[3.4, 6.59], [3.65, 6.59]], { color: "C0392B", width: 1 });
  d.card(s, 3.65, 6.2, 3.0, 0.78, "registry", "MLflow (data, config, metrics, models, status);\nbundle.json: every served file + sha256", { color: C.ink, fill: C.paper, fs: 9, dfs: 7.5 });
  // right: statuses, base models
  s.addTable([
    [{ text: "Run status", options: { bold: true, color: C.white, fill: { color: C.ink } } }, { text: "Means", options: { bold: true, color: C.white, fill: { color: C.ink } } },
      { text: "Live in production?", options: { bold: true, color: C.white, fill: { color: C.ink } } }],
    ["candidate", "measured and GO on the holdout", { text: "yes", options: { bold: true, color: "1E8449" } }],
    ["rejected", "measured, NO-GO", "no"],
    ["unverified", "no acceptance, a failed stage, or another branch than the gate measured", "no"],
    ["test", "a smoke-profile run", "never (test API only)"],
  ], { x: 8.45, y: 2.75, w: 4.5, colW: [0.95, 2.35, 1.2], fontFace: "Calibri", fontSize: 8.5, color: C.text,
    border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 4, 2, 4] });
  d.text(s, "run_status.py is the one rule (an identical copy in the platform, kept equal by a test).", 8.45, 4.75, 4.5, 0.3,
    { fontSize: 8, italic: true, color: C.muted });
  facts(d, s, 8.45, 5.15, 4.5, 1.6, "Models, GPUs and failures", [
    "Pilot: Qwen2.5-7B, Mistral-7B-v0.3, Qwen2.5-1.5B (all ungated); the winner becomes the teacher.",
    "On 2+ GPUs the scorer branch (4a, 6a) runs beside the explainer branch (3, 4b, 5, 6b).",
    "A failed stage stops the run; --resume continues from the first unfinished stage.",
  ], { fs: 9 });
  d.footer(s, n, "README section 4, training/configs/prod_a100.yaml");
}

// ------------------------------------------------------------------ 10. hand-over, registry, serving
function handover(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "From a finished run to a live model", "The VM can only upload; AWS checks every file before anything can be served");
  const vm = d.icon(s, "hyperstack-mark", 0.55, 1.6, 0.55, "Training VM\n(or a laptop copy)", { fs: 8.5, lw: 1.4 });
  d.card(s, 1.75, 1.45, 2.05, 0.95, "train.sh → bundle.py → upload.sh", "bundle.json lists every served\nfile + sha256; files first,\nbundle.json last", { color: C.train, fill: "EAF5EC", fs: 8.5, dfs: 7.5 });
  d.arrow(s, [[vm.r, 1.88], [1.75, 1.88]], { color: C.train });
  const ho = d.icon(s, "s3-bucket-with-objects", 4.55, 1.6, 0.55, "S3 handover/<run>/\n(upload-only key)", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[3.8, 1.88], [ho.x, 1.88]], { color: C.model, label: "PutObject only", lw: 0.7, fs: 7, dy: -0.13 });
  const reg = d.icon(s, "lambda-function", 7.05, 1.6, 0.55, "Registrar Lambda\n(in the VPC)", { fs: 8.5, lw: 1.4 });
  d.arrow(s, [[ho.r, 1.88], [reg.x, 1.88]], { color: C.model, kind: "event", label: "S3 event: */bundle.json", lw: 1.35, dy: -0.13 });
  d.steps(s, [
    [1, C.model, "read bundle.json: {run, status, files [path, bytes, sha256]}"],
    [2, C.model, "each file: check bytes + sha256, copy to models/<run>/"],
    [3, C.model, "register in MLflow (REST through Cloud Map), tagged run + status"],
    [4, C.model, "e-mail through SNS: \"ARGUS run registered\" (or why it was refused)"],
  ], 8.1, 1.35, 4.9, 0.34, 8.5);
  const mdl = d.icon(s, "s3-bucket-with-objects", 7.05, 3.55, 0.55, "S3 models/<run>/\n(verified copies)", { fs: 8.5, lw: 1.4 });
  const mlf = d.icon(s, "mlflow", 4.6, 3.6, 0.45, "MLflow registry\n(RDS + s3 mlflow/)", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[reg.cx, reg.b + 0.45], [reg.cx, mdl.y]], { color: C.model, label: "copy", lw: 0.4, dx: 0.3 });
  d.arrow(s, [[reg.x + 0.06, 2.05], [6.1, 2.05], [6.1, mlf.cy], [mlf.r, mlf.cy]], { color: C.model, label: "register", lw: 0.6, seg: 1, dx: -0.35 });
  // activation
  const con = d.icon(s, "browser", 0.55, 3.6, 0.5, "Registry → Promote\n(two people)", { fs: 8.5, lw: 1.5 });
  d.card(s, 1.9, 3.45, 2.2, 0.85, "Only a candidate", "run_status.py; test, rejected,\nunverified refused before any change", { color: "C0392B", fill: "FDEDEC", fs: 9, dfs: 7.5 });
  d.arrow(s, [[con.r, 3.85], [1.9, 3.85]], { color: C.req });
  const ssm = d.icon(s, "ssm-parameter-store", 2.6, 5.15, 0.5, "SSM /<name>/active-run", { fs: 8.5, lw: 1.5 });
  const cmd = d.icon(s, "systems-manager", 4.6, 5.15, 0.5, "SSM SendCommand:\nrefresh.sh models", { fs: 8.5, lw: 1.5 });
  const gpu = d.icon(s, "ec2-instance", 7.05, 5.15, 0.55, "GPU host: sync models/,\nrestart; MLflow alias\nproduction → that version", { fs: 8.5, lw: 1.7 });
  d.arrow(s, [[3.0, 4.3], [3.0, ssm.y]], { color: C.req, label: "PutParameter", lw: 0.85, dx: -0.5 });
  d.arrow(s, [[ssm.r, ssm.cy], [cmd.x, cmd.cy]], { color: C.req, label: "active run", lw: 0.8 });
  d.arrow(s, [[cmd.r, cmd.cy], [gpu.x, cmd.cy]], { color: C.req, kind: "ctl", label: "now (or within 5 min)", lw: 1.25, dy: -0.13 });
  d.arrow(s, [[mdl.cx, mdl.b + 0.45], [mdl.cx, gpu.y]], { color: C.model, label: "aws s3 sync", lw: 0.75, dx: 0.45 });
  // failure path
  facts(d, s, 8.45, 3.3, 4.5, 1.7, "When the run fails", [
    "train.sh (or the VM's boot) writes handover/<run>/FAILED: exit code and the last 100 log lines.",
    "The reaper (every 30 min) deletes the VM and e-mails those lines; a FAILED older than the VM is ignored.",
    "A run with no bundle.json is never registered; handover/ expires after 14 days.",
  ], { fs: 9 });
  facts(d, s, 8.45, 5.15, 4.5, 1.8, "Other ways in (the next slide: approval)", [
    "A laptop copy (S4a): hs.py handover <run>, or Operations → Hand a laptop copy over to AWS.",
    "Rejected hand-over: Registry → Register again (ops.py register <run>); every sha256 checked again.",
    "MLflow alias production, Scoring → Activate (rollback), ops.py serve <run>: candidate only.",
  ], { fs: 9 });
  d.lineLegend(s, 0.4, 6.5);
  d.footer(s, n, "modules/functions/src/registrar.py, platform activation, modules/gpu_host/templates/gpu_refresh.sh.tftpl");
}

// ------------------------------------------------------------------ 12b. model approval
function approval(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Model approval: MLflow's production alias", "Two ways to approve a registered version; both end in the same SSM active run");
  const R = "C0392B";
  // A: the console
  d.step(1);
  d.text(s, "A. In the console: two people", 0.4, 1.15, 6, 0.25, { fontSize: 11, bold: true, color: C.req });
  const con = d.icon(s, "browser", 0.6, 1.5, 0.5, "Registry → Promote\n(mlops, a reason)", { fs: 8.5, lw: 1.5 });
  d.card(s, 1.95, 1.4, 2.05, 0.75, "Approvals page", "a different signed-in\nperson approves", { color: C.req, fill: "EAF2FB", fs: 9.5, dfs: 7.5 });
  d.card(s, 4.3, 1.4, 2.05, 0.75, "Candidate only", "run_status.py; test, rejected,\nunverified refused", { color: R, fill: "FDEDEC", fs: 9.5, dfs: 7.5 });
  d.arrow(s, [[con.r + 0.25, 1.775], [1.95, 1.775]], { color: C.req });
  d.arrow(s, [[4.0, 1.775], [4.3, 1.775]], { color: C.req });
  d.arrow(s, [[6.35, 1.775], [7.6, 1.775], [7.6, 2.5]], { color: C.req, label: "PutParameter + SendCommand", lw: 1.6, seg: 0, dx: 0.1 });
  // B: MLflow
  d.step(2);
  d.text(s, "B. In MLflow: the registry's own approval", 0.4, 3.2, 6, 0.25, { fontSize: 11, bold: true, color: C.model });
  const mlf = d.icon(s, "mlflow", 0.6, 3.6, 0.5, "MLflow UI: a reviewer\nsets alias production", { fs: 8.5, lw: 1.5 });
  d.card(s, 1.95, 3.48, 2.05, 0.75, "GPU host: promote()", "refresh.sh models, every\n5 min: did the alias move?", { color: C.model, fill: "FEF5E7", fs: 9.5, dfs: 7.5 });
  d.arrow(s, [[mlf.r + 0.25, 3.855], [1.95, 3.855]], { color: C.model, kind: "ctl" });
  s.addShape(d.S.DIAMOND, { x: 4.45, y: 3.38, w: 1.75, h: 0.95, fill: { color: "FFF4CC" }, line: { color: "B7950B", width: 1 }, objectName: d.name("gate") });
  d.text(s, "candidate?\n(its bundle.json)", 4.5, 3.5, 1.65, 0.7, { fontSize: 8.5, bold: true, align: "center", valign: "middle" });
  d.arrow(s, [[4.0, 3.855], [4.45, 3.855]], { color: C.model });
  d.arrow(s, [[6.2, 3.855], [7.6, 3.855], [7.6, 3.1]], { color: C.model, label: "yes: PutParameter", lw: 1.1, seg: 0, dx: 0.05 });
  d.arrow(s, [[5.325, 4.33], [5.325, 4.6]], { color: R, label: "no", lw: 0.3, dx: 0.2 });
  d.card(s, 4.3, 4.6, 2.05, 0.6, "Refused, logged", "version tagged promotion =\nrefused: status …", { color: R, fill: "FDEDEC", fs: 9, dfs: 7.5 });
  d.endStep();
  // the shared end
  d.text(s, "SSM\n/<name>/active-run", 6.15, 2.55, 1.15, 0.45, { fontSize: 8.5, bold: true, align: "right" });
  const ssm = d.icon(s, "ssm-parameter-store", 7.35, 2.55, 0.5);
  const gpu = d.icon(s, "ec2-instance", 8.85, 2.5, 0.6, "GPU host g6.xlarge:\nsyncs models/<run>/, checks\nthe bundle, restarts scoring", { fs: 8.5, lw: 2.0, lh: 0.6 });
  const ver = d.icon(s, "mlflow", 11.55, 2.55, 0.5, "argus-fraud version:\nalias production;\ntag promotion", { fs: 8.5, lw: 1.6, lh: 0.6 });
  d.step(3);
  d.arrow(s, [[ssm.r, ssm.cy], [gpu.x, ssm.cy]], { color: C.model, kind: "ctl", label: "now, or ≤ 5 min", lw: 0.9 });
  d.arrow(s, [[gpu.r, ssm.cy], [ver.x, ssm.cy]], { color: C.model, kind: "event", label: "A: alias moves\nB: active since", lw: 1.1, lh: 0.32, dy: -0.2 });
  d.endStep();
  d.text(s, "Rollback: Scoring → Activate an earlier candidate (path A; the alias follows). A hand-over the registrar rejected: " +
    "Registry → Register again (CLI: ops.py register <run>); every sha256 is checked again.", 6.9, 4.0, 6.05, 0.75, { fontSize: 9, color: C.muted, italic: true });
  // only a candidate, everywhere
  const head = (x) => ({ text: x, options: { bold: true, color: C.white, fill: { color: C.ink } } });
  s.addTable([[head("Path"), head("Where the candidate rule is checked")],
    ["Console: Registry → Promote, Scoring → Activate", "the platform, before any change (run_status.py)"],
    ["MLflow alias production", "the GPU host's promote(): the run's synced bundle.json"],
    ["Fraud Model API (production)", "the bundle and its run status, before a run is loaded"],
    ["python deploy/ops.py serve <run>", "the bundle's status; the active run reset to none if refused"],
  ].map((r, i) => i === 0 ? r : r.map((x) => ({ text: x, options: { fill: { color: i % 2 ? C.white : C.paper } } }))),
    { x: 0.4, y: 5.45, w: 8.1, colW: [3.4, 4.7], fontFace: "Calibri", fontSize: 9, color: C.text, rowH: 0.29,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 5, 2, 5] });
  facts(d, s, 8.75, 5.15, 4.2, 1.8, "Only a candidate goes live", [
    "candidate: measured, GO on the holdout.",
    "test (smoke), rejected, unverified: refused on every path.",
    "Promote never trains or copies: the version must be registered first.",
  ], { fs: 9 });
  d.lineLegend(s, 10.5, 0.3);
  d.footer(s, n, "platform registry + scoring routers, modules/gpu_host/templates/gpu_refresh.sh.tftpl (promote)");
}

// ------------------------------------------------------------------ 11. what is in S3
function buckets(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "What is kept in S3", "Four private, encrypted buckets; every prefix has one writer");
  const cols = [
    { ic: "s3-bucket-with-objects", name: "models", color: "7AA116", rows: [
      ["handover/<run>/", "training VM or hs.py handover (upload-only key)", "14 days"], ["handover/<run>/live/", "the VM, every minute while it trains", "14 days"],
      ["handover/<run>/FAILED", "a failed run (exit code, log tail)", "14 days"], ["models/<run>/", "registrar (verified copies)", "kept"],
      ["mlflow/", "MLflow artefacts", "kept"], ["code/", "ops.py apply (serving code)", "kept"],
      ["retrain/<run>/env", "retrain Lambda (VM secrets)", "1 day, deleted with the VM"], ["reports/weekly/", "weekly report Lambda", "kept"]] },
    { ic: "s3-bucket", name: "data", color: "7AA116", rows: [["dataset/<version>/  current.json  holdout/", "ops.py dataset (ingest.py upload); loaded into RDS argus_data", "kept"]] },
    { ic: "s3-bucket", name: "audit", color: "7AA116", rows: [["decisions/year=/month=/day=", "Firehose (every decision, gzip)", "5 years; Glacier IR after 90 days; Object Lock"],
      ["scoring-audit/<instance>/year=/...", "GPU host, every 5 min (the API's audit log)", "the same"]] },
    { ic: "s3-bucket", name: "logs", color: "7AA116", rows: [["models-access/", "S3 access logs of the models bucket (NFR-08)", "400 days"]] },
  ];
  // models bucket: a full table on the left
  const m = cols[0];
  d.icon(s, m.ic, 0.45, 1.3, 0.55);
  d.text(s, "<name>-models-<account>", 1.1, 1.38, 4, 0.3, { fontSize: 13, bold: true, color: C.ink });
  d.text(s, "versioned, KMS customer key", 1.1, 1.66, 4, 0.22, { fontSize: 9, color: C.muted });
  const head = (t) => ({ text: t, options: { bold: true, color: C.white, fill: { color: C.ink } } });
  s.addTable([[head("Prefix"), head("Written by"), head("Kept")], ...m.rows.map((r, i) => r.map((t, k) => ({ text: t,
    options: { fontFace: k === 0 ? "Consolas" : "Calibri", fill: { color: i % 2 ? C.white : C.paper } } })))],
    { x: 0.45, y: 2.05, w: 7.0, colW: [2.2, 3.0, 1.8], fontFace: "Calibri", fontSize: 9, color: C.text, rowH: 0.36,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 5, 2, 5] });
  // the other three, as cards on the right
  cols.slice(1).forEach((c, i) => {
    const y = 1.3 + i * 1.55;
    s.addShape(d.S.RECTANGLE, { x: 7.9, y, w: 5.05, h: 1.35, fill: { color: C.paper }, line: { color: C.paper } });
    d.icon(s, c.ic, 8.05, y + 0.15, 0.5);
    d.text(s, "<name>-" + c.name + "-<account>", 8.7, y + 0.12, 4.1, 0.28, { fontSize: 12, bold: true, color: C.ink });
    const step = c.rows.length > 1 ? 0.45 : 0.3;  // every prefix of the bucket, one under the other
    c.rows.forEach(([p, w, k], j) => {
      d.text(s, p, 8.7, y + 0.42 + j * step, 4.1, 0.22, { fontSize: 9.5, fontFace: "Consolas", color: C.text });
      d.text(s, w + "  ·  " + k, 8.7, y + 0.64 + j * step, 4.1, c.rows.length > 1 ? 0.22 : 0.5, { fontSize: 8.5, color: C.muted });
    });
  });
  d.text(s, "Who reads what: the GPU host reads models/, code/ and the dataset archive only (and only adds to scoring-audit/); the console reads handover/*/live/ only; " +
    "the producer reads holdout/; nobody but the registrar copies into models/.", 0.45, 5.75, 7.0, 0.6, { fontSize: 9.5, italic: true, color: C.muted });
  d.text(s, "Everything is removed by `ops.py down` (force_destroy; the audit lock is GOVERNANCE by default so that works).",
    7.9, 6.05, 5.05, 0.6, { fontSize: 9.5, italic: true, color: C.muted });
  d.footer(s, n, "deploy/terraform/modules/storage, modules/services, modules/gpu_host");
}

// ------------------------------------------------------------------ 13. ingesting the dataset
function ingest(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Ingesting the dataset: repository → S3 → RDS", "One script (argus_sample_data/ingest.py), one SQL file; the database half runs in a Lambda next to the private database");
  // the flow, left to right
  const repo = d.icon(s, "git-repository", 0.55, 1.55, 0.55, "argus_sample_data/\n(in git; manifest.json)", { fs: 8.5, lw: 1.6 });
  d.card(s, 1.95, 1.4, 2.3, 1.0, "ingest.py check → upload → verify", "sha256, row counts, 6 quality rules;\nnothing is sent if one fails;\ncurrent.json written last", { color: C.ctl, fill: C.paper, fs: 8.5, dfs: 7.5 });
  d.arrow(s, [[repo.r + 0.3, 1.9], [1.95, 1.9]], { color: C.ctl });
  const s3 = d.icon(s, "s3-bucket-with-objects", 5.0, 1.55, 0.55, "S3 data bucket\ndataset/<version>/", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[4.25, 1.9], [s3.x, 1.9]], { color: C.ctl, label: "ops.py", lw: 0.5, dy: -0.13 });
  const lam = d.icon(s, "lambda-function", 7.45, 1.55, 0.55, "dataset Lambda\n(private subnets)", { fs: 8.5, lw: 1.5 });
  d.arrow(s, [[s3.r + 0.3, 1.9], [lam.x, 1.9]], { color: C.model, label: "read shards (VPC endpoint)", lw: 1.6, dy: -0.13 });
  const rds = d.icon(s, "rds-instance", 10.1, 1.55, 0.55, "RDS PostgreSQL 17\ndatabase argus_data", { fs: 8.5, lw: 1.6 });
  d.arrow(s, [[lam.r + 0.3, 1.85], [rds.x, 1.85]], { color: C.model, label: "COPY over TLS, 5432", lw: 1.4, dy: -0.13 });
  d.arrow(s, [[rds.x, 1.99], [lam.r + 0.3, 1.99]], { color: C.model, kind: "resp", label: "report: rows vs manifest", lw: 1.2, dy: 0.13, dx: -0.15 });
  // who starts it
  d.arrow(s, [[lam.cx, 1.12], [lam.cx, lam.y]], { color: C.ctl, kind: "ctl" });
  d.text(s, "invoked by: ops.py up / apply / dataset, the deploy workflow, the console's Dataset page",
    lam.cx + 0.1, 1.05, 3.2, 0.3, { fontSize: 8, color: C.ctl });
  d.text(s, [{ text: "Same instance as MLflow: no extra cost.\n", options: { italic: true } },
    { text: "Read by: ", options: { bold: true } },
    { text: "the dataset report only (console Dataset page, ops.py dataset --report). Training, serving and the stream read the archive and parquet from S3." }],
    11.0, 1.45, 2.15, 1.5, { fontSize: 8, color: C.muted });
  // what the Lambda does
  d.group(s, 0.4, 3.05, 6.3, 3.0, "What the Lambda runs: ingest.py database (one at a time)", { color: "ED7100", icon: "lambda", fs: 9.5 });
  d.steps(s, [
    [1, "ED7100", "create: CREATE DATABASE argus_data if missing; the create section"],
    [2, "ED7100", "a new dataset version, or force: the reset section first (drop, create)"],
    [3, "ED7100", "log the start in ingest_runs (load or reload)"],
    [4, "ED7100", "load: COPY each shard into a staging table, then INSERT … ON CONFLICT DO NOTHING"],
    [5, "ED7100", "lockdown: read-only role argus_reader; nobody else can write"],
    [6, "ED7100", "checks + report: rows per table vs the manifest; every check must be 0"],
    [7, "ED7100", "log the end: ok or failed (with the reason)"],
  ], 0.55, 3.45, 6.0, 0.34, 8.5);
  // the SQL file
  d.group(s, 6.95, 3.05, 6.0, 3.0, "argus_sample_data/sql/argus_dataset.sql: five sections", { color: "1A73E8", icon: "rds", fs: 9.5 });
  [["create", "14 tables (customers … list_entries), indexes,\nthe model_features view, the ingest_runs log"],
   ["lockdown", "argus_reader (SELECT only); REVOKE from PUBLIC"],
   ["checks", "the 6 data-quality rules as one query"],
   ["balance", "fraud % per time split (about 0.6 %)"],
   ["reset", "drops the 14 tables; ingest_runs is kept"]].forEach(([t, w], i) => {
    d.text(s, t, 7.15, 3.45 + i * 0.5, 1.1, 0.3, { fontSize: 9.5, bold: true, fontFace: "Consolas", color: C.ink });
    d.text(s, w, 8.25, 3.42 + i * 0.5, 4.6, 0.45, { fontSize: 8.5, color: C.text });
  });
  // when it runs
  facts(d, s, 0.4, 6.2, 12.55, 0.85, "When it runs", [
    "Every ops.py up / deploy (and the deploy workflow): a no-op when this version is loaded · ops.py dataset [--force | --report] · AWS console: Dataset → Ingest / Re-ingest (mlops, with a reason in the change log).",
  ], { fs: 9 });
  d.footer(s, n, "argus_sample_data/ingest.py, sql/argus_dataset.sql, deploy/terraform/modules/functions (src/dataset.py)");
}

// ------------------------------------------------------------------ 12. identity, secrets, access
function identity(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Identity, secrets and access", "People sign in with Cognito; services use IAM roles; secrets live in Secrets Manager, encrypted with one KMS key");
  // people
  d.group(s, 0.4, 1.3, 4.0, 2.75, "People: Cognito user pool (MFA)", { color: "DD344C", icon: "cognito", fs: 10 });
  [["analyst", "drafts thresholds\nand rules"], ["approver", "approves changes,\nedits hard rules"], ["support", "looks up\ndecisions"], ["mlops", "training, models,\nrollback"]].forEach(([g, t], i) => {
    const x = 0.6 + (i % 2) * 1.9, y = 1.75 + Math.floor(i / 2) * 1.1;
    d.icon(s, "user", x, y, 0.38);
    d.text(s, g, x + 0.45, y, 1.4, 0.22, { fontSize: 10, bold: true });
    d.text(s, t, x + 0.45, y + 0.22, 1.4, 0.4, { fontSize: 8, color: C.muted });
  });
  d.text(s, "The load balancer signs users in on every route; the platform checks the Cognito JWT and the group.", 0.55, 3.55, 3.75, 0.45,
    { fontSize: 8.5, italic: true, color: C.muted });
  // secrets
  d.group(s, 4.65, 1.3, 4.1, 2.75, "Secrets Manager (KMS customer key)", { color: "DD344C", icon: "secrets-manager", fs: 10 });
  d.card(s, 4.85, 1.75, 3.7, 1.0, "<name>/app  (generated by Terraform)", "ARGUS_SCORING_TOKEN, ARGUS_SCORING_ADMIN_TOKEN,\nARGUS_STREAM_CONTROL_KEY, MLFLOW_DB_PASSWORD,\nREDIS_PASSWORD", { color: "DD344C", fill: C.white, fs: 9.5, dfs: 8.5 });
  d.card(s, 4.85, 2.9, 3.7, 1.0, "<name>/training  (written by ops.py secrets)", "HYPERSTACK_API_KEY from your .env (HF_TOKEN\noptional); the hand-over key (Terraform), the\nSSH public key; never in the Terraform state", { color: "DD344C", fill: C.white, fs: 9.5, dfs: 8.5 });
  // roles
  d.group(s, 9.0, 1.3, 3.95, 2.75, "IAM: one role per component", { color: "DD344C", icon: "iam-role", fs: 10 });
  d.steps(s, [
    ["•", C.ctl, "console task: SSM active-run + SendCommand, Lambda invoke, S3 live/"],
    ["•", C.ctl, "stream task: Kinesis, CloudWatch metrics, S3 holdout"],
    ["•", C.ctl, "GPU host: S3 models/ code/, the dataset archive, SSM, secrets"],
    ["•", C.ctl, "registrar / retrain / dataset / report Lambdas: their prefixes"],
    ["•", C.ctl, "<name>-handover user: PutObject on handover/* only"],
  ], 9.1, 1.72, 3.8, 0.43, 8.5);
  // CI
  d.icon(s, "github-actions", 0.6, 4.5, 0.5, "", {});
  d.text(s, "GitHub Actions → OIDC → role argus-github-deploy", 1.25, 4.5, 4.5, 0.25, { fontSize: 10.5, bold: true });
  d.text(s, "No AWS key in GitHub: only jobs in the environments production-plan and production get short-lived credentials; " +
    "apply waits for a reviewer. The role is scoped to the project's services in ap-south-1 (bootstrap creates it and the state bucket).",
    1.25, 4.77, 4.75, 0.75, { fontSize: 9, color: C.muted });
  d.icon(s, "ssm-session-manager", 0.6, 5.75, 0.5, "", {});
  d.text(s, "No SSH on AWS", 1.25, 5.75, 4.5, 0.25, { fontSize: 10.5, bold: true });
  d.text(s, "The GPU host has no key pair and no port 22: operators use SSM Session Manager; Fargate tasks use ECS Exec.",
    1.25, 6.02, 4.6, 0.5, { fontSize: 9, color: C.muted });
  facts(d, s, 6.3, 4.4, 6.65, 2.55, "Rules that keep secrets out of reach", [
    "The training VM never sees AWS credentials beyond the upload-only key; its .env reaches it through a 6-hour presigned URL, and the copy is deleted with the VM (every version).",
    "Only HYPERSTACK_API_KEY (HF_TOKEN optional) comes from your .env, into <name>/training (ops.py secrets); the retrain Lambda reads it, the VM never does.",
    "App tokens and passwords are generated by Terraform into <name>/app: nothing to type in.",
    "Tokens are injected into tasks by ECS (<arn>:<KEY>::), never baked into an image; none is printed, logged or committed.",
  ], { fs: 10 });
  d.footer(s, n, "deploy/terraform/modules/edge, config, services, functions; bootstrap/");
}

// ------------------------------------------------------------------ 13. logs and monitoring
function logs(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Logs, metrics and alarms: where to look", "Everything in CloudWatch; a training run on Hyperstack reports to S3 and shows in the console");
  const head = (t) => ({ text: t, options: { bold: true, color: C.white, fill: { color: C.ink } } });
  const rows = [
    ["Console, MLflow, stream (Fargate)", "/ecs/<name>/<service>", "CloudWatch → Log groups, or\naws logs tail <group> --follow"],
    ["GPU host containers", "/ec2/<name>/gpu-host", "CloudWatch (awslogs driver); SSM Session Manager"],
    ["Lambdas (registrar, retrain, reaper, weekly)", "/aws/lambda/<name>-<fn>", "CloudWatch; the e-mail for failures"],
    ["Firehose delivery", "/aws/kinesisfirehose/<name>-audit", "CloudWatch"],
    ["Training on Hyperstack, live", "s3 handover/<run>/live/ (every minute)", "console → Runs → the run: stages, loss, train.log"],
    ["Training that failed", "s3 handover/<run>/FAILED", "the alert e-mail (last 100 log lines)"],
    ["A finished run", "models/<run>/report.json, train.log", "console → Runs; .\\argus.ps1 report <run>"],
    ["Every scoring decision", "s3 audit decisions/, scoring-audit/;\naudit.jsonl on the host", "gzip JSON, one folder per day; console Scoring"],
  ];
  s.addTable([[head("What"), head("Where it goes"), head("How to see it")], ...rows.map((r, i) => r.map((t, k) => ({ text: t,
    options: { fontFace: k === 1 ? "Consolas" : "Calibri", fill: { color: i % 2 ? C.white : C.paper } } })))],
    { x: 0.4, y: 1.3, w: 8.0, colW: [2.55, 2.75, 2.7], fontFace: "Calibri", fontSize: 8.5, color: C.text, rowH: 0.42,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 5, 2, 5] });
  // alarms
  d.group(s, 8.7, 1.3, 4.25, 3.6, "20 CloudWatch alarms → SNS alerts → e-mail", { color: C.ops, icon: "cloudwatch-alarm", fs: 9.5 });
  d.steps(s, [
    ["•", C.ops, "scoring-unreachable, scoring-auth, no-live-model"],
    ["•", C.ops, "API latency p99 > 250 ms (OBJ-10), block-rate anomaly"],
    ["•", C.ops, "missed-fraud, drift (PSI > 0.2), kinesis-lag"],
    ["•", C.ops, "load balancer 5xx (targets and ELB), GPU host status"],
    ["•", C.ops, "per service (stream, console, MLflow): unhealthy, CPU, memory"],
  ], 8.85, 1.75, 4.0, 0.5, 8.5);
  d.icon(s, "metrics", 8.85, 4.3, 0.4);
  d.text(s, "Dashboard <name>: traffic, decisions, latency, drift, lag", 9.35, 4.35, 3.5, 0.4, { fontSize: 8.5 });
  // live training flow strip
  d.text(s, "How a training run's progress reaches the AWS console", 0.4, 5.25, 8, 0.3, { fontSize: 12, bold: true, color: C.ink });
  const vm = d.icon(s, "hyperstack-mark", 0.6, 5.75, 0.45, "VM: train.sh", { fs: 8, lw: 1.0 });
  const lu = d.card(s, 1.5, 5.68, 2.0, 0.6, "live_upload.sh --loop", "every minute: events.jsonl,\nreport.json, train.log", { color: C.train, fill: "EAF5EC", fs: 8.5, dfs: 7.5 });
  const b = d.icon(s, "s3-bucket", 4.1, 5.75, 0.45, "handover/<run>/live/", { fs: 8, lw: 1.3 });
  const sy = d.card(s, 5.25, 5.68, 2.1, 0.6, "outputs-sync sidecar", "every minute; stops when\nthe run is registered", { color: C.model, fill: "FEF5E7", fs: 8.5, dfs: 7.5 });
  const ui = d.icon(s, "browser", 7.7, 5.75, 0.45, "console → Runs", { fs: 8, lw: 1.0 });
  d.arrow(s, [[vm.r, 5.97], [1.5, 5.97]], { color: C.train });
  d.arrow(s, [[3.5, 5.97], [b.x, 5.97]], { color: C.train });
  d.arrow(s, [[b.r, 5.97], [5.25, 5.97]], { color: C.model });
  d.arrow(s, [[7.35, 5.97], [ui.x, 5.97]], { color: C.model });
  facts(d, s, 8.7, 5.15, 4.25, 1.8, "On this machine", [
    ".\\argus.ps1 logs <service>; the UI's System and Operations pages",
    "hs.py logs (a Hyperstack run, live); training/outputs/<run>/train.log",
    ".\\argus.ps1 check: one health check of everything",
  ], { fs: 9 });
  d.footer(s, n, "deploy/terraform/modules/monitoring, deploy/hyperstack/live_upload.sh, modules/services/templates/outputs_sync.sh");
}

// ------------------------------------------------------------------ 14. CI/CD
function cicd(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Build, test, deploy", "GitHub Actions runs the same suites as .\\argus.ps1 test; a deploy is planned, approved by a reviewer, then applied (OIDC, no stored key)");
  const steps = [
    ["github", "push / pull request", "branch or main"],
    ["github-actions", "ci.yml: python", "platform, training, scoring, stream,\ndeploy suites; each against its\nown throwaway Floci"],
    ["github-actions", "ci.yml: frontend", "typecheck, unit tests, build"],
    ["github-actions", "ci.yml: infrastructure", "shellcheck, compose, terraform\nfmt + validate, Checkov\n(0 failed checks)"],
    ["iam-role", "deploy.yml (manual / main)", "OIDC → argus-github-deploy\n(environments production-plan,\nproduction: main only)"],
  ];
  steps.forEach(([ic, t, dt], i) => {
    const x = 0.4 + i * 2.55;
    d.icon(s, ic, x + 0.85, 1.4, 0.55);
    d.card(s, x, 2.1, 2.3, 1.15, t, dt, { color: C.ctl, fill: C.paper, fs: 9.5, dfs: 8 });
    if (i < steps.length - 1) d.arrow(s, [[x + 2.3, 2.67], [x + 2.55, 2.67]], { color: C.ctl });
  });
  d.text(s, "plan job: ops.py plan --tag <commit sha>   →   reviewer approves   →   apply job: ops.py apply --plan tfplan", 0.4, 3.6, 12.5, 0.3, { fontSize: 12, bold: true, color: C.ink });
  const t = [["ecr", "4 images to ECR", "platform, frontend, stream, MLflow\n(immutable tag = the commit)"],
    ["terraform", "saved plan", "environments/prod.tfvars; Checkov\nscans it; summary on the run page"],
    ["github", "approval", "environment production: a\nreviewer approves that plan"],
    ["terraform", "apply the plan", "state in S3 (locked); then code\nand dataset → S3 → RDS"],
    ["ec2-instance", "GPU host", "sees the new code version within\n5 min: rebuilds and restarts"]];
  t.forEach(([ic, a, b], i) => {
    const x = 0.4 + i * 2.55;
    d.icon(s, ic, x, 4.05, 0.45);
    d.text(s, a, x + 0.55, 4.05, 1.85, 0.25, { fontSize: 10, bold: true });
    d.text(s, b, x + 0.55, 4.3, 1.9, 0.5, { fontSize: 8.5, color: C.muted });
  });
  facts(d, s, 0.4, 5.3, 6.2, 1.65, "The same by hand", [
    "python deploy/ops.py up: bootstrap, images, plan, apply (first time).",
    "python deploy/ops.py plan → apply, or deploy (both) | status | down (removes everything).",
    "Versions are pinned: Python requirements, images, Terraform providers.",
  ], { fs: 9.5 });
  facts(d, s, 6.85, 5.3, 6.1, 1.65, "Before AWS: the rehearsal", [
    ".\\argus.ps1 aws-local up applies the same Terraform to Floci, runs the stream task end to end, then destroys it.",
    "CI and every local suite start and remove their own emulator; nothing is left behind.",
  ], { fs: 9.5 });
  d.footer(s, n, ".github/workflows/ci.yml, deploy.yml, deploy/ops.py, deploy/terraform/README.md");
}

// ------------------------------------------------------------------ 15. this machine
function local(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Running it on one machine", "docker-compose.yml: the same images as AWS; profiles add serving and the stream; ports bind to 127.0.0.1");
  d.group(s, 0.4, 1.3, 8.6, 5.65, "Docker on this machine (Windows + WSL2, or the Linux GPU VM)", { color: C.local, icon: "docker", fs: 10 });
  const lane = (y, title, col) => d.text(s, title, 7.35, y, 1.55, 0.5, { fontSize: 8.5, bold: true, color: col, align: "right" });
  lane(2.05, "ALWAYS\n.\\argus.ps1 up", C.req);
  const fe = d.icon(s, "react", 0.75, 2.0, 0.45, "frontend :3000\nReact UI (nginx)", { fs: 8, lw: 1.3 });
  const pl = d.icon(s, "fastapi", 2.65, 2.0, 0.45, "platform :8090\nruns, registry, ops", { fs: 8, lw: 1.3 });
  const ml = d.icon(s, "mlflow", 4.55, 2.0, 0.45, "mlflow :5000\n(SQLite, local)", { fs: 8, lw: 1.3 });
  d.arrow(s, [[fe.r, fe.cy], [pl.x, pl.cy]], { color: C.req, label: "/api/v1/*", lw: 0.8 });
  d.arrow(s, [[pl.r, pl.cy], [ml.x, ml.cy]], { color: C.req, label: "registry REST", lw: 1.0 });
  lane(3.4, "SERVE\n.\\argus.ps1 serve <run>", "ED7100");
  const sc = d.icon(s, "fastapi", 0.75, 3.35, 0.45, "scoring :8080\nFraud Model API", { fs: 8, lw: 1.3 });
  const vs = d.icon(s, "vllm", 2.65, 3.35, 0.45, "vllm-scorer\n(internal)", { fs: 8, lw: 1.2 });
  const rd = d.icon(s, "redis", 4.55, 3.35, 0.45, "redis\n(internal)", { fs: 8, lw: 1.0 });
  const ex = d.icon(s, "vllm", 6.45, 3.35, 0.45, "explainer :8000", { fs: 8, lw: 1.2 });
  d.arrow(s, [[sc.r, sc.cy], [vs.x, vs.cy]], { color: "ED7100", width: 1, label: "prompts → 9 logits", lw: 1.2 });
  d.arrow(s, [[sc.cx, sc.y], [sc.cx, 3.25], [rd.cx, 3.25], [rd.cx, rd.y]], { color: "ED7100", width: 1,
    label: "history read / write", seg: 1, lw: 1.2, dx: 1.0, dy: 0.12 });
  d.arrow(s, [[sc.cx + 0.1, sc.y], [sc.cx + 0.1, 3.18], [ex.cx, 3.18], [ex.cx, ex.y]], { color: "ED7100", width: 1,
    label: "prompt → explanation JSON", seg: 1, lw: 1.6, dx: 1.9, dy: -0.11 });
  d.arrow(s, [[pl.cx, pl.b + 0.42], [pl.cx, 3.0], [sc.cx - 0.12, 3.0], [sc.cx - 0.12, sc.y]], { color: C.req, width: 1,
    label: "playground, admin → decision", seg: 1, lw: 1.6, dy: -0.11 });
  lane(4.75, "STREAM\n.\\argus.ps1 stream", C.stream);
  const fl = d.icon(s, "floci-mark", 0.75, 4.7, 0.45, "floci :4566\nKinesis emulator", { fs: 8, lw: 1.3 });
  const st = d.icon(s, "python", 2.65, 4.7, 0.45, "stream :8003\nproducer + processor", { fs: 8, lw: 1.4 });
  d.arrow(s, [[st.x, st.cy - 0.06], [fl.r, st.cy - 0.06]], { color: C.stream, label: "PutRecords", lw: 0.8 });
  d.arrow(s, [[fl.r, st.cy + 0.08], [st.x, st.cy + 0.08]], { color: C.stream, kind: "event", label: "GetRecords", lw: 0.8, dy: 0.13 });
  d.arrow(s, [[st.cx, st.y], [st.cx, 4.45], [1.75, 4.45], [1.75, 3.72], [sc.r, 3.72]], { color: C.stream, label: "txn → decision", lw: 0.9, seg: 1, dy: -0.11 });
  lane(6.05, "JOB\n.\\argus.ps1 train <profile>", C.train);
  const tr = d.icon(s, "pytorch", 0.75, 6.05, 0.4, "", {});
  d.text(s, "trainer: the 17-stage ladder on this GPU; queued by the platform while serving holds the GPU",
    1.3, 6.05, 5.8, 0.45, { fontSize: 9 });
  // the agent
  d.group(s, 9.25, 1.3, 3.7, 3.0, "The operations agent (host)", { color: C.ops, icon: "terminal", fs: 10 });
  d.text(s, "The UI's Operations page writes a request; the agent on the host checks it against deploy/ops_actions.json and runs " +
    "the same command the CLI runs (argus.ps1, deploy/*.sh, hs.py, ops.py). The log streams back to the page.", 9.4, 1.72, 3.45, 1.6, { fontSize: 9 });
  d.text(s, ".\\argus.ps1 agent start | status | stop", 9.4, 2.85, 3.45, 0.3, { fontSize: 9, fontFace: "Consolas" });
  d.text(s, "Linux: python3 deploy/agent.py", 9.4, 3.15, 3.45, 0.3, { fontSize: 9, fontFace: "Consolas" });
  d.text(s, "training/outputs/_platform/ops/actions/<id>.json / .log", 9.4, 3.6, 3.45, 0.4, { fontSize: 8, fontFace: "Consolas", color: C.muted });
  facts(d, s, 9.25, 4.5, 3.7, 2.45, "Everyday commands", [
    ".\\argus.ps1 build | up | down",
    ".\\argus.ps1 train smoke <run>",
    ".\\argus.ps1 serve <run> | unserve",
    ".\\argus.ps1 test | check [--full]",
    ".\\argus.ps1 scenarios | loadtest",
  ], { fs: 9 });
  d.lineLegend(s, 4.6, 5.25);
  d.footer(s, n, "docker-compose.yml, argus.ps1, deploy/agent.py");
}

// ------------------------------------------------------------------ 16. the Floci rehearsal
function rehearsal(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Rehearsing AWS on a laptop", ".\\argus.ps1 aws-local up: the real Terraform applied to Floci, checked end to end (both ways to production), then destroyed");
  d.group(s, 0.4, 1.3, 7.7, 4.4, "Floci 2.7.0 (floci/floci): AWS APIs on one container, host \"aws\" on the compose network", { color: "00A4A6", icon: "floci-mark", fs: 9.5 });
  const tf = d.icon(s, "terraform", 0.7, 1.85, 0.5, "deploy/terraform\n+ floci_override.tf", { fs: 8.5, lw: 1.5 });
  const items = [["vpc", "VPC, subnets,\nsecurity groups"], ["ecs", "ECS tasks as\ncontainers"], ["rds", "RDS as a\ncontainer"], ["lambda", "Lambdas as\ncontainers"],
    ["s3", "S3 buckets,\nObject Lock"], ["kinesis-data-streams", "Kinesis,\nFirehose"], ["secrets-manager", "Secrets,\nSSM, KMS"], ["cloudwatch", "alarms,\nschedules"]];
  items.forEach(([ic, l], i) => d.icon(s, ic, 2.35 + (i % 4) * 1.4, 1.75 + Math.floor(i / 4) * 1.2, 0.42, l, { fs: 8, lw: 1.2 }));
  d.arrow(s, [[tf.r, tf.cy], [2.2, tf.cy]], { color: C.ctl, label: "apply", lw: 0.5, dy: -0.12 });
  d.card(s, 0.65, 4.2, 3.4, 1.3, "The stream task, as ECS would run it", "argus-stream with the task definition's environment and the secrets " +
    "resolved from SSM; holdout replay, synthetic payments, an attack wave, one blocklisted device", { color: C.stream, fill: "F4ECFF", fs: 9, dfs: 8 });
  const api = d.icon(s, "fastapi", 4.65, 4.45, 0.45, "Fraud Model API\n(.\\argus.ps1 serve)", { fs: 8, lw: 1.4 });
  d.arrow(s, [[4.05, 4.67], [api.x, 4.67]], { color: C.stream });
  d.card(s, 6.0, 4.2, 1.9, 1.3, "PASS / FAIL", "per check; then destroy\nas ops.py down does, and\ncheck nothing is left", { color: "1E8449", fill: "E9F7EF", fs: 10, dfs: 8 });
  facts(d, s, 8.35, 1.3, 4.6, 4.4, "What it proves before any AWS bill", [
    "The Terraform applies cleanly with the real modules and variables.",
    "Every resource the checks expect exists (buckets, streams, tasks, alarms, schedules, Lambdas).",
    "The stream task starts with the same environment and secrets ECS would give it, reaches the Fraud Model API and writes decisions.",
    "The dataset Lambda loads the dataset into Floci's RDS (real PostgreSQL): load, a second ingest adds nothing, a re-ingest reloads.",
    "S4a: up hands a laptop run over (hs.py handover, upload-only key) → registrar → MLflow → the GPU host's sync; only a candidate goes live.",
    "S4b: training (after up --keep) starts a smoke run from the console: retrain Lambda, a Hyperstack API stand-in, a VM stand-in container on this GPU, upload, registrar, Promote, reaper.",
    "terraform destroy leaves an empty state; everything it started is removed (the provider cache volume is kept on purpose).",
  ], { fs: 9.5 });
  d.text(s, "Commands:  .\\argus.ps1 aws-local up [--keep] | training | verify | dataset [--force] | destroy | down   ·   .\\argus.ps1 clean",
    0.4, 6.0, 12.5, 0.3, { fontSize: 10, fontFace: "Consolas", color: C.ink });
  d.text(s, "UI: Operations → Rehearse the AWS stack locally. Floci does not run everything AWS does (Firehose does not deliver; one decision is archived by the rehearsal instead).",
    0.4, 6.4, 12.5, 0.3, { fontSize: 9, italic: true, color: C.muted });
  d.footer(s, n, "deploy/local/rehearse.py, deploy/README.md section 8");
}

// ------------------------------------------------------------------ 17. two UIs, one product
function uis(pres, d, n) {
  const s = pres.addSlide();
  d.title(s, "Two ways in: the UI and the command line", "The same React UI runs locally and on AWS; local-only pages appear only where they make sense");
  const sec = [
    ["Operate", C.req, ["Approvals", "Overview", "Launch", "Runs", "System", "Operations*", "Settings*"]],
    ["Models", C.train, ["Pipeline", "Profiles*", "Compare", "Registry"]],
    ["Serve", "ED7100", ["Scoring", "Live stream", "Rules & policy", "AWS deployment*"]],
    ["Knowledge", C.ctl, ["Dataset", "Docs & diagrams"]],
  ];
  sec.forEach(([t, col, pages], i) => {
    const x = 0.4 + i * 2.05;
    s.addShape(d.S.RECTANGLE, { x, y: 1.2, w: 1.9, h: 2.95, fill: { color: C.paper }, line: { color: C.paper } });
    d.text(s, t.toUpperCase(), x + 0.15, 1.28, 1.6, 0.25, { fontSize: 9, bold: true, color: col, charSpacing: 2 });
    pages.forEach((p, k) => d.text(s, p, x + 0.15, 1.6 + k * 0.35, 1.7, 0.3, { fontSize: 10.5, color: C.text }));
  });
  d.text(s, "* local only (this machine): hidden on AWS, and their APIs answer 409 there. The AWS console signs in with Cognito.", 0.4, 4.2, 8.1, 0.3,
    { fontSize: 9, italic: true, color: C.muted });
  d.group(s, 8.7, 1.2, 4.25, 3.0, "Where each UI runs", { color: C.ink, fs: 10 });
  d.icon(s, "laptop", 8.9, 1.55, 0.45);
  d.text(s, "Local: http://localhost:3000", 9.45, 1.55, 3.4, 0.25, { fontSize: 10, bold: true });
  d.text(s, "no login, 127.0.0.1 only; Operations acts through the agent", 9.45, 1.8, 3.4, 0.45, { fontSize: 8.5, color: C.muted });
  d.icon(s, "aws-cloud-plain", 8.9, 2.45, 0.45);
  d.text(s, "AWS: https://<load balancer or domain>", 9.45, 2.45, 3.4, 0.25, { fontSize: 10, bold: true });
  d.text(s, "Cognito sign-in with MFA; /mlflow and /live behind the same login", 9.45, 2.7, 3.4, 0.45, { fontSize: 8.5, color: C.muted });
  d.icon(s, "terminal", 8.9, 3.35, 0.45);
  d.text(s, "Command line, everywhere", 9.45, 3.35, 3.4, 0.25, { fontSize: 10, bold: true });
  d.text(s, "argus.ps1 (Windows), deploy/*.sh (Linux), hs.py (Hyperstack), ops.py (AWS)", 9.45, 3.6, 3.4, 0.45, { fontSize: 8.5, color: C.muted });
  d.text(s, "Every UI action has its command", 0.4, 4.5, 8, 0.3, { fontSize: 12, bold: true, color: C.ink });
  const head = (t) => ({ text: t, options: { bold: true, color: C.white, fill: { color: C.ink } } });
  s.addTable([[head("UI"), head("Command line")],
    ["Operations → Train on Hyperstack", "python deploy/hyperstack/hs.py pipeline --profile prod [--flavor F] [--resume] [-- --set=k=v]"],
    ["Operations → Serve a run", ".\\argus.ps1 serve <run>"],
    ["AWS console: Launch → Train on Hyperstack (S4b)", "python deploy/ops.py retrain start --profile prod [--flavor F] [--set k=v] [--resume]"],
    ["Operations → Hand a laptop copy over to AWS (S4a)", "python deploy/hyperstack/hs.py handover <run>"],
    ["AWS console: Registry → Promote (two people)  ·  Scoring → Activate", "python deploy/ops.py serve <run>   (candidate only, every path)"],
    ["AWS console: Registry → Register again", "python deploy/ops.py register <run>"],
    ["Operations → Health check", ".\\argus.ps1 check [--full]"],
    ["Operations → Dataset to AWS  ·  AWS console: Dataset → Ingest", "python deploy/ops.py dataset [--force | --report]"],
    ["Operations → Rehearse the AWS stack locally", ".\\argus.ps1 aws-local up [--keep] | training | verify | dataset | destroy | down"]].map((r, i) => i === 0 ? r : r.map((t, k) => ({ text: t,
      options: { fontFace: k === 1 ? "Consolas" : "Calibri", fill: { color: i % 2 ? C.white : C.paper } } }))),
    { x: 0.4, y: 4.82, w: 12.55, colW: [4.6, 7.95], fontFace: "Calibri", fontSize: 8.5, color: C.text, rowH: 0.235,
      border: { type: "solid", pt: 0.5, color: "D5D8DC" }, margin: [2, 5, 2, 5] });
  d.footer(s, n, "frontend/src/features, deploy/ops_actions.json");
}

// ------------------------------------------------------------------ 18. setup
function setup(pres, d, n) {
  const s = pres.addSlide();
  s.background = { color: C.ink };
  d.text(s, "Setting it up", 0.6, 0.45, 10, 0.7, { fontSize: 32, bold: true, color: C.white });
  d.text(s, "SETUP.md walks through each step; .\\argus.ps1 check tells you what is missing", 0.6, 1.1, 12, 0.4, { fontSize: 14, color: "AAB7B8" });
  const st = [
    ["1", "This machine", "Docker Desktop (WSL2), NVIDIA driver, Python 3.12, Node; clone the repository", ".\\argus.ps1 check"],
    ["2", ".env", "copy .env.example; the dataset is in the repository; tokens are generated", ".\\argus.ps1 sync"],
    ["3", "Build and test", "all images; every suite in its own container with its own Floci", ".\\argus.ps1 build; .\\argus.ps1 test"],
    ["4", "S1: train and serve", "the smoke profile on this GPU, then serve it", ".\\argus.ps1 train smoke; serve <run>"],
    ["5", "S2: rehearse AWS", "the real Terraform on Floci, checked and destroyed", ".\\argus.ps1 aws-local up"],
    ["6", "S3: Hyperstack", "API key and SSH key; one VM per run (1, 2 or 4 A100s)", "hs.py pipeline --profile prod"],
    ["7", "S4: AWS (S4a or S4b)", "ops.py up; S4a: hand a laptop run over; S4b: console Launch; then Promote", "ops.py up; hs.py handover <run> (S4a)"],
    ["8", "Remove everything", "nothing billed, nothing left", "ops.py down; hs.py delete; argus.ps1 clean"],
  ];
  st.forEach(([k, t, dt, cmd], i) => {
    const x = 0.6 + (i % 2) * 6.2, y = 1.85 + Math.floor(i / 2) * 1.3;
    s.addShape(d.S.OVAL, { x, y, w: 0.5, h: 0.5, fill: { color: "FF9900" }, line: { color: "FF9900" } });
    d.text(s, k, x, y, 0.5, 0.5, { fontSize: 16, bold: true, color: C.ink, align: "center", valign: "middle" });
    d.text(s, t, x + 0.7, y - 0.03, 5.2, 0.3, { fontSize: 13, bold: true, color: C.white });
    d.text(s, dt, x + 0.7, y + 0.28, 5.2, 0.3, { fontSize: 10, color: "D5DBDB" });
    d.text(s, cmd, x + 0.7, y + 0.6, 5.2, 0.3, { fontSize: 9.5, fontFace: "Consolas", color: "FFB84D" });
  });
  d.text(s, String(n), 12.43, 7.18, 0.5, 0.2, { fontSize: 8, color: "AAB7B8", align: "right" });
}

module.exports = { ladder, handover, approval, buckets, ingest, identity, logs, cicd, local, rehearsal, uis, setup };
