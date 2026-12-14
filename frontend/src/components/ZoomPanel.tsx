import { useEffect, useState } from "react";
import { api, type ZoomWindowsResult } from "../api";

/**
 * 建议回看：纯规则定位的"值得看画面"的几秒。
 *
 * 对应 Gemini agentic video 的 zoom 一步，但零模型调用——信号全部来自库里已有的
 * 段落、转折点、情绪曲线和镜头切点。这里只回答"该看哪几秒、为什么"，
 * 不解释画面内容。
 */
const RULE_TONE: Record<string, string> = {
  hook: "bg-rose-500/10 text-rose-300",
  turn: "bg-amber-500/10 text-amber-300",
  peak: "bg-fuchsia-500/10 text-fuchsia-300",
  dense_cut: "bg-sky-500/10 text-sky-300",
  missing_verify: "bg-violet-500/10 text-violet-300",
};

function ts(ms: number): string {
  const total = Math.max(Math.round(ms / 1000), 0);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function ZoomPanel({ analysisId }: { analysisId: string }) {
  const [data, setData] = useState<ZoomWindowsResult | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    api
      .zoomWindows(analysisId)
      .then((res) => {
        if (alive) setData(res);
      })
      .catch((e: unknown) => {
        if (alive) setError(e instanceof Error ? e.message : "定位失败");
      });
    return () => {
      alive = false;
    };
  }, [analysisId]);

  if (error) {
    return <div className="text-[11px] text-[var(--text-3)]">建议回看：{error}</div>;
  }
  if (!data || data.window_count === 0) {
    return null;
  }

  return (
    <div className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-elevated)] p-3">
      <div className="mb-2 flex flex-wrap items-baseline gap-2">
        <span className="text-xs font-medium text-[var(--text-1)]">
          建议回看 · {data.window_count} 段
        </span>
        <span className="text-[11px] text-[var(--text-3)]">
          共 {data.coverage_ms / 1000 < 1 ? "<1" : Math.round(data.coverage_ms / 1000)}s
          画面 · {data.zoom_frames} 帧（整片 1fps 需 {data.baseline_frames} 帧，省{" "}
          {data.saving_pct}%）
        </span>
      </div>
      <div className="space-y-1.5">
        {data.windows.map((w, i) => (
          <div
            key={`${w.start_ms}-${i}`}
            className="flex flex-wrap items-center gap-2 rounded border border-[var(--separator-soft)] bg-[var(--bg-subtle)] px-2 py-1.5"
          >
            <span className="font-mono text-[11px] text-[var(--text-1)]">
              {ts(w.start_ms)}–{ts(w.end_ms)}
            </span>
            <span
              className={`rounded px-1.5 py-0.5 text-[10px] ${RULE_TONE[w.rule] ?? "bg-[var(--bg-hover)] text-[var(--text-2)]"}`}
            >
              {w.label}
            </span>
            <span className="text-[10px] text-[var(--text-3)]">
              {w.frames} 帧 · {w.fps}fps
            </span>
            <span className="min-w-0 flex-1 truncate text-[10px] text-[var(--text-3)]" title={w.reasons.join("；")}>
              {w.reasons[0]}
            </span>
          </div>
        ))}
      </div>
      <p className="mt-2 text-[10px] leading-relaxed text-[var(--text-3)]">
        按开场钩子 / 转折点 / 情绪峰 / 连切镜头 / 结构缺项定位，纯规则计算，未调用模型；
        单窗最长 12 秒，避免退回"整片重扫"。
      </p>
    </div>
  );
}