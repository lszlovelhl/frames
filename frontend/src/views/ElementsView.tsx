import { useEffect, useMemo, useState } from "react";
import {
  api,
  type ElementItem,
  type ElementVersionEntry,
} from "../api";
const STATUS_META: Record<string, { label: string; cls: string; btn: string }> = {
  draft: { label: "待质控", cls: "bg-zinc-400/15 text-[var(--text-2)]", btn: "" },
  accepted: { label: "已采纳", cls: "bg-emerald-400/15 text-emerald-300", btn: "text-emerald-300 hover:bg-emerald-400/10" },
  adjusted: { label: "已纠错", cls: "bg-sky-400/15 text-sky-300", btn: "text-sky-300 hover:bg-[var(--accent)]/10" },
  rejected: { label: "已驳回", cls: "bg-rose-400/15 text-rose-300", btn: "text-rose-300 hover:bg-rose-400/10" },
};

const CATEGORIES = ["选题", "钩子", "结构", "话术", "情绪", "视觉", "剪辑手法", "声音设计", "运营策略"];
const CATEGORY_ORDER = [
  "知识口播", "剧情短剧", "美食", "搞笑", "美妆", "萌宠", "游戏", "音乐舞蹈", "运动健身", "情感",
  "生活记录", "科技数码", "财经职场", "汽车出行", "文旅非遗", "综艺娱乐", "亲子育儿", "影视解说", "时尚穿搭", "好物测评",
];
const UNKNOWN_CATEGORY = "未分类";
const STATUS_TABS: Array<{ key: string; label: string }> = [
  { key: "all", label: "全部" },
  { key: "draft", label: "待质控" },
  { key: "accepted", label: "已采纳" },
  { key: "adjusted", label: "已纠错" },
  { key: "rejected", label: "已驳回" },
];

interface Props {
  onOpenInLibrary?: (videoId: string) => void;
  onCreateWithElements?: (elementIds: string[]) => void;
}

type SortMode = "quality" | "usage";

