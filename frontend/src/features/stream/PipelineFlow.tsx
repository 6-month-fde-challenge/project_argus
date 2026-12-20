/** The Live stream page's picture of the pipeline (backlog: animated transaction flow), drawn from the stream
 * service's own state and its decided transactions: each transaction moves producer -> its Kinesis shard -> the
 * stream scorer -> the Fraud Model API (hard rules -> Redis features -> scorer; or the fail-open rule) -> its
 * decision -> the decisions stream -> the S3 audit, in the colour of its decision. Every node shows its live numbers
 * and says what it is and where it runs (hover). With "reduce motion" set, nothing moves: the numbers still update. */
import { useEffect, useMemo, useRef, useState } from "react";
import { fmt } from "@/shared/lib/utils";
import {
  alertPath, BIN, bypassPath, BYPASS, DEC, type Decision, decidedAt, fanOut, type FlowEvent, hardRulePath, type KinesisState,
  draining, layout, type Layout, mergeIn, type Point, pointAt, progressTo, route, schedule, SCORER, shardRates, type ShardStat, SNS,
  shortSeq, shortShard,
} from "./flow";

export const DECISION_COLOR: Record<Decision, string> = { ALLOW: "#34d399", REVIEW: "#fbbf24", BLOCK: "#fb7185" };
const PENDING = "#94a3b8";
const TRAVEL_MS = 4200;
const TRAIL = [0.008, 0.016, 0.026, 0.038];   // the fading tail behind a moving transaction
const FLASH = 0.05;                            // how long (path fraction) a box glows after a transaction reaches it
const MAX_TOKENS = 40;
const PER_POLL = 8;                            // the most transactions drawn per poll (the rest are counted)

export interface FlowScoring {
  status: string; breaker_open: boolean; model_version: string | null; active_run: string | null;
  shadow_run: string | null; scorer_kind?: string | null; feature_store?: string | null;
}
export interface FlowProps {
  stream: string; consumed: number; lagMs: number | null; kinesis: KinesisState | null | undefined;
  scoring: FlowScoring | null | undefined;
  producer: { running: boolean; rate: number; sent: number; source: string; error: string | null } | undefined;
  events: FlowEvent[];                     // newest decided transactions (any order); new ids start moving
  counts: Record<Decision, number> | null; // decisions in the page's time window
  selected: number | null; onSelect: (id: number | null) => void;
  pollMs?: number;
}

interface Token { id: number; start: number; pts: Point[]; decidedT: number; binT: number; decision: Decision; fraud: boolean; source: string }

export function useReducedMotion(): boolean {
  const query = typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  const [reduced, setReduced] = useState(query?.matches ?? false);
  useEffect(() => {
    if (!query) return;
    const on = () => setReduced(query.matches);
    query.addEventListener?.("change", on);
    return () => query.removeEventListener?.("change", on);
  }, [query]);
  return reduced;
}

function Box({ x, y, w, h, title, lines, tone, tip, dim, glow }: {
  x: number; y: number; w: number; h: number; title: string; lines: (string | null | undefined)[]; tone: "ok" | "bad" | "warn" | "idle";
  tip: string; dim?: boolean; glow?: string | null;
}) {
  const ring = { ok: "#34d399", bad: "#fb7185", warn: "#fbbf24", idle: "#475569" }[tone];
  return (
    <g opacity={dim ? 0.55 : 1} data-node={title}>
      <title>{tip}</title>
      {glow && <rect x={x - w / 2 - 3} y={y - h / 2 - 3} width={w + 6} height={h + 6} rx={14} fill="none" stroke={glow} strokeWidth={3} opacity={0.55} filter="url(#argus-glow)" />}
      <rect x={x - w / 2} y={y - h / 2} width={w} height={h} rx={12} fill="#0c1222" stroke={ring} strokeOpacity={0.55} strokeWidth={1.4} />
      <circle cx={x - w / 2 + 12} cy={y - h / 2 + 14} r={3.5} fill={ring}>
        {tone === "ok" && <animate attributeName="opacity" values="1;0.35;1" dur="2s" repeatCount="indefinite" />}
      </circle>
      <text x={x - w / 2 + 22} y={y - h / 2 + 18} fontSize={12} fontWeight={600} fill="#e6ebf5">{title}</text>
      {lines.filter(Boolean).map((t, i) => (
        <text key={i} x={x - w / 2 + 12} y={y - h / 2 + 36 + i * 14} fontSize={10.5} fill="#8a96ad">{t}</text>
      ))}
    </g>
  );
}

