"""自检 / 闸门修订的取记录回归测试。

背景（两个真实缺陷，都是静默失效）：

1. ``script_script.id`` 是 ``Uuid`` 类型，SQLite 落库为 32 位**无横线** hex；
2. 裸 SQL ``WHERE id=:sid`` + ``str(uuid)``（带横线）在 ``text()`` 里不做类型转换，
   永远匹配不上。

后果比"报错"严重得多——调用方都包了 try/except 或判空返回：

- ``run_self_review`` / ``regenerate_summary_if_flagged`` / ``revise_summary_on_gate``
  全部空跑，且**不留任何日志**；
- ``stage1_anchor`` 的"落库验证"每次成功都误报"commit 可能失败"，把真告警淹掉。

所以这里既测行为（两种 id 写法都要命中），也做结构断言（不许再退回裸 SQL）。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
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


async def _make_script(session) -> uuid.UUID:
    from app import models as M

    sid = uuid.uuid4()
    session.add(
        M.ScriptScript(
            id=sid,
            video_id=uuid.uuid4(),
            duration_ms=60000,
            core_idea="核心创意",
            content_trend="内容走向",
            target_audience="受众",
            summary="原摘要",
        )
    )
    await session.commit()
    return sid


@pytest.mark.asyncio
async def test_带横线的uuid字符串也能取到记录(session):
    """调用方传的是 str(uuid)（带横线），必须能命中。"""
    from app.services.self_review import _load_script

    sid = await _make_script(session)
    obj = await _load_script(session, str(sid))
    assert obj is not None, "带横线的 id 取不到记录 → 自检/闸门修订会静默空跑"
    assert obj.id == sid


@pytest.mark.asyncio
async def test_无横线hex也能取到记录(session):
    from app.services.self_review import _load_script

    sid = await _make_script(session)
    obj = await _load_script(session, sid.hex)
    assert obj is not None and obj.id == sid


@pytest.mark.asyncio
async def test_非法id返回None而不是抛异常(session):
    from app.services.self_review import _load_script

    assert await _load_script(session, "not-a-uuid") is None


@pytest.mark.asyncio
async def test_自检结果能写进模型列(session):
    """self_review / quality_flag 必须是真的模型列。

    这两列历史上是 ALTER TABLE 动态加的，ORM 里没有声明，
    于是任何"用 ORM 存自检结果"的写法都会 AttributeError。
    """
    from app.services.self_review import _load_script

    sid = await _make_script(session)
    obj = await _load_script(session, str(sid))
    obj.self_review = '{"score": 9}'
    obj.quality_flag = "ok"
    await session.commit()

    again = await _load_script(session, str(sid))
    assert again.self_review == '{"score": 9}'
    assert again.quality_flag == "ok"


# ---------------------------------------------------------------- 结构断言


def test_自检模块不再用裸SQL比id():
    src = (APP / "services" / "self_review.py").read_text(encoding="utf-8")
    assert "id=:sid" not in src, (
        "self_review 又出现裸 SQL 比 id：Uuid 列存 32 位无横线 hex，"
        "带横线的字符串永远匹配不上，会静默空跑"
    )


def test_落库验证不再用裸SQL比id():
    src = (APP / "services" / "three_layer" / "stages" / "stage1_anchor.py").read_text(
        encoding="utf-8"
    )
    assert "id=:sid" not in src, (
        "stage1_anchor 的落库验证又退回裸 SQL：每次成功都会误报 commit 失败"
    )
