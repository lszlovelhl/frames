"""留出集评测：用人工标注当基准，算回看窗口的召回与精度。

用法：
    cd backend && .venv/bin/python scripts/eval_holdout.py
    cd backend && .venv/bin/python scripts/eval_holdout.py --tolerance 2000
    cd backend && .venv/bin/python scripts/eval_holdout.py --video dbf3f15b

口径：
- 召回 = 标注点落在某个窗口 ±容差内的比例。低 = 该看的地方没看。
- 精度 = 窗口里至少有一个标注点的比例。低 = 看了不该看的地方。
- 少于 3 个标注点的片子不参与统计（样本太小，算出来是噪声），但会在表里单列。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app import models as M  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.services import eval_annotation as ann  # noqa: E402
from app.services import structure_roles, zoom_windows  # noqa: E402


async def _inputs(db, job: M.BreakdownJob) -> dict | None:
    script = (
        await db.execute(
            select(M.ScriptScript).where(M.ScriptScript.video_id == job.video_id)
        )
    ).scalar_one_or_none()
    if script is None:
        return None
    segs = (
        await db.execute(
            select(M.ScriptSegment)
            .where(M.ScriptSegment.script_id == script.id)
            .order_by(M.ScriptSegment.seq)
        )
    ).scalars().all()
    turns = (
        await db.execute(
            select(M.ScriptTurnPoint)
            .where(M.ScriptTurnPoint.script_id == script.id)
            .order_by(M.ScriptTurnPoint.t_ms)
        )
    ).scalars().all()
    curve = (
        await db.execute(
            select(M.ScriptEmotionCurve).where(
                M.ScriptEmotionCurve.script_id == script.id
            )
        )
    ).scalar_one_or_none()
    shots = (
        await db.execute(
            select(M.RawShot)
            .where(M.RawShot.video_id == job.video_id)
            .order_by(M.RawShot.seq)
        )
    ).scalars().all()
    sentences = (
        await db.execute(
            select(M.RawTranscriptSentence)
            .where(M.RawTranscriptSentence.video_id == job.video_id)
            .order_by(M.RawTranscriptSentence.seq)
        )
    ).scalars().all()
    return {
        "script": script,
        "segments": segs,
        "turns": turns,
        "curve": curve,
        "shots": shots,
        "sentences": sentences,
    }


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tolerance", type=int, default=ann.DEFAULT_TOLERANCE_MS)
    ap.add_argument("--min-points", type=int, default=3)
    ap.add_argument("--video", default="", help="只评某条视频 id 前缀")
    args = ap.parse_args()

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(M.EvalAnnotation).order_by(M.EvalAnnotation.analysis_id)
            )
        ).scalars().all()
        if args.video:
            rows = [r for r in rows if str(r.video_id).startswith(args.video)]
        if not rows:
            print("还没有人工标注。先在界面「基准标注」里打点，再跑这个脚本。")
            return 1

        grouped: dict[str, list[dict]] = {}
        for r in rows:
            grouped.setdefault(str(r.analysis_id), []).append(
                {"kind": r.kind, "t_ms": r.t_ms, "note": r.note}
            )

        results: list[dict] = []
        skipped: list[str] = []
        print(f"容差 ±{args.tolerance}ms · {len(grouped)} 条片子有标注\n")
        print(f"{'片子':<26}{'点':>3}{'窗':>3}{'召回':>7}{'精度':>7}  漏在哪")
        print("-" * 78)
        for analysis_id, points in grouped.items():
            try:
                job = (
                    await db.execute(
                        select(M.BreakdownJob).where(
                            M.BreakdownJob.id == M.uuid.UUID(analysis_id)
                        )
                    )
                ).scalar_one_or_none()
            except (ValueError, AttributeError):
                job = None
            if job is None:
                continue
            data = await _inputs(db, job)
            if data is None:
                skipped.append(f"{analysis_id[:8]}（无结构线）")
                continue
            roles = structure_roles.build_roles(data["segments"])
            missing = structure_roles.summarize(roles)["missing"]
            located = zoom_windows.locate(
                segments=data["segments"],
                turns=data["turns"],
                curve=data["curve"],
                shots=data["shots"],
                sentences=data["sentences"],
                duration_ms=data["script"].duration_ms,
                roles_missing=missing,
            )
            result = ann.evaluate(points, located["windows"], args.tolerance)
            result["title"] = (data["script"].title or analysis_id[:8])[:24]
            result["analysis_id"] = analysis_id
            if len(points) < args.min_points:
                skipped.append(f"{result['title']}（仅 {len(points)} 点）")
                continue
            results.append(result)
            misses = "、".join(
                f"{m['kind']}@{m['t_ms'] / 1000:.0f}s" for m in result["misses"][:3]
            ) or "—"
            print(
                f"{result['title']:<26}{result['points']:>3}{result['windows']:>3}"
                f"{result['recall_pct']:>6.1f}%{result['precision_pct']:>6.1f}%  {misses}"
            )

        agg = ann.aggregate(results)
        print("-" * 78)
        if agg.get("videos"):
            print(
                f"汇总：{agg['videos']} 条 · {agg['points']} 点 · "
                f"平均召回 {agg['recall_pct']}%（最差 {agg['worst_recall_pct']}%）· "
                f"平均精度 {agg['precision_pct']}%（最差 {agg['worst_precision_pct']}%）"
            )
        else:
            print(f"没有片子达到 {args.min_points} 个标注点，还算不出命中率")
        if skipped:
            print("未计入：" + "；".join(skipped))
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))