"""帧间 (Frames) API 入口 — v2 骨架
梁龙科技 · viral_analyzer 重写

单端口 app 式体验：存在 frontend/dist 时挂载到根路径，访问 http://127.0.0.1:<port>/
即为完整界面；dist 缺失（未构建/被裁剪）时优雅降级为仅 API（根路径返回 JSON）。
"""

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.responses import RedirectResponse
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import MEDIA_DIR
from app.db import engine
from app.media import cookies
from app.routers import ai as ai_router
from app.routers import annotations as annotations_router
from app.routers import auth as auth_router
from app.routers import billing as billing_router
from app.routers import breakdown_search as breakdown_search_router
from app.routers import chat as chat_router
from app.routers import collection as collection_router
from app.routers import creations as creations_router
from app.routers import elements as elements_router
from app.routers import export as export_router
from app.routers import feishu_webhook as feishu_webhook_router
from app.routers import platforms as platforms_router
from app.routers import products as products_router
from app.routers import prompts as prompts_router
from app.routers import providers as providers_router
from app.routers import usage as usage_router
from app.routers import videos as videos_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 启动横幅：单端口 app 式体验是否就绪（前端 dist 是否存在）
    if WEB_UI_ENABLED:
        logger.info("前端已托管：%s（访问 http://127.0.0.1:<port>/ 即完整界面）", FRONTEND_DIST)
    else:
        logger.warning("未找到 %s/index.html，已降级为仅 API 模式", FRONTEND_DIST)
    # 登录态定期巡检（每小时标记过期登录态）
    task = asyncio.create_task(cookies.periodic_check())
    # 互动数据定时刷新（每 6 小时真实重抓有基准的 B 站视频，供变化对比）
    from app.services.stats_scheduler import periodic_stats_refresh

    stats_task = asyncio.create_task(periodic_stats_refresh())

    # 自动采集定时任务
    from app.services.collection_scheduler import collection_loop, daily_report_loop
    collection_task = asyncio.create_task(collection_loop())
    report_task = asyncio.create_task(daily_report_loop())

    # 拆解后台队列（批量提交用）：串行执行，进度落库供前端常驻展示
    from app.services import breakdown_jobs

    await breakdown_jobs.start_workers()

    # 心跳主动智能（30 分钟一次，启动后立即检查一轮）
    from app.services.heartbeat import heartbeat_loop

    heartbeat_task = asyncio.create_task(heartbeat_loop(immediate=True))
    # 本地账号体系：users 表幂等迁移（补 username/password_hash/auth_token 列）
    try:
        from app.db import SessionLocal
        from app.services.auth import ensure_user_schema

        async with SessionLocal() as _db:
            await ensure_user_schema(_db)
        logger.info("本地账号体系就绪")
    except Exception:  # noqa: BLE001
        logger.warning("账号体系迁移失败（不影响启动）", exc_info=True)
    # 记忆表幂等迁移（status / supersedes_id 列，支持待确认机制）
    try:
        from app.db import SessionLocal
        from app.services.memory_search import ensure_memory_schema

        async with SessionLocal() as _db:
            await ensure_memory_schema(_db)
        logger.info("记忆表迁移就绪")
    except Exception:  # noqa: BLE001
        logger.warning("记忆表迁移失败（不影响启动）", exc_info=True)
    # 上下文压缩（会话摘要）列幂等补列：chat_sessions.summary / summarized_cnt
    try:
        from app.services.context_compact import ensure_summary_schema

        await ensure_summary_schema()
        logger.info("会话摘要列就绪")
    except Exception:  # noqa: BLE001
        logger.warning("会话摘要列迁移失败（不影响启动）", exc_info=True)
    # graph memory 实体关系表幂等建表
    try:
        from app.services.graph_memory import ensure_graph_schema

        await ensure_graph_schema()
        logger.info("实体关系表就绪")
    except Exception:  # noqa: BLE001
        logger.warning("实体关系表迁移失败（不影响启动）", exc_info=True)
    # 多步工作流：文案结果表幂等建表
    try:
        from app.services.copywriting import ensure_copywriting_schema

        await ensure_copywriting_schema()
        logger.info("文案结果表就绪")
    except Exception:  # noqa: BLE001
        logger.warning("文案结果表迁移失败（不影响启动）", exc_info=True)
    # 自我反思：script_script 补 self_review / quality_flag 列
    try:
        from app.services.self_review import ensure_self_review_schema

        await ensure_self_review_schema()
        logger.info("自检列就绪")
    except Exception:  # noqa: BLE001
        logger.warning("自检列迁移失败（不影响启动）", exc_info=True)
    # 拆解结果分块混合索引：breakdown_chunk 幂等建表（SQLite BLOB + numpy 余弦，无向量库依赖）
    try:
        from app.db import SessionLocal
        from app.services.breakdown_index import ensure_breakdown_index_schema

        async with SessionLocal() as _db:
            await ensure_breakdown_index_schema(_db)
        logger.info("拆解分块索引表就绪")
    except Exception:  # noqa: BLE001
        logger.warning("拆解分块索引建表失败（不影响启动）", exc_info=True)
    # 会话标题：chat_sessions 补 title 列
    try:
        from app.services.session_title import ensure_title_schema

        await ensure_title_schema()
        logger.info("会话标题列就绪")
    except Exception:  # noqa: BLE001
        logger.warning("会话标题列迁移失败（不影响启动）", exc_info=True)
    # 三层分库提示词（tl1~tl6，第 8 章）幂等落库：仅当 code 内容变更才新增版本，不删历史
    try:
        from app.db import SessionLocal
        from app.services.three_layer.seed_prompts import seed_three_layer_prompts

        async with SessionLocal() as _db:
            report = await seed_three_layer_prompts(_db)
            await _db.commit()
        logger.info("三层提示词就绪：%s", [f"{r['code']}#{r['version']}:{r['action']}" for r in report])
    except Exception:  # noqa: BLE001
        logger.warning("三层提示词 seed 失败（不影响启动）", exc_info=True)
    try:
        yield
    finally:
        await breakdown_jobs.stop_workers()
        for t in (task, stats_task, collection_task, report_task, heartbeat_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(title="帧间 Frames API", version="0.3.0", lifespan=lifespan)

# 公网暴露时的第一道门：设置 FRAMES_GATE=<口令> 后整站要口令。
# 本项目是单机自用设计，拆解等接口不校验应用内登录态，直接挂隧道等于把
# "烧 API 额度"的按钮交给全网。口令走 cookie（?g=<口令> 首次写入，或
# 请求头 x-frames-gate），浏览器 XHR 会自动带 cookie，不像 Basic 那样
# 需要每次挑战。
_GATE = os.getenv("FRAMES_GATE", "").strip()
_GATE_PUBLIC = ("/api/health", "/favicon.ico")


def _is_local(request) -> bool:
    """本机自己访问不用口令。

    注意隧道进来的请求源地址也是 127.0.0.1（cloudflared 转发），所以不能只看
    IP：cloudflared 会给每个外部请求加 CF-Connecting-IP，本机浏览器没有这个头。
    """
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        return False
    return not request.headers.get("cf-connecting-ip")


@app.middleware("http")
async def _gate(request, call_next):
    if not _GATE:
        return await call_next(request)
    path = request.url.path
    if path in _GATE_PUBLIC or path.startswith("/assets") or _is_local(request):
        return await call_next(request)

    q = request.query_params.get("g", "")
    if q and hmac.compare_digest(q, _GATE):
        clean = str(request.url.remove_query_params("g"))
        resp = RedirectResponse(clean, status_code=303)
        resp.set_cookie(
            "frames_gate", _GATE, max_age=7 * 86400, httponly=True, samesite="lax"
        )
        return resp

    got = request.cookies.get("frames_gate") or request.headers.get("x-frames-gate", "")
    if got and hmac.compare_digest(got, _GATE):
        return await call_next(request)

    detail = "需要访问口令：把管理员给你的链接原样打开（链接里带口令）"
    if path.startswith("/api"):
        return Response(
            '{"detail":"' + detail + '"}',
            status_code=401,
            media_type="application/json",
        )
    return Response(detail, status_code=401, media_type="text/plain; charset=utf-8")

# 开发期允许前端本地调试；生产同源由前端相对路径规避，此处兜底本地/局域网部署
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173", "http://127.0.0.1:5173",
        "http://localhost:8000", "http://127.0.0.1:8000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ai_router.router)
app.include_router(annotations_router.router)
app.include_router(auth_router.router)
app.include_router(chat_router.router)
app.include_router(feishu_webhook_router.router)
app.include_router(videos_router.router)
app.include_router(platforms_router.router)
app.include_router(elements_router.router)
app.include_router(creations_router.router)
app.include_router(prompts_router.router)
app.include_router(products_router.router)
app.include_router(usage_router.router)
app.include_router(providers_router.router)
app.include_router(billing_router.router)
app.include_router(breakdown_search_router.router)
app.include_router(collection_router.router)
app.include_router(export_router.router)

# 本地媒体静态服务：/media/<work_dir>/...
# 目录在 app.core.config 里就已建好（StaticFiles 遇到缺失目录会抛 RuntimeError）
app.mount("/media", StaticFiles(directory=str(MEDIA_DIR)), name="media")

logger = logging.getLogger("app.main")

# 前端构建产物目录：默认 <项目根>/frontend/dist，可用 FRONTEND_DIST 覆盖（打包/裁剪场景）
FRONTEND_DIST = Path(
    os.getenv("FRONTEND_DIST")
    or str(Path(__file__).resolve().parents[2] / "frontend" / "dist")
)


@app.get("/api/health/db")
async def db_health():
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return {"database": "ok"}


# --------------------------------------------------------------------------- #
# 单端口 app 式托管（必须放在所有 API 路由之后：根路径兜底不吞掉 /api）
# --------------------------------------------------------------------------- #
class SpaStaticFiles(StaticFiles):
    """前端单页托管：未命中的路径回退 index.html（支持前端路由刷新/深链）。"""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404:
                return await super().get_response("index.html", scope)
            raise


WEB_UI_ENABLED = (FRONTEND_DIST / "index.html").is_file()

if WEB_UI_ENABLED:
    # 挂在最后：/api、/media 等已注册路由优先匹配，其余交给前端
    app.mount("/", SpaStaticFiles(directory=str(FRONTEND_DIST), html=True), name="web")
else:
    # 优雅降级：无前端构建产物时，根路径返回 JSON，仅提供 API
    @app.get("/")
    async def root():
        return {
            "app": "frames",
            "version": "0.3.0",
            "status": "ok",
            "web_ui": False,
            "hint": "frontend/dist 缺失，当前仅提供 API；构建前端后可单端口打开完整界面",
        }

