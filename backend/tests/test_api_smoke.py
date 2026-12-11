"""路由层冒烟测试（2026-12-11 引入）。

目的不是覆盖业务逻辑，而是拦住「应用装不起来 / 路由表坏了」这一类回归：
- 重复注册的 (method, path)
- Pydantic schema 生成失败（openapi 出不来，前端 codegen 会全崩）
- 端口/路径前缀写错（业务路由跑到 /api 之外）
- 根路径在「无前端产物」降级分支下能否正常返回

刻意不启动 lifespan：main.py 的 lifespan 会起 5 个后台任务并做幂等建表，
测试里不应该碰真实 data/frames.db。这里用 httpx.ASGITransport 直连 app，
lifespan 天然不执行，DB 相关端点一律不调用。
"""
from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app

_SKIP_METHODS = {"HEAD", "OPTIONS"}


def _route_key(route) -> tuple[str, str] | None:
    methods = getattr(route, "methods", None)
    path = getattr(route, "path", None)
    if not methods or not path:
        return None  # Mount / WebSocket 之类，不参与重复判定
    return (path, tuple(sorted(m for m in methods if m not in _SKIP_METHODS)))


def test_no_duplicate_routes():
    """同一个 path+method 注册两次时，后注册的会静默覆盖前一个。"""
    seen: dict[tuple[str, tuple[str, ...]], int] = {}
    dups: list[str] = []
    for route in app.routes:
        key = _route_key(route)
        if key is None:
            continue
        if key in seen:
            dups.append(f"{key[1]} {key[0]}")
        seen[key] = seen.get(key, 0) + 1
    assert not dups, f"重复注册的路由：{sorted(set(dups))}"


def test_business_routes_are_under_api_prefix():
    """业务路由必须挂在 /api 下，否则前端 baseURL 与 Nginx 转发都会错位。"""
    offenders = []
    for route in app.routes:
        key = _route_key(route)
        if key is None:
            continue
        path = key[0]
        if path in {"/", "/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}:
            continue
        if not path.startswith("/api") and not path.startswith("/media"):
            offenders.append(path)
    assert not offenders, f"未挂在 /api 或 /media 下的路由：{sorted(set(offenders))}"


def test_openapi_schema_builds():
    """schema 生成失败是最常见的「前端整站挂掉」根因，单独锁一条。"""
    schema = app.openapi()
    paths = schema.get("paths") or {}
    assert len(paths) >= 40, f"路由数量异常偏少：{len(paths)}"

    operation_ids: list[str] = []
    for path, ops in paths.items():
        for method, op in ops.items():
            assert op.get("responses"), f"{method.upper()} {path} 缺少 responses 定义"
            op_id = op.get("operationId")
            if op_id:
                operation_ids.append(op_id)
    assert len(operation_ids) == len(set(operation_ids)), "operationId 存在重复，前端 codegen 会覆盖"


@pytest.mark.asyncio
async def test_root_route_responds_without_lifespan():
    """根路径两种降级形态（托管前端 / 纯 API）都必须 200。"""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/")
        assert resp.status_code == 200


@pytest.mark.asyncio
async def test_openapi_endpoint_served():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/openapi.json")
        assert resp.status_code == 200
        assert resp.json().get("info", {}).get("title")
