"""扫码登录服务：用Playwright打开登录页，自动获取cookie。"""
import asyncio
import base64
import logging
import uuid
from pathlib import Path

from app.media import cookies as cookie_store

logger = logging.getLogger(__name__)

# 活跃的登录会话
_active_sessions: dict[str, dict] = {}


# 登录弹窗容器候选选择器（抖音改版后二维码在弹窗里，img 尺寸检测容易失效）
_DIALOG_SELECTORS = (
    '[role="dialog"]',
    '.login-modal',
    '#login-panel',
    '.douyin-login__content',
    # 抖音现网实测：登录弹窗容器 class 形如 douyin_login_new_class（无 role）
    'div[class*="douyin_login"]',
)


# 抖音二维码节点（现网实测 id）：尺寸稳定在 180x180，等它画稳再截弹窗
_DOUYIN_QR_SELECTORS = (
    '#douyin_login_comp_scan_code_qrcode',
    '#animate_qrcode_container',
)


async def _grab_douyin_qr(page):
    """截抖音二维码节点本身：180x180、清晰完整，比截弹窗稳。"""
    for sel in _DOUYIN_QR_SELECTORS:
        try:
            el = await page.query_selector(sel)
        except Exception:  # noqa: BLE001
            el = None
        if not el:
            continue
        try:
            box = await el.bounding_box()
            if not box or box.get("width", 0) < 120:
                continue
            return await el.screenshot()
        except Exception:  # noqa: BLE001
            continue
    return None


async def _douyin_qr_ready(page, tries: int = 12, gap: float = 0.7) -> bool:
    """轮询二维码节点，连续两次截图字节数一致才算画完（逐格绘制会一直变大）。"""
    last_len, stable = 0, 0
    for _ in range(tries):
        shot = None
        for sel in _DOUYIN_QR_SELECTORS:
            try:
                el = await page.query_selector(sel)
            except Exception:  # noqa: BLE001
                el = None
            if not el:
                continue
            try:
                box = await el.bounding_box()
                if not box or box.get("width", 0) < 120:
                    continue
                shot = await el.screenshot()
                break
            except Exception:  # noqa: BLE001
                continue
        if shot:
            if last_len and len(shot) == last_len:
                stable += 1
                if stable >= 1 and len(shot) > 8000:
                    return True
            else:
                stable = 0
            last_len = len(shot)
        await asyncio.sleep(gap)
    return False


async def _grab_dialog(page):
    """截登录弹窗容器本身，比整页截图可读得多；拿不到返回 None。"""
    for sel in _DIALOG_SELECTORS:
        try:
            el = await page.query_selector(sel)
        except Exception:  # noqa: BLE001
            continue
        if not el:
            continue
        try:
            box = await el.bounding_box()
            if not box or box.get("width", 0) < 240 or box.get("height", 0) < 240:
                continue
            return await el.screenshot()
        except Exception:  # noqa: BLE001
            continue
    # 兜底：站内 class 随便改的时候，按"含 login 的最大容器"找
    best, best_area = None, 0
    try:
        for el in await page.query_selector_all('div[class*="login"]'):
            box = await el.bounding_box()
            if not box:
                continue
            area = box.get("width", 0) * box.get("height", 0)
            if area < 240 * 240 or area <= best_area:
                continue
            best, best_area = el, area
        if best:
            return await best.screenshot()
    except Exception:  # noqa: BLE001
        pass
    return None



# 「是否保存登录」弹窗的按钮候选：不点「是」，浏览器 profile 不持久化登录态
_SAVE_LOGIN_BUTTONS = ("是", "保存", "确定", "好的")


async def _confirm_save_login(page) -> bool:
    """点掉抖音登录成功后的「是否保存登录」弹窗。

    这个弹窗不点「是」，浏览器不会记住登录态，下次打开还是未登录；所以它是
    流程必经一步，不是清理动作。找不到弹窗返回 False，由上层照常落盘 cookie。
    """
    for text in _SAVE_LOGIN_BUTTONS:
        for sel in (
            f'button:has-text("{text}")',
            f'div[role="button"]:has-text("{text}")',
            f'div[class*="btn"]:has-text("{text}")',
        ):
            try:
                btn = await page.query_selector(sel)
                if not btn or not await btn.is_visible():
                    continue
                label = (await btn.inner_text()).strip()
                if not label or len(label) > 6:
                    continue
                await btn.click(timeout=2000)
                logger.info("已点击保存登录按钮: %s", label)
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


