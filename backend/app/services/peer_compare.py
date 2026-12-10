"""同行结构对标：只比结构，不比文字。

合规边界（写死在实现里，不是文档口号）：
- 输入只接受**已经进过自己拆解产线**的两条视频结果（用户自己提交的链接），
  不抓主页、不批量拉取、不调平台搜索；
- 输出只有结构指标差异与"缺什么"的动作建议，**不产出可替换的文案/台词**，
  不给"照着对方改写成稿"的能力；
- 元素侧只比对标签覆盖（有没有数字锚、有没有转折），不回显对方原文片段。

对标是给自己看的体检，不是洗稿工具。
"""

from __future__ import annotations

from typing import Any

from app.services import structure_roles, viral_elements

# 阶段顺序固定，输出稳定，便于前端并排渲染
PHASES: tuple[str, ...] = ("开场", "展开", "转折", "高潮", "收束")

PHASE_OF_ROLE = {
    "钩子": "开场",
    "铺垫": "展开",
    "推进": "展开",
    "转折": "转折",
    "高潮": "高潮",
    "落点": "收束",
}

ROLE_BY_TYPE = {
    "钩子": "钩子",
    "铺垫": "铺垫",
    "冲突": "转折",
    "转折": "转折",
    "高潮": "高潮",
    "干货": "推进",
    "CTA": "落点",
}


def _layer(result: dict[str, Any], n: int) -> dict[str, Any]:
    for layer in result.get("layers") or []:
        if layer.get("layer") == n:
            return layer
    return {}


def _segments(result: dict[str, Any]) -> list[dict[str, Any]]:
    return _layer(result, 3).get("segments") or []


def _role_of(seg: dict[str, Any], idx: int) -> str:
    """后端没标注时用同一套口径兜底，保证老数据也能对标。"""
    if seg.get("role"):
        return seg["role"]
    if idx == 0:
        return "钩子"
    return ROLE_BY_TYPE.get(seg.get("type") or "", "推进")


def _phase_of(seg: dict[str, Any], idx: int) -> str:
    if seg.get("phase"):
        return seg["phase"]
    return PHASE_OF_ROLE.get(_role_of(seg, idx), "展开")


def _video_duration_s(result: dict[str, Any]) -> float:
    """成片真实时长（毫秒转秒）。结构只覆盖前几分钟时，占比必须按它校准。"""
    video = result.get("video") or {}
    ms = video.get("duration_ms") or 0
    try:
        return round(float(ms) / 1000, 1)
    except (TypeError, ValueError):
        return 0.0


