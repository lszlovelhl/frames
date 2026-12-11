"""选题商业分型：一条选题在账号里"干什么活"。

五个分型（业界通用的选题商业轴）：
- 流量型：搏曝光与完播，靠热点、争议、情绪、猎奇，不直接指向成交
- 变现型：直接导向商品/服务/私域/成交，出现价格、优惠、下单、咨询等信号
- 人设型：建立"我是谁、我怎么做事、我的立场"，靠真实经历与自我暴露换取信任
- 认知型：输出知识、观点、方法论，改变观众的判断与做法
- 案例型：讲具体的人/事/结果，用第三方故事当证据

与 tl5 的 topic_type（痛点/好奇/利益/身份/反常识）正交：
topic_type 回答"怎么勾住人"，biz_type 回答"这条选题在账号里承担什么商业任务"。
两者可以任意组合，例如 反常识 × 认知型、利益 × 变现型。

口径：
- 纯规则、可解释、可回归；不调模型，不依赖外部服务。
- 无命中时回落到 认知型（默认最保守：先给价值，不承诺成交）。
- 分数接近时给出 secondary，并置 needs_review，提示人工确认。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

BIZ_TYPES: tuple[str, ...] = ("流量型", "变现型", "人设型", "认知型", "案例型")

BIZ_LABELS: dict[str, str] = {
    "流量型": "流量型 · 搏曝光",
    "变现型": "变现型 · 导向成交",
    "人设型": "人设型 · 建信任",
    "认知型": "认知型 · 给判断",
    "案例型": "案例型 · 拿结果说话",
}

# 词 → 权重。权重 3=强信号（几乎定性），2=中等，1=弱提示（需叠加）
_LEXICON: dict[str, dict[str, int]] = {
    "变现型": {
        "价格": 3, "多少钱": 3, "优惠": 3, "优惠券": 3, "下单": 3, "购买": 3,
        "链接": 2, "小黄车": 3, "团购": 3, "秒杀": 3, "包邮": 2, "套餐": 3,
        "课程": 2, "训练营": 3, "报名": 3, "咨询": 2, "私信": 2, "领资料": 2,
        "加盟": 3, "代理": 2, "报价": 3, "收费": 2, "福利": 1, "到手价": 3,
    },
    "案例型": {
        "案例": 3, "学员": 3, "客户": 3, "真实故事": 3, "有人": 2, "有人问": 2,
        "月入": 3, "涨粉": 3, "做到": 2, "逆袭": 2, "从0到": 3, "战绩": 3,
        "复盘": 2, "亲历": 2, "他靠": 3, "她靠": 3,
        "反馈": 3, "读者": 2, "重测": 3, "对比": 2, "两种": 2,
        "两版": 2, "同一台": 3, "同一条": 3, "一条评论": 3, "第一条": 2,
        "破万": 2, "数据": 2, "记录": 1,
    },
    "人设型": {
        "我辞职": 3, "我创业": 3, "我的经历": 3, "我做了": 2, "我花了": 2,
        "十年": 1, "我是": 1, "本人": 2, "创始人": 3, "老板": 1, "团队": 1,
        "心路": 3, "翻车": 2, "自述": 3, "我的日常": 2, "坚持": 1, "价值观": 3,
        "不带货": 2, "说句实话": 2,
    },
    "认知型": {
        "为什么": 2, "原理": 3, "底层逻辑": 3, "认知": 3, "真相": 2, "误区": 3,
        "方法": 2, "方法论": 3, "技巧": 2, "教程": 3, "科普": 3, "干货": 2,
        "规律": 2, "框架": 3, "判断": 1, "本质": 3, "常识": 2, "区别": 1,
    },
    "流量型": {
        "热点": 3, "争议": 3, "吵架": 3, "翻车": 2, "离谱": 3, "震惊": 3,
        "居然": 2, "没想到": 1, "挑战": 2, "整活": 3, "搞笑": 3, "情绪": 1,
        "共鸣": 2, "评论区": 2, "热搜": 3, "爆了": 2, "骂": 1, "塌房": 3,
    },
}

# 价值类型先验：实用偏认知、娱乐偏流量。故意不给「情绪」加权——
# 情绪既可能走流量，也可能是人设自述，交给正文信号判断，避免先验压过证据。
_VALUE_PRIOR: dict[str, tuple[str, int]] = {
    "实用": ("认知型", 1),
    "娱乐": ("流量型", 2),
}

# 标题第一人称 = 人设型的结构性特征：观众点进来看到的是「这个人在讲自己」，
# 与正文细节无关。只判标题，避免正文里出现「我」就被误判。
_FIRST_PERSON_MARKS: tuple[str, ...] = ("我", "自己")
_FIRST_PERSON_WEIGHT = 4

# 同分时的裁决顺序：越靠前越"重商业"，避免把带货选题判成流量
_TIE_ORDER: tuple[str, ...] = ("变现型", "案例型", "人设型", "认知型", "流量型")

_DEFAULT = "认知型"


def _join(*parts: Any) -> str:
    return " ".join(str(p) for p in parts if p)


def classify(
    name: str = "",
    angle: str = "",
    mechanism: str = "",
    audience: str = "",
    pain_point: str = "",
    value_type: str = "",
    keywords: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """给一条选题打商业分型。

    返回：biz_type / secondary / confidence / scores / hits / needs_review / reason。
    """

    text = _join(name, angle, mechanism, audience, pain_point, *list(keywords or []))
    scores: dict[str, float] = {t: 0.0 for t in BIZ_TYPES}
    hits: dict[str, list[str]] = {t: [] for t in BIZ_TYPES}

    for biz, lexicon in _LEXICON.items():
        for word, weight in lexicon.items():
            count = text.count(word)
            if count <= 0:
                continue
            # 同一词多次出现最多计两次，防止堆词刷分
            scores[biz] += weight * min(count, 2)
            hits[biz].append(word)

    prior = _VALUE_PRIOR.get((value_type or "").strip())
    if prior:
        scores[prior[0]] += prior[1]
        hits[prior[0]].append(f"价值类型={value_type}")

    title = (name or "").strip()
    if any(mark in title for mark in _FIRST_PERSON_MARKS):
        scores["人设型"] += _FIRST_PERSON_WEIGHT
        hits["人设型"].append("标题第一人称")

    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], _TIE_ORDER.index(kv[0])))
    top_type, top_score = ordered[0]
    second_type, second_score = ordered[1] if len(ordered) > 1 else ("", 0.0)

    if top_score <= 0:
        return {
            "biz_type": _DEFAULT,
            "secondary": None,
            "confidence": 0.0,
            "scores": {k: round(v, 1) for k, v in scores.items()},
            "hits": hits,
            "needs_review": True,
            "reason": "未命中任何商业信号，回落认知型，建议人工确认",
        }

    gap = top_score - second_score
    confidence = round(min(0.95, 0.45 + gap / (top_score + 1.0) * 0.5), 2)
    needs_review = gap <= 1.0

    reason_bits = "、".join(hits[top_type][:4])
    reason = f"命中「{reason_bits}」，主判 {top_type}"
    if second_score > 0:
        reason += f"；次选 {second_type}（{second_score:.0f}）"

    return {
        "biz_type": top_type,
        "secondary": second_type if second_score > 0 else None,
        "confidence": confidence,
        "scores": {k: round(v, 1) for k, v in scores.items()},
        "hits": hits,
        "needs_review": needs_review,
        "reason": reason,
    }


def classify_row(row: Mapping[str, Any] | Any) -> dict[str, Any]:
    """直接吃 ORM 行 / dict，字段名对齐 lib_topic。"""

    def get(key: str) -> Any:
        if isinstance(row, Mapping):
            return row.get(key)
        return getattr(row, key, None)

    return classify(
        name=get("name") or "",
        angle=get("angle") or "",
        mechanism=get("mechanism") or "",
        audience=get("audience") or "",
        pain_point=get("pain_point") or "",
        value_type=get("value_type") or "",
        keywords=get("keywords") or [],
    )


def distribution(types: Iterable[str]) -> dict[str, int]:
    """账号选题结构体检：五型分布。"""

    out = {t: 0 for t in BIZ_TYPES}
    for t in types:
        if t in out:
            out[t] += 1
    return out
