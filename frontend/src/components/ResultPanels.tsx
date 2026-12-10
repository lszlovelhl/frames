import type { ReactNode } from "react";
import type { AnalysisResult, ElementInfo, NoteInfo, SegmentInfo } from "../api";

const TYPE_COLORS: Record<string, string> = {
  钩子: "bg-rose-400/15 text-rose-300 border-rose-400/20",
  铺垫: "bg-zinc-400/10 text-[var(--text-2)] border-zinc-400/20",
  冲突: "bg-orange-400/15 text-orange-300 border-orange-400/20",
  转折: "bg-violet-400/15 text-violet-300 border-violet-400/20",
  高潮: "bg-text-[var(--accent)]/15 text-[var(--accent-hover)] border-text-[var(--accent)]/20",
  干货: "bg-sky-400/15 text-sky-300 border-sky-400/20",
  CTA: "bg-emerald-400/15 text-emerald-300 border-emerald-400/20",
};

function segColor(type: string): string {
  return TYPE_COLORS[type] ?? "bg-zinc-400/10 text-[var(--text-2)] border-zinc-400/20";
}

/* ---------------- 结构色带：叙事角色 → 颜色 ---------------- */

function fmtTime(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return "--:--";
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

const ROLE_COLORS: Record<string, string> = {
  钩子: "bg-rose-400/20 text-rose-300 border-rose-400/30",
  铺垫: "bg-zinc-400/15 text-[var(--text-2)] border-zinc-400/25",
  推进: "bg-sky-400/15 text-sky-300 border-sky-400/25",
  转折: "bg-violet-400/20 text-violet-300 border-violet-400/30",
  高潮: "bg-amber-400/20 text-amber-300 border-amber-400/30",
  落点: "bg-emerald-400/20 text-emerald-300 border-emerald-400/30",
};

const PHASE_BARS: Record<string, string> = {
  开场: "bg-rose-400/70",
  展开: "bg-sky-400/55",
  转折: "bg-violet-400/70",
  高潮: "bg-amber-400/85",
  收束: "bg-emerald-400/70",
};

const ROLE_BY_TYPE: Record<string, string> = {
  钩子: "钩子",
  铺垫: "铺垫",
  冲突: "转折",
  转折: "转折",
  高潮: "高潮",
  干货: "推进",
  CTA: "落点",
};

const PHASE_BY_ROLE: Record<string, string> = {
  钩子: "开场",
  铺垫: "展开",
  推进: "展开",
  转折: "转折",
  高潮: "高潮",
  落点: "收束",
};

/** 老数据没有后端标注时，用同一套口径在前端兜底推导，保证色带不空。 */
function roleOf(sg: SegmentInfo): string {
  if (sg.role) return sg.role;
  if (sg.seq === 1) return "钩子";
  return ROLE_BY_TYPE[sg.type] ?? "推进";
}

function phaseOf(sg: SegmentInfo): string {
  if (sg.phase) return sg.phase;
  return PHASE_BY_ROLE[roleOf(sg)] ?? "展开";
}

function ratioOf(sg: SegmentInfo, total: number): number {
  if (typeof sg.ratio === "number" && sg.ratio > 0) return sg.ratio;
  const span = Math.max(sg.end_ms - sg.start_ms, 0);
  return total > 0 ? span / total : 0;
}

function StructureRibbon({ segments }: { segments: SegmentInfo[] }) {
  const total = Math.max(
    ...segments.map((s) => Math.max(s.end_ms - s.start_ms, 0)),
    0,
  );
  const sum = segments.reduce((acc, s) => acc + Math.max(s.end_ms - s.start_ms, 0), 0);
  const denom = sum || total;
  const used = Array.from(new Set(segments.map(phaseOf)));

  return (
    <div className="mb-3">
      <div className="flex h-2.5 w-full gap-[2px] overflow-hidden rounded-full bg-[var(--bg-hover)]">
        {segments.map((sg) => {
          const role = roleOf(sg);
          const phase = phaseOf(sg);
          return (
            <div
              key={sg.seq}
              title={`${role} · ${sg.title ?? sg.type}  ${fmtTime(sg.start_ms)}–${fmtTime(sg.end_ms)}${
                sg.role_hint ? `\n${sg.role_hint}` : ""
              }`}
              className={`min-w-[4px] rounded-[2px] transition-opacity hover:opacity-80 ${PHASE_BARS[phase] ?? "bg-zinc-500/50"}`}
              style={{ flexGrow: ratioOf(sg, denom), flexBasis: 0 }}
            />
          );
        })}
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-3 text-[10px] text-[var(--text-3)]">
        {["开场", "展开", "转折", "高潮", "收束"]
          .filter((p) => used.includes(p))
          .map((p) => (
            <span key={p} className="flex items-center gap-1">
              <i className={`inline-block h-1.5 w-3 rounded-sm ${PHASE_BARS[p]}`} />
              {p}
            </span>
          ))}
        <span className="ml-auto">按真实时长占比 · 悬停看判定依据</span>
      </div>
    </div>
  );
}

function card(label: string, children: ReactNode): ReactNode {
  return (
    <section className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
      <h3 className="mb-3 text-xs font-medium uppercase tracking-wider text-[var(--text-3)]">{label}</h3>
      {children}
    </section>
  );
}

const NOTE_TYPE_LABEL: Record<string, string> = {
  transcript: "话术",
  shot: "镜头",
  audio: "声音",
  text_overlay: "字幕花字",
  rhythm: "节奏",
  frame: "构图",
};

export function LayerBadge({ status }: { status: string }): ReactNode {
  const map: Record<string, string> = {
    done: "bg-emerald-400/15 text-emerald-300",
    partial: "bg-text-[var(--accent)]/15 text-[var(--accent-hover)]",
    failed: "bg-rose-400/15 text-rose-300",
    running: "bg-sky-400/15 text-sky-300",
  };
  const label: Record<string, string> = {
    done: "已完成",
    partial: "部分完成",
    failed: "失败",
    running: "进行中",
  };
  return <span className={`rounded px-1.5 py-0.5 text-[11px] ${map[status] ?? "bg-[var(--bg-hover)] text-[var(--text-2)]"}`}>{label[status] ?? status}</span>;
}

export function SummaryPanel({ r }: { r: AnalysisResult }): ReactNode {
  const s = (r.summary ?? {}) as Record<string, string>;
  if (!s.one_liner && !s.topic) {
    return null;
  }
  return (
    <div className="rounded-xl border border-text-[var(--accent-hover)]/20 bg-gradient-to-br from-text-[var(--accent-hover)]/10 to-transparent p-4">
      <div className="text-[11px] uppercase tracking-wider text-[var(--accent-hover)]/60">一句话结论</div>
      <div className="mt-1 text-base font-medium leading-relaxed text-[var(--accent)]">{s.one_liner ?? "—"}</div>
      <div className="mt-3 grid gap-3 text-sm sm:grid-cols-3">
        <div>
          <div className="text-[11px] text-[var(--text-3)]">选题主题</div>
          <div className="text-[var(--text-2)]">{s.topic ?? "—"}</div>
        </div>
        <div>
          <div className="text-[11px] text-[var(--text-3)]">钩子假设</div>
          <div className="text-[var(--text-2)]">{s.hook_hypothesis ?? "—"}</div>
        </div>
        <div>
          <div className="text-[11px] text-[var(--text-3)]">目标人群</div>
          <div className="text-[var(--text-2)]">{s.target_audience ?? "—"}</div>
        </div>
      </div>
    </div>
  );
}

export function SegmentsPanel({ segments }: { segments: SegmentInfo[] }): ReactNode {
  if (!segments || segments.length === 0) {
    return null;
  }
  return card(`结构线 · ${segments.length} 段`, (
    <>
      <StructureRibbon segments={segments} />
      <div className="flex flex-col gap-2">
      {segments.map((sg) => {
        const role = roleOf(sg);
        return (
          <div key={sg.seq} className="flex gap-3 rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-hover)] p-3">
            <div className="flex w-7 shrink-0 items-center justify-center rounded bg-[var(--bg-hover)] text-xs text-[var(--text-2)]">{sg.seq}</div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <span
                  title={sg.role_hint ?? undefined}
                  className={`rounded border px-1.5 py-0.5 text-[11px] ${ROLE_COLORS[role] ?? ROLE_COLORS["推进"]}`}
                >
                  {role}
                </span>
                <span className={`rounded border px-1.5 py-0.5 text-[11px] ${segColor(sg.type)}`}>{sg.type}</span>
                {sg.title ? <span className="text-sm font-medium text-[var(--text-1)]">{sg.title}</span> : null}
                {sg.hook_point ? <span className="text-[10px] text-rose-300">HOOK</span> : null}
                {sg.payoff_point ? <span className="text-[10px] text-emerald-300">PAYOFF</span> : null}
                {typeof sg.emotion_level === "number" ? (
                  <span className="ml-auto text-[11px] text-[var(--text-3)]">情绪 {sg.emotion_level}/10</span>
                ) : null}
              </div>
              {sg.summary ? <p className="mt-1 text-xs leading-relaxed text-[var(--text-2)]">{sg.summary}</p> : null}
            </div>
          </div>
        );
      })}
      </div>
    </>
  ));
}

export function NotesPanel({ notes }: { notes: NoteInfo[] }): ReactNode {
  if (!notes || notes.length === 0) {
    return null;
  }
  return card(`精拆细节 · ${notes.length} 条`, (
    <div className="flex flex-col gap-2">
      {notes.map((n, i) => {
        return (
          <div key={i} className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-hover)] p-3">
            <div className="flex items-center gap-2 text-[11px]">
              <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[var(--text-2)]">{NOTE_TYPE_LABEL[n.note_type] ?? n.note_type}</span>
              <span className="text-[var(--text-3)]">{n.role_view}</span>
              {typeof n.confidence === "number" ? <span className="text-[var(--text-3)]">置信 {Math.round(n.confidence * 100)}%</span> : null}
            </div>
            <p className="mt-1.5 text-sm leading-relaxed text-[var(--text-2)]">{n.content}</p>
          </div>
        );
      })}
    </div>
  ));
}

