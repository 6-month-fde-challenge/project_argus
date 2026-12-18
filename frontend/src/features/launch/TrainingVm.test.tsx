import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { badOverrides, parseOverrides } from "./params";

const get = vi.fn();
const post = vi.fn();
vi.mock("@/shared/api/client", () => ({ api: { get: (...a: unknown[]) => get(...a), post: (...a: unknown[]) => post(...a) }, showError: vi.fn() }));
vi.mock("sonner", () => ({ toast: { success: vi.fn() } }));

import { TrainingVmPanel } from "./TrainingVm";

const STATUS = {
  available: true, flavor: "n3-A100x1", flavors: ["n3-A100x1", "n3-A100x2"], profiles: ["prod", "smoke", "fast"],
  resumable: [{ run: "argus_202611", bytes: 5e8, modified: "2026-12-01T00:00:00Z" }],
  vms: [] as unknown[],
};
const wrap = (ui: ReactNode) => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>);

describe("override lines", () => {
  it("drops blank lines and comments, and flags what is not key=value", () => {
    expect(parseOverrides(" pilot.lr=1e-4 \n\n# a note\ndpo.max_pairs=10\r\n")).toEqual(["pilot.lr=1e-4", "dpo.max_pairs=10"]);
    expect(badOverrides(["a.b=1", "no-equals", "-x=1", "x="])).toEqual(["no-equals", "-x=1"]);
  });
});

describe("Train on Hyperstack (AWS console)", () => {
  beforeEach(() => { get.mockReset(); post.mockReset(); });

  it("offers the deployed profiles and machines and sends the overrides, machine and resume", async () => {
    get.mockResolvedValue(STATUS);
    post.mockResolvedValue({ vm_name: "argus-train-argus-202611", flavor: "n3-A100x2" });
    wrap(<TrainingVmPanel />);
    await screen.findByText("Runs to resume");
    expect(screen.getByRole("option", { name: "fast" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("machine"), { target: { value: "n3-A100x2" } });
    fireEvent.change(screen.getByLabelText("reason"), { target: { value: "OOM at dpo" } });
    fireEvent.change(screen.getByLabelText("overrides"), { target: { value: "dpo.max_pairs=3000\n" } });
    fireEvent.click(screen.getByRole("button", { name: "Resume this run" }));
    fireEvent.click(screen.getByRole("button", { name: /Resume training/ }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post).toHaveBeenCalledWith("/training-vm/start", { profile: "prod", run_name: "argus_202611", reason: "OOM at dpo",
      overrides: ["dpo.max_pairs=3000"], flavor: "n3-A100x2", resume: true });
  });

  it("will not start with an override that is not key=value, or resume a run with nothing kept", async () => {
    get.mockResolvedValue(STATUS);
    wrap(<TrainingVmPanel />);
    await screen.findByText("Runs to resume");
    fireEvent.change(screen.getByLabelText("reason"), { target: { value: "x" } });
    fireEvent.change(screen.getByLabelText("overrides"), { target: { value: "oops" } });
    expect(screen.getByRole("button", { name: /Start training/ })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("overrides"), { target: { value: "" } });
    fireEvent.click(screen.getByLabelText("resume"));
    expect(screen.getByRole("button", { name: /Resume training/ })).toBeDisabled();
  });

  it("asks before deleting a VM, and deletes only on confirmation", async () => {
    get.mockResolvedValue({ ...STATUS, vms: [{ id: 7, name: "argus-train-x", status: "ACTIVE", run_name: "x", profile: "prod", flavor: "n3-A100x1" }] });
    post.mockResolvedValue({ ok: true });
    wrap(<TrainingVmPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Delete VM/ }));
    expect(await screen.findByText("Delete argus-train-x?")).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Keep it" }));
    await waitFor(() => expect(screen.queryByText("Delete argus-train-x?")).not.toBeInTheDocument());
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Delete VM/ }));
    fireEvent.click(await screen.findByRole("button", { name: /Delete the VM/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/training-vm/7/stop"));
  });
});