/** A connector with rounded corners (every segment is horizontal or vertical). */
export function rounded(pts: Point[], r = 8): string {
  if (pts.length < 2) return "";
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length - 1; i++) {
    const [px, py] = pts[i - 1], [x, y] = pts[i], [nx, ny] = pts[i + 1];
    const a = Math.min(r, Math.hypot(x - px, y - py) / 2), b = Math.min(r, Math.hypot(nx - x, ny - y) / 2);
    const ux = Math.sign(x - px), uy = Math.sign(y - py), vx = Math.sign(nx - x), vy = Math.sign(ny - y);
    d += ` L${x - ux * a},${y - uy * a} Q${x},${y} ${x + vx * b},${y + vy * b}`;
  }
  const last = pts[pts.length - 1];
  return `${d} L${last[0]},${last[1]}`;
}

/** A pipe: the base line, and while traffic flows, dashes moving along it in the direction of travel. */
function Path({ pts, dashed, color = "#334155", width = 1.4, flowing, flowColor = "#22d3ee" }: {
  pts: Point[]; dashed?: boolean; color?: string; width?: number; flowing?: boolean; flowColor?: string;
}) {
  const d = rounded(pts);
  return (
    <g>
      <path d={d} fill="none" stroke={color} strokeWidth={width} strokeDasharray={dashed ? "5 5" : undefined} strokeLinejoin="round" />
      {flowing && <path d={d} fill="none" stroke={flowColor} strokeOpacity={0.55} strokeWidth={width + 0.4} strokeDasharray="3 11"
        strokeLinecap="round" className="argus-flowing" data-flowing="" />}
    </g>
  );
}