export default function ElementsView({ onOpenInLibrary, onCreateWithElements }: Props) {
  const [status, setStatus] = useState("all");
  const [category, setCategory] = useState("all");
  const [trackFilter, setTrackFilter] = useState("all");
  const [q, setQ] = useState("");
  const [debouncedQ, setDebouncedQ] = useState("");
  const [sortBy, setSortBy] = useState<SortMode>("quality");
  const [list, setList] = useState<ElementItem[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<ElementItem | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [selectionMode, setSelectionMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [verOpen, setVerOpen] = useState<Set<string>>(new Set());

  // ---- 选题商业分型结构 ----
  const [bizStruct, setBizStruct] = useState<Awaited<ReturnType<typeof api.topicsStructure>> | null>(null);
  // ---- 话术爆款元素体检 ----
  const [copyTags, setCopyTags] = useState<Awaited<ReturnType<typeof api.copyTags>> | null>(null);

  // ---- 语义搜索（向量）----
  const [searchMode, setSearchMode] = useState<"keyword" | "semantic">("keyword");
  const [semanticTable, setSemanticTable] = useState<string>("all");
  const [semanticResults, setSemanticResults] = useState<Array<{
    table: string; table_alias: string; id: string; score: number;
    name: string; snippet: string; sub_type: string | null;
  }>>([]);
  const [semanticLoading, setSemanticLoading] = useState(false);
  const [semanticError, setSemanticError] = useState("");

  useEffect(() => {
    if (searchMode !== "semantic") return;
    if (!debouncedQ) {
      setSemanticResults([]);
      setSemanticError("");
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        setSemanticLoading(true);
        setSemanticError("");
        const data = await api.semanticSearch({ q: debouncedQ, table: semanticTable, top_k: 20 });
        if (!cancelled) setSemanticResults(data.items);
      } catch (e: any) {
        if (!cancelled) setSemanticError(e?.message || "语义搜索失败");
      } finally {
        if (!cancelled) setSemanticLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [searchMode, debouncedQ, semanticTable]);

  useEffect(() => {
    if (category !== "选题") {
      setBizStruct(null);
      return;
    }
    let cancelled = false;
    api
      .topicsStructure(300)
      .then((d) => {
        if (!cancelled) setBizStruct(d);
      })
      .catch(() => {
        if (!cancelled) setBizStruct(null);
      });
    return () => {
      cancelled = true;
    };
  }, [category]);

  useEffect(() => {
    if (category !== "话术") {
      setCopyTags(null);
      return;
    }
    let cancelled = false;
    api
      .copyTags(500)
      .then((d) => {
        if (!cancelled) setCopyTags(d);
      })
      .catch(() => {
        if (!cancelled) setCopyTags(null);
      });
    return () => {
      cancelled = true;
    };
  }, [category]);

  useEffect(() => {
    const t = setTimeout(() => setDebouncedQ(q.trim()), 400);
    return () => clearTimeout(t);
  }, [q]);

  async function load() {
    try {
      setLoading(true);
      const data = await api.listElements({ status, category, q: debouncedQ || undefined });
      setList(data.items ?? []);
      setCounts(data.status_counts ?? {});
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, [status, category, debouncedQ]);

  async function review(id: string, action: "accept" | "reject" | "adjust", patch?: Partial<Pick<ElementItem, "category" | "name" | "description" | "formula">>) {
    setBusyId(id);
    try {
      await api.reviewElement(id, action, patch);
      setEditing(null);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId(null);
    }
  }

  const totalDraft = counts.draft ?? 0;
  const selectedItems = list.filter((e) => selected.has(e.id));

  // 来源赛道选项：聚合元素源视频的赛道（未标注赛道归"未分类"）
  const trackOptions = useMemo(() => {
    const seen = new Map<string, string>();
    for (const e of list) {
      const c = e.video?.category_guess || UNKNOWN_CATEGORY;
      if (!seen.has(c)) seen.set(c, c);
    }
    const rank = (k: string) => {
      if (k === UNKNOWN_CATEGORY) return 998;
      const i = CATEGORY_ORDER.indexOf(k);
      return i < 0 ? 997 : i;
    };
    return [...seen.entries()].sort((a, b) => rank(a[0]) - rank(b[0]));
  }, [list]);

  const shown = trackFilter === "all" ? list : list.filter((e) => (e.video?.category_guess || UNKNOWN_CATEGORY) === trackFilter);

  function toggleSelect(id: string) {
    setSelected((prev) => {
      const s = new Set(prev);
      if (s.has(id)) s.delete(id);
      else s.add(id);
      return s;
    });
  }

  function toggleVersions(id: string) {
    setVerOpen((prev) => {
      const s = new Set(prev);
      if (s.has(id)) s.delete(id);
      else s.add(id);
      return s;
    });
  }

  return (
    <div className="mx-auto max-w-3xl px-4 py-6 md:px-8 md:py-10">
      <header className="mb-5 flex items-center justify-between">
        <div>
          <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text-1)]">元素库</h1>
          <p className="mt-1 text-sm text-[var(--text-3)]">跨片聚合提炼元素 · 质控后沉淀为创作素材</p>
        </div>
        <div className="flex items-center gap-2">
          <span className="rounded-full border border-text-[var(--accent-hover)]/20 bg-[var(--accent-hover)]/10 px-3 py-1 text-xs text-[var(--accent-hover)]">
            {totalDraft} 待质控
          </span>
          {!selectionMode && (
            <button
              onClick={() => setSelectionMode(true)}
              className="rounded-lg border border-violet-300/20 bg-violet-400/10 px-3 py-1.5 text-xs text-violet-200 hover:bg-violet-400/20"
              title="选择 2+ 个元素做组合、选 1 个做变异，生成新元素草稿"
            >
              变异 / 组合
            </button>
          )}
          <button onClick={() => void load()} className="rounded-lg border border-[var(--separator-soft)] px-3 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-hover)]">
            {selectionMode ? "取消选择" : "刷新"}
          </button>
        </div>
      </header>

      {error && <p className="mb-4 rounded-lg border border-rose-400/20 bg-rose-400/10 px-3 py-2 text-sm text-rose-300">{error}</p>}

      {/* 变异/组合选择模式操作条 */}
      {selectionMode && (
        <div className="sticky top-0 z-20 -mx-1 mb-4 flex flex-wrap items-center gap-2 rounded-xl border border-violet-300/20 bg-[#191c21]/95 px-3 py-2 shadow-lg backdrop-blur">
          <span className="text-xs text-[var(--text-2)]">
            已选 <span className="font-semibold text-violet-300">{selected.size}</span> 个元素
          </span>
          {selectedItems.length > 0 && (
            <span className="max-w-[260px] truncate text-[11px] text-[var(--text-3)]">
              {selectedItems.map((e) => e.name).join("、")}
            </span>
          )}
          <div className="ml-auto flex items-center gap-2">
            <button
              disabled={selected.size < 1 || !onCreateWithElements}
              onClick={() => selected.size >= 1 && onCreateWithElements?.([...selected])}
              className="rounded-lg border border-emerald-300/20 bg-emerald-400/10 px-3 py-1.5 text-xs text-emerald-200 hover:bg-emerald-400/20 disabled:cursor-not-allowed disabled:opacity-40"
              title="带着选中的元素跳去创作台，让 AI 基于它们生成脚本"
            >
              去创作台 ✎
            </button>
          </div>
        </div>
      )}

      {/* 状态 tab */}
      <div className="mb-4 flex flex-wrap gap-1.5">
        {STATUS_TABS.map((t) => {
          const n = t.key === "all" ? list.length || 0 : counts[t.key] ?? 0;
          const active = status === t.key;
          return (
            <button
              key={t.key}
              onClick={() => setStatus(t.key)}
              className={`rounded-full px-3 py-1.5 text-xs transition ${active ? "bg-[var(--accent-hover)]/15 text-[var(--accent-hover)]" : "border border-[var(--separator-soft)] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"}`}
            >
              {t.label}
              <span className={`ml-1 ${active ? "text-[var(--accent-hover)]/70" : "text-[var(--text-3)]"}`}>{n}</span>
            </button>
          );
        })}
      </div>

      {/* 选题结构体检：仅在选题分类下出现 */}
      {category === "选题" && bizStruct && bizStruct.total > 0 && (
        <TopicsStructureCard data={bizStruct} />
      )}

      {/* 话术爆款元素体检：仅在话术分类下出现 */}
      {category === "话术" && copyTags && copyTags.total > 0 && (
        <CopyTagsCard data={copyTags} />
      )}

      {/* 过滤行 */}
      <div className="mb-5 flex flex-wrap gap-2">
        <select
          value={category}
          onChange={(e) => setCategory(e.target.value)}
          className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-2.5 py-1.5 text-sm text-[var(--text-2)] outline-none"
        >
          <option value="all">全部分类</option>
          {CATEGORIES.map((c) => (
            <option key={c} value={c}>{c}</option>
          ))}
        </select>
        <div className="flex overflow-hidden rounded-lg border border-[var(--separator-soft)]">
          <button
            onClick={() => setSearchMode("keyword")}
            className={`px-2.5 py-1.5 text-xs transition ${searchMode === "keyword" ? "bg-[var(--accent-hover)]/20 text-[var(--accent-hover)]" : "bg-[var(--bg-card)] text-[var(--text-3)] hover:text-[var(--text-2)]"}`}
            title="传统关键词搜索（LIKE 匹配）"
          >
            关键词
          </button>
          <button
            onClick={() => setSearchMode("semantic")}
            className={`px-2.5 py-1.5 text-xs transition ${searchMode === "semantic" ? "bg-[var(--accent-hover)]/20 text-[var(--accent-hover)]" : "bg-[var(--bg-card)] text-[var(--text-3)] hover:text-[var(--text-2)]"}`}
            title="语义搜索（向量召回，按意思找素材）"
          >
            ✦ 语义
          </button>
        </div>
        <select
          value={trackFilter}
          onChange={(e) => setTrackFilter(e.target.value)}
          title="按元素来源视频的内容赛道筛选"
          className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-2.5 py-1.5 text-sm text-[var(--text-2)] outline-none"
          style={{ display: searchMode === "semantic" ? "none" : undefined }}
        >
          <option value="all">全部赛道</option>
          {trackOptions.map(([key, label]) => (
            <option key={key} value={key}>{label}</option>
          ))}
        </select>
        {searchMode === "semantic" && (
          <select
            value={semanticTable}
            onChange={(e) => setSemanticTable(e.target.value)}
            title="素材类型"
            className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-2.5 py-1.5 text-sm text-[var(--text-2)] outline-none"
          >
            <option value="all">全部素材</option>
            <option value="hook">钩子</option>
            <option value="quote">金句</option>
            <option value="copywriting">文案</option>
            <option value="topic">选题</option>
            <option value="method">手法</option>
          </select>
        )}
        <select
          value={sortBy}
          onChange={(e) => setSortBy(e.target.value as SortMode)}
          title="排序方式"
          className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-2.5 py-1.5 text-sm text-[var(--text-2)] outline-none"
          style={{ display: searchMode === "semantic" ? "none" : undefined }}
        >
          <option value="quality">质控优先</option>
          <option value="usage">热度优先</option>
        </select>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={searchMode === "semantic"
            ? "用自然语言描述你要找的素材，例如：开头制造焦虑让用户停下"
            : "搜名称 / 描述 / 配方…"}
          className="min-w-0 flex-1 rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card)] px-3 py-1.5 text-sm text-[var(--text-1)] placeholder-[var(--text-3)] outline-none focus:border-text-[var(--accent-hover)]/30"
        />
      </div>

      {/* ============ 语义搜索结果 ============ */}
      {searchMode === "semantic" && (
        <div className="flex flex-col gap-3">
          {semanticLoading && <div className="text-sm text-[var(--text-3)]">向量检索中…</div>}
          {!semanticLoading && semanticError && (
            <div className="rounded-lg border border-rose-400/30 bg-rose-400/10 p-3 text-sm text-rose-300">{semanticError}</div>
          )}
          {!semanticLoading && !semanticError && !debouncedQ && (
            <div className="rounded-xl border border-dashed border-[var(--separator-soft)] p-8 text-center text-sm text-[var(--text-3)]">
              在上方输入你要找的素材特征，例如"3秒内让用户产生好奇的美妆开头"、"鼓励观众马上行动的结尾"
            </div>
          )}
          {!semanticLoading && !semanticError && debouncedQ && semanticResults.length === 0 && (
            <div className="rounded-xl border border-dashed border-[var(--separator-soft)] p-8 text-center text-sm text-[var(--text-3)]">
              没有召回到相关素材，换个说法试试
            </div>
          )}
          {semanticResults.map((r) => {
            const scorePct = Math.round(r.score * 100);
            const scoreColor = r.score >= 0.65 ? "text-emerald-300" : r.score >= 0.55 ? "text-[var(--accent-hover)]" : "text-[var(--text-2)]";
            return (
              <article key={`${r.table}-${r.id}`} className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4 transition hover:border-[var(--separator-soft)]">
                <div className="flex flex-wrap items-center gap-2 text-[11px]">
                  <span className="rounded bg-[var(--accent)]/10 px-1.5 py-0.5 text-sky-300">{r.table_alias}</span>
                  {r.sub_type && <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[var(--text-2)]">{r.sub_type}</span>}
                  <span className={`ml-auto font-mono ${scoreColor}`} title="语义相似度（余弦值）">
                    相似度 {scorePct}%
                  </span>
                </div>
                <h3 className="mt-2 text-[15px] font-semibold leading-snug text-[var(--text-1)]">{r.name}</h3>
                {r.snippet && <p className="mt-1.5 line-clamp-3 text-sm leading-relaxed text-[var(--text-2)]">{r.snippet}</p>}
              </article>
            );
          })}
        </div>
      )}

      {/* ============ 关键词模式原有列表 ============ */}
      {searchMode === "keyword" && (
      <>
      {loading && <div className="text-sm text-[var(--text-3)]">加载中…</div>}
      {!loading && shown.length === 0 && (
        <div className="rounded-xl border border-dashed border-[var(--separator-soft)] p-8 text-center text-sm text-[var(--text-3)]">
          {status === "draft" ? "没有待质控元素，全部处理完了" : "没有符合条件的元素"}
        </div>
      )}

      <div className="flex flex-col gap-3">
        {(sortBy === "usage"
          ? [...shown].sort((a, b) => (b.usage_count ?? 0) - (a.usage_count ?? 0))
          : shown
        ).map((e) => {
          const st = STATUS_META[e.status] ?? STATUS_META.draft;
          const busy = busyId === e.id;
          return (
            <article
              key={e.id}
              onClick={() => selectionMode && toggleSelect(e.id)}
              className={`cursor-pointer rounded-xl border bg-[var(--bg-card)] p-4 transition ${
                selectionMode && selected.has(e.id)
                  ? "border-violet-300/40 ring-1 ring-violet-300/30"
                  : "border-[var(--separator-soft)] hover:border-[var(--separator-soft)]"
              }`}
            >
              <div className="flex flex-wrap items-center gap-2 text-[11px]">
                {selectionMode && (
                  <span
                    className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border text-[10px] ${
                      selected.has(e.id) ? "border-violet-300 bg-violet-400/30 text-white" : "border-[var(--separator-soft)]"
                    }`}
                  >
                    {selected.has(e.id) ? "✓" : ""}
                  </span>
                )}
                <span className="rounded bg-[var(--accent)]/10 px-1.5 py-0.5 text-sky-300">{e.category}</span>
                <span className={`rounded px-1.5 py-0.5 ${st.cls}`}>{st.label}</span>
                {e.usage_count != null && e.usage_count > 0 && (
                  <span className="rounded bg-violet-400/10 px-1.5 py-0.5 text-violet-300" title="被创作项目引用的次数（版本迭代沿用不计重复）">
                    被 {e.usage_count} 个创作引用
                  </span>
                )}
                {e.video && (
                  <>
                    {e.video.category_guess && (
                      <span className="rounded bg-[var(--accent-hover)]/10 px-1.5 py-0.5 text-[var(--accent-hover)]/90">{e.video.category_guess}</span>
                    )}
                    <button
                      onClick={() => onOpenInLibrary?.(e.video!.id)}
                      className="max-w-[300px] truncate text-[var(--text-3)] underline-offset-2 hover:text-[var(--accent-hover)] hover:underline"
                      title="在拆解库打开该素材"
                    >
                      {e.video.platform} · {e.video.title}
                    </button>
                  </>
                )}
                <span className="ml-auto text-[var(--text-3)]">
                  {e.confidence != null ? `置信 ${Math.round(e.confidence * 100)}%` : ""}
                </span>
              </div>

              <h3 className="mt-2 text-[15px] font-semibold leading-snug text-[var(--text-1)]">{e.name}</h3>
              {e.description && <p className="mt-1.5 text-sm leading-relaxed text-[var(--text-2)]">{e.description}</p>}
              {e.formula && (
                <details className="mt-2">
                  <summary className="cursor-pointer text-xs text-[var(--text-3)] hover:text-[var(--text-2)]">配方</summary>
                  <p className="mt-1.5 whitespace-pre-wrap rounded-lg bg-black/20 px-3 py-2 text-xs leading-relaxed text-[var(--text-2)]">{e.formula}</p>
                </details>
              )}

              {e.slots && e.slots.length > 0 && (
                <div className="mt-2.5">
                  <div className="flex items-baseline justify-between">
                    <span className="text-xs text-[var(--text-3)]">组合槽位（拿来就改）</span>
                    <span className="text-[11px] text-[var(--text-3)]">
                      {e.slots.filter((s) => s.slot_role === "固定").length} 固定 ·{" "}
                      {e.slots.filter((s) => s.slot_role === "可替换").length} 可替换
                    </span>
                  </div>
                  <div className="mt-1.5 flex flex-col gap-1">
                    {e.slots.map((s) => (
                      <div key={s.seq} className="rounded-lg bg-black/20 px-3 py-1.5">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-medium text-[var(--text-2)]">
                            {s.seq}. <code className="text-sky-300/80">{s.method_code}</code>
                          </span>
                          <span className="text-[var(--text-3)]">
                            {s.slot_role} · {Math.round(s.position_ratio_start * 100)}%→
                            {Math.round(s.position_ratio_end * 100)}%
                          </span>
                        </div>
                        {s.expected_function && (
                          <p className="mt-0.5 text-[11px] leading-relaxed text-[var(--text-3)]">{s.expected_function}</p>
                        )}
                        {s.swap_alternatives && s.swap_alternatives.length > 0 && (
                          <p className="mt-0.5 text-[11px] text-[var(--text-3)]">
                            可换：{s.swap_alternatives.join(" / ")}
                          </p>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {e.evidence && e.evidence.length > 0 && (
                <div className="mt-2 flex flex-col gap-1.5 border-l-2 border-text-[var(--accent-hover)]/20 pl-3">
                  {e.evidence.slice(0, 2).map((ev, i) => (
                    <p key={i} className="text-xs leading-relaxed text-[var(--text-3)]">
                      {ev.quote}
                      {ev.seg != null && <span className="ml-1 text-[var(--text-3)]">〔#{ev.seg}〕</span>}
                    </p>
                  ))}
                </div>
              )}

              <div className="mt-3 flex flex-wrap gap-1.5 border-t border-[var(--separator-soft)] pt-3">
                <button
                  disabled={busy}
                  onClick={() => void review(e.id, "accept")}
                  className={`rounded px-2.5 py-1 text-xs ${e.status === "accepted" ? "bg-emerald-400/15 text-emerald-200" : "border border-[var(--separator-soft)] text-[var(--text-2)] hover:border-emerald-300/30 hover:text-emerald-300"}`}
                >
                  采纳
                </button>
                <button
                  disabled={busy}
                  onClick={() => void review(e.id, "reject")}
                  className={`rounded px-2.5 py-1 text-xs ${e.status === "rejected" ? "bg-rose-400/15 text-rose-200" : "border border-[var(--separator-soft)] text-[var(--text-2)] hover:border-rose-300/30 hover:text-rose-300"}`}
                >
                  驳回
                </button>
                <button
                  disabled={busy}
                  onClick={() => setEditing(e)}
                  className={`rounded px-2.5 py-1 text-xs ${e.status === "adjusted" ? "bg-sky-400/15 text-sky-200" : "border border-[var(--separator-soft)] text-[var(--text-2)] hover:border-sky-300/30 hover:text-sky-300"}`}
                >
                  纠错
                </button>
                <button
                  onClick={() => toggleVersions(e.id)}
                  className={`rounded border px-2 py-1 text-[11px] ${verOpen.has(e.id) ? "border-violet-300/30 bg-violet-400/15 text-violet-200" : "border-[var(--separator-soft)] text-[var(--text-2)] hover:border-violet-300/30 hover:text-violet-300"}`}
                >
                  {verOpen.has(e.id) ? "收起演化" : "演化版本"}
                </button>
                {e.role_view && e.role_view !== "全员" && (
                  <span className="ml-auto self-center text-[10px] text-[var(--text-3)]">角色视角：{e.role_view}</span>
                )}
              </div>
              {verOpen.has(e.id) && <ElementVersionsPanel element={e} />}
            </article>
          );
        })}
      </div>
      </>
      )}

      {editing && <AdjustModal e={editing} onClose={() => setEditing(null)} onSave={(patch) => void review(editing.id, "adjust", patch)} />}
    </div>
  );
}

const ELEMENT_META: Record<string, { bar: string; hint: string }> = {
  数字锚点: { bar: "bg-sky-400/60", hint: "具体数字：三个动作 / 2 倍 / 300 块" },
  价格利益: { bar: "bg-emerald-400/60", hint: "钱、折扣、省钱、到手价" },
  对比反差: { bar: "bg-violet-400/60", hint: "不是A而是B / 反而 / 竟然" },
  悬念设问: { bar: "bg-amber-400/60", hint: "疑问句、敢不敢、你知道" },
  极端断言: { bar: "bg-rose-400/60", hint: "最好 / 必须 / 千万别 / 全网" },
  时间锚点: { bar: "bg-cyan-400/60", hint: "3 秒 / 第一次 / 去年" },
  具体佐证: { bar: "bg-indigo-400/60", hint: "实测 / 截图 / 参数 / 原片" },
  行动指令: { bar: "bg-orange-400/60", hint: "评论区 / 私信 / 领取 / 链接" },
};

function CopyTagsCard({
  data,
}: {
  data: Awaited<ReturnType<typeof api.copyTags>>;
}) {
  const entries = Object.entries(ELEMENT_META).map(([k, meta]) => ({
    key: k,
    ...meta,
    count: data.coverage.find((c) => c.element === k)?.count ?? 0,
  }));
  const max = Math.max(...entries.map((e) => e.count), 1);

  return (
    <section className="mb-5 rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-medium text-[var(--text-1)]">话术元素 · {data.total} 条</h3>
        <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[10px] text-[var(--text-3)]">
          文案 {data.sources.copywriting} · 金句 {data.sources.quote} · 钩子 {data.sources.hook}
        </span>
        {data.gaps.length > 0 ? (
          <span className="ml-auto rounded bg-amber-400/10 px-2 py-0.5 text-[11px] text-amber-300">
            缺：{data.gaps.join("、")}
          </span>
        ) : (
          <span className="ml-auto text-[11px] text-emerald-300">八类都有覆盖</span>
        )}
      </div>

      <div className="flex flex-col gap-1.5">
        {entries.map((e) => {
          const pct = data.total ? Math.round((e.count / data.total) * 100) : 0;
          return (
            <div key={e.key} className="flex items-center gap-2" title={e.hint}>
              <span className="w-16 shrink-0 text-[11px] text-[var(--text-2)]">{e.key}</span>
              <div className="h-2 flex-1 overflow-hidden rounded-full bg-[var(--bg-hover)]">
                <div
                  className={`h-full rounded-full ${e.bar}`}
                  style={{ width: `${Math.max((e.count / max) * 100, e.count ? 3 : 0)}%` }}
                />
              </div>
              <span className="w-16 shrink-0 text-right font-mono text-[11px] text-[var(--text-3)]">
                {e.count} · {pct}%
              </span>
            </div>
          );
        })}
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-3 text-[11px] text-[var(--text-3)]">
        <span>平均 {data.avg_tags} 个元素/条</span>
        {data.bare > 0 ? <span className="text-amber-300/80">{data.bare} 条一个元素都没有</span> : null}
        {data.hooks.checked > 0 ? (
          <span className={data.hooks.weak > 0 ? "text-rose-300/80" : ""}>
            前3秒弱钩子 {data.hooks.weak}/{data.hooks.checked}
          </span>
        ) : null}
        <span className="ml-auto">纯规则标注，不调模型</span>
      </div>
    </section>
  );
}

const BIZ_META: Record<string, { bar: string; hint: string }> = {
  流量型: { bar: "bg-rose-400/60", hint: "搏曝光与完播，靠热点/争议/情绪" },
  变现型: { bar: "bg-emerald-400/60", hint: "直接导向商品、私域或成交" },
  人设型: { bar: "bg-violet-400/60", hint: "建立信任与身份认同" },
  认知型: { bar: "bg-sky-400/60", hint: "输出知识观点，改变判断" },
  案例型: { bar: "bg-amber-400/60", hint: "用具体人与结果做证据" },
};

function TopicsStructureCard({
  data,
}: {
  data: {
    total: number;
    distribution: Record<string, number>;
    dominant: string | null;
    gaps: string[];
    needs_review: number;
  };
}) {
  const entries = Object.entries(BIZ_META).map(([k, meta]) => ({
    key: k,
    ...meta,
    count: data.distribution[k] ?? 0,
  }));
  const max = Math.max(...entries.map((e) => e.count), 1);
  const skewed = data.gaps.length >= 3;

  return (
    <section className="mb-5 rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-medium text-[var(--text-1)]">选题结构 · {data.total} 条</h3>
        <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[10px] text-[var(--text-3)]">
          怎么勾人 × 干什么活
        </span>
        {skewed ? (
          <span className="ml-auto rounded bg-amber-400/10 px-2 py-0.5 text-[11px] text-amber-300">
            结构偏科：缺 3 型以上
          </span>
        ) : data.gaps.length > 0 ? (
          <span className="ml-auto text-[11px] text-[var(--text-3)]">缺位：{data.gaps.join("、")}</span>
        ) : (
          <span className="ml-auto text-[11px] text-emerald-300">五型齐全</span>
        )}
      </div>

      <div className="flex flex-col gap-1.5">
        {entries.map((e) => {
          const pct = data.total ? Math.round((e.count / data.total) * 100) : 0;
          return (
            <div key={e.key} className="flex items-center gap-2" title={e.hint}>
              <span className="w-16 shrink-0 text-[11px] text-[var(--text-2)]">{e.key}</span>
              <div className="h-2 flex-1 overflow-hidden rounded-full bg-[var(--bg-hover)]">
                <div
                  className={`h-full rounded-full ${e.bar}`}
                  style={{ width: `${Math.max((e.count / max) * 100, e.count ? 3 : 0)}%` }}
                />
              </div>
              <span className="w-16 shrink-0 text-right font-mono text-[11px] text-[var(--text-3)]">
                {e.count} · {pct}%
              </span>
            </div>
          );
        })}
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-3 text-[11px] text-[var(--text-3)]">
        <span>主型：{data.dominant ?? "—"}</span>
        {data.needs_review > 0 ? <span>待人工确认 {data.needs_review} 条</span> : null}
        <span className="ml-auto">纯规则推导，不调模型</span>
      </div>
    </section>
  );
}

function AdjustModal({ e, onClose, onSave }: { e: ElementItem; onClose: () => void; onSave: (patch: Partial<Pick<ElementItem, "category" | "name" | "description" | "formula">>) => void }) {
  const [category, setCategory] = useState(e.category);
  const [name, setName] = useState(e.name);
  const [description, setDescription] = useState(e.description ?? "");
  const [formula, setFormula] = useState(e.formula ?? "");

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--bg-base)] p-4" onClick={onClose}>
      <div className="w-full max-w-lg rounded-2xl border border-[var(--separator-soft)] bg-[#191c21] p-5" onClick={(ev) => ev.stopPropagation()}>
        <div className="mb-4 flex items-center justify-between">
          <h3 className="text-sm font-semibold text-[var(--text-1)]">纠错元素</h3>
          <button onClick={onClose} className="text-[var(--text-3)] hover:text-[var(--text-2)]">×</button>
        </div>
        <div className="flex flex-col gap-3">
          <div className="grid grid-cols-2 gap-2">
            <label className="flex flex-col gap-1 text-xs text-[var(--text-3)]">
              分类
              <select value={category} onChange={(ev) => setCategory(ev.target.value)} className="rounded-lg border border-[var(--separator-soft)] bg-[#1f2228] px-2 py-1.5 text-sm text-[var(--text-1)] outline-none">
                {CATEGORIES.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-xs text-[var(--text-3)]">
              名称
              <input value={name} onChange={(ev) => setName(ev.target.value)} className="rounded-lg border border-[var(--separator-soft)] bg-[#1f2228] px-2 py-1.5 text-sm text-[var(--text-1)] outline-none" />
            </label>
          </div>
          <label className="flex flex-col gap-1 text-xs text-[var(--text-3)]">
            描述
            <textarea value={description} onChange={(ev) => setDescription(ev.target.value)} rows={2} className="rounded-lg border border-[var(--separator-soft)] bg-[#1f2228] px-2 py-1.5 text-sm text-[var(--text-1)] outline-none" />
          </label>
          <label className="flex flex-col gap-1 text-xs text-[var(--text-3)]">
            配方
            <textarea value={formula} onChange={(ev) => setFormula(ev.target.value)} rows={3} className="rounded-lg border border-[var(--separator-soft)] bg-[#1f2228] px-2 py-1.5 text-sm text-[var(--text-1)] outline-none" />
          </label>
        </div>
        <div className="mt-5 flex justify-end gap-2">
          <button onClick={onClose} className="rounded-lg px-3 py-1.5 text-sm text-[var(--text-2)] hover:bg-[var(--bg-hover)]">取消</button>
          <button onClick={() => onSave({ category, name, description, formula })} className="rounded-lg bg-sky-400/15 px-3 py-1.5 text-sm text-sky-200 hover:bg-sky-400/25">
            保存纠错
          </button>
        </div>
      </div>
    </div>
  );
}

const CHANGE_KIND_LABEL: Record<string, string> = {
  create: "创建",
  derive: "派生",
  refine: "换壳",
  vary: "变异",
  mix: "组合",
  clone: "克隆",
  fix: "纠错",
};

function fmtTimeLocal(s?: string | null): string {
  if (!s) return "—";
  const d = new Date(s);
  if (Number.isNaN(d.getTime())) return String(s);
  return d.toLocaleString("zh-CN", { hour12: false });
}

/** A3 演化版本时间线：按 element_id 拉取版本历史，标注被哪个创作引用 */
function ElementVersionsPanel({ element }: { element: ElementItem }) {
  const [data, setData] = useState<{ element_name: string; items: ElementVersionEntry[] } | null>(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    let alive = true;
    setData(null);
    setErr("");
    api
      .getElementVersions(element.id)
      .then((d) => {
        if (alive) {
          setData(d);
        }
      })
      .catch((e) => {
        if (alive) setErr(e instanceof Error ? e.message : String(e));
      });
    return () => {
      alive = false;
    };
  }, [element.id]);

  if (err) return <div className="mt-2 rounded bg-rose-400/10 px-2 py-1.5 text-[10px] text-rose-300">{err}</div>;
  if (!data) return <div className="mt-2 rounded bg-black/20 px-2 py-2 text-[10px] text-[var(--text-3)]">版本加载中…</div>;
  if (data.items.length === 0)
    return <div className="mt-2 rounded bg-black/20 px-2 py-2 text-[10px] text-[var(--text-3)]">暂无演化版本</div>;

  return (
    <div className="mt-2 space-y-0 rounded-lg border border-[var(--separator-soft)] bg-black/20 px-3 py-2.5">
      <div className="mb-1 text-[10px] uppercase tracking-wider text-[var(--text-3)]">演化版本时间线</div>
      <ol className="relative ml-2 space-y-2.5 border-l border-[var(--separator-soft)] pl-3">
        {data.items.map((v) => (
          <li key={v.id} className="relative">
            <span className="absolute -left-[17.5px] top-1 h-2 w-2 rounded-full border-2 border-[#20232a] bg-violet-300/80" />
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="rounded bg-violet-400/15 px-1.5 py-px font-mono text-[9px] text-violet-200">v{v.version_seq}</span>
              <span className="rounded bg-zinc-400/10 px-1.5 py-px text-[9px] text-[var(--text-2)]">
                {CHANGE_KIND_LABEL[v.change_kind] ?? v.change_kind}
              </span>
              <span className="text-[9px] text-[var(--text-3)]">{fmtTimeLocal(v.created_at)}</span>
              {v.used_by_creation_id && (
                <span className="rounded bg-[var(--accent-hover)]/10 px-1.5 py-px text-[9px] text-[var(--accent-hover)]">
                  被创作「{v.used_by_creation_title ?? v.used_by_creation_id.slice(0, 8)}」引用
                </span>
              )}
            </div>
            {v.new_formula && (
              <div className="mt-1 whitespace-pre-wrap break-words rounded bg-[#14161a] px-2 py-1 font-mono text-[10px] leading-relaxed text-[var(--text-2)]">
                {v.new_formula}
              </div>
            )}
            {v.note && <div className="mt-0.5 text-[10px] leading-relaxed text-[var(--text-3)]">{v.note}</div>}
          </li>
        ))}
      </ol>
      {element.status === "accepted" && data.items.length === 0 && (
        <div className="mt-1 text-[10px] text-[var(--text-3)]">该元素为母版，尚无派生版本</div>
      )}
    </div>
  );
}
