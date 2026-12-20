/** The Live stream pipeline as a picture: where every node sits, the path a transaction takes through it, and the
 * numbers drawn on it. Pure functions (unit-tested); PipelineFlow.tsx draws and animates them.
 *
 * The path is ARGUS's own (CRD 10.4, LLD 6): producer -> Kinesis `transactions` (one lane per shard) -> stream
 * scorer -> Fraud Model API (hard rules -> Redis features -> scorer model; the fail-open rule when the API cannot
 * answer, FR-API-01) -> decision (ALLOW / REVIEW / BLOCK) -> action -> Kinesis `decisions` -> Firehose -> S3 audit
 * (NFR-11); a BLOCK also goes to SNS. */

export type Decision = "ALLOW" | "REVIEW" | "BLOCK";

export interface ShardStat { shard: string; open: boolean; records: number; lag_ms: number | null; sequence: string | null; parent?: string | null }
export interface KinesisState {
  where?: "aws" | "emulator"; region?: string | null; batch?: number;
  transactions: { stream: string; mode?: string; open_shards?: number | null; retention_h?: number | null; shards: ShardStat[] };
  decisions: { stream: string; mode?: string; open_shards?: number | null; written: number; throttled: number };
}
export interface FlowEvent {
  id: number; ts: number; scored_ts?: number | null; decision: Decision; decision_source: string;
  source_shard?: string | null; source_seq?: string | null; fraud_label: number | null;
}

export type Point = [number, number];

export const WIDTH = 1260;
const LANE_GAP = 30;
const PAD = 10;
/** Sizes the drawing and the routes share (PipelineFlow.tsx draws the boxes from them). */
export const BIN = { w: 84, h: 40, gap: 62 };
export const DEC = { w: 100, h: 78 };
export const SNS = { w: 100, h: 48 };
export const SCORER = { w: 136, h: 96 };

export interface Layout {
  width: number; height: number; cy: number;
  producer: Point; scorer: Point; apiLeft: number; apiRight: number; apiTop: number; apiBottom: number;
  rules: Point; features: Point; model: Point; bypassY: number;
  laneStart: number; laneEnd: number; lanes: Record<string, number>; laneOrder: string[];
  /** where the API's answer and the fail-open rule meet, and the two vertical buses either side of the decisions */
  junction: Point; fanX: number; mergeX: number;
  bins: Record<Decision, Point>; decisions: Point; audit: Point; sns: Point;
}

/** Node positions for a stream with these shards (open ones first, then closed ones still draining). Every connector
 * runs horizontally or vertically, so no line crosses a box or another line. */
export function layout(shards: ShardStat[]): Layout {
  const order = [...shards].sort((a, b) => Number(b.open) - Number(a.open) || a.shard.localeCompare(b.shard)).map((s) => s.shard);
  const laneOrder = order.length ? order : ["shardId-000000000000"];
  const lanesHeight = (laneOrder.length - 1) * LANE_GAP;
  // the space each side of the centre line is what is drawn there: the lanes box with its title or the top decision
  // above; the lanes, the fail-open rule with its label and the SNS box below
  const above = Math.max(lanesHeight / 2 + 46, BIN.gap + BIN.h / 2 + 4);
  const below = Math.max(lanesHeight / 2 + 28, 112 + SNS.h / 2 + 2);
  const cy = PAD + above;
  const height = cy + below + PAD;
  const lanes: Record<string, number> = {};
  laneOrder.forEach((s, i) => { lanes[s] = cy - lanesHeight / 2 + i * LANE_GAP; });
  const apiTop = cy - 55, apiBottom = cy + 55;
  return {
    width: WIDTH, height, cy,
    producer: [70, cy], scorer: [480, cy],
    laneStart: 160, laneEnd: 380, lanes, laneOrder,
    apiLeft: 575, apiRight: 855, apiTop, apiBottom,
    rules: [632, cy], features: [715, cy], model: [798, cy], bypassY: apiBottom + 30,
    junction: [880, cy], fanX: 900, mergeX: 1020,
    bins: { ALLOW: [960, cy - BIN.gap], REVIEW: [960, cy], BLOCK: [960, cy + BIN.gap] },
    decisions: [1088, cy], audit: [1206, cy], sns: [1088, cy + 112],
  };
}

/** The decision sources that never reached the model: decided beside it (the fail-open rule and the holds). */
export const BYPASS = new Set(["FAIL_OPEN", "AUTH_ERROR", "INVALID_REQUEST"]);

