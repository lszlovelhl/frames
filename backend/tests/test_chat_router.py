"""`POST /api/chat` 编排层测试（2026-12-11 引入）。

``chat()`` 是自然语言入口，753 行里大部分是它背后的 handler，但**编排本身**
有四处没人测、错了就是静默错：

1. 记忆待确认分支要先于意图识别，否则用户回「就按新的」会被当成普通闲聊；
2. 会话选择：指定的 session 不属于当前用户时，必须回落到「该用户最新会话」，
   不能把消息写进别人的会话；
3. 素材查询口令（「有没有」「帮我找」…）要强制纠正意图到 find_content，
   否则会走成闲聊；
4. 落库必须成对：一条 user、一条 assistant，且都带 intent。

这里把 handler 全换成桩，只验编排；handler 自身另有端点测试。
"""
from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.models import Base
from app.routers import chat as chat_mod
from app.routers.chat import ChatRequest, chat


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        # 真实库里 status / supersedes_id 由启动迁移补，create_all 不会建 → 这里跑一遍同一份迁移，
        # 保证测试用的 schema 与线上一致（漏了就在测试里炸，而不是线上静默 no such column）
        from app.services.context_compact import ensure_summary_schema
        from app.services.memory_search import ensure_memory_schema

        await ensure_memory_schema(session)
        await ensure_summary_schema(engine)
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def quiet_background(monkeypatch):
    """把异步副作用（起标题 / 压缩 / 演化 / 结晶）全掐掉，测试只关心编排。"""
    async def noop(*a, **kw):
        return None

    monkeypatch.setattr("app.services.session_title.maybe_title", noop)
    monkeypatch.setattr("app.services.context_compact.need_summarize", noop)
    monkeypatch.setattr("app.services.context_compact.schedule_summarize", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.memory_evolve.schedule_evolve", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.memory_dream.run_dream_background", noop)

    # 自动记忆会写向量（可能触发本地模型），换成纯桩
    async def fake_remember(db, user_id, content, mtype, weight):
        return {"id": "stub"}

    monkeypatch.setattr("app.services.memory_search.remember", fake_remember)


def _intent(name: str, **extra):
    """造一个假的 ``_llm_intent``：调用后返回固定意图。"""
    async def _f(msg: str):
        return {"intent": name, **extra}
    return _f


def _stub_handlers(monkeypatch, calls: list[str], reply: str = "OK") -> None:
    """把所有意图 handler 换成「记下自己被调用」的异步桩。"""
    def _mk(name: str):
        async def _h(*a, **kw):
            calls.append(name)
            return reply
        return _h

    for attr, name in {
        "_handle_breakdown": "breakdown",
        "_handle_get_result": "get_result",
        "_handle_similar": "similar",
        "_handle_remember": "remember",
        "_handle_recall": "recall",
        "_handle_feedback": "feedback",
        "_handle_find_content": "find_content",
        "_handle_followup": "followup",
        "_handle_chat": "chat",
        "_handle_help": "help",
    }.items():
        monkeypatch.setattr(chat_mod, attr, _mk(name))


async def _messages(db, session_id: str) -> list[tuple[str, str, str | None]]:
    rows = (await db.execute(sa_text(
        "SELECT role, content, intent FROM chat_messages WHERE session_id=:s ORDER BY rowid"
    ), {"s": session_id})).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


@pytest.mark.asyncio
async def test_empty_message_short_circuits(db, monkeypatch):
    calls: list[str] = []
    _stub_handlers(monkeypatch, calls)

    out = await chat(ChatRequest(message="   "), db, "")

    assert "发个视频链接" in out["reply"]
    assert calls == []  # 没走到任何 handler


@pytest.mark.asyncio
async def test_help_intent_creates_session_and_persists_pair(db, monkeypatch):
    calls: list[str] = []
    _stub_handlers(monkeypatch, calls)
    monkeypatch.setattr(chat_mod, "_llm_intent", _intent("help"))

    out = await chat(ChatRequest(message="你是谁", user_id="u1"), db, "")

    assert out["reply"] == "OK"
    assert calls == ["help"]
    row = (await db.execute(sa_text(
        "SELECT id FROM chat_sessions WHERE user_id='u1'"
    ))).fetchone()
    assert row is not None  # 新会话自动建
    msgs = await _messages(db, row[0])
    assert [m[0] for m in msgs] == ["user", "assistant"]
    assert msgs[1][2] == "help"  # assistant 落库带 intent


