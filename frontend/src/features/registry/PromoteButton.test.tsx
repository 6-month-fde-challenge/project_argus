import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "@/shared/ui/overlays";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
vi.mock("@/shared/api/client", () => ({ api: { get: vi.fn(), post: (...a: unknown[]) => post(...a) }, showError: vi.fn() }));
vi.mock("sonner", () => ({ toast: { success: vi.fn() } }));

import { Handovers, PromoteButton, type Version } from "./RegistryPage";

const wrap = (ui: ReactNode) => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><TooltipProvider>{ui}</TooltipProvider></QueryClientProvider>);
const v = (over: Partial<Version>): Version => ({ version: "3", run_id: "", source: "s3://m/models/argus_prod_a100", status: "candidate",
  created: 0, run: "argus_prod_a100", aliases: [], ...over });

describe("Promote to production (MLflow approval, AWS console)", () => {
  beforeEach(() => { post.mockReset(); });

  it("sends a candidate's version to the promote endpoint with the approval reason in production", async () => {
    post.mockResolvedValue({ status: "installing", run: "argus_prod_a100" });
    wrap(<PromoteButton model="argus-fraud" v={v({})} production />);
    fireEvent.click(screen.getByRole("button", { name: /Promote/ }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("argus_prod_a100 becomes the live model");
    fireEvent.change(screen.getByPlaceholderText("your name"), { target: { value: "test-requester" } });
    fireEvent.change(screen.getByPlaceholderText("approver"), { target: { value: "test-approver" } });
    fireEvent.change(screen.getByPlaceholderText("why"), { target: { value: "GO on the holdout, reviewed the report" } });
    fireEvent.click(screen.getAllByRole("button", { name: /^Promote$/ }).at(-1)!);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [path, body] = post.mock.calls[0];
    expect(path).toBe("/registry/models/argus-fraud/versions/3/promote");
    expect(body).toEqual({ approval: { requested_by: "test-requester", approved_by: "test-approver", reason: "GO on the holdout, reviewed the report" } });
  });

  it("promotes straight away outside production (no approval form)", async () => {
    post.mockResolvedValue({});
    wrap(<PromoteButton model="argus-fraud" v={v({})} production={false} />);
    fireEvent.click(screen.getByRole("button", { name: /Promote/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/registry/models/argus-fraud/versions/3/promote", {}));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("never offers a test or rejected version, and shows the live one as production", () => {
    const { rerender } = wrap(<PromoteButton model="argus-fraud" v={v({ status: "test" })} production />);
    expect(screen.getByRole("button", { name: "Promote" })).toBeDisabled();
    rerender(<QueryClientProvider client={new QueryClient()}><TooltipProvider><PromoteButton model="argus-fraud" v={v({ aliases: ["production"] })} production /></TooltipProvider></QueryClientProvider>);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("production")).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });
});

describe("Hand-overs waiting for the registrar (AWS console)", () => {
  it("lists them and registers one again through the registrar endpoint", async () => {
    const { api } = await import("@/shared/api/client");
    (api.get as ReturnType<typeof vi.fn>).mockResolvedValue({ mode: "aws", handovers: [{ run: "argus_prod_a100", files: 23, bytes: 285_570_262, uploaded: "2026-12-20T10:00:00Z" }] });
    post.mockReset(); post.mockResolvedValue({ started: true, run: "argus_prod_a100" });
    wrap(<Handovers />);
    expect(await screen.findByText("argus_prod_a100")).toBeInTheDocument();
    expect(screen.getByText(/23 files · 286 MB/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Register again/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/registry/handovers/argus_prod_a100/register", { reason: "register again from the console" }));
  });

  it("shows nothing on a PC (no registrar there)", async () => {
    const { api } = await import("@/shared/api/client");
    (api.get as ReturnType<typeof vi.fn>).mockResolvedValue({ mode: "local", handovers: [] });
    const { container } = wrap(<Handovers />);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
