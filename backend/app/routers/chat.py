"""自然语言对话接口：用户说人话，AI 理解意图并调用对应功能。

各个平台（飞书/微信/网页）都接这一个口子。
"""
from __future__ import annotations

import json
import logging
import re

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])

# ==============================================================
# P1 RAG 召回增强常量（魔法数收口；检索失败一律静默降级，不拖垮主流程）
# ==============================================================
MEMORY_TOP_K = 3            # chat/followup 记忆召回条数（既有行为，保持不变）
CHAT_CHUNK_TOP_K = 3        # chat/followup 历史拆解参考召回条数（素材为辅）
CHAT_CHUNK_PREVIEW = 120    # 拆解参考段落内容截断长度
FIND_WHOLE_TOP_K = 3        # find_content 整片向量推荐条数（既有行为，保持不变）
FIND_CHUNK_TOP_K = 4        # find_content 分块素材点召回条数
FIND_CHUNK_KINDS = (
    "hook",
    "reusable_element",
    "completion_driver",
    "segment",
)

# 分块类型 → 中文展示标签（与 breakdown_index.CHUNK_KINDS 对齐，避免路由层裸字符串）
CHUNK_KIND_LABELS = {
    "script_summary": "整片概览",
    "segment": "段落结构",
    "hook": "钩子",
    "sentence_function": "高价值句",
    "completion_driver": "完播驱动",
    "reusable_element": "可复用积木",
}


def format_breakdown_refs(chunks: list[dict]) -> str:
    """把拆解分块命中拼成「历史拆解参考」上下文段落（纯函数，离线可测）。

    记忆为主、拆解素材为辅；段落头部显式标注「素材背景，不代表用户偏好」，
    避免模型把检索素材误当用户画像。空列表返回空串。
    """
    if not chunks:
        return ""
    lines: list[str] = []
    for c in chunks:
        label = CHUNK_KIND_LABELS.get(c.get("chunk_kind"), c.get("chunk_kind") or "拆解素材")
        title = str(c.get("title") or "历史拆解")[:40]
        content = (c.get("content") or "").strip().replace("\n", " ")[:CHAT_CHUNK_PREVIEW]
        src = c.get("video_title") or ""
        suffix = f"（来源：{src}）" if src else ""
        lines.append(f"- [{label}] {title}：{content}{suffix}")
    return "【历史拆解参考·素材背景，不代表用户偏好】\n" + "\n".join(lines)