def profile(result: dict[str, Any]) -> dict[str, Any]:
    """一条拆解 → 结构画像。全部指标都能从段落时间轴直接算出来。"""
    segs = _segments(result)
    if not segs:
        return {
            "segment_count": 0,
            "duration_s": 0.0,
            "video_duration_s": _video_duration_s(result),
            "coverage_pct": 0.0,
            "density_per_min": 0.0,
            "avg_segment_s": 0.0,
            "phase_pct": dict.fromkeys(PHASES, 0.0),
            "role_sequence": [],
            "missing": [],
            "peak_at_pct": None,
            "has_turn": False,
            "has_cta": False,
            "elements": {"total": 0, "coverage": [], "gaps": []},
            "data_quality": ["无段落数据"],
        }

    starts = [s.get("start_ms") or 0 for s in segs]
    ends = [s.get("end_ms") or 0 for s in segs]
    span_start, span_end = min(starts), max(ends)
    duration_ms = max(span_end - span_start, 1)

    phase_ms = dict.fromkeys(PHASES, 0)
    roles: list[str] = []
    peak_center: float | None = None
    for i, seg in enumerate(segs):
        dur = max((seg.get("end_ms") or 0) - (seg.get("start_ms") or 0), 0)
        role = _role_of(seg, i)
        phase = _phase_of(seg, i)
        roles.append(role)
        phase_ms[phase] = phase_ms.get(phase, 0) + dur
        if role == "高潮" and peak_center is None:
            peak_center = ((seg.get("start_ms") or 0) + (seg.get("end_ms") or 0)) / 2

    structure = _layer(result, 3).get("content", {}).get("structure") or {}
    missing = list(structure.get("missing") or [])
    if not missing:
        missing = _missing_from_roles(roles)

    talks = [
        el
        for el in (_layer(result, 5).get("elements") or [])
        if (el.get("category") or "") == "话术"
    ]
    elements = viral_elements.summarize(talks)

    duration_s = round(duration_ms / 1000, 1)
    video_s = _video_duration_s(result) or duration_s
    coverage = round(duration_ms / max(video_s * 1000, 1) * 100, 1)
    notes: list[str] = []
    if coverage < 90:
        notes.append(
            f"结构只覆盖成片前 {duration_s:.0f} 秒（{coverage}%），后半段没拆，占比按已覆盖部分算"
        )
    if len(segs) and duration_s / len(segs) > 120:
        notes.append("平均段长超过 2 分钟，段落颗粒太粗，占比参考价值有限")
    if not talks:
        notes.append("这条拆解没有抽出任何话术元素，元素维不可比")

    return {
        "segment_count": len(segs),
        "duration_s": duration_s,
        "video_duration_s": video_s,
        "coverage_pct": coverage,
        "density_per_min": round(len(segs) / max(duration_s / 60, 0.1), 2),
        "avg_segment_s": round(duration_s / len(segs), 1),
        "phase_pct": {
            p: round(phase_ms.get(p, 0) / duration_ms * 100, 1) for p in PHASES
        },
        "role_sequence": roles,
        "missing": missing,
        "peak_at_pct": (
            round((peak_center - span_start) / duration_ms * 100, 1)
            if peak_center is not None
            else None
        ),
        "has_turn": "转折" in roles,
        "has_cta": "落点" in roles,
        "elements": {
            "total": elements["total"],
            "coverage": elements["coverage"],
            "gaps": elements["gaps"],
        },
        "data_quality": notes,
    }


def _missing_from_roles(roles: list[str]) -> list[str]:
    missing: list[str] = []
    if roles:
        if "钩子" not in roles:
            missing.append("钩子")
        if "落点" not in roles:
            missing.append("落点")
        if len(roles) >= 4 and "高潮" not in roles:
            missing.append("高潮")
        if len(roles) >= 5 and "转折" not in roles:
            missing.append("转折")
    return missing


def _verdict(mine: float, peer: float, tol: float = 0.15) -> str:
    if peer <= 0 and mine <= 0:
        return "一致"
    if max(mine, peer) < 1:
        return "一致"  # 绝对值太小，百分比差异没有参考意义
    base = max(mine, peer, 1e-6)
    if abs(mine - peer) / base <= tol:
        return "一致"
    return "你偏多" if mine > peer else "你偏少"


