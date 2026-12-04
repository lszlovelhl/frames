（出处：`backend/app/services/three_layer/quality_gate.py:15-18`）

设计原则：
- 只吃已落库 / 已汇总的结构化数据（dict 列表 + evidence 标量），离线可测；
- 阈值与权重全部提为模块常量，禁止在调用点散落魔法数；
- 不做任何写库动作，写回 ``job.evidence["quality_gate"]`` 由 pipeline 负责。

（出处：`backend/app/services/three_layer/quality_gate.py:24-47`）

# ---------------- 阈值与权重（常量集中处） ----------------
PASS_SCORE = 70.0                 # 加权总分及格线
MIN_CORE_IDEA_LEN = 8             # 核心思想最短字数
MIN_SUMMARY_LEN = 30              # 摘要最短字数
MIN_HOOKS = 1                     # 至少识别 1 个钩子
MIN_VERBATIM_RATE = 0.60          # 原话锚定率下限（复用 quote_verbatim_rate）
MIN_SEGMENT_COVERAGE = 0.85       # 段落覆盖句子占比下限
MIN_REUSABLE_ELEMENTS = 1         # 可复用积木元素最少个数
MAX_INTERP_RATIO = 0.30           # 情绪曲线插值点占比上限（与 stage2 口径一致）
CURVE_MIN_RANGE = 1.5             # 情绪曲线强度极差下限（低于则判平直退化）

# 七项检查权重（合计 1.0）
WEIGHTS: dict[str, float] = {
    "core_idea": 0.15,
    "hook_present": 0.15,
    "emotion_curve": 0.15,
    "rhythm_curve": 0.10,
    "verbatim_anchor": 0.15,
    "segment_coverage": 0.15,
    "reusable_elements": 0.15,
}

# 关键项：任一不过即整体不通过（防止总分被宽松项拉过线）
CRITICAL_KEYS = ("core_idea", "hook_present", "verbatim_anchor", "segment_coverage")

（出处：`backend/app/services/three_layer/quality_gate.py:123-127`）

def _check_verbatim(payload: dict[str, Any]) -> tuple[bool, str]:
    rate = float(payload.get("quote_verbatim_rate") or 0.0)
    if rate < MIN_VERBATIM_RATE:
        return False, f"原话锚定率 {rate:.0%} 低于下限 {MIN_VERBATIM_RATE:.0%}（存在改写/杜撰风险）"
    return True, f"原话锚定率 {rate:.0%}，达标"
