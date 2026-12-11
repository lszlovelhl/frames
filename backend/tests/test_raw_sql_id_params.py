"""裸 SQL 里比 uuid 的回归测试（``analysis.py`` 两处静默失效）。

AGENTS.md §2.6：``Uuid`` 列在 SQLite 落库为 32 位**无横线** hex，
``text()`` 的字符串参数不做类型转换，传 ``str(uuid)``（带横线）永远匹配不上，
**而且不报错**。已经因此踩过三次，这里把两件事锁住：

1. 机制回归：同一行记录，``.hex`` 删得掉，``str(uuid)`` 一行都删不掉；
2. 结构断言：``analysis.py`` 的裸 SQL 参数里不许再出现 ``str(<x>.id)``。

被修的实测后果：
- ``analysis.py`` 兜底标记 ``breakdown_jobs`` failed 的 UPDATE 永远更新 0 行，
  job 照旧卡 ``running / 50%``，而 except 分支只记一句"兜底失败"；
- ``DELETE FROM script_script WHERE video_id = :vid`` 永远删不掉旧记录，
  撞 ``video_id`` 的 UNIQUE 约束。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
async def session():
    """只建 script_script 一张表的内存库（SQLite 默认不校验外键，无需建 videos）。"""
    from app import models as M

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: M.Base.metadata.create_all(c, tables=[M.ScriptScript.__table__])
        )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _seed_script(session) -> uuid.UUID:
    from app import models as M

    vid = uuid.uuid4()
    session.add(
        M.ScriptScript(
            id=uuid.uuid4(),
            video_id=vid,
            duration_ms=60000,
            core_idea="核心创意",
            content_trend="内容走向",
            target_audience="受众",
            summary="原摘要",
        )
    )
    await session.commit()
    return vid


async def _count(session) -> int:
    res = await session.execute(text("SELECT COUNT(*) FROM script_script"))
    return res.scalar_one()


async def test_dashed_uuid_deletes_nothing(session):
    """带横线的 str(uuid)：一行都删不掉，且不抛异常 —— 这就是"静默失效"。"""
    vid = await _seed_script(session)
    await session.execute(
        text("DELETE FROM script_script WHERE video_id = :vid"), {"vid": str(vid)}
    )
    await session.commit()
    assert await _count(session) == 1


async def test_hex_uuid_deletes_row(session):
    """无横线 hex：正常命中。"""
    vid = await _seed_script(session)
    await session.execute(
        text("DELETE FROM script_script WHERE video_id = :vid"), {"vid": vid.hex}
    )
    await session.commit()
    assert await _count(session) == 0


def test_analysis_raw_sql_no_str_uuid():
    """结构断言：裸 SQL 的参数表里不许再包 str()。

    注意范围 —— ``analysis.py`` 里 ``"id": str(job.id)`` 这类返回体/ORM 赋值是合法的
    （ORM 的 Uuid 列会做类型转换），这里只锁 ``text()`` 参数表那两种写法。
    """
    src = (APP / "services" / "analysis.py").read_text(encoding="utf-8")
    assert '"i": str(job.id)' not in src, "兜底 UPDATE 的 :i 又退回 str(uuid) 了（AGENTS §2.6）"
    assert '"vid": str(video.id)' not in src, (
        "DELETE script_script 的 :vid 又退回 str(uuid) 了（AGENTS §2.6）"
    )
    assert src.count(".hex if hasattr(") >= 2, "两处裸 SQL 的 hex 兜底写法被改掉了"