def compare(
    mine: dict[str, Any], peer: dict[str, Any], *, mine_title: str = "", peer_title: str = ""
) -> dict[str, Any]:
    """两条拆解 → 结构差异 + 可执行建议（不给文案）。"""
    a = profile(mine)
    b = profile(peer)

    # 段数与时长是绝对量，长视频天然吃亏/占优，只作参考不给"偏多偏少"，
    # 真正可比的结论交给段密度与阶段占比。
    REFERENCE_ONLY = {"segment_count", "duration_s"}

    dims = []
    for key, label, unit in (
        ("segment_count", "段数", "段"),
        ("density_per_min", "段密度", "段/分"),
        ("duration_s", "时长", "秒"),
        ("avg_segment_s", "平均段长", "秒"),
    ):
        va, vb = a[key], b[key]
        dims.append(
            {
                "key": key,
                "label": label,
                "mine": va,
                "peer": vb,
                "unit": unit,
                "verdict": "参考" if key in REFERENCE_ONLY else _verdict(float(va), float(vb)),
                "diff": round(float(vb) - float(va), 1),
            }
        )

    for phase in PHASES:
        va, vb = a["phase_pct"][phase], b["phase_pct"][phase]
        dims.append(
            {
                "key": f"phase.{phase}",
                "label": f"{phase}占比",
                "mine": va,
                "peer": vb,
                "unit": "%",
                "verdict": _verdict(va, vb),
                "diff": round(vb - va, 1),
            }
        )

    dims.append(
        {
            "key": "peak_at_pct",
            "label": "高潮位置",
            "mine": a["peak_at_pct"],
            "peer": b["peak_at_pct"],
            "unit": "%",
            "verdict": _verdict(a["peak_at_pct"] or 0, b["peak_at_pct"] or 0),
            "diff": (
                round((b["peak_at_pct"] or 0) - (a["peak_at_pct"] or 0), 1)
                if a["peak_at_pct"] is not None and b["peak_at_pct"] is not None
                else None
            ),
        }
    )

    return {
        "mine": {"title": mine_title, **a},
        "peer": {"title": peer_title, **b},
        "dimensions": dims,
        "suggestions": _suggestions(a, b),
        "compliance": {
            "mode": "structure_only",
            "note": "只比对结构与元素覆盖，不抓对方主页、不回显对方原文、不产出可替换文案",
        },
    }


def _suggestions(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, str]]:
    """只给结构和元素层面的动作，不给台词。按影响面排序，最多 5 条。"""
    out: list[dict[str, str]] = []

    open_gap = b["phase_pct"]["开场"] - a["phase_pct"]["开场"]
    if open_gap >= 3 and b["phase_pct"]["开场"] >= 6:
        out.append(
            {
                "dimension": "开场",
                "action": f"开场占比从 {a['phase_pct']['开场']}% 拉到 {b['phase_pct']['开场']}% 左右",
                "why": "对方把更多时间压在开场，钩子有空间交代完整冲突，而不是一句话带过",
            }
        )

    if "转折" in b["missing"] and "转折" not in a["missing"]:
        pass
    elif "转折" in a["missing"] and "转折" not in b["missing"]:
        out.append(
            {
                "dimension": "转折",
                "action": "在中段补一次显式转折（推翻前面已经成立的判断）",
                "why": "对方有转折你没有，平铺直叙的结构在 60% 附近掉人",
            }
        )

    if "高潮" in a["missing"] and "高潮" not in b["missing"]:
        out.append(
            {
                "dimension": "高潮",
                "action": "把情绪峰值抬到 7 以上并集中在一段，别让峰值分散",
                "why": "对方有唯一高潮段，你的曲线没有明显峰，观众记不住",
            }
        )

    for gap in a["elements"]["gaps"]:
        if gap not in b["elements"]["gaps"]:
            counted = next(
                (c for c in b["elements"]["coverage"] if c["element"] == gap), None
            )
            detail = f"对方 {counted['count']} 条带这个元素" if counted else "对方有覆盖"
            out.append(
                {
                    "dimension": f"元素·{gap}",
                    "action": f"话术里补「{gap}」：至少让开场和落点各带一次",
                    "why": f"{detail}，你这边整条都没有，观众拿不到具体抓手",
                }
            )

    if a["density_per_min"] >= 1.5 and b["density_per_min"] > 0 and a["density_per_min"] >= b["density_per_min"] * 1.8:
        out.append(
            {
                "dimension": "段密度",
                "action": f"段落颗粒从 {a['density_per_min']} 段/分降到 {b['density_per_min']} 段/分左右，合并同义推进段",
                "why": "段切得太碎会让节奏变平均，每一段都像过渡，没有轻重",
            }
        )

    if a["elements"]["total"] == 0 and b["elements"]["total"] > 0:
        out.append(
            {
                "dimension": "元素抽取",
                "action": "这条拆解没抽出话术元素，先重跑元素抽取再对标元素维",
                "why": f"对方抽出 {b['elements']['total']} 条话术元素，你 0 条，元素维现在是空的",
            }
        )

    return out[:5]
