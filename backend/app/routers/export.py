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


def _render_md(d: dict[str, Any], script_id: str) -> str:
    s = d["script"]
    v = d.get("video") or {}
    title = (v.get("title") or s.get("title") or "(无标题)").strip()
    platform = (v.get("platform") or s.get("platform") or "").strip() or "未知平台"
    author = (v.get("author_name") or "").strip() or "未知作者"

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(
        f"{platform} · 时长 {_fmt_dur(v.get('duration_ms') or s.get('duration_ms'))}"
        f" · {author} · 拆解于 {str(s.get('created_at') or '')[:19]}"
    )
    lines.append("")

    if s.get("core_idea"):
        lines.append("## 一句话")
        lines.append("")
        lines.append(str(s["core_idea"]).strip())
        lines.append("")

    curve = d.get("curve")
    if curve:
        parts = []
        if curve.get("peak_position_ratio") is not None:
            parts.append(f"峰值落点 {round(float(curve['peak_position_ratio']) * 100, 1)}%")
        if curve.get("peak_count") is not None:
            parts.append(f"峰 {curve['peak_count']} 个")
        if curve.get("valley_count") is not None:
            parts.append(f"谷 {curve['valley_count']} 个")
        if curve.get("baseline_intensity") is not None:
            parts.append(f"基准强度 {curve['baseline_intensity']}")
        if curve.get("shape"):
            parts.append(f"形态 {curve['shape']}")
        if parts:
            lines.append("## 节奏")
            lines.append("")
            lines.append("｜".join(parts))
            lines.append("")

    sentences = d.get("sentences") or []
    if sentences:
        lines.append(f"## 逐句（{len(sentences)} 句，带时间码）")
        lines.append("")
        lines.append("| # | 时间 | 原话 | 功能 | 强度 | 标记 | 置信 |")
        lines.append("|---|---|---|---|---|---|---|")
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
            conf = row.get("confidence")
            conf_s = f"{conf}" if conf is not None and conf != "" else "-"
            lines.append(
                f"| {row.get('seq')} | {_mmss(row.get('start_ms'))} | {quote} | {func} "
                f"| {row.get('emotion_intensity') if row.get('emotion_intensity') is not None else '-'} "
                f"| {'/'.join(marks) or '-'} | {conf_s} |"
            )
        lines.append("")

    turns = d.get("turn_points") or []
    if turns:
        lines.append("## 转折点")
        lines.append("")
        for t in turns:
            note = str(t.get("note") or "").strip()
            lines.append(
                f"- {_mmss(t.get('t_ms'))}　{t.get('turn_type') or '转折'}"
                + (f"：{note}" if note else "")
            )
        lines.append("")

    segs = d.get("segments") or []
    if segs:
        lines.append("## 段落")
        lines.append("")
        for seg in segs:
            head = f"{seg.get('seq')}. {seg.get('title') or seg.get('seg_type') or ''}"
            lines.append(f"**{head}**　{_mmss(seg.get('start_ms'))}–{_mmss(seg.get('end_ms'))}")
            if seg.get("purpose"):
                lines.append(f"- 作用：{seg['purpose']}")
            if seg.get("summary"):
                summary = str(seg["summary"]).strip()
                if len(summary) > 140:
                    summary = summary[:140] + "…"
                lines.append(f"- 内容：{summary}")
            lines.append("")

    elements = d.get("elements") or []
    if elements:
        lines.append(f"## 元素（{len(elements)} 张）")
        lines.append("")
        for e in elements:
            desc = e.get("desc") or ""
            if len(desc) > 120:
                desc = desc[:120] + "…"
            lines.append(f"- **[{e.get('kind')}] {e.get('title')}**" + (f"　{desc}" if desc else ""))
        lines.append("")

    lines.append("## 自评")
    lines.append("")
    if s.get("quality_score") is not None:
        lines.append(f"成稿分 {s['quality_score']}（自评）")
        lines.append("")
    if s.get("self_review"):
        lines.append(str(s["self_review"]).strip())
        lines.append("")
    lines.append("> 本报告中的分数为自评，未经独立验证；缺失项按「未采集」留空，不做估算。")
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
