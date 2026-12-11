import { useEffect, useMemo, useState } from "react";
import { api, type PeerCompareProfile, type PeerCompareResult, type VideoItem } from "../api";

/**
 * 同行结构对标。
 *
 * 只回答"结构差在哪、该补什么"，不给任何可替换的文案：
 * 输入限自己库里已拆解的两条视频，后台不出稿、不回显对方原文。
 */
const VERDICT_TONE: Record<string, string> = {
  一致: "text-[var(--text-3)]",
  参考: "text-[var(--text-3)]",
  你偏多: "text-amber-400",
  你偏少: "text-sky-400",
};

function ProfileCard({ p, label }: { p: PeerCompareProfile; label: string }) {
  return (
    <div className="rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-elevated)] p-3">
      <div className="mb-2 text-[11px] font-medium text-[var(--text-3)]">{label}</div>
      <div className="truncate text-xs text-[var(--text-1)]" title={p.title}>
        {p.title || "未命名视频"}
      </div>
      <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] text-[var(--text-2)]">
        <span>段数 {p.segment_count}</span>
        <span>段密度 {p.density_per_min}/分</span>
        <span>已拆 {p.duration_s}s</span>
        <span>覆盖率 {p.coverage_pct}%</span>
        <span>平均段长 {p.avg_segment_s}s</span>
        <span>高潮 {p.peak_at_pct ?? "—"}%</span>
      </div>
      <div className="mt-2 flex flex-wrap gap-1">
        {p.role_sequence.slice(0, 12).map((r, i) => (
          <span
            key={i}
            className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-2)]"
          >
            {r}
          </span>
        ))}
        {p.missing.length > 0 && (
          <span className="rounded bg-red-500/10 px-1.5 py-0.5 text-[10px] text-red-400">
            缺 {p.missing.join("/")}
          </span>
        )}
      </div>
      {p.data_quality.length > 0 && (
        <ul className="mt-2 space-y-1">
          {p.data_quality.map((n, i) => (
            <li key={i} className="text-[10px] leading-relaxed text-[var(--text-3)]">
              ⚠ {n}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function PeerComparePanel({ analysisId }: { analysisId: string }) {
  const [videos, setVideos] = useState<VideoItem[]>([]);
  const [peerId, setPeerId] = useState("");
  const [data, setData] = useState<PeerCompareResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    api
      .listVideos()
      .then((res) => {
        if (!alive) return;
        setVideos(res.videos || []);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, []);

  const options = useMemo(
    () =>
      videos
        .filter(
          (v) =>
            v.latest_analysis &&
            v.latest_analysis.status === "done" &&
            v.latest_analysis.id !== analysisId,
        )
        .map((v) => ({ id: v.latest_analysis!.id, title: v.title || "未命名视频" })),
    [videos, analysisId],
  );

  useEffect(() => {
    if (!peerId) {
      setData(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setError("");
    api
      .comparePeer(analysisId, peerId)
      .then((res) => {
        if (alive) setData(res);
      })
      .catch((e: unknown) => {
        if (alive) setError(e instanceof Error ? e.message : "对标失败");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [analysisId, peerId]);

  return (
    <div className="space-y-3 rounded-lg border border-[var(--separator-soft)] p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-medium text-[var(--text-1)]">同行结构对标</span>
        <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-3)]">
          只比结构 · 不出版稿
        </span>
      </div>

      <select
        value={peerId}
        onChange={(e) => setPeerId(e.target.value)}
        className="w-full rounded border border-[var(--separator-soft)] bg-[var(--bg-elevated)] px-2 py-1.5 text-xs text-[var(--text-1)]"
      >
        <option value="">选择一条已拆解的视频作为对手…</option>
        {options.map((o) => (
          <option key={o.id} value={o.id}>
            {o.title}
          </option>
        ))}
      </select>

      {options.length === 0 && (
        <p className="text-[11px] text-[var(--text-3)]">
          库里还没有第二条拆解完成的视频，先拆一条再来对标。
        </p>
      )}

      {loading && <p className="text-[11px] text-[var(--text-3)]">对标中…</p>}
      {error && <p className="text-[11px] text-red-400">{error}</p>}

      {data && !loading && (
        <>
          <div className="grid grid-cols-2 gap-2">
            <ProfileCard p={data.mine} label="你这条" />
            <ProfileCard p={data.peer} label="对手这条" />
          </div>

          <div className="overflow-hidden rounded border border-[var(--separator-soft)]">
            <table className="w-full text-[11px]">
              <thead className="bg-[var(--bg-subtle)] text-[var(--text-3)]">
                <tr>
                  <th className="px-2 py-1 text-left font-normal">指标</th>
                  <th className="px-2 py-1 text-right font-normal">你</th>
                  <th className="px-2 py-1 text-right font-normal">对方</th>
                  <th className="px-2 py-1 text-right font-normal">判断</th>
                </tr>
              </thead>
              <tbody>
                {data.dimensions.map((d) => (
                  <tr key={d.key} className="border-t border-[var(--separator-soft)]">
                    <td className="px-2 py-1 text-[var(--text-2)]">{d.label}</td>
                    <td className="px-2 py-1 text-right text-[var(--text-1)]">{d.mine}</td>
                    <td className="px-2 py-1 text-right text-[var(--text-1)]">{d.peer}</td>
                    <td
                      className={`px-2 py-1 text-right ${VERDICT_TONE[d.verdict] || "text-[var(--text-3)]"}`}
                    >
                      {d.verdict}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div>
            <div className="mb-1 text-[11px] font-medium text-[var(--text-1)]">该补什么</div>
            {data.suggestions.length === 0 ? (
              <p className="text-[11px] text-[var(--text-3)]">
                结构层面没有明显缺口，差异都在容差内。
              </p>
            ) : (
              <ol className="space-y-2">
                {data.suggestions.map((s, i) => (
                  <li key={i} className="rounded bg-[var(--bg-subtle)] p-2">
                    <div className="text-[11px] text-[var(--text-1)]">
                      {i + 1}. [{s.dimension}] {s.action}
                    </div>
                    <div className="mt-0.5 text-[10px] text-[var(--text-3)]">{s.why}</div>
                  </li>
                ))}
              </ol>
            )}
          </div>

          <p className="text-[10px] leading-relaxed text-[var(--text-3)]">{data.compliance.note}</p>
        </>
      )}
    </div>
  );
}
