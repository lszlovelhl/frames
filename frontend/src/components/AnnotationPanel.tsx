import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, type AnnotationItem } from "../api";

/**
 * 基准标注：在时间轴上给"钩子/转折/高潮/落点"打点。
 *
 * 键盘优先——1/2/3/4 打点、空格播放暂停。鼠标点按钮的路径也留着，但标 20 条片时
 * 按键比点按钮省一半时间。所有打点都以播放器当前时刻为准，不猜。
 */
const KINDS = [
  { kind: "钩子", key: "1", tone: "bg-rose-500/15 text-rose-300 border-rose-500/25" },
  { kind: "转折", key: "2", tone: "bg-amber-500/15 text-amber-300 border-amber-500/25" },
  { kind: "高潮", key: "3", tone: "bg-fuchsia-500/15 text-fuchsia-300 border-fuchsia-500/25" },
  { kind: "落点", key: "4", tone: "bg-sky-500/15 text-sky-300 border-sky-500/25" },
] as const;

const TONE_OF: Record<string, string> = Object.fromEntries(
  KINDS.map((k) => [k.kind, k.tone]),
);

function fmt(ms: number): string {
  const total = Math.max(ms, 0) / 1000;
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${String(m).padStart(2, "0")}:${s.toFixed(1).padStart(4, "0")}`;
}

interface Props {
  analysisId: string;
  currentMs: number;
  seekTo: (ms: number) => void;
  onTogglePlay: () => void;
  /** 本地素材被清理后无法播放，打点会全落在 0:00，必须挡掉 */
  hasMedia: boolean;
}

export function AnnotationPanel({
  analysisId,
  currentMs,
  seekTo,
  onTogglePlay,
  hasMedia,
}: Props) {
  const [items, setItems] = useState<AnnotationItem[]>([]);
  const [error, setError] = useState("");
  const [hint, setHint] = useState("");
  const [busy, setBusy] = useState(false);
  const [segments, setSegments] = useState<number | null>(null);
  const hintTimer = useRef<number | null>(null);

  const flash = useCallback((msg: string) => {
    setHint(msg);
    if (hintTimer.current) window.clearTimeout(hintTimer.current);
    hintTimer.current = window.setTimeout(() => setHint(""), 2600);
  }, []);

  const load = useCallback(() => {
    api
      .listAnnotations(analysisId)
      .then((res) => {
        setItems(res.items);
        setSegments(res.segments ?? 0);
        setError("");
      })
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "读取标注失败"));
  }, [analysisId]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(
    () => () => {
      if (hintTimer.current) window.clearTimeout(hintTimer.current);
    },
    [],
  );

  const add = useCallback(
    async (kind: string) => {
      if (busy) return;
      setBusy(true);
      try {
        const res = await api.addAnnotation(analysisId, { kind, t_ms: Math.round(currentMs) });
        if (res.duplicated) {
          flash(`${fmt(res.t_ms)} 已经标过「${kind}」，没重复加`);
        } else {
          flash(`已标「${kind}」@ ${fmt(res.t_ms)}`);
          load();
        }
      } catch (e: unknown) {
        flash(e instanceof Error ? e.message : "打点失败");
      } finally {
        setBusy(false);
      }
    },
    [analysisId, busy, currentMs, flash, load],
  );

  const remove = useCallback(
    async (id: string) => {
      try {
        await api.deleteAnnotation(id);
        setItems((prev) => prev.filter((it) => it.id !== id));
      } catch (e: unknown) {
        flash(e instanceof Error ? e.message : "删除失败");
      }
    },
    [flash],
  );

  // 键盘打点：只在输入框之外、无修饰键、非长按时生效
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (!hasMedia) return;
      const el = e.target as HTMLElement | null;
      const tag = el?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || el?.isContentEditable) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.code === "Space") {
        e.preventDefault();
        onTogglePlay();
        return;
      }
      if (e.repeat) return;
      const hit = KINDS.find((k) => k.key === e.key);
      if (hit) {
        e.preventDefault();
        void add(hit.kind);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [add, hasMedia, onTogglePlay]);

  const counts = useMemo(() => {
    const base: Record<string, number> = Object.fromEntries(KINDS.map((k) => [k.kind, 0]));
    items.forEach((it) => {
      base[it.kind] = (base[it.kind] ?? 0) + 1;
    });
    return base;
  }, [items]);

  const enough = items.length >= 3;

  return (
    <div className="space-y-3 rounded-lg border border-[var(--separator-soft)] p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-medium text-[var(--text-1)]">基准标注</span>
        <span className="rounded bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-sm text-[var(--text-1)]">
          {fmt(currentMs)}
        </span>
        <span className="text-[11px] text-[var(--text-3)]">
          已打 {items.length} 点{enough ? "" : "（至少 3 点才能算命中率）"}
        </span>
        {hint ? <span className="text-[11px] text-emerald-300">{hint}</span> : null}
        {error ? <span className="text-[11px] text-rose-400">{error}</span> : null}
      </div>

      {!hasMedia ? (
        <p className="rounded border border-amber-500/25 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-300">
          这条片子的本地素材已被清理，播放器无法播放，打点会全部落在 0:00。
          标注已停用：换一条还有本地视频的拆解，或先重新拉一次素材。
        </p>
      ) : null}

      {hasMedia && segments === 0 ? (
        <p className="rounded border border-amber-500/25 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-300">
          这条片子没有段落结构（段落数为 0），标了也定位不出回看窗口、算不出命中率。
          先跑一次拆解生成结构，再拿它当基准。
        </p>
      ) : null}

      <div className="flex flex-wrap gap-2">
        {KINDS.map((k) => (
          <button
            key={k.kind}
            onClick={() => void add(k.kind)}
            disabled={busy || !hasMedia}
            className={`flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] disabled:opacity-50 ${k.tone}`}
            title={`按 ${k.key} 在当前时刻打点`}
          >
            <kbd className="rounded bg-black/25 px-1 font-mono text-[10px]">{k.key}</kbd>
            {k.kind}
            <span className="opacity-60">{counts[k.kind] ?? 0}</span>
          </button>
        ))}
        <button
          onClick={onTogglePlay}
          disabled={!hasMedia}
          className="flex items-center gap-1.5 rounded border border-[var(--separator-soft)] px-2.5 py-1 text-[11px] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"
          title="空格"
        >
          <kbd className="rounded bg-[var(--bg-subtle)] px-1 font-mono text-[10px]">Space</kbd>
          播放 / 暂停
        </button>
      </div>

      {items.length === 0 ? (
        <p className="text-[11px] leading-relaxed text-[var(--text-3)]">
          播到关键处按 1~4 打点：钩子看开场 3 秒内，转折看反转落地那一刻，高潮看情绪最高点，
          落点看结尾收口。打完 ≥3 点这条片子才算能进命中率统计。
        </p>
      ) : (
        <ul className="divide-y divide-[var(--separator-soft)]">
          {items.map((it) => (
            <li key={it.id} className="flex items-center gap-2 py-1.5">
              <button
                onClick={() => seekTo(it.t_ms)}
                className="font-mono text-[11px] text-[var(--text-1)] hover:underline"
                title="跳回这个时刻"
              >
                {fmt(it.t_ms)}
              </button>
              <span
                className={`rounded border px-1.5 py-0.5 text-[10px] ${TONE_OF[it.kind] ?? "bg-[var(--bg-subtle)] text-[var(--text-2)]"}`}
              >
                {it.kind}
              </span>
              {it.note ? (
                <span className="min-w-0 flex-1 truncate text-[11px] text-[var(--text-3)]" title={it.note}>
                  {it.note}
                </span>
              ) : (
                <span className="flex-1" />
              )}
              <span className="text-[10px] text-[var(--text-3)]">{it.annotator}</span>
              <button
                onClick={() => void remove(it.id)}
                className="rounded px-1.5 text-[11px] text-[var(--text-3)] hover:bg-rose-500/10 hover:text-rose-300"
                title="删除这个点"
              >
                ×
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}