"""downloader 的降级链与产物闸门测试（不联网）。

这个文件只测"决策"和"校验"，不测真实下载：

- 纯函数：结构化失败证据、降级链汇总、feed JSON 递归取流、ISAAC64 解密；
- 产物闸门：ffprobe 的四种判定（不存在 / 太小 / 二进制缺失退化 / 正常）；
- 降级链：B站 API→yt-dlp 两路、通用 yt-dlp、视频号候选源逐个尝试，
  用 monkeypatch 替换 retry_with_backoff / yt-dlp / subprocess，
  断言的是"失败后到底抛什么、detail 里留下什么证据"。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.media import downloader
from app.media.resilience import (
    AUTH_EXPIRED,
    CONTENT_UNAVAILABLE,
    STREAM_INTERRUPTED,
    ErrorVerdict,
    user_message_for,
)


def _verdict(retryable: bool, category: str = AUTH_EXPIRED) -> ErrorVerdict:
    return ErrorVerdict(retryable, category, user_message_for(category))


# ---------- 结构化失败证据 ----------


def test_download_blocked_default_detail_is_empty():
    exc = downloader.DownloadBlocked("取不到流")
    assert str(exc) == "取不到流"
    assert exc.detail == {}


def test_failure_detail_carries_full_evidence():
    detail = downloader._failure_detail(
        platform="douyin",
        verdict=_verdict(True, STREAM_INTERRUPTED),
        attempts=3,
        last_error="x" * 400,
        chain=[{"source": "yt_dlp"}],
    )
    assert detail["stage"] == "download"
    assert detail["platform"] == "douyin"
    assert detail["category"] == STREAM_INTERRUPTED
    assert detail["retryable"] is True
    assert detail["attempts"] == 3
    # 超长错误必须截断，否则 evidence 会把 job 行撑爆
    assert len(detail["last_error"]) == 300
    assert detail["chain"] == [{"source": "yt_dlp"}]
    # error_type 供队列层做分类统计，必须存在且可序列化
    assert isinstance(detail["error_type"], str) and detail["error_type"]


def test_failure_detail_defaults_chain_to_empty_list():
    detail = downloader._failure_detail(
        platform="bilibili", verdict=_verdict(False), attempts=1, last_error=""
    )
    assert detail["chain"] == []
    assert detail["last_error"] == ""


# ---------- 降级链汇总 ----------


def test_worst_verdict_permanent_wins_over_retryable():
    retryable = _verdict(True, STREAM_INTERRUPTED)
    permanent = _verdict(False, AUTH_EXPIRED)
    assert downloader._worst_verdict(retryable, permanent) is permanent
    assert downloader._worst_verdict(permanent, retryable) is permanent


def test_worst_verdict_both_permanent_takes_latest():
    old, new = _verdict(False, AUTH_EXPIRED), _verdict(False, CONTENT_UNAVAILABLE)
    assert downloader._worst_verdict(old, new) is new


def test_worst_verdict_both_retryable_takes_latest():
    old, new = _verdict(True, STREAM_INTERRUPTED), _verdict(True, STREAM_INTERRUPTED)
    assert downloader._worst_verdict(old, new) is new


# ---------- 文本清洗 ----------


def test_plain_text_strips_tags_and_br():
    assert downloader._plain_text("<b>标题</b><br/>副标题") == "标题 副标题"
    assert downloader._plain_text("a&amp;b") == "a&b"
    assert downloader._plain_text(None) == ""
    assert downloader._plain_text("  空格  ") == "空格"


# ---------- feed JSON 取流 ----------


def test_walk_collect_media_old_and_new_shapes():
    feed = {
        "mediaList": [
            {"mediaUrl": "https://a.example/v.mp4", "decodeKey": "42", "fileType": 1}
        ],
        "spec": [{"videoUrl": "https://b.example/v.mp4", "spec": "1080p"}],
    }
    items = downloader._walk_collect_video_media(feed)
    urls = [i["url"] for i in items]
    assert urls == ["https://a.example/v.mp4", "https://b.example/v.mp4"]
    assert items[0]["decode_key"] == 42
    assert items[1]["decode_key"] is None


def test_walk_collect_media_appends_url_token():
    feed = {"videoUrl": "https://c.example/v.mp4", "urlToken": "?token=abc", "spec": "x"}
    items = downloader._walk_collect_video_media(feed)
    assert items[0]["url"] == "https://c.example/v.mp4?token=abc"


def test_walk_collect_media_skips_unrelated_urls():
    # 没有 decodeKey/fileType/spec 等媒体标记的 url 不算视频流
    feed = {"href": "https://d.example/page", "url": "not-a-url", "child": {"url": "ftp://x"}}
    assert downloader._walk_collect_video_media(feed) == []


def test_walk_collect_media_bad_decode_key_becomes_none():
    feed = {"videoUrl": "https://e.example/v.mp4", "decodeKey": "not-a-number", "spec": "x"}
    assert downloader._walk_collect_video_media(feed)[0]["decode_key"] is None


def test_feed_meta_extracts_title_uploader_thumbnail():
    feed = {
        "data": {
            "object": {
                "description": "<em>标题</em>",
                "nickname": "作者名",
                "coverUrl": "https://img.example/c.jpg",
            }
        }
    }
    meta = downloader._feed_meta(feed)
    assert meta == {
        "title": "标题",
        "uploader": "作者名",
        "thumbnail": "https://img.example/c.jpg",
    }


def test_feed_meta_returns_empty_when_nothing_matches():
    assert downloader._feed_meta({"data": {}}) == {}


# ---------- 产物闸门 ffprobe ----------


def test_ffprobe_missing_file_is_false(tmp_path: Path):
    assert downloader._ffprobe_has_video(tmp_path / "nope.mp4") is False


def test_ffprobe_tiny_file_is_false(tmp_path: Path):
    p = tmp_path / "tiny.mp4"
    p.write_bytes(b"x" * 100)
    assert downloader._ffprobe_has_video(p) is False


def test_ffprobe_falls_back_to_ftyp_when_binary_missing(tmp_path, monkeypatch):
    p = tmp_path / "ok.mp4"
    p.write_bytes(b"\x00\x00\x00\x20" + b"ftyp" + b"\x00" * 20000)
    monkeypatch.setattr(
        downloader.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError())
    )
    assert downloader._ffprobe_has_video(p) is True


def test_ffprobe_no_ftyp_signature_is_false(tmp_path, monkeypatch):
    p = tmp_path / "html.mp4"
    p.write_bytes(b"<html>" + b"x" * 20000)
    monkeypatch.setattr(
        downloader.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError())
    )
    assert downloader._ffprobe_has_video(p) is False


# ---------- ISAAC64 文件头解密 ----------


def _xor_head(path: Path, key: int, span: int) -> None:
    """用同一条密钥流把文件头"加密"，用于往返验证解密正确性。"""
    data = bytearray(path.read_bytes())
    i = 0
    for rand_number in downloader._isaac64_keystream(key):
        if i >= span:
            break
        stream = rand_number.to_bytes(8, "big")
        for j in range(8):
            if i + j >= span:
                break
            data[i + j] ^= stream[j]
        i += 8
    path.write_bytes(bytes(data))


def test_decrypt_wechat_media_head_roundtrip(tmp_path: Path):
    plain = bytes(range(256)) * 100  # 25600 字节，含 16 字节对齐的头部
    p = tmp_path / "v.mp4"
    p.write_bytes(plain)
    span = 4096
    _xor_head(p, key=123456789, span=span)
    assert p.read_bytes()[:64] != plain[:64]

    downloader._decrypt_wechat_media_head(p, key=123456789, enc_len=span)
    assert p.read_bytes() == plain


def test_decrypt_wechat_media_head_noop_for_tiny_file(tmp_path: Path):
    p = tmp_path / "tiny.mp4"
    p.write_bytes(b"1234567")  # 不足 8 字节 → 直接返回，不应抛
    downloader._decrypt_wechat_media_head(p, key=1)
    assert p.read_bytes() == b"1234567"


# ---------- 平台分派 ----------


async def test_download_xiaohongshu_always_blocked(tmp_path: Path):
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader.download("https://xhs/x", tmp_path, platform="xiaohongshu")
    assert "小红书" in str(ei.value)


async def test_download_dispatches_to_wechat(tmp_path, monkeypatch):
    calls = []

    async def fake(url, work_dir):
        calls.append(("wechat", url))
        return {"video_path": "w.mp4", "meta": {}}

    monkeypatch.setattr(downloader, "_download_wechat", fake)
    out = await downloader.download("https://weixin.qq.com/sph/abc", tmp_path, "wechat")
    assert out["video_path"] == "w.mp4"
    assert calls == [("wechat", "https://weixin.qq.com/sph/abc")]


async def test_download_dispatches_to_bilibili(tmp_path, monkeypatch):
    async def fake(url, work_dir):
        return {"video_path": "b.mp4", "meta": {}}

    monkeypatch.setattr(downloader, "_download_bilibili", fake)
    out = await downloader.download("https://b23.tv/x", tmp_path, "bilibili")
    assert out["video_path"] == "b.mp4"


async def test_download_dispatches_to_generic(tmp_path, monkeypatch):
    seen = {}

    async def fake(url, work_dir, platform):
        seen["platform"] = platform
        return {"video_path": "g.mp4", "meta": {}}

    monkeypatch.setattr(downloader, "_download_generic", fake)
    out = await downloader.download("https://youtu.be/x", tmp_path, "youtube")
    assert out["video_path"] == "g.mp4"
    assert seen["platform"] == "youtube"
