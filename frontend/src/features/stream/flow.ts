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

export const WIDTH = 1200;
const LANE_GAP = 30;
const PAD = 10;

export interface Layout {
  width: number; height: number; cy: number;
  producer: Point; scorer: Point; apiLeft: number; apiRight: number; apiTop: number; apiBottom: number;
  rules: Point; features: Point; model: Point; bypassY: number;
  laneStart: number; laneEnd: number; lanes: Record<string, number>; laneOrder: string[];
  bins: Record<Decision, Point>; decisions: Point; audit: Point; sns: Point;
}

/** Node positions for a stream with these shards (open ones first, then closed ones still draining). */
export function layout(shards: ShardStat[]): Layout {
  const order = [...shards].sort((a, b) => Number(b.open) - Number(a.open) || a.shard.localeCompare(b.shard)).map((s) => s.shard);
  const laneOrder = order.length ? order : ["shardId-000000000000"];
  const lanesHeight = (laneOrder.length - 1) * LANE_GAP;
  // the space each side of the centre line is what is drawn there: the lanes box with its title, or the decision bins
  // and the audit box above, the bypass label and the SNS box below; no fixed band left empty with one shard
  const above = Math.max(lanesHeight / 2 + 46, 92), below = Math.max(lanesHeight / 2 + 28, 110);
  const cy = PAD + above;
  const height = cy + below + PAD;
  const lanes: Record<string, number> = {};
  laneOrder.forEach((s, i) => { lanes[s] = cy - lanesHeight / 2 + i * LANE_GAP; });
  const apiTop = cy - 55, apiBottom = cy + 55;
  return {
    width: WIDTH, height, cy,
    producer: [70, cy], scorer: [470, cy],
    laneStart: 160, laneEnd: 380, lanes, laneOrder,
    apiLeft: 555, apiRight: 845, apiTop, apiBottom,
    rules: [612, cy], features: [700, cy], model: [788, cy], bypassY: apiBottom + 34,
    bins: { ALLOW: [930, cy - 70], REVIEW: [930, cy], BLOCK: [930, cy + 70] },
    decisions: [1040, cy], audit: [1145, cy - 50], sns: [1145, cy + 70],
  };
}

/** The decision sources that never reached the model: decided beside it (the fail-open rule and the holds). */
export const BYPASS = new Set(["FAIL_OPEN", "AUTH_ERROR", "INVALID_REQUEST"]);

/** The points a transaction passes, in order. Unknown shards (before the first state arrives) use the first lane. */
export function route(e: FlowEvent, l: Layout): Point[] {
  const laneY = (e.source_shard ? l.lanes[e.source_shard] : undefined) ?? l.lanes[l.laneOrder[0]];
  const pts: Point[] = [l.producer, [l.laneStart, laneY], [l.laneEnd, laneY], l.scorer];
  const bin = l.bins[e.decision] ?? l.bins.REVIEW;
  if (BYPASS.has(e.decision_source)) {
    pts.push([l.apiLeft - 20, l.bypassY], [l.apiRight + 20, l.bypassY]);
  } else if (e.decision_source === "HARD_RULE") {
    pts.push([l.apiLeft, l.cy], l.rules, [l.rules[0], l.apiTop + 8], [l.apiRight, l.apiTop + 8]);
  } else {
    pts.push([l.apiLeft, l.cy], l.rules, l.features, l.model, [l.apiRight, l.cy]);
  }
  pts.push(bin, l.decisions, l.audit);
  return pts;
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

/** How far along the path the decision is known (the token takes its decision colour from there on). */
export function decidedAt(pts: Point[], l: Layout): number {
  const seg = pts.slice(1).map((p, i) => Math.hypot(p[0] - pts[i][0], p[1] - pts[i][1]));
  const total = seg.reduce((a, b) => a + b, 0);
  let run = 0;
  for (let i = 0; i < seg.length; i++) {
    run += seg[i];
    if (pts[i + 1][0] >= l.apiRight) return total ? run / total : 1;
  }
  return 1;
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

/** When each new event starts moving: spread over the poll interval so a batch looks like the stream it is. */
export function schedule(ids: number[], now: number, intervalMs: number, max: number): { id: number; start: number }[] {
  const keep = ids.slice(-max);
  const step = keep.length ? Math.min(260, intervalMs / keep.length) : 0;
  return keep.map((id, i) => ({ id, start: now + i * step }));
}
