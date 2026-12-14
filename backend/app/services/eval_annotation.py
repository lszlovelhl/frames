"""人工基准标注的校验与命中率计算。

两个用途分开：
- ``validate_point`` / ``summarize``：写入与展示时的口径（前端和后端共用同一套）；
- ``evaluate``：把标注当真值，算回看窗口的召回与精度。

纯函数，不连库，方便离线跑和回归。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from statistics import mean
from typing import Any

KINDS: tuple[str, ...] = ("钩子", "转折", "高潮", "落点", "其他")

# 前端键盘位：1 钩子 / 2 转折 / 3 高潮 / 4 落点
KEY_OF_KIND: dict[str, str] = {"钩子": "1", "转折": "2", "高潮": "3", "落点": "4"}

DEFAULT_TOLERANCE_MS = 3000  # 命中判定容差：标注点前后 3 秒
MAX_NOTE_LEN = 200


def validate_point(kind: str, t_ms: int, duration_ms: int = 0) -> tuple[str, int]:
    """校验一个标注点。不合格就抛 ValueError，消息直接能显示给用户。"""
    kind = (kind or "").strip()
    if kind not in KINDS:
        raise ValueError(f"标注类型只能是 {'/'.join(KINDS)}")
    try:
        t_ms = int(t_ms)
    except (TypeError, ValueError) as exc:
        raise ValueError("时间点必须是毫秒整数") from exc
    if t_ms < 0:
        raise ValueError("时间点不能是负数")
    if duration_ms and t_ms > duration_ms + 1000:
        raise ValueError(
            f"时间点 {t_ms}ms 超出视频时长 {duration_ms}ms，"
            "多半是播放器还没就绪就打了点"
        )
    return kind, t_ms


def clean_note(note: str | None) -> str | None:
    if not note:
        return None
    note = note.strip()
    return note[:MAX_NOTE_LEN] or None


def summarize(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """标注进度摘要：按类型的点数、时间跨度、是否够算命中率。"""
    counts = {k: 0 for k in KINDS}
    for row in items:
        kind = str(row.get("kind") or "")
        if kind in counts:
            counts[kind] += 1
    points = sorted(int(row.get("t_ms") or 0) for row in items)
    return {
        "count": len(items),
        "by_kind": counts,
        # 少于 3 个点算出来的命中率没有统计意义，前端显式提示而不是伪精确
        "enough_for_eval": len(items) >= 3,
        "first_ms": points[0] if points else None,
        "last_ms": points[-1] if points else None,
    }


def _hit(point_ms: int, windows: Sequence[Mapping[str, Any]], tol: int) -> bool:
    for win in windows:
        start = int(win.get("start_ms") or 0) - tol
        end = int(win.get("end_ms") or 0) + tol
        if start <= point_ms <= end:
            return True
    return False


def _window_hits(
    win: Mapping[str, Any], points: Sequence[int], tol: int
) -> bool:
    start = int(win.get("start_ms") or 0)
    end = int(win.get("end_ms") or 0)
    return any(start - tol <= p <= end + tol for p in points)


def evaluate(
    annotations: Sequence[Mapping[str, Any]],
    windows: Sequence[Mapping[str, Any]],
    tolerance_ms: int = DEFAULT_TOLERANCE_MS,
) -> dict[str, Any]:
    """把人工标注当真值，算窗口的召回（漏没漏）与精度（白不白看）。

    - 召回 = 标注点落在某窗口 ±容差内的比例。低就是"该看的地方没看"。
    - 精度 = 窗口里至少有一个标注点的比例。低就是"看了不该看的地方"。
    """
    rows = [row for row in annotations if row.get("t_ms") is not None]
    if not rows:
        return {"ok": False, "reason": "还没有标注点，无法计算命中率"}

    points = [int(row["t_ms"]) for row in rows]
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in KINDS:
        subset = [int(r["t_ms"]) for r in rows if r.get("kind") == kind]
        if not subset:
            continue
        hit = sum(1 for p in subset if _hit(p, windows, tolerance_ms))
        by_kind[kind] = {
            "points": len(subset),
            "hit": hit,
            "recall_pct": round(hit / len(subset) * 100, 1),
        }

    misses = [
        {"kind": r.get("kind"), "t_ms": int(r["t_ms"]), "note": r.get("note")}
        for r in rows
        if not _hit(int(r["t_ms"]), windows, tolerance_ms)
    ]
    useful = [w for w in windows if _window_hits(w, points, tolerance_ms)]
    empty = [w for w in windows if not _window_hits(w, points, tolerance_ms)]
    hit_points = len(points) - len(misses)

    return {
        "ok": True,
        "tolerance_ms": tolerance_ms,
        "points": len(points),
        "hit_points": hit_points,
        "recall_pct": round(hit_points / len(points) * 100, 1),
        "windows": len(windows),
        "useful_windows": len(useful),
        "precision_pct": round(len(useful) / len(windows) * 100, 1)
        if windows
        else 0.0,
        "by_kind": by_kind,
        "misses": misses,
        "empty_windows": [
            {"start_ms": int(w.get("start_ms") or 0), "end_ms": int(w.get("end_ms") or 0),
             "label": w.get("label"), "reasons": w.get("reasons")}
            for w in empty
        ],
    }


def aggregate(results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """把多条片子的评测结果汇总成一句话能说的数。"""
    rows = [r for r in results if r.get("ok")]
    if not rows:
        return {"videos": 0}
    recalls = [float(r["recall_pct"]) for r in rows]
    precisions = [float(r["precision_pct"]) for r in rows]
    return {
        "videos": len(rows),
        "points": sum(int(r["points"]) for r in rows),
        "recall_pct": round(mean(recalls), 1),
        "precision_pct": round(mean(precisions), 1),
        # 单条最差的那次比均值更值得看：均值会被几条简单的片子拉高
        "worst_recall_pct": round(min(recalls), 1),
        "worst_precision_pct": round(min(precisions), 1),
    }