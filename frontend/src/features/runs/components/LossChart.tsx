import { useMemo } from "react";
import type { LossPoint } from "@/shared/api/types";
import { axisStyle, baseOption, EChart, PALETTE } from "@/shared/charts/EChart";
import { stageLabel } from "@/shared/lib/stages";
import { EmptyState } from "@/shared/ui/core";

/** A training stage's best-checkpoint summary (report.json stages.<stage>.checkpoints). */
export interface Checkpoints { evaluations?: [number, number][]; best_step?: number | null; stopped_at?: number | null; restored_best?: boolean }

/** Training loss (and learning rate) for one or more stages; updates in place as live points arrive. With one stage
 * and its `checkpoints`, the held-out evaluation loss, the best checkpoint kept and an early stop are marked. */
export function LossChart({ series, stages, height = 300, showLr = true, checkpoints = {} }: {
  series: Record<string, LossPoint[]>; stages: string[]; height?: number; showLr?: boolean;
  checkpoints?: Record<string, Checkpoints | undefined>;
}) {
  const option = useMemo(() => {
    const visible = stages.filter((s) => series[s]?.length);
    const lossSeries = visible.map((s, i) => ({
      name: `${stageLabel(s)} loss`, type: "line", smooth: true, showSymbol: false, yAxisIndex: 0,
      lineStyle: { width: 2.2 }, color: PALETTE[i % PALETTE.length],
      areaStyle: visible.length === 1 ? { opacity: 0.12 } : undefined,
      data: series[s].filter((p) => !p.eval && p.loss != null).map((p) => [p.step, p.loss]),
    }));
    const lrSeries = showLr && visible.length === 1 ? [{
      name: "learning rate", type: "line", smooth: true, showSymbol: false, yAxisIndex: 1,
      lineStyle: { width: 1.2, type: "dashed" }, color: "#8a96ad",
      data: series[visible[0]].filter((p) => p.learning_rate != null).map((p) => [p.step, p.learning_rate]),
    }] : [];
    const ck = visible.length === 1 ? checkpoints[visible[0]] : undefined;
    const marks = [
      ...(ck?.best_step != null ? [{ xAxis: ck.best_step, name: ck.restored_best ? "best (kept)" : "best", lineStyle: { color: "#34d399" } }] : []),
      ...(ck?.stopped_at != null ? [{ xAxis: ck.stopped_at, name: "stopped early", lineStyle: { color: "#fbbf24" } }] : []),
    ];
    const evalSeries = ck?.evaluations?.length ? [{
      name: "held-out loss", type: "line", showSymbol: true, symbolSize: 6, yAxisIndex: 0, color: "#f472b6",
      lineStyle: { width: 1.5 }, data: ck.evaluations,
      markLine: marks.length ? { symbol: "none", label: { formatter: "{b}", color: "#e6ebf5", fontSize: 10 }, lineStyle: { type: "dashed", width: 1.4 }, data: marks } : undefined,
    }] : [];
    return {
      ...baseOption(),
      grid: { left: 52, right: lrSeries.length ? 64 : 20, top: 34, bottom: 40 },
      xAxis: { type: "value", name: "step", nameLocation: "middle", nameGap: 26, ...axisStyle, splitLine: { show: false } },
      yAxis: [
        { type: "value", name: "loss", scale: true, ...axisStyle },
        ...(lrSeries.length ? [{ type: "value", name: "lr", scale: true, ...axisStyle, splitLine: { show: false },
          axisLabel: { ...axisStyle.axisLabel, formatter: (v: number) => v.toExponential(0) } }] : []),
      ],
      dataZoom: [{ type: "inside" }],
      series: [...lossSeries, ...evalSeries, ...lrSeries],
    };
  }, [series, stages, showLr, checkpoints]);

  if (!stages.some((s) => series[s]?.length)) {
    return <EmptyState title="No training steps yet" hint="Loss curves appear here as soon as a training stage logs its first steps." />;
  }
  return <EChart option={option} height={height} />;
}
