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
    if s.get("core_idea"):
        lines.append(_cut(str(s["core_idea"]), 140) or str(s["core_idea"]).strip())
        lines.append("")
    curve = d.get("curve") or {}
    rhythm: list[str] = []
    if curve.get("peak_count") is not None or curve.get("valley_count") is not None:
        bits = []
        if curve.get("peak_count") is not None:
            bits.append(f"{curve['peak_count']} 个相对高点")
        if curve.get("valley_count") is not None:
            bits.append(f"{curve['valley_count']} 个相对低点")
        rhythm.append("强度曲线（定长采样，非句级）" + "／".join(bits))
    if curve.get("peak_position_ratio") is not None:
        rhythm.append(f"最靠前的峰落在全片 {round(float(curve['peak_position_ratio']) * 100, 1)}%")
    if curve.get("shape"):
        rhythm.append(f"整体形态偏「{curve['shape']}」")
    rhythm.append(f"共 {len(sentences)} 句、{len(segments)} 段")
    lines.append("节奏：" + "，".join(rhythm))
    lines.append("")

    # ── 第二层：五个关键位置。表格只在这一段用，因为这里就是查表用法。
    pool = [
        row for row in sentences
        if (row.get("is_hook") or row.get("is_turn") or row.get("is_peak"))
        and not _looks_broken(row.get("quote"))
    ]
    if not pool:
        pool = [row for row in sentences if not _looks_broken(row.get("quote"))]
    pool.sort(key=lambda r: r.get("start_ms") or 0)
    # 沿时间等距抽样，保证「关键位置」真的铺满全片，而不是只在开头堆六条。
    if len(pool) > 6:
        step = len(pool) / 6
        picks = [pool[min(int(i * step), len(pool) - 1)] for i in range(6)]
    else:
        picks = list(pool)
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

    # ── 第三层：时间线。段落标题在库里常年为空、类型统一，只能按时间与首句交代。
    if segments:
        lines.append("## 时间线")
        lines.append("")
        lines.append("| 时间 | 这段第一句 | 句数 |")
        lines.append("|---|---|---|")
        assigned: list[int] = []
        for seg in segments:
            start = seg.get("start_ms")
            members = [
                x for x in sentences
                if start is not None
                and (x.get("start_ms") or 0) >= start
                and (seg.get("end_ms") is None or (x.get("start_ms") or 0) < seg["end_ms"])
            ]
            assigned.extend(m["seq"] for m in members)
            clean = [m for m in members if not _looks_broken(m.get("quote"))]
            first = clean[0] if clean else None
            quote = _cut(first.get("quote"), 30) if first else "（转写残缺，不可引用）"
            lines.append(
                f"| {_mmss(seg.get('start_ms'))}–{_mmss(seg.get('end_ms'))} "
                f"| 「{quote}」 | {len(members)} |"
            )
        lines.append("")
        gaps = []
        for a, b in zip(segments, segments[1:]):
            if a.get("end_ms") is not None and b.get("start_ms") is not None:
                gap = b["start_ms"] - a["end_ms"]
                if gap > 10000:
                    gaps.append((a["end_ms"], gap))
        if gaps:
            gaps.sort(key=lambda g: -g[1])
            head = "；".join(f"{_mmss(t)} 后 {round(g / 1000)} 秒无归属段" for t, g in gaps[:3])
            lines.append(f"分段之间有 {len(gaps)} 处超过 10 秒的空隙（{head}），这些区间的句子落在段外。")
            lines.append("")

    if turns:
        lines.append("## 转折点")
        lines.append("")
        for t in turns:
            note = str(t.get("note") or "").strip()
            lines.append(
                f"- {_mmss(t.get('t_ms'))}　{t.get('turn_type') or '转折'}"
                + (f"：{_cut(note, 50)}" if note else "")
            )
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
        lines.append("## 工具自评原文")
        lines.append("")
        lines.append(str(s["self_review"]).strip())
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