def dedupe_citations(items: list[dict]) -> list[dict]:
    """citations 按 (video_id, url, chunk_kind) 去重，保持首次出现顺序（纯函数）。"""
    seen: set[tuple[str, str, str]] = set()
    out: list[dict] = []
    for it in items or []:
        key = (
            str(it.get("video_id") or ""),
            str(it.get("url") or ""),
            str(it.get("chunk_kind") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _assemble_find_content_reply(
    query: str,
    whole_cards: list[dict],
    chunk_cards: list[dict],
    entity_hint: str = "",
) -> tuple[str, list[dict]]:
    """find_content 回复拼装（纯函数）：区分「整片拆解」与「可复用素材点」两段。

    whole_cards 字段：script_id/title/platform/url/video_id/idea/score；
    chunk_cards 直接采用 ``search_chunks`` item 形状。
    citations 保留旧契约 title/platform/url，并补充 chunk_kind/score/video_id。
    """
    lines = [f"我帮你找了找和「{query}」相关的内容{entity_hint}："]
    citations: list[dict] = []
    whole_script_ids = {str(c.get("script_id")) for c in whole_cards if c.get("script_id")}

    if whole_cards:
        lines.append("\n【整片拆解】")
        for i, c in enumerate(whole_cards, 1):
            lines.append(f"{i}. {c.get('idea') or ''}（{c.get('title') or '未命名视频'}）")
            citations.append({
                "title": (c.get("title") or "未命名视频")[:60],
                "platform": c.get("platform") or "",
                "url": c.get("url") or "",
                "chunk_kind": "script_summary",
                "score": c.get("score"),
                "video_id": c.get("video_id"),
            })

    if chunk_cards:
        lines.append("\n【可复用素材点】")
        listed_scripts: set[str] = set()
        for c in chunk_cards:
            sid = str(c.get("script_id") or "")
            # 按 script_id 去重：整片已推荐过的脚本不重复挂素材点；同脚本只留首条高分块
            if sid and (sid in whole_script_ids or sid in listed_scripts):
                continue
            if sid:
                listed_scripts.add(sid)
            label = CHUNK_KIND_LABELS.get(c.get("chunk_kind"), c.get("chunk_kind") or "素材")
            content = (c.get("content") or "").strip().replace("\n", " ")[:80]
            lines.append(f"- [{label}] {c.get('title') or ''}：{content}")
            citations.append({
                "title": (c.get("video_title") or c.get("title") or "历史拆解片段")[:60],
                "platform": c.get("platform") or "",
                "url": c.get("url") or "",
                "chunk_kind": c.get("chunk_kind"),
                "score": c.get("score"),
                "video_id": c.get("video_id"),
            })

    lines.append("\n要我拆个类似的新视频吗？发链接给我就行。")
    return "\n".join(lines), dedupe_citations(citations)


async def _recall_chat_context(db, message: str, user_id: str) -> tuple[str, list[dict]]:
    """chat/followup 双路召回：记忆（主）+ 历史拆解分块（辅）。

    返回 ``(memories_text, chunk_items)``；任一路异常 logger.warning 后降级为空，
    绝不把检索错误抛进聊天主流程。
    """
    memories = ""
    chunks: list[dict] = []
    try:
        from app.services.memory_search import hybrid_search
        mem_rows = await hybrid_search(db, message, user_id=user_id, top_k=MEMORY_TOP_K)
        if mem_rows:
            memories = "；".join(r["content"] for r in mem_rows)
    except Exception as e:  # noqa: BLE001
        logger.warning("聊天记忆召回失败（静默降级为空）：%s", e)
    try:
        from app.services import breakdown_index as bidx
        res = await bidx.search_chunks(db, message, top_k=CHAT_CHUNK_TOP_K)
        chunks = res.get("items", [])
    except Exception as e:  # noqa: BLE001
        logger.warning("聊天拆解分块召回失败（静默降级为空）：%s", e)
    return memories, chunks


class ChatRequest(BaseModel):
    message: str
    user_id: str = "anonymous"
    platform: str = "web"  # web / feishu / wechat / douyin
    session_id: str | None = None  # 指定继续某个历史会话（不传则用最新/新建）


class MemoryCreate(BaseModel):
    """记忆中心手动添加记忆。"""
    content: str
    memory_type: str = "preference"  # preference / feedback / dream
    importance: int = 5


class ForkRequest(BaseModel):
    """会话分叉（OpenWebUI fork）：从某条消息后开一条新分支。"""
    session_id: str
    up_to_index: int = -1  # 复制到第几条消息（含，0 起算）；-1 复制全部


# 意图识别 prompt
SYSTEM_PROMPT = """你是帧间（Frames）AI 短视频拆解平台的助手。用户会用自然语言和你对话，你需要识别用户意图并提取参数。

当前支持的功能：
1. **拆解视频**：用户想上传/拆解一个视频
   - 意图码：breakdown
   - 参数：url（视频链接）
   - 触发词：拆解、分析、拆一下、帮我看看这个视频、这个视频讲什么、帮我拆
   - 示例输入："帮我拆解 https://v.douyin.com/abc123"
   - 示例输出：{"intent": "breakdown", "url": "https://v.douyin.com/abc123", "video_id": ""}

2. **查拆解结果**：用户想查某个视频的拆解进度或结果
   - 意图码：get_result
   - 参数：video_id（拆解任务 ID）
   - 触发词：结果、进度、拆完了吗、查一下、怎么样了、好了吗、拆好没
   - 示例输入："拆完了吗"
   - 示例输出：{"intent": "get_result", "url": "", "video_id": ""}
   - 注意：如果上下文里有最近的 job_id，video_id 留空，系统会自动用上下文的

3. **找相似视频**：用户想找类似的视频
   - 意图码：similar
   - 参数：video_id
   - 触发词：相似、类似、推荐、还有类似的吗、有没有差不多的
   - 示例输入："还有类似的视频吗"
   - 示例输出：{"intent": "similar", "url": "", "video_id": ""}

4. **帮助**：用户不知道能做什么
   - 意图码：help
   - 参数：无
   - 触发词：你能做什么、帮助、怎么用、有什么功能、介绍下、你能干嘛
   - 示例输入："你能做什么"
   - 示例输出：{"intent": "help", "url": "", "video_id": ""}

5. **记住偏好**：用户想让 AI 记住某个偏好或习惯
   - 意图码：remember
   - 参数：content（要记住的内容）
   - 触发词：记住、我喜欢、我偏好、以后都、别忘了、记一下
   - 示例输入："记住我喜欢口播类视频"
   - 示例输出：{"intent": "remember", "url": "", "video_id": "", "content": "我喜欢口播类视频"}

6. **查记忆**：用户想知道 AI 记住了什么
   - 意图码：recall
   - 参数：无
   - 触发词：你记住了我什么、我的偏好、你记得我什么
   - 示例输入："你都记住我什么了"
   - 示例输出：{"intent": "recall", "url": "", "video_id": ""}

7. **反馈**：用户对拆解结果不满意，提反馈
   - 意图码：feedback
   - 参数：content（反馈内容）
   - 触发词：不准、不对、不好、不满意、太差了、有问题
   - 示例输入："这个分析不准"
   - 示例输出：{"intent": "feedback", "url": "", "video_id": "", "content": "这个分析不准"}

7. **闲聊**：用户随便聊聊，问候、寒暄，不涉及具体功能
   - 意图码：chat
   - 参数：content（用户说的话）
   - 触发词：你今天怎么样、累不累、在干嘛、谢谢、哈哈、你好、hi、嗨、在吗、早安、晚安、早上好、最近
   - 示例输入："你好"
   - 示例输出：{"intent": "chat", "url": "", "video_id": "", "content": "你好"}

8. **回答追问**：用户回答 AI 刚才问的问题（比如想重点分析什么）
   - 意图码：followup
   - 参数：content（用户回答的内容）
   - 触发词：开头钩子、情绪曲线、段落结构、重点、关注、分析什么
   - 示例输入："开头钩子"
   - 示例输出：{"intent": "followup", "url": "", "video_id": "", "content": "开头钩子"}

只返回 JSON，不要其他内容。"""


async def _llm_intent_with_context(message: str, system_prompt: str) -> dict:
    """用 LLM 识别用户意图（带上下文）。"""
    from app.services.two_layer.pipeline import call_flash_llm
    try:
        resp = await call_flash_llm(
            prompt=message,
            system=system_prompt,
            max_tokens=200,
        )
        m = re.search(r'\{.*\}', resp, re.DOTALL)
        if m:
            return json.loads(m.group())
    except Exception as e:
        logger.warning("意图识别失败：%s", e)
    return {"intent": "help", "url": "", "video_id": ""}


async def _llm_intent(message: str) -> dict:
    """用 LLM 识别用户意图。"""
    return await _llm_intent_with_context(message, SYSTEM_PROMPT)


async def _handle_breakdown(db, url, session_id, message: str = "") -> tuple[str, dict]:
    """处理拆解意图。返回 (回复文本, 额外数据)。

    多步工作流（plan→act）：用户同时要求"拆解+写文案"时，
    挂文案待办，拆解完成后自动生成，不用再单独说一遍。
    """
    from sqlalchemy import text as sa_text

    from app.routers.videos import create_video

    if not url:
        return "发个视频链接给我，我帮你拆解。支持抖音/B站/YouTube。", {}

    # 复合意图检测：拆解 + 自动出文案（小红书/总结/写成/报告）
    want_copywriting = any(w in message for w in ["文案", "小红书", "总结", "写成", "报告", "推广文", "写成文"])

    try:
        result = await create_video(VideoCreate(url=url), db=db)
        # 已存在视频走 _video_public 分支（无 video_id 字段），兼容取 id
        video_id = result.get("video_id") or result.get("id", "")
        if want_copywriting and video_id:
            try:
                from app.services.copywriting import set_pending
                style = "小红书" if "小红书" in message else "短视频发布文案"
                await set_pending(db, video_id, style)
            except Exception as e:
                logger.warning("文案待办挂载失败：%s", e)
                want_copywriting = False

        reply = (
            "收到！开始拆解这个视频了 🎬\n"
            "预计 3-5 分钟出结果。\n"
            "\n"
        )
        if want_copywriting:
            reply += (
                "按你的要求，这次是两步走：\n"
                "① 先拆解分析 ② 拆完自动写一条「小红书风格」发布文案\n"
                "完成问我「拆完了吗」就能一起拿到。\n"
                "\n"
            )
        reply += (
            "对了，你想重点分析什么？比如：\n"
            "• 开头钩子\n"
            "• 情绪曲线\n"
            "• 段落结构\n"
            "直接告诉我，我会在报告里特别标注。"
        )
        await db.execute(sa_text(
            "UPDATE chat_sessions SET last_job_id=:jid, updated_at=CURRENT_TIMESTAMP WHERE id=:sid"
        ), {"jid": result.get("analysis_id"), "sid": session_id})
        return reply, {"job_id": result.get("analysis_id")}
    except Exception as e:
        return f"拆解失败了：{str(e)[:100]}", {}


async def _handle_get_result(db, video_id) -> str:
    """处理查结果意图。"""
    from sqlalchemy import text as sa_text

    if not video_id:
        return "告诉我你想查哪个视频，发链接或者视频ID。"

    try:
        # 入参既可能是 job id，也可能（更常见）是 video id / 抖音 32 位 hex，
        # 而 SQLite 里 Uuid 列存的是不带横线的 32 位字符：统一按「去横线」比对，
        # 否则用户发视频链接来查结果永远只会得到「没找到」。
        key = str(video_id).replace("-", "").strip()
        row = (await db.execute(text(
            "SELECT status, pct, message, script_id FROM breakdown_jobs "
            "WHERE REPLACE(id,'-','')=:jid OR REPLACE(video_id,'-','')=:jid "
            "ORDER BY created_at DESC LIMIT 1"
        ), {"jid": key})).fetchone()
        if not row:
            return "没找到这个拆解任务，确认一下 ID 对不对？"

        status, pct, msg, sid = row
        if status == "done":
            try:
                sid_str = (sid.hex if hasattr(sid, "hex") else str(sid)).replace("-", "")
                script_row = (await db.execute(sa_text(
                    "SELECT quality_score, core_idea FROM script_script WHERE REPLACE(id,'-','')=:sid"
                ), {"sid": sid_str})).fetchone()
                segments_row = (await db.execute(sa_text(
                    "SELECT count(*) FROM script_segment WHERE REPLACE(script_id,'-','')=:sid"
                ), {"sid": sid_str})).fetchone()
                q = script_row[0] if script_row else 0
                ci = script_row[1] if script_row else ""
                seg_count = segments_row[0] if segments_row else 0

                # 查前 3 个段落的概要
                seg_rows = (await db.execute(sa_text(
                    "SELECT start_ms, summary FROM script_segment "
                    "WHERE REPLACE(script_id,'-','')=:sid ORDER BY start_ms LIMIT 3"
                ), {"sid": sid_str})).fetchall()

                seg_lines = []
                for i, r in enumerate(seg_rows, 1):
                    seg_lines.append(f"  {i}. {r[1][:30]}..." if r[1] else f"  {i}. 第{r[0]}ms")

                seg_text = "\n".join(seg_lines) if seg_lines else "  （暂无）"

                # 查用户偏好（本函数只拿到 video_id，没有 session 上下文：
                # 按 last_job_id 反查最近一次的会话，取不到就当无偏好。原写法用了未定义的
                # session_id，查结果走到这一步必然 NameError）
                prefs_row = (await db.execute(sa_text(
                    "SELECT preferences FROM chat_sessions WHERE REPLACE(last_job_id,'-','')=:jid "
                    "ORDER BY updated_at DESC LIMIT 1"
                ), {"jid": video_id})).fetchone()
                prefs = prefs_row[0] if prefs_row else ""

                # 根据偏好调整结果展示
                highlight = ""
                if prefs:
                    highlight = f"\n⭐ 你之前说想重点分析「{prefs}」"

                # 让 LLM 解读一下结果，更有温度
                from app.services.two_layer.pipeline import call_flash_llm
                try:
                    insight = await call_flash_llm(
                        prompt=f"质量分：{q}，段落数：{seg_count}，核心想法：{ci[:100]}。用一两句话点评一下这个视频，像朋友聊天一样。",
                        system="你是短视频拆解专家，用轻松的语气点评拆解结果，短一点。",
                        max_tokens=150,
                    )
                    insight_text = f"\n💡 AI 点评：{insight.strip()}"
                except Exception:
                    insight_text = ""

                # 多步工作流：若该视频有自动生成的文案，附带展示
                cw_text = ""
                try:
                    from app.services.copywriting import get_copywriting
                    cw = await get_copywriting(db, video_id)
                    if cw:
                        cw_text = f"\n\n✍️ 自动生成的发布文案：\n{cw[:300]}"
                except Exception:
                    pass

                # 自我反思：展示自检结论（不假装完美，有硬伤就明说）
                sr_text = ""
                try:
                    sr = (await db.execute(sa_text(
                        "SELECT self_review FROM script_script WHERE REPLACE(id,'-','')=:sid"
                    ), {"sid": sid_str})).fetchone()
                    if sr and sr[0]:
                        import json as _json
                        try:
                            rv = _json.loads(sr[0])
                        except Exception:
                            rv = {}
                        if rv.get("score") is not None:
                            sr_text = f"\n\n🔍 自检：质量 {rv.get('score')}/10"
                            if rv.get("regenerated"):
                                sr_text += "\n✅ 已按自检问题自动修订摘要（透明标注，非假装重拆）"
                            if rv.get("verdict"):
                                sr_text += f"｜{rv['verdict']}"
                            if rv.get("issues"):
                                sr_text += "\n" + "".join(f"  ⚠️ {i[:40]}\n" for i in rv["issues"][:3])
                except Exception:
                    pass

                return (
                    f"✅ 拆解完成！\n"
                    f"📊 质量分：{q} · 段落数：{seg_count}\n"
                    f"🎯 核心想法：{ci[:40]}...\n"
                    f"\n📑 段落概要（前 3 段）：\n{seg_text}\n"
                    f"{highlight}"
                    f"{insight_text}"
                    f"{sr_text}"
                    f"{cw_text}\n"
                    f"\n"
                    f"要不要我帮你找类似的视频？"
                )
            except Exception:
                return "✅ 拆解完成！进度：100%"
        elif status == "failed":
            # 错误自愈：根据错误原因给建议
            err_msg = msg or "未知原因"
            tips = []
            if "下载失败" in err_msg or "Unsupported URL" in err_msg:
                tips.append("链接可能不对，试试复制抖音 App 里的分享链接")
                tips.append("视频可能是私密的，检查一下权限")
            elif "素材不足" in err_msg:
                tips.append("这个视频可能没有语音，或者画面太模糊")
                tips.append("试试换个有口播的视频")
            elif "超时" in err_msg or "timeout" in err_msg.lower():
                tips.append("LLM 调用超时了，稍后再试一次")
            elif "应用重启" in err_msg:
                tips.append("刚才服务重启了，重新发一次链接吧")
            else:
                tips.append("试试换个链接")
                tips.append("或者等几分钟再试")

            tips_text = "\n".join(f"• {t}" for t in tips)
            return f"❌ 拆解失败：{err_msg}\n\n💡 建议：\n{tips_text}"
        else:
            return f"⏳ 拆解进行中...\n进度：{pct}%\n阶段：{msg or '处理中'}"
    except Exception as e:
        return f"查询失败：{str(e)[:100]}"


async def _handle_similar(db, video_id) -> str:
    """处理找相似意图。"""
    if not video_id:
        return "告诉我你想找哪个视频的相似推荐？"
    try:
        from app.routers.videos import similar_videos
        result = await similar_videos(video_id=video_id, top_k=5, db=db)
        items = result.get("items", [])
        if not items:
            return "暂无相似视频推荐（可能只有这一个已拆解视频）"
        lines = ["🎬 相似视频推荐："]
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. {it.get('title', '无标题')}（相似度 {it.get('score', 0)}）")
        return "\n".join(lines)
    except Exception as e:
        return f"查询相似失败：{str(e)[:100]}"


async def _handle_remember(db, user_id, content, raw_message="") -> str:
    """处理记住偏好意图。

    学 Mem0 conflict detection：
    - 语义相似（sim≥0.85）→ 合并去重：刷新旧记忆，不新增重复
    - 主题相关（sim≥0.55）且用户在纠正 → 显式更新（PUT 语义，覆盖旧记忆）
    - 否则新增
    """
    if not content:
        return "记住什么？比如：「记住我喜欢口播类视频」"
    try:
        from sqlalchemy import text as sa_text

        from app.services.memory_search import (
            bm25_score,
            find_pending_memory,
            find_similar_memory,
            reject_pending,
        )
        from app.services.memory_search import remember as remember_with_vec

        # 纠正信号：用户明确推翻/改写旧记忆（"其实""不是…是…""改成""换成""纠正""错了"）
        correction_hints = ("其实", "不是", "改成", "改为", "换成", "纠正", "错了", "不对", "更新为", "重新")
        is_correction = any(h in (raw_message or "") for h in correction_hints)

        # 用户在待确认期间直接纠正：旧 pending 作废（避免 pending 吞掉纠正）
        if is_correction and await find_pending_memory(db, user_id):
            await reject_pending(db, user_id)

        sims = await find_similar_memory(db, user_id, content, min_sim=0.50, limit=1)
        if sims:
            old = sims[0]
            # 合并判定：向量高度相似，或（主题相关 + 关键词强命中）→ 同一主题
            kw_hit = bm25_score(content, old["content"]) > 0.4
            same_topic = old["sim"] >= 0.75 or (old["sim"] >= 0.55 and kw_hit)
            if same_topic:
                if is_correction:
                    # 用户在纠正：直接覆盖（PUT 语义），旧观点让位
                    await db.execute(sa_text(
                        "UPDATE user_memory SET content=:c, memory_type='preference', "
                        "importance=CASE WHEN importance<10 THEN importance+1 ELSE 10 END, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=:mid"
                    ), {"c": content, "mid": old["id"]})
                    # 同步更新向量
                    try:
                        from app.services.embedding import embed_texts, upsert_one
                        vecs = await embed_texts([content])
                        await upsert_one(db, "user_memory", old["id"], content, vecs[0])
                    except Exception:
                        pass
                    return f"好的，我更新了记忆（原来的想法作废）：{content}"
                # 无纠正信号但主题冲突：不静默合并，挂起待确认（AI 主动澄清）
                from app.services.memory_search import remember_pending
                await remember_pending(db, user_id, content, supersedes_id=old["id"])
                await db.commit()
                return (
                    f"咦，我记着你之前说的是「{old['content'][:40]}」，"
                    "这次你说的「" + content[:40] + "」好像不太一样。\n"
                    "以哪个为准？回「改」我就更新；如果是两条都要记，回「两个都要」。"
                )
            if old["sim"] >= 0.55 and is_correction:
                # 纠正：覆盖旧记忆内容（PUT 语义），旧观点让位于新观点
                await db.execute(sa_text(
                    "UPDATE user_memory SET content=:c, memory_type='preference', "
                    "importance=CASE WHEN importance<10 THEN importance+1 ELSE 10 END, "
                    "updated_at=CURRENT_TIMESTAMP WHERE id=:mid"
                ), {"c": content, "mid": old["id"]})
                # 同步更新向量
                try:
                    from app.services.embedding import embed_texts, upsert_one
                    vecs = await embed_texts([content])
                    await upsert_one(db, "user_memory", old["id"], content, vecs[0])
                except Exception:
                    pass
                return f"好的，我更新了记忆（原来的想法作废）：{content}"
        # 新增（同步向量化）
        await remember_with_vec(db, user_id, content, "preference", 7)
        return f"好的，我记住了：{content}"
    except Exception as e:
        return f"记忆失败：{str(e)[:100]}"


async def _handle_recall(db, user_id) -> str:
    """处理查记忆意图。用混合检索召回。"""
    try:
        from app.services.memory_search import hybrid_search

        rows = await hybrid_search(db, query="", user_id=user_id, top_k=10)
        # query 为空时退化为 importance 排序
        if not rows:
            rows = await hybrid_search(db, query="用户偏好 习惯 关注", user_id=user_id, top_k=10)

        # 查用户最近拆的视频，做用户画像
        from sqlalchemy import text as sa_text
        stats_row = (await db.execute(sa_text(
            "SELECT count(*) FROM breakdown_jobs bj "
            "JOIN chat_sessions cs ON bj.id = cs.last_job_id "
            "WHERE cs.user_id=:uid AND bj.status='done'"
        ), {"uid": user_id})).fetchone()
        done_count = stats_row[0] if stats_row else 0

        if not rows and done_count == 0:
            return "我还没记住什么，你可以说「记住我喜欢口播类」告诉我。"

        lines = ["🧠 我对你的了解："]
        if done_count > 0:
            lines.append(f"• 你已经拆了 {done_count} 个视频")
        for r in rows:
            lines.append(f"• {r['content']}")

        # 简单画像
        if done_count >= 5:
            lines.append("\n💡 我猜你是做短视频的，对吧？")
        elif done_count >= 1:
            lines.append("\n💡 看来你对短视频拆解感兴趣？")

        return "\n".join(lines)
    except Exception as e:
        return f"查询记忆失败：{str(e)[:100]}"


async def _handle_feedback(db, user_id, content) -> str:
    """处理用户反馈意图。"""
    if not content:
        return "哪里不满意？告诉我具体哪里不对，我下次改进。"
    try:
        from app.services.memory_search import remember as remember_with_vec
        await remember_with_vec(db, user_id, f"用户反馈：{content}", "feedback", 8)
        return f"收到！我记住了：{content}\n下次我会注意的。"
    except Exception as e:
        return f"记录失败：{str(e)[:100]}"


async def _handle_find_content(db, query: str, memories: str = "", user_id: str = "") -> tuple[str, dict]:
    """素材库语义问答：'有没有讲XX的视频' → 整片向量推荐 + 分块素材点召回。

    路 1 整片：``embedding.search(script_script)``（既有行为，保留为「整片拆解」）；
    路 2 素材点：``bidx.search_chunks`` 混合检索 hook/reusable_element/completion_driver/segment。
    graph memory 增强：query 命中用户实体（城市/类型/平台）时，推荐更贴近偏好。
    返回 (回复文本, {citations: 引用来源列表})——OpenWebUI RAG 引用溯源。
    两路检索与实体上下文各自 try/warning 静默降级，全部落空才返回空态文案。
    """
    from sqlalchemy import text as sa_text

    # 路 1：整片脚本向量命中（失败降级为空列表，不报错）
    whole_cards: list[dict] = []
    try:
        from app.services.embedding import search as vec_search
        hits = await vec_search(db, query, target_table="script_script", top_k=FIND_WHOLE_TOP_K)
    except Exception as e:  # noqa: BLE001
        logger.warning("find_content 整片向量检索失败（静默降级为空）：%s", e)
        hits = []
    for h in hits:
        row = (await db.execute(sa_text(
            "SELECT id, title, platform, video_id, core_idea FROM script_script WHERE id=:sid"
        ), {"sid": h["target_id"]})).fetchone()
        if not row:
            continue
        s_id, title, platform, vid, idea = row
        url = ""
        if vid:
            vrow = (await db.execute(sa_text(
                "SELECT url FROM videos WHERE id=:vid"
            ), {"vid": vid})).fetchone()
            if vrow and vrow[0]:
                url = vrow[0]
        whole_cards.append({
            "script_id": s_id,
            "title": title or "未命名视频",
            "platform": platform or "",
            "url": url,
            "video_id": vid,
            "idea": (idea or "")[:40],
            "score": h.get("score"),
        })

    # 路 2：分块级混合检索（钩子 / 积木 / 完播驱动 / 段落；失败降级为空列表）
    chunk_cards: list[dict] = []
    try:
        from app.services import breakdown_index as bidx
        res = await bidx.search_chunks(db, query, kinds=list(FIND_CHUNK_KINDS), top_k=FIND_CHUNK_TOP_K)
        chunk_cards = res.get("items", [])
    except Exception as e:  # noqa: BLE001
        logger.warning("find_content 分块混合检索失败（静默降级为空）：%s", e)

    if not whole_cards and not chunk_cards:
        return "我这边素材库里还没拆过相关的内容。你可以发个视频链接，我拆完就进库了。", {}

    # graph memory：query 命中用户实体 → 个性化提示（失败静默跳过）
    entity_hint = ""
    if user_id:
        try:
            from app.services.graph_memory import entity_context
            ctx = await entity_context(db, user_id, query)
            if ctx:
                entity_hint = f"（顺着你对{ctx}的关注找的）"
        except Exception as e:  # noqa: BLE001
            logger.warning("find_content 实体上下文失败（静默跳过）：%s", e)

    reply_text, citations = _assemble_find_content_reply(
        query, whole_cards, chunk_cards, entity_hint
    )
    return reply_text, {"citations": citations}


async def _handle_chat(
    content: str,
    memories: str = "",
    summary: str = "",
    refs: str = "",
) -> str:
    """闲聊，用本地 qwen3.5 生成，免费又快。带相关记忆更懂用户。

    注入顺序保持既有约定：用户偏好记忆 → 会话回顾 → 历史拆解参考（素材为辅）。
    """
    import httpx
    try:
        # 调本地 Ollama
        async with httpx.AsyncClient() as client:
            ctx = ""
            if memories:
                ctx = f"\n我对用户的了解：{memories}"
            if summary:
                ctx += f"\n最近对话回顾：{summary}"
            if refs:
                ctx += f"\n可参考的历史拆解素材（仅作素材背景，不代表用户偏好）：\n{refs}"
            resp = await client.post(
                "http://127.0.0.1:11434/api/generate",
                json={
                    "model": "qwen3.5:latest",
                    "prompt": f"你是帧间 AI 助手，一个亲切的短视频拆解伙伴。"
                              f"用户说：「{content}」。{ctx}"
                              f"\n用轻松友好的语气回复，一两句话，自然贴合用户习惯，顺便提一句你能帮他拆解视频。",
                    "stream": False,
                    "think": False,
                    "options": {"temperature": 0.7, "max_tokens": 100},
                },
                timeout=30,
            )
            data = resp.json()
            return data.get("response", "").strip()
    except Exception:
        # 兜底：本地模型没跑就用写死的
        if any(w in content for w in ["你好", "hi", "hello"]):
            return "你好呀！我是帧间 AI 助手 🤖\n有什么我能帮你的？发个视频链接试试。"
        return "嗯，我在听。或者直接发个视频链接，我帮你拆解分析。"


async def _handle_followup(
    db, session_id, user_id, content, memories: str = "", refs: str = ""
) -> str:
    """处理用户对 AI 追问的回答。带记忆上下文（备用）+ 历史拆解素材参考。"""
    from sqlalchemy import text as sa_text

    # 把用户的回答存到 session 的 preferences 里
    try:
        await db.execute(sa_text(
            "UPDATE chat_sessions SET preferences=:p, updated_at=CURRENT_TIMESTAMP WHERE id=:sid"
        ), {"p": content, "sid": session_id})
    except Exception:
        pass

    reply = (
        f"好的，我记住了：你想重点分析「{content}」\n"
        f"拆解完成后我会在报告里特别标注这部分。\n"
        f"\n"
        f"现在拆解应该快好了，稍后问我「拆完了吗」就能看结果。"
    )
    # 拆解素材为辅：追加到回复尾部，供模型下一轮与用户参考，不抢占主回复
    if refs:
        reply += "\n\n" + refs
    return reply


async def _handle_help() -> str:
    """处理帮助意图。"""
    return (
        "我是帧间 AI 短视频拆解助手 🤖\n"
        "\n"
        "你可以：\n"
        "1. 发视频链接，我帮你拆解分析\n"
        "2. 问我「拆完了吗」，查进度\n"
        "3. 问我「还有类似的吗」，找相似视频\n"
        "4. 说「记住我喜欢口播类」，我记住你的偏好\n"
        "\n"
        "试试发个抖音/B站链接？"
    )



@router.post("/api/chat")
async def chat(
    req: ChatRequest,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """自然语言对话入口。各个平台都接这里。"""
    message = req.message.strip()
    if not message:
        return {"reply": "你想说什么？发个视频链接，或者问我拆解结果。"}

    # 带有效 token 时强制以 token 身份为准（防跨用户写入），匿名保持兼容
    me = await _require_user(db, authorization)
    user_id = me["id"] if me else req.user_id
    platform = req.platform

    # 0. 记忆待确认分支：AI 上次发现记忆冲突，主动等用户裁决（AI 主动澄清）
    from app.services.memory_search import confirm_pending, find_pending_memory, reject_pending
    pending = await find_pending_memory(db, user_id)
    if pending:
        confirm_words = ("改", "确认", "为准", "就按", "更新", "作废", "覆盖", "对的", "是的", "对，")
        reject_words = ("两个都要", "都记", "保留", "没改", "没有改", "不用改", "只是补充", "别删", "不用")
        if any(w in message for w in confirm_words):
            done = await confirm_pending(db, user_id)
            if done:
                extra = f"原来的「{done['superseded_content'][:30]}」作废。" if done.get("superseded_content") else ""
                return {"reply": f"明白了，按新的来：{done['content']}。{extra}"}
        elif any(w in message for w in reject_words):
            done = await reject_pending(db, user_id)
            if done:
                return {"reply": f"好，两条都保留：{done['content']} 也记下了。"}
        # 用户回复无关内容：继续正常对话，pending 仍保留

    # 1. 先做意图识别（纯 LLM，不占 db）
    intent_data = await _llm_intent(message)
    intent = intent_data.get("intent", "help")
    url = intent_data.get("url", "")
    video_id = intent_data.get("video_id", "")

    logger.info("chat: intent=%s, url=%s, video_id=%s", intent, url, video_id)

    # 2. 再开 db 处理上下文和操作
    from sqlalchemy import text as sa_text

    # 兜底：如果 session 状态坏了，先 rollback
    try:
        await db.rollback()
    except Exception:
        pass

    # 找 session：优先用请求指定的历史会话（继续对话），否则最新会话
    sess_row = None
    if req.session_id:
        sess_row = (await db.execute(sa_text(
            "SELECT id, last_video_id, last_job_id, summary, summarized_cnt FROM chat_sessions "
            "WHERE id=:sid AND user_id=:uid"
        ), {"sid": req.session_id, "uid": user_id})).fetchone()
    if not sess_row:
        sess_row = (await db.execute(sa_text(
            "SELECT id, last_video_id, last_job_id, summary, summarized_cnt FROM chat_sessions "
            "WHERE user_id=:uid ORDER BY updated_at DESC LIMIT 1"
        ), {"uid": user_id})).fetchone()
    if sess_row:
        session_id, last_video, last_job = sess_row[:3]
        sess_summary = sess_row[3] if sess_row else ""
        # 如果意图是 get_result/similar，但没提取到 video_id，用上下文的
        if not video_id:
            video_id = last_job or last_video
    else:
        session_id = __import__("uuid").uuid4().hex
        await db.execute(sa_text(
            "INSERT INTO chat_sessions (id, user_id, platform) VALUES (:sid, :uid, :p)"
        ), {"sid": session_id, "uid": user_id, "p": platform})
        last_video, last_job = None, None
        sess_summary = ""

    # 存用户消息
    msg_id = __import__("uuid").uuid4().hex
    await db.execute(sa_text(
        "INSERT INTO chat_messages (id, session_id, role, content) VALUES (:mid, :sid, 'user', :content)"
    ), {"mid": msg_id, "sid": session_id, "content": message})

    # 会话标题：首条消息自动起标题（异步，不阻塞回复；已有标题跳过）
    try:
        from app.services.session_title import maybe_title
        __import__("asyncio").create_task(maybe_title(session_id, message))
    except Exception:
        pass

    # 2. 根据意图调用对应 handler
    # 对话类意图（chat/followup）：记忆为主 + 历史拆解分块为辅，双路召回注入上下文
    memories = ""
    refs_text = ""
    if intent in ("chat", "followup"):
        memories, chat_chunks = await _recall_chat_context(db, message, user_id)
        refs_text = format_breakdown_refs(chat_chunks)
    # 素材查询词强制走素材库问答（RAG 引用溯源）：意图识别给 similar/chat 也纠正过来
    if any(w in message for w in ["有没有", "帮我找", "找找"]) or \
       ("推荐" in message and "视频" in message) or \
       (("讲" in message or "话题" in message) and "视频" in message):
        intent = "find_content"

    handlers = {
        "breakdown": lambda: _handle_breakdown(db, url, session_id, message),
        "get_result": lambda: _handle_get_result(db, video_id),
        "similar": lambda: _handle_similar(db, video_id),
        "remember": lambda: _handle_remember(db, user_id, intent_data.get("content", ""), message),
        "recall": lambda: _handle_recall(db, user_id),
        "feedback": lambda: _handle_feedback(db, user_id, intent_data.get("content", "")),
        "chat": lambda: _handle_chat(intent_data.get("content", ""), memories, sess_summary, refs_text),
        "followup": lambda: _handle_followup(db, session_id, user_id, intent_data.get("content", ""), memories, refs_text),
        "find_content": lambda: _handle_find_content(db, message, memories, user_id),
        "help": _handle_help,
    }
    handler = handlers.get(intent, _handle_help)
    result = await handler()

    if isinstance(result, tuple):
        reply_text, extra = result
    else:
        reply_text, extra = result, {}

    # 3. 存 AI 回复到历史
    ai_msg_id = __import__("uuid").uuid4().hex
    await db.execute(sa_text(
        "INSERT INTO chat_messages (id, session_id, role, content, intent) VALUES (:mid, :sid, 'assistant', :content, :intent)"
    ), {"mid": ai_msg_id, "sid": session_id, "content": reply_text, "intent": intent})

    # 3.5 自动记忆：从用户消息中提取视频类型偏好
    try:
        types = ["口播", "剧情", "vlog", "测评", "教程", "带货", "美食", "旅行", "知识", "情感"]
        found = [t for t in types if t in message]
        if found and intent != "remember":
            # 检查是否已经记住过
            already = (await db.execute(sa_text(
                "SELECT id FROM user_memory WHERE user_id=:uid AND content LIKE :c"
            ), {"uid": user_id, "c": f"%{found[0]}%"})).fetchone()
            if not already:
                from app.services.memory_search import remember as remember_with_vec
                await remember_with_vec(db, user_id, f"关注{found[0]}类视频", "preference", 5)
                logger.info("自动记忆：用户关注 %s 类视频", found[0])
    except Exception as e:
        logger.warning("自动记忆失败（不影响主流程）：%s", e)

    # 4. 更新 session 时间
    await db.execute(sa_text(
        "UPDATE chat_sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=:sid"
    ), {"sid": session_id})

    # 上下文压缩：长会话满足条件则后台异步总结（不阻塞响应）
    try:
        from app.services.context_compact import need_summarize, schedule_summarize
        if await need_summarize(db, session_id):
            schedule_summarize(session_id, user_id, db)
    except Exception:
        pass
    # 记忆自动演化：对话类意图每轮判断有无值得沉淀的偏好/事实（本地 qwen，免费）
    if intent in ("chat", "followup", "find_content"):
        try:
            from app.services.memory_evolve import schedule_evolve
            schedule_evolve(user_id, message, reply_text)
        except Exception:
            pass

    await db.commit()

    # 4.5 记忆结晶（Auto-Dream）：异步后台跑，24 小时一次，不阻塞响应
    try:
        import asyncio

        from app.services.memory_dream import run_dream_background
        asyncio.create_task(run_dream_background())
        logger.info("已触发记忆结晶后台任务")
    except Exception as e:
        logger.warning("触发记忆结晶失败（不影响主流程）：%s", e)

    return {"reply": reply_text, **extra}


# ==============================================================
# 记忆管理（用户可见、可手动删除——OpenWebUI 式透明控制）
# ==============================================================



async def _handle_chat_stream(
    content: str, memories: str = "", summary: str = "", refs: str = ""
):
    """闲聊流式生成：本地 qwen3.5 逐 token 产出（免费，不出机）。

    注入顺序与 ``_handle_chat`` 保持对等：记忆 → 会话回顾 → 历史拆解参考。
    """
    import json as _json

    import httpx
    try:
        async with httpx.AsyncClient() as client:
            ctx = f"\n我对用户的了解：{memories}" if memories else ""
            if summary:
                ctx += f"\n最近对话回顾：{summary}"
            if refs:
                ctx += f"\n可参考的历史拆解素材（仅作素材背景，不代表用户偏好）：\n{refs}"
            prompt = (
                f"你是帧间 AI 助手，一个亲切的短视频拆解伙伴。"
                f"用户说：「{content}」。{ctx}"
                f"\n用轻松友好的语气回复，一两句话，自然贴合用户习惯，顺便提一句你能帮他拆解视频。"
            )
            async with client.stream(
                "POST",
                "http://127.0.0.1:11434/api/generate",
                json={
                    "model": "qwen3.5:latest",
                    "prompt": prompt,
                    "stream": True,
                    "think": False,
                    "options": {"temperature": 0.7, "max_tokens": 100},
                },
                timeout=60,
            ) as resp:
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        d = _json.loads(line)
                    except Exception:
                        continue
                    token = d.get("response", "")
                    if token:
                        yield token
    except Exception:
        # 兜底：本地模型没跑就用写死的
        if any(w in content for w in ["你好", "hi", "hello"]):
            yield "你好呀！我是帧间 AI 助手 🤖\n有什么我能帮你的？发个视频链接试试。"
        else:
            yield "嗯，我在听。或者直接发个视频链接，我帮你拆解分析。"


def _sse(payload: dict) -> str:
    """SSE 事件格式化。"""
    import json as _json
    return f"data: {_json.dumps(payload, ensure_ascii=False)}\n\n"

# ==============================================================
# 鉴权辅助：记忆/会话接口一律要求 Bearer token（隐私安全）
# ==============================================================
async def _require_user(db: AsyncSession, authorization: str = "") -> dict | None:
    """从 Authorization: Bearer <token> 解析登录用户；无效返回 None。"""
    from app.services.auth import resolve_token
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization[len("Bearer "):].strip()
    if not token:
        return None
    return await resolve_token(db, token)


@router.get("/api/chat/memories")
async def list_memories(
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """列出当前登录用户的全部记忆（按重要性倒序）。需 Bearer token。"""
    from sqlalchemy import text as sa_text
    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
        rows = (await db.execute(sa_text(
            "SELECT id, memory_type, content, importance, updated_at FROM user_memory "
            "WHERE user_id=:uid ORDER BY importance DESC, updated_at DESC"
        ), {"uid": me["id"]})).fetchall()
        # 实体图谱：记忆中心展示 AI 关注的关系网
        entities: list[dict] = []
        try:
            from app.services.graph_memory import get_user_entities
            entities = await get_user_entities(db, me["id"], top_n=30)
        except Exception:
            pass
        # 类型统计（记忆中心顶部分段）
        stats = {"preference": 0, "feedback": 0, "dream": 0, "total": len(rows)}
        for r in rows:
            stats[r[1]] = stats.get(r[1], 0) + 1
        return {
            "memories": [
                {
                    "id": r[0],
                    "type": r[1],
                    "content": r[2],
                    "importance": r[3],
                    "updated_at": str(r[4]) if r[4] else "",
                }
                for r in rows
            ],
            "entities": entities,
            "stats": stats,
        }
    except Exception as e:
        return {"memories": [], "entities": [], "stats": {"total": 0}, "error": str(e)[:100]}


@router.delete("/api/chat/memories/{mem_id}")
async def delete_memory(
    mem_id: str,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """删除一条记忆（连同向量），需 Bearer token 且只能删自己的。"""
    from sqlalchemy import text as sa_text
    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
    except Exception:
        pass
    # 记忆必须属于当前用户（403 不能被吞成 200）
    own = (await db.execute(sa_text(
        "SELECT id FROM user_memory WHERE id=:mid AND user_id=:uid"
    ), {"mid": mem_id, "uid": me["id"]})).fetchone()
    if not own:
        raise HTTPException(status_code=403, detail="记忆不存在或无权删除")
    try:
        # 删向量（lib_embedding target_table='user_memory'）
        await db.execute(sa_text(
            "DELETE FROM lib_embedding WHERE target_table='user_memory' AND target_id=:mid"
        ), {"mid": mem_id})
        # 删记忆
        await db.execute(sa_text(
            "DELETE FROM user_memory WHERE id=:mid AND user_id=:uid"
        ), {"mid": mem_id, "uid": me["id"]})
        await db.commit()
        return {"ok": True, "message": "已忘记"}
    except Exception as e:
        await db.rollback()
        return {"ok": False, "message": f"删除失败：{str(e)[:100]}"}


@router.post("/api/chat/memories")
async def create_memory(
    req: MemoryCreate,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """手动添加一条记忆（记忆中心"让 AI 记住"输入框）。需 Bearer token。"""
    from app.services.memory_search import remember

    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="记忆内容不能为空")
    try:
        await db.rollback()
    except Exception:
        pass
    try:
        mem_id = await remember(
            db,
            user_id=me["id"],
            content=content,
            memory_type=req.memory_type,
            importance=req.importance,
        )
        await db.commit()
        return {"ok": True, "memory_id": mem_id, "message": "记住了"}
    except Exception as e:
        await db.rollback()
        return {"ok": False, "message": f"写入失败：{str(e)[:100]}"}

# ==============================================================
# 会话历史管理（OpenWebUI 式：自动保存、可继续、按用户隔离）
# ==============================================================
@router.get("/api/chat/sessions")
async def list_sessions(
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """列出当前登录用户的会话。需 Bearer token。"""
    from sqlalchemy import text as sa_text
    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
        rows = (await db.execute(sa_text(
            "SELECT s.id, s.updated_at, s.title, "
            "(SELECT content FROM chat_messages m WHERE m.session_id=s.id "
            "  ORDER BY m.created_at DESC LIMIT 1) AS last_msg "
            "FROM chat_sessions s WHERE s.user_id=:uid "
            "ORDER BY s.updated_at DESC LIMIT 30"
        ), {"uid": me["id"]})).fetchall()
        return {"sessions": [
            {
                "id": r[0],
                "updated_at": str(r[1]) if r[1] else "",
                # AI 原生标题优先，未生成时回退最后一条消息原文
                "title": (r[2] or "")[:40],
                "last_message": (r[3] or "")[:60],
            }
            for r in rows
        ]}
    except Exception as e:
        return {"sessions": [], "error": str(e)[:100]}


@router.get("/api/chat/history")
async def session_history(
    session_id: str,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """返回当前登录用户某个会话的全部消息。需 Bearer token。"""
    from sqlalchemy import text as sa_text
    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
    except Exception:
        pass
    # 会话必须属于当前用户（校验在 try 外，403 不能被吞成 200）
    own = (await db.execute(sa_text(
        "SELECT id FROM chat_sessions WHERE id=:sid AND user_id=:uid"
    ), {"sid": session_id, "uid": me["id"]})).fetchone()
    if not own:
        raise HTTPException(status_code=403, detail="会话不存在或无权访问")
    try:
        rows = (await db.execute(sa_text(
            "SELECT role, content, created_at FROM chat_messages "
            "WHERE session_id=:sid ORDER BY created_at ASC LIMIT 200"
        ), {"sid": session_id})).fetchall()
        return {"messages": [
            {
                "role": "user" if r[0] == "user" else "ai",
                "text": r[1],
                "time": str(r[2]) if r[2] else "",
            }
            for r in rows
        ]}
    except Exception as e:
        return {"messages": [], "error": str(e)[:100]}


@router.delete("/api/chat/sessions/{session_id}")
async def delete_session(
    session_id: str,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """删除一个会话（连同其消息），需 Bearer token 且只能删自己的。"""
    from sqlalchemy import text as sa_text
    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
    except Exception:
        pass
    # 会话必须属于当前用户（403 不能被吞成 200）
    own = (await db.execute(sa_text(
        "SELECT id FROM chat_sessions WHERE id=:sid AND user_id=:uid"
    ), {"sid": session_id, "uid": me["id"]})).fetchone()
    if not own:
        raise HTTPException(status_code=403, detail="会话不存在或无权删除")
    try:
        await db.execute(sa_text(
            "DELETE FROM chat_messages WHERE session_id=:sid"
        ), {"sid": session_id})
        await db.execute(sa_text(
            "DELETE FROM chat_sessions WHERE id=:sid AND user_id=:uid"
        ), {"sid": session_id, "uid": me["id"]})
        await db.commit()
        return {"ok": True, "message": "已删除"}
    except Exception as e:
        await db.rollback()
        return {"ok": False, "message": str(e)[:100]}




@router.post("/api/chat/fork")
async def fork_session(
    req: ForkRequest,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """会话分叉（OpenWebUI fork）：复制某会话前 N 条消息到新会话，开新分支。

    用于：对某条 AI 回复不满意，从它之后换个方向继续，原会话保留。
    返回 {session_id, messages}。
    """
    import datetime as _dt
    import uuid

    from sqlalchemy import text as sa_text

    me = await _require_user(db, authorization)
    if not me:
        raise HTTPException(status_code=401, detail="需要登录")
    try:
        await db.rollback()
    except Exception:
        pass
    # 源会话必须属于当前用户
    own = (await db.execute(sa_text(
        "SELECT id FROM chat_sessions WHERE id=:sid AND user_id=:uid"
    ), {"sid": req.session_id, "uid": me["id"]})).fetchone()
    if not own:
        raise HTTPException(status_code=403, detail="会话不存在或无权分叉")

    rows = (await db.execute(sa_text(
        "SELECT role, content, created_at FROM chat_messages "
        "WHERE session_id=:sid ORDER BY created_at ASC"
    ), {"sid": req.session_id})).fetchall()
    if not rows:
        return {"session_id": None, "messages": [], "message": "源会话没有消息"}

    # 截取到 up_to_index（含）；-1 复制全部
    idx = req.up_to_index
    if idx < 0 or idx >= len(rows):
        idx = len(rows) - 1
    subset = rows[: idx + 1]

    new_sid = uuid.uuid4().hex
    await db.execute(sa_text(
        "INSERT INTO chat_sessions (id, user_id, platform) "
        "VALUES (:sid, :uid, 'web')"
    ), {"sid": new_sid, "uid": me["id"]})
    # 复制消息，时间戳递增保证顺序
    base = _dt.datetime.now() - _dt.timedelta(seconds=len(subset))
    for i, r in enumerate(subset):
        ts = base + _dt.timedelta(seconds=i + 1)
        await db.execute(sa_text(
            "INSERT INTO chat_messages (id, session_id, role, content, created_at) "
            "VALUES (:mid, :sid, :role, :content, :ts)"
        ), {
            "mid": uuid.uuid4().hex,
            "sid": new_sid,
            "role": r[0],
            "content": r[1],
            "ts": ts.strftime("%Y-%m-%d %H:%M:%S"),
        })
    await db.commit()
    return {
        "session_id": new_sid,
        "messages": [
            {"role": "user" if r[0] == "user" else "ai", "text": r[1]}
            for r in subset
        ],
        "message": f"已从第 {idx + 1} 条消息后分叉出新的对话",
    }



@router.post("/api/chat/stream")
async def chat_stream(
    req: ChatRequest,
    db: AsyncSession = Depends(get_session),
    authorization: str = Header(default=""),
):
    """流式对话入口（SSE 打字机）。事件：status → delta* → done。

    意图识别阶段发 status；闲聊类意图（chat）逐 token 流式生成；
    其他意图（拆解/查结果/记忆等）整段返回。前端逐字渲染。
    """
    import uuid as _uuid

    from sqlalchemy import text as sa_text

    async def gen():
        message = req.message.strip()
        if not message:
            yield _sse({"type": "done", "text": "你想说什么？发个视频链接，或者问我拆解结果。"})
            return

        # 鉴权：带有效 token 以 token 身份为准
        me = await _require_user(db, authorization)
        user_id = me["id"] if me else req.user_id
        platform = req.platform

        # 0. 记忆待确认分支
        from app.services.memory_search import confirm_pending, find_pending_memory, reject_pending
        pending = await find_pending_memory(db, user_id)
        if pending:
            confirm_words = ("改", "确认", "为准", "就按", "更新", "作废", "覆盖", "对的", "是的", "对，")
            reject_words = ("两个都要", "都记", "保留", "没改", "没有改", "不用改", "只是补充", "别删", "不用")
            reply = ""
            if any(w in message for w in confirm_words):
                done = await confirm_pending(db, user_id)
                if done:
                    extra = f"原来的「{done['superseded_content'][:30]}」作废。" if done.get("superseded_content") else ""
                    reply = f"明白了，按新的来：{done['content']}。{extra}"
            elif any(w in message for w in reject_words):
                done = await reject_pending(db, user_id)
                if done:
                    reply = f"好，两条都保留：{done['content']} 也记下了。"
            if reply:
                yield _sse({"type": "delta", "text": reply})
                yield _sse({"type": "done", "text": reply})
                return

        # 1. 意图识别
        yield _sse({"type": "status", "text": "正在理解你的意思…"})
        intent_data = await _llm_intent(message)
        intent = intent_data.get("intent", "help")
        url = intent_data.get("url", "")
        video_id = intent_data.get("video_id", "")

        # 2. session 上下文
        try:
            await db.rollback()
        except Exception:
            pass
        sess_row = None
        if req.session_id:
            sess_row = (await db.execute(sa_text(
                "SELECT id, last_video_id, last_job_id, summary, summarized_cnt FROM chat_sessions "
                "WHERE id=:sid AND user_id=:uid"
            ), {"sid": req.session_id, "uid": user_id})).fetchone()
        if not sess_row:
            sess_row = (await db.execute(sa_text(
                "SELECT id, last_video_id, last_job_id, summary, summarized_cnt FROM chat_sessions "
                "WHERE user_id=:uid ORDER BY updated_at DESC LIMIT 1"
            ), {"uid": user_id})).fetchone()
        if sess_row:
            session_id, last_video, last_job = sess_row[:3]
            sess_summary = sess_row[3] if sess_row else ""
            if not video_id:
                video_id = last_job or last_video
        else:
            session_id = _uuid.uuid4().hex
            await db.execute(sa_text(
                "INSERT INTO chat_sessions (id, user_id, platform) VALUES (:sid, :uid, :p)"
            ), {"sid": session_id, "uid": user_id, "p": platform})
            last_video, last_job = None, None
            sess_summary = ""

        # 存用户消息
        await db.execute(sa_text(
            "INSERT INTO chat_messages (id, session_id, role, content) VALUES (:mid, :sid, 'user', :content)"
        ), {"mid": _uuid.uuid4().hex, "sid": session_id, "content": message})

        # 记忆注入（主）+ 历史拆解参考（辅）+ 素材问答意图判定
        memories = ""
        refs_text = ""
        if intent in ("chat", "followup"):
            memories, chat_chunks = await _recall_chat_context(db, message, user_id)
            refs_text = format_breakdown_refs(chat_chunks)
        # 素材查询词强制走素材库问答（RAG 引用溯源）
        if any(w in message for w in ["有没有", "帮我找", "找找"]) or \
           ("推荐" in message and "视频" in message) or \
           (("讲" in message or "话题" in message) and "视频" in message):
            intent = "find_content"

        handlers = {
            "breakdown": lambda: _handle_breakdown(db, url, session_id, message),
            "get_result": lambda: _handle_get_result(db, video_id),
            "similar": lambda: _handle_similar(db, video_id),
            "remember": lambda: _handle_remember(db, user_id, intent_data.get("content", ""), message),
            "recall": lambda: _handle_recall(db, user_id),
            "feedback": lambda: _handle_feedback(db, user_id, intent_data.get("content", "")),
            "chat": lambda: _handle_chat(intent_data.get("content", ""), memories, sess_summary, refs_text),
            "followup": lambda: _handle_followup(db, session_id, user_id, intent_data.get("content", ""), memories, refs_text),
            "find_content": lambda: _handle_find_content(db, message, memories, user_id),
            "help": _handle_help,
        }

        # 3. 生成回复（闲聊流式，其余整段）
        reply_text = ""
        _extra: dict = {}
        if intent == "chat":
            parts: list[str] = []
            async for tok in _handle_chat_stream(
                intent_data.get("content", ""), memories, sess_summary, refs_text
            ):
                parts.append(tok)
                yield _sse({"type": "delta", "text": tok})
            reply_text = "".join(parts) or _handle_help()
        else:
            result = await handlers.get(intent, _handle_help)()
            if isinstance(result, tuple):
                reply_text, _extra = result
            else:
                reply_text, _extra = result, {}
            if reply_text:
                yield _sse({"type": "delta", "text": reply_text})

        # 4. 存 AI 回复
        if reply_text:
            await db.execute(sa_text(
                "INSERT INTO chat_messages (id, session_id, role, content, intent) "
                "VALUES (:mid, :sid, 'assistant', :content, :intent)"
            ), {"mid": _uuid.uuid4().hex, "sid": session_id, "content": reply_text, "intent": intent})
            # 会话更新时间
            await db.execute(sa_text(
                "UPDATE chat_sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=:sid"
            ), {"sid": session_id})
        # 上下文压缩：满足条件则后台异步总结长会话（不阻塞响应）
        try:
            from app.services.context_compact import need_summarize, schedule_summarize
            if await need_summarize(db, session_id):
                schedule_summarize(session_id, user_id, db)
        except Exception:
            pass
        # 记忆自动演化：对话类意图每轮判断有无值得沉淀的偏好/事实（本地 qwen，免费）
        if intent in ("chat", "followup", "find_content"):
            try:
                from app.services.memory_evolve import schedule_evolve
                schedule_evolve(user_id, message, reply_text)
            except Exception:
                pass
        await db.commit()
        yield _sse({"type": "done", "text": reply_text, "citations": _extra.get("citations", [])})

    return StreamingResponse(gen(), media_type="text/event-stream")

# 延迟导入避免循环依赖
from app.routers.videos import VideoCreate  # noqa: E402
