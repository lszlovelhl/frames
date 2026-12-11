"""「查结果」意图的端点级回归测试（2026-12-11 引入）。

背景：这条路径原来连着两个必现问题，都没有测试兜住——
1. 偏好查询用了未定义的 ``session_id``（NameError）；
2. 段落查询写成 ``FROM script_segments``，真实表名是 ``script_segment``（OperationalError）。

两个异常都被 ``except Exception`` 吞掉，用户看到的是降级的「✅ 拆解完成！进度：100%」，
质量分、段落概要、偏好重点、AI 点评全部丢失，而且没有任何报错——比直接崩更难发现。

这里用内存 SQLite 建全表，直接断言「完整结果」而不是降级文案。
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.models import Base
from app.routers.chat import _handle_get_result


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _seed_done_job(db, *, with_session: bool = True):
    video_id = uuid.uuid4()
    script_id = uuid.uuid4()
    job_id = uuid.uuid4()

    db.add(
        M.ScriptScript(
            id=script_id,
            video_id=video_id,
            duration_ms=60_000,
            core_idea="用一顿火锅讲清楚成本结构",
            content_trend="生活流科普",
            target_audience="打工人",
            summary="摘要",
            sentence_count=6,
            quality_score=8.5,
        )
    )
    for seq, (start, summary) in enumerate(
        [(0, "开场用火锅价格制造反差"), (15_000, "拆解锅底成本构成")], start=1
    ):
        db.add(
            M.ScriptSegment(
                id=uuid.uuid4(),
                script_id=script_id,
                seq=seq,
                seg_type="铺垫",
                start_ms=start,
                end_ms=start + 10_000,
                start_sentence_seq=seq,
                end_sentence_seq=seq,
                purpose="推进",
                summary=summary,
            )
        )
    db.add(
        M.BreakdownJob(
            id=job_id,
            video_id=video_id,
            status="done",
            stage="done",
            pct=100,
            message="完成",
            script_id=script_id,
        )
    )
    if with_session:
        db.add(
            M.ChatSession(
                id=uuid.uuid4(),
                user_id="anonymous",
                last_job_id=str(job_id),
                preferences="节奏",
            )
        )
    await db.commit()
    return job_id, script_id


@pytest.fixture
def no_llm(monkeypatch):
    """挡掉 AI 点评的网络调用，返回固定文案。"""

    async def _fake(prompt: str, system: str = "", max_tokens: int = 0):
        return "节奏不错，信息密度够。"

    import app.services.two_layer.pipeline as tp

    monkeypatch.setattr(tp, "call_flash_llm", _fake)


@pytest.mark.asyncio
async def test_done_job_returns_full_result(db, no_llm):
    job_id, _ = await _seed_done_job(db)

    text = await _handle_get_result(db, job_id.hex)

    # 完整结果的关键信息都要在
    assert "拆解完成" in text
    assert "8.5" in text, f"质量分丢了：{text}"
    assert "核心想法" in text
    assert "重点分析「节奏」" in text, f"偏好没有生效：{text}"
    assert "火锅价格" in text or "锅底成本" in text, f"段落概要丢了：{text}"
    assert "AI 点评" in text

    # 不能退化成兜底文案
    assert "进度：100%" not in text, f"走到了异常兜底分支：{text}"


@pytest.mark.asyncio
async def test_done_job_without_session_has_no_highlight(db, no_llm):
    job_id, _ = await _seed_done_job(db, with_session=False)

    text = await _handle_get_result(db, job_id.hex)

    assert "拆解完成" in text
    assert "重点分析" not in text
    assert "进度：100%" not in text


@pytest.mark.asyncio
async def test_unknown_job_returns_not_found(db):
    text = await _handle_get_result(db, uuid.uuid4().hex)
    assert "没找到这个拆解任务" in text


@pytest.mark.asyncio
async def test_running_job_returns_progress(db):
    video_id = uuid.uuid4()
    job_id = uuid.uuid4()
    db.add(
        M.BreakdownJob(
            id=job_id,
            video_id=video_id,
            status="running",
            stage="three_L3",
            pct=64,
            message="三层链路 · L3 段落切分…",
        )
    )
    await db.commit()

    text = await _handle_get_result(db, job_id.hex)
    assert "拆解进行中" in text
    assert "64" in text