export function ElementsPanel({ elements }: { elements: ElementInfo[] }): ReactNode {
  if (!elements || elements.length === 0) {
    return null;
  }
  return card(`提炼元素 · ${elements.length} 张卡片`, (
    <div className="grid gap-3 md:grid-cols-2">
      {elements.map((e) => {
        return (
          <div key={e.id} className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-hover)] p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="rounded bg-[var(--accent)]/10 px-1.5 py-0.5 text-[11px] text-sky-300">{e.category}</span>
              <span className="text-sm font-medium text-[var(--text-1)]">{e.name}</span>
              {typeof e.confidence === "number" ? <span className="ml-auto text-[10px] text-[var(--text-3)]">{Math.round(e.confidence * 100)}%</span> : null}
            </div>
            {e.description ? <p className="mt-1 text-xs text-[var(--text-2)]">{e.description}</p> : null}
            {e.formula ? (
              <p className="mt-2 rounded border border-emerald-300/10 bg-emerald-300/5 p-2 font-mono text-[11px] leading-relaxed text-emerald-200/90">
                {e.formula}
              </p>
            ) : null}
            {e.evidence && e.evidence.length > 0 ? (
              <p className="mt-1.5 text-[11px] italic text-[var(--text-3)]">
                证据：{e.evidence.map((ev) => (ev.seg ? `#${ev.seg}段` : "")).join(" ")} {e.evidence[0]?.quote ?? ""}
              </p>
            ) : null}
          </div>
        );
      })}
    </div>
  ));
}

