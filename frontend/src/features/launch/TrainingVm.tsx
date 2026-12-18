/** AWS console: training runs on a Hyperstack VM started by the retrain Lambda (Plan D, flow F4).
 * The same choices as a run from an operator's machine (Operations -> Train on Hyperstack): any deployed profile,
 * single-setting overrides, the machine size, and resuming a run that failed half way. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { History, Power, Rocket, Server } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { api, showError } from "@/shared/api/client";
import { keys } from "@/shared/api/queries";
import type { TrainingVm, TrainingVmStatus } from "@/shared/api/types";
import { fmt } from "@/shared/lib/utils";
import { Badge, Button, Card, CardBody, CardHeader, ErrorState, Input, Label, NativeSelect } from "@/shared/ui/core";
import { Dialog } from "@/shared/ui/overlays";
import { badOverrides, parseOverrides } from "./params";

const RUN_RE = /^[a-z0-9][a-z0-9_-]{1,62}$/;
const PROFILE_HINT: Record<string, string> = {
  prod: "prod (prod_a100: the production run)",
  smoke: "smoke (test profile: tiny models, never served live)",
};

/** "Delete VM" asks first: deleting a VM loses everything on it that is not in S3 yet. */
export function DeleteVmDialog({ vm, onCancel, onConfirm, pending }: { vm: TrainingVm | null; onCancel: () => void; onConfirm: () => void; pending: boolean }) {
  return (
    <Dialog open={!!vm} onOpenChange={(o) => { if (!o) onCancel(); }} title={`Delete ${vm?.name ?? "the VM"}?`}
      description="Billing stops at once. Whatever is on the VM and not yet in S3 is lost: a run still training is lost from its last finished stage (a failed run's finished stages are kept in S3 for 14 days, to resume).">
      <div className="space-y-3 text-xs">
        <div className="rounded-xl border border-line px-3 py-2"><b>{vm?.name}</b> <span className="text-muted">run {vm?.run_name ?? "?"} · {vm?.profile ?? "?"} · {vm?.flavor ?? "?"} · {vm?.status}</span></div>
        <div className="flex justify-end gap-2">
          <Button onClick={onCancel}>Keep it</Button>
          <Button variant="danger" onClick={onConfirm} loading={pending}><Power className="h-3.5 w-3.5" /> Delete the VM</Button>
        </div>
      </div>
    </Dialog>
  );
}

