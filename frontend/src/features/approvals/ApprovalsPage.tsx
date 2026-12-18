/** Two-person approval with a login (AWS console): changes requested by one signed-in user, decided by another. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, UserCheck, X } from "lucide-react";
import { toast } from "sonner";
import { api, showError } from "@/shared/api/client";
import { keys, useMe } from "@/shared/api/queries";
import type { ApprovalItem } from "@/shared/api/types";
import { fmt } from "@/shared/lib/utils";
import { Badge, Button, Card, CardBody, CardHeader, EmptyState, ErrorState, PageHeader, Skeleton } from "@/shared/ui/core";

const TONE: Record<ApprovalItem["status"], "ok" | "bad" | "warn" | "neutral"> = {
  pending: "warn", approving: "warn", approved: "ok", rejected: "neutral", failed: "bad", expired: "neutral",
};

export default function ApprovalsPage() {
  const qc = useQueryClient();
  const { data: me } = useMe();
  const { data, error, isLoading } = useQuery({ queryKey: keys.approvals, queryFn: () => api.get<ApprovalItem[]>("/approvals"), refetchInterval: 10000 });
  const decide = useMutation({
    mutationFn: ({ id, verb }: { id: string; verb: "approve" | "reject" }) =>
      api.post<{ status: string; result?: { message?: string } }>(`/approvals/${id}/${verb}`),
    onSuccess: (r, v) => {
      if (r.status === "failed") toast.error("Approved, but the change failed", { description: r.result?.message ?? "see the request below" });
      else toast.success(v.verb === "approve" ? "Approved: the change ran" : "Rejected");
      qc.invalidateQueries();
    },
    onError: (e) => showError(e),
  });
  const signedIn = me?.auth === "alb-cognito";
  const pending = data?.filter((a) => a.status === "pending") ?? [];
  const decided = data?.filter((a) => a.status !== "pending") ?? [];
  return (
    <>
      <PageHeader eyebrow="Operate" title="Approvals"
        subtitle="In production a change that affects live scoring needs two people: one signed-in user requests it, a different one with the right role approves it here. It then runs exactly as requested and is recorded with both names." />
      {!signedIn && me && (
        <Card className="mb-5 p-4 text-xs text-muted">This UI has no login (local / SSH tunnel): two-person changes carry both typed names instead, and nothing waits here.</Card>)}
      {error ? <ErrorState error={error} /> : isLoading ? <Skeleton className="h-64" /> : (
        <div className="space-y-5">
          <Card><CardHeader title="Waiting" icon={<UserCheck className="h-4 w-4" />} subtitle={`${pending.length} request(s)`} />
            <CardBody className="space-y-2">
              {!pending.length && <EmptyState title="Nothing waiting" hint="Requests appear here when someone asks for a production change." />}
              {pending.map((a) => (
                <div key={a.id} className="flex flex-wrap items-center gap-3 rounded-xl border border-line px-3 py-2">
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium">{a.what}</div>
                    <div className="text-[11px] text-muted">by <b className="text-ink">{a.requested_by}</b> · {fmt.ago(a.created * 1000)} · reason: {a.reason} · needs {a.approver_roles.join(" or ")}</div>
                    <code className="text-[10px] text-muted">{a.method} {a.path}</code>
                  </div>
                  {a.can_decide ? (
                    <div className="flex gap-2">
                      <Button size="sm" variant="primary" onClick={() => decide.mutate({ id: a.id, verb: "approve" })} loading={decide.isPending && decide.variables?.id === a.id}><Check className="h-3.5 w-3.5" /> Approve</Button>
                      <Button size="sm" onClick={() => decide.mutate({ id: a.id, verb: "reject" })}><X className="h-3.5 w-3.5" /> Reject</Button>
                    </div>) : <Badge>{a.requested_by === me?.user ? "yours: another person decides" : `needs ${a.approver_roles.join(" or ")}`}</Badge>}
                </div>))}
            </CardBody></Card>
          <Card><CardHeader title="Decided" subtitle="Last 24 h and older, newest first" />
            <CardBody className="space-y-1.5">
              {!decided.length && <div className="text-xs text-muted">None yet.</div>}
              {decided.map((a) => (
                <div key={a.id} className="flex items-center gap-3 text-xs">
                  <Badge tone={TONE[a.status]}>{a.status}</Badge>
                  <span className="flex-1 truncate">{a.what}</span>
                  <span className="text-muted">{a.requested_by} → {a.decided_by ?? "–"} · {fmt.ago((a.decided_at ?? a.created) * 1000)}</span>
                </div>))}
            </CardBody></Card>
        </div>)}
    </>
  );
}
