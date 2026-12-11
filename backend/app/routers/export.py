"""拆解报告导出：把一条拆解导出成能直接交给下游的 Markdown / CSV / JSON。

定位依据：帧间的输出是「拆片报告」而不是「片子」。报告必须能被别人接走，
所以这里不做任何二次加工，只把库里已有的证据（时间码 + 原话 + 功能 + 置信）
按可读顺序拼出来，并在末尾保留自评与「未经独立验证」声明。
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session

router = APIRouter()

# 元素表白名单：element_table 字段的值 -> (表名, 展示标题列, 说明列)
_ELEMENT_TABLES: dict[str, tuple[str, str, str]] = {
    "lib_topic": ("lib_topic", "name", "angle"),
    "lib_hook": ("lib_hook", "name", "sentence_pattern"),
    "lib_method": ("lib_method", "name", "mechanism"),
    "lib_quote": ("lib_quote", "text", "structure"),
}


def _mmss(ms: int | None) -> str:
    if ms is None or ms < 0:
        return "--:--"
    s = int(ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def _fmt_dur(ms: int | None) -> str:
    if not ms:
        return "未知"
    s = int(ms) // 1000
    return f"{s // 60}:{s % 60:02d}"


async def _load(db: AsyncSession, script_id: str) -> dict[str, Any]:
    row = (
        await db.execute(
            text(
                "SELECT id, video_id, title, platform, duration_ms, core_idea, summary, "
                "target_audience, content_trend, self_review, quality_score, sentence_count, "
                "status, created_at FROM script_script WHERE id = :sid"
            ),
            {"sid": script_id},
        )
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="拆解不存在")

    head = dict(row._mapping)

    video = None
    if head.get("video_id"):
        v = (
            await db.execute(
                text(
                    "SELECT title, platform, author_name, duration_ms, url FROM videos WHERE id = :vid"
                ),
                {"vid": head["video_id"]},
            )
        ).fetchone()
        if v:
            video = dict(v._mapping)

    sentences = [
        dict(r._mapping)
        for r in (
            await db.execute(
                text(
                    "SELECT seq, quote, start_ms, end_ms, sentence_function, function_reason, "
                    "emotion_intensity, is_hook, is_turn, is_peak, confidence, editing_note "
                    "FROM script_sentence WHERE script_id = :sid ORDER BY seq"
                ),
                {"sid": script_id},
            )
        ).fetchall()
    ]

    curve = (
        await db.execute(
            text(
                "SELECT peak_position_ratio, peak_count, valley_count, baseline_intensity, shape, "
                "series_min, series_max, sample_interval_ms, duration_ms "
                "FROM script_emotion_curve WHERE script_id = :sid LIMIT 1"
            ),
            {"sid": script_id},
        )
    ).fetchone()

    turns = [
        dict(r._mapping)
        for r in (
            await db.execute(
                text(
                    "SELECT seq, turn_type, t_ms, intensity, note FROM script_turn_point "
                    "WHERE script_id = :sid ORDER BY seq"
                ),
                {"sid": script_id},
            )
        ).fetchall()
    ]

    segments = [
        dict(r._mapping)
        for r in (
            await db.execute(
                text(
                    "SELECT seq, seg_type, title, start_ms, end_ms, purpose, summary, hook_point, "
                    "payoff_point FROM script_segment WHERE script_id = :sid ORDER BY seq"
                ),
                {"sid": script_id},
            )
        ).fetchall()
    ]

    elements = await _load_elements(db, script_id)

    return {
        "script": head,
        "video": video,
        "sentences": sentences,
        "curve": dict(curve._mapping) if curve else None,
        "turn_points": turns,
        "segments": segments,
        "elements": elements,
    }


async def _load_elements(db: AsyncSession, script_id: str) -> list[dict[str, Any]]:
    """按 ref_element_source 回查元素卡本体，只取能给人读的字段。"""
    refs = (
        await db.execute(
            text(
                "SELECT element_table, element_id FROM ref_element_source "
                "WHERE source_script_id = :sid"
            ),
            {"sid": script_id},
        )
    ).fetchall()

    grouped: dict[str, list[str]] = {}
    for r in refs:
        table = (r.element_table or "").strip()
        if table in _ELEMENT_TABLES:
            grouped.setdefault(table, []).append(r.element_id)

    out: list[dict[str, Any]] = []
    for table, ids in grouped.items():
        tname, title_col, desc_col = _ELEMENT_TABLES[table]
        placeholders = ",".join(f":i{i}" for i in range(len(ids)))
        params = {f"i{i}": v for i, v in enumerate(ids)}
        rows = (
            await db.execute(
                text(
                    f"SELECT id, {title_col} AS title, {desc_col} AS desc FROM {tname} "
                    f"WHERE id IN ({placeholders})"
                ),
                params,
            )
        ).fetchall()
        for row in rows:
            out.append(
                {
                    "kind": table.replace("lib_", ""),
                    "title": (row.title or "").strip(),
                    "desc": (row.desc or "").strip(),
                }
            )
    return out


def _cut(text: str | None, n: int = 40) -> str:
    """按句读截断，不把句子砍成半截。宁可短，不要半句话。"""
    t = (text or "").strip()
    if not t:
        return ""
    for sep in ("。", "；", "！", "？"):
        head = t.split(sep)[0]
        if 6 <= len(head) <= n:
            return head + sep
    if len(t) <= n:
        return t
    head = t[:n]
    idx = max(head.rfind("，"), head.rfind("、"))
    if idx >= 10:
        return head[:idx]
    return head + "…"


_UNITS = (
    "尼特", "nit", "Hz", "hz", "赫兹", "毫秒", "ms", "英寸", "寸", "万", "亿",
    "%", "％", "dB", "分贝", "倍", "档", "台", "款", "元", "克", "毫米", "mm",
)


def _review_flag(raw: Any) -> str:
    """取机器自检的 flag（flagged / pass …）。解析不了就当空，不阻塞导出。"""
    text = str(raw or "").strip()
    if not text.startswith("{"):
        return ""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    return str(obj.get("flag") or "").strip().lower()


def _verifiable_points(
    sentences: list[dict[str, Any]], *, limit: int = 5
) -> list[dict[str, Any]]:
    """挑「能对视频逐句核对」的口播原句：带具体数值 + 单位，且原句没坏。

    摘要不可信时用它顶上。不生成任何新描述，只搬运原话和时间码——
    这是报告里唯一能反查的一手数据。
    """
    cands: list[tuple[int, dict[str, Any]]] = []
    for row in sentences:
        quote = str(row.get("quote") or "").strip()
        if not quote or _looks_broken(quote):
            continue
        hits = sum(1 for u in _UNITS if u in quote)
        if not hits or not any(ch.isdigit() for ch in quote):
            continue
        cands.append((hits, row))
    if not cands:
        return []
    cands.sort(key=lambda x: x[1].get("start_ms") or 0)
    total = len(cands)
    buckets = min(limit, total)
    picks: list[dict[str, Any]] = []
    for i in range(buckets):
        lo = int(i * total / buckets)
        hi = max(lo + 1, int((i + 1) * total / buckets))
        window = cands[lo:hi]
        best = max(window, key=lambda x: (x[0], -len(str(x[1].get("quote") or ""))))
        picks.append(best[1])
    return picks


def _looks_broken(quote: str | None) -> bool:
    """转写乱码/残缺检测：混入替换符或大量非中日韩字符就判为不可引用。"""
    q = (quote or "").strip()
    if len(q) < 2:
        return True
    if "\ufffd" in q:
        return True
    keep = "，。！？、；：“”‘’（）—…　"
    weird = sum(1 for ch in q if not ("\u4e00" <= ch <= "\u9fff" or ch.isascii() or ch in keep))
    return weird / len(q) > 0.15



_CTA_WORDS = ("评论区", "关注", "点赞", "一键三连", "下期", "购买", "链接", "下单", "转发", "收藏")


def _stage_type(
    members: list[dict[str, Any]],
    *,
    is_first: bool = False,
    global_turn_ratio: float = 0.0,
    global_avg_intensity: float = 0.0,
    seg_votes: list[tuple[str, int]] | None = None,
) -> str:
    """阶段级类型判定：阶段有二三十句，按比例判比在碎段上判靠谱。

    阈值走「相对全片」而不是写死常数：转折密度要显著高于全片平均才算转折，
    否则一部片子里转折句本来就多时，每个阶段都会被标成转折。

    seg_votes 是组内库段的（seg_type, 句数）票数：新链路里模型已经给出段类型，
    聚合阶段不该把它丢掉；某类占到本组句数四成以上就直接认它，否则再走句级判定。
    """
    if seg_votes:
        total_votes = sum(n for _, n in seg_votes) or 1
        tally: dict[str, int] = {}
        for name, n in seg_votes:
            if name in ("钩子", "转折", "冲突", "高潮", "CTA"):
                tally[name] = tally.get(name, 0) + n
        # 类型跟着「讲得最多的那类」走，和标题口径一致，避免出现「CTA」配转折标题。
        if is_first and tally.get("钩子"):
            return "钩子"
        if tally:
            priority = {"CTA": 0, "转折": 1, "冲突": 2, "高潮": 3, "钩子": 4}
            top = max(tally.items(), key=lambda kv: (kv[1], -priority.get(kv[0], 9)))
            if top[1] / total_votes >= 0.4:
                return top[0]
    sents = [
        m for m in members
        if (m.get("quote") or "").strip() and not _looks_broken(m.get("quote"))
    ]
    if len(sents) < 3:
        # 句数太少时，强度/比例都不可信，不硬判类型。
        return "铺垫"
    n = len(sents)
    if is_first and any(m.get("is_hook") for m in sents):
        return "钩子"
    cta = sum(
        1 for m in sents if any(w in str(m.get("quote")) for w in _CTA_WORDS)
    )
    if cta / n >= 0.3:
        return "CTA"
    turn_ratio = sum(1 for m in sents if m.get("is_turn")) / n
    if turn_ratio >= max(0.2, global_turn_ratio * 1.6):
        return "转折"
    vals = [
        float(m["emotion_intensity"])
        for m in sents
        if m.get("emotion_intensity") not in (None, "")
    ]
    if vals:
        avg = sum(vals) / len(vals)
        if avg >= max(6.0, global_avg_intensity * 1.15):
            return "高潮"
    plain = sum(1 for m in sents if str(m.get("sentence_function") or "") == "铺垫")
    if plain / n >= 0.5:
        return "铺垫"
    return "干货"


def _group_stages(
    segments: list[dict[str, Any]],
    sentences: list[dict[str, Any]],
    target: int = 7,
) -> list[dict[str, Any]]:
    """把库里的细段聚合成 5~8 个叙事阶段。

    库里段落是按口播停顿切的，细的时候能到 39 段，直接铺成表没人读。
    这里只做展示层聚合，不改数据：按长停顿或句数配额切组，每组给一个阶段类型。
    """
    if not segments:
        return []
    total = len(sentences) or len(segments)
    quota = max(3, round(total / max(target, 1)))
    # 全片基准：类型判定用相对阈值，避免一部片子里转折句多时人人都是转折。
    _valid = [x for x in sentences if not _looks_broken(x.get("quote"))]
    g_turn = (
        sum(1 for x in _valid if x.get("is_turn")) / len(_valid) if _valid else 0.0
    )
    _ints = [
        float(x["emotion_intensity"])
        for x in _valid
        if x.get("emotion_intensity") not in (None, "")
    ]
    g_int = sum(_ints) / len(_ints) if _ints else 0.0

    groups: list[dict[str, Any]] = []
    cur: dict[str, Any] = {
        "seg_types": [],
        "votes": [],
        "titles": [],
        "start_ms": segments[0].get("start_ms"),
        "end_ms": segments[0].get("end_ms"),
        "sentences": [],
    }
    prev_end: int | None = None

    def _flush() -> None:
        nonlocal cur
        if not cur["seg_types"]:
            return
        dominant = _stage_type(
            cur["sentences"],
            is_first=not groups,
            global_turn_ratio=g_turn,
            global_avg_intensity=g_int,
            seg_votes=cur["votes"],
        )
        # 主题优先用库段标题（新链路模型给的是「高分高刷是数字游戏吗」这类概括），
        # 标题缺失时才退回首句引用——首句只是原文，不是概括。
        title = ""
        for title_text, weight in sorted(cur["titles"], key=lambda x: -x[1]):
            if not title_text or _looks_broken(title_text):
                continue
            title = title_text.strip().strip("「」“”").rstrip("。！？，、；：")
            if title:
                break
        quote = ""
        for sent in cur["sentences"]:
            if not _looks_broken(sent.get("quote")):
                quote = _cut(sent.get("quote"), 24)
                break
        if not cur["sentences"]:
            quote = "（画面段，无口播）"
        elif not quote:
            quote = "（转写残缺，不可引用）"
        groups.append(
            {
                "type": dominant,
                "start_ms": cur["start_ms"],
                "end_ms": cur["end_ms"],
                "title": title,
                "quote": quote,
                "count": len(cur["sentences"]),
            }
        )
        cur = {
            "seg_types": [],
            "votes": [],
            "titles": [],
            "start_ms": None,
            "end_ms": None,
            "sentences": [],
        }

    for seg in segments:
        start = seg.get("start_ms")
        end = seg.get("end_ms")
        members = [
            x for x in sentences
            if start is not None
            and (x.get("start_ms") or 0) >= start
            and (end is None or (x.get("start_ms") or 0) < end)
        ]
        gap = None
        if prev_end is not None and start is not None:
            gap = start - prev_end
        if cur["seg_types"] and (
            len(cur["sentences"]) >= quota or (gap is not None and gap > 8000)
        ):
            _flush()
        if not cur["seg_types"]:
            cur["start_ms"] = start
        seg_type = str(seg.get("seg_type") or "").strip()
        cur["seg_types"].append(seg_type)
        cur["votes"].append((seg_type, len(members)))
        seg_title = str(seg.get("title") or "").strip()
        if seg_title:
            cur["titles"].append((seg_title, len(members)))
        cur["end_ms"] = end if end is not None else cur["end_ms"]
        cur["sentences"].extend(members)
        prev_end = end if end is not None else prev_end
    _flush()
    return groups


def _render_md(d: dict[str, Any], script_id: str) -> str:
    s = d["script"]
    v = d.get("video") or {}
    title = (v.get("title") or s.get("title") or "(无标题)").strip()
    platform = (v.get("platform") or s.get("platform") or "").strip() or "未知平台"
    author = (v.get("author_name") or "").strip() or "未知作者"
    sentences = d.get("sentences") or []
    segments = d.get("segments") or []
    turns = d.get("turn_points") or []
    elements = d.get("elements") or []
    broken = [x for x in sentences if _looks_broken(x.get("quote"))]

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(
        f"{platform} · 时长 {_fmt_dur(v.get('duration_ms') or s.get('duration_ms'))}"
        f" · {author} · 拆解于 {str(s.get('created_at') or '')[:19]}"
    )
    lines.append("")

    # ── 第一层：三十秒看完。只放读者真正要的两件事：这片子干了什么、节奏长什么样。
    lines.append("## 三十秒看完")
    lines.append("")
    _flag = _review_flag(s.get("self_review"))
    if _flag in ("flagged", "fail", "failed", "bad") and sentences:
        # 摘要是模型归纳，自检 flagged 时它本身不可信（实测出现过编造型号与联合研发归因）。
        # 这种情况下宁可不给摘要，只给能从视频里直接核对的口播原句。
        points = _verifiable_points(sentences, limit=5)
        lines.append("**这次没给摘要。** 机器自检把本篇标为 flagged（见文末），摘要里的型号与归因"
                     "有编造风险，不作为可信内容输出。")
        lines.append("")
        if points:
            lines.append(f"下面只列片中口播能逐句对视频核对的原句（全片 {len(sentences)} 句里挑 {len(points)} 条带具体数值的）：")
            lines.append("")
            for row in points:
                lines.append(
                    f"- {_mmss(row.get('start_ms'))}　「{_cut(str(row.get('quote') or ''), 40).rstrip('。；')}」"
                )
            lines.append("")
    elif s.get("core_idea"):
        lines.append(_cut(str(s["core_idea"]), 140) or str(s["core_idea"]).strip())
        lines.append("")
    curve = d.get("curve") or {}
    rhythm: list[str] = []
    _dur_s = (v.get("duration_ms") or s.get("duration_ms") or 0) / 1000
    if curve.get("peak_count") is not None or curve.get("valley_count") is not None:
        bits = []
        for key, label, unit in (
            ("peak_count", "高点", "个高点"),
            ("valley_count", "低点", "个低点"),
        ):
            n = curve.get(key)
            if n is None:
                continue
            if n and _dur_s:
                bits.append(f"{n} {unit}（约每 {_dur_s / n:.0f} 秒一个）")
            else:
                bits.append(f"{n} {unit}")
        rhythm.append("强度曲线（定长采样，含逐句抖动，只看趋势）" + "／".join(bits))
    ratio = curve.get("peak_position_ratio")
    if ratio is not None and 0.03 <= float(ratio) <= 0.97:
        rhythm.append(f"第一个明显高点在全片 {round(float(ratio) * 100)}% 处")
    if curve.get("shape"):
        rhythm.append(f"整体形态偏「{curve['shape']}」")
    rhythm.append(f"共 {len(sentences)} 句、{len(segments)} 段")
    lines.append("节奏：" + "，".join(rhythm))
    lines.append("")

    # ── 第二层：五个关键位置。表格只在这一段用，因为这里就是查表用法。
    # 抽样规则：把全片按时间切成等宽窗口，每窗挑一句最有信息量的（转折 > 钩子 > 峰），
    # 窗内没有标记句时退到窗口中间那句。这样既铺满全片，又不会永远抓到 0:00 开场句。
    _usable = [
        row for row in sentences
        if not _looks_broken(row.get("quote"))
        and len(str(row.get("quote") or "").replace(" ", "")) >= 6
    ]
    if not _usable:
        _usable = [row for row in sentences if not _looks_broken(row.get("quote"))]
    _usable.sort(key=lambda r: r.get("start_ms") or 0)
    picks: list[dict[str, Any]] = []
    if _usable:
        span = max(1, len(_usable))
        buckets = min(6, span)
        for i in range(buckets):
            lo = int(i * span / buckets)
            hi = max(lo + 1, int((i + 1) * span / buckets))
            window = _usable[lo:hi]
            marked = [x for x in window if x.get("is_turn") or x.get("is_hook") or x.get("is_peak")]
            ranked = sorted(
                marked or window,
                key=lambda x: (
                    0 if x.get("is_turn") else 1 if x.get("is_hook") else 2,
                    -(float(x.get("emotion_intensity") or 0)),
                ),
            )
            picks.append(ranked[0])
    seen: set[str] = set()
    dedup: list[dict[str, Any]] = []
    for row in picks:
        key = str(row.get("start_ms"))
        if key in seen:
            continue
        seen.add(key)
        dedup.append(row)
    picks = dedup
    if picks:
        lines.append(f"## 关键位置（{len(picks)} 处）")
        lines.append("")
        lines.append("| 时间 | 原话 | 它在这里干什么 |")
        lines.append("|---|---|---|")
        for row in picks:
            quote = str(row.get("quote") or "").replace("|", "｜").replace("\n", " ").strip()
            q_cut, w_cut = _cut(quote, 26), _cut(row.get("function_reason"), 40)
            lines.append(f"| {_mmss(row.get('start_ms'))} | 「{q_cut}」 | {w_cut or '-'} |")
        lines.append("")

    # ── 第三层：结构。库里段落可能细到几十段，先聚合成阶段再摆出来。
    if segments:
        stages = _group_stages(segments, sentences)
        if stages:
            lines.append("## 结构")
            lines.append("")
            if len(stages) < len(segments):
                lines.append(
                    f"库里切了 {len(segments)} 段，按长停顿与句数配额合并为 {len(stages)} 个阶段。"
                )
                lines.append("")
            lines.append("| 时间 | 阶段 | 这段在讲什么 | 句数 |")
            lines.append("|---|---|---|---|")
            for g in stages:
                if g.get("title"):
                    what = g["title"]
                elif g.get("quote", "").startswith("（"):
                    what = g["quote"]
                else:
                    what = f"「{g['quote'].rstrip('。；')}」"
                what = what.replace("|", "｜")
                lines.append(
                    f"| {_mmss(g['start_ms'])}–{_mmss(g['end_ms'])} | {g['type']} "
                    f"| {_cut(what, 30)} | {g['count']} |"
                )
            lines.append("")

    if turns:
        lines.append("## 转折点")
        lines.append("")
        # 峰/谷是曲线抖动，信息量低；先摆有语义的转折（反转/悬念/冲突），峰谷只在兜底时出。
        semantic = [t for t in turns if str(t.get("turn_type") or "") not in ("峰", "谷")]
        shown = (semantic or list(turns))[:5]
        for t in shown:
            note = str(t.get("note") or "").strip()
            lines.append(
                f"- {_mmss(t.get('t_ms'))}　{t.get('turn_type') or '转折'}"
                + (f"：{_cut(note, 60)}" if note else "")
            )
        rest = [t for t in turns if t not in shown and str(t.get("turn_type") or "") in ("峰", "谷")]
        if rest and semantic:
            dens = "、".join(_mmss(t.get("t_ms")) for t in rest[:6])
            lines.append(f"- 另有 {len(rest)} 处曲线峰/谷（{dens}…），属采样抖动，不作结论")
        lines.append("")

    # ── 第四层：能直接用的元素。只要标题 + 一句人话，不要整段机制说明。
    if elements:
        show = elements[:5]
        lines.append(f"## 能直接用的元素（{len(elements)} 张，列前 {len(show)}）")
        lines.append("")
        for e in show:
            desc = _cut(e.get("desc"), 56)
            lines.append(f"- **[{e.get('kind')}] {e.get('title')}**" + (f"　{desc}" if desc else ""))
        lines.append("")

    # ── 第五层：这份报告哪里不可靠。把缺陷写在前面，比藏起来有用。
    lines.append("## 这份报告哪里不可靠")
    lines.append("")
    lines.append("- 关键句的「它在这里干什么」是模型判断，不是原作者的说法；")
    lines.append("- 情绪强度来自音频能量与转写语义的合成，不是观众的真实反应；")
    lines.append("- 「原话」是语音转写原文，专有名词、品牌名可能有同音误差，引用前建议对一遍视频；")
    if broken:
        sample = "、".join(f"「{str(b.get('quote'))[:12]}」" for b in broken[:2])
        lines.append(f"- 转写有 {len(broken)} 句疑似乱码或残缺（如 {sample}），引用前请对一遍视频；")
    if s.get("quality_score") is not None:
        lines.append(
            f"- 成稿分 {s['quality_score']} 是流程内部打分，没有外部验证，也没有跨片子可比性，"
            "不用于区分好坏；判断质量只看上面的关键位置是否成立；"
        )
    lines.append("")

    # ── 附录：逐句全表。默认折叠，给要逐句核的人。
    if sentences:
        lines.append("<details>")
        lines.append(f"<summary>附录：逐句全表（{len(sentences)} 句，带时间码）</summary>")
        lines.append("")
        lines.append("| # | 时间 | 原话 | 功能 | 标记 |")
        lines.append("|---|---|---|---|---|")
        for row in sentences:
            marks = []
            if row.get("is_hook"):
                marks.append("钩")
            if row.get("is_turn"):
                marks.append("转")
            if row.get("is_peak"):
                marks.append("峰")
            quote = str(row.get("quote") or "").replace("|", "｜").replace("\n", " ").strip()
            func = str(row.get("sentence_function") or "").replace("|", "｜").strip()
            lines.append(
                f"| {row.get('seq')} | {_mmss(row.get('start_ms'))} | {quote} | {func} "
                f"| {'/'.join(marks) or '-'} |"
            )
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if s.get("self_review"):
        lines.append("## 机器自检（流程内自检，不是外部评审）")
        lines.append("")
        raw = str(s["self_review"]).strip()
        parsed: dict[str, Any] | None = None
        try:
            obj = json.loads(raw) if raw.startswith("{") else None
            parsed = obj if isinstance(obj, dict) else None
        except (ValueError, TypeError):
            parsed = None
        if parsed:
            verdict = str(parsed.get("verdict") or "").strip()
            issues = [str(x).strip() for x in (parsed.get("issues") or []) if str(x).strip()]
            flag = str(parsed.get("flag") or "").strip()
            if verdict:
                lines.append(f"- 自检结论：{_cut(verdict, 90)}")
            for item in issues[:3]:
                lines.append(f"- 自检问题：{_cut(item, 90)}")
            if flag in ("flagged", "fail", "bad") and s.get("quality_score") is not None:
                lines.append(
                    f"- 注意：流程内打分 {s['quality_score']} 与上面的自检结论不一致，"
                    "说明该分数不可信，只当流水线状态看；"
                )
        else:
            lines.append(_cut(raw, 200) or raw)
        lines.append("")

    lines.append("> 缺失项按「未采集」留空，不做估算。逐句表是唯一一手数据，其余段落都是对它的归纳。")
    lines.append("")
    lines.append(f"<!-- frames script_id={script_id} -->")
    return "\n".join(lines)


def _render_csv(d: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "seq",
            "start",
            "end",
            "quote",
            "sentence_function",
            "function_reason",
            "emotion_intensity",
            "is_hook",
            "is_turn",
            "is_peak",
            "confidence",
            "editing_note",
        ]
    )
    for r in d.get("sentences") or []:
        w.writerow(
            [
                r.get("seq"),
                _mmss(r.get("start_ms")),
                _mmss(r.get("end_ms")),
                (r.get("quote") or "").replace("\n", " "),
                r.get("sentence_function") or "",
                (str(r.get("function_reason") or "")[:80] + ("…" if len(str(r.get("function_reason") or "")) > 80 else "")),
                r.get("emotion_intensity"),
                int(bool(r.get("is_hook"))),
                int(bool(r.get("is_turn"))),
                int(bool(r.get("is_peak"))),
                r.get("confidence"),
                r.get("editing_note") or "",
            ]
        )
    return buf.getvalue()


async def _resolve_script_id(db: AsyncSession, ident: str) -> str:
    """前端拿到的是拆解任务 id（breakdown_jobs.id），不是 script 主键。

    两种都能接：先按 script_script.id 认，认不出再按 breakdown_jobs.script_id 翻。
    """
    row = (
        await db.execute(text("SELECT id FROM script_script WHERE id = :i"), {"i": ident})
    ).fetchone()
    if row:
        return str(row[0])
    row = (
        await db.execute(
            text("SELECT script_id, video_id FROM breakdown_jobs WHERE id = :i"), {"i": ident}
        )
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    # 老任务行 script_id 为空：按 video 回落到最近一次脚本
    if row and row[1]:
        latest = (
            await db.execute(
                text(
                    "SELECT id FROM script_script WHERE video_id = :v "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"v": row[1]},
            )
        ).fetchone()
        if latest and latest[0]:
            return str(latest[0])
    raise HTTPException(status_code=404, detail="拆解不存在或尚未产出脚本")


@router.get("/api/scripts/{script_id}/export")
async def export_script(
    script_id: str,
    format: Literal["md", "csv", "json"] = Query(default="md"),
    db: AsyncSession = Depends(get_session),
):
    data = await _load(db, script_id)
    s = data["script"]
    v = data.get("video") or {}
    plat = (v.get("platform") or s.get("platform") or "frames").lower()
    raw_title = (v.get("title") or s.get("title") or "report").strip()
    stamp = str(s.get("created_at") or "")[:10].replace("-", "")
    clean_title = raw_title.replace("…", "").replace("...", "").strip(" .·-")
    base = f"{plat}-{clean_title[:12]}-{stamp}".replace("/", "_").replace(" ", "")

    if format == "md":
        body = _render_md(data, script_id)
        media, charset, ext = "text/markdown; charset=utf-8", "utf-8", "md"
    elif format == "csv":
        body = _render_csv(data)
        media, charset, ext = "text/csv; charset=utf-8", "utf-8", "csv"
    else:
        body = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        media, charset, ext = "application/json; charset=utf-8", "utf-8", "json"

    filename = f"{base}.{ext}"
    from urllib.parse import quote

    disposition = (
        f'attachment; filename="report.{ext}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    # CSV 加 BOM，Excel 打开不乱码
    payload = ("\ufeff" + body).encode(charset) if ext == "csv" else body.encode(charset)
    return Response(
        content=payload,
        media_type=media,
        headers={"Content-Disposition": disposition},
    )

@router.get("/api/analyses/{analysis_id}/export")
async def export_analysis(
    analysis_id: str,
    format: Literal["md", "csv", "json"] = Query(default="md"),
    db: AsyncSession = Depends(get_session),
):
    """按拆解任务 id 导出（前端详情页用的就是这个）。"""
    script_id = await _resolve_script_id(db, analysis_id)
    return await export_script(script_id=script_id, format=format, db=db)
