"""stage3 段落排序 / 时间段重算 / 两段式重编号的回归测试（2026-12-11 引入）。

这三段逻辑是把真机 bug 修出来的，但一直藏在 `run_stage3_structure` 这个几百行的
函数中间，没有测试、改动风险最高：

1. **排序键**：验收片（10 句 ASR 切成 6 段）模型给的时间轴互相 overlap，
   干货段 0~165.9s 覆盖全片。只按 `start_ms` 排会把叙事打乱成
   「钩子→钩子→干货→冲突」，必须按口播行号（`start_sentence_seq`）排。
2. **时间段重算**：稀疏转写上模型会给出自相矛盾的段（段4 start_ms=0 却排在段5 之后）。
   有口播句覆盖的段落要用首句 start / 末句 end 重算，纯画面段保留模型值。
3. **两段式重编号**：LLM 会返回重复 seq（真机：L3 patch 补段时两条新段都是 seq=2），
   同一 flush 里就是 `UNIQUE(script_id, seq)` 直接崩。重编号必须先挪负值区再写正序，
   保证任何一次 flush 的目标值集合都互不冲突。
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.models import Base
from app.services.three_layer.stages.stage3_structure import (
    _order_and_retime_segments,
    _renumber_two_phase,
)


def _seg(seq: int, s_seq: int, e_seq: int, start: int, end: int):
    return SimpleNamespace(
        seq=seq,
        start_sentence_seq=s_seq,
        end_sentence_seq=e_seq,
        start_ms=start,
        end_ms=end,
    )


# 复刻真机那支片：ASR 只有 10 句，模型给的段按时间看是乱的
_SENTENCES = [
    {"seq": 1, "start_ms": 0, "end_ms": 2_000},
    {"seq": 2, "start_ms": 2_000, "end_ms": 6_000},
    {"seq": 3, "start_ms": 6_000, "end_ms": 20_000},
    {"seq": 4, "start_ms": 20_000, "end_ms": 60_000},
    {"seq": 5, "start_ms": 60_000, "end_ms": 90_000},
    {"seq": 6, "start_ms": 90_000, "end_ms": 100_000},
]


def test_order_follows_sentence_no_not_start_ms():
    # 段 B 的 start_ms 是 0（模型把干货段写成覆盖全片），按时间排会跑到最前面
    a = _seg(1, 1, 2, 0, 6_000)
    b = _seg(2, 3, 5, 0, 165_900)
    c = _seg(3, 6, 6, 90_000, 100_000)

    _order_and_retime_segments([b, c, a], _SENTENCES)

    assert [x.start_sentence_seq for x in (a, b, c)] == [1, 3, 6]


def test_pure_visual_segment_falls_back_to_start_ms():
    """行号都为 0 的纯画面段：按 start_ms 排，且时间段不被改写。"""
    visual_late = _seg(1, 0, 0, 120_000, 130_000)
    visual_early = _seg(2, 0, 0, 100_000, 110_000)

    retimed = _order_and_retime_segments([visual_late, visual_early], _SENTENCES)

    # 函数就地排序传入的列表
    assert retimed == 0
    assert (visual_late.start_ms, visual_late.end_ms) == (120_000, 130_000)


def test_retime_uses_first_and_last_sentence():
    # 模型给的段是 0~165900（覆盖全片），但只覆盖句 3~4 → 应被重算为 6000~60000
    bad = _seg(1, 3, 4, 0, 165_900)

    retimed = _order_and_retime_segments([bad], _SENTENCES)

    assert retimed == 1
    assert (bad.start_ms, bad.end_ms) == (6_000, 60_000)


def test_no_retime_when_already_consistent():
    ok = _seg(1, 3, 4, 6_000, 60_000)

    assert _order_and_retime_segments([ok], _SENTENCES) == 0


def test_retime_skipped_when_sentence_times_are_broken():
    """段覆盖的句子时间自身 end<=start（脏转写）时不改写段，避免把段压成 0 长。"""
    broken = _seg(1, 3, 3, 0, 999)
    sentences = [{"seq": 3, "start_ms": 20_000, "end_ms": 10_000}]

    _order_and_retime_segments([broken], sentences)

    assert (broken.start_ms, broken.end_ms) == (0, 999)


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def _seg_row(script_id, seq: int) -> M.ScriptSegment:
    return M.ScriptSegment(
        id=uuid.uuid4(),
        script_id=script_id,
        seq=seq,
        seg_type="钩子",
        start_ms=0,
        end_ms=1_000,
        start_sentence_seq=1,
        end_sentence_seq=1,
        purpose="开场",
        summary="摘要",
    )


@pytest.mark.asyncio
async def test_renumber_resolves_duplicate_seq_from_llm(db):
    """真机情形：两条新段的 seq 都是 2，同一 flush 直接撞 UNIQUE，重编号必须先挪开。"""
    script_id = uuid.uuid4()
    db.add(M.ScriptScript(
        id=script_id,
        video_id=uuid.uuid4(),
        duration_ms=100_000,
        core_idea="idea",
        content_trend="trend",
        target_audience="aud",
        summary="s",
        sentence_count=6,
    ))
    await db.commit()

    # 两条待插入的新段，seq 撞在一起（LLM 补段时的真实返回形态）
    rows = [_seg_row(script_id, 2), _seg_row(script_id, 2)]
    db.add_all(rows)

    # 不先重编号，直接 flush 会 IntegrityError
    with pytest.raises(Exception):  # noqa: B017 真实约束异常类型随驱动而变，这里只验「会炸」
        await db.flush()
    await db.rollback()

    rows = [_seg_row(script_id, 2), _seg_row(script_id, 2)]
    db.add_all(rows)
    await _renumber_two_phase(db, rows)
    await db.commit()

    seqs = [
        r[0]
        for r in (
            await db.execute(sa_text(
                "SELECT seq FROM script_segment WHERE script_id=:s ORDER BY seq"
            ), {"s": script_id.hex})
        ).fetchall()
    ]
    assert seqs == [1, 2]  # 两条新段被编成连续序号


@pytest.mark.asyncio
async def test_renumber_two_phase_is_idempotent(db):
    script_id = uuid.uuid4()
    db.add(M.ScriptScript(
        id=script_id,
        video_id=uuid.uuid4(),
        duration_ms=100_000,
        core_idea="idea",
        content_trend="trend",
        target_audience="aud",
        summary="s",
        sentence_count=2,
    ))
    rows = [_seg_row(script_id, 1), _seg_row(script_id, 2)]
    db.add_all(rows)
    await db.commit()

    await _renumber_two_phase(db, rows)
    await _renumber_two_phase(db, rows)
    await db.commit()

    assert [r.seq for r in rows] == [1, 2]
