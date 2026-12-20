/** The dataset's database: RDS PostgreSQL, database argus_data (argus_sample_data/sql/argus_dataset.sql), loaded by
 * the dataset Lambda from the data bucket. The AWS console reads it live and (re-)ingests through the Lambda; the UI
 * on a PC shows the last report from AWS and from the stack rehearsed on Floci, and runs the ingest as an Operations
 * action (the same command as the scripts: ops.py dataset / rehearse.py dataset). */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CircleCheck, CircleX, DatabaseZap, RefreshCw, Upload } from "lucide-react";
import { useState } from "react";
import { useNavigate } from "react-router";
import { toast } from "sonner";
import { api, showError } from "@/shared/api/client";
import { keys } from "@/shared/api/queries";
import { fmt } from "@/shared/lib/utils";
import { Badge, Button, Card, CardBody, CardHeader, EmptyState, ErrorState, Input, Label, Skeleton } from "@/shared/ui/core";
import { Dialog } from "@/shared/ui/overlays";

export interface DbTable { table: string; expected: number; rows: number | null }
export interface DbRun {
  run_id: number; version: string; source: string; mode: string; started_at: string; finished_at: string | null;
  rows_loaded: number | null; status: string; message: string | null;
}
export interface DbReport {
  ok: boolean; loaded?: boolean; error?: string; errorMessage?: string; dataset_id?: string; version?: string;
  database?: string; source?: string; tables?: DbTable[]; checks?: { check_name: string; violations: number }[];
  balance?: { split: string; rows: number; fraud: number; fraud_pct: number }[]; runs?: DbRun[];
  target: "aws" | "floci"; received_at?: string;
}
export interface DbState { mode: "aws" | "local"; can_ingest: boolean; reports: DbReport[] }

const TARGET: Record<string, string> = { aws: "AWS", floci: "the local AWS stack (Floci)" };
// the Operations actions (deploy/ops_actions.json) a PC runs through the operations agent
const LOCAL_ACTIONS = [
  { action: "dataset_check", label: "Check the dataset", hint: "ingest.py check: checksums, row counts, quality rules" },
  { action: "sync_data", label: "Prepare for training here", hint: "argus_sample_data -> training/data" },
  { action: "aws_local_dataset", label: "Ingest into the local AWS stack", hint: "rehearse.py dataset (Floci, kept with keep)" },
  { action: "aws_dataset", label: "Ingest into AWS", hint: "ops.py dataset: S3, then the database" },
];

function verdict(r: DbReport): { tone: "ok" | "bad" | "warn"; text: string } {
  if (r.error || r.errorMessage) return { tone: "bad", text: "error" };
  if (r.runs?.[0]?.status === "running") return { tone: "warn", text: "ingest running" };
  if (r.loaded === false) return { tone: "warn", text: "not loaded yet" };
  return r.ok ? { tone: "ok", text: "matches the dataset" } : { tone: "bad", text: "does not match" };
}

export function ReportView({ r }: { r: DbReport }) {
  const v = verdict(r);
  const total = (r.tables ?? []).reduce((n, t) => n + (t.rows ?? 0), 0);
  return (
    <div className="space-y-3 rounded-xl border border-line p-3" data-testid={`report-${r.target}`}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <b>{TARGET[r.target] ?? r.target}</b>
        <Badge tone={v.tone}>{v.text}</Badge>
        {r.version && <span className="text-[11px] text-muted">{r.dataset_id} v{r.version} · {r.database ?? "argus_data"} · {fmt.int(total)} rows</span>}
        {r.received_at && <span className="ml-auto text-[11px] text-muted">report {fmt.ago(r.received_at)}</span>}
      </div>
      {(r.error || r.errorMessage) && <div className="text-xs text-bad">{r.error ?? r.errorMessage}</div>}
      {!!r.tables?.length && (
        <div className="grid grid-cols-2 gap-x-6 gap-y-0.5 text-[11px] md:grid-cols-3">
          {r.tables.map((t) => (
            <div key={t.table} className="flex items-center justify-between gap-2">
              <span className="truncate text-muted">{t.table}</span>
              <span className={t.rows === t.expected ? "" : "text-bad"}>{t.rows === null ? "-" : fmt.int(t.rows)}{t.rows !== t.expected && ` / ${fmt.int(t.expected)}`}</span>
            </div>))}
        </div>)}
      {!!r.checks?.length && (
        <div className="flex flex-wrap gap-1.5">
          {r.checks.map((c) => (
            <Badge key={c.check_name} tone={c.violations === 0 ? "ok" : "bad"}>
              {c.violations === 0 ? <CircleCheck className="mr-1 inline h-3 w-3" /> : <CircleX className="mr-1 inline h-3 w-3" />}
              {c.check_name.replaceAll("_", " ")}{c.violations ? `: ${c.violations}` : ""}
            </Badge>))}
        </div>)}
      {!!r.balance?.length && (
        <div className="text-[11px] text-muted">class balance: {r.balance.map((b) => `${b.split} ${fmt.int(b.rows)} rows, ${b.fraud_pct.toFixed(3)}% fraud`).join(" · ")}</div>)}
      {!!r.runs?.length && (
        <div className="space-y-0.5 text-[11px]">
          <div className="text-muted">ingest log</div>
          {r.runs.slice(0, 5).map((x) => (
            <div key={x.run_id} className="flex flex-wrap items-center gap-2">
              <Badge tone={x.status === "ok" ? "ok" : x.status === "running" ? "warn" : "bad"}>{x.status}</Badge>
              <span>#{x.run_id} {x.mode} v{x.version}</span>
              <span className="text-muted">{fmt.ago(x.started_at)} · {x.rows_loaded === null ? "…" : `${fmt.int(x.rows_loaded)} rows added`}</span>
              {x.message && <span className="text-bad">{x.message}</span>}
            </div>))}
        </div>)}
    </div>
  );
}