@pytest.mark.asyncio
async def test_material_query_overrides_intent_to_find_content(db, monkeypatch):
    """「有没有…视频」即使被识别成 chat，也要纠正到 find_content。"""
    calls: list[str] = []
    _stub_handlers(monkeypatch, calls)
    monkeypatch.setattr(chat_mod, "_llm_intent", _intent("chat"))

    await chat(ChatRequest(message="有没有讲咖啡赛道的视频", user_id="u2"), db, "")

    assert "find_content" in calls
    assert "chat" not in calls


@pytest.mark.asyncio
async def test_foreign_session_id_falls_back_to_own_latest(db, monkeypatch):
    """指定了别人的 session_id 时，不能让消息落进别人的会话。"""
    calls: list[str] = []
    _stub_handlers(monkeypatch, calls)
    monkeypatch.setattr(chat_mod, "_llm_intent", _intent("help"))

    # Uuid 列必须传 uuid.UUID 实例（传 str 会在 flush 时报 sentinel 不匹配）
    owner_sid, mine_sid = uuid.uuid4(), uuid.uuid4()
    db.add(M.ChatSession(id=owner_sid, user_id="owner"))
    db.add(M.ChatSession(id=mine_sid, user_id="u3"))
    await db.commit()

    await chat(
        ChatRequest(message="在吗", user_id="u3", session_id=owner_sid.hex), db, ""
    )

    assert await _messages(db, owner_sid.hex) == []      # 别人的会话一条不写
    assert len(await _messages(db, mine_sid.hex)) == 2   # 回落到自己的最新会话


@pytest.mark.asyncio
async def test_pending_memory_confirmed_before_intent(db, monkeypatch):
    """记忆待确认分支命中时直接回复，不再走意图识别与 handler。"""
    calls: list[str] = []
    _stub_handlers(monkeypatch, calls)

    async def find_pending(db, user_id):
        return {"id": "m1"}

    async def confirm(db, user_id):
        return {"content": "偏口播", "superseded_content": "偏剧情"}

    async def reject(db, user_id):
        raise AssertionError("不该走到拒绝分支")

    monkeypatch.setattr("app.services.memory_search.find_pending_memory", find_pending)
    monkeypatch.setattr("app.services.memory_search.confirm_pending", confirm)
    monkeypatch.setattr("app.services.memory_search.reject_pending", reject)

    intent_msgs: list[str] = []

    async def spy_intent(msg: str):
        intent_msgs.append(msg)
        return {"intent": "help"}

    monkeypatch.setattr(chat_mod, "_llm_intent", spy_intent)

    out = await chat(ChatRequest(message="就按新的来", user_id="u4"), db, "")

    assert "按新的来" in out["reply"]
    assert "偏剧情" in out["reply"]  # 旧记忆明确作废
    assert intent_msgs == []        # 编排在意图识别之前就返回了
    assert calls == []


@pytest.mark.asyncio
async def test_intent_video_id_falls_back_to_session_context(db, monkeypatch):
    """「拆完了吗」没带 video_id 时，用会话里的 last_job_id 兜底（job 优先于 video）。"""
    got: dict[str, Any] = {}

    async def fake_get_result(db, video_id):
        got["video_id"] = video_id
        return "结果"

    monkeypatch.setattr(chat_mod, "_handle_get_result", fake_get_result)
    monkeypatch.setattr(chat_mod, "_llm_intent", _intent("get_result"))

    db.add(M.ChatSession(
        id=uuid.uuid4(), user_id="u5", last_video_id="vid-1", last_job_id="job-9"
    ))
    await db.commit()

    await chat(ChatRequest(message="拆完了吗", user_id="u5"), db, "")

    assert got["video_id"] == "job-9"
