// The slides, in order. Each function draws one slide: (pres, deck, number).
const { C } = require("./lib");

// ------------------------------------------------------------------ 1. title
function title(pres, d, n) {
  const s = pres.addSlide();
  s.background = { color: C.ink };
  d.text(s, "PROJECT ARGUS", 0.7, 1.35, 8, 0.4, { fontSize: 14, bold: true, color: "FF9900", charSpacing: 4 });
  d.text(s, "Architecture", 0.7, 1.8, 10, 1.0, { fontSize: 48, bold: true, color: C.white });
  d.text(s, "VKPayments fraud intelligence LLM: trained on Hyperstack, served on AWS ap-south-1,\nrehearsed on a laptop with Floci",
    0.7, 2.85, 11, 0.9, { fontSize: 18, color: "D5DBDB" });
  const row = [["laptop", "This machine"], ["hyperstack-mark", "Hyperstack A100"], ["aws-cloud-plain", "AWS ap-south-1"],
    ["floci-mark", "Floci (local AWS)"], ["rds", "Dataset: S3 + RDS"]];
  row.forEach(([ic, label], i) => {
    const x = 0.7 + i * 2.35;
    s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y: 4.45, w: 2.05, h: 1.45, rectRadius: 0.08,
      fill: { color: C.white }, line: { color: C.white } });
    d.icon(s, ic, x + 0.7, 4.6, 0.65, label, { fs: 11, lw: 1.9, bold: true });
  });
  d.text(s, "Every component and every connection on these slides is taken from the repository (Terraform, compose files, " +
    "scripts and services).", 0.7, 6.45, 12, 0.35, { fontSize: 11, color: "AAB7B8" });
}

