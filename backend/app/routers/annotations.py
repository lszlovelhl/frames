"""人工基准标注接口。

只做一件事：让真人在时间轴上打点（钩子/转折/高潮/落点），供回看窗口算命中率。
不做区间、不做审核流、不做多人投票——先有真值，再谈一致性。
"""

import logging

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as M
from app.db import get_session
from app.services import auth as auth_service
from app.services import eval_annotation as ann

logger = logging.getLogger(__name__)
router = APIRouter()


class AnnotationBody(BaseModel):
    kind: str = Field(description="钩子/转折/高潮/落点/其他")
    t_ms: int = Field(description="标注时刻（毫秒）")
    note: str | None = Field(default=None, description="可选备注，最多 200 字")


async def _job_and_duration(db: AsyncSession, analysis_id: str):
    try:
        job_id = M.uuid.UUID(analysis_id)
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="拆解 id 不合法") from exc
    job = (
        await db.execute(select(M.BreakdownJob).where(M.BreakdownJob.id == job_id))
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="拆解不存在")
    script = (
        await db.execute(
            select(M.ScriptScript).where(M.ScriptScript.video_id == job.video_id)
        )
    ).scalar_one_or_none()
    duration = int(script.duration_ms) if script and script.duration_ms else 0
    return job, duration


async def _annotator(db: AsyncSession, authorization: str | None) -> str:
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not token:
        return "anonymous"
    user = await auth_service.resolve_token(db, token)
    return (user or {}).get("username") or "anonymous"


@router.get("/api/analyses/{analysis_id}/annotations")
async def list_annotations(analysis_id: str, db: AsyncSession = Depends(get_session)):
    """某条拆解的标注点 + 进度摘要（前端据此显示"还差几个点"）。"""
    job, duration = await _job_and_duration(db, analysis_id)
    rows = (
        await db.execute(
            select(M.EvalAnnotation)
            .where(M.EvalAnnotation.analysis_id == job.id)
            .order_by(M.EvalAnnotation.t_ms)
        )
    ).scalars().all()
    items = [
        {
            "id": str(r.id),
            "kind": r.kind,
            "t_ms": r.t_ms,
            "note": r.note,
            "annotator": r.annotator,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    seg_count = 0
    if job.script_id:
        seg_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(M.ScriptSegment)
                    .where(M.ScriptSegment.script_id == job.script_id)
                )
            ).scalar()
            or 0
        )
    return {
        "items": items,
        "duration_ms": duration,
        # 没有段落结构就没法定位回看窗口，标了也算不出命中率
        "has_structure": seg_count > 0,
        "segments": seg_count,
        "stats": ann.summarize(items),
    }


@router.post("/api/analyses/{analysis_id}/annotations")
async def create_annotation(
    analysis_id: str,
    body: AnnotationBody,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_session),
):
    """打一个点。同一 (拆解, 类型, 时刻) 重复提交返回已有那条，不报错。"""
    job, duration = await _job_and_duration(db, analysis_id)
    try:
        kind, t_ms = ann.validate_point(body.kind, body.t_ms, duration)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    existing = (
        await db.execute(
            select(M.EvalAnnotation).where(
                M.EvalAnnotation.analysis_id == job.id,
                M.EvalAnnotation.kind == kind,
                M.EvalAnnotation.t_ms == t_ms,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "id": str(existing.id),
            "kind": existing.kind,
            "t_ms": existing.t_ms,
            "duplicated": True,
        }

    row = M.EvalAnnotation(
        analysis_id=job.id,
        video_id=job.video_id,
        kind=kind,
        t_ms=t_ms,
        note=ann.clean_note(body.note),
        annotator=await _annotator(db, authorization),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return {"id": str(row.id), "kind": row.kind, "t_ms": row.t_ms, "duplicated": False}


@router.delete("/api/annotations/{annotation_id}")
async def delete_annotation(
    annotation_id: str, db: AsyncSession = Depends(get_session)
):
    try:
        ann_id = M.uuid.UUID(annotation_id)
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="标注 id 不合法") from exc
    row = (
        await db.execute(select(M.EvalAnnotation).where(M.EvalAnnotation.id == ann_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="标注不存在")
    await db.delete(row)
    await db.commit()
    return {"ok": True}


@router.get("/api/annotations/summary")
async def annotations_summary(db: AsyncSession = Depends(get_session)):
    """整批标注活动的进度：标了几条片、总共几个点、离 20 条基线还差多少。"""
    rows = (
        await db.execute(
            select(
                M.EvalAnnotation.analysis_id,
                M.EvalAnnotation.kind,
                M.EvalAnnotation.t_ms,
            )
        )
    ).all()
    by_analysis: dict[str, list[dict]] = {}
    for analysis_id, kind, t_ms in rows:
        by_analysis.setdefault(str(analysis_id), []).append(
            {"kind": kind, "t_ms": t_ms}
        )
    per_video = [
        {"analysis_id": aid, **ann.summarize(items)}
        for aid, items in by_analysis.items()
    ]
    return {
        "videos_labeled": len(per_video),
        "target_videos": 20,
        "total_points": len(rows),
        "videos": sorted(per_video, key=lambda v: -v["count"]),
    }