/** The connector from the junction to a decision, and on from it to the decisions stream (right angles only). */
export function fanOut(d: Decision, l: Layout): Point[] {
  const [bx, by] = l.bins[d];
  return [l.junction, [l.fanX, l.cy], [l.fanX, by], [bx - BIN.w / 2, by], l.bins[d]];
}
export function mergeIn(d: Decision, l: Layout): Point[] {
  const [bx, by] = l.bins[d];
  return [l.bins[d], [bx + BIN.w / 2, by], [l.mergeX, by], [l.mergeX, l.cy], [l.decisions[0] - DEC.w / 2, l.cy], l.decisions];
}
/** The fail-open rule: out of the scorer's bottom, under the API, up into the junction. */
export function bypassPath(l: Layout): Point[] {
  return [[l.scorer[0], l.cy + SCORER.h / 2], [l.scorer[0], l.bypassY], [l.junction[0], l.bypassY], l.junction];
}
/** A blocked device: the hard rule decides, over the top of the features and the model. */
export function hardRulePath(l: Layout): Point[] {
  return [l.rules, [l.rules[0], l.apiTop + 10], [l.apiRight - 10, l.apiTop + 10], [l.apiRight - 10, l.cy], l.junction];
}
/** A BLOCK's alert: down from the BLOCK box, along to SNS. */
export function alertPath(l: Layout): Point[] {
  const [bx, by] = l.bins.BLOCK;
  return [[bx, by + BIN.h / 2], [bx, l.sns[1]], [l.sns[0] - SNS.w / 2, l.sns[1]]];
}

/** The points a transaction passes, in order. Unknown shards (before the first state arrives) use the first lane. */
export function route(e: FlowEvent, l: Layout): Point[] {
  const laneY = (e.source_shard ? l.lanes[e.source_shard] : undefined) ?? l.lanes[l.laneOrder[0]];
  const pts: Point[] = [l.producer, [l.laneStart, laneY], [l.laneEnd, laneY], l.scorer];
  const d: Decision = l.bins[e.decision] ? e.decision : "REVIEW";
  if (BYPASS.has(e.decision_source)) {
    pts.push(...bypassPath(l));
  } else if (e.decision_source === "HARD_RULE") {
    pts.push([l.apiLeft, l.cy], ...hardRulePath(l));
  } else {
    pts.push([l.apiLeft, l.cy], l.rules, l.features, l.model, [l.apiRight, l.cy], l.junction);
  }
  pts.push(...fanOut(d, l).slice(1), ...mergeIn(d, l).slice(1), [l.decisions[0] + DEC.w / 2, l.cy], l.audit);
  return pts;
}

/** How far along the path (0..1) the first point equal to `at` is: where a token reaches a box. */
export function progressTo(pts: Point[], at: Point): number {
  const seg = pts.slice(1).map((p, i) => Math.hypot(p[0] - pts[i][0], p[1] - pts[i][1]));
  const total = seg.reduce((a, b) => a + b, 0);
  let run = 0;
  for (let i = 0; i < seg.length; i++) {
    run += seg[i];
    if (pts[i + 1][0] === at[0] && pts[i + 1][1] === at[1]) return total ? run / total : 1;
  }
  return 1;
}

/** Where along the path a token is at progress t (0..1), by distance (even speed on every segment). */
export function pointAt(pts: Point[], t: number): Point {
  if (pts.length === 1 || t <= 0) return pts[0];
  const seg = pts.slice(1).map((p, i) => Math.hypot(p[0] - pts[i][0], p[1] - pts[i][1]));
  const total = seg.reduce((a, b) => a + b, 0);
  let left = Math.min(1, t) * total;
  for (let i = 0; i < seg.length; i++) {
    if (left <= seg[i] || i === seg.length - 1) {
      const f = seg[i] ? Math.min(1, left / seg[i]) : 1;
      return [pts[i][0] + (pts[i + 1][0] - pts[i][0]) * f, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * f];
    }
    left -= seg[i];
  }
  return pts[pts.length - 1];
}

/** How far along the path the decision is known (the token takes its decision colour from there on): the junction
 * where the API's answer and the fail-open rule meet. */
export function decidedAt(pts: Point[], l: Layout): number {
  return progressTo(pts, l.junction);
}

export const shortShard = (s: string) => `shard ${s.replace(/^shardId-0*/, "") || "0"}`;
export const shortSeq = (s: string | null | undefined) => (s ? `…${s.slice(-6)}` : "–");

/** Records per second per shard between two snapshots of the reader's counters (a restarted scorer resets them). */
export function shardRates(prev: { at: number; shards: ShardStat[] } | null, cur: { at: number; shards: ShardStat[] }): Record<string, number> {
  const out: Record<string, number> = {};
  const dt = prev ? (cur.at - prev.at) / 1000 : 0;
  for (const s of cur.shards) {
    const before = prev?.shards.find((p) => p.shard === s.shard)?.records;
    out[s.shard] = dt > 0 && before != null && s.records >= before ? (s.records - before) / dt : 0;
  }
  return out;
}

/** When each new event starts moving: spread over the poll interval so a batch looks like the stream it is, at
 * least MIN_GAP_MS apart so the dots stay separate transactions (at a high rate the newest `max` are drawn, the
 * rest are counted). */
export const MIN_GAP_MS = 120;
export function schedule(ids: number[], now: number, intervalMs: number, max: number): { id: number; start: number }[] {
  const keep = ids.slice(-max);
  const step = keep.length ? Math.max(MIN_GAP_MS, Math.min(260, intervalMs / keep.length)) : 0;
  return keep.map((id, i) => ({ id, start: now + i * step }));
}

/** The producer is off but the scorer is still behind: the transactions already in Kinesis are being worked off. */
export function draining(producerRunning: boolean | undefined, lagMs: number | null): boolean {
  return !producerRunning && (lagMs ?? 0) > 1000;
}