export function PipelineFlow(p: FlowProps) {
  const reduced = useReducedMotion();
  const shards: ShardStat[] = p.kinesis?.transactions.shards ?? [];
  const l: Layout = useMemo(() => layout(shards), [shards.map((s) => `${s.shard}:${s.open}`).join("|")]); // eslint-disable-line react-hooks/exhaustive-deps

  // records per second per shard, from successive snapshots of the scorer's counters
  const snap = useRef<{ at: number; shards: ShardStat[] } | null>(null);
  const [rates, setRates] = useState<Record<string, number>>({});
  useEffect(() => {
    if (!shards.length) return;
    const cur = { at: Date.now(), shards };
    setRates(shardRates(snap.current, cur));
    snap.current = cur;
  }, [p.kinesis]); // eslint-disable-line react-hooks/exhaustive-deps

  // tokens: one per newly decided transaction, started over the poll interval
  const seen = useRef<Set<number> | null>(null);
  const [tokens, setTokens] = useState<Token[]>([]);
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    const ids = p.events.map((e) => e.id);
    if (seen.current === null) {            // the page just opened: the backlog is history, not traffic
      seen.current = new Set(ids);
      return;
    }
    const fresh = p.events.filter((e) => !seen.current!.has(e.id)).sort((a, b) => a.id - b.id);
    fresh.forEach((e) => seen.current!.add(e.id));
    if (!fresh.length || reduced) return;
    const t0 = performance.now();
    const byId = new Map(fresh.map((e) => [e.id, e]));
    const next = schedule(fresh.map((e) => e.id), t0, p.pollMs ?? 2000, PER_POLL).map(({ id, start }) => {
      const e = byId.get(id)!;
      const pts = route(e, l);
      const decision: Decision = l.bins[e.decision] ? e.decision : "REVIEW";
      return { id, start, pts, decidedT: decidedAt(pts, l), binT: progressTo(pts, l.bins[decision]), decision,
        fraud: e.fraud_label === 1, source: e.decision_source };
    });
    setTokens((old) => [...old.filter((t) => t0 - t.start < TRAVEL_MS), ...next].slice(-MAX_TOKENS));
    setNow(t0);                             // the first one shows at once, not a frame later
  }, [p.events, l, reduced, p.pollMs]);
  useEffect(() => {
    if (reduced || !tokens.length) return;
    let raf = 0, last = 0;
    const tick = (t: number) => {
      if (t - last > 33) { setNow(t); last = t; }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [reduced, tokens.length]);
  useEffect(() => {                         // forget tokens that arrived
    if (tokens.length && tokens.every((t) => now - t.start > TRAVEL_MS)) setTokens([]);
  }, [now, tokens]);

  const k = p.kinesis, sc = p.scoring, pr = p.producer;
  const aws = k?.where === "aws";
  const connected = p.stream === "connected";
  const apiOk = !!sc && sc.status !== "down" && !String(sc.status).startsWith("unreachable") && !sc.breaker_open;
  const scorer = sc?.scorer_kind === "llm" ? "LLM scorer (FP8 student)" : sc?.scorer_kind === "xgboost" ? "XGBoost scorer (HYBRID)" : "no live model";
  const sel = p.selected != null ? p.events.find((e) => e.id === p.selected) : undefined;
  const live = tokens.filter((t) => now >= t.start && now - t.start <= TRAVEL_MS);
  const prog = (t: Token) => (now - t.start) / TRAVEL_MS;
  // the pipes flow while traffic runs (or transactions are still in flight); nothing moves with reduced motion
  const flowing = !reduced && (!!pr?.running || live.length > 0);
  // a decision box glows as a transaction reaches it; SNS as a BLOCK's alert arrives
  const flash = (d: Decision) => live.some((t) => t.decision === d && prog(t) >= t.binT && prog(t) < t.binT + FLASH);
  const alerting = live.some((t) => t.decision === "BLOCK" && prog(t) >= t.binT + 0.12 && prog(t) < t.binT + 0.12 + FLASH * 2);
  const idle = connected && !pr?.running && live.length === 0 && !draining(pr?.running, p.lagMs);
  const drain = connected && draining(pr?.running, p.lagMs);
  const bypassOn = !!sc?.breaker_open;

  return (
    <div className="w-full overflow-x-auto" data-testid="pipeline-flow">
      <svg viewBox={`0 0 ${l.width} ${l.height}`} className="min-w-[900px]" role="img"
        aria-label="ARGUS live pipeline: producer, Kinesis transactions stream, stream scorer, Fraud Model API, decisions, decisions stream, audit">
        <defs>
          <filter id="argus-glow" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="3" /></filter>
          <style>{`@keyframes argus-dash { to { stroke-dashoffset: -28; } } .argus-flowing { animation: argus-dash 0.9s linear infinite; }
            @keyframes argus-ping { from { r: 4; opacity: .8; } to { r: 22; opacity: 0; } } .argus-ping { animation: argus-ping 1.6s ease-out infinite; }`}</style>
        </defs>

        {/* pipes: right angles, rounded corners; dashes flow along them while traffic runs */}
        <Path pts={[[l.producer[0] + 62, l.cy], [l.laneStart - 18, l.cy]]} flowing={flowing} />
        {l.laneOrder.map((s) => <Path key={`in-${s}`} pts={[[l.laneStart - 18, l.cy], [l.laneStart - 18 + 8, l.lanes[s]], [l.laneStart, l.lanes[s]]]} />)}
        {l.laneOrder.map((s) => <Path key={`out-${s}`} pts={[[l.laneEnd, l.lanes[s]], [l.laneEnd + 18, l.lanes[s]], [l.laneEnd + 18, l.cy], [l.scorer[0] - SCORER.w / 2, l.cy]]} flowing={flowing} />)}
        <Path pts={[[l.scorer[0] + SCORER.w / 2, l.cy], [l.apiLeft, l.cy]]} flowing={flowing} />
        <Path pts={[[l.apiRight, l.cy], l.junction]} flowing={flowing} flowColor="#a78bfa" />
        <Path pts={bypassPath(l)} dashed color={bypassOn ? "#a78bfa" : "#3b4660"} width={bypassOn ? 2.2 : 1.2} flowing={flowing && bypassOn} flowColor="#a78bfa" />
        <circle cx={l.junction[0]} cy={l.junction[1]} r={3.5} fill="#64748b" />
        {(Object.keys(l.bins) as Decision[]).map((d) => (
          <g key={d}>
            <Path pts={fanOut(d, l).slice(0, -1)} flowing={flowing} flowColor={DECISION_COLOR[d]} />
            <Path pts={mergeIn(d, l).slice(1, -1)} flowing={flowing} flowColor={DECISION_COLOR[d]} />
          </g>
        ))}
        <Path pts={[[l.decisions[0] + DEC.w / 2, l.cy], [l.audit[0] - 46, l.cy]]} flowing={flowing} />
        <Path pts={alertPath(l)} dashed color="#fb7185" flowing={flowing && !!p.counts?.BLOCK} flowColor="#fb7185" />

        {/* producer */}
        <Box x={l.producer[0]} y={l.cy} w={124} h={86} title="Producer" tone={pr?.error ? "bad" : pr?.running ? "ok" : "idle"}
          lines={[pr ? (pr.running ? `${pr.rate} tx/s` : "off") : "–", pr ? `${fmt.int(pr.sent)} sent` : null, pr?.source ? `${pr.source.replace(/Source$/, "")}` : null]}
          tip={`The payment traffic: synthetic payments, the labelled holdout replayed, or fraud-ring attack waves. Every transaction is stamped now and carries its ground truth (never sent to the API). ${aws ? "On AWS: inside the stream service (ECS)." : "Locally: inside the stream container."}`} />

        {/* Kinesis transactions: one lane per shard */}
        <g data-node="kinesis-transactions">
          <title>{`Amazon Kinesis Data Streams, stream ${k?.transactions.stream ?? "transactions"}: the payment events, partitioned by customer into shards (each shard 1,000 records/s in). ${k?.transactions.mode === "ON_DEMAND" ? "ON_DEMAND: AWS adds capacity with the traffic (festive peak)." : "PROVISIONED: a fixed number of shards (Terraform kinesis_shards)."} ${aws ? `AWS ${k?.region ?? ""}.` : "Locally: Floci, the AWS emulator."}`}</title>
          <rect x={l.laneStart - 18} y={Math.min(...Object.values(l.lanes)) - 34} width={l.laneEnd - l.laneStart + 36}
            height={Math.max(...Object.values(l.lanes)) - Math.min(...Object.values(l.lanes)) + 60} rx={14} fill="#22d3ee" fillOpacity={0.04} stroke="#22d3ee" strokeOpacity={0.35} />
          <text x={l.laneStart - 8} y={Math.min(...Object.values(l.lanes)) - 18} fontSize={12} fontWeight={600} fill="#e6ebf5">
            Kinesis · {k?.transactions.stream?.replace(/^.*-(?=transactions$)/, "") ?? "transactions"}
          </text>
          <text x={l.laneEnd + 16} y={Math.min(...Object.values(l.lanes)) - 18} fontSize={10} fill="#8a96ad" textAnchor="end">
            {k ? `${k.transactions.mode === "ON_DEMAND" ? "on-demand" : `${k.transactions.open_shards ?? shards.filter((s) => s.open).length} shard${(k.transactions.open_shards ?? 1) === 1 ? "" : "s"}`} · ${aws ? k.region ?? "AWS" : "Floci"}` : "waiting for the scorer"}
          </text>
          {l.laneOrder.map((s) => {
            const st = shards.find((x) => x.shard === s);
            const y = l.lanes[s];
            return (
              <g key={s} data-shard={s}>
                <line x1={l.laneStart} x2={l.laneEnd} y1={y} y2={y} stroke="#22d3ee" strokeOpacity={st && !st.open ? 0.25 : 0.6}
                  strokeWidth={10} strokeLinecap="round" strokeDasharray={st && !st.open ? "4 6" : undefined} />
                <text x={l.laneStart + 4} y={y + 3.5} fontSize={9} fill="#060a14" fontWeight={600}>{shortShard(s)}</text>
                <text x={l.laneEnd - 4} y={y + 3.5} fontSize={9} fill="#060a14" textAnchor="end">
                  {st ? (st.open ? `${(rates[s] ?? 0).toFixed(1)}/s · ${fmt.int(st.records)}` : "closed: resharded") : ""}
                </text>
                {st && <text x={(l.laneStart + l.laneEnd) / 2} y={y + 16} fontSize={8.5} fill="#8a96ad" textAnchor="middle">
                  seq {shortSeq(st.sequence)}{st.lag_ms != null ? ` · ${fmt.int(st.lag_ms)} ms behind` : ""}</text>}
              </g>
            );
          })}
        </g>

        {/* stream scorer */}
        <Box x={l.scorer[0]} y={l.cy} w={SCORER.w} h={SCORER.h} title="Stream scorer" tone={connected ? "ok" : p.stream === "connecting" ? "warn" : "bad"}
          lines={[connected ? `${fmt.int(p.consumed)} scored` : p.stream, `lag ${p.lagMs == null ? "–" : `${fmt.int(p.lagMs)} ms`}`,
            k?.batch ? `batches of ${k.batch}` : null, aws ? "ECS Fargate" : "Docker container"]}
          tip="Reads every shard (GetRecords), calls the Fraud Model API for each transaction (in parallel, in batches), publishes each decision and only then moves its checkpoint: nothing is lost, nothing decided twice." />

        {/* Fraud Model API with its steps */}
        <g data-node="Fraud Model API">
          <title>{`The Fraud Model API on the GPU host (${aws ? "EC2 g6, ap-south-1" : "this machine"}): the hard rule first (a blocked device is BLOCKed before any model, FR-RE-02), then the customer's live features from Redis, then the scorer of the active run (${sc?.active_run ?? "none"}). Its calibrated probability meets the thresholds of the merchant category (FR-RE-04); an allowlisted customer is capped at REVIEW (FR-RE-03). When the API cannot answer within the deadline the stream applies the fail-open rule (FR-API-01).`}</title>
          <rect x={l.apiLeft} y={l.apiTop} width={l.apiRight - l.apiLeft} height={l.apiBottom - l.apiTop} rx={14}
            fill="#8b5cf6" fillOpacity={0.05} stroke={apiOk ? "#8b5cf6" : "#fb7185"} strokeOpacity={0.5} />
          <text x={l.apiLeft + 12} y={l.apiTop - 8} fontSize={12} fontWeight={600} fill="#e6ebf5">Fraud Model API</text>
          <text x={l.apiRight} y={l.apiTop - 8} fontSize={10} fill="#8a96ad" textAnchor="end">
            {sc ? (sc.breaker_open ? "breaker open: fail-open" : sc.model_version ?? sc.status) : "–"}
          </text>
          {([[l.rules, "hard rules", "blocked devices"], [l.features, "Redis features", sc?.feature_store ?? "velocity, history"], [l.model, sc?.scorer_kind === "xgboost" ? "XGBoost" : "LLM scorer", sc?.active_run ?? "no run"]] as const).map(([pt, a, b]) => (
            <g key={a}>
              <rect x={pt[0] - 40} y={pt[1] - 22} width={80} height={44} rx={9} fill="#111a2e" stroke="#8b5cf6" strokeOpacity={0.35} />
              <text x={pt[0]} y={pt[1] - 3} fontSize={10} fill="#e6ebf5" textAnchor="middle">{a}</text>
              <text x={pt[0]} y={pt[1] + 11} fontSize={8.5} fill="#8a96ad" textAnchor="middle">{String(b).slice(0, 16)}</text>
            </g>
          ))}
          <path d={rounded(hardRulePath(l).slice(0, -1), 6)} fill="none" stroke="#8b5cf6" strokeOpacity={0.3} strokeDasharray="2 4" />
          <text x={(l.rules[0] + l.model[0]) / 2} y={l.apiTop + 7} fontSize={8} fill="#8a96ad" textAnchor="middle">a blocked device skips the model</text>
          <text x={(l.apiLeft + l.apiRight) / 2} y={l.bypassY + 15} fontSize={9.5} fill={sc?.breaker_open ? "#a78bfa" : "#8a96ad"} textAnchor="middle">
            fail-open rule: below ₹10,000 ALLOW, else REVIEW (API unavailable)
          </text>
        </g>

        {/* decisions -> actions */}
        {(Object.keys(l.bins) as Decision[]).map((d) => (
          <g key={d} data-node={`decision-${d}`}>
            <title>{{ ALLOW: "ALLOW: the payment goes through.", REVIEW: "REVIEW: held for an analyst (step-up / manual review).", BLOCK: "BLOCK: declined; the card or account action follows, and an SNS alert is sent." }[d]}</title>
            {flash(d) && <rect x={l.bins[d][0] - BIN.w / 2 - 4} y={l.bins[d][1] - BIN.h / 2 - 4} width={BIN.w + 8} height={BIN.h + 8} rx={13}
              fill={DECISION_COLOR[d]} opacity={0.45} filter="url(#argus-glow)" data-flash={d} />}
            <rect x={l.bins[d][0] - BIN.w / 2} y={l.bins[d][1] - BIN.h / 2} width={BIN.w} height={BIN.h} rx={10} fill={DECISION_COLOR[d]}
              fillOpacity={flash(d) ? 0.3 : 0.12} stroke={DECISION_COLOR[d]} strokeOpacity={flash(d) ? 1 : 0.6} />
            <text x={l.bins[d][0]} y={l.bins[d][1] - 3} fontSize={11} fontWeight={700} fill={DECISION_COLOR[d]} textAnchor="middle">{d}</text>
            <text x={l.bins[d][0]} y={l.bins[d][1] + 12} fontSize={9.5} fill="#e6ebf5" textAnchor="middle">{p.counts ? fmt.int(p.counts[d]) : "–"}</text>
          </g>
        ))}

        <Box x={l.decisions[0]} y={l.cy} w={DEC.w} h={DEC.h} title="Kinesis" tone={connected ? "ok" : "idle"}
          lines={["decisions stream", k ? `${fmt.int(k.decisions.written)} written` : null, k?.decisions.throttled ? `${fmt.int(k.decisions.throttled)} throttled` : null]}
          tip={`Stream ${k?.decisions.stream ?? "decisions"}: every decision with its features, model and rules version, explanation and latency: the hook for downstream systems. The scorer moves its checkpoint only after Kinesis accepted the batch.`} />
        <Box x={l.audit[0]} y={l.audit[1]} w={92} h={62} title="S3 audit" tone={connected ? "ok" : "idle"} lines={["Firehose, gzip", "per day (NFR-11)"]}
          tip={aws ? "Kinesis Data Firehose archives the decisions stream to the audit bucket every minute (Athena can query it)." : "On AWS, Firehose archives the decisions stream to the S3 audit bucket. Locally Floci keeps the stream only."} dim={!aws} />
        {alerting && <circle cx={l.sns[0] - SNS.w / 2} cy={l.sns[1]} r={4} fill="none" stroke="#fb7185" strokeWidth={2} className="argus-ping" />}
        <Box x={l.sns[0]} y={l.sns[1]} w={SNS.w} h={SNS.h} title="SNS alert" tone={p.counts?.BLOCK ? "bad" : "idle"} lines={["every BLOCK (batched)"]}
          glow={alerting ? "#fb7185" : null}
          tip="A BLOCK publishes an alert to the actions topic (e-mail / downstream), batched so a fraud ring does not flood it." />

        {/* the selected transaction's path */}
        {sel && <path d={rounded(route(sel, l))} fill="none" stroke={DECISION_COLOR[sel.decision] ?? PENDING} strokeWidth={2.6} strokeLinejoin="round" opacity={0.85} />}

        {/* moving transactions */}
        {live.map((t) => {
          const f = prog(t);
          const colorAt = (x: number) => (x >= t.decidedT ? DECISION_COLOR[t.decision] : PENDING);
          const [x, y] = pointAt(t.pts, f);
          const alertF = t.decision === "BLOCK" ? (f - t.binT) / 0.12 : -1;   // the alert leaves the BLOCK box for SNS
          return (
            <g key={t.id}>
              {TRAIL.map((k, i) => {
                if (f - k <= 0) return null;
                const [tx, ty] = pointAt(t.pts, f - k);
                return <circle key={i} cx={tx} cy={ty} r={(t.fraud ? 5.5 : 4.2) - i * 0.8} fill={colorAt(f - k)} opacity={0.45 - i * 0.1} pointerEvents="none" />;
              })}
              {alertF > 0 && alertF < 1 && (() => {
                const [ax, ay] = pointAt(alertPath(l), alertF);
                return <circle cx={ax} cy={ay} r={3.5} fill="#fb7185" pointerEvents="none" data-alert={t.id} />;
              })()}
              <circle cx={x} cy={y} r={t.fraud ? 6.5 : 5} fill={colorAt(f)} stroke={t.fraud ? "#fff" : "none"} strokeWidth={1.4}
                className="cursor-pointer" onClick={() => p.onSelect(t.id)} data-token={t.id}>
                <title>{`#${t.id} · ${t.decision} · ${BYPASS.has(t.source) ? t.source.toLowerCase().replace("_", " ") : t.source === "HARD_RULE" ? "hard rule" : "model"}${t.fraud ? " · fraud (ground truth)" : ""}`}</title>
              </circle>
            </g>
          );
        })}

        {/* traffic stopped, backlog still being scored: why dots still move */}
        {drain && (
          <text x={(l.laneStart + l.laneEnd) / 2} y={Math.max(...Object.values(l.lanes)) + 46} fontSize={10} fill="#fbbf24" textAnchor="middle" data-testid="flow-draining">
            traffic stopped · scoring the backlog ({fmt.int(p.lagMs ?? 0)} ms behind)
          </text>
        )}

        {/* nothing flowing: say how to start */}
        {idle && (
          <g data-testid="flow-idle">
            <text x={l.producer[0]} y={l.cy + 64} fontSize={10} fill="#22d3ee" textAnchor="middle">▶ Start traffic below</text>
            <text x={l.producer[0]} y={l.cy + 78} fontSize={9} fill="#8a96ad" textAnchor="middle">or inject an attack</text>
          </g>
        )}
      </svg>
      <div className="mt-2 flex flex-wrap items-center gap-x-5 gap-y-1 text-[11px] text-muted">
        <span className="flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-full" style={{ background: PENDING }} /> in flight, not decided yet</span>
        {(Object.keys(DECISION_COLOR) as Decision[]).map((d) => <span key={d} className="flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-full" style={{ background: DECISION_COLOR[d] }} /> {d}</span>)}
        <span className="flex items-center gap-1.5"><span className="h-3 w-3 rounded-full border-2 border-white bg-white/10" /> fraud (ground truth)</span>
        <span>dashed: the fail-open rule (lit when the breaker is open) · the alert to SNS</span>
        <span>moving dashes: traffic is flowing</span>
        <span>{scorer}</span>
        {reduced && <span className="text-warn">motion reduced: numbers update, transactions do not move</span>}
        <span className="ml-auto">hover a box for what it is and where it runs · click a transaction to trace it</span>
      </div>
    </div>
  );
}
