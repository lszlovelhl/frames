"""job 终态写入的回归测试：三层链路不得把调用方的 job 摘出会话。

真实故障（静默、无日志，排查两轮才定位）：

``purge_three_layer`` 结尾原先是无差别 ``db.expunge_all()``。它在管线第一步执行，
把 ``process()`` 传进来的 ``job`` / ``video`` 一起摘出会话。于是：

- 管线内部 ``set_progress`` 写的进度全部丢失 → 前端永远停在 50%；
- ``mark_done`` / ``mark_failed`` 写在游离对象上 → 不报错、``commit()`` 成功，
  但 ``breakdown_jobs`` 那行永不 UPDATE → job 永久卡 ``running``；
- ``evidence`` 一直是建表默认的 ``{}``，``finished_at`` 为空；
- 库里的现象是「pipeline 明明跑完了、script 已经 active」，job 却卡着不动。

所以这里测三件事：
1. ``purge_three_layer`` 之后 job 仍然 attached，进度 / 终态能落库；
2. ``_reload_job`` 能把被摘掉的对象捞回一个 attached 实例（防御层）；
3. 结构断言：``purge_three_layer`` 不许再出现 ``expunge_all``。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
async def env():
    """内存库 + sessionmaker，供「新会话复核落库」使用。"""
    from app import models as M

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: M.Base.metadata.create_all(c))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s, maker
    await engine.dispose()


async def _make_job(session, *, status: str = "running", pct: int = 50):
    from app import models as M

    video_id = uuid.uuid4()
    job = M.BreakdownJob(
        id=uuid.uuid4(),
        video_id=video_id,
        status=status,
        stage="breakdown",
        message="多模态融合 · 三层拆解开始…",
        pct=pct,
        evidence={},
    )
    session.add(job)
    await session.commit()
    return job


async def _add_script(session, video_id) -> uuid.UUID:
    """造一条脚本层记录，让 purge 真的走「有历史产物」的分支。"""
    from app import models as M

    sid = uuid.uuid4()
    session.add(
        M.ScriptScript(
            id=sid,
            video_id=video_id,
            duration_ms=60000,
            core_idea="核心创意",
            content_trend="内容走向",
            target_audience="受众",
            summary="摘要",
        )
    )
    await session.commit()
    return sid


async def test_purge_之后_job_仍可写终态(env):
    """核心回归：purge 之后再 mark_done + commit，job 必须真的变成 done。"""
    from app import models as M
    from app.services.analysis import mark_done
    from app.services.three_layer.stages.common import purge_three_layer

    session, maker = env
    job = await _make_job(session)
    video_id = job.video_id
    await _add_script(session, video_id)

    await purge_three_layer(session, video_id)

    assert not inspect(job).detached, "purge 把调用方的 job 摘出会话了"

    await mark_done(session, job, evidence={"ok": True, "rows": 3}, script_id=uuid.uuid4())
    await session.commit()

    async with maker() as fresh:
        row = (
            await fresh.execute(select(M.BreakdownJob).where(M.BreakdownJob.id == job.id))
        ).scalar_one()
        assert row.status == "done"
        assert row.pct == 100
        assert row.evidence == {"ok": True, "rows": 3}
        assert row.finished_at is not None


async def test_purge_之后进度不再丢(env):
    """管线中途的 set_progress 也要落库（否则前端永远停在 50%）。"""
    from app import models as M
    from app.services.analysis import set_progress
    from app.services.three_layer.stages.common import purge_three_layer

    session, maker = env
    job = await _make_job(session)
    await _add_script(session, job.video_id)

    await purge_three_layer(session, job.video_id)
    await set_progress(session, job, stage="three_L3", message="结构层拆解…", pct=68)

    async with maker() as fresh:
        row = (
            await fresh.execute(select(M.BreakdownJob).where(M.BreakdownJob.id == job.id))
        ).scalar_one()
        assert row.pct == 68
        assert row.stage == "three_L3"


async def test_reload_job_捞回被摘的对象(env):
    """防御层：即便将来又有谁 expunge_all，终态写入前也能捞回 attached 实例。"""
    from app import models as M
    from app.services.analysis import mark_done
    from app.services.breakdown_jobs import _reload_job

    session, maker = env
    job = await _make_job(session)
    job_id = job.id

    session.expunge_all()
    assert inspect(job).detached

    fresh_job = await _reload_job(session, job, str(job_id))
    assert not inspect(fresh_job).detached, "重新取回的实例仍不在会话里"

    await mark_done(session, fresh_job, evidence={"recovered": True})
    await session.commit()

    async with maker() as fresh:
        row = (
            await fresh.execute(select(M.BreakdownJob).where(M.BreakdownJob.id == job_id))
        ).scalar_one()
        assert row.status == "done"
        assert row.evidence == {"recovered": True}


def test_purge_不许再出现_expunge_all():
    """结构断言：无差别 expunge_all 会把调用方对象一起摘掉，禁止回退。"""
    src = (APP / "services/three_layer/stages/common.py").read_text(encoding="utf-8")
    start = src.index("async def purge_three_layer")
    end = src.index("async def _abort_cleanup")
    body = src[start:end]
    assert "expunge_all" not in body, "purge_three_layer 又用无差别 expunge_all 了"


def test_只摘脚本层对象():
    """_expunge_script_layer 只摘脚本层，job / video 必须留在会话里。"""
    from app import models as M
    from app.services.three_layer.stages.common import _SCRIPT_LAYER_MODELS

    assert M.RefElementSource in _SCRIPT_LAYER_MODELS
    assert M.ScriptScript in _SCRIPT_LAYER_MODELS
    assert M.BreakdownJob not in _SCRIPT_LAYER_MODELS
    assert M.Video not in _SCRIPT_LAYER_MODELS
