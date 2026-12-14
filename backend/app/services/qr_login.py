"""扫码登录服务：用Playwright打开登录页，自动获取cookie。"""
import asyncio
import base64
import logging
import uuid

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


async def start_qr_login(platform: str, headed: bool = True) -> dict:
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
        "status": "waiting",  # waiting / scanning / success / expired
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


async def _check_login_status(session_id: str):
    """后台轮询，检查是否登录成功，同时定时刷新二维码。"""
    session = _active_sessions.get(session_id)
    if not session:
        return
    
    page = session["page"]
    platform = session["platform"]
    
    try:
        for i in range(180):  # 最多等180秒（有头窗口里扫码/短信可能更慢）
            await asyncio.sleep(1)
            
            # 每3秒刷新一次二维码（B站二维码会自动刷新）
            if i % 3 == 0 and session["status"] == "waiting":
                try:
                    qr_bytes = None
                    if platform == "bilibili":
                        # 找正方形img，选最优的
                        imgs = await page.query_selector_all("img")
                        best_qr = None
                        best_score = 0
                        for img in imgs:
                            box = await img.bounding_box()
                            if not box:
                                continue
                            w, h = box["width"], box["height"]
                            if w < 80 or h < 80 or w > 500 or h > 500:
                                continue
                            if abs(w - h) > w * 0.2:
                                continue
                            score = 100 - abs(w - 200)
                            if score > best_score:
                                best_score = score
                                best_qr = img
                        
                        if best_qr:
                            qr_bytes = await best_qr.screenshot()
                        
                        # 找不到试canvas
                        if not qr_bytes:
                            canvases = await page.query_selector_all("canvas")
                            for c in canvases:
                                box = await c.bounding_box()
                                if box and box["width"] > 80:
                                    qr_bytes = await c.screenshot()
                                    break
                        
                        # 都找不到才整页截图
                        if not qr_bytes:
                            qr_bytes = await page.screenshot()
                    elif platform == "douyin":
                        # 抖音：优先截二维码节点（清晰完整），其次截弹窗容器，最后才找 img
                        qr_bytes = await _grab_douyin_qr(page) or await _grab_dialog(page)
                        best_score = 0
                        for img in ([] if qr_bytes else await page.query_selector_all("img")):
                            box = await img.bounding_box()
                            if not box:
                                continue
                            w, h = box["width"], box["height"]
                            # 二维码尺寸：150-250之间，正方形
                            if w < 150 or h < 150 or w > 250 or h > 250:
                                continue
                            if abs(w - h) > w * 0.1:
                                continue
                            # 排除头像（头像一般有圆角或者是圆形的，但我们先靠尺寸判断）
                            score = 100 - abs(w - 180)
                            if score > best_score:
                                best_score = score
                                qr_bytes = await img.screenshot()
                        
                        # 找不到试canvas
                        if not qr_bytes:
                            canvases = await page.query_selector_all("canvas")
                            for c in canvases:
                                box = await c.bounding_box()
                                if box and 150 < box["width"] < 250:
                                    qr_bytes = await c.screenshot()
                                    break
                        
                        # 如果找不到二维码了，说明进入了验证步骤
                        if not qr_bytes:
                            # 如果刚进入验证状态
                            if session["status"] == "waiting":
                                session["status"] = "waiting_verify"
                                try:
                                    # 自动点击"手机验证"、"短信登录"选项，切换到验证码登录
                                    buttons = await page.query_selector_all("div, span, button")
                                    for btn in buttons:
                                        text = await btn.inner_text()
                                        text = text.strip()
                                        if "手机" in text or "短信" in text or "验证码" in text:
                                            if len(text) < 15:
                                                await btn.click()
                                                logger.info("已自动切换到验证方式: %s", text)
                                                await asyncio.sleep(2)  # 等页面加载
                                                break
                                except Exception as e:
                                    logger.warning("切换验证方式失败: %s", e)
                                
                                # 截整个验证页面
                                qr_bytes = await page.screenshot()
                                session["qr_image"] = f"data:image/png;base64,{base64.b64encode(qr_bytes).decode('utf-8')}"
                        else:
                            # 找到新二维码了，恢复waiting状态
                            session["status"] = "waiting"
                    else:
                        qr_bytes = await page.screenshot()
                    
                    if qr_bytes:
                        qr_base64 = base64.b64encode(qr_bytes).decode("utf-8")
                        session["qr_image"] = f"data:image/png;base64,{qr_base64}"
                except Exception:
                    pass  # 截图失败不影响主流程
            
            # 检查是否登录成功：更严格的验证
            cookies = await session["context"].cookies()
            cookie_names = [c["name"] for c in cookies]
            
            login_success = False
            if platform == "bilibili":
                # B站登录成功后有SESSDATA，再请求接口确认
                if "SESSDATA" in cookie_names:
                    try:
                        import httpx
                        cookie_dict = {c["name"]: c["value"] for c in cookies}
                        async with httpx.AsyncClient(timeout=5.0, cookies=cookie_dict) as client:
                            resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
                            data = resp.json()
                            if data.get("code") == 0 and data.get("data", {}).get("isLogin"):
                                login_success = True
                    except Exception:  # noqa: BLE001
                        pass
            else:
                # 抖音：不能只看cookie，要确认真的能拿到用户信息
                if "sessionid" in cookie_names or "sessionid_ss" in cookie_names:
                    try:
                        import httpx
                        cookie_dict = {c["name"]: c["value"] for c in cookies}
                        async with httpx.AsyncClient(timeout=5.0, cookies=cookie_dict) as client:
                            resp = await client.get("https://www.douyin.com/aweme/v1/web/user/profile/self/")
                            data = resp.json()
                            # 必须真的拿到用户数据才算登录成功
                            if data.get("status_code") == 0 and data.get("user") and data["user"].get("nickname"):
                                login_success = True
                    except Exception:  # noqa: BLE001
                        pass
            
            if login_success:
                await asyncio.sleep(1.5)  # 等cookie加载完整

                # 抖音登录成功后常弹「是否保存登录」：点「是」才会让浏览器记住登录态
                save_clicked = False
                if platform == "douyin":
                    save_clicked = await _confirm_save_login(page)
                    if save_clicked:
                        await asyncio.sleep(1.0)
                        cookies = await session["context"].cookies()

                # 导出cookie
                cookie_text = _cookies_to_netscape(cookies)

                # 保存
                cookie_store.save_cookies(platform, cookie_text)
                session["save_login_clicked"] = save_clicked
                
                session["status"] = "success"
                logger.info(f"扫码登录成功: {platform}")
                break
        
        if session["status"] != "success":
            session["status"] = "expired"
            
    except Exception:
        logger.exception("检查登录状态失败")
        session["status"] = "expired"
    finally:
        # 清理资源
        try:
            if session.get("browser"):
                await session["browser"].close()
            if session.get("pw"):
                await session["pw"].stop()
        except Exception:  # noqa: BLE001
            pass


def get_qr_login_status(session_id: str) -> dict:
    """查询登录状态，同时返回最新的二维码图片。"""
    session = _active_sessions.get(session_id)
    if not session:
        return {"status": "not_found"}
    
    return {
        "session_id": session_id,
        "status": session["status"],
        "platform": session["platform"],
        "qr_image": session.get("qr_image"),  # 最新的二维码截图（有头窗口里才是实时的）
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
        expires = str(int(c.get("expires", 0))) if c.get("expires") else "0"
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(f"{domain}\t{include_flag}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
    return "\n".join(lines)