export function TrainingVmPanel() {
  const qc = useQueryClient();
  const { data, error } = useQuery({ queryKey: keys.trainingVm, queryFn: () => api.get<TrainingVmStatus>("/training-vm"), refetchInterval: 15000 });
  const month = new Date().toISOString().slice(0, 7).replace("-", "");
  const [profile, setProfile] = useState("prod");
  const [runName, setRunName] = useState(`argus_${month}`);
  const [reason, setReason] = useState("");
  const [flavor, setFlavor] = useState("");
  const [overrides, setOverrides] = useState("");
  const [resume, setResume] = useState(false);
  const [confirm, setConfirm] = useState<TrainingVm | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: keys.trainingVm });
  const lines = parseOverrides(overrides);
  const bad = badOverrides(lines);
  const start = useMutation({
    mutationFn: () => api.post<{ vm_name?: string; flavor?: string }>("/training-vm/start",
      { profile, run_name: runName, reason, overrides: lines, flavor: flavor || undefined, resume }),
    onSuccess: (r) => {
      toast.success(resume ? "Resuming the run" : "Training VM starting", {
        description: `${r.vm_name ?? ""} (${r.flavor ?? "default machine"}): it trains ${runName}${resume ? " from its first unfinished stage" : ""}, uploads the bundle to S3 and is deleted.` });
      refresh();
    },
    onError: showError,
  });
  const stop = useMutation({
    mutationFn: (id: string | number) => api.post(`/training-vm/${id}/stop`),
    onSuccess: () => { toast.success("Deleting the VM"); setConfirm(null); refresh(); },
    onError: showError,
  });
  const busy = !!data?.vms.length;
  const profiles = data?.profiles?.length ? data.profiles : ["prod", "smoke"];
  const flavors = data?.flavors ?? [];
  const resumable = data?.resumable ?? [];
  const canResume = resumable.some((r) => r.run === runName);
  return (
    <div className="space-y-5">
      <Card><CardHeader title="Train on Hyperstack" icon={<Rocket className="h-4 w-4" />}
        subtitle="One GPU VM per run: it pulls the data and base models, runs every stage (several at once on a multi-GPU machine), uploads the bundle to the S3 hand-over prefix (the registrar checks and registers it) and is deleted. No idle GPU cost." />
        <CardBody className="space-y-3">
          <div className="grid gap-3 md:grid-cols-4">
            <div><Label>profile</Label>
              <NativeSelect value={profile} onChange={(e) => setProfile(e.target.value)} aria-label="profile">
                {profiles.map((p) => <option key={p} value={p}>{PROFILE_HINT[p] ?? p}</option>)}
              </NativeSelect></div>
            <div><Label>machine</Label>
              <NativeSelect value={flavor} onChange={(e) => setFlavor(e.target.value)} aria-label="machine">
                <option value="">{data?.flavor ? `${data.flavor} (default)` : "default"}</option>
                {flavors.filter((f) => f !== data?.flavor).map((f) => <option key={f} value={f}>{f}</option>)}
              </NativeSelect></div>
            <div><Label>run name</Label><Input value={runName} onChange={(e) => setRunName(e.target.value.toLowerCase())} aria-label="run name" /></div>
            <div><Label>reason</Label><Input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="why now" aria-label="reason" /></div>
          </div>
          <div><Label>overrides for this run (one key=value per line, keys of the profile; checked before any VM is created)</Label>
            <textarea value={overrides} onChange={(e) => setOverrides(e.target.value)} rows={2} aria-label="overrides"
              className="w-full rounded-lg border border-line bg-black/20 p-2 font-mono text-xs outline-none focus:border-brand/60" placeholder={"pilot.max_steps=200\ndpo.max_pairs=3000"} /></div>
          {bad.length > 0 && <div className="text-[11px] text-bad">Not key=value: {bad.slice(0, 3).join(", ")}</div>}
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" checked={resume} onChange={(e) => setResume(e.target.checked)} aria-label="resume" />
            resume: continue this run from its first unfinished stage (its finished stages were kept in S3 when it failed)
          </label>
          {resume && !canResume && <div className="text-[11px] text-warn">No kept stages for {runName}: pick one of the runs below.</div>}
          {!RUN_RE.test(runName) && <div className="text-[11px] text-bad">Run name: lowercase letters, digits, - and _ (2-63 characters).</div>}
          <Button variant="primary" onClick={() => start.mutate()} loading={start.isPending}
            disabled={busy || !RUN_RE.test(runName) || !reason.trim() || bad.length > 0 || (resume && !canResume)}>
            <Rocket className="h-4 w-4" /> {resume ? "Resume training" : "Start training"}</Button>
          {busy && <div className="text-[11px] text-warn">A training VM already exists: one run at a time.</div>}
        </CardBody></Card>
      {resumable.length > 0 && (
        <Card><CardHeader title="Runs to resume" icon={<History className="h-4 w-4" />} subtitle="Failed half way; their finished stages are kept in S3 for 14 days" />
          <CardBody className="space-y-2 text-xs">{resumable.map((r) => (
            <div key={r.run} className="flex items-center gap-3 rounded-xl border border-line px-3 py-2">
              <div className="flex-1"><b>{r.run}</b> <span className="text-muted">{fmt.mb(r.bytes / 1e6)} · {new Date(r.modified).toLocaleString()}</span></div>
              <Button size="sm" onClick={() => { setRunName(r.run); setResume(true); }}>Resume this run</Button>
            </div>))}
          </CardBody></Card>)}
      <Card><CardHeader title="Training VMs" icon={<Server className="h-4 w-4" />} subtitle="Hyperstack, as the retrain Lambda sees them" />
        <CardBody className="space-y-2 text-xs">
          {error && <ErrorState error={error} />}
          {data && !data.vms.length && <div className="text-muted">No training VM: nothing is being billed on Hyperstack.</div>}
          {data?.vms.map((v) => (
            <div key={String(v.id)} className="flex items-center gap-3 rounded-xl border border-line px-3 py-2">
              <div className="flex-1"><b>{v.name}</b> <span className="text-muted">{v.run_name} · {v.profile}{v.flavor ? ` · ${v.flavor}` : ""}{v.resume ? " · resumed" : ""} · {v.created_at}</span></div>
              <Badge tone={v.status === "ACTIVE" ? "ok" : "warn"}>{v.status}</Badge>
              <Button size="sm" onClick={() => setConfirm(v)}><Power className="h-3.5 w-3.5" /> Delete VM</Button>
            </div>))}
        </CardBody></Card>
      <DeleteVmDialog vm={confirm} onCancel={() => setConfirm(null)} onConfirm={() => confirm && stop.mutate(confirm.id)} pending={stop.isPending} />
    </div>
  );
}
