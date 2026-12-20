import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Box, CheckCircle2, ExternalLink, PackageOpen, RotateCw, Rocket, Tag } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { api, showError } from "@/shared/api/client";
import { keys, useServices } from "@/shared/api/queries";
import type { Approval } from "@/shared/api/types";
import { fmt } from "@/shared/lib/utils";
import { Badge, Button, Card, CardBody, CardHeader, EmptyState, ErrorState, PageHeader, Skeleton } from "@/shared/ui/core";
import { ApprovalFields, approvalReady, emptyApproval, isApprovalError } from "@/shared/ui/governance";
import { Dialog, Tabs, Tip } from "@/shared/ui/overlays";

export interface Version { version: string; run_id: string; source: string; status: string; created: number; run?: string | null; promotion?: string | null; aliases?: string[] }
interface Model { name: string; created: number; updated: number; versions: Version[] }

/** MLflow approval (Architecture 5.2): "Promote to production" on a registered version moves it to live through the
 * same activation as the Scoring page - two signed-in people in production, candidates only - and the version gets
 * MLflow's "production" alias. */
export function PromoteButton({ model, v, production }: { model: string; v: Version; production: boolean }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [approval, setApproval] = useState<Approval>(emptyApproval);
  const promote = useMutation({
    mutationFn: (withApproval: boolean) =>
      api.post(`/registry/models/${encodeURIComponent(model)}/versions/${v.version}/promote`, withApproval ? { approval } : {}),
    onSuccess: () => { toast.success(`${model} v${v.version} (${v.run}) promoted to production`); setOpen(false); setApproval(emptyApproval);
      qc.invalidateQueries({ queryKey: keys.registryModels }); qc.invalidateQueries({ queryKey: keys.scoringModels }); qc.invalidateQueries({ queryKey: keys.services }); },
    onError: (e) => { if (isApprovalError(e)) setOpen(true); else { setOpen(false); showError(e); } },
  });
  if (v.aliases?.includes("production")) return <Badge tone="ok"><CheckCircle2 className="h-3 w-3" /> production</Badge>;
  if (!v.run) return null;
  if (v.status !== "candidate")
    return <Tip content={`Only a candidate (measured, GO on the holdout) can go to production: this version is ${v.status ?? "unknown"}.`}>
      <span><Button size="sm" disabled>Promote</Button></span></Tip>;
  return (
    <>
      <Button size="sm" onClick={() => (production ? setOpen(true) : promote.mutate(false))} loading={promote.isPending}><Rocket className="h-3 w-3" /> Promote</Button>
      {open && (
        <Dialog open onOpenChange={(o) => !o && setOpen(false)} title={`Promote ${model} v${v.version} to production`}
          description={`${v.run} becomes the live model for every payment. In production a second signed-in person approves it on the Approvals page.`}>
          <div className="space-y-3">
            <ApprovalFields value={approval} onChange={setApproval} />
            <div className="flex justify-end gap-2"><Button variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
              <Button variant="primary" onClick={() => promote.mutate(true)} loading={promote.isPending} disabled={!approvalReady(approval)}>Promote</Button></div>
          </div>
        </Dialog>)}
    </>
  );
}
interface MlRun { run_id: string; run_name: string; status: string; start_time: number; end_time: number; tags: Record<string, string>; key_metrics: Record<string, number>; metric_count: number }

interface Handover { run: string; files: number; bytes: number; uploaded: string }

/** AWS console: hand-overs the registrar has not registered (a file failed its sha256 check, or the trigger never
 * fired) - "Register again" runs the same registrar Lambda as the upload (ops.py register on the command line). */
export function Handovers() {
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["registry", "handovers"], queryFn: () => api.get<{ mode: string; handovers: Handover[] }>("/registry/handovers"), refetchInterval: 30000, retry: false });
  const again = useMutation({
    mutationFn: (run: string) => api.post(`/registry/handovers/${run}/register`, { reason: "register again from the console" }),
    onSuccess: (_, run) => { toast.success(`Registering ${run} again: it appears below once its files pass the check`); qc.invalidateQueries({ queryKey: ["registry"] }); },
    onError: showError,
  });
  if (!data?.handovers.length) return null;
  return (
    <Card className="mb-5"><CardHeader title="Hand-overs waiting for the registrar" subtitle="Uploaded but not registered: the notification e-mail says why (a file that does not match its sha256 is never copied)" icon={<PackageOpen className="h-4 w-4" />} />
      <CardBody className="space-y-2">
        {data.handovers.map((h) => (
          <div key={h.run} className="flex items-center gap-3 rounded-xl border border-warn/30 px-3 py-2 text-xs">
            <span className="min-w-0 flex-1 truncate font-mono">{h.run}</span>
            <span className="text-muted">{h.files} files · {fmt.mb(h.bytes / 1e6)} · {fmt.ago(h.uploaded)}</span>
            <Button size="sm" onClick={() => again.mutate(h.run)} loading={again.isPending && again.variables === h.run}><RotateCw className="h-3 w-3" /> Register again</Button>
          </div>))}
      </CardBody>
    </Card>
  );
}

