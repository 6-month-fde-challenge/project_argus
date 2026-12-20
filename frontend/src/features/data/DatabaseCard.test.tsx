import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.fn();
const post = vi.fn();
vi.mock("@/shared/api/client", () => ({ api: { get: (...a: unknown[]) => get(...a), post: (...a: unknown[]) => post(...a) }, showError: vi.fn() }));
vi.mock("sonner", () => ({ toast: { success: vi.fn() } }));

import { DatabaseCard, type DbReport } from "./DatabaseCard";

const report = (target: "aws" | "floci", over: Partial<DbReport> = {}): DbReport => ({
  ok: true, loaded: true, target, dataset_id: "argus-test", version: "1.0.0", database: "argus_data", received_at: "2026-12-20T10:00:00Z",
  tables: [{ table: "customers", expected: 2500, rows: 2500 }, { table: "labels", expected: 110000, rows: 110000 }],
  checks: [{ check_name: "money_mismatch", violations: 0 }, { check_name: "dpo_pair_outside_train", violations: 0 }],
  balance: [{ split: "train", rows: 72000, fraud: 438, fraud_pct: 0.608 }],
  runs: [{ run_id: 2, version: "1.0.0", source: "s3://b/dataset/1.0.0/data/", mode: "reload", started_at: "2026-12-20T09:58:00Z",
    finished_at: "2026-12-20T09:59:00Z", rows_loaded: 112500, status: "ok", message: null }],
  ...over,
});

function Where() { const l = useLocation(); return <div data-testid="where">{l.pathname + l.search}</div>; }
const wrap = (ui: ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/data"]}>
      <Routes><Route path="/data" element={ui} /><Route path="/operations" element={<Where />} /></Routes>
    </MemoryRouter>
  </QueryClientProvider>);

describe("Database card", () => {
  beforeEach(() => { get.mockReset(); post.mockReset(); });

  it("AWS console: shows the live report and re-ingests only with a reason", async () => {
    get.mockResolvedValue({ mode: "aws", can_ingest: true, reports: [report("aws")] });
    post.mockResolvedValue({ started: true });
    wrap(<DatabaseCard />);
    expect(await screen.findByText("matches the dataset")).toBeInTheDocument();
    expect(screen.getByText("money mismatch")).toBeInTheDocument();
    expect(screen.getByText(/#2 reload v1.0.0/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Re-ingest/ }));
    const go = screen.getAllByRole("button", { name: "Re-ingest" }).at(-1)!;
    expect(go).toBeDisabled();
    fireEvent.change(screen.getByLabelText("reason"), { target: { value: "new dataset version" } });
    fireEvent.click(go);
    await waitFor(() => expect(post).toHaveBeenCalledWith("/data/database/ingest", { force: true, reason: "new dataset version" }));
  });

  it("flags a table that does not match and a failed check", async () => {
    get.mockResolvedValue({ mode: "aws", can_ingest: true, reports: [report("aws", {
      ok: false, tables: [{ table: "labels", expected: 110000, rows: 109000 }], checks: [{ check_name: "money_mismatch", violations: 3 }] })] });
    wrap(<DatabaseCard />);
    expect(await screen.findByText("does not match")).toBeInTheDocument();
    expect(screen.getByText(/1,09,000 \/ 1,10,000/)).toBeInTheDocument();
    expect(screen.getByText("money mismatch: 3")).toBeInTheDocument();
  });

  it("a PC: the last reports of AWS and the local AWS stack, and the ingest runs as an Operations action", async () => {
    get.mockResolvedValue({ mode: "local", can_ingest: false, reports: [report("aws"), report("floci", { loaded: false, tables: [] })] });
    wrap(<DatabaseCard />);
    expect(await screen.findByTestId("report-aws")).toBeInTheDocument();
    expect(screen.getByTestId("report-floci")).toHaveTextContent("not loaded yet");
    expect(screen.queryByRole("button", { name: /Re-ingest/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Ingest into the local AWS stack"));
    expect(await screen.findByTestId("where")).toHaveTextContent("/operations?run=aws_local_dataset");
  });
});
