"""拆解蓝图（Blueprint）：把机器口径的拆解证据，压成编导能直接用的五块。

为什么需要这一层
----------------
`job.evidence` 现在有 21 个顶层键、44~50 条 verdict、七维体检、50 点情绪曲线，
那是"证明模型拆对了"的日志，不是"下一条怎么拍"的答案。竞品的输出口径高度一致
（TransClipper / Karmo / ClipDecode / 蝉妈妈拉片）：钩子 → 结构骨架 → 节奏 →
可复用句式 → 我的版本。

本模块**只读不写**、不改模型链路：
- 段数硬上限 6（``SEG_CAP``），超出的按"时长 + 是否含钩子/转折/情绪峰"重要度合并；
- 只留 3 项体检（钩子 / 节奏 / 结构完整度），其余 verdict 全部收进 ``internal``；
- 情绪曲线压成一句"峰在 X 秒"，不给 50 点折线。

判定标准（贯穿全文）：**这条信息能不能改变编导的下一条视频。**
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as M

SEG_CAP = 6
HOOK_WINDOW_MS = 5000  # 钩子观察窗：前 5 秒
FAST_CUT_MS = 1000  # 低于该时长的镜头记为快切

# 叙事角色 → 骨架里的简称（段类型本身就是中文枚举，这里只做展示收口）
ROLE_ORDER = ["钩子", "冲突", "转折", "铺垫", "干货", "高潮", "CTA", "过渡", "收尾"]


def fmt_ms(ms: int | None) -> str:
    """毫秒 → ``m:ss``；非法值给 ``0:00``，前端不用再判空。"""
    total = max(0, int((ms or 0) // 1000))
    return f"{total // 60}:{total % 60:02d}"


def fmt_duration(ms: int | None) -> str:
    """时长口语化：83 秒 → ``1 分 23 秒``。"""
    total = max(0, int((ms or 0) // 1000))
    if total < 60:
        return f"{total} 秒"
    return f"{total // 60} 分 {total % 60} 秒"


def _role_rank(seg_type: str | None) -> int:
    try:
        return ROLE_ORDER.index(str(seg_type or ""))
    except ValueError:
        return len(ROLE_ORDER)


def _seg_weight(seg: M.ScriptSegment, sentences_by_seg: dict[str, list[M.ScriptSentence]]) -> int:
    """合并时的保留权重：含钩子/转折/情绪峰、以及被标为 payoff 的段优先留下。"""
    weight = 0
    if seg.hook_point:
        weight += 3
    if seg.payoff_point:
        weight += 2
    if seg.emotion_peak:
        weight += 2
    if str(seg.seg_type or "") == "钩子":
        weight += 5
    rows = sentences_by_seg.get(str(seg.id), [])
    weight += sum(1 for s in rows if getattr(s, "is_turn", False) or getattr(s, "is_peak", False))
    return weight


def merge_segments(
    segments: list[M.ScriptSegment],
    sentences_by_seg: dict[str, list[M.ScriptSentence]],
    cap: int = SEG_CAP,
) -> list[list[M.ScriptSegment]]:
    """把任意段数的结构折叠成不超过 ``cap`` 块，返回分组（每组 1~n 个原始段）。

    策略：
    1. 同角色相邻段先合并（``铺垫 + 铺垫`` 这种碎片是 L3 切碎的典型残留）；
    2. 仍超额时，反复合并"权重之和最小"的相邻两块，但**钩子所在块永不吞并**；
    3. 顺序保持不变，时间轴连续。
    """
    if not segments:
        return []

    groups: list[list[M.ScriptSegment]] = [[segments[0]]]
    for seg in segments[1:]:
        if str(seg.seg_type or "") == str(groups[-1][-1].seg_type or "") and str(
            seg.seg_type or ""
        ) != "钩子":
            groups[-1].append(seg)
        else:
            groups.append([seg])

    def group_weight(group: list[M.ScriptSegment]) -> int:
        return sum(_seg_weight(s, sentences_by_seg) for s in group)

    while len(groups) > cap:
        best_idx, best_cost = None, None
        for i in range(len(groups) - 1):
            left, right = groups[i], groups[i + 1]
            # 钩子块不参与合并（钩子被并掉，整份蓝图就失去了第一块）
            if any(str(s.seg_type or "") == "钩子" for s in left + right):
                continue
            cost = group_weight(left) + group_weight(right)
            if best_cost is None or cost < best_cost:
                best_idx, best_cost = i, cost
        if best_idx is None:
            # 全部含钩子（极罕见）：从尾部硬合并，保证不无限循环
            best_idx = max(0, len(groups) - 2)
        groups[best_idx : best_idx + 2] = [groups[best_idx] + groups[best_idx + 1]]

    return groups


def normalize_timeline(blocks: list[dict[str, Any]], duration_ms: int) -> list[dict[str, Any]]:
    """把段落时间轴规整成单调不重叠。

    实测存量数据里 L3 的 ``start_ms/end_ms`` 会互相重叠（段 3 占 81%、段 5 占
    63%，加起来超过 100%），直接拿原始值算占比就是假数据。这里按 seq 顺序裁：
    当前块的结束不晚于下一块的开始；最后一块收在片尾。占比基于规整后的区间重算。
    """
    total = max(1, duration_ms or 1)
    prev_end = 0
    for idx, block in enumerate(blocks):
        start = prev_end
        raw_end = int(block.get("end_ms") or 0)
        nxt = blocks[idx + 1] if idx + 1 < len(blocks) else None
        if nxt is None:
            end = total
        else:
            nxt_start = int(nxt.get("start_ms") or 0)
            end = nxt_start if nxt_start > start else max(raw_end, start + 1)
            end = min(end, total)
        if end <= start:
            end = min(start + 1, total)
        block["start_ms"] = start
        block["end_ms"] = end
        block["start"] = fmt_ms(start)
        block["duration_ms"] = end - start
        block["duration_pct"] = round((end - start) / total * 100, 1)
        prev_end = end
    return blocks


def timeline_split(
    sentences: list[M.ScriptSentence],
    *,
    duration_ms: int,
    cap: int = SEG_CAP,
) -> list[dict[str, Any]]:
    """结构未成型时的兜底：按时间均分，告诉编导每分钟在讲什么。

    存量数据里存在"39 段全是同一个角色"的情况（L3 没切出叙事结构）。这时硬凑
    六幕是伪造，正确做法是诚实降级成机械分段，并明确标注"结构未成型"。
    """
    total = max(1, duration_ms or 1)
    step = total / cap
    out: list[dict[str, Any]] = []
    for idx in range(cap):
        start, end = int(idx * step), int((idx + 1) * step)
        rows = [s for s in sentences if start <= int(s.start_ms or 0) < end]
        rows.sort(key=lambda s: int(s.start_ms or 0))
        out.append(
            {
                "seq": idx + 1,
                "role": "未成型",
                "title": f"第 {idx + 1} 段（按时间均分）",
                "start_ms": start,
                "end_ms": end,
                "start": fmt_ms(start),
                "duration_ms": end - start,
                "duration_pct": round(step / total * 100, 1),
                "purpose": "",
                "key_line": (rows[0].quote if rows else ""),
                "closing_line": (rows[-1].quote if rows else ""),
                "sentence_count": len(rows),
                "sentence_density": round(len(rows) / (step / 1000), 2),
                "merged_from": 0,
            }
        )
    return out


def build_skeleton(
    segments: list[M.ScriptSegment],
    sentences_by_seg: dict[str, list[M.ScriptSentence]],
    *,
    duration_ms: int,
    cap: int = SEG_CAP,
) -> list[dict[str, Any]]:
    """结构骨架：每块给"干什么 / 多久 / 说了什么 / 语速"。"""
    groups = merge_segments(segments, sentences_by_seg, cap=cap)
    if not groups:
        return []
    # 结构未成型的判定：原始段数很多，但折叠后只剩一块（=整片同一个角色），
    # 说明 L3 没切出叙事结构，此时退化成按时间均分，别伪造六幕。
    roles = {str(s.seg_type or "") for s in segments}
    if len(groups) <= 1 and len(segments) > cap and len(roles) <= 1:
        return timeline_split(
            [r for rows in sentences_by_seg.values() for r in rows],
            duration_ms=duration_ms,
            cap=cap,
        )
    out: list[dict[str, Any]] = []
    for idx, group in enumerate(groups, start=1):
        start = min(int(s.start_ms or 0) for s in group)
        end = max(int(s.end_ms or 0) for s in group)
        rows = [r for s in group for r in sentences_by_seg.get(str(s.id), [])]
        rows.sort(key=lambda r: int(r.start_ms or 0))
        titles = [str(s.title or "").strip() for s in group if str(s.title or "").strip()]
        purposes = [str(s.purpose or "").strip() for s in group if str(s.purpose or "").strip()]
        role = str(group[0].seg_type or "")
        span = max(1, end - start)
        out.append(
            {
                "seq": idx,
                "role": role,
                "title": titles[0] if titles else f"第 {idx} 块",
                "start_ms": start,
                "end_ms": end,
                "start": fmt_ms(start),
                "duration_ms": end - start,
                "duration_pct": 0.0,  # 占比在 normalize_timeline 里按规整后的区间重算
                "purpose": purposes[0] if purposes else "",
                "key_line": (rows[0].quote if rows else ""),
                "closing_line": (rows[-1].quote if rows else ""),
                "sentence_count": len(rows),
                "sentence_density": round(len(rows) / (span / 1000), 2),
                "merged_from": len(group),
            }
        )
    return normalize_timeline(out, duration_ms)


def build_hook(
    sentences: list[M.ScriptSentence],
    shots: list[M.RawShot],
    *,
    hook_type: str | None = None,
    hook_pattern: str | None = None,
) -> dict[str, Any]:
    """钩子解剖：前 5 秒说了什么、画面是什么、属于哪种钩型。"""
    window = [s for s in sentences if int(s.start_ms or 0) < HOOK_WINDOW_MS]
    if not window:
        window = sentences[:2]
    window.sort(key=lambda s: int(s.start_ms or 0))
    quote = " ".join(str(s.quote or "").strip() for s in window[:2]).strip()
    cover = [s for s in shots if int(s.start_ms or 0) < HOOK_WINDOW_MS]
    visual = str(cover[0].desc or "").strip() if cover else ""
    overlay = next(
        (str(s.text_overlay).strip() for s in cover if str(s.text_overlay or "").strip()), ""
    )
    guessed = hook_type
    if not guessed:
        first = window[0] if window else None
        guessed = "钩子" if (first is not None and getattr(first, "is_hook", False)) else ""
    return {
        "start": "0:00",
        "window_ms": HOOK_WINDOW_MS,
        "quote": quote,
        "visual": visual,
        "text_overlay": overlay,
        "hook_type": guessed or "未标注",
        "pattern": hook_pattern or "",
        "why": str(getattr(window[0], "function_reason", "") or "") if window else "",
    }


def build_pacing(shots: list[M.RawShot], *, duration_ms: int) -> dict[str, Any]:
    """节奏：平均镜头长度 + 快切位置。比 50 点情绪曲线好读。"""
    spans: list[int] = []
    points: list[dict[str, Any]] = []
    for s in shots:
        start, end = int(s.start_ms or 0), int(s.end_ms or 0)
        span = end - start
        if span <= 0:
            continue
        spans.append(span)
        if span < FAST_CUT_MS:
            points.append({"at": fmt_ms(start), "ms": start, "span_ms": span})
    if not spans:
        return {
            "has_data": False,
            "cut_count": 0,
            "avg_shot_ms": None,
            "avg_shot": "—",
            "fast_cut_count": 0,
            "fast_cuts": [],
            "cut_per_minute": 0,
            "pace_label": "无镜头数据",
            "note": "原始层没有镜头切点，节奏只能看段落时长",
        }
    avg = int(sum(spans) / len(spans))
    minutes = max(0.1, (duration_ms or sum(spans)) / 60000)
    # 口径诚实：raw_shot 现在是"抽帧"不是"切点检测"。平均间隔 >8 秒说明根本没抓到
    # 切点（真实短视频平均镜头 1~5 秒），此时不给节奏结论，避免"平均镜头 54 秒"这种假数据。
    reliable = avg <= 8000
    if not reliable:
        label = "未检测切点（当前是采样帧）"
    elif avg < 1200:
        label = "极快（密接快切）"
    elif avg < 2500:
        label = "偏快（短视频常规）"
    elif avg < 5000:
        label = "中速（口播为主）"
    else:
        label = "慢（长镜头/课件感）"
    return {
        "has_data": True,
        "reliable": reliable,
        "cut_count": len(spans),
        "avg_shot_ms": avg,
        "avg_shot": f"{avg / 1000:.1f}s",
        "fast_cut_count": len(points),
        "fast_cuts": points[:8],
        "cut_per_minute": round(len(spans) / minutes, 1),
        "pace_label": label,
        "note": "" if reliable else "原始层只有采样帧，节奏结论暂不可信；要真节奏得先做切点检测",
    }


def build_reusable(
    hooks: list[M.LibHook],
    copies: list[M.LibCopywriting],
    quotes: list[M.LibQuote],
    *,
    limit: int = 3,
) -> dict[str, Any]:
    """可复用句式：只出口三类——钩子、CTA/口播句式、金句。"""
    return {
        "hooks": [
            {
                "name": str(h.name or ""),
                "type": str(h.hook_type or ""),
                "pattern": str(h.sentence_pattern or ""),
            }
            for h in hooks[:limit]
        ],
        "copies": [
            {
                "type": str(c.copy_type or ""),
                "pattern": str(c.sentence_pattern or ""),
                "example": str(c.example_text or ""),
            }
            for c in copies[:limit]
        ],
        "quotes": [
            {"text": str(q.text or ""), "rewrite": str(q.rewrite_template or "")}
            for q in quotes[:limit]
        ],
    }


def build_data(video: M.Video | None) -> dict[str, Any]:
    """数据参照系：这条片子到底表现如何。没有数据的拆解没有标尺。"""
    snap = dict((video.stats_snapshot or {}) if video is not None else {})
    keys = [
        ("view_count", "播放"),
        ("like_count", "点赞"),
        ("comment_count", "评论"),
        ("collect_count", "收藏"),
        ("share_count", "转发"),
        ("danmaku_count", "弹幕"),
    ]
    items = [
        {"key": k, "label": label, "value": snap.get(k)}
        for k, label in keys
        if snap.get(k) not in (None, "", 0)
    ]
    note = ""
    if video is not None and str(video.platform) == "douyin":
        note = "抖音不公开播放量与粉丝数，缺失属正常"
    return {
        "platform": str(video.platform or "") if video is not None else "",
        "items": items,
        "has_data": bool(items),
        "note": note,
    }


def build_internal(evidence: dict[str, Any] | None) -> dict[str, Any]:
    """内部质检摘要：默认收起，只给总分与未过的关键项。"""
    ev = evidence or {}
    gate = ev.get("quality_gate") or {}
    checks = gate.get("checks") or []
    failed = [
        {"key": c.get("key"), "label": c.get("label") or c.get("key")}
        for c in checks
        if isinstance(c, dict) and not c.get("passed")
    ]
    return {
        "quality": {
            "passed": bool(gate.get("passed")),
            "score": gate.get("score"),
            "threshold": gate.get("pass_threshold"),
            "critical_failed": gate.get("critical_failed") or [],
            "failed_checks": failed[:3],
        },
        "verbatim_rate": ev.get("quote_verbatim_rate"),
        "verdict_count": len(ev.get("verdicts") or []),
        "warnings": list(ev.get("warnings") or [])[:3],
    }


def build_gaps(
    *,
    segments: list[M.ScriptSegment],
    sentences: list[M.ScriptSentence],
    shots: list[M.RawShot],
    data_block: dict[str, Any],
    reusable: dict[str, Any],
) -> list[str]:
    """缺什么，直接告诉用户下一步该补什么。"""
    gaps: list[str] = []
    if not segments:
        gaps.append("没有段落结构：先跑一次拆解，蓝图的主体就靠它")
    if not sentences:
        gaps.append("没有逐句台词：钩子和关键句都取不到")
    if not shots:
        gaps.append("没有镜头切点：节奏那一块只能显示段落时长")
    if not data_block.get("has_data"):
        gaps.append("没有互动数据：无法判断这条片子是否值得抄")
    if not (reusable.get("hooks") or reusable.get("copies") or reusable.get("quotes")):
        gaps.append("没有沉淀可复用元素：元素库为空或该片未产出")
    return gaps


async def build(db: AsyncSession, job: M.BreakdownJob) -> dict[str, Any]:
    """组装一份蓝图。只读，任何一步缺数据都给 gap 而不是抛错。"""
    video = (
        await db.execute(select(M.Video).where(M.Video.id == job.video_id))
    ).scalar_one_or_none()
    script = (
        await db.execute(
            select(M.ScriptScript).where(M.ScriptScript.video_id == job.video_id)
        )
    ).scalars().first()

    segments: list[M.ScriptSegment] = []
    sentences: list[M.ScriptSentence] = []
    turns: list[M.ScriptTurnPoint] = []
    if script is not None:
        segments = list(
            (
                await db.execute(
                    select(M.ScriptSegment)
                    .where(M.ScriptSegment.script_id == script.id)
                    .order_by(M.ScriptSegment.seq)
                )
            )
            .scalars()
            .all()
        )
        sentences = list(
            (
                await db.execute(
                    select(M.ScriptSentence)
                    .where(M.ScriptSentence.script_id == script.id)
                    .order_by(M.ScriptSentence.seq)
                )
            )
            .scalars()
            .all()
        )
        turns = list(
            (
                await db.execute(
                    select(M.ScriptTurnPoint)
                    .where(M.ScriptTurnPoint.script_id == script.id)
                    .order_by(M.ScriptTurnPoint.seq)
                )
            )
            .scalars()
            .all()
        )

    shots = list(
        (
            await db.execute(
                select(M.RawShot)
                .where(M.RawShot.video_id == job.video_id)
                .order_by(M.RawShot.seq)
            )
        )
        .scalars()
        .all()
    )

    video_id_str = str(job.video_id)
    hooks = list(
        (
            await db.execute(
                select(M.LibHook)
                .where(M.LibHook.source_video_id == video_id_str)
                .limit(6)
            )
        )
        .scalars()
        .all()
    )
    copies = list(
        (
            await db.execute(
                select(M.LibCopywriting)
                .where(M.LibCopywriting.source_video_id == video_id_str)
                .limit(6)
            )
        )
        .scalars()
        .all()
    )
    quotes = list(
        (
            await db.execute(
                select(M.LibQuote)
                .where(M.LibQuote.source_video_id == video_id_str)
                .limit(6)
            )
        )
        .scalars()
        .all()
    )

    sentences_by_seg: dict[str, list[M.ScriptSentence]] = {}
    for row in sentences:
        sentences_by_seg.setdefault(str(row.segment_id or ""), []).append(row)

    duration_ms = int((script.duration_ms if script else 0) or (video.duration_ms if video else 0) or 0)
    peak = next((s for s in sentences if getattr(s, "is_peak", False)), None)
    data_block = build_data(video)
    reusable = build_reusable(hooks, copies, quotes)

    skeleton = build_skeleton(
        segments, sentences_by_seg, duration_ms=duration_ms
    )
    structure_unformed = bool(skeleton) and all(b.get("role") == "未成型" for b in skeleton)
    hook = build_hook(
        sentences,
        shots,
        hook_type=(hooks[0].hook_type if hooks else None),
        hook_pattern=(hooks[0].sentence_pattern if hooks else None),
    )
    pacing = build_pacing(shots, duration_ms=duration_ms)

    verdict = {
        "one_liner": str((script.summary or script.core_idea) or "") if script else "",
        "genre": str((script.category if script else "") or ""),
        "audience": str((script.target_audience if script else "") or ""),
        "duration": fmt_duration(duration_ms),
        "turns": len(turns),
        "emotion_peak": (
            {"at": fmt_ms(peak.start_ms), "ms": int(peak.start_ms or 0), "line": str(peak.quote or "")}
            if peak is not None
            else None
        ),
        "sentence_count": len(sentences),
        "segment_count": len(segments),
    }

    return {
        "analysis_id": str(job.id),
        "status": job.status,
        "video": (
            {
                "id": str(video.id),
                "title": str(video.title or ""),
                "platform": str(video.platform or ""),
                "author": str(video.author_name or ""),
                "cover": str(video.cover_url or ""),
                "duration_ms": duration_ms,
                "duration": fmt_duration(duration_ms),
            }
            if video is not None
            else None
        ),
        "verdict": verdict,
        "hook": hook,
        "skeleton": skeleton,
        "pacing": pacing,
        "reusable": reusable,
        "data": data_block,
        "gaps": (
            (
                [
                    f"结构未成型：L3 把整片切成 {len(segments)} 段但只有一个角色，"
                    "下面是按时间均分的机械分段；这条要重切段才有可抄的骨架"
                ]
                if structure_unformed
                else []
            )
            + build_gaps(
                segments=segments,
                sentences=sentences,
                shots=shots,
                data_block=data_block,
                reusable=reusable,
            )
        ),
        "internal": build_internal(job.evidence),
        "share_line": _share_line(hook, skeleton, pacing),
    }


def _share_line(hook: dict[str, Any], skeleton: list[dict[str, Any]], pacing: dict[str, Any]) -> str:
    """一句话带走版：发群里/贴周报用的那种。"""
    parts: list[str] = []
    if hook.get("quote"):
        parts.append(f'钩子（{hook.get("hook_type")}）：「{hook["quote"][:40]}」')
    if skeleton:
        chain = " → ".join(str(b["role"] or "-") for b in skeleton)
        parts.append(f"结构：{chain}")
    if pacing.get("has_data") and pacing.get("reliable", True):
        parts.append(f"节奏：平均镜头 {pacing['avg_shot']}，{pacing['pace_label']}")
    return "；".join(parts)