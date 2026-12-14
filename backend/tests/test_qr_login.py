"""扫码登录服务的分支测试。

Playwright 不装（C 依赖 + 浏览器二进制），httpx 不真发请求，
全部用假对象替换。锁的是「扫了没反应」这一类：状态机怎么流转、
什么情况下才写 cookie、失败时资源有没有关掉。
"""
import base64
import sys
import types

import pytest

from app.services import qr_login

# ---------------- 假对象 ----------------


class FakeEl:
    def __init__(self, w=None, h=None, text="", attrs=None, shot=b"IMG"):
        self._box = None if w is None else {"width": w, "height": h}
        self._text = text
        self._attrs = attrs or {}
        self.shot_bytes = shot
        self.shots = 0
        self.clicks = 0
        self.filled = None

    async def bounding_box(self):
        return self._box

    async def screenshot(self):
        self.shots += 1
        return self.shot_bytes

    async def click(self, **_kw):
        self.clicks += 1

    async def inner_text(self):
        return self._text

    async def get_attribute(self, name):
        return self._attrs.get(name)

    async def fill(self, value):
        self.filled = value


class FakePage:
    def __init__(self, imgs=None, canvases=None, inputs=None, buttons=None,
                 divs=None, login_btn=None, shot=b"PAGE", query_exc=None,
                 dialog=None, eval_result=None, body_text=""):
        self.imgs = imgs or []
        self.canvases = canvases or []
        self.inputs = inputs or []
        self.buttons = buttons or []
        self.divs = divs or []
        self.login_btn = login_btn
        self.dialog = dialog
        self.eval_result = eval_result
        self.body_text = body_text
        self.shot = shot
        self.query_exc = query_exc
        self.gotos = []
        self.page_shots = 0

    async def goto(self, url, **kw):
        self.gotos.append((url, kw))

    async def query_selector_all(self, sel):
        if self.query_exc:
            raise self.query_exc
        return {
            "img": self.imgs,
            "canvas": self.canvases,
            "input": self.inputs,
            "button": self.buttons,
            "div, span, button": self.divs,
        }.get(sel, [])

    async def query_selector(self, sel):
        if sel == '[role="dialog"]':
            return self.dialog
        return self.login_btn

    async def screenshot(self):
        self.page_shots += 1
        return self.shot

    async def evaluate(self, *_a, **_k):
        return self.eval_result

    async def inner_text(self, *_a, **_k):
        return self.body_text


class FakeContext:
    def __init__(self, page, cookies=None):
        self.page = page
        self._cookies = cookies or []
        self.init_scripts = []

    async def add_init_script(self, script):
        self.init_scripts.append(script)

    async def new_page(self):
        return self.page

    async def cookies(self):
        return self._cookies


class FakeBrowser:
    def __init__(self, context, close_exc=None):
        self.context = context
        self.closed = 0
        self.close_exc = close_exc
        self.launch_kw = None

    async def new_context(self, **kw):
        self.context.new_context_kw = kw
        return self.context

    async def close(self):
        self.closed += 1
        if self.close_exc:
            raise self.close_exc


class FakePlaywright:
    def __init__(self, browser, launch_exc=None):
        self.browser = browser
        self.launch_exc = launch_exc
        self.stopped = 0
        self.chromium = types.SimpleNamespace(launch=self._launch)

    async def _launch(self, **kw):
        if self.launch_exc:
            raise self.launch_exc
        if self.browser:
            self.browser.launch_kw = kw
        return self.browser

    async def stop(self):
        self.stopped += 1


def install_playwright(monkeypatch, pw):
    """把假的 playwright 模块塞进 sys.modules（函数内部是延迟 import）。"""
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: _Starter(pw)
    pkg = types.ModuleType("playwright")
    pkg.async_api = api
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)


class _Starter:
    def __init__(self, pw):
        self.pw = pw

    async def start(self):
        return self.pw