function Models() {
  const { data: svc } = useServices();
  const production = svc?.serving_setup === "production";
  const { data, error, isLoading } = useQuery({ queryKey: keys.registryModels, queryFn: () => api.get<Model[]>("/registry/models"), refetchInterval: 15000 });
  if (error) return <ErrorState error={error} />;
  if (isLoading) return <Skeleton className="h-40" />;
  if (!data?.length) return <EmptyState title="No registered models yet" hint="The registry stage of every run registers argus-scorer and argus-explainer." />;
  return (
    <div className="grid gap-5 lg:grid-cols-2">
      {data.map((m) => (
        <Card key={m.name}>
          <CardHeader title={m.name} subtitle={m.name === "argus-scorer" ? "FP8 scorer student, or XGBoost on HYBRID runs" : "AWQ 4-bit explainer student"} icon={<Box className="h-4 w-4" />}
            actions={<Badge tone="brand">{m.versions.length} versions</Badge>} />
          <CardBody className="space-y-2">
            {m.versions.slice(0, 8).map((v) => (
              <div key={v.version} className="flex items-center gap-3 rounded-xl border border-line bg-white/[0.02] px-3 py-2 text-xs">
                <span className="grid h-7 w-9 place-items-center rounded-md bg-brand/10 font-mono text-brand">v{v.version}</span>
                <span className="min-w-0 flex-1 truncate font-mono text-muted" title={v.source}>{v.source?.split("/artifacts/").pop()}</span>
                <Badge tone={v.status === "candidate" ? "warn" : "ok"}><Tag className="h-3 w-3" />{v.status}</Badge>
                {v.promotion?.startsWith("refused") && <Tip content={v.promotion}><span><Badge tone="bad">refused</Badge></span></Tip>}
                <span className="text-muted">{fmt.ago(v.created)}</span>
                <PromoteButton model={m.name} v={v} production={production} />
              </div>
            ))}
          </CardBody>
        </Card>
      ))}
    </div>
  );
}

function Runs() {
  const { data, error, isLoading } = useQuery({ queryKey: keys.registryRuns, queryFn: () => api.get<MlRun[]>("/registry/runs"), refetchInterval: 15000 });
  if (error) return <ErrorState error={error} />;
  if (isLoading) return <Skeleton className="h-40" />;
  if (!data?.length) return <EmptyState title="No MLflow runs yet" />;
  return (
    <Card><div className="overflow-x-auto"><table className="w-full text-xs">
      <thead><tr className="text-left text-muted">{["run", "teacher", "scorer", "gate", "prompt format", "metrics", "logged"].map((h) => <th key={h} className="px-4 py-2.5 font-medium">{h}</th>)}</tr></thead>
      <tbody>{data.map((r) => (
        <tr key={r.run_id} className="border-t border-line/60">
          <td className="px-4 py-2.5 font-medium">{r.run_name}</td>
          <td className="px-4 py-2.5">{fmt.model(r.tags.teacher)}</td>
          <td className="px-4 py-2.5"><Badge tone={r.tags.scorer?.startsWith("LLM") ? "brand" : "violet"}>{r.tags.scorer ?? "–"}</Badge></td>
          <td className="px-4 py-2.5">{r.tags.gate_decision}</td>
          <td className="px-4 py-2.5">{r.tags.prompt_format}</td>
          <td className="px-4 py-2.5">{r.metric_count}</td>
          <td className="px-4 py-2.5 text-muted">{fmt.ago(r.start_time)}</td>
        </tr>))}</tbody></table></div></Card>
  );
}

export default function RegistryPage() {
  const { data: svc } = useServices();
  const url = svc?.mlflow_url ?? "http://localhost:5000";
  return (
    <>
      <PageHeader eyebrow="Models" title="Model registry" subtitle="MLflow tracking and registry (FR-ML-08, TR-DEP-03): every run's data snapshot, prompt format, config, metrics and serving models."
        actions={<Button asChild><a href={url} target="_blank" rel="noreferrer"><ExternalLink className="h-4 w-4" /> Open MLflow</a></Button>} />
      <Tabs tabs={[
        { id: "models", label: "Registered models", content: <><Handovers /><Models /></> },
        { id: "runs", label: "Tracked runs", content: <Runs /> },
        { id: "mlflow", label: "MLflow UI", content: svc?.mlflow === "ok"
          ? <Card className="overflow-hidden"><iframe title="MLflow" src={url} className="h-[78vh] w-full bg-white" /></Card>
          : <EmptyState title="MLflow is not running" hint="Start it with `docker compose up -d mlflow`." /> },
      ]} />
    </>
  );
}
