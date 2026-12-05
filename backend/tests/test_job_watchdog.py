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
