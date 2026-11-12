import { useCallback, useEffect, useState } from "react";
import { api, type QualityOverviewItem } from "../api";

function scoreColor(score: number | null): string {
  if (score == null) return "text-[var(--text-3)]";
  if (score >= 90) return "text-emerald-400";
  if (score >= 70) return "text-amber-400";
  return "text-red-400";
}

function statusBadge(status: string) {
  if (status === "done") return { label: "已完成", cls: "bg-emerald-500/10 text-emerald-400" };
  if (status === "failed") return { label: "失败", cls: "bg-red-500/10 text-red-400" };
  return { label: "进行中", cls: "bg-amber-500/10 text-amber-400" };
}

export default function QualityView() {
  const [items, setItems] = useState<QualityOverviewItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    setErr(null);
    try {
      const resp = await api.qualityOverview();
      setItems(resp.items ?? []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const done = items.filter((i) => i.status === "done");
  const scored = done.map((i) => i.overall?.score).filter((s): s is number => typeof s === "number");
  const avg = scored.length ? Math.round((scored.reduce((a, b) => a + b, 0) / scored.length) * 10) / 10 : null;
  const draftCount = done.filter((i) => i.overall?.draft).length;

  return (
    <div className="flex h-full flex-col gap-4 p-5">
      <div className="flex items-center justify-between">
        <div>
          <div className="text-lg font-semibold text-[var(--text-1)]">拆解质量</div>
          <div className="mt-1 text-xs text-[var(--text-3)]">
            成稿分与元素库覆盖情况，用于判断这条拆解能不能直接进创作台
          </div>
        </div>
        <button
          onClick={() => void load()}
          className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-3 py-1.5 text-xs text-[var(--text-2)] transition hover:text-[var(--text-1)]"
        >
          刷新
        </button>
      </div>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
          <div className="text-[11px] text-[var(--text-3)]">任务总数</div>
          <div className="mt-1 text-2xl font-semibold text-[var(--text-1)]">{items.length}</div>
        </div>
        <div className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
          <div className="text-[11px] text-[var(--text-3)]">已完成</div>
          <div className="mt-1 text-2xl font-semibold text-[var(--text-1)]">{done.length}</div>
        </div>
        <div className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
          <div className="text-[11px] text-[var(--text-3)]">平均成稿分</div>
          <div className={`mt-1 text-2xl font-semibold ${scoreColor(avg)}`}>{avg ?? "--"}</div>
        </div>
        <div className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
          <div className="text-[11px] text-[var(--text-3)]">含草稿元素</div>
          <div className="mt-1 text-2xl font-semibold text-[var(--text-1)]">{draftCount}</div>
        </div>
      </div>

      {err && (
        <div className="rounded-lg border border-red-500/20 bg-red-500/10 px-3 py-2 text-xs text-red-400">
          {err}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)]">
        {loading ? (
          <div className="p-6 text-center text-xs text-[var(--text-3)]">加载中…</div>
        ) : items.length === 0 ? (
          <div className="p-6 text-center text-xs text-[var(--text-3)]">还没有拆解任务</div>
        ) : (
          <div className="divide-y divide-[var(--separator-soft)]">
            {items.map((item) => {
              const badge = statusBadge(item.status);
              return (
                <div key={item.job_id} className="flex items-center gap-4 px-4 py-3">
                  <span className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] ${badge.cls}`}>
                    {badge.label}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-mono text-[11px] text-[var(--text-2)]">
                      {item.video_id}
                    </div>
                    <div className="mt-0.5 text-[10px] text-[var(--text-3)]">
                      元素 {item.lib_total} 条 · 草稿 {item.lib_draft} · 校验 {item.overall?.checked ?? 0}
                    </div>
                  </div>
                  <div className="shrink-0 text-right">
                    <div className={`text-lg font-semibold ${scoreColor(item.overall?.score ?? null)}`}>
                      {item.overall?.score ?? "--"}
                    </div>
                    <div className="text-[10px] text-[var(--text-3)]">
                      {item.script_score != null ? `成稿 ${item.script_score}` : "无明显成稿分"}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
