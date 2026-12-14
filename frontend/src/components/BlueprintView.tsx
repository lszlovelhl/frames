import { useEffect, useMemo, useState } from "react";
import { api, type BlueprintResult } from "../api";

/**
 * 拆解蓝图：一页式，回答"这条片子凭什么火、我要抄什么"。
 *
 * 与"完整脚本/情绪曲线/段落分析"那些 tab 的分工：那些是证据，这里是结论。
 * 段数硬上限 6（后端折叠），超过的检查项全部收在"内部质检"折叠区。
 */

const ROLE_TONE: Record<string, string> = {
  钩子: "bg-rose-500/15 text-rose-300 border-rose-500/25",
  铺垫: "bg-slate-500/15 text-slate-300 border-slate-500/25",
  冲突: "bg-orange-500/15 text-orange-300 border-orange-500/25",
  转折: "bg-amber-500/15 text-amber-300 border-amber-500/25",
  干货: "bg-emerald-500/15 text-emerald-300 border-emerald-500/25",
  高潮: "bg-fuchsia-500/15 text-fuchsia-300 border-fuchsia-500/25",
  CTA: "bg-sky-500/15 text-sky-300 border-sky-500/25",
  过渡: "bg-zinc-500/15 text-zinc-300 border-zinc-500/25",
  收尾: "bg-indigo-500/15 text-indigo-300 border-indigo-500/25",
  未成型: "bg-zinc-500/10 text-zinc-400 border-zinc-500/20",
};

function roleTone(role: string): string {
  return ROLE_TONE[role] ?? "bg-[var(--bg-subtle)] text-[var(--text-2)] border-[var(--separator-soft)]";
}

function nf(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  if (n >= 10000) return `${(n / 10000).toFixed(1)} 万`;
  return String(n);
}

interface Props {
  analysisId: string;
  onSeek?: (ms: number) => void;
}

