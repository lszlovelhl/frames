"""本机模型探活的单元测试。

真机事故（2026-12-11）：ai_providers 登记了 ollama-local 的 qwen3.5:latest / qwen3:4b，
本机只装了 nomic-embed-text，选 paid_pro 时请求发给不存在的模型，任务卡在 running。
这里锁住「本机模型不在 /api/tags 里就不许被选中」这条行为。
"""
from __future__ import annotations

import pytest

from app.services import ai_provider as ap


def test_is_local_base_detects_loopback():
    assert ap._is_local_base("http://127.0.0.1:11434")
    assert ap._is_local_base("http://localhost:11434")
    assert ap._is_local_base("http://[::1]:11434")
    assert not ap._is_local_base("https://api.deepseek.com")
    assert not ap._is_local_base(None)


@pytest.mark.asyncio
async def test_remote_provider_needs_no_probe():
    # 远程服务商不探活，直接放行（不能因为本机没开 ollama 就误跳云端）
    assert await ap._local_model_available("https://api.deepseek.com", "deepseek-chat")


@pytest.mark.asyncio
async def test_local_provider_unreachable_is_unavailable(monkeypatch):
    async def _none(_base):
        return None

    monkeypatch.setattr(ap, "_local_model_tags", _none)
    assert not await ap._local_model_available("http://127.0.0.1:11434", "qwen3.5:latest")


@pytest.mark.asyncio
async def test_local_missing_model_is_unavailable(monkeypatch):
    async def _tags(_base):
        return {"nomic-embed-text:latest"}

    monkeypatch.setattr(ap, "_local_model_tags", _tags)
    assert not await ap._local_model_available("http://127.0.0.1:11434", "qwen3.5:latest")


@pytest.mark.asyncio
async def test_local_present_model_is_available(monkeypatch):
    async def _tags(_base):
        return {"nomic-embed-text:latest", "qwen3.5:latest"}

    monkeypatch.setattr(ap, "_local_model_tags", _tags)
    assert await ap._local_model_available("http://127.0.0.1:11434", "qwen3.5:latest")
    # 登记时省略 :latest 也要能对上
    assert await ap._local_model_available("http://127.0.0.1:11434", "qwen3.5")
