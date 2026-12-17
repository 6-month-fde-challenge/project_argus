/** AWS console: training runs on a Hyperstack VM started by the retrain Lambda (Plan D, flow F4). */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Power, Rocket, Server } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { api, showError } from "@/shared/api/client";
import { keys } from "@/shared/api/queries";
import type { TrainingVm } from "@/shared/api/types";
import { Badge, Button, Card, CardBody, CardHeader, ErrorState, Input, Label, NativeSelect } from "@/shared/ui/core";

const RUN_RE = /^[a-z0-9][a-z0-9_-]{1,62}$/;

export function TrainingVmPanel() {
  const qc = useQueryClient();
  const { data, error } = useQuery({ queryKey: keys.trainingVm, queryFn: () => api.get<{ available: boolean; vms: TrainingVm[] }>("/training-vm"), refetchInterval: 15000 });
  const month = new Date().toISOString().slice(0, 7).replace("-", "");
  const [profile, setProfile] = useState("prod");
  const [runName, setRunName] = useState(`argus_${month}`);
  const [reason, setReason] = useState("");
  const refresh = () => qc.invalidateQueries({ queryKey: keys.trainingVm });
  const start = useMutation({
    mutationFn: () => api.post<{ vm_name?: string }>("/training-vm/start", { profile, run_name: runName, reason }),
    onSuccess: (r) => { toast.success("Training VM starting", { description: `${r.vm_name ?? ""}: it trains ${runName}, uploads the bundle to S3 and deletes itself.` }); refresh(); },
    onError: showError,
  });
  const stop = useMutation({ mutationFn: (id: string | number) => api.post(`/training-vm/${id}/stop`), onSuccess: () => { toast.success("Stopping the VM"); refresh(); }, onError: showError });
  const busy = !!data?.vms.length;
  return (
    <div className="space-y-5">
      <Card><CardHeader title="Train on Hyperstack" icon={<Rocket className="h-4 w-4" />}
        subtitle="One A100 VM per run: it pulls the data and base models, runs every stage, uploads the bundle to the S3 hand-over prefix (the registrar checks and registers it) and deletes itself. No idle GPU cost." />
        <CardBody className="space-y-3">
          <div className="grid gap-3 md:grid-cols-3">
            <div><Label>profile</Label>
              <NativeSelect value={profile} onChange={(e) => setProfile(e.target.value)}>
                <option value="prod">prod (prod_a100: the production run)</option>
                <option value="smoke">smoke (test profile: tiny models, never served live)</option>
              </NativeSelect></div>
            <div><Label>run name</Label><Input value={runName} onChange={(e) => setRunName(e.target.value.toLowerCase())} /></div>
            <div><Label>reason</Label><Input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="why now" /></div>
          </div>
          {!RUN_RE.test(runName) && <div className="text-[11px] text-bad">Run name: lowercase letters, digits, - and _ (2-63 characters).</div>}
          <Button variant="primary" onClick={() => start.mutate()} loading={start.isPending} disabled={busy || !RUN_RE.test(runName) || !reason.trim()}>
            <Rocket className="h-4 w-4" /> Start training</Button>
          {busy && <div className="text-[11px] text-warn">A training VM already exists: one run at a time.</div>}
        </CardBody></Card>
      <Card><CardHeader title="Training VMs" icon={<Server className="h-4 w-4" />} subtitle="Hyperstack, as the retrain Lambda sees them" />
        <CardBody className="space-y-2 text-xs">
          {error && <ErrorState error={error} />}
          {data && !data.vms.length && <div className="text-muted">No training VM: nothing is being billed on Hyperstack.</div>}
          {data?.vms.map((v) => (
            <div key={String(v.id)} className="flex items-center gap-3 rounded-xl border border-line px-3 py-2">
              <div className="flex-1"><b>{v.name}</b> <span className="text-muted">{v.run_name} · {v.profile} · {v.created_at}</span></div>
              <Badge tone={v.status === "ACTIVE" ? "ok" : "warn"}>{v.status}</Badge>
              <Button size="sm" onClick={() => stop.mutate(v.id)} loading={stop.isPending}><Power className="h-3.5 w-3.5" /> Delete VM</Button>
            </div>))}
        </CardBody></Card>
    </div>
  );
}
