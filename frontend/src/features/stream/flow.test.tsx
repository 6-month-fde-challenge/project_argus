import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { alertPath, bypassPath, decidedAt, draining, type FlowEvent, layout, MIN_GAP_MS, pointAt, route, schedule, shardRates, shortSeq, shortShard, SNS } from "./flow";
import { PipelineFlow } from "./PipelineFlow";

const S = (shard: string, records = 0, open = true) => ({ shard, open, records, lag_ms: 0, sequence: "4960000000000000123456" });
const ev = (id: number, over: Partial<FlowEvent> = {}): FlowEvent =>
  ({ id, ts: 1, decision: "ALLOW", decision_source: "MODEL", source_shard: "shardId-000000000001", source_seq: "9", fraud_label: 0, ...over });

describe("pipeline flow geometry", () => {
  it("gives every shard its own lane, open shards first", () => {
    const l = layout([S("shardId-000000000002", 0, false), S("shardId-000000000000"), S("shardId-000000000001")]);
    expect(l.laneOrder).toEqual(["shardId-000000000000", "shardId-000000000001", "shardId-000000000002"]);
    const ys = l.laneOrder.map((s) => l.lanes[s]);
    expect(new Set(ys).size).toBe(3);
    expect(ys[1] - ys[0]).toBe(ys[2] - ys[1]);
    expect(layout([]).laneOrder).toHaveLength(1);              // before the first state: one lane
  });

  it("fits the drawing to what it shows: no empty band with one shard, room for every lane with many", () => {
    const one = layout([S("shardId-000000000000")]);
    expect(one.bins.ALLOW[1] - 20).toBeLessThanOrEqual(15);    // the top bin starts near the top edge
    expect(one.height - (one.sns[1] + SNS.h / 2)).toBeLessThanOrEqual(15);   // and the SNS box sits near the bottom
    const many = layout(Array.from({ length: 12 }, (_, i) => S(`shardId-${String(i).padStart(12, "0")}`)));
    const ys = Object.values(many.lanes);
    expect(Math.min(...ys) - 46).toBeGreaterThanOrEqual(0);    // the lanes box and its title stay inside
    expect(Math.max(...ys) + 28).toBeLessThanOrEqual(many.height);
  });

  it("routes a transaction through its own shard, then the API's steps, then its decision", () => {
    const l = layout([S("shardId-000000000000"), S("shardId-000000000001")]);
    const model = route(ev(1, { decision: "BLOCK" }), l);
    expect(model[1][1]).toBe(l.lanes["shardId-000000000001"]);
    expect(model).toContainEqual(l.rules);
    expect(model).toContainEqual(l.features);
    expect(model).toContainEqual(l.model);
    expect(model).toContainEqual(l.bins.BLOCK);
    expect(model.at(-1)).toEqual(l.audit);
    const rule = route(ev(2, { decision: "BLOCK", decision_source: "HARD_RULE" }), l);
    expect(rule).toContainEqual(l.rules);
    expect(rule).not.toContainEqual(l.model);                // a blocked device never reaches the model
    const open = route(ev(3, { decision: "REVIEW", decision_source: "FAIL_OPEN" }), l);
    expect(open.some(([, y]) => y === l.bypassY)).toBe(true);  // beside the API: the fail-open rule
    expect(open).not.toContainEqual(l.rules);
    const unknown = route(ev(4, { source_shard: null }), l);
    expect(unknown[1][1]).toBe(l.lanes[l.laneOrder[0]]);
  });

  it("draws every connector at right angles, so no line cuts across a box or another line", () => {
    const l = layout([S("shardId-000000000000"), S("shardId-000000000001")]);
    const straight = (pts: [number, number][]) => pts.slice(1).every((p, i) => p[0] === pts[i][0] || p[1] === pts[i][1]);
    const from = (r: [number, number][]) => r.slice(r.findIndex((p) => p === l.scorer) + 1);   // after the scorer
    for (const d of ["ALLOW", "REVIEW", "BLOCK"] as const) {
      for (const source of ["MODEL", "HARD_RULE", "FAIL_OPEN"]) {
        expect(straight(from(route(ev(1, { decision: d, decision_source: source }), l)))).toBe(true);
      }
    }
    expect(straight(bypassPath(l))).toBe(true);
    expect(straight(alertPath(l))).toBe(true);
    expect(bypassPath(l).at(-1)).toEqual(l.junction);         // the fail-open rule joins the API's answer at one point
    expect(Math.max(...bypassPath(l).map(([, y]) => y))).toBeLessThan(l.sns[1] - SNS.h / 2);  // and stays above SNS
  });

  it("moves at an even speed and knows where the decision is made", () => {
    const pts: [number, number][] = [[0, 0], [100, 0], [100, 100]];
    expect(pointAt(pts, 0)).toEqual([0, 0]);
    expect(pointAt(pts, 0.5)).toEqual([100, 0]);
    expect(pointAt(pts, 0.75)).toEqual([100, 50]);
    expect(pointAt(pts, 2)).toEqual([100, 100]);
    const l = layout([S("shardId-000000000000")]);
    const r = route(ev(1), l);
    const at = decidedAt(r, l);
    expect(at).toBeGreaterThan(0.4);
    expect(at).toBeLessThan(1);
    expect(pointAt(r, at)[0]).toBeGreaterThanOrEqual(l.apiRight);
  });

  it("measures records per second per shard and survives a restarted scorer", () => {
    const a = { at: 0, shards: [S("s0", 10), S("s1", 0)] };
    const b = { at: 2000, shards: [S("s0", 30), S("s1", 4)] };
    expect(shardRates(a, b)).toEqual({ s0: 10, s1: 2 });
    expect(shardRates(b, { at: 3000, shards: [S("s0", 1)] })).toEqual({ s0: 0 });   // counters reset: no negative rate
    expect(shardRates(null, b)).toEqual({ s0: 0, s1: 0 });
  });

  it("spreads a batch over the poll interval and keeps at most the newest", () => {
    expect(schedule([1, 2, 3, 4], 100, 1000, 3)).toEqual([{ id: 2, start: 100 }, { id: 3, start: 360 }, { id: 4, start: 620 }]);
    expect(schedule([], 0, 1000, 3)).toEqual([]);
    // a batch of 32 in one poll: still separate dots, never a solid chain
    const many = schedule(Array.from({ length: 32 }, (_, i) => i), 0, 1000, 8);
    expect(many).toHaveLength(8);
    expect(many[1].start - many[0].start).toBeGreaterThanOrEqual(MIN_GAP_MS);
    expect(draining(false, 13326)).toBe(true);                 // stopped, backlog still being scored
    expect(draining(true, 13326)).toBe(false);
    expect(draining(false, 200)).toBe(false);
    expect(shortShard("shardId-000000000003")).toBe("shard 3");
    expect(shortShard("shardId-000000000000")).toBe("shard 0");
    expect(shortSeq("4960000000000000123456")).toBe("…123456");
  });
});

