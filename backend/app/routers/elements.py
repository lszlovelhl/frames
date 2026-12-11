"""元素质控路由：分层积木库元素的采纳 / 驳回 / 纠错 + AI 组合/变异。

第 7 章清空已 DROP 旧表 ``elements`` / ``element_versions``，元素来源改为三层
分库第三层积木库（lib_*）与 AI 组合产物表（lib_mix_draft）。本路由不再直接触达
ORM，全部读写委托给统一读写层 ``app.services.element_library``：

- 元素 id：``"{table}:{uuid}"`` 复合格式（兼容裸露 uuid）；
- 质控四态：draft / accepted / adjusted / rejected，落在各表 review_status 列；
- AI 组合/变异产物：落 ``lib_mix_draft``（draft 待质控）。
"""

import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import chat
from app.db import get_session
from app.services import billing, biz_type, element_library, viral_elements
from app.services import embedding as emb_service

router = APIRouter()


class ElementReviewBody(BaseModel):
    action: Literal["accept", "reject", "adjust"]
    # adjust 时携带修正字段（只更新非空项）
    patch: dict | None = None
    note: str | None = None


@router.patch("/api/elements/{element_id}/review")
async def review_element(
    element_id: str, body: ElementReviewBody, db: AsyncSession = Depends(get_session)
):
    """元素质控四态流转：accept / reject / adjust（走三层分库读写层）。"""
    try:
        return await element_library.review_element(
            db, element_id, body.action, body.patch
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/elements")
async def list_elements(
    status: str | None = None,
    category: str | None = None,
    q: str | None = None,
    analysis_id: str | None = None,
    limit: int = 300,
    db: AsyncSession = Depends(get_session),
):
    """跨积木库元素聚合检索：按状态/分类/关键词/来源拆解过滤，未处理元素优先。

    analysis_id 传入 BreakdownJob.id（等价旧的 analysis_id），命中该次拆解来源
    视频的元素；组件内已按来源视频回填 analysis_id 字段。
    """
    data = await element_library.list_elements(
        db, status=status, category=category, q=q, limit=limit
    )
    if analysis_id:
        try:
            jid = UUID(analysis_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="analysis_id 非法") from exc
        items = [it for it in data["items"] if it.get("analysis_id") == str(jid)]
        counts: dict[str, int] = {}
        for it in items:
            st = it.get("status") or "draft"
            counts[st] = counts.get(st, 0) + 1
        return {"total": len(items), "status_counts": counts, "items": items}
    return data


@router.get("/api/elements/topics/structure")
async def topics_structure(limit: int = 300, db: AsyncSession = Depends(get_session)):
    """选题结构体检：按商业五分型给选题库打标，返回分布与缺项。

    分型是纯规则推导（不调模型、不改表），口径见 ``services/biz_type``：
    流量型 / 变现型 / 人设型 / 认知型 / 案例型。
    """
    rows = (
        await db.execute(
            text(
                "SELECT id, name, angle, mechanism, audience, pain_point, value_type "
                "FROM lib_topic ORDER BY created_at DESC LIMIT :lim"
            ),
            {"lim": max(1, min(limit, 1000))},
        )
    ).fetchall()

    items = []
    types: list[str] = []
    for row in rows:
        m = dict(row._mapping)
        res = biz_type.classify_row(m)
        types.append(res["biz_type"])
        items.append(
            {
                "id": str(m["id"]),
                "name": m.get("name") or "",
                "value_type": m.get("value_type") or "",
                "biz_type": res["biz_type"],
                "secondary": res["secondary"],
                "confidence": res["confidence"],
                "needs_review": res["needs_review"],
                "reason": res["reason"],
            }
        )

    dist = biz_type.distribution(types)
    total = len(types) or 1
    # 结构健康度：五型不能一支独大，也不能缺型。占比 <5% 视为缺位。
    gaps = [t for t, c in dist.items() if c / total < 0.05]
    dominant = max(dist.items(), key=lambda kv: kv[1])[0] if types else None
    return {
        "total": len(types),
        "distribution": dist,
        "dominant": dominant,
        "gaps": gaps,
        "needs_review": sum(1 for it in items if it["needs_review"]),
        "items": items,
    }


@router.get("/api/elements/copy/tags")
async def copy_tags(limit: int = 500, db: AsyncSession = Depends(get_session)):
    """话术爆款元素体检：给话术库（copywriting + quote）与钩子打标签，返回覆盖率与缺项。

    纯规则标注（不调模型、不改表），口径见 ``services.viral_elements``。
    """
    lim = max(1, min(limit, 2000))
    copy_rows = (
        await db.execute(
            text(
                "SELECT id, name, sentence_pattern, example_text, mechanism, copy_type, rhetoric "
                "FROM lib_copywriting ORDER BY created_at DESC LIMIT :lim"
            ),
            {"lim": lim},
        )
    ).fetchall()
    quote_rows = (
        await db.execute(
            text(
                "SELECT id, text, structure, rewrite_template, mechanism "
                "FROM lib_quote ORDER BY created_at DESC LIMIT :lim"
            ),
            {"lim": lim},
        )
    ).fetchall()
    hook_rows = (
        await db.execute(
            text(
                "SELECT id, name, position, sentence_pattern, expected_effect, mechanism "
                "FROM lib_hook ORDER BY created_at DESC LIMIT :lim"
            ),
            {"lim": lim},
        )
    ).fetchall()

    copies = [dict(r._mapping) for r in copy_rows]
    quotes = [dict(r._mapping) for r in quote_rows]
    hooks = [dict(r._mapping) for r in hook_rows]

    summary = viral_elements.summarize([*copies, *quotes])
    summary["sources"] = {"copywriting": len(copies), "quote": len(quotes), "hook": len(hooks)}
    summary["hooks"] = viral_elements.hook_check(hooks)
    summary["items"] = [
        {"id": str(m["id"]), "name": m.get("name") or m.get("text") or "", **viral_elements.tag_row(m)}
        for m in copies[:30]
    ]
    return summary


class ElementMixBody(BaseModel):
    mode: Literal["mix", "vary"]
    # mix: 2~6 个元素杂交出 2 个融合元素；vary: 1 个母版元素变异出 3 个方向变体
    element_ids: list[str]
    instruction: str | None = None


def _el_card(e: dict) -> str:
    return (
        f"- [{e['category']}] {e['name']}\n"
        f"  作用：{e['description'] or '—'}\n"
        f"  公式/做法：{e['formula'] or '—'}"
    )


@router.post("/api/elements/mix")
async def mix_elements(
    body: ElementMixBody, db: AsyncSession = Depends(get_session)
):
    """元素变异 / 组合：调 pro 模型产出可直接入库的新元素（lib_mix_draft，待质控）。"""
    if body.mode == "mix":
        if len(body.element_ids) < 2:
            raise HTTPException(status_code=400, detail="组合至少选择 2 个元素")
    else:
        if len(body.element_ids) != 1:
            raise HTTPException(status_code=400, detail="变异请选择 1 个母版元素")

    els = await element_library.load_elements(db, body.element_ids)
    if not els:
        raise HTTPException(status_code=404, detail="源元素不存在")
    missing = [x for x in body.element_ids if x not in {e["id"] for e in els}]
    if missing:
        # 复合 id / 裸露 uuid 均可能命中，按 uid 再兜一次
        ids = {e["id"] for e in els}
        uids = {e["id"].split(":", 1)[-1] for e in els}
        unresolved = [x for x in missing if x not in ids and x.split(":", 1)[-1] not in uids]
        if unresolved:
            raise HTTPException(
                status_code=404, detail=f"部分源元素不存在：{', '.join(unresolved)}"
            )

    acc, points = await billing.precheck(db, "chat")

    src_text = "\n".join(_el_card(e) for e in els)
    user_parts = [f"源元素：\n{src_text}"]
    if body.instruction and body.instruction.strip():
        user_parts.append(f"额外要求：{body.instruction.strip()}")

    if body.mode == "mix":
        sys = (
            "你是爆款拆解系统的资深编导组合器。将以下多个爆款元素杂交，"
            "产出 2 个新的融合元素：提取不同源元素的钩子/结构/情绪/场景优势融合，"
            "拒绝简单并列拼接，每个融合元素需对编导可直接套用。"
        )
        user_parts.append("请输出 2 个融合元素。")
    else:
        sys = (
            "你是爆款拆解系统的资深编导变异器。以母版元素为基准做创意变异，"
            "产出 3 个差异化变体：分别更换对象/场景/钩子话术/情绪节奏/平台适配，"
            "变体之间拉开差异，每个仍是可单独套用的爆款元素。"
        )
        user_parts.append("请输出 3 个变异体。")

    messages = [
        {"role": "system", "content": sys},
        {
            "role": "user",
            "content": "\n\n".join(user_parts)
            + '\n\n仅输出 JSON：{"elements":[{"category":"","name":"","description":"","formula":""}]}',
        },
    ]

    try:
        result = await chat(
            messages=messages,
            model="pro",
            max_tokens=4096,
            json_mode=True,
            timeout=180,
            scene="element_mix",
            ref_type="element",
            ref_id=els[0]["id"].split(":", 1)[-1],
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AI 生成失败: {exc}") from exc

    raw = (result.get("reply") or "").strip()
    data: dict = {}
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # 容错：截取首个 {...} 块
            start, end = raw.find("{"), raw.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(raw[start : end + 1])
                except json.JSONDecodeError:
                    data = {}

    gen = (data.get("elements") or [])[:6]
    if not gen:
        raise HTTPException(status_code=502, detail="AI 未返回可用元素，请重试")

    tag_marks = [e["name"][:20] for e in els]
    items = await element_library.create_mix_drafts(
        db, gen, mode=body.mode, source_names=tag_marks
    )
    if not items:
        raise HTTPException(status_code=502, detail="AI 未返回可用元素，请重试")

    await billing.consume(
        db, account=acc, action="chat", points=points,
        ref_type="element", ref_id=None,
        note=f"AI 元素组合/变异（源：{'; '.join(tag_marks)}）",
    )
    await db.commit()
    return {"items": items}


@router.get("/api/elements/{element_id}/versions")
async def element_versions(
    element_id: str, db: AsyncSession = Depends(get_session)
):
    """元素演化版本历史。

    注意：旧 ``element_versions`` 表已随第 7 章清空 DROP，三层分库的积木库元素
    不再保留"母版 → 变异/换壳/组合"的版本链（AI 组合产物按 draft 独立落
    ``lib_mix_draft``，来源写入 ``ref_element_ids``）。此接口保留原协议形状，
    元素存在时返回空版本列表，元素不存在时仍返回 404。
    """
    els = await element_library.load_elements(db, [element_id])
    if not els:
        raise HTTPException(status_code=404, detail="元素不存在")
    el = els[0]
    return {
        "element_id": el["id"],
        "element_name": el["name"],
        "items": [],
        "note": "三层分库不保留元素版本链（旧 element_versions 表已清除）；AI 组合产物见 lib_mix_draft",
    }


# ==============================================================
# 语义检索（向量化）
# ==============================================================
# 前端传短名，后端映射到真实表
_LIB_ALIAS = {
    "hook": "lib_hook",
    "quote": "lib_quote",
    "copywriting": "lib_copywriting",
    "topic": "lib_topic",
    "method": "lib_method",
}

# 每张表返回给前端的展示字段（不同表结构不一样，统一成 name/snippet）
_DISPLAY_SQL = {
    "lib_hook": "SELECT name, sentence_pattern, hook_type AS sub_type FROM lib_hook WHERE id=:i",
    "lib_quote": "SELECT text AS name, rewrite_template AS sentence_pattern, applicable_scene AS sub_type FROM lib_quote WHERE id=:i",
    "lib_copywriting": "SELECT name, example_text AS sentence_pattern, copy_type AS sub_type FROM lib_copywriting WHERE id=:i",
    "lib_topic": "SELECT name, angle AS sentence_pattern, topic_type AS sub_type, mechanism FROM lib_topic WHERE id=:i",
    "lib_method": "SELECT name, usage_steps AS sentence_pattern, category AS sub_type FROM lib_method WHERE id=:i",
}


@router.get("/api/elements/semantic-search")
async def semantic_search(
    q: str,
    table: str | None = None,
    top_k: int = 10,
    db: AsyncSession = Depends(get_session),
):
    """素材库语义检索：用自然语言找钩子/金句/文案/选题/手法。

    - q: 自然语言查询，例如"开头制造焦虑"、"护肤品类口播文案"
    - table: 可选，hook / quote / copywriting / topic / method；不传=全库搜
    - top_k: 返回条数，默认 10
    """
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="q 不能为空")

    target_table = _LIB_ALIAS.get(table, table) if table else None
    if target_table and target_table not in _DISPLAY_SQL:
        raise HTTPException(
            status_code=400,
            detail=f"未知 table={table}，可选 hook/quote/copywriting/topic/method",
        )

    hits = await emb_service.search(db, q, target_table=target_table, top_k=top_k)

    items = []
    for h in hits:
        tbl = h["target_table"]
        row = (await db.execute(text(_DISPLAY_SQL[tbl]), {"i": h["target_id"]})).fetchone()
        if not row:
            continue
        item = {
            "table": tbl,
            "table_alias": next(k for k, v in _LIB_ALIAS.items() if v == tbl),
            "id": h["target_id"],
            "score": round(h["score"], 4),
            "name": row[0],
            "snippet": (row[1] or "")[:120],
            "sub_type": row[2],
        }
        if tbl == "lib_topic":
            # 选题额外带商业分型（第二维度）：怎么勾人 × 干什么活
            biz = biz_type.classify(
                name=row[0] or "", angle=row[1] or "", mechanism=row[3] or ""
            )
            item["biz_type"] = biz["biz_type"]
            item["biz_reason"] = biz["reason"]
        items.append(item)
    return {"query": q, "count": len(items), "items": items}
