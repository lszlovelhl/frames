"""账号资料（昵称/头像）抓取的纯逻辑测试，不打网络。"""
import pytest

from app.media import account_profile as ap
from app.media import cookies as c

COOKIE = (
    "# Netscape HTTP Cookie File\n"
    ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tabc\n"
    ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tdef\n"
)
PLATFORM = "bilibili"


@pytest.fixture()
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "AVATAR_DIR", tmp_path / "avatars")
    c.list_accounts(PLATFORM)
    aid = c.create_account(PLATFORM, "主号")
    c.save_cookies(PLATFORM, COOKIE, account_id=aid)
    return aid


def test_cookies_from_text_parses_netscape():
    parsed = ap._cookies_from_text(COOKIE)

    assert [x["name"] for x in parsed] == ["SESSDATA", "bili_jct"]
    assert parsed[0]["domain"] == ".bilibili.com"
    assert parsed[0]["secure"] is True
    assert parsed[0]["expires"] == -1  # 0 表示会话 cookie，Playwright 要 -1


@pytest.mark.asyncio
async def test_refresh_without_cookie_reports_reason():
    out = await ap.refresh_profile(PLATFORM, "acc_none")

    assert out["name"] is None
    assert out["has_avatar"] is False
    assert "cookie" in out["note"]


@pytest.mark.asyncio
async def test_refresh_writes_nickname_back(account, monkeypatch):
    async def fake_profile(_text):
        return "龙仕倬", None

    monkeypatch.setattr(ap, "_bilibili_profile", fake_profile)

    out = await ap.refresh_profile(PLATFORM, account)

    assert out["name"] == "龙仕倬"
    rows = c.list_accounts(PLATFORM)["accounts"]
    assert rows[0]["name"] == "龙仕倬"


@pytest.mark.asyncio
async def test_auto_numbered_label_is_replaced_by_nickname(account, monkeypatch):
    """账号名是自动编号（账号N）时换成真昵称，用户自己起的名字不动。"""
    auto = c.create_account(PLATFORM, "账号1")
    c.save_cookies(PLATFORM, COOKIE, account_id=auto)

    async def fake_profile(_text):
        return "龙仕倬", None

    monkeypatch.setattr(ap, "_bilibili_profile", fake_profile)
    await ap.refresh_profile(PLATFORM, auto)

    labels = {a["id"]: a["label"] for a in c.list_accounts(PLATFORM)["accounts"]}
    assert labels[auto] == "龙仕倬"
    assert labels[account] == "主号"  # 用户命名的保持原样


@pytest.mark.asyncio
async def test_failed_refresh_keeps_previous_nickname(account, monkeypatch):
    async def ok_profile(_text):
        return "龙仕倬", None

    monkeypatch.setattr(ap, "_bilibili_profile", ok_profile)
    await ap.refresh_profile(PLATFORM, account)

    async def broken_profile(_text):
        return None, None

    monkeypatch.setattr(ap, "_bilibili_profile", broken_profile)
    await ap.refresh_profile(PLATFORM, account)

    assert c.list_accounts(PLATFORM)["accounts"][0]["name"] == "龙仕倬"


@pytest.mark.asyncio
async def test_avatar_downloaded_to_local_file(account, monkeypatch):
    async def fake_profile(_text):
        return "龙仕倬", "https://i0.hdslb.com/bfs/face/x.jpg"

    async def fake_download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"JPEG")
        return True

    monkeypatch.setattr(ap, "_bilibili_profile", fake_profile)
    monkeypatch.setattr(ap, "_download_avatar", fake_download)

    out = await ap.refresh_profile(PLATFORM, account)

    assert out["has_avatar"] is True
    assert ap.avatar_path(PLATFORM, account).read_bytes() == b"JPEG"
    assert c.list_accounts(PLATFORM)["accounts"][0]["has_avatar"] is True