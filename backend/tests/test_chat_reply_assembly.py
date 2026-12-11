"""聊天回复拼装的纯函数测试（2026-12-11 引入）。

``format_breakdown_refs`` / ``dedupe_citations`` / ``_assemble_find_content_reply``
是「找内容」与「历史拆解参考」两条回复路径的拼装层，全部是纯函数，
但它们决定了用户看到什么、以及 citations 有没有重复：

- 历史拆解参考必须显式标注「素材背景，不代表用户偏好」，
  否则模型会把检索到的素材当成用户画像。
- 整片拆解已经推荐过的脚本，不能再挂一堆素材点（同一支片刷屏）。
- citations 去重按 (video_id, url, chunk_kind)，只去掉完全重复，不做模糊合并。
"""
from __future__ import annotations

from app.routers.chat import (
    CHAT_CHUNK_PREVIEW,
    _assemble_find_content_reply,
    dedupe_citations,
    format_breakdown_refs,
)


def test_format_breakdown_refs_empty():
    assert format_breakdown_refs([]) == ""


def test_format_breakdown_refs_labels_and_truncation():
    chunk = {
        "chunk_kind": "hook",
        "title": "开场钩子",
        "content": "第一句就用\n反差制造好奇" + "啊" * 200,
        "video_title": "测试片",
    }
    out = format_breakdown_refs([chunk])

    assert out.startswith("【历史拆解参考·素材背景，不代表用户偏好】")
    assert "- [钩子] 开场钩子：" in out
    # 换行被压平，避免破坏段落结构
    assert "\n反差" not in out
    # 内容按 CHAT_CHUNK_PREVIEW 截断
    assert len(out) < CHAT_CHUNK_PREVIEW + 120
    assert "（来源：测试片）" in out


def test_format_breakdown_refs_unknown_kind_falls_back():
    out = format_breakdown_refs([{"chunk_kind": "mystery", "content": "内容"}])

    assert "[mystery]" in out
    assert "历史拆解" in out  # 缺 title 时的默认标题


def test_dedupe_citations_keeps_first_order():
    a = {"video_id": "v1", "url": "u1", "chunk_kind": "segment", "title": "A"}
    b = {"video_id": "v1", "url": "u1", "chunk_kind": "segment", "title": "A 重复"}
    c = {"video_id": "v1", "url": "u1", "chunk_kind": "hook", "title": "C"}

    out = dedupe_citations([a, b, c])

    assert [x["title"] for x in out] == ["A", "C"]


def test_dedupe_citations_tolerates_missing_fields():
    out = dedupe_citations([{}, {"video_id": "v2"}])

    assert len(out) == 2


def test_assemble_find_content_reply_whole_and_chunks():
    whole = [
        {
            "script_id": "s1",
            "idea": "一句话讲完选题",
            "title": "整片标题",
            "platform": "douyin",
            "url": "https://v/1",
            "video_id": "v1",
            "score": 0.91,
        }
    ]
    chunks = [
        # 与整片同脚本：应被跳过，不重复挂素材点
        {"script_id": "s1", "chunk_kind": "hook", "title": "同片钩子", "content": "不该出现"},
        # 同脚本第二条：也只留首条
        {"script_id": "s2", "chunk_kind": "segment", "title": "另一片段落", "content": "要点一"},
        {"script_id": "s2", "chunk_kind": "hook", "title": "另一片钩子", "content": "要点二"},
    ]

    text, citations = _assemble_find_content_reply("火锅", whole, chunks)

    assert "我帮你找了找和「火锅」相关的内容" in text
    assert "【整片拆解】" in text
    assert "【可复用素材点】" in text
    assert "不该出现" not in text          # 整片已推荐过的脚本被剔除
    assert "要点二" not in text            # 同一脚本只留首条
    assert "要点一" in text

    # citations：整片一条 + 素材点一条，按 (video_id,url,chunk_kind) 去重
    assert len(citations) == 2
    assert citations[0]["chunk_kind"] == "script_summary"
    assert citations[0]["video_id"] == "v1"
    assert citations[1]["chunk_kind"] == "segment"


def test_assemble_find_content_reply_without_cards():
    text, citations = _assemble_find_content_reply("冷启动", [], [])

    assert citations == []
    assert "【整片拆解】" not in text
    assert "要不要" not in text or text.endswith("发链接给我就行。")