export function DatabaseCard() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [ask, setAsk] = useState<null | { force: boolean }>(null);
  const [reason, setReason] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: keys.dataDatabase, queryFn: () => api.get<DbState>("/data/database"),
    refetchInterval: (q) => (q.state.data?.reports.some((r) => r.runs?.[0]?.status === "running") ? 5000 : false),
  });
  const ingest = useMutation({
    mutationFn: (force: boolean) => api.post<{ started: boolean }>("/data/database/ingest", { force, reason }),
    onSuccess: (_r, force) => {
      toast.success(force ? "Re-ingest started" : "Ingest started", { description: "The dataset Lambda loads the dataset from S3 into the database; this card follows it." });
      setAsk(null); setReason("");
      setTimeout(() => qc.invalidateQueries({ queryKey: keys.dataDatabase }), 1500);
    },
    onError: showError,
  });
  const running = !!data?.reports.some((r) => r.runs?.[0]?.status === "running");
  return (
    <Card>
      <CardHeader title="Database" icon={<DatabaseZap className="h-4 w-4" />}
        subtitle="RDS PostgreSQL, database argus_data: the 14 tables of argus_sample_data/sql/argus_dataset.sql, loaded from the data bucket by the dataset Lambda (rows per table against the manifest, the data-quality checks, the ingest log)"
        actions={data?.mode === "aws" && (
          <div className="flex gap-2">
            <Button size="sm" onClick={() => setAsk({ force: false })} disabled={running}><Upload className="h-3.5 w-3.5" /> Ingest</Button>
            <Button size="sm" variant="danger" onClick={() => setAsk({ force: true })} disabled={running}><RefreshCw className="h-3.5 w-3.5" /> Re-ingest</Button>
          </div>)} />
      <CardBody className="space-y-3">
        {error ? <ErrorState error={error} /> : isLoading || !data ? <Skeleton className="h-24" /> : (
          <>
            {data.reports.map((r) => <ReportView key={r.target} r={r} />)}
            {!data.reports.length && <EmptyState title="No database report on this machine yet"
              hint="The database is on AWS. Ingest into the local AWS stack (Floci) or into AWS below: the report appears here." />}
            {data.mode === "local" && (
              <div className="grid gap-2 md:grid-cols-2">
                {LOCAL_ACTIONS.map((a) => (
                  <button key={a.action} onClick={() => navigate(`/operations?run=${a.action}`)}
                    className="rounded-xl border border-line px-3 py-2 text-left text-xs hover:bg-white/[0.04]">
                    <div className="font-medium">{a.label}</div><div className="text-[11px] text-muted">{a.hint}</div>
                  </button>))}
              </div>)}
          </>)}
      </CardBody>
      <Dialog open={!!ask} onOpenChange={(o) => { if (!o) setAsk(null); }} title={ask?.force ? "Re-ingest the dataset?" : "Ingest the dataset?"}
        description={ask?.force ? "Drops every dataset table and loads them again from the data bucket (a minute or two). The ingest log is kept."
          : "Loads what is missing from the data bucket (a new dataset version reloads every table). Rows already there are kept."}>
        <div className="space-y-3">
          <div><Label>reason</Label><Input aria-label="reason" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="why (kept in the change log)" /></div>
          <div className="flex justify-end gap-2">
            <Button onClick={() => setAsk(null)}>Cancel</Button>
            <Button variant={ask?.force ? "danger" : "primary"} loading={ingest.isPending} disabled={!reason.trim()}
              onClick={() => ask && ingest.mutate(ask.force)}>{ask?.force ? "Re-ingest" : "Ingest"}</Button>
          </div>
        </div>
      </Dialog>
    </Card>
  );
}