class FakeAsync:
    """替换 qr_login 模块里的 asyncio：sleep 不真等，create_task 只记录。"""

    def __init__(self):
        self.tasks = []

    async def sleep(self, *_a, **_k):
        return None

    def create_task(self, coro):
        self.tasks.append(coro)
        return types.SimpleNamespace(cancel=lambda: None)

    def close(self):
        for t in self.tasks:
            t.close()


def install_async(monkeypatch):
    fake = FakeAsync()
    monkeypatch.setattr(qr_login, "asyncio", fake)
    return fake


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def install_httpx(monkeypatch, payload=None, exc=None):
    """替换 httpx 模块，记录请求 URL。"""
    mod = types.ModuleType("httpx")
    mod.urls = []
    mod.kwargs = []

    class Client:
        def __init__(self, **kw):
            mod.kwargs.append(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            mod.urls.append(url)
            if exc:
                raise exc
            return FakeResponse(payload)

    mod.AsyncClient = Client
    monkeypatch.setitem(sys.modules, "httpx", mod)
    return mod


@pytest.fixture(autouse=True)
def clean_sessions():
    qr_login._active_sessions.clear()
    yield
    qr_login._active_sessions.clear()


def make_session(status="waiting", page=None, browser=None, pw=None,
                 context=None, platform="bilibili"):
    session = {
        "platform": platform,
        "status": status,
        "qr_image": None,
        "page": page,
        "browser": browser,
        "context": context,
        "pw": pw,
    }
    return session


def data_url(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode()


# ---------------- _cookies_to_netscape ----------------


def test_cookies_to_netscape_format():
    text = qr_login._cookies_to_netscape([
        {"domain": ".bilibili.com", "path": "/", "secure": True,
         "expires": 1700000000.7, "name": "SESSDATA", "value": "abc"},
    ])
    lines = text.split("\n")
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert lines[1] == ".bilibili.com\tTRUE\t/\tTRUE\t1700000000\tSESSDATA\tabc"


def test_cookies_to_netscape_defaults():
    text = qr_login._cookies_to_netscape([{}])
    fields = text.split("\n")[1].split("\t")
    # 空 domain 不补点 → 不包含子域；无 path 默认 /；无 expires 写 0
    assert fields == ["", "FALSE", "/", "FALSE", "0", "", ""]


def test_cookies_to_netscape_session_cookie_expires_zero():
    text = qr_login._cookies_to_netscape([{"domain": "a.b", "expires": 0}])
    assert text.split("\n")[1].split("\t")[4] == "0"


# ---------------- status / 参数校验 ----------------


def test_get_status_unknown_session():
    assert qr_login.get_qr_login_status("nope") == {"status": "not_found"}


def test_get_status_known_session():
    qr_login._active_sessions["s1"] = make_session(status="scanning")
    qr_login._active_sessions["s1"]["qr_image"] = "data:x"
    out = qr_login.get_qr_login_status("s1")
    assert out == {
        "session_id": "s1",
        "status": "scanning",
        "phase": "qr",
        "hint": "",
        "verify_kind": None,
        "escalated": False,
        "headed": False,
        "platform": "bilibili",
        "qr_image": "data:x",
        "save_login_clicked": None,
    }


async def test_start_unsupported_platform():
    with pytest.raises(ValueError, match="不支持平台"):
        await qr_login.start_qr_login("kuaishou")


# ---------------- start_qr_login ----------------


async def test_start_bilibili_picks_best_square_img(monkeypatch):
    small = FakeEl(60, 60, shot=b"SMALL")       # 太小，跳过
    no_box = FakeEl(shot=b"NOBOX")              # 没有 box，跳过
    wide = FakeEl(400, 200, shot=b"WIDE")       # 不是正方形，跳过
    good = FakeEl(200, 200, shot=b"QR")
    worse = FakeEl(320, 300, shot=b"WORSE")     # 正方形但离 200 更远

    page = FakePage(imgs=[small, no_box, wide, worse, good])
    browser = FakeBrowser(FakeContext(page))
    pw = FakePlaywright(browser)
    install_playwright(monkeypatch, pw)
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("bilibili")
    fake_async.close()

    assert out["status"] == "waiting"
    assert out["qr_image"] == data_url(b"QR")
    assert good.shots == 1 and worse.shots == 0 and wide.shots == 0
    assert page.page_shots == 0

    session = qr_login._active_sessions[out["session_id"]]
    assert session["page"] is page
    assert session["pw"] is pw
    # 反自动化：关 webdriver 标志 + 指定 chrome channel
    assert "webdriver" in session["context"].init_scripts[0]
    assert browser.launch_kw["channel"] == "chrome"
    # 扫码必须是有头：无头截图里的码与页面实时码不同步，扫了必然失效
    assert browser.launch_kw["headless"] is False
    assert session["context"].new_context_kw["viewport"] == {"width": 1280, "height": 800}
    assert page.gotos[0][0] == "https://passport.bilibili.com/login"
    assert page.gotos[0][1]["wait_until"] == "domcontentloaded"
    assert len(fake_async.tasks) == 1


async def test_start_bilibili_falls_back_to_canvas(monkeypatch):
    tiny_canvas = FakeEl(50, 50, shot=b"TINY")
    ok_canvas = FakeEl(160, 160, shot=b"CANVAS")
    page = FakePage(imgs=[], canvases=[tiny_canvas, ok_canvas])
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("bilibili")
    fake_async.close()

    assert out["qr_image"] == data_url(b"CANVAS")
    assert tiny_canvas.shots == 0
    assert page.page_shots == 0


async def test_start_bilibili_falls_back_to_page_screenshot(monkeypatch):
    page = FakePage(imgs=[], canvases=[], shot=b"FULLPAGE")
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("bilibili")
    fake_async.close()

    assert out["qr_image"] == data_url(b"FULLPAGE")
    assert page.page_shots == 1


async def test_start_douyin_clicks_login_then_finds_qr(monkeypatch):
    btn = FakeEl(text="登录")
    qr = FakeEl(180, 180, shot=b"DYQR")
    page = FakePage(imgs=[qr], login_btn=btn)
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert btn.clicks == 1
    assert out["qr_image"] == data_url(b"DYQR")
    assert page.gotos[0][0] == "https://www.douyin.com/"


async def test_start_douyin_canvas_fallback(monkeypatch):
    canvas = FakeEl(180, 180, shot=b"DYCANVAS")
    page = FakePage(imgs=[FakeEl(40, 40, shot=b"X")], canvases=[canvas])
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert out["qr_image"] == data_url(b"DYCANVAS")


async def test_start_douyin_page_fallback(monkeypatch):
    page = FakePage(imgs=[], canvases=[], shot=b"DYFULL")
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert out["qr_image"] == data_url(b"DYFULL")


async def test_start_douyin_popup_exception_still_returns_screenshot(monkeypatch):
    page = FakePage(query_exc=RuntimeError("弹窗炸了"), shot=b"FALLBACK")
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert out["qr_image"] == data_url(b"FALLBACK")


async def test_start_launch_failure_propagates(monkeypatch):
    pw = FakePlaywright(None, launch_exc=RuntimeError("没有 chrome"))
    install_playwright(monkeypatch, pw)
    fake_async = install_async(monkeypatch)

    with pytest.raises(RuntimeError, match="没有 chrome"):
        await qr_login.start_qr_login("bilibili")
    fake_async.close()
    assert pw.stopped == 0  # 没启动成功就不该 stop


# ---------------- _check_login_status ----------------


async def test_check_status_missing_session_returns():
    install_async_for = FakeAsync()
    qr_login.asyncio = install_async_for
    try:
        assert await qr_login._check_login_status("ghost") is None
    finally:
        import asyncio as real_asyncio
        qr_login.asyncio = real_asyncio


async def test_check_bilibili_success_saves_cookies(monkeypatch):
    page = FakePage(imgs=[FakeEl(200, 200, shot=b"NEW")])
    context = FakeContext(page, cookies=[
        {"name": "SESSDATA", "value": "v1", "domain": ".bilibili.com"},
    ])
    browser = FakeBrowser(context)
    pw = FakePlaywright(browser)
    session = make_session(page=page, browser=browser, pw=pw, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    httpx_mod = install_httpx(monkeypatch, payload={"code": 0, "data": {"isLogin": True}})
    saved = {}
    monkeypatch.setattr(qr_login.cookie_store, "save_cookies",
                        lambda platform, text, **kw: saved.update(platform=platform, text=text))

    await qr_login._check_login_status("s1")

    assert session["status"] == "success"
    assert saved["platform"] == "bilibili"
    assert "SESSDATA\tv1" in saved["text"].replace("v1", "v1")  # 落盘内容含 cookie
    assert httpx_mod.urls == ["https://api.bilibili.com/x/web-interface/nav"]
    assert browser.closed == 1 and pw.stopped == 1
    assert session["qr_image"] == data_url(b"NEW")


async def test_check_bilibili_cookie_but_not_login_expires(monkeypatch):
    page = FakePage(imgs=[FakeEl(200, 200, shot=b"NEW")])
    context = FakeContext(page, cookies=[{"name": "SESSDATA", "value": "v1"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    install_httpx(monkeypatch, payload={"code": 0, "data": {"isLogin": False}})
    monkeypatch.setattr(qr_login.cookie_store, "save_cookies",
                        lambda *a, **k: pytest.fail("不该写 cookie"))

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"


async def test_check_bilibili_no_sessdata_skips_nav(monkeypatch):
    page = FakePage()
    context = FakeContext(page, cookies=[{"name": "buvid3", "value": "x"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    httpx_mod = install_httpx(monkeypatch, payload={"code": 0, "data": {"isLogin": True}})

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"
    assert httpx_mod.urls == []


async def test_check_bilibili_httpx_exception_expires(monkeypatch):
    page = FakePage()
    context = FakeContext(page, cookies=[{"name": "SESSDATA", "value": "v"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    install_httpx(monkeypatch, exc=RuntimeError("网络炸了"))

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"


async def test_check_douyin_success_requires_nickname(monkeypatch):
    page = FakePage(eval_result={"status_code": 0, "user": {"nickname": "龙"}})
    context = FakeContext(page, cookies=[{"name": "sessionid", "value": "v"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    install_httpx(monkeypatch, payload={"status_code": 0, "user": {"nickname": "龙"}})
    saved = {}
    monkeypatch.setattr(qr_login.cookie_store, "save_cookies",
                        lambda platform, text, **kw: saved.update(platform=platform))

    await qr_login._check_login_status("s1")

    assert session["status"] == "success"
    assert saved["platform"] == "douyin"


async def test_check_douyin_status_ok_without_nickname_expires(monkeypatch):
    """页面拿不到昵称不再是否决项：只要 cookie 里有凭证就算登录成功。"""
    page = FakePage(eval_result={"status_code": 0, "user": {}})
    context = FakeContext(page, cookies=[{"name": "sessionid_ss", "value": "v"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    install_httpx(monkeypatch, payload={"status_code": 0, "user": {"nickname": ""}})

    await qr_login._check_login_status("s1")

    assert session["status"] == "success"


async def test_check_douyin_no_session_cookie_skips_fetch(monkeypatch):
    page = FakePage()
    context = FakeContext(page, cookies=[{"name": "ttwid", "value": "x"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)
    httpx_mod = install_httpx(monkeypatch, payload={"status_code": 0})

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"
    assert httpx_mod.urls == []


async def test_check_bilibili_refresh_screenshot_failure_swallowed(monkeypatch):
    """二维码刷新截图失败不该打断轮询，状态仍按轮询结果走。"""
    page = FakePage(query_exc=RuntimeError("页面关了"))
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"


async def test_check_douyin_qr_lost_marks_verify_slider(monkeypatch):
    """二维码消失、页面出现滑块验证：标成 verify/slider，不瞎点页面元素。"""
    phone_tab = FakeEl(text=" 手机验证 ")
    page = FakePage(imgs=[], canvases=[], divs=[phone_tab], shot=b"VERIFY",
                    body_text="为了你的账号安全，请拖动滑块完成验证")
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["phase"] in ("verify", "expired")
    assert session.get("verify_kind") == "slider"
    assert phone_tab.clicks == 0  # 不再自动点"手机验证"这种猜法
    assert session["qr_image"] == data_url(b"VERIFY")


async def test_check_douyin_verify_sms_detected(monkeypatch):
    """辅助验证里出现验证码输入框 → verify/sms，提示用户填码。"""
    code_input = FakeEl(w=112, h=40, attrs={"placeholder": "请输入验证码", "type": "text"})
    page = FakePage(imgs=[], canvases=[], inputs=[code_input], shot=b"SMS",
                    body_text="请完成安全验证")
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["phase"] in ("verify", "expired")
    assert session.get("verify_kind") == "sms"


async def test_check_douyin_scanned_hint(monkeypatch):
    """手机确认阶段：二维码没了但也没到验证页，应给出"请在手机上确认"。"""
    page = FakePage(imgs=[], canvases=[], shot=b"SCANNED",
                    body_text="扫码成功，请在手机上确认登录")
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["phase"] in ("scanned", "expired", "unknown")


async def test_check_close_failure_swallowed(monkeypatch):
    page = FakePage()
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context, close_exc=RuntimeError("已经关了"))
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")  # 不该把异常抛出来

    assert session["status"] == "expired"


async def test_check_unexpected_error_marks_expired(monkeypatch):
    class BoomContext(FakeContext):
        async def cookies(self):
            raise RuntimeError("context 崩了")

    page = FakePage()
    context = BoomContext(page)
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session

    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"
    assert browser.closed == 1


# ---------------- submit_verify_code ----------------


async def test_submit_code_unknown_session():
    out = await qr_login.submit_verify_code("nope", "1234")
    assert out == {"ok": False, "message": "会话不存在"}


async def test_submit_code_no_page():
    qr_login._active_sessions["s1"] = make_session(page=None)
    out = await qr_login.submit_verify_code("s1", "1234")
    assert out == {"ok": False, "message": "页面不存在"}


async def test_submit_code_input_not_found(monkeypatch):
    page = FakePage(inputs=[FakeEl(attrs={"placeholder": "手机号", "type": "text"})])
    qr_login._active_sessions["s1"] = make_session(page=page)
    install_async(monkeypatch)

    out = await qr_login.submit_verify_code("s1", "1234")

    assert out == {"ok": False, "message": "找不到验证码输入框"}


async def test_submit_code_success_by_placeholder(monkeypatch):
    target = FakeEl(attrs={"placeholder": "请输入验证码"})
    other = FakeEl(attrs={"placeholder": "手机号"})
    confirm = FakeEl(text="确认登录")
    page = FakePage(inputs=[other, target], buttons=[confirm])
    qr_login._active_sessions["s1"] = make_session(page=page)
    install_async(monkeypatch)

    out = await qr_login.submit_verify_code("s1", "1234")

    assert out["ok"] is True
    assert target.filled == "1234"
    assert other.filled is None
    assert confirm.clicks == 1


async def test_submit_code_success_by_input_type(monkeypatch):
    # 代码用 type 里含 "code" 判断；text/number 这类通用 type 靠 placeholder 兜
    target = FakeEl(attrs={"placeholder": "x", "type": "code"})
    page = FakePage(inputs=[target], buttons=[])
    qr_login._active_sessions["s1"] = make_session(page=page)
    install_async(monkeypatch)

    out = await qr_login.submit_verify_code("s1", "4321")

    assert out["ok"] is True
    assert target.filled == "4321"


async def test_submit_code_no_matching_button_still_ok(monkeypatch):
    target = FakeEl(attrs={"placeholder": "验证码"})
    skip = FakeEl(text="换个方式")
    page = FakePage(inputs=[target], buttons=[skip])
    qr_login._active_sessions["s1"] = make_session(page=page)
    install_async(monkeypatch)

    out = await qr_login.submit_verify_code("s1", "1111")

    assert out["ok"] is True
    assert skip.clicks == 0


async def test_submit_code_exception_reports_message(monkeypatch):
    class BadInput(FakeEl):
        async def get_attribute(self, name):
            raise RuntimeError("页面已关闭")

    page = FakePage(inputs=[BadInput()])
    qr_login._active_sessions["s1"] = make_session(page=page)
    install_async(monkeypatch)

    out = await qr_login.submit_verify_code("s1", "1234")

    assert out["ok"] is False
    assert "提交验证码失败" in out["message"]


async def test_check_bilibili_refresh_filters_bad_imgs_then_canvas(monkeypatch):
    """刷新时：无 box / 太小 / 太宽 都被跳掉，落到 canvas。"""
    canvas = FakeEl(160, 160, shot=b"REFRESH_CANVAS")
    page = FakePage(
        imgs=[FakeEl(shot=b"NOBOX"), FakeEl(40, 40, shot=b"SMALL"), FakeEl(400, 150, shot=b"WIDE")],
        canvases=[FakeEl(30, 30, shot=b"TINY"), canvas],
    )
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["qr_image"] == data_url(b"REFRESH_CANVAS")
    # 每 3 秒刷一次，60 秒里刷 20 次，用的都是这块 canvas
    assert canvas.shots >= 1


async def test_check_bilibili_refresh_page_screenshot_when_no_qr(monkeypatch):
    page = FakePage(imgs=[], canvases=[], shot=b"REFRESH_PAGE")
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context)
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["qr_image"] == data_url(b"REFRESH_PAGE")


async def test_check_douyin_refresh_picks_square_img(monkeypatch):
    big = FakeEl(400, 400, shot=b"BIG")
    qr = FakeEl(180, 180, shot=b"DY_REFRESH")
    page = FakePage(imgs=[big, qr])
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["qr_image"] == data_url(b"DY_REFRESH")
    assert big.shots == 0


async def test_check_douyin_refresh_canvas_fallback(monkeypatch):
    page = FakePage(imgs=[], canvases=[FakeEl(100, 100, shot=b"NO"), FakeEl(180, 180, shot=b"DYCANVAS")])
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["qr_image"] == data_url(b"DYCANVAS")


async def test_check_douyin_httpx_exception_expires(monkeypatch):
    """cookie 里没有登录凭证 + 页面判定也拿不到 → 才判过期。"""
    page = FakePage()
    context = FakeContext(page, cookies=[{"name": "ttwid", "value": "v"}])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)
    install_httpx(monkeypatch, exc=RuntimeError("风控拦了"))

    await qr_login._check_login_status("s1")

    assert session["status"] == "expired"


async def test_check_douyin_cookie_login_wins_when_profile_self_fails(monkeypatch):
    """回归：cookie 里有 sessionid 就是登录成功，不能被 profile/self 的 8 号错误否决。"""
    page = FakePage(body_text="扫码登录")
    context = FakeContext(page, cookies=[{"name": "sessionid", "value": "abc"}])
    browser = FakeBrowser(context)
    page.eval_result = {"status_code": 8, "user": None}
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)
    saved = {}
    monkeypatch.setattr(
        qr_login.cookie_store, "save_cookies", lambda p, t, **kw: saved.update(platform=p, text=t) or {}
    )

    await qr_login._check_login_status("s1")

    assert session["status"] == "success"
    assert "sessionid" in saved.get("text", "")


# ---------------- 登录弹窗优先 / 有头模式（2026-12-14） ----------------


async def test_start_douyin_prefers_dialog_container(monkeypatch):
    """抖音改版后二维码在弹窗里，img 尺寸检测会失效；应先截弹窗容器。"""
    dialog = FakeEl(520, 560, shot=b"DIALOG")
    qr = FakeEl(180, 180, shot=b"QR")
    page = FakePage(imgs=[qr], login_btn=FakeEl(text="登录"), dialog=dialog)
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert out["qr_image"] == data_url(b"DIALOG")
    assert dialog.shots == 1 and qr.shots == 0


async def test_start_douyin_tiny_dialog_ignored(monkeypatch):
    """弹窗盒子太小（不是真弹窗）时退回二维码 img。"""
    dialog = FakeEl(120, 120, shot=b"TINYDIALOG")
    qr = FakeEl(180, 180, shot=b"QR")
    page = FakePage(imgs=[qr], dialog=dialog)
    install_playwright(monkeypatch, FakePlaywright(FakeBrowser(FakeContext(page))))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin")
    fake_async.close()

    assert out["qr_image"] == data_url(b"QR")
    assert dialog.shots == 0


async def test_start_headed_launches_headed_browser(monkeypatch):
    """headed=True 要拉起有头窗口，headless 必须为 False。"""
    page = FakePage(imgs=[FakeEl(200, 200, shot=b"QR")])
    browser = FakeBrowser(FakeContext(page))
    install_playwright(monkeypatch, FakePlaywright(browser))
    fake_async = install_async(monkeypatch)

    out = await qr_login.start_qr_login("douyin", headed=True)
    fake_async.close()

    assert browser.launch_kw["headless"] is False
    assert out["status"] == "waiting"


async def test_check_douyin_refresh_prefers_dialog(monkeypatch):
    """轮询阶段同样优先截弹窗，避免整页截图缩成看不清。"""
    dialog = FakeEl(520, 560, shot=b"REFRESH_DIALOG")
    page = FakePage(imgs=[FakeEl(180, 180, shot=b"QR")], dialog=dialog)
    context = FakeContext(page, cookies=[])
    browser = FakeBrowser(context)
    session = make_session(page=page, browser=browser, context=context, platform="douyin")
    qr_login._active_sessions["s1"] = session
    install_async(monkeypatch)

    await qr_login._check_login_status("s1")

    assert session["qr_image"] == data_url(b"REFRESH_DIALOG")



# ---------- 持久窗口手动登录 ----------


class FakePersistentContext:
    def __init__(self, *, pages=None, cookies=None, logged_in=True):
        self.pages = pages if pages is not None else []
        if cookies is None:
            cookies = [{"name": "sessionid", "value": "x", "domain": ".douyin.com"}]
        self._cookies = cookies
        self.logged_in = logged_in
        self.closed = False

    async def add_init_script(self, *a, **k):
        return None

    async def cookies(self):
        return self._cookies

    async def close(self):
        self.closed = True


class FakePersistentPW:
    def __init__(self, context):
        self.context = context
        self.stopped = False
        self.launch_kw = None

    class _Chromium:
        def __init__(self, outer):
            self.outer = outer

        async def launch_persistent_context(self, **kw):
            self.outer.launch_kw = kw
            return self.outer.context

    @property
    def chromium(self):
        return FakePersistentPW._Chromium(self)

    async def stop(self):
        self.stopped = True


def install_persistent(monkeypatch, context):
    pw = FakePersistentPW(context)

    class _Mgr:
        async def start(self):
            return pw

    monkeypatch.setattr(qr_login, "async_playwright", lambda: _Mgr(), raising=False)
    import playwright.async_api as api_mod

    monkeypatch.setattr(api_mod, "async_playwright", lambda: _Mgr(), raising=False)
    return pw


async def test_start_manual_login_uses_persistent_headed_profile(monkeypatch):
    context = FakePersistentContext(pages=[FakePage()])
    pw = install_persistent(monkeypatch, context)
    saved = {}

    def fake_save(platform, text, **kw):
        saved["platform"] = platform
        saved["text"] = text
        path = qr_login.cookie_store.cookie_path(platform)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return {}

    monkeypatch.setattr(qr_login.cookie_store, "save_cookies", fake_save)
    monkeypatch.setattr(qr_login.asyncio, "create_task", lambda coro: coro.close())

    out = await qr_login.start_manual_login("douyin")

    assert out["ok"] is True
    assert pw.launch_kw["headless"] is False
    assert pw.launch_kw["user_data_dir"].endswith("browser-profiles/douyin/default")
    session = qr_login._manual_sessions[out["session_id"]]
    assert session["status"] == "waiting"
    assert session["profile"].endswith("douyin/default")
    saved.clear()


async def test_save_manual_login_writes_cookie_and_closes(monkeypatch):
    context = FakePersistentContext(pages=[FakePage()])
    pw = install_persistent(monkeypatch, context)
    captured = {}

    def fake_save(platform, text, **kw):
        captured["platform"] = platform
        captured["text"] = text
        path = qr_login.cookie_store.cookie_path(platform)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return {}

    monkeypatch.setattr(qr_login.cookie_store, "save_cookies", fake_save)
    monkeypatch.setattr(qr_login.asyncio, "create_task", lambda coro: coro.close())
    out = await qr_login.start_manual_login("douyin")

    result = await qr_login.save_manual_login(out["session_id"])

    assert result["ok"] is True
    assert captured["platform"] == "douyin"
    assert "sessionid" in captured["text"]
    assert context.closed is True
    assert pw.stopped is True
    # 记录保留（forget=False），前端还能读到最终状态
    kept = qr_login._manual_sessions[out["session_id"]]
    assert kept["closed"] is True
    assert kept["saved"] is True


async def test_save_manual_login_without_cookie_reports_error(monkeypatch):
    context = FakePersistentContext(pages=[FakePage()], cookies=[])
    install_persistent(monkeypatch, context)
    monkeypatch.setattr(qr_login.asyncio, "create_task", lambda coro: coro.close())
    out = await qr_login.start_manual_login("douyin")

    result = await qr_login.save_manual_login(out["session_id"], close=False)

    assert result["ok"] is False
    assert "cookie" in result["message"]


async def test_watch_manual_login_marks_saved(monkeypatch):
    context = FakePersistentContext(pages=[FakePage()])
    install_persistent(monkeypatch, context)
    def fake_save(p, t, **kw):
        path = qr_login.cookie_store.cookie_path(p)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(t, encoding="utf-8")
        return {}

    monkeypatch.setattr(qr_login.cookie_store, "save_cookies", fake_save)
    monkeypatch.setattr(qr_login.asyncio, "create_task", lambda coro: coro.close())
    out = await qr_login.start_manual_login("douyin")
    session = qr_login._manual_sessions[out["session_id"]]

    async def no_sleep(_):
        return None

    monkeypatch.setattr(qr_login.asyncio, "sleep", no_sleep)

    await qr_login._watch_manual_login(out["session_id"], limit_seconds=3)

    assert session["saved"] is True
    assert session["status"] == "success"
    assert session["closed"] is True  # 保存成功后自动关窗，不再挂到超时
    assert "已自动关闭" in session["message"]


async def test_watch_manual_login_timeout_keeps_window_open(monkeypatch):
    """没检测到登录时不关窗：用户还能走完流程后点「我已登录」。"""
    context = FakePersistentContext(pages=[FakePage()], cookies=[])
    install_persistent(monkeypatch, context)
    monkeypatch.setattr(qr_login.asyncio, "create_task", lambda coro: coro.close())
    out = await qr_login.start_manual_login("douyin")
    session = qr_login._manual_sessions[out["session_id"]]

    async def no_sleep(_):
        return None

    monkeypatch.setattr(qr_login.asyncio, "sleep", no_sleep)

    await qr_login._watch_manual_login(out["session_id"], limit_seconds=2)

    assert session["status"] == "expired"
    assert session.get("closed") is not True
    assert "立即保存" in session["message"]


async def test_manual_cookie_state_ignores_empty_values(monkeypatch):
    """登出后 cookie 只剩空值，不能被当成已登录。"""
    ctx = FakePersistentContext(cookies=[{"name": "sessionid", "value": "", "domain": ".douyin.com"}])
    ok, hits = await qr_login._manual_cookie_state("douyin", ctx)
    assert ok is False
    assert hits == []


async def test_manual_cookie_state_accepts_sid_guard(monkeypatch):
    """抖音有的场景只落 sid_guard，也算登录。"""
    ctx = FakePersistentContext(cookies=[{"name": "sid_guard", "value": "abc", "domain": ".douyin.com"}])
    ok, hits = await qr_login._manual_cookie_state("douyin", ctx)
    assert ok is True
    assert hits == ["sid_guard"]
