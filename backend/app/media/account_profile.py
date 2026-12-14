"""从平台侧取账号昵称与头像，写回账号表。

「账号1 / 账号2」这种名字在页面上分不清谁是谁，登录成功或者手动点刷新时
顺手把真实昵称和头像捞回来。头像落成本地文件（外链多半有防盗链，
直接 <img src> 打不开），由后端出图。

各平台能拿到什么：
- bilibili：`x/web-interface/nav` 一次请求拿 uname + face，最省事。
- douyin：要带着 cookie 开真浏览器进「我的主页」，读昵称/头像节点。
- 小红书 / 视频号：没有稳定公开接口，取不到就留空，不硬编假数据。
- youtube：需要 Google 账号体系，暂不做。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx

from app.media import cookies as cookie_store

logger = logging.getLogger(__name__)

DATA_ROOT = Path(__file__).resolve().parents[2] / "data"
AVATAR_DIR = DATA_ROOT / "avatars"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def avatar_path(platform: str, account_id: str) -> Path:
    return AVATAR_DIR / platform / f"{account_id}.jpg"


def avatar_media_type(path: Path) -> str:
    """按文件头判断图片类型：平台头像有 png/webp，硬写 jpeg 会让某些浏览器不渲染。"""
    try:
        head = path.read_bytes()[:12]
    except Exception:  # noqa: BLE001
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def _cookie_header(text: str) -> str:
    """Netscape 文本转成请求头里的 Cookie 串。"""
    pairs = []
    for ln in text.splitlines():
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split("\t")
        if len(parts) >= 7 and parts[5]:
            pairs.append(f"{parts[5]}={parts[6]}")
    return "; ".join(pairs)


def _cookies_from_text(text: str) -> list[dict]:
    """Netscape 文本转 Playwright 需要的 cookie 结构。"""
    out = []
    for ln in text.splitlines():
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path_, secure, expires, name, value = parts[:7]
        if not domain or not name:
            continue
        try:
            exp = float(expires) if expires and expires.isdigit() and int(expires) > 0 else -1
        except ValueError:
            exp = -1
        out.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path_ or "/",
                "secure": secure.upper() == "TRUE",
                "expires": exp,
            }
        )
    return out


async def _download_avatar(url: str, dest: Path) -> bool:
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as cli:
            r = await cli.get(url, headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"})
        if r.status_code != 200 or not r.content:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("头像下载失败 %s", url, exc_info=True)
        return False


async def _bilibili_profile(cookie_text: str) -> tuple[str | None, str | None]:
    try:
        async with httpx.AsyncClient(timeout=15) as cli:
            r = await cli.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers={"Cookie": _cookie_header(cookie_text), "User-Agent": _UA},
            )
        data = (r.json() or {}).get("data") or {}
        if not data.get("isLogin"):
            return None, None
        return data.get("uname") or None, data.get("face") or None
    except Exception:  # noqa: BLE001
        logger.warning("bilibili 昵称获取失败", exc_info=True)
        return None, None


async def _douyin_profile(cookie_text: str) -> tuple[str | None, str | None]:
    """开一个无头浏览器带着 cookie 进自己的主页读昵称/头像。"""
    from playwright.async_api import async_playwright

    cookies = _cookies_from_text(cookie_text)
    if not cookies:
        return None, None
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        try:
            ctx = await browser.new_context(user_agent=_UA, viewport={"width": 1280, "height": 900})
            await ctx.add_cookies(cookies)
            page = await ctx.new_page()
            await page.goto("https://www.douyin.com/user/self", wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(2500)
            name = None
            for sel in ('[data-e2e="user-title"]', "h1", '[class*="user-info"] h1'):
                try:
                    el = page.locator(sel).first
                    if await el.count():
                        text = (await el.inner_text()).strip()
                        if text:
                            name = text
                            break
                except Exception:  # noqa: BLE001
                    continue
            avatar = None
            for sel in ('[data-e2e="user-avatar"] img', 'img[class*="avatar"]', '[class*="avatar"] img'):
                try:
                    el = page.locator(sel).first
                    if await el.count():
                        src = await el.get_attribute("src")
                        if src and src.startswith("http"):
                            avatar = src
                            break
                except Exception:  # noqa: BLE001
                    continue
            return name, avatar
        except Exception:  # noqa: BLE001
            logger.warning("douyin 昵称获取失败", exc_info=True)
            return None, None
        finally:
            await browser.close()


async def _browser_profile(platform: str, cookie_text: str) -> tuple[str | None, str | None]:
    """小红书/视频号等：能读到就存，读不到就算了。"""
    from playwright.async_api import async_playwright

    target = {
        "xiaohongshu": ("https://www.xiaohongshu.com/user/profile/me", ['[class*="user-name"]', "h1"]),
        "wechat": ("https://channels.weixin.qq.com/platform", ['[class*="nickname"]', '[class*="name"]']),
    }.get(platform)
    if not target:
        return None, None
    url, sels = target
    cookies = _cookies_from_text(cookie_text)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            ctx = await browser.new_context(user_agent=_UA, viewport={"width": 1280, "height": 900})
            if cookies:
                await ctx.add_cookies(cookies)
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(2500)
            for sel in sels:
                try:
                    el = page.locator(sel).first
                    if await el.count():
                        text = (await el.inner_text()).strip()
                        if text and not re.search(r"登录|扫码", text):
                            return text, None
                except Exception:  # noqa: BLE001
                    continue
            return None, None
        except Exception:  # noqa: BLE001
            logger.warning("%s 昵称获取失败", platform, exc_info=True)
            return None, None
        finally:
            await browser.close()


async def refresh_profile(platform: str, account_id: str) -> dict:
    """抓昵称+头像并写回账号表，返回 ``{name, has_avatar}``。

    失败不抛异常：昵称只是锦上添花，不该把登录流程带崩。
    """
    path = cookie_store.account_path(platform, account_id)
    if not path.exists() or path.stat().st_size == 0:
        return {"name": None, "has_avatar": False, "note": "该账号还没有 cookie"}
    text = path.read_text(encoding="utf-8", errors="ignore")

    if platform == "bilibili":
        name, avatar_url = await _bilibili_profile(text)
    elif platform == "douyin":
        name, avatar_url = await _douyin_profile(text)
    elif platform in ("xiaohongshu", "wechat"):
        name, avatar_url = await _browser_profile(platform, text)
    else:
        name, avatar_url = None, None

    dest = avatar_path(platform, account_id)
    has_avatar = await _download_avatar(avatar_url, dest) if avatar_url else False
    if not has_avatar and dest.exists():
        pass  # 保留上次的头像，别因为一次抓取失败把图清空
    cookie_store.set_profile(platform, account_id, name=name, has_avatar=has_avatar or dest.exists())
    return {"name": name, "has_avatar": dest.exists()}