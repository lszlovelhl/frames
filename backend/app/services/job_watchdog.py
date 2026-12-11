"""拆解任务看门狗：任何情况下都不让 job 永久卡在 running。

背景（真实事故，2026-12-04）：一条 6 分钟视频的拆解在 L5/L6 元素已全部落库后，
协程挂在某个 await 上不再前进——进程没崩、没日志、没网络请求、DB 也没锁，
任务状态就永远停在 running。前端轮询一直转圈，客户侧表现为「卡死」。

这里只做两件事：
1. ``budget_seconds``：按视频时长给出单条任务的总预算（纯函数，可单测）；
2. ``run_guarded``：用 ``asyncio.wait`` 做硬超时。**不用 wait_for**——wait_for 在
   协程被同步代码/线程卡住时，取消动作本身也会挂住；``asyncio.wait`` 到点必返，
   返回 pending 就说明任务确实超时，此时先用独立连接把状态写成 failed，再取消任务。

独立连接的意义：主 session 可能正被那次挂起调用占着，兜底写状态不能依赖它。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from sqlalchemy import text

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 预算：25 分钟保底（短片的模型调用 + 抽帧 + 重试也够），再按视频时长 1:1 叠加，
# 上限 2 小时（超长视频/失败重试也不能无限占队列）。
MIN_BUDGET_SEC = 25 * 60
MAX_BUDGET_SEC = 120 * 60


def budget_seconds(duration_ms: int | None, override: int | None = None) -> int:
    """单条拆解任务的总预算（秒）。

    ``override`` 给运维/验收留的临时口子（对应环境变量 ``FRAMES_JOB_BUDGET_SEC``）：
    想在真实任务上验证看门狗，把预算调到 60 秒就能看到一次完整的超时收尾。
    """
    if override and override > 0:
        return int(override)
    extra = max(0, int((duration_ms or 0) / 1000))
    return int(min(MAX_BUDGET_SEC, max(MIN_BUDGET_SEC, MIN_BUDGET_SEC + extra)))


def timeout_reason(stage: str | None, message: str | None, budget: int) -> str:
    """超时原因文案：写进 failed_reason，让人一眼看出卡在哪个阶段。"""
    where = (stage or "").strip() or "unknown"
    tail = (message or "").strip()
    reason = f"超过 {round(budget / 60)} 分钟未收尾（卡在 {where}）"
    if tail:
        reason += f"：{tail[:80]}"
    return reason


# 进度心跳：预算再长也不能「一声不响地干等」。连续这么久没有 stage/pct 变化就判疑似卡死。
# 取下限 3 分钟（模型单次调用 + 抽帧的正常空窗），上限 10 分钟，中间按预算 20% 走。
STALL_MIN_SEC = 180
STALL_MAX_SEC = 600


def stall_seconds(budget: int) -> int:
    """多久没有进度变化算卡死（秒）。"""
    return int(min(STALL_MAX_SEC, max(STALL_MIN_SEC, budget * 0.2)))


def stall_reason(stage: str | None, message: str | None, idle: float) -> str:
    """心跳超时文案：和总预算超时区分开，一眼看出是「不吭声」而不是「跑太久」。"""
    where = (stage or "").strip() or "unknown"
    reason = f"约 {round(idle / 60)} 分钟没有进度变化（卡在 {where}），判疑似卡死"
    tail = (message or "").strip()
    if tail:
        reason += f"：{tail[:60]}"
    return reason


def job_key(job_id: Any) -> str:
    """job id 统一成库里的存储形态（32 位十六进制，无横线）。

    事故里踩过：Queue 里传的是带横线的 UUID，库里存的是去横线形态，
    ``WHERE id=:i`` 直接 0 行命中，看门狗触发了但状态没改，任务照样卡死。
    """
    raw = str(job_id).strip()
    return raw.replace("-", "").lower()


async def mark_failed(engine: Any, job_id: Any, reason: str) -> int:
    """独立连接直接把 queued/running 的任务标 failed，返回影响行数。"""
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "UPDATE breakdown_jobs SET status='failed', stage='timeout', "
                "failed_reason=:r, finished_at=CURRENT_TIMESTAMP, "
                "updated_at=CURRENT_TIMESTAMP "
                "WHERE id=:i AND status IN ('queued','running')"
            ),
            {"r": reason[:1000], "i": job_key(job_id)},
        )
        await conn.commit()
        return int(result.rowcount or 0)


async def run_guarded(  # noqa: UP047 PEP 695 泛型语法要求 3.12+，保留 TypeVar 兼容旧解释器
    factory: Callable[[], Awaitable[T]],
    *,
    budget: int,
    on_timeout: Callable[[], Awaitable[None]],
    progress_age: Callable[[], Awaitable[float | None]] | None = None,
    stall_after: int | None = None,
    poll: float = 15.0,
) -> tuple[bool, T | None]:
    """跑一段可能挂住的任务。返回 (是否按时完成, 结果)。

    两层保护：
    - 总预算 ``budget``：到点必返，先 ``on_timeout()`` 落 failed，再取消任务；
    - 进度心跳 ``progress_age``：给了就每 ``poll`` 秒问一次「离上次进度变化多少秒」，
      超过 ``stall_after`` 立刻判卡死——比等满 27 分钟预算早得多。

    取消不等待（挂住的协程本来也不会响应取消），避免看门狗自己变成新的卡点。
    """
    task: asyncio.Task[T] = asyncio.create_task(factory())
    deadline = asyncio.get_running_loop().time() + budget
    while True:
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            break
        done, _pending = await asyncio.wait({task}, timeout=min(poll, left))
        if task in done:
            return True, task.result()
        if progress_age is None or stall_after is None:
            continue
        try:
            age = await progress_age()
        except Exception:  # noqa: BLE001 读不到心跳就按总预算兜底，不能因为查心跳把任务杀了
            logger.warning("读取任务进度心跳失败", exc_info=True)
            continue
        if age is not None and age > stall_after:
            logger.error("拆解任务约 %s 秒没有进度变化，判疑似卡死并标 failed", int(age))
            try:
                await on_timeout()
            except Exception:  # noqa: BLE001
                logger.exception("心跳超时标 failed 失败")
            task.cancel()
            return False, None

    logger.error("拆解任务超过 %s 秒未收尾，判超时并标 failed", budget)
    try:
        await on_timeout()
    except Exception:  # noqa: BLE001 兜底写状态失败也要继续取消
        logger.exception("超时标 failed 失败")
    task.cancel()
    return False, None
