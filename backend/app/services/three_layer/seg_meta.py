"""段落元信息（类型 / 标题）的确定性推导。

为什么需要这个模块：
L3 模型分段一旦被判「覆盖不全」或「颗粒度过粗」，`stage3_structure` 会按口播停顿
确定性重建段落，但重建那一步原先把 `seg_type` 写死成「干货」、`title` 置空。
结果是库里每段都长得一样，下游报告讲不出「结构」，只能摊成一张表。

这里用不花钱的规则，从**该段自己的台词**里推出类型和一句人话标题：
- 类型：钩子 / 转折 / 高潮 / 铺垫 / 干货 / CTA，按证据优先级判定；
- 标题：取该段最有信息量的一句，去掉口头语开头，截到短语长度。

不调模型、不改段落边界，只补元信息，所以对老数据也能回填。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

# 口播里高频出现、但作为标题开头的「废话」，砍掉才像标题。
_FILLER_PREFIXES: tuple[str, ...] = (
    "所以", "然后", "但是", "而且", "其实", "就是", "那么", "不过", "可是", "因为",
    "如果", "这次", "这里", "我们", "那", "但",
)

# 结尾这几类词出现，基本可以判定这段在要动作。
_CTA_WORDS: tuple[str, ...] = (
    "评论区", "关注", "点赞", "一键三连", "下期", "购买", "链接", "下单", "转发", "收藏",
)

# 标题截断时优先在这些标点处断开。
_BREAKS: tuple[str, ...] = ("，", "、", "：", "；", "。", "！", "？", ",", " ", "　")

TITLE_LIMIT = 20


def _norm(text: str | None) -> str:
    q = " ".join((text or "").split())
    for ch in ("「", "」", "“", "”", "\"", "'"):
        q = q.replace(ch, "")
    return q.strip()


def _strip_filler(q: str) -> str:
    changed = True
    while changed:
        changed = False
        for p in _FILLER_PREFIXES:
            if q.startswith(p) and len(q) > len(p) + 4:
                q = q[len(p) :].lstrip("，, ：:　")
                changed = True
    return q


def make_title(quote: str | None, limit: int = TITLE_LIMIT) -> str | None:
    """把一句台词压成一个标题短语；压不出来就返回 None，不硬造。"""
    q = _norm(quote)
    if len(q) < 4:
        return None
    q = _strip_filler(q).rstrip("。！？；，、：,.!?; ")
    if len(q) <= limit:
        return q or None
    head = q[: limit + 2]
    cut = max(head.rfind(b) for b in _BREAKS)
    if cut >= 8:
        return head[:cut]
    return q[:16]


def _intensity(sent: dict[str, Any]) -> float | None:
    v = sent.get("emotion_intensity")
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _avg(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(int(len(ordered) * p), len(ordered) - 1)
    return ordered[idx]


def _has_cta(sents: Sequence[dict[str, Any]]) -> bool:
    for s in sents:
        q = _norm(s.get("quote"))[:60]
        if any(w in q for w in _CTA_WORDS):
            return True
    return False


def derive_seg_meta(
    seg_sentences: Sequence[dict[str, Any]],
    *,
    is_first: bool,
    is_last: bool,
    turn_ms: Iterable[int] = (),
    global_intensities: Sequence[float] = (),
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[str, str | None]:
    """返回 (seg_type, title)。

    seg_type 取值限定在 validate.ENUM_FALLBACK["seg_type"] 内：
    钩子 / 铺垫 / 冲突 / 转折 / 高潮 / 干货 / CTA。
    """
    sents = [s for s in seg_sentences if _norm(s.get("quote"))]
    title = _pick_title(sents)

    if not sents:
        return ("铺垫" if not is_first else "钩子"), title

    turns = [int(t) for t in turn_ms if t is not None]
    in_turn = bool(turns) and start_ms is not None and end_ms is not None and any(
        start_ms <= t < end_ms for t in turns
    )

    if is_first and any(s.get("is_hook") for s in sents):
        return "钩子", title
    if is_last and _has_cta(sents):
        return "CTA", title
    if is_last:
        # 白名单里没有「收尾」，末段没有 CTA 动作时按高潮处理，避免又退回「干货」。
        return "高潮", title
    # 碎段（少于 3 句）上按比例判「转折/高潮」不稳，宁可给「干货」，也不制造假结构。
    if len(sents) >= 3:
        turn_ratio = sum(1 for s in sents if s.get("is_turn")) / len(sents)
        if in_turn or turn_ratio >= 0.5:
            return "转折", title

        vals = [v for v in (_intensity(s) for s in sents) if v is not None]
        if vals and global_intensities:
            top = _percentile([float(v) for v in global_intensities], 0.8)
            if _avg(vals) >= top:
                return "高潮", title

    funcs = [_norm(s.get("sentence_function")) for s in sents]
    if funcs and sum(1 for f in funcs if f == "铺垫") / len(funcs) >= 0.5:
        return "铺垫", title
    if is_first:
        return "钩子", title
    return "干货", title


def _pick_title(sents: Sequence[dict[str, Any]]) -> str | None:
    """优先用带标记的句子；没有标记就挑最长的（信息量最大）。"""
    for flag in ("is_hook", "is_turn", "is_peak"):
        for s in sents:
            if s.get(flag):
                t = make_title(s.get("quote"))
                if t:
                    return t
    ordered = sorted(sents, key=lambda s: len(_norm(s.get("quote"))), reverse=True)
    for s in ordered:
        if len(_norm(s.get("quote"))) >= 6:
            t = make_title(s.get("quote"))
            if t:
                return t
    return None


def patch_missing_segments(
    items: Sequence[dict[str, Any]],
    sentences: Sequence[dict[str, Any]],
    uncovered: Sequence[dict[str, Any]],
    global_intensities: Sequence[float] = (),
) -> tuple[list[dict[str, Any]], int]:
    """把模型分段漏掉的口播句补成新段，插回时间轴。

    返回 (新列表, 补入段数)。原分段对象及其类型/标题一律保留，只做插入和重排序号。
    纯函数，不碰数据库，便于单测与回填复用。
    """
    by_seq = {int(s["seq"]): s for s in sentences if s.get("seq") is not None}
    runs: list[list[int]] = []
    for row in sorted(uncovered, key=lambda r: int(r["seq"])):
        sq = int(row["seq"])
        if runs and sq == runs[-1][-1] + 1:
            runs[-1].append(sq)
        else:
            runs.append([sq])

    out = list(items)
    inserted = 0
    for run in runs:
        members = [by_seq[q] for q in run if q in by_seq]
        if not members:
            continue
        seg_type, title = derive_seg_meta(
            members, is_first=False, is_last=False, global_intensities=global_intensities
        )
        patch = {
            "seq": 0,
            "seg_type": seg_type,
            "title": title or "",
            "line_from": run[0],
            "line_to": run[-1],
            "purpose": "",
            "summary": f"口播句 {run[0]}~{run[-1]}（模型分段遗漏，按停顿补入）",
            "emotion_level": 0,
        }
        idx = len(out)
        for i, item in enumerate(out):
            try:
                lf = int(str(item.get("line_from") or "").strip())
            except (TypeError, ValueError):
                lf = None
            if lf is not None and lf > run[0]:
                idx = i
                break
        out.insert(idx, patch)
        inserted += 1

    for i, item in enumerate(out, start=1):
        item["seq"] = i
    return out, inserted
