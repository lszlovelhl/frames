"""多账号 cookie 池：迁移、轮替、固定、删除。"""
import pytest

from app.media import cookies as c


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "COOKIE_DIR", tmp_path)
    monkeypatch.setattr(c, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(c, "ACCOUNTS_FILE", tmp_path / "accounts.json")
    c._recent_pick.clear()
    return tmp_path


DOUYIN_COOKIE = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\tabc"


def test_legacy_single_file_is_migrated(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")

    book = c.list_accounts("douyin")

    assert [a["label"] for a in book["accounts"]] == ["默认账号"]
    assert book["accounts"][0]["has_cookie"] is True
    assert book["strategy"] == "manual"


def test_second_account_switches_to_rotate(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")

    c.create_account("douyin", "小号")

    book = c.list_accounts("douyin")
    assert len(book["accounts"]) == 2
    assert book["strategy"] == "rotate"


def test_rotation_picks_least_recently_used(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")
    second = c.create_account("douyin", "小号")
    c.save_cookies("douyin", DOUYIN_COOKIE, account_id=second)

    picks = [c._pick_account("douyin") for _ in range(3)]

    # 两个账号轮着来，第三次回到第一个
    assert picks[0] == "acc_default"
    assert picks[1] == second
    assert picks[2] == "acc_default"


def test_cookie_path_is_sticky_within_window(store):
    """一次抓取里连取两次必须是同一个账号。"""
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")
    second = c.create_account("douyin", "小号")
    c.save_cookies("douyin", DOUYIN_COOKIE, account_id=second)
    assert c.cookie_path("douyin") == c.cookie_path("douyin")


def test_manual_strategy_always_returns_active(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")
    second = c.create_account("douyin", "小号")
    c.save_cookies("douyin", DOUYIN_COOKIE, account_id=second)
    c.set_strategy("douyin", "manual")
    c.activate_account("douyin", second)

    assert c.cookie_path("douyin").name == f"{second}.cookies.txt"
    c._recent_pick.clear()
    assert c.cookie_path("douyin").name == f"{second}.cookies.txt"


def test_delete_account_falls_back_to_remaining(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")
    second = c.create_account("douyin", "小号")
    c.save_cookies("douyin", DOUYIN_COOKIE, account_id=second)

    book = c.delete_account("douyin", second)

    assert [a["id"] for a in book["accounts"]] == ["acc_default"]
    assert not (store / "douyin" / f"{second}.cookies.txt").exists()


def test_clear_one_account_keeps_platform_usable(store):
    (store / "douyin.cookies.txt").write_text(DOUYIN_COOKIE, encoding="utf-8")
    c.list_accounts("douyin")
    second = c.create_account("douyin", "小号")
    c.save_cookies("douyin", DOUYIN_COOKIE, account_id=second)

    c.clear_cookies("douyin", account_id=second)

    assert c.list_accounts("douyin")["accounts"][0]["id"] == "acc_default"
    assert c.get_status("douyin")["has_cookie"] is True


def test_save_with_label_creates_account(store):
    c.list_accounts("douyin")

    out = c.save_cookies("douyin", DOUYIN_COOKIE, label="主号")

    book = c.list_accounts("douyin")
    assert out["account_id"] == book["accounts"][0]["id"]
    assert book["accounts"][0]["label"] == "主号"
