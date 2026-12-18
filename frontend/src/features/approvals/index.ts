import { UserCheck } from "lucide-react";
import { lazyPage, type FeatureDef } from "@/app/feature";

export const approvalsFeature: FeatureDef = {
  id: "approvals",
  nav: { label: "Approvals", icon: UserCheck, path: "/approvals", section: "Operate", order: 5 },
  routes: [{ path: "approvals", ...lazyPage(() => import("./ApprovalsPage")) }],
};
