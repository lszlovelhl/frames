"""看门狗规则单测：超时预算、超时原因、硬超时是否真的返回。

事故背景：任务数据已全部落库，协程挂在 await 上不再前进，job 永久 running。
这里保证三件事：预算随片长增长、超时会返回且落一次 failed、正常任务不受影响。
"""

import asyncio

import pytest

from app.services.job_watchdog import budget_seconds, run_guarded, timeout_reason


def test_budget_floor_for_short_video():
    assert budget_seconds(0) == 25 * 60
    assert budget_seconds(60_000) == 26 * 60


def test_budget_grows_with_duration_and_caps():
    assert budget_seconds(10 * 60_000) == 35 * 60
    assert budget_seconds(6 * 60 * 60_000) == 120 * 60


def test_budget_handles_missing_duration():
    assert budget_seconds(None) == 25 * 60


def test_timeout_reason_names_stage():
    text = timeout_reason("breakdown", "多模态融合 · 三层拆解开始…", 25 * 60)
    assert "25 分钟" in text
    assert "breakdown" in text
    assert "三层拆解" in text


def test_timeout_reason_without_stage():
    text = timeout_reason(None, None, 30 * 60)
    assert "unknown" in text


def test_run_guarded_returns_result_when_fast():
    async def fast():
        return {"ok": True}

    ok, result = asyncio.run(
        run_guarded(fast, budget=5, on_timeout=_never)
    )
    assert ok is True
    assert result == {"ok": True}


def test_run_guarded_flags_hang_and_calls_on_timeout():
    called = {"n": 0}

    async def hang():
        await asyncio.sleep(3600)

    async def on_timeout():
        called["n"] += 1

    ok, result = asyncio.run(run_guarded(hang, budget=0.05, on_timeout=on_timeout))
    assert ok is False
    assert result is None
    assert called["n"] == 1


async def _never() -> None:
    return None


def test_job_key_normalises_uuid_shape():
    from app.services.job_watchdog import job_key

    assert job_key("267cc5bd-8425-4b9b-9154-cb145aabd3dc") == "267cc5bd84254b9b9154cb145aabd3dc"
    assert job_key("267CC5BD84254B9B9154CB145AABD3DC") == "267cc5bd84254b9b9154cb145aabd3dc"


# ---------------------------------------------------------------- 进度心跳（疑似卡死）

from app.services.job_watchdog import stall_reason, stall_seconds  # noqa: E402


def test_stall_window_scales_with_budget_and_is_clamped():
    assert stall_seconds(25 * 60) == 300          # 20% = 5 分钟
    assert stall_seconds(10 * 60) == 180          # 太短不跟，至少 3 分钟
    assert stall_seconds(120 * 60) == 600         # 超长片也不干等，封顶 10 分钟





def test_stall_reason_says_not_speaking_not_too_slow():
    text = stall_reason("breakdown", "多模态融合 · 三层拆解开始…", 420)
    assert "没有进度变化" in text
    assert "breakdown" in text
    assert "7 分钟" in text
    # 不能跟总预算超时混为一谈
    assert "未收尾" not in text


def test_run_guarded_heartbeat_fires_long_before_budget():
    """心跳卡死要在预算到点前就把任务判掉：预算 600s，心跳 0.2s。"""
    calls = []

    async def hang():
        await asyncio.sleep(30)

    async def on_timeout():
        calls.append(1)

    async def age():
        return 999.0

    async def main():
        return await run_guarded(
            lambda: hang(),
            budget=600,
            on_timeout=on_timeout,
            progress_age=age,
            stall_after=60,
            poll=0.2,
        )

    ok, result = asyncio.run(main())
    assert ok is False and result is None
    assert calls == [1]


def test_run_guarded_heartbeat_ignores_unreadable_age():
    """读不到心跳（None）就退回总预算，不能把正常任务误杀。"""
    calls = []

    async def quick():
        return "done"

    async def on_timeout():
        calls.append(1)

    async def age():
        return None

    async def main():
        return await run_guarded(
            lambda: quick(),
            budget=30,
            on_timeout=on_timeout,
            progress_age=age,
            stall_after=1,
            poll=0.2,
        )

    ok, result = asyncio.run(main())
    assert ok is True and result == "done"
    assert calls == []