describe("PipelineFlow", () => {
  const base = {
    stream: "connected", consumed: 42, lagMs: 120, producer: { running: true, rate: 5, sent: 50, source: "SyntheticSource", error: null },
    scoring: { status: "ok", breaker_open: false, model_version: "argus-xgb-r1", active_run: "r1", shadow_run: null, scorer_kind: "xgboost", feature_store: "ok" },
    kinesis: { where: "emulator" as const, region: "ap-south-1", batch: 32,
      transactions: { stream: "argus-transactions", mode: "PROVISIONED", open_shards: 2, shards: [S("shardId-000000000000", 20), S("shardId-000000000001", 22)] },
      decisions: { stream: "argus-decisions", written: 42, throttled: 0 } },
    counts: { ALLOW: 30, REVIEW: 8, BLOCK: 4 }, selected: null, onSelect: () => {},
  };

  it("draws one lane per shard, the API steps and the decision counts", () => {
    render(<PipelineFlow {...base} events={[]} />);
    const svg = screen.getByRole("img");
    expect(svg.querySelectorAll("[data-shard]")).toHaveLength(2);
    expect(screen.getByText("blocked devices")).toBeInTheDocument();
    expect(screen.getByText("XGBoost")).toBeInTheDocument();
    expect(screen.getByText("42 written")).toBeInTheDocument();
    for (const n of ["30", "8", "4"]) expect(screen.getAllByText(n).length).toBeGreaterThan(0);
    expect(screen.getByText(/2 shards · Floci/)).toBeInTheDocument();
  });

  it("animates only transactions that arrive after the page opened, and a click selects one", () => {
    const onSelect = vi.fn();
    const { container, rerender } = render(<PipelineFlow {...base} onSelect={onSelect} events={[ev(1), ev(2)]} />);
    expect(container.querySelectorAll("[data-token]")).toHaveLength(0);      // the backlog is history
    rerender(<PipelineFlow {...base} onSelect={onSelect} events={[ev(1), ev(2), ev(3, { decision: "BLOCK", fraud_label: 1 })]} />);
    const token = container.querySelector("[data-token='3']");
    expect(token).not.toBeNull();
    fireEvent.click(token!);
    expect(onSelect).toHaveBeenCalledWith(3);
  });

  it("does not move anything when the user asked for reduced motion", () => {
    const mm = window.matchMedia;
    window.matchMedia = ((q: string) => ({ matches: q.includes("reduce"), addEventListener: () => {}, removeEventListener: () => {} })) as never;
    const { container, rerender } = render(<PipelineFlow {...base} events={[ev(1)]} />);
    rerender(<PipelineFlow {...base} events={[ev(1), ev(2)]} />);
    expect(container.querySelectorAll("[data-token]")).toHaveLength(0);
    expect(screen.getByText(/motion reduced/)).toBeInTheDocument();
    window.matchMedia = mm;
  });

  it("flows while traffic runs, says why dots still move after a stop, and how to start when idle", () => {
    const { container, rerender } = render(<PipelineFlow {...base} events={[]} />);
    expect(container.querySelectorAll("[data-flowing]").length).toBeGreaterThan(0);
    const off = { ...base.producer, running: false };
    rerender(<PipelineFlow {...base} producer={off} lagMs={13326} events={[]} />);
    expect(container.querySelectorAll("[data-flowing]")).toHaveLength(0);
    expect(screen.getByTestId("flow-draining")).toHaveTextContent("13,326 ms behind");
    rerender(<PipelineFlow {...base} producer={off} lagMs={0} events={[]} />);
    expect(screen.getByTestId("flow-idle")).toBeInTheDocument();
    expect(screen.queryByTestId("flow-draining")).toBeNull();
  });

  it("lights the fail-open path while the breaker is open", () => {
    render(<PipelineFlow {...base} scoring={{ ...base.scoring, breaker_open: true }} events={[]} />);
    expect(screen.getByText("breaker open: fail-open")).toBeInTheDocument();
  });
});
