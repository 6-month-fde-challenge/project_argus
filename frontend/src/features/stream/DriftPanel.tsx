/** Daily drift check (MLOPS-02): PSI per feature and on the score against the live run's training reference. */
import { useQuery } from "@tanstack/react-query";
import { Waves } from "lucide-react";
import { api } from "@/shared/api/client";
import { keys } from "@/shared/api/queries";
import type { DriftResult } from "@/shared/api/types";
import { cn, fmt } from "@/shared/lib/utils";
import { Badge, Card, CardBody, CardHeader } from "@/shared/ui/core";

export function DriftPanel() {
  const { data, error } = useQuery({ queryKey: keys.drift, queryFn: () => api.get<{ threshold: number; latest: DriftResult | null }>("/scoring/drift"),
    refetchInterval: 60000, retry: false });
  const d = data?.latest;
  const limit = data?.threshold ?? 0.2;
  const rows = Object.entries(d?.psi ?? {}).sort((a, b) => (b[1] ?? -1) - (a[1] ?? -1));
  return (
    <Card className="mb-5"><CardHeader title="Drift (daily PSI)" icon={<Waves className="h-4 w-4" />}
      subtitle={`Each feature and the score against the live run's training reference; above ${limit} is a significant shift (CloudWatch alarm on AWS).`}
      actions={d ? <Badge tone={d.status === "drift" ? "bad" : d.status === "ok" ? "ok" : "neutral"}>{d.status === "too_few" ? "too few decisions" : d.status.replace("_", " ")}</Badge> : undefined} />
      <CardBody className="text-xs">
        {error && <div className="text-muted">Scoring API not reachable: no drift result to show.</div>}
        {data && !d && <div className="text-muted">No check yet: it runs daily on the serving host (python -m argus_api.drift).</div>}
        {d && (
          <>
            <div className="mb-2 text-muted">{d.run} · {d.n ?? 0} decisions in the last {d.hours} h · checked {fmt.ago(d.checked_at)}{d.message ? ` · ${d.message}` : ""}</div>
            {d.psi_score != null && <PsiRow name="score (calibrated probability)" value={d.psi_score} limit={limit} />}
            {rows.map(([k, v]) => <PsiRow key={k} name={k} value={v} limit={limit} />)}
          </>)}
      </CardBody></Card>
  );
}

function PsiRow({ name, value, limit }: { name: string; value: number | null; limit: number }) {
  const pct = value == null ? 0 : Math.min(1, value / (limit * 2));
  const bad = value != null && value > limit;
  return (
    <div className="flex items-center gap-3 py-0.5">
      <span className="w-56 truncate">{name}</span>
      <span className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-white/10">
        <span className={cn("absolute inset-y-0 left-0 rounded-full", bad ? "bg-bad" : "bg-ok/70")} style={{ width: `${pct * 100}%` }} />
        <span className="absolute inset-y-0 w-px bg-warn" style={{ left: "50%" }} />
      </span>
      <span className={cn("w-14 text-right tabular-nums", bad && "font-semibold text-bad")}>{value == null ? "–" : value.toFixed(3)}</span>
    </div>
  );
}
