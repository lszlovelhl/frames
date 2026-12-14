"""平台登录态（cookies）管理。

- 存储：{cookie_dir}/{platform}.cookies.txt（Netscape 格式，yt-dlp 可直接读取）
- 状态：{cookie_dir}/state.json
    status: none / imported / valid / expired
      none     未导入过登录态
      imported 已保存 cookie，尚未经抓取验证
      valid    最近一次抓取成功
      expired  抓取遇 401/403（登录失效）或 cookie 超过有效期阈值
- 定期巡检：periodic_check() 每小时由 lifespan 调用一次，
  把超过 STALE_DAYS 未成功使用的 cookie 置 expired（提示重新导入）。
  真实有效性由抓取链路回写：下载成功 → valid；登录失效错误 → expired。
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# cookie 存储根目录（帧间 data 下）
DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
COOKIE_DIR = DATA_DIR / "cookies"
STATE_FILE = COOKIE_DIR / "state.json"
ACCOUNTS_FILE = COOKIE_DIR / "accounts.json"
PICK_CACHE_SECONDS = 8  # 同一作业内连续取用不换号，避免一次抓取横跨两个账号
_recent_pick: dict[str, tuple[float, str]] = {}
STALE_DAYS = 90  # cookie 超过该天数未成功使用视为过期

PLATFORMS = [
    {"platform": "bilibili", "label": "哔哩哔哩", "login_url": "https://passport.bilibili.com/login", "need_login": False, "downloadable": True},
    {"platform": "douyin", "label": "抖音", "login_url": "https://www.douyin.com/", "need_login": True, "downloadable": True},
    {"platform": "youtube", "label": "YouTube", "login_url": "https://accounts.google.com/Login", "need_login": False, "downloadable": True},
    {"platform": "xiaohongshu", "label": "小红书", "login_url": "https://www.xiaohongshu.com", "need_login": True, "downloadable": False},
    {"platform": "wechat", "label": "微信视频号", "login_url": "https://yuanbao.tencent.com", "need_login": True, "downloadable": True},
]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _account_dir(platform: str) -> Path:
    return COOKIE_DIR / platform


def account_path(platform: str, account_id: str) -> Path:
    return _account_dir(platform) / f"{account_id}.cookies.txt"


def _load_accounts() -> dict:
    if not ACCOUNTS_FILE.exists():
        return {}
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_accounts(data: dict) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    ACCOUNTS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _ensure_accounts(platform: str) -> tuple[dict, dict]:
    """取平台账号表；首次访问时把旧的单文件 cookie 迁移成一个账号。"""
    data = _load_accounts()
    rec = data.get(platform) or {}
    if rec.get("accounts"):
        return data, rec

    accounts: list[dict] = []
    legacy = COOKIE_DIR / f"{platform}.cookies.txt"
    if legacy.exists() and legacy.stat().st_size > 0:
        aid = "acc_default"
        target = account_path(platform, aid)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(legacy.read_text(encoding="utf-8", errors="ignore"), encoding="utf-8")
        accounts.append({"id": aid, "label": "默认账号", "created_at": _now(), "last_used_at": None})

    rec = {
        "strategy": "rotate" if len(accounts) > 1 else "manual",
        "active": accounts[0]["id"] if accounts else None,
        "accounts": accounts,
    }
    data[platform] = rec
    _save_accounts(data)
    return data, rec


def set_profile(
    platform: str,
    account_id: str,
    name: str | None = None,
    has_avatar: bool = False,
) -> None:
    """写回昵称/头像标记（取不到就保持原值，别把上次的好数据抹了）。"""
    data, rec = _ensure_accounts(platform)
    for a in rec.get("accounts", []):
        if a["id"] != account_id:
            continue
        if name:
            a["name"] = name
            # 自动编号的标签（账号1/账号2）拿到真昵称后就换成昵称，
            # 用户自己起的名字（"主号""测试号"）不动
            if re.fullmatch(r"账号\d+", a.get("label") or ""):
                a["label"] = name
        if has_avatar:
            a["has_avatar"] = True
            a["avatar_at"] = _now()
        data[platform] = rec
        _save_accounts(data)
        return


def list_accounts(platform: str) -> dict:
    """账号列表（不含 cookie 内容），附带每个账号是否还有文件。"""
    _, rec = _ensure_accounts(platform)
    items = []
    for a in rec.get("accounts", []):
        p = account_path(platform, a["id"])
        items.append(
            {
                "id": a["id"],
                "label": a.get("label") or a["id"],
                "name": a.get("name"),
                "has_avatar": bool(a.get("has_avatar")),
                "has_cookie": p.exists() and p.stat().st_size > 0,
                "created_at": a.get("created_at"),
                "last_used_at": a.get("last_used_at"),
            }
        )
    return {
        "platform": platform,
        "strategy": rec.get("strategy", "manual"),
        "active": rec.get("active"),
        "accounts": items,
    }


def _unique_label(existing: list[str], want: str) -> str:
    """同名账号自动加序号：页面上两个"小号"分不清是谁。"""
    if want not in existing:
        return want
    n = 2
    while f"{want} {n}" in existing:
        n += 1
    return f"{want} {n}"


def create_account(platform: str, label: str | None = None) -> str:
    """新建一个空账号，返回 id。"""
    data, rec = _ensure_accounts(platform)
    accounts = rec.setdefault("accounts", [])
    idx = len(accounts) + 1
    aid = f"acc_{uuid.uuid4().hex[:8]}"
    accounts.append(
        {
            "id": aid,
            "label": _unique_label([a["label"] for a in accounts], label or f"账号{idx}"),
            "created_at": _now(),
            "last_used_at": None,
        }
    )
    rec["active"] = rec.get("active") or aid
    if len(rec["accounts"]) > 1:
        rec["strategy"] = "rotate"
    data[platform] = rec
    _save_accounts(data)
    return aid


def set_strategy(platform: str, strategy: str) -> dict:
    if strategy not in ("rotate", "manual"):
        raise ValueError("strategy 只能是 rotate 或 manual")
    data, rec = _ensure_accounts(platform)
    rec["strategy"] = strategy
    data[platform] = rec
    _save_accounts(data)
    return list_accounts(platform)


def activate_account(platform: str, account_id: str) -> dict:
    data, rec = _ensure_accounts(platform)
    if account_id not in {a["id"] for a in rec.get("accounts", [])}:
        raise ValueError("账号不存在")
    rec["active"] = account_id
    data[platform] = rec
    _save_accounts(data)
    return list_accounts(platform)


def delete_account(platform: str, account_id: str) -> dict:
    data, rec = _ensure_accounts(platform)
    rec["accounts"] = [a for a in rec.get("accounts", []) if a["id"] != account_id]
    try:
        account_path(platform, account_id).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    if rec.get("active") == account_id:
        rec["active"] = rec["accounts"][0]["id"] if rec["accounts"] else None
    data[platform] = rec
    _save_accounts(data)
    return list_accounts(platform)


def _pick_account(platform: str, advance: bool = True) -> str | None:
    """按策略选账号：rotate=用得最少的（同数看最久未用），manual=当前激活。

    用 ``uses`` 计数而不是只比时间戳：同一秒内建的两个账号时间戳会相等，
    只比时间就永远选同一个，轮替形同虚设。
    """
    data, rec = _ensure_accounts(platform)
    accounts = [a for a in rec.get("accounts", []) if account_path(platform, a["id"]).exists()]
    if not accounts:
        return None
    if rec.get("strategy") == "manual" or len(accounts) == 1:
        return rec.get("active") or accounts[0]["id"]

    accounts.sort(key=lambda a: (a.get("uses", 0), a.get("last_used_at") or ""))
    chosen = accounts[0]
    if advance:
        chosen["uses"] = chosen.get("uses", 0) + 1
        chosen["last_used_at"] = _now()
        rec["active"] = chosen["id"]
        data[platform] = rec
        _save_accounts(data)
    return chosen["id"]


def _peek_path(platform: str) -> Path:
    """当前账号的 cookie 文件，但不推进轮替（供只读检查/清空使用）。"""
    aid = _pick_account(platform, advance=False)
    return account_path(platform, aid) if aid else _account_dir(platform) / "acc_default.cookies.txt"


def cookie_path(platform: str) -> Path:
    """当前该用的 cookie 文件（轮替策略下轮着来），所有读取方共用。

    8 秒内重复取用返回同一个账号：一次抓取里多处要 cookie，不能中途换号。
    """
    now = time.time()
    hit = _recent_pick.get(platform)
    if hit and now - hit[0] < PICK_CACHE_SECONDS:
        aid = hit[1]
    else:
        aid = _pick_account(platform)
        if aid:
            _recent_pick[platform] = (now, aid)
    if not aid:
        return _account_dir(platform) / "acc_default.cookies.txt"
    return account_path(platform, aid)


def _cookie_mtime(platform: str) -> int | None:
    """任一账号有 cookie 就算有（多账号下当前账号可能刚好为空）。

    只读状态，不能推进轮替指针，否则"看一下列表"就会打乱轮替顺序。
    """
    _, rec = _ensure_accounts(platform)
    stamps = [
        int(account_path(platform, a["id"]).stat().st_mtime)
        for a in rec.get("accounts", [])
        if account_path(platform, a["id"]).exists()
        and account_path(platform, a["id"]).stat().st_size > 0
    ]
    p = _peek_path(platform)
    if p.exists() and p.stat().st_size > 0:
        stamps.append(int(p.stat().st_mtime))
    return max(stamps) if stamps else None


_CRED_KEYS = {
    "douyin": ("sessionid", "passport_csrf_token", "ttwid"),
    "xiaohongshu": ("web_session", "a1", "webId"),
    "bilibili": ("SESSDATA", "bili_jct", "buvid3"),
    "youtube": ("SID", "HSID", "SSID", "__Secure-1PSID"),
    "wechat": ("wxsid", "data_ticket", "hy_token"),  # hy_token 为元宝解析接口登录态字段
}


def _basic_structure_ok(platform: str, any_account: bool = True) -> bool:
    """结构性探测：cookie 文件是否有该平台登录凭证字段。

    ``any_account=True``（默认）时任一账号有凭证即通过，避免多账号下
    当前账号刚好是空文件就把整个平台判成过期。
    """
    if any_account:
        _, rec = _ensure_accounts(platform)
        for a in rec.get("accounts", []):
            p_candidate = account_path(platform, a["id"])
            if p_candidate.exists() and p_candidate.stat().st_size > 0:
                try:
                    text_candidate = p_candidate.read_text(encoding="utf-8", errors="ignore")
                except Exception:  # noqa: BLE001
                    continue
                if any(k in text_candidate for k in _CRED_KEYS.get(platform, ())):
                    return True
        return False

    p = _peek_path(platform)
    if not p.exists():
        return False
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return False
    keys = {
        "douyin": ("sessionid", "passport_csrf_token", "ttwid"),
        "xiaohongshu": ("web_session", "a1", "webId"),
        "bilibili": ("SESSDATA", "bili_jct", "buvid3"),
        "youtube": ("SID", "HSID", "SSID", "__Secure-1PSID"),
        "wechat": ("wxsid", "data_ticket", "hy_token"),  # hy_token 为元宝解析接口登录态字段
    }
    needles = keys.get(platform, ())
    return any(k in text for k in needles)


def get_status(platform: str) -> dict:
    st = _load_state().get(platform) or {}
    mtime = _cookie_mtime(platform)
    status = st.get("status", "none") if mtime else "none"
    if status in ("imported", "valid") and not _basic_structure_ok(platform):
        status = "expired"
        st = {**st, "status": status, "note": "cookie 未识别到登录凭证字段"}
        state = _load_state()
        state[platform] = st
        _save_state(state)
    note = st.get("note", "")
    if not mtime:
        # 没有账号/没有 cookie 时，旧的"已保存登录态"提示会误导，直接清掉
        note = ""
        updated = None
    updated = st.get("updated_at") if mtime else None
    if mtime and updated is None:
        updated = datetime.fromtimestamp(mtime, tz=UTC).isoformat()
    return {
        "platform": platform,
        "status": status,
        "note": note,
        "last_success_at": st.get("last_success_at"),
        "last_fail_at": st.get("last_fail_at"),
        "updated_at": updated,
        "has_cookie": bool(mtime),
    }


def list_status() -> list[dict]:
    out = []
    for p in PLATFORMS:
        s = get_status(p["platform"])
        s.update({k: v for k, v in p.items()})
        out.append(s)
    return out


def _ensure_netscape(text: str) -> str:
    """兼容输入：若为浏览器扩展导出的 JSON 数组（EditThisCookie 等），转换为 Netscape 格式。"""
    s = text.lstrip()
    if not s.startswith("["):
        return text
    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        return text
    lines = ["# Netscape HTTP Cookie File"]
    for c in arr:
        domain = str(c.get("domain", "")).strip()
        if not domain or not c.get("name"):
            continue
        host_only = c.get("hostOnly")
        # Netscape 规则：includeSubdomains(TRUE) 的域须以 . 开头，否则不带点
        if host_only is True:
            domain = domain.lstrip(".")
            include_flag = "FALSE"
        else:
            if not domain.startswith("."):
                domain = "." + domain.lstrip(".")
            include_flag = "TRUE"
        secure = bool(c.get("secure"))
        exp = c.get("expirationDate") or c.get("expires") or 0
        try:
            exp_i = int(float(exp))
        except (TypeError, ValueError):
            exp_i = 0
        lines.append(
            "\t".join(
                [
                    domain,
                    include_flag,
                    str(c.get("path") or "/"),
                    "TRUE" if secure else "FALSE",
                    str(exp_i),
                    str(c.get("name", "")),
                    str(c.get("value", "")),
                ]
            )
        )
    return "\n".join(lines)


def save_cookies(
    platform: str,
    text: str,
    account_id: str | None = None,
    label: str | None = None,
) -> dict:
    """保存/更新登录态。

    ``account_id`` 指定写入哪个账号；``label`` 给了就新建一个账号再写；
    都不给则覆盖当前账号（兼容旧的单账号用法）。
    """
    if platform not in {p["platform"] for p in PLATFORMS}:
        raise ValueError(f"不支持平台 {platform}")
    text = _ensure_netscape(text).strip()
    if not text:
        raise ValueError("内容为空")

    data, rec = _ensure_accounts(platform)
    if label:
        aid = create_account(platform, label)
        _, rec = _ensure_accounts(platform)
    else:
        aid = account_id or rec.get("active") or (_pick_account(platform) if rec.get("accounts") else None)
        if not aid:
            aid = create_account(platform)
            _, rec = _ensure_accounts(platform)

    target = account_path(platform, aid)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    for a in rec.get("accounts", []):
        if a["id"] == aid:
            a["last_used_at"] = _now()
    rec["active"] = aid
    if len(rec.get("accounts", [])) > 1 and rec.get("strategy") == "manual":
        rec["strategy"] = "manual"
    data[platform] = rec
    _save_accounts(data)

    state = _load_state()
    rec = {
        "status": "imported",
        "note": "已保存登录态，待抓取验证",
        "updated_at": _now(),
        "last_success_at": None,
        "last_fail_at": None,
    }
    if not _basic_structure_ok(platform):
        rec["status"] = "expired"
        rec["note"] = "未识别到该平台登录凭证字段，请确认导出的是 Netscape 格式 cookies（需含该平台登录后的关键 cookie）"
    state[platform] = rec
    _save_state(state)
    return {**get_status(platform), "account_id": aid}


def clear_cookies(platform: str, account_id: str | None = None) -> None:
    """清除登录态。给 ``account_id`` 只清那个账号。"""
    if account_id:
        delete_account(platform, account_id)
        remaining = list_accounts(platform)["accounts"]
        if remaining:
            # 还有别的账号：平台状态按剩余账号重算
            if _basic_structure_ok(platform):
                state = _load_state()
                state[platform] = {"status": "imported", "note": "仍有可用账号", "updated_at": _now()}
                _save_state(state)
            else:
                mark_expired(platform, "剩余账号没有登录凭证")
            return
    p = _peek_path(platform)
    try:
        p.write_text("", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    state = _load_state()
    state[platform] = {"status": "none", "note": "", "updated_at": _now()}
    _save_state(state)


def mark_success(platform: str) -> None:
    state = _load_state()
    rec = state.get(platform) or {}
    rec.update({"status": "valid", "note": "最近一次抓取成功", "last_success_at": _now()})
    state[platform] = rec
    _save_state(state)


def mark_expired(platform: str, reason: str = "") -> None:
    state = _load_state()
    rec = state.get(platform) or {}
    rec.update({
        "status": "expired",
        "note": reason or "登录态失效，请重新导入",
        "last_fail_at": _now(),
    })
    state[platform] = rec
    _save_state(state)


def get_cookie_file_for(platform: str) -> str | None:
    """返回给下载器用的 cookie 文件路径；只要有cookie就返回，状态只是提示。"""
    path = cookie_path(platform)
    if os.path.exists(path):
        return str(path)
    return None


async def verify_cookie(platform: str) -> dict:
    """真实验证cookie是否有效，更新状态。"""
    import os

    import httpx
    
    cookie_file = get_cookie_file_for(platform)
    if not cookie_file or not os.path.exists(cookie_file):
        return get_status(platform)
    
    # 读取cookie文件
    with open(cookie_file, encoding="utf-8") as f:
        cookie_text = f.read()
    
    # 把Netscape格式cookie转成dict
    cookie_dict = {}
    for line in cookie_text.strip().split("\n"):
        if line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookie_dict[parts[5]] = parts[6]
    
    if not cookie_dict:
        return get_status(platform)
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    
    is_valid = False
    
    try:
        async with httpx.AsyncClient(timeout=10.0, cookies=cookie_dict, headers=headers, follow_redirects=True) as client:
            if platform == "bilibili":
                # B站nav接口
                resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
                data = resp.json()
                if data.get("code") == 0 and data.get("data", {}).get("isLogin"):
                    is_valid = True
            elif platform == "douyin":
                # 抖音不能裸 httpx 判：profile/self 缺 a_bogus/msToken 签名必返 status_code=8，
                # 明明登录有效也会被打成过期。改在真浏览器里验证。
                verdict = await _verify_douyin_in_browser(cookie_dict)
                if verdict == "valid":
                    is_valid = True
                elif verdict == "expired":
                    is_valid = False
                else:
                    # 拿不准（风控/网络）：保持原状态，不误杀
                    return get_status(platform)
    except Exception as e:
        logger.warning("验证cookie失败 %s: %s", platform, e)
        if platform == "douyin":
            return get_status(platform)  # 检测通道本身出错，不动状态

    # 更新状态
    state = _load_state()
    rec = state.setdefault(platform, {})
    if is_valid:
        rec["status"] = "valid"
        rec["last_success_at"] = _now()
        logger.info("登录态验证成功: %s", platform)
    else:
        rec["status"] = "expired"
        rec["last_fail_at"] = _now()
        logger.info("登录态验证失败: %s", platform)
    _save_state(state)
    
    return get_status(platform)


async def periodic_check() -> None:
    """定期巡检（每小时）：对超期未成功使用的登录态标 expired。"""
    while True:
        try:
            now = time.time()
            state = _load_state()
            changed = False
            for p in PLATFORMS:
                platform = p["platform"]
                rec = state.get(platform) or {}
                if rec.get("status") not in ("imported", "valid"):
                    continue
                mtime = _cookie_mtime(platform)
                if not mtime:
                    continue
                last_success = rec.get("last_success_at")
                ref = now
                if last_success:
                    try:
                        ref = datetime.fromisoformat(last_success).timestamp()
                    except Exception:  # noqa: BLE001
                        pass
                if (now - mtime) / 86400 > STALE_DAYS or (now - ref) / 86400 > STALE_DAYS:
                    rec["status"] = "expired"
                    rec["note"] = f"超过 {STALE_DAYS} 天未成功使用，请重新导入登录态"
                    rec["updated_at"] = _now()
                    changed = True
            if changed:
                _save_state(state)
        except Exception:  # noqa: BLE001
            logger.exception("登录态巡检异常")
        await asyncio.sleep(3600)

async def _verify_douyin_in_browser(cookie_dict: dict[str, str]) -> str:
    """在真浏览器里验证抖音登录态：valid / expired / unknown。

    只用 cookie 结构 + 页面内 fetch：结构里得有登录凭证，页面里得能拿到昵称。
    任何一侧拿不准都返回 unknown，让上层保持原状态——检测不该把好登录态打掉。
    """
    keys = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
    if not any(cookie_dict.get(k) for k in keys):
        return "expired"

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                channel="chrome",
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            try:
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                cookies = [
                    {
                        "name": k,
                        "value": v,
                        "domain": ".douyin.com",
                        "path": "/",
                    }
                    for k, v in cookie_dict.items()
                    if v
                ]
                await context.add_cookies(cookies)
                page = await context.new_page()
                await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(4000)
                data = await page.evaluate(
                    "async () => (await fetch('/aweme/v1/web/user/profile/self/', "
                    "{credentials: 'include'})).json().catch(() => null)"
                )
                if isinstance(data, dict) and data.get("status_code") == 0:
                    user = data.get("user") or {}
                    if user.get("nickname"):
                        logger.info("抖音登录态验证通过: %s", user.get("nickname"))
                        return "valid"
                body = (await page.inner_text("body"))[:2000]
                if "扫码登录" in body or "验证码登录" in body:
                    return "expired"
                return "unknown"
            finally:
                await browser.close()
    except Exception as e:  # noqa: BLE001
        logger.warning("抖音浏览器验证失败: %s", e)
        return "unknown"
