/** Shapes returned by the ARGUS platform API (app/features/*). Kept loose where the training report is free-form. */
export type RunStatus = "queued" | "running" | "succeeded" | "failed" | "interrupted" | "incomplete" | "empty";
export type StageStatus = "pending" | "running" | "ok" | "failed" | "skipped";
/** argus_ft/run_status.py (the same rule in the scoring API, the registry and the platform). candidate = measured,
 *  GO on the holdout: the only status that can go live in production. test = smoke profile, never served live. */
export type ModelStatus = "candidate" | "rejected" | "unverified" | "test";

export interface Progress { label: string; done: number; total: number; ts: string }
export interface LastStep { step: number; max_steps: number; loss: number | null; learning_rate: number | null; epoch: number | null }

export interface Job {
  id: string; run_name: string; profile: string; status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  overrides: string[]; stages: string[] | null; command: string[];
  created_at: string; started_at: string | null; finished_at: string | null; exit_code: number | null; message: string | null;
  container_id: string | null;
}

export interface Gate {
  decision: string;          // what the week-8 gate measured
  branch?: string;           // what the run actually did (LLM when its LLM scorer stage trained)
  test_run?: boolean;        // smoke profile: the gate measured, the LLM branch ran anyway to exercise every stage
  uplift: number; llm_pr_auc: number; xgboost_pr_auc: number;
}

export interface RunSummary {
  name: string; status: RunStatus; profile: string | null; gpu: string | null;
  run_status: ModelStatus; run_status_reason: string | null;
  total_minutes: number | null; stages_done: number; stages_total: number; current_stage: string | null;
  progress: Progress | null; last_step: LastStep | null; gate: Gate | null;
  pilot_winner: { teacher: string; format: string; pr_auc: number } | null; scorer: "LLM" | "XGBoost" | null;
  updated_at: number; job: Job | null;
}

export interface LadderRow {
  index: number; name: string; status: StageStatus; minutes: number | null; peak_gpu_gb: number | null;
  progress: Progress | null; last_step: LastStep | null; error: string | null;
}

export interface RunDetail extends RunSummary {
  ladder: LadderRow[];
  sections: Record<string, any>;
  config: Record<string, any> | null;
  overrides: string[];
  has_report_md: boolean;
}

export interface TrainEvent { ts: string; type: string; stage: string | null; data: Record<string, any> }
export interface LossPoint { step: number; loss: number | null; learning_rate: number | null; epoch: number | null; eval?: boolean; ts: string }

export interface ProfileSummary {
  name: string; extends: string | null; description: string; run_name: string; stages: string[];
  test_run?: boolean;      // the test profile (smoke): its runs are tagged test and never served in production
  error?: string;          // set when the profile cannot be resolved (bad YAML, extends loop)
  built_in?: boolean;      // ships with the repository: editable, never deleted from the UI
  models?: Record<string, string>;
}
export interface ProfileDetail extends ProfileSummary { yaml: string; resolved: Record<string, any> }

export interface ServicesStatus {
  platform: string; docker: string; containers: Record<string, string>; scoring: string; explainer: string;
  mlflow: string; mlflow_url: string; gpu_jobs: string[]; stream?: string;
  serving_setup?: "production" | "test" | "unknown";  // production = only candidates go live
  active_run?: string | null;
  active_run_status?: ModelStatus | null;
  test_setup?: boolean;    // the API runs the smoke test profile right now
  // the live feature store (Redis, LLD 3.1) as the scoring API reports it; degraded reads = scored without history
  feature_store?: { status: "ok" | "down"; backend: "redis" | "memory"; reads: number; degraded_reads: number; write_errors: number } | null;
  scorer_backend?: "vllm" | "inprocess" | null;
  agent?: boolean;         // the operations agent is running on the host
}
export interface GpuSnapshot {
  available: boolean;
  gpus: { index: number; name: string; memory_used_mb: number | null; memory_total_mb: number | null; utilization_pct: number | null; temperature_c: number | null; power_w: number | null }[];
}

export interface ScoreResponse {
  transaction_id: string; fraud_probability: number | null; decision: "ALLOW" | "REVIEW" | "BLOCK"; risk_level: string;
  reason_codes: string[]; explanation: string | null; decision_source: string; model_version: string; latency_ms: number;
}
export interface SampleRequest { label: string; request: Record<string, any>; note: string }

