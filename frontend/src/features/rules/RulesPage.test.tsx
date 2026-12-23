import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "@/shared/ui/overlays";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
const showError = vi.fn();
let me: { auth: string; user: string } = { auth: "none", user: "" };
vi.mock("@/shared/api/client", () => ({
  api: { get: vi.fn().mockResolvedValue({ blocked_devices: [] }), post: (...a: unknown[]) => post(...a), del: vi.fn() },
  showError: (e: unknown) => showError(e),
}));
vi.mock("@/shared/api/queries", async (actual) => ({ ...(await actual<object>()), useMe: () => ({ data: me }) }));
vi.mock("sonner", () => ({ toast: { success: vi.fn() } }));

import { ListCard, ThresholdEditor } from "./RulesPage";

const wrap = (ui: ReactNode) => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><TooltipProvider>{ui}</TooltipProvider></QueryClientProvider>);
const state = { thresholds: { medium: 0.3, review: 0.6, block: 0.85 }, mcc_thresholds: {}, rules_version: 1, threshold_version: 1 };

describe("Rules & policy with the AWS sign-in", () => {
  beforeEach(() => { post.mockReset(); showError.mockReset(); me = { auth: "alb-cognito", user: "test-requester@example.test" }; });

  it("asks only for a reason, sends no typed names, and reports a parked change through showError", async () => {
    const parked = Object.assign(new Error("sent for approval"), { status: 428, code: "APPROVAL_PENDING" });
    post.mockRejectedValue(parked);
    wrap(<ThresholdEditor state={state} />);
    const apply = screen.getByRole("button", { name: /Approve and apply/ });
    await waitFor(() => expect(apply).toBeDisabled());                       // Bug: it waited for a typed approver
    fireEvent.change(screen.getByPlaceholderText("why"), { target: { value: "recommended cut-offs of the run" } });
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [path, body] = post.mock.calls[0];
    expect(path).toBe("/scoring/admin/thresholds");
    expect(body).toMatchObject({ review: 0.6, block: 0.85, requested_by: "test-requester@example.test", reason: "recommended cut-offs of the run" });
    expect(JSON.stringify(body)).not.toMatch(/karthik|ananya/);               // Bug: hard-coded people
    await waitFor(() => expect(showError).toHaveBeenCalledWith(parked));      // shown as "Sent for approval"
  });

  it("changes a list as the signed-in user with a reason", async () => {
    post.mockResolvedValue({});
    wrap(<ListCard name="blocked_devices" title="Blocked devices" hint="" />);
    fireEvent.change(screen.getByPlaceholderText("D_…"), { target: { value: "D_123" } });
    expect(screen.getByRole("button", { name: "add to blocked_devices" })).toBeDisabled();
    fireEvent.change(screen.getByPlaceholderText("why this change"), { target: { value: "confirmed mule device" } });
    fireEvent.click(screen.getByRole("button", { name: "add to blocked_devices" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/scoring/admin/lists/blocked_devices",
      { item: "D_123", by: "test-requester@example.test", reason: "confirmed mule device" }));
  });
});

describe("Rules & policy without a login (local UI)", () => {
  beforeEach(() => { post.mockReset(); me = { auth: "none", user: "" }; });

  it("names the person who changes a list (no default name)", async () => {
    post.mockResolvedValue({});
    wrap(<ListCard name="blocked_devices" title="Blocked devices" hint="" />);
    fireEvent.change(screen.getByPlaceholderText("D_…"), { target: { value: "D_9" } });
    fireEvent.change(screen.getByPlaceholderText("why this change"), { target: { value: "test" } });
    expect(screen.getByRole("button", { name: "add to blocked_devices" })).toBeDisabled();
    fireEvent.change(screen.getByPlaceholderText("your name"), { target: { value: "test-requester" } });
    fireEvent.click(screen.getByRole("button", { name: "add to blocked_devices" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/scoring/admin/lists/blocked_devices",
      { item: "D_9", by: "test-requester", reason: "test" }));
  });
});