export function LayersRail({ r }: { r: AnalysisResult }): ReactNode {
  return (
    <div className="flex items-center gap-1.5 text-[11px]">
      {[1, 2, 3, 4, 5].map((n) => {
        const layer = r.layers.find((l) => l.layer === n);
        const ok = layer !== undefined && !(layer.content as Record<string, unknown>).layer_error;
        const pulsing = r.status === "running" && r.current_layer === n;
        let cls = "border-[var(--separator-soft)] text-[var(--text-3)]";
        if (ok) {
          cls = "border-emerald-400/30 bg-emerald-400/10 text-emerald-300";
        } else if (pulsing) {
          cls = "animate-pulse border-sky-400/40 bg-[var(--accent)]/10 text-sky-300";
        }
        return (
          <span key={n} className={`flex h-6 w-6 items-center justify-center rounded-full border ${cls}`}>
            {ok ? "✓" : n}
          </span>
        );
      })}
      <span className="ml-2 flex items-center gap-2">
        <LayerBadge status={r.status} />
        {r.status === "done" ? <span className="text-[var(--text-3)]">L1-L5 完成</span> : null}
        {r.status === "partial" ? <span className="text-[var(--accent)]/80">部分层失败，可重跑</span> : null}
        {r.status === "failed" ? <span className="text-rose-400/80">执行失败</span> : null}
      </span>
    </div>
  );
}