/* ----------------------------------------------------------------- governance (Settings / Operations / AWS) */
export interface Approval { requested_by: string; approved_by: string; reason: string }
export interface ServingMode {
  configured: { config: string; setup: string; error?: string }; live_setup: string | null; production: boolean;
  setup: "production" | "test" | "unknown"; active_run: string | null; active_run_status: ModelStatus | null;
  active_run_status_reason: string | null; mismatch: boolean;
}
export interface AgentStatus {
  online: boolean; seen: boolean; os?: "linux" | "windows"; host?: string; platform?: string; repo?: string;
  running?: string | null; age_s?: number; started?: string;
}
export interface SettingItem {
  key: string; label: string; type: string; help: string; note: string | null; default: string | null;
  value: string | null; is_set: boolean; secret: boolean; restart: string[]; approval: boolean; locked: string | null;
  options: string[]; min: number | null; max: number | null; warn: string | null;
  option_modes: Record<string, string> | null;
}
export interface SettingsResponse {
  env_path: string; env_exists: boolean; groups: { name: string; items: SettingItem[] }[]; unknown_keys: string[];
  serving: ServingMode; agent: AgentStatus;
}
export interface ChangeEntry {
  at: string; kind: string; summary: string; details: Record<string, unknown>;
  requested_by?: string; approved_by?: string; reason?: string;
}
export interface OpsParam {
  type: string; label: string; required?: boolean; options?: string[]; min?: number; max?: number; default?: unknown;
}
export interface OpsActionDef {
  name: string; label: string; group: string; description: string; params: Record<string, OpsParam>;
  linux: boolean; windows: boolean; approval_needed: boolean; timeout_min: number | null;
}
export interface OpsCatalog {
  actions: OpsActionDef[]; agent: AgentStatus; serving: ServingMode; runs: string[]; profiles: string[];
  defaults: { run: string | null; config: string | null; profile: string | null };
  /** the Hyperstack VM this machine created and has not deleted (hs.py state); driven = an operation drives it now */
  hyperstack_vm?: { id: string | number; name: string; ip: string | null; profile: string | null; run: string | null;
    flavor: string | null; hours_up: number | null; driven: boolean } | null;
}
export interface OpsAction {
  id: string; action: string; label: string; params: Record<string, unknown>;
  commands: { linux: string | null; windows: string | null }; command?: string;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled"; created: string; started: string | null;
  finished: string | null; exit_code: number | null; message: string | null; cancel_requested?: boolean;
  requested_by?: string; approved_by?: string; reason?: string; origin?: string; agent_os?: string;
}
export interface WorkflowRun {
  id: number; status: string; conclusion: string | null; html_url: string; created_at: string; event: string;
  head_branch: string; display_title: string; sha: string;
}
export interface AwsStatus {
  serving: ServingMode; github: { ok: boolean; repo?: string; error?: string };
  variables: Record<string, string | null | undefined>; runs: Record<string, WorkflowRun[]>;
  stream: { url: string; remote: boolean; up: boolean }; bootstrapped?: boolean; stack?: string;
}

/* ----------------------------------------------------------------- sign-in (AWS console) and approvals */
export interface Me {
  auth: "none" | "alb-cognito"; deployment: "local" | "aws"; user: string | null; email: string | null;
  groups: ("analyst" | "approver" | "support" | "mlops")[]; logout_url: string | null;
}
export interface ApprovalItem {
  id: string; created: number; status: "pending" | "approving" | "approved" | "rejected" | "failed" | "expired";
  what: string; reason: string; requested_by: string; approver_roles: string[]; method: string; path: string;
  decided_by: string | null; decided_at: number | null; result: { status: number; body: unknown } | null; can_decide: boolean;
}
export interface TrainingVm { id: string | number; name: string; status: string; created_at?: string; run_name?: string; profile?: string; flavor?: string | null; resume?: boolean }
/** GET /training-vm on AWS: the VMs, and what a start may choose (the retrain Lambda's status). */
export interface TrainingVmStatus {
  available: boolean; vms: TrainingVm[]; flavors?: string[]; flavor?: string; profiles?: string[];
  resumable?: { run: string; bytes: number; modified: string }[];
}

/* ----------------------------------------------------------------- drift (MLOPS-02) */
export interface DriftResult {
  run: string; checked_at: string; hours: number; threshold: number; n?: number;
  status: "ok" | "drift" | "too_few" | "no_reference"; message?: string;
  psi_max?: number | null; psi_score?: number | null; psi?: Record<string, number | null>; drifted?: string[];
}