async def _douyin_logged_in_in_page(page) -> bool:
    """在浏览器内验证抖音登录态。

    不要在 Python 侧用 httpx 裸请求判定：页面上下文带齐了 ``msToken`` 等前端凭据，
    只拿 cookie 去请求 ``user/profile/self`` 会被判「用户未登录」（实测 status_code=8），
    导致明明已登录却被判失败、等到超时。
    """
    try:
        data = await page.evaluate(
            "async () => (await fetch('/aweme/v1/web/user/profile/self/', "
            "{credentials: 'include'})).json()"
        )
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(data, dict):
        return False
    user = data.get("user") or {}
    return data.get("status_code") == 0 and bool(user.get("nickname"))


async def start_qr_login(
    platform: str,
    headed: bool = True,
    account_id: str | None = None,
    label: str | None = None,
) -> dict:
    """启动扫码登录流程，返回会话ID和二维码图片。

    **必须是有头模式**：无头截出来的二维码是静态图，跟页面里定时刷新的实时码不同步，
    手机扫上去只会提示「二维码已失效」。有头时窗口里的码才是实时的，用户可以直接
    对着窗口扫，截图只作为辅助展示。``headed=False`` 仅保留给自动化测试。
    """
    session_id = uuid.uuid4().hex
    
    # 登录URL配置
    login_urls = {
        "bilibili": "https://passport.bilibili.com/login",
        "douyin": "https://www.douyin.com/",
    }
    
    if platform not in login_urls:
        raise ValueError(f"不支持平台 {platform}")
    
    session = {
        "platform": platform,
        "account_id": account_id,
        "account_label": label,
        "status": "waiting",  # waiting / waiting_verify / success / expired
        "phase": "qr",  # qr / scanned / verify / success / expired
        "verify_kind": None,  # sms / slider / unknown
        "hint": "用手机 App 扫一扫上面的二维码",
        "escalated": False,
        "headed": headed,  # 有头窗口在用户本机；远程用时它帮不上忙，要靠短信验证
        "qr_image": None,
        "page": None,
        "browser": None,
        "context": None,
    }
    
    try:
        from playwright.async_api import async_playwright
        
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(
            channel="chrome",
            headless=not headed,  # headed=True 时拉起有头窗口，由用户直接扫码
            args=[
                '--disable-blink-features=AutomationControlled',  # 反自动化检测
                '--no-sandbox',
                '--disable-dev-shm-usage',
            ]
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
        )
        
        # 注入反检测脚本
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
        """)
        page = await context.new_page()
        
        # 用domcontentloaded，不用networkidle，快很多，加20秒超时
        await page.goto(login_urls[platform], wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(3)  # 等页面加载和二维码渲染
        
        # 截图二维码区域 - 通用逻辑：找正方形的img
        if platform == "bilibili":
            qr_bytes = None
            # 找所有img，找正方形的
            imgs = await page.query_selector_all("img")
            best_qr = None
            best_score = 0
            for img in imgs:
                box = await img.bounding_box()
                if not box:
                    continue
                w, h = box["width"], box["height"]
                # 只要是正方形，宽高在80-500之间就行
                if w < 80 or h < 80 or w > 500 or h > 500:
                    continue
                if abs(w - h) > w * 0.2:  # 宽高差不超过20%
                    continue
                # 优先选尺寸200左右的（二维码一般是200x200）
                score = 100 - abs(w - 200)
                if score > best_score:
                    best_score = score
                    best_qr = img
            
            if best_qr:
                qr_bytes = await best_qr.screenshot()
            
            # 找不到就试canvas
            if not qr_bytes:
                canvases = await page.query_selector_all("canvas")
                for c in canvases:
                    box = await c.bounding_box()
                    if box and box["width"] > 80:
                        qr_bytes = await c.screenshot()
                        break
            
            # 都找不到就整个页面截图
            if not qr_bytes:
                qr_bytes = await page.screenshot()
        elif platform == "douyin":
            # 抖音：登录弹窗容器优先。点登录按钮只做短超时尝试——
            # 首页那个按钮常被浮层挡住，默认 30 秒超时会把整次请求拖死。
            qr_bytes = None
            try:
                # 弹窗刚出来时二维码位置只有抖音 logo 占位，真码是逐格画上去的。
                # 先等二维码节点画稳，再截整个弹窗（保住"扫码/验证码"两个页签）。
                # 二维码节点要逐格画，等它画稳再截；先要干净的二维码本身，
                # 拿不到再退回整个弹窗（保住"扫码 / 验证码"两个页签的上下文）
                await _douyin_qr_ready(page)
                qr_bytes = await _grab_douyin_qr(page) or await _grab_dialog(page)
                if not qr_bytes:
                    btn = await page.query_selector('button:has-text("登录"), div:has-text("登录")')
                    if btn:
                        try:
                            await btn.click(timeout=3000, force=True)
                        except Exception as e:  # noqa: BLE001
                            logger.info("抖音登录按钮点击未生效：%s", str(e)[:80])
                for _ in range(10):
                    if qr_bytes:
                        break
                    await asyncio.sleep(1)
                    qr_bytes = await _grab_dialog(page)
                    if qr_bytes:
                        break
                    best_qr, best_score = None, 0
                    for img in await page.query_selector_all("img"):
                        box = await img.bounding_box()
                        if not box:
                            continue
                        w, h = box["width"], box["height"]
                        if w < 150 or h < 150 or w > 250 or h > 250 or abs(w - h) > w * 0.1:
                            continue
                        score = 100 - abs(w - 180)
                        if score > best_score:
                            best_score, best_qr = score, img
                    if best_qr:
                        qr_bytes = await best_qr.screenshot()
                        break
                    for c in await page.query_selector_all("canvas"):
                        box = await c.bounding_box()
                        if box and 150 < box["width"] < 250:
                            qr_bytes = await c.screenshot()
                            break
                if not qr_bytes:
                    qr_bytes = await page.screenshot()
            except Exception as e:
                logger.warning("抖音登录弹窗处理失败: %s", e)
                qr_bytes = await page.screenshot()
        else:
            qr_bytes = await page.screenshot()
        
        qr_base64 = base64.b64encode(qr_bytes).decode("utf-8")
        
        session["qr_image"] = f"data:image/png;base64,{qr_base64}"
        session["page"] = page
        session["browser"] = browser
        session["context"] = context
        session["pw"] = pw
        
        _active_sessions[session_id] = session
        
        # 启动后台任务，检测登录状态
        asyncio.create_task(_check_login_status(session_id))
        
        return {
            "session_id": session_id,
            "qr_image": session["qr_image"],
            "status": "waiting",
        }
        
    except Exception:
        logger.exception("启动扫码登录失败")
        if session.get("browser"):
            await session["browser"].close()
        raise


# 扫码登录的完整流程：扫 → 手机确认 → 辅助验证 → 记住登录 → 落 cookie。
# 前三步在无头浏览器里都能"看见"，但辅助验证（滑块）在无头里点不动，
# 这时候只能把会话升级成有头窗口，让用户自己把最后两步走完。
_MAX_POLL_SECONDS = 180
_HEADED_POLL_SECONDS = 900

_VERIFY_TEXTS = ("安全验证", "身份验证", "完成验证", "请完成下列验证", "拖动滑块", "向右滑动")


def _set_phase(session: dict, phase: str, verify_kind: str | None = None) -> None:
    """phase 是给人看的流程位置，status 保持旧取值兼容前端与测试。"""
    session["phase"] = phase
    if verify_kind is not None:
        session["verify_kind"] = verify_kind
    hints = {
        "qr": "用手机 App 扫一扫上面的二维码",
        "scanned": "已扫码，请在手机上点「确认登录」",
        "verify_sms": "需要短信验证：把手机收到的验证码填进来",
        "verify_slider": "需要拖动滑块：无头模式点不了，点「在窗口里继续验证」",
        "verify_unknown": "需要继续完成验证：点「在窗口里继续验证」",
        "success": "登录成功，登录态已保存",
        "expired": "登录超时或二维码已过期，请重新发起",
    }
    if phase == "verify":
        key = f"verify_{session.get('verify_kind') or 'unknown'}"
    else:
        key = phase
    session["hint"] = hints.get(key, "")
    session["status"] = {
        "qr": "waiting",
        "scanned": "waiting",
        "verify": "waiting_verify",
    }.get(phase, phase)


async def _page_text(page, limit: int = 3000) -> str:
    try:
        return (await page.inner_text("body"))[:limit]
    except Exception:  # noqa: BLE001
        return ""


async def _grab_bilibili_qr(page):
    """B 站：找正方形 img / canvas / 整页。"""
    best, best_score = None, 0
    try:
        for img in await page.query_selector_all("img"):
            box = await img.bounding_box()
            if not box:
                continue
            w, h = box["width"], box["height"]
            if w < 80 or h < 80 or w > 500 or h > 500 or abs(w - h) > w * 0.2:
                continue
            score = 100 - abs(w - 200)
            if score > best_score:
                best_score, best = score, img
        if best:
            return await best.screenshot()
        for c in await page.query_selector_all("canvas"):
            box = await c.bounding_box()
            if box and box["width"] > 80:
                return await c.screenshot()
    except Exception:  # noqa: BLE001
        pass
    return await page.screenshot()


async def _grab_douyin_fallback(page):
    """二维码节点和弹窗都拿不到时，退回"找正方形 img / canvas / 整页"。"""
    best, best_score = None, 0
    try:
        for img in await page.query_selector_all("img"):
            box = await img.bounding_box()
            if not box:
                continue
            w, h = box["width"], box["height"]
            if w < 150 or h < 150 or w > 250 or h > 250 or abs(w - h) > w * 0.1:
                continue
            score = 100 - abs(w - 180)
            if score > best_score:
                best_score, best = score, img
        if best:
            return await best.screenshot()
        for c in await page.query_selector_all("canvas"):
            box = await c.bounding_box()
            if box and 150 < box["width"] < 250:
                return await c.screenshot()
    except Exception:  # noqa: BLE001
        pass
    return None


async def _douyin_verify_kind(page) -> str | None:
    """当前是不是辅助验证步骤；是则返回 sms / slider / unknown。"""
    try:
        for inp in await page.query_selector_all("input"):
            ph = (await inp.get_attribute("placeholder") or "")
            if "验证码" in ph or "短信" in ph:
                return "sms"
    except Exception:  # noqa: BLE001
        pass
    text = await _page_text(page)
    if "滑块" in text or "向右滑动" in text or "拖动" in text:
        return "slider"
    for kw in _VERIFY_TEXTS:
        if kw in text:
            return "unknown"
    return None


async def _douyin_phase(page) -> tuple[str, str | None]:
    """抖音当前流程位置：success / qr / verify / scanned / unknown。"""
    if await _douyin_logged_in_in_page(page):
        return "success", None
    if await _grab_douyin_qr(page):
        return "qr", None
    kind = await _douyin_verify_kind(page)
    if kind:
        return "verify", kind
    text = await _page_text(page, 1500)
    if any(k in text for k in ("扫码成功", "请在手机上确认", "已扫描", "手机确认")):
        return "scanned", None
    return "unknown", None


async def _refresh_login_view(session: dict, page, platform: str) -> None:
    """刷新会话里的截图与流程位置（前端每 3 秒取一次）。"""
    try:
        if platform == "douyin":
            phase, kind = await _douyin_phase(page)
            _set_phase(session, phase, kind)
            if phase != "verify":
                await _douyin_qr_ready(page)
                img = (
                    await _grab_douyin_qr(page)
                    or await _grab_dialog(page)
                    or await _grab_douyin_fallback(page)
                )
            else:  # verify：把验证界面本身给人看，照着截图去窗口里操作
                img = await _grab_dialog(page) or await page.screenshot()
        else:
            img = await _grab_bilibili_qr(page)
            _set_phase(session, "qr")
        if img:
            session["qr_image"] = f"data:image/png;base64,{base64.b64encode(img).decode('utf-8')}"
    except Exception:  # noqa: BLE001
        pass  # 截图失败不影响主流程


async def _login_ok(session: dict, page, platform: str) -> bool:
    if platform == "douyin":
        # 决定性判据是 cookie：用户登录成功那一刻 sessionid 就写进 context 了。
        # 页面内 fetch profile/self 要 a_bogus/msToken 签名，常返 status_code=8，
        # 拿它当唯一判据会把"已登录"判成未登录，窗口一直挂到超时（实测踩过）。
        try:
            ok, _ = await _manual_cookie_state("douyin", session["context"])
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            return True
        return await _douyin_logged_in_in_page(page)
    try:
        cookies = await session["context"].cookies()
        if not any(c["name"] == "SESSDATA" for c in cookies):
            return False
        import httpx

        cookie_dict = {c["name"]: c["value"] for c in cookies}
        async with httpx.AsyncClient(timeout=5.0, cookies=cookie_dict) as client:
            resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
            data = resp.json()
        return data.get("code") == 0 and bool(data.get("data", {}).get("isLogin"))
    except Exception:  # noqa: BLE001
        return False


async def _check_login_status(session_id: str):
    """后台轮询：刷新截图与流程位置，登录成功就落 cookie。"""
    session = _active_sessions.get(session_id)
    if not session:
        return

    platform = session["platform"]
    deadline = _MAX_POLL_SECONDS

    try:
        i = 0
        while i < deadline:
            i += 1
            await asyncio.sleep(1)

            page = session.get("page")  # 升级成有头窗口后这里会换对象
            if page is None:
                continue
            if session.get("escalated") and deadline < _HEADED_POLL_SECONDS:
                # 人要在真窗口里拖滑块、看短信，给足 15 分钟
                deadline = _HEADED_POLL_SECONDS

            if i % 2 == 1:  # 第一轮就先出一帧，用户不必干等 2 秒
                await _refresh_login_view(session, page, platform)

            if await _login_ok(session, page, platform):
                session["save_login_clicked"] = False
                if platform == "douyin":
                    # 「是否记住登录」不点是，浏览器不留登录态；这一步是必经的
                    session["save_login_clicked"] = await _confirm_save_login(page)
                    await asyncio.sleep(1.0)
                cookies = await session["context"].cookies()
                saved = cookie_store.save_cookies(
                    platform,
                    _cookies_to_netscape(cookies),
                    account_id=session.get("account_id"),
                    label=session.get("account_label"),
                )
                session["account_id"] = (saved or {}).get("account_id")
                session["account_label"] = None
                _set_phase(session, "success")
                logger.info("扫码登录成功: %s", platform)
                break

        if session.get("phase") != "success":
            _set_phase(session, "expired")

    except Exception:
        logger.exception("检查登录状态失败")
        _set_phase(session, "expired")
    finally:
        try:
            if session.get("browser"):
                await session["browser"].close()
            if session.get("pw"):
                await session["pw"].stop()
        except Exception:  # noqa: BLE001
            pass


async def escalate_to_headed(session_id: str) -> dict:
    """把无头会话升级成有头窗口：带着已有 cookie 打开，让用户把验证走完。"""
    session = _active_sessions.get(session_id)
    if not session:
        return {"ok": False, "message": "会话不存在"}
    if session.get("escalated"):
        return {"ok": True, "message": "已经在有头窗口里了"}

    pw = session.get("pw")
    old_browser = session.get("browser")
    try:
        cookies = await session["context"].cookies() if session.get("context") else []
        browser = await pw.chromium.launch(
            channel="chrome",
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
        )
        if cookies:
            await context.add_cookies(cookies)
        page = await context.new_page()
        url = "https://www.douyin.com/" if session["platform"] == "douyin" else "https://passport.bilibili.com/login"
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)

        session.update(page=page, browser=browser, context=context, escalated=True, headed=True)
        _set_phase(session, "verify", session.get("verify_kind") or "unknown")
        logger.info("扫码登录已升级为有头窗口: %s", session["platform"])

        if old_browser:
            try:
                await old_browser.close()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "message": "已打开浏览器窗口，请在窗口里完成验证"}
    except Exception as e:  # noqa: BLE001
        logger.exception("升级有头窗口失败")
        return {"ok": False, "message": f"打开窗口失败：{e}"}


def get_qr_login_status(session_id: str) -> dict:
    """查询登录状态，同时返回最新的二维码图片。"""
    session = _active_sessions.get(session_id)
    if not session:
        return {"status": "not_found"}
    
    return {
        "session_id": session_id,
        "status": session["status"],
        "phase": session.get("phase", "qr"),
        "hint": session.get("hint", ""),
        "verify_kind": session.get("verify_kind"),
        "escalated": bool(session.get("escalated")),
        "headed": bool(session.get("headed")),
        "platform": session["platform"],
        "qr_image": session.get("qr_image"),  # 最新一帧：二维码 / 验证页截图
        "save_login_clicked": session.get("save_login_clicked"),
    }


async def submit_verify_code(session_id: str, code: str) -> dict:
    """用户输入手机验证码，自动填入页面并提交。"""
    session = _active_sessions.get(session_id)
    if not session:
        return {"ok": False, "message": "会话不存在"}
    
    page = session.get("page")
    if not page:
        return {"ok": False, "message": "页面不存在"}
    
    try:
        # 找验证码输入框
        inputs = await page.query_selector_all("input")
        code_input = None
        for inp in inputs:
            placeholder = await inp.get_attribute("placeholder") or ""
            type_ = await inp.get_attribute("type") or ""
            if "验证码" in placeholder or "code" in type_.lower():
                code_input = inp
                break
        
        if not code_input:
            return {"ok": False, "message": "找不到验证码输入框"}
        
        # 填入验证码
        await code_input.fill(code)
        await asyncio.sleep(0.5)
        
        # 找确认按钮并点击
        buttons = await page.query_selector_all("button")
        for btn in buttons:
            text = await btn.inner_text()
            if "确认" in text or "登录" in text or "提交" in text:
                await btn.click()
                break
        
        await asyncio.sleep(3)  # 等提交
        
        return {"ok": True, "message": "验证码已提交，请等待登录结果"}
    except Exception as e:
        return {"ok": False, "message": f"提交验证码失败: {str(e)}"}


def _cookies_to_netscape(cookies: list[dict]) -> str:
    """把Playwright的cookie列表转成Netscape格式。"""
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c.get("domain", "")
        include_flag = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.get("path", "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        raw_exp = c.get("expires", 0) or 0
        try:
            exp_i = int(raw_exp)
        except (TypeError, ValueError):
            exp_i = 0
        # Playwright 用 -1 表示会话 cookie；Netscape 约定写 0，写 -1 会被 yt-dlp 当过期
        expires = str(exp_i if exp_i > 0 else 0)
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(f"{domain}\t{include_flag}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
    return "\n".join(lines)


# ---------- 常驻有头窗口登录（绕开辅助验证死路） ----------
#
# 抖音扫码到「辅助验证」这一步必须有人在真窗口里拖滑块 / 收短信，
# 任何"自动点"都是猜测且会把流程带偏。因此提供第二种通道：
# 用**持久化用户目录**拉起真 Chrome，用户在里面把扫码→确认→辅助验证→记住登录
# 一次走完；后端只负责两件事：①认出已经登录 ②把 cookie 落盘。
# 持久目录的好处是登录态留在本机 Chrome profile 里，下次连登录都省了。

_PROFILE_ROOT = Path(__file__).resolve().parents[2] / "data" / "browser-profiles"
_manual_sessions: dict[str, dict] = {}

_LOGIN_URLS = {
    "bilibili": "https://passport.bilibili.com/login",
    "douyin": "https://www.douyin.com/",
}


# 抖音网页登录后必定出现的 cookie（任一条有值即可认定已登录）
# 只认登录后才有的凭证：passport_csrf_token / ttwid / s_v_web_id 游客也会下发，不能算
_DOUYIN_LOGIN_COOKIES = (
    "sessionid",
    "sessionid_ss",
    "sid_tt",
    "sid_guard",
    "uid_tt",
    "uid_tt_ss",
)


async def _manual_cookie_state(platform: str, context) -> tuple[bool, list[str]]:
    """只看 cookie 判断窗口里登没登。

    不再拿 ``/aweme/v1/web/user/profile/self/`` 做否决条件：该接口要求
    ``a_bogus``/``msToken`` 签名，页面内 fetch 也常返回 ``status_code=8``，
    明明登录成功却被判失败、窗口一直挂到超时（实测踩过）。
    """
    try:
        cookies = await context.cookies()
    except Exception:  # noqa: BLE001
        return False, []
    names = {c.get("name") for c in cookies if c.get("value")}
    if platform == "douyin":
        hits = [n for n in _DOUYIN_LOGIN_COOKIES if n in names]
        return bool(hits), hits
    hits = [n for n in ("SESSDATA",) if n in names]
    return bool(hits), hits


async def _manual_logged_in(platform: str, context) -> bool:
    ok, _ = await _manual_cookie_state(platform, context)
    return ok


async def start_manual_login(
    platform: str,
    account_id: str | None = None,
    label: str | None = None,
) -> dict:
    """拉起持久化有头窗口，交给用户手动完成整条登录链路。"""
    if platform not in _LOGIN_URLS:
        raise ValueError(f"不支持平台 {platform}")

    from playwright.async_api import async_playwright

    session_id = uuid.uuid4().hex
    # 一个账号一个 profile：同一 profile 里登录第二个号只会拿回第一个号的会话
    profile_dir = _PROFILE_ROOT / platform / (account_id or "default")
    profile_dir.mkdir(parents=True, exist_ok=True)

    pw = await async_playwright().start()
    context = await pw.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel="chrome",
        headless=False,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--window-size=1280,860",
        ],
        viewport={"width": 1280, "height": 800},
    )
    await context.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    )
    page = context.pages[0] if context.pages else await context.new_page()
    try:
        await page.goto(_LOGIN_URLS[platform], wait_until="domcontentloaded", timeout=20000)
    except Exception:  # noqa: BLE001
        pass  # 打不开也让窗口留着，用户自己刷新

    session = {
        "platform": platform,
        "pw": pw,
        "context": context,
        "status": "waiting",
        "logged_in": False,
        "saved": False,
        "account_id": account_id,
        "account_label": label,
        "profile": str(profile_dir),
        "message": "窗口已打开：扫码 → 手机确认 → 完成辅助验证 → 选「是」记住登录",
    }
    _manual_sessions[session_id] = session
    asyncio.create_task(_watch_manual_login(session_id))
    return {
        "ok": True,
        "session_id": session_id,
        "platform": platform,
        "account_id": account_id,
        "label": label,
        "profile": str(profile_dir),
        "message": session["message"],
    }


async def _watch_manual_login(session_id: str, limit_seconds: int = 600) -> None:
    """后台盯着持久窗口：一登录就自动落 cookie，不用用户再点一次。"""
    session = _manual_sessions.get(session_id)
    if not session:
        return
    try:
        for _ in range(limit_seconds):
            await asyncio.sleep(1)
            if session.get("saved"):
                return
            context = session.get("context")
            if context is None:
                return
            ok, hits = await _manual_cookie_state(session["platform"], context)
            if ok:
                session["logged_in"] = True
                session["status"] = "success"
                session["message"] = f"检测到登录（{', '.join(hits)}），正在保存…"
                result = await _save_manual_cookies(session)
                session["saved"] = bool(result.get("ok"))
                session["message"] = result.get("message", "")
                if result.get("ok"):
                    await asyncio.sleep(2)  # 留一帧给前端轮询看到"已保存"
                    await close_manual_login(session_id, forget=False)
                    session["closed"] = True
                    session["message"] = f"{result['message']}，窗口已自动关闭"
                return
        session["status"] = "expired"
        session["message"] = "10 分钟没检测到登录凭证；窗口先留着，走完流程后可点「我已登录，立即保存」"
    except Exception:  # noqa: BLE001
        logger.exception("监听持久窗口登录状态失败")
        session["status"] = "error"
        session["message"] = "监听登录状态出错，请重开窗口"


async def _save_manual_cookies(session: dict) -> dict:
    try:
        cookies = await session["context"].cookies()
        if not cookies:
            return {"ok": False, "message": "窗口里没有 cookie，可能还没登录"}
        ok, hits = await _manual_cookie_state(session["platform"], session["context"])
        if not ok:
            names = sorted({c.get("name", "") for c in cookies if c.get("name")})
            shown = "、".join(names[:12]) + ("…" if len(names) > 12 else "")
            return {
                "ok": False,
                "message": (
                    "没读到登录凭证 cookie（窗口里现有：" + (shown or "空")
                    + "）。确认手机端已点「确认登录」并走完辅助验证"
                ),
                "cookie_names": names,
            }
        saved = cookie_store.save_cookies(
            session["platform"],
            _cookies_to_netscape(cookies),
            account_id=session.get("account_id"),
            label=session.get("account_label"),
        )
        aid = (saved or {}).get("account_id")
        session["account_id"] = aid
        session["account_label"] = None  # 标签只在新建时用一次
        # 落盘后回读，断了"写了但状态没变"的假成功
        path = (
            cookie_store.account_path(session["platform"], aid)
            if aid
            else cookie_store.cookie_path(session["platform"])
        )
        raw = path.read_text(encoding="utf-8", errors="ignore") if path.exists() else ""
        lines = [ln for ln in raw.splitlines() if ln and not ln.startswith("#")]
        if not lines:
            return {"ok": False, "message": "cookie 写入后回读为空，请重试"}
        logger.info(
            "持久窗口登录态已保存: %s，%s 条 cookie，命中 %s",
            session["platform"], len(lines), ",".join(hits),
        )
        # 存完顺手校验一次，卡片状态直接从"待验证"变成"登录有效"
        asyncio.create_task(_post_save_verify(session["platform"]))
        # 再顺手把昵称/头像抓回来，账号条上就不是"账号1 / 账号2"了
        if aid:
            asyncio.create_task(_post_save_profile(session["platform"], aid))
        return {
            "ok": True,
            "message": f"登录态已保存（{len(lines)} 条 cookie，凭证：{', '.join(hits)}）",
            "cookie_count": len(lines),
            "cookie_keys": hits,
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("保存登录态失败")
        return {"ok": False, "message": f"保存失败：{e}"}


async def _post_save_verify(platform: str) -> None:
    """落盘后做一次真实登录态校验，失败只记日志、不动状态。"""
    try:
        st = await cookie_store.verify_cookie(platform)
        logger.info("登录态校验结果 %s: %s %s", platform, st.get("status"), st.get("note", ""))
    except Exception:  # noqa: BLE001
        logger.warning("登录态校验异常: %s", platform, exc_info=True)


async def _post_save_profile(platform: str, account_id: str) -> None:
    """登录成功后补昵称/头像，失败只记日志。"""
    try:
        from app.media import account_profile

        prof = await account_profile.refresh_profile(platform, account_id)
        logger.info("账号资料补全 %s/%s: %s", platform, account_id, prof)
    except Exception:  # noqa: BLE001
        logger.warning("账号资料补全失败: %s/%s", platform, account_id, exc_info=True)


def get_manual_login_status(session_id: str) -> dict:
    session = _manual_sessions.get(session_id)
    if not session:
        return {"status": "not_found"}
    return {
        "session_id": session_id,
        "platform": session["platform"],
        "status": session["status"],
        "logged_in": bool(session.get("logged_in")),
        "saved": bool(session.get("saved")),
        "message": session.get("message", ""),
        "closed": bool(session.get("closed")),
        "profile": session.get("profile"),
    }


async def save_manual_login(session_id: str, close: bool = True) -> dict:
    """用户点「我已登录」：立刻读 cookie 落盘并关窗口。"""
    session = _manual_sessions.get(session_id)
    if not session:
        return {"ok": False, "message": "会话不存在"}
    result = await _save_manual_cookies(session)
    if result.get("ok"):
        session["saved"] = True
        session["logged_in"] = True
        session["status"] = "success"
        session["message"] = result["message"]
    if close:
        await close_manual_login(session_id, forget=False)
        session["closed"] = True
    return result


async def close_manual_login(session_id: str, forget: bool = True) -> dict:
    """关窗口。``forget=False`` 时保留会话记录，前端还能读到最终状态。"""
    session = _manual_sessions.get(session_id) if not forget else _manual_sessions.pop(session_id, None)
    if not session:
        return {"ok": True, "message": "窗口已关闭"}
    for key in ("context", "pw"):
        obj = session.get(key)
        if not obj:
            continue
        try:
            await (obj.close() if key == "context" else obj.stop())
        except Exception:  # noqa: BLE001
            pass
        session[key] = None
    session["closed"] = True
    return {"ok": True, "message": "窗口已关闭"}