// ------------------------------------------------------------------ 2. the whole system on one page
// Laid out on a grid: every line runs in its own corridor, so no line crosses an icon or a label.
function overview(pres, d, n) {
  const s = pres.addSlide();
  s.background = { color: C.white };
  d.title(s, "The whole system on one page", "Who uses it, where each part runs, every flow");

  // ---- left column: people and tools outside AWS
  d.group(s, 0.25, 1.25, 2.5, 1.3, "Operator's machine", { color: C.local, icon: "desktop-client" });
  d.icon(s, "laptop", 0.5, 1.6, 0.4, "Local UI :3000\n(Operations)", { fs: 8, lw: 1.1 });
  const cli = d.icon(s, "terminal", 1.75, 1.6, 0.4, "argus.ps1, hs.py,\nops.py", { fs: 8, lw: 1.1 });
  d.group(s, 0.25, 2.7, 2.5, 1.3, "VKPayments users", { color: C.local, icon: "users" });
  d.icon(s, "analyst", 0.5, 3.07, 0.4, "Analysts, approvers,\nsupport, MLOps", { fs: 8, lw: 1.2 });
  const brw = d.icon(s, "browser", 1.75, 3.07, 0.4, "Browser", { fs: 8, lw: 1.1 });
  d.group(s, 0.25, 4.15, 2.5, 1.3, "Code and CI", { color: C.local, icon: "git-repository" });
  d.icon(s, "github", 0.5, 4.52, 0.4, "Repository", { fs: 8, lw: 1.1 });
  const gh = d.icon(s, "github-actions", 1.75, 4.52, 0.4, "GitHub Actions\n(tests, deploy)", { fs: 8, lw: 1.2 });
  d.lineLegend(s, 0.25, 5.6, { w: 2.55 });

  // ---- right column: outside AWS
  d.group(s, 11.6, 1.25, 1.5, 3.1, "Outside AWS", { color: C.hs, icon: "gpu-chip", fill: C.hsFill });
  const vm = d.icon(s, "hyperstack-mark", 12.1, 2.1, 0.5, "Hyperstack A100\nVM (training)", { fs: 8, lw: 1.3 });
  const hf = d.icon(s, "hugging-face", 12.16, 3.3, 0.38, "Hugging Face\nbase models", { fs: 7.5, lw: 0.9 });
  d.group(s, 11.6, 4.85, 1.5, 1.2, "Operators", { color: C.local, icon: "users" });
  const mail = d.icon(s, "email", 12.15, 5.15, 0.4, "Alert e-mail", { fs: 8, lw: 1.0 });

  // ---- AWS: cloud, region, VPC
  d.group(s, 2.95, 1.25, 8.5, 5.82, "AWS Cloud", { color: C.cloud, icon: "aws-cloud" });
  d.group(s, 3.05, 1.55, 8.3, 5.45, "Region ap-south-1 (Mumbai)", { color: C.region, icon: "aws-region", dash: "dash" });
  d.group(s, 3.1, 1.9, 4.85, 4.0, "VPC 10.50.0.0/16, 2 AZs", { color: C.vpc, icon: "vpc" });
  d.group(s, 3.2, 2.2, 4.65, 2.75, "Public subnets", { color: C.pub, icon: "public-subnet", fill: C.pubFill, fs: 8.5 });
  d.group(s, 3.2, 5.05, 4.65, 0.75, "Private subnets", { color: C.priv, icon: "private-subnet", fill: C.privFill, fs: 8.5 });

  const alb = d.icon(s, "alb", 3.35, 3.05, 0.45, "WAF + load balancer\n+ Cognito\n/  /mlflow  /live", { fs: 7.5, lw: 1.0, lh: 0.55 });
  d.icon(s, "nat-gateway", 3.42, 4.27, 0.3, "NAT (optional)", { fs: 7, lw: 0.9, lh: 0.2 });
  const con = d.icon(s, "fargate", 4.5, 2.55, 0.42, "Console: UI +\nplatform API", { fs: 7.5, lw: 1.05 });
  const strm = d.icon(s, "fargate", 4.5, 3.5, 0.42, "Stream: producer\n+ processor", { fs: 7.5, lw: 1.05 });
  const mlf = d.icon(s, "mlflow", 4.55, 4.38, 0.34, "MLflow", { fs: 7.5, lw: 0.6, lh: 0.2 });

  d.group(s, 5.6, 2.5, 2.15, 2.3, "GPU host EC2 g6.xlarge", { color: "ED7100", icon: "ec2-instance", fs: 8 });
  const api = d.icon(s, "fastapi", 5.72, 2.85, 0.36, "Fraud Model\nAPI :8080", { fs: 7.5, lw: 0.9 });
  const vsc = d.icon(s, "vllm", 7.25, 2.82, 0.3, "vLLM scorer\nFP8", { fs: 7, lw: 0.75 });
  const vex = d.icon(s, "vllm", 7.25, 3.62, 0.3, "vLLM\nexplainer", { fs: 7, lw: 0.75 });
  const red = d.icon(s, "redis", 5.75, 3.95, 0.3, "Redis", { fs: 7, lw: 0.6, lh: 0.18 });
  // request (solid) and reply (dashed): each model answers the API only; nothing leaves the host raw
  d.step(1);
  d.arrow(s, [[api.r, vsc.cy - 0.05], [vsc.x, vsc.cy - 0.05]], { color: C.model, width: 0.75, label: "prompts", lw: 0.6, fs: 6.5, dx: 0.25 });
  d.arrow(s, [[vsc.x, vsc.cy + 0.06], [api.r, vsc.cy + 0.06]], { color: C.model, width: 0.75, kind: "resp", label: "9 logits", lw: 0.6, fs: 6.5, dy: 0.1, dx: 0.25 });
  d.arrow(s, [[api.r, api.cy + 0.1], [6.58, api.cy + 0.1], [6.58, vex.cy - 0.05], [vex.x, vex.cy - 0.05]], { color: C.model, width: 0.75 });
  d.arrow(s, [[vex.x, vex.cy + 0.06], [6.48, vex.cy + 0.06], [6.48, api.cy + 0.17], [api.r, api.cy + 0.17]], { color: C.model, width: 0.75, kind: "resp",
    label: "explanation", seg: 0, lw: 0.6, fs: 6.5, dy: 0.1, dx: -0.08 });
  d.arrow(s, [[red.cx - 0.06, api.b + 0.3], [red.cx - 0.06, red.y]], { color: C.req, width: 0.75 });
  d.arrow(s, [[red.cx + 0.06, red.y], [red.cx + 0.06, api.b + 0.3]], { color: C.req, width: 0.75, kind: "resp" });
  d.text(s, "history", red.r + 0.02, red.y + 0.07, 0.45, 0.16, { fontSize: 6.5, color: C.req });
  d.text(s, "audit.jsonl: every decision, its features, the explanation → S3 audit every 5 min",
    6.2, 4.28, 1.5, 0.45, { fontSize: 6.5, color: C.muted, italic: true });
  d.endStep();

  const rds = d.icon(s, "rds-instance", 4.55, 5.25, 0.34);
  d.text(s, "RDS PostgreSQL\n(MLflow, argus_data)", 4.93, 5.25, 1.1, 0.36, { fontSize: 7.5 });
  const reg = d.icon(s, "lambda-function", 6.25, 5.25, 0.34);
  d.text(s, "Registrar and\ndataset Lambdas", 6.63, 5.25, 1.15, 0.36, { fontSize: 7.5 });
  d.step(6);
  d.arrow(s, [[reg.x, reg.cy + 0.08], [rds.r + 1.15, reg.cy + 0.08]], { color: C.train, width: 0.75 });
  d.endStep();
  d.arrow(s, [[mlf.x, mlf.cy], [4.38, mlf.cy], [4.38, rds.cy], [rds.x, rds.cy]], { color: C.ctl, width: 0.75 });

  d.group(s, 3.1, 6.0, 4.85, 0.92, "Regional services used by everything", { color: C.ext, fs: 8 });
  [["cognito", "Cognito\n+ MFA"], ["secrets-manager", "Secrets\nManager"], ["ssm-parameter-store", "SSM: active\nrun, code"],
    ["kms", "KMS key"], ["ecr", "ECR\nimages"], ["cloud-map", "Cloud Map\n<name>.local"], ["iam-role", "IAM roles"]].forEach(([ic, l], i) =>
    d.icon(s, ic, 3.3 + i * 0.67, 6.25, 0.28, l, { fs: 6.5, lw: 0.68, lh: 0.34 }));

  // ---- regional services: a 3 x 5 grid
  const X = [8.3, 9.45, 10.6], Y = [2.05, 3.05, 4.05, 5.15, 6.1];
  const ic = (name, c, r, label, sz = 0.42) => d.icon(s, name, X[c] + (0.42 - sz) / 2, Y[r], sz, label, { fs: 7.5, lw: 1.05 });
  const rl = ic("lambda-function", 0, 0, "Retrain Lambda\n+ reaper");
  const eb = ic("eventbridge-scheduler", 1, 0, "Scheduler");
  const s3m = d.icon(s, "s3-bucket-with-objects", X[2], Y[0], 0.42, "S3 models: handover/\nmodels/ code/", { fs: 7.5, lw: 1.05 });
  const kt = ic("kinesis-data-streams", 1, 1, "Kinesis\ntransactions");
  const kd = ic("kinesis-data-streams", 1, 2, "Kinesis\ndecisions");
  const fh = ic("data-firehose", 1, 3, "Firehose");
  const s3a = ic("s3-bucket", 1, 4, "S3 audit\n(Object Lock)", 0.38);
  const s3d = ic("s3-bucket", 0, 3, "S3 data: dataset,\nholdout");
  d.step(6);
  d.arrow(s, [[s3d.x, s3d.cy + 0.12], [7.8, s3d.cy + 0.12]], { color: C.train, width: 0.75, label: "dataset", lw: 0.45, fs: 6.5, dy: 0.1 });
  d.endStep();
  ic("lambda-function", 0, 4, "Weekly report\nLambda", 0.38);
  const cw = ic("cloudwatch", 2, 2, "CloudWatch: logs,\n20 alarms");
  const sns = ic("sns", 2, 3, "SNS alerts");
  ic("s3-bucket", 2, 4, "S3 logs (model\ndownloads)", 0.38);

  // ---- flows
  // 1 users -> load balancer -> console -> Fraud Model API
  d.step(1);
  d.arrow(s, [[brw.r, alb.cy], [alb.x, alb.cy]], { color: C.req, step: 1, bdx: 0.2, bdy: -0.17 });
  d.arrow(s, [[alb.r, alb.cy], [4.2, alb.cy], [4.2, con.cy], [con.x, con.cy]], { color: C.req });
  d.arrow(s, [[con.r, 2.7], [5.45, 2.7], [5.45, api.cy - 0.05], [api.x, api.cy - 0.05]], { color: C.req, width: 1 });
  d.arrow(s, [[api.x, api.cy + 0.03], [5.36, api.cy + 0.03], [5.36, 2.8], [con.r, 2.8]], { color: C.req, width: 1, kind: "resp" });
  d.arrow(s, [[con.x, 2.86], [4.32, 2.86], [4.32, mlf.cy - 0.06], [mlf.x, mlf.cy - 0.06]], { color: C.req, width: 0.75 });
  // 2 stream: Kinesis in and out, scored by the Fraud Model API, kept in the audit bucket
  d.step(2);
  d.arrow(s, [[strm.r, strm.cy - 0.12], [5.52, strm.cy - 0.12], [5.52, api.cy + 0.11], [api.x, api.cy + 0.11]], { color: C.stream, width: 1 });
  d.arrow(s, [[api.x, api.cy + 0.17], [5.6, api.cy + 0.17], [5.6, strm.cy - 0.03], [strm.r, strm.cy - 0.03]], { color: C.stream, width: 1, kind: "resp" });
  d.text(s, "txn → decision", 4.95, strm.y - 0.17, 0.7, 0.15, { fontSize: 6.5, color: C.stream });
  d.arrow(s, [[kt.x, kt.cy], [7.98, kt.cy], [7.98, 4.88], [5.4, 4.88], [5.4, strm.cy + 0.1], [strm.r, strm.cy + 0.1]],
    { color: C.stream, kind: "event", step: 2, bdx: -0.3, bdy: 0.0, label: "transactions", seg: 0, lw: 0.8, fs: 6.5, dx: 0.15 });
  d.arrow(s, [[strm.r, strm.cy + 0.2], [5.3, strm.cy + 0.2], [5.3, 4.95], [8.05, 4.95], [8.05, kd.cy], [kd.x, kd.cy]],
    { color: C.stream, label: "decisions", seg: 4, lw: 0.6, fs: 6.5, dx: 0.1 });
  d.arrow(s, [[kd.cx, kd.b + 0.42], [kd.cx, fh.y]], { color: C.stream });
  d.arrow(s, [[fh.cx, fh.b + 0.25], [fh.cx, s3a.y]], { color: C.stream });
  // 3 training: console -> retrain Lambda -> Hyperstack API; the scheduler; or the laptop
  d.step(3);
  d.arrow(s, [[con.r, 2.62], [5.3, 2.62], [5.3, 2.3], [7.98, 2.3], [7.98, rl.cy], [rl.x, rl.cy]], { color: C.train, step: 3, bdx: 0.12, bdy: -0.2,
    label: "start training", seg: 3 - 1, lw: 0.85, dy: -0.11 });
  d.arrow(s, [[eb.x, eb.cy], [rl.r, eb.cy]], { color: C.train, kind: "ctl", width: 1 });
  d.arrow(s, [[rl.cx, rl.y], [rl.cx, 1.42], [11.52, 1.42], [11.52, vm.cy - 0.1], [vm.x, vm.cy - 0.1]], { color: C.train,
    label: "Hyperstack API: create, watch, delete the VM", seg: 1, lw: 2.5, dy: -0.11 });
  d.arrow(s, [[cli.r, cli.cy], [2.85, cli.cy], [2.85, 1.12], [12.95, 1.12], [12.95, vm.cy - 0.08], [vm.r, vm.cy - 0.08]], { color: C.train, dash: "dash",
    label: "or from the operator's machine: hs.py (Hyperstack API + SSH)", seg: 2, lw: 3.4 });
  d.arrow(s, [[hf.cx, hf.y], [hf.cx, vm.b + 0.42]], { color: C.train, width: 1 });
  // 4 the run comes back: VM -> S3 hand-over -> registrar -> MLflow; GPU host syncs models/
  d.step(4);
  d.arrow(s, [[vm.x, vm.cy + 0.12], [11.25, vm.cy + 0.12], [11.25, s3m.cy], [s3m.r, s3m.cy]], { color: C.model, step: 4, bdx: -0.6, bdy: 0.3,
    label: "upload-only key", seg: 0, lw: 0.8, fs: 6.5 });
  d.arrow(s, [[s3m.x, s3m.cy + 0.08], [10.22, s3m.cy + 0.08], [10.22, 5.0], [8.12, 5.0], [8.12, reg.cy], [7.8, reg.cy]], { color: C.model,
    label: "bundle.json event", seg: 1, lw: 0.95, dx: 0.1, dy: 0.2 });
  d.arrow(s, [[reg.cx, reg.y], [reg.cx, 5.0], [5.1, 5.0], [5.1, mlf.cy + 0.06], [mlf.r, mlf.cy + 0.06]], { color: C.model, width: 1 });
  d.text(s, "register in MLflow", 5.75, 5.08, 0.9, 0.15, { fontSize: 7, color: C.model });
  d.arrow(s, [[10.22, 2.97], [7.75, 2.97]], { color: C.model, width: 1, label: "models/ synced every 5 min", lw: 1.35, dy: -0.11 });
  // 5 logs, alarms, failures
  d.step(5);
  d.arrow(s, [[cw.cx, cw.b + 0.42], [sns.cx, sns.y]], { color: C.ops, kind: "ctl", step: 5, bdx: -0.25, bdy: 0.16 });
  d.arrow(s, [[sns.r, sns.cy], [mail.x, sns.cy]], { color: C.ops, kind: "event" });
  d.text(s, "alarms, failed\ntraining, new model", 11.06, 5.03, 0.9, 0.3, { fontSize: 6.5, color: C.ops });
  // 6 deploy
  d.step(6);
  d.arrow(s, [[gh.r, gh.cy], [2.85, gh.cy], [2.85, 6.45], [3.1, 6.45]], { color: C.ctl, step: 6, bdx: 0.2, bdy: -0.17, kind: "ctl" });
  d.text(s, "deploy: images to ECR, plan, approve,\napply (OIDC role), code to S3", 0.25, 6.4, 2.55, 0.4, { fontSize: 7.5, color: C.ctl });

  d.endStep();
  // legend (top right)
  const L = [
    [1, C.req, "Users sign in (Cognito, MFA); the console calls the Fraud Model API"],
    [2, C.stream, "Transactions: Kinesis in and out, scored, kept in the audit bucket"],
    [3, C.train, "Training on Hyperstack: console, schedule or laptop; watched live"],
    [4, C.model, "The run comes back to S3: registered, promoted, served"],
    [5, C.ops, "Logs, alarms, failures: CloudWatch, SNS, e-mail"],
    [6, C.ctl, "GitHub Actions: test, build, deploy (no stored AWS keys)"],
  ];
  d.steps(s, L.slice(0, 3), 6.3, 0.12, 3.5, 0.28, 8);
  d.steps(s, L.slice(3), 9.85, 0.12, 3.25, 0.28, 8);
  d.footer(s, n, "the next slides open each part");
}

module.exports = [title, overview];
