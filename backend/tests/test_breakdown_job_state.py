"""拆解任务状态机 / 后处理隔离的回归测试（2026-12-11 引入）。

这几处逻辑此前零覆盖，但都是真出过事的地方：

1. ``_recover_decision``：崩溃残留任务要不要自动续跑。放宽一步就是无限重启循环
   ——登录失效的任务每次启动都重下一遍、烧 token 与磁盘。
2. ``_extract_collect_failure``：把采集失败的结构化证据塞进 job.evidence。
   判错的后果是「内容下架」被当成可重试，或反过来把模型错误写成采集失败。
3. ``_postprocess``：向量化 / 飞书 / 主动推荐任一失败都不能改变 job 终态。
   此前没有超时，后处理卡死会让 job 永久停在 ``running/50%``。
   这里锁住「早退不碰 DB」「内部异常不外泄」两条契约。
4. ``batch_state``：前端常驻进度面板的数据形状，字段名一旦改动前端静默空白。
"""
from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.media.downloader import DownloadBlocked
from app.models import Base
from app.services import breakdown_jobs as BJ


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


class _NoDB:
    """任何 DB 访问都算失败：用来证明某条分支确实没碰数据库。"""

    def __getattr__(self, name: str) -> Any:  # noqa: D105
        raise AssertionError(f"该分支不应该访问 db.{name}")


# --------------------------------------------------------------------------- 状态决策


@pytest.mark.parametrize(
    ("prev_count", "permanent", "expected"),
    [
        (0, False, "queued"),   # 首次崩溃，值得再试一次
        (1, False, "failed"),   # 已经重启过一次，不再循环
        (3, False, "failed"),
        (0, True, "failed"),    # 登录失效 / 内容下架，重试没有意义
    ],
)
def test_recover_decision(prev_count: int, permanent: bool, expected: str):
    assert BJ._recover_decision(prev_count, permanent) == expected


def test_default_message_known_and_unknown():
    assert BJ._default_message("running") == "拆解中…"
    assert BJ._default_message("queued") == "排队中…"
    # 未知状态原样返回，不抛异常（前端靠这个兜底）
    assert BJ._default_message("weird_state") == "weird_state"


# --------------------------------------------------------------------------- 采集失败证据


def test_extract_collect_failure_from_download_blocked():
    exc = DownloadBlocked(
        "需要扫码登录才能继续",
        detail={
            "category": "login_required",
            "platform": "douyin",
            "attempts": 2,
        },
    )
    got = BJ._extract_collect_failure(exc)

    assert got is not None
    assert got["stage"] == "download"
    assert got["platform"] == "douyin"
    assert got["attempts"] == 2
    assert got["category"]  # 由 classify_exception 归一化后的类别
    assert got["error_type"]
    assert got["user_message"]


def test_extract_collect_failure_ignores_plain_exception():
    # 模型调用 / 三层拆解失败不属于采集失败，不能写采集证据
    assert BJ._extract_collect_failure(ValueError("model timeout")) is None


def test_extract_collect_failure_walks_cause_chain():
    inner = DownloadBlocked(
        "视频已下架",
        detail={"category": "unavailable", "platform": "bilibili", "attempts": 1},
    )
    outer = RuntimeError("ensure_media 包装后抛出")
    outer.__cause__ = inner

    got = BJ._extract_collect_failure(outer)

    assert got is not None
    assert got["stage"] == "download"
    assert got["platform"] == "bilibili"


def test_extract_collect_failure_returns_bare_detail():
    """非 DownloadBlocked 但带 detail 的异常：原样返回该 detail（media_prep 的约定）。"""
    exc = RuntimeError("素材准备失败")
    exc.detail = {"category": "download_failed", "platform": "douyin"}  # type: ignore[attr-defined]

    got = BJ._extract_collect_failure(exc)

    assert got == {"category": "download_failed", "platform": "douyin"}


# --------------------------------------------------------------------------- 后处理隔离


@pytest.mark.asyncio
async def test_postprocess_skips_when_job_not_done():
    job = M.BreakdownJob(id=uuid.uuid4(), video_id=uuid.uuid4(), status="running")

    # 早退发生在任何 db 访问之前
    await BJ._postprocess(_NoDB(), job, M.Video(id=uuid.uuid4()), {"script_id": "x"})


@pytest.mark.asyncio
async def test_postprocess_skips_without_script_id():
    job = M.BreakdownJob(id=uuid.uuid4(), video_id=uuid.uuid4(), status="done")

    await BJ._postprocess(_NoDB(), job, M.Video(id=uuid.uuid4()), {})


@pytest.mark.asyncio
async def test_postprocess_swallows_every_failure(monkeypatch):
    """向量化 / 分块索引 / 飞书 / 主动推荐全炸，函数也必须正常返回。

    job 终态在调用前就已经 commit，后处理再炸也不能把它拽回失败。
    """
    async def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.services.embedding.embed_texts", boom)
    monkeypatch.setattr("app.services.breakdown_index.index_breakdown", boom)
    monkeypatch.setattr("app.services.feishu_notify.notify_breakdown_done", boom)

    class _BadDB:
        async def execute(self, *a, **kw):
            raise RuntimeError("db down")

    job = M.BreakdownJob(id=uuid.uuid4(), video_id=uuid.uuid4(), status="done")
    video = M.Video(id=uuid.uuid4(), platform="douyin", url="u", title="t")

    await BJ._postprocess(_BadDB(), job, video, {"script_id": uuid.uuid4()})  # 不抛即通过


# --------------------------------------------------------------------------- 进度面板数据


@pytest.mark.asyncio
async def test_batch_state_active_and_recent_shapes(db):
    video = M.Video(
        id=uuid.uuid4(), platform="douyin", url="https://v/1", title="测试片", duration_ms=60_000
    )
    db.add(video)
    running = M.BreakdownJob(
        id=uuid.uuid4(), video_id=video.id, status="running", stage="breakdown", pct=50
    )
    done = M.BreakdownJob(id=uuid.uuid4(), video_id=video.id, status="done", pct=100)
    db.add_all([running, done])
    await db.commit()

    items = await BJ.batch_state(db)

    assert len(items) == 2
    # 进行中排在前，已完成排在后
    assert items[0]["status"] == "running"
    assert items[1]["status"] == "done"

    first = items[0]
    assert first["video_id"] == str(video.id)
    assert first["title"] == "测试片"
    assert first["progress"]["stage"] == "breakdown"
    assert first["progress"]["pct"] == 50
    # done 任务即使 pct 为 0 也按 100 展示
    assert items[1]["progress"]["pct"] == 100
    assert items[1]["current_layer"] == 5


@pytest.mark.asyncio
async def test_batch_state_message_falls_back_to_status_label(db):
    video = M.Video(id=uuid.uuid4(), platform="douyin", url="https://v/2", title="无消息")
    job = M.BreakdownJob(id=uuid.uuid4(), video_id=video.id, status="queued", message="")
    db.add_all([video, job])
    await db.commit()

    items = await BJ.batch_state(db)

    assert items[0]["progress"]["message"] == "排队中…"
    assert items[0]["progress"]["pct"] == 0


@pytest.mark.asyncio
async def test_batch_state_respects_finished_limit(db):
    video = M.Video(id=uuid.uuid4(), platform="douyin", url="https://v/3", title="多条完成")
    db.add(video)
    for _ in range(3):
        db.add(M.BreakdownJob(id=uuid.uuid4(), video_id=video.id, status="done", pct=100))
    await db.commit()

    items = await BJ.batch_state(db, finished_limit=2)

    assert len(items) == 2