export default function BlueprintView({ analysisId, onSeek }: Props) {
  const [data, setData] = useState<BlueprintResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    api
      .getBlueprint(analysisId)
      .then((r) => {
        if (alive) setData(r);
      })
      .catch((e: unknown) => {
        if (alive) setError(e instanceof Error ? e.message : "蓝图加载失败");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [analysisId]);

  const timeline = useMemo(() => {
    if (!data?.skeleton?.length) return null;
    let cursor = 0;
    return data.skeleton.map((b) => {
      const width = Math.max(2, b.duration_pct);
      const item = { ...b, left: cursor, width };
      cursor += width;
      return item;
    });
  }, [data]);

  if (loading) {
    return (
      <div className="space-y-2 rounded-lg border border-[var(--separator-soft)] p-4">
        <p className="text-xs text-[var(--text-3)]">正在折叠拆解结果……</p>
      </div>
    );
  }
  if (error) {
    return (
      <div className="rounded-lg border border-rose-500/25 bg-rose-500/5 p-4 text-xs text-rose-300">
        蓝图加载失败：{error}
      </div>
    );
  }
  if (!data) return null;

  const { video, verdict, hook, skeleton, pacing, reusable, data: stat, gaps, internal } = data;
  const quality = internal.quality;

  async function copyShare() {
    try {
      await navigator.clipboard.writeText(data!.share_line);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="space-y-4">
      {/* 标题 + 一句话 */}
      <div className="rounded-lg border border-[var(--separator-soft)] p-4">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-[var(--text-1)]">
            {video?.title || "未命名"}
          </span>
          <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-3)]">
            {video?.platform || "-"}
          </span>
          <span className="text-[11px] text-[var(--text-3)]">
            {video?.duration} · {video?.author || "未知作者"}
          </span>
          {quality.passed ? (
            <span className="rounded border border-emerald-500/25 bg-emerald-500/10 px-1.5 py-0.5 text-[10px] text-emerald-300">
              质检通过 {quality.score ?? "-"}
            </span>
          ) : (
            <span className="rounded border border-amber-500/25 bg-amber-500/10 px-1.5 py-0.5 text-[10px] text-amber-300">
              质检未过 {quality.score ?? "-"}
            </span>
          )}
        </div>
        {verdict.one_liner && (
          <p className="mt-2 text-xs leading-relaxed text-[var(--text-2)]">{verdict.one_liner}</p>
        )}
        <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-[var(--text-3)]">
          {verdict.genre && <span>类型：{verdict.genre}</span>}
          {verdict.audience && <span>受众：{verdict.audience}</span>}
          <span>
            结构：{verdict.segment_count} 段 / {verdict.sentence_count} 句 / {verdict.turns} 个转折
          </span>
          {verdict.emotion_peak && (
            <span>
              情绪峰：{verdict.emotion_peak.at}「{verdict.emotion_peak.line.slice(0, 18)}」
            </span>
          )}
        </div>
        {/* 数据参照系 */}
        {stat.has_data ? (
          <div className="mt-2 flex flex-wrap gap-2">
            {stat.items.map((i) => (
              <span
                key={i.key}
                className="rounded border border-[var(--separator-soft)] px-2 py-0.5 text-[10px] text-[var(--text-2)]"
              >
                {i.label} <span className="font-mono text-[var(--text-1)]">{nf(i.value)}</span>
              </span>
            ))}
          </div>
        ) : (
          <p className="mt-2 text-[11px] text-[var(--text-3)]">
            没有互动数据 —— 无法判断这条是否值得抄{stat.note ? `（${stat.note}）` : ""}
          </p>
        )}
      </div>

      {/* 缺口提示 */}
      {gaps.length > 0 && (
        <div className="rounded-lg border border-amber-500/25 bg-amber-500/5 p-3">
          <p className="mb-1 text-[11px] font-medium text-amber-300">这份蓝图还缺东西</p>
          <ul className="space-y-0.5">
            {gaps.map((g) => (
              <li key={g} className="text-[11px] leading-relaxed text-[var(--text-2)]">
                · {g}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* ① 钩子 */}
      <div className="rounded-lg border border-[var(--separator-soft)] p-4">
        <div className="mb-2 flex items-center gap-2">
          <span className="text-xs font-medium text-[var(--text-1)]">① 钩子（前 3 秒）</span>
          <span className={`rounded border px-1.5 py-0.5 text-[10px] ${roleTone("钩子")}`}>
            {hook.hook_type}
          </span>
        </div>
        <blockquote className="border-l-2 border-rose-500/40 pl-3 text-sm leading-relaxed text-[var(--text-1)]">
          「{hook.quote || "没有取到开场台词"}」
        </blockquote>
        <div className="mt-2 space-y-1 text-[11px] text-[var(--text-2)]">
          {hook.visual && <p>画面：{hook.visual}</p>}
          {hook.text_overlay && <p>字幕：{hook.text_overlay}</p>}
          {hook.pattern && (
            <p>
              句式模板：<span className="font-mono text-[var(--text-1)]">{hook.pattern}</span>
            </p>
          )}
          {hook.why && <p className="text-[var(--text-3)]">为什么留人：{hook.why}</p>}
        </div>
      </div>

      {/* ② 结构骨架 */}
      <div className="rounded-lg border border-[var(--separator-soft)] p-4">
        <div className="mb-2 flex items-center justify-between">
          <span className="text-xs font-medium text-[var(--text-1)]">② 结构骨架</span>
          <span className="text-[10px] text-[var(--text-3)]">
            {skeleton.length} 块
            {skeleton.length < verdict.segment_count ? `（原始 ${verdict.segment_count} 段已折叠）` : ""}
          </span>
        </div>
        {timeline && (
          <div className="mb-3 flex h-3 w-full overflow-hidden rounded">
            {timeline.map((b) => (
              <div
                key={b.seq}
                title={`${b.role} ${b.start} · ${b.duration_pct}%`}
                onClick={() => onSeek?.(b.start_ms)}
                className={`h-full cursor-pointer border-r border-black/20 ${roleTone(b.role)}`}
                style={{ width: `${b.width}%` }}
              />
            ))}
          </div>
        )}
        <ul className="divide-y divide-[var(--separator-soft)]">
          {skeleton.map((b) => (
            <li key={b.seq} className="py-2">
              <div className="flex flex-wrap items-center gap-2">
                <button
                  onClick={() => onSeek?.(b.start_ms)}
                  className="rounded border border-[var(--separator-soft)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"
                >
                  {b.start}
                </button>
                <span className={`rounded border px-1.5 py-0.5 text-[10px] ${roleTone(b.role)}`}>
                  {b.role}
                </span>
                <span className="text-[11px] text-[var(--text-1)]">{b.title}</span>
                <span className="text-[10px] text-[var(--text-3)]">
                  {Math.round(b.duration_pct)}% · {b.sentence_count} 句 · {b.sentence_density}/秒
                </span>
                {b.merged_from > 1 && (
                  <span className="text-[10px] text-[var(--text-3)]">（合并 {b.merged_from} 段）</span>
                )}
              </div>
              {b.purpose && (
                <p className="mt-1 text-[11px] leading-relaxed text-[var(--text-2)]">
                  目的：{b.purpose}
                </p>
              )}
              {b.key_line && (
                <p className="mt-0.5 text-[11px] leading-relaxed text-[var(--text-3)]">
                  开口：「{b.key_line.slice(0, 60)}」
                </p>
              )}
            </li>
          ))}
        </ul>
      </div>

      {/* ③ 节奏 */}
      <div className="rounded-lg border border-[var(--separator-soft)] p-4">
        <div className="mb-2 flex items-center justify-between">
          <span className="text-xs font-medium text-[var(--text-1)]">③ 节奏</span>
          <span className="text-[10px] text-[var(--text-3)]">{pacing.pace_label}</span>
        </div>
        {pacing.has_data ? (
          <div className="flex flex-wrap gap-4 text-[11px] text-[var(--text-2)]">
            <span>
              平均镜头 <span className="font-mono text-[var(--text-1)]">{pacing.avg_shot}</span>
            </span>
            <span>
              切点 <span className="font-mono text-[var(--text-1)]">{pacing.cut_count}</span> 个
            </span>
            <span>
              每分钟 <span className="font-mono text-[var(--text-1)]">{pacing.cut_per_minute}</span> 次
            </span>
            <span>
              快切 <span className="font-mono text-[var(--text-1)]">{pacing.fast_cut_count}</span> 处
            </span>
          </div>
        ) : (
          <p className="text-[11px] text-[var(--text-3)]">没有镜头数据，只能看段落时长</p>
        )}
        {pacing.note && <p className="mt-2 text-[11px] text-amber-300">{pacing.note}</p>}
        {pacing.fast_cuts?.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {pacing.fast_cuts.map((c) => (
              <button
                key={c.ms}
                onClick={() => onSeek?.(c.ms)}
                className="rounded border border-[var(--separator-soft)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"
              >
                {c.at}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* ④ 可复用 */}
      <div className="rounded-lg border border-[var(--separator-soft)] p-4">
        <p className="mb-2 text-xs font-medium text-[var(--text-1)]">④ 抄什么</p>
        <div className="grid gap-3 md:grid-cols-3">
          <div>
            <p className="mb-1 text-[10px] uppercase text-[var(--text-3)]">钩子句式</p>
            {reusable.hooks.length === 0 && (
              <p className="text-[11px] text-[var(--text-3)]">—</p>
            )}
            <ul className="space-y-1">
              {reusable.hooks.map((h) => (
                <li key={h.pattern + h.name} className="text-[11px] leading-relaxed text-[var(--text-2)]">
                  <span className="rounded bg-[var(--bg-subtle)] px-1 text-[10px]">{h.type}</span>{" "}
                  {h.pattern}
                </li>
              ))}
            </ul>
          </div>
          <div>
            <p className="mb-1 text-[10px] uppercase text-[var(--text-3)]">文案 / CTA</p>
            {reusable.copies.length === 0 && (
              <p className="text-[11px] text-[var(--text-3)]">—</p>
            )}
            <ul className="space-y-1">
              {reusable.copies.map((c) => (
                <li key={c.pattern + c.type} className="text-[11px] leading-relaxed text-[var(--text-2)]">
                  <span className="rounded bg-[var(--bg-subtle)] px-1 text-[10px]">{c.type}</span>{" "}
                  {c.pattern || c.example}
                </li>
              ))}
            </ul>
          </div>
          <div>
            <p className="mb-1 text-[10px] uppercase text-[var(--text-3)]">金句</p>
            {reusable.quotes.length === 0 && (
              <p className="text-[11px] text-[var(--text-3)]">—</p>
            )}
            <ul className="space-y-1">
              {reusable.quotes.map((q) => (
                <li key={q.text} className="text-[11px] leading-relaxed text-[var(--text-2)]">
                  「{q.text.slice(0, 30)}」
                </li>
              ))}
            </ul>
          </div>
        </div>
      </div>

      {/* 带走的一句话 */}
      <div className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-subtle)] p-3">
        <div className="mb-1 flex items-center justify-between">
          <span className="text-[10px] uppercase text-[var(--text-3)]">一句话带走</span>
          <button
            onClick={() => void copyShare()}
            className="rounded border border-[var(--separator-soft)] px-2 py-0.5 text-[10px] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"
          >
            {copied ? "已复制" : "复制"}
          </button>
        </div>
        <p className="text-[11px] leading-relaxed text-[var(--text-2)]">{data.share_line}</p>
      </div>

      {/* 内部质检（默认收起） */}
      <details className="rounded-lg border border-[var(--separator-soft)] p-3">
        <summary className="cursor-pointer text-[11px] text-[var(--text-3)]">
          内部质检（{internal.verdict_count} 条校验 / 原话锚定{" "}
          {internal.verbatim_rate === null ? "—" : `${Math.round(internal.verbatim_rate * 100)}%`}）
        </summary>
        <div className="mt-2 space-y-1 text-[11px] text-[var(--text-3)]">
          <p>
            总分 {quality.score ?? "—"} / 及格线 {quality.threshold ?? "—"}
          </p>
          {quality.failed_checks.length === 0 ? (
            <p>七项检查全部通过</p>
          ) : (
            <p>未过：{quality.failed_checks.map((c) => c.label).join("、")}</p>
          )}
          {quality.critical_failed.length > 0 && (
            <p className="text-rose-300">一票否决：{quality.critical_failed.join("、")}</p>
          )}
          {internal.warnings.map((w) => (
            <p key={w}>· {w}</p>
          ))}
        </div>
      </details>
    </div>
  );
}