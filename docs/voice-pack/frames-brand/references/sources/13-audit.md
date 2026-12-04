（出处：`docs/七维结构化映射审计-20261029.md:1-5`）

# 帧间 · 拆解链路七维结构化输出映射审计（2026-10-29）

范围：`backend/app/services/three_layer/**` + `self_review.py` + `llm_json.py` + `analysis.py` 证据周边。
原则：**最小 schema 改动**——优先复用现有列与 `evidence` JSON；本次**未新增任何表/列/CheckConstraint**，
全部新能力以纯推导函数 + evidence JSON 字段承载，无迁移风险。

（出处：`docs/七维结构化映射审计-20261029.md:14-14`）

| ④ | 镜头/画面语言 | `raw_shot.desc`、`script_evidence(evidence_type=frame/ocr)`；无独立分析表 | **薄弱** | `dimensions.py → visual_language` 按素材计数给 ok/weak/missing；**明确标注限制**：无独立镜头语言表，后续若补表再升级 |

（出处：`docs/七维结构化映射审计-20261029.md:36-36`）

- 总分 = Σ 权重 × 单项通过（100/0），**及格线 70**；关键项任一不过直接判 `passed=False`（防总分被宽松项拉过线）。

（出处：`docs/七维结构化映射审计-20261029.md:39-53`）

| 调用点 | 任务性质 | 档位（改造后） | 重试策略 | 最终失败动作 |
|---|---|---|---|---|
| L1 定调（`stage1_anchor._run_layer`） | 轻量定调 | `model=model`（默认 flash/免费档） | 首调 + ≤2 次结构反馈重试（硬上限 3 次） | 落 `（缺失）` 占位 + evidence 留痕，不裸崩 |
| L1 锚点重写（`stage1_anchor` 直调） | 轻量润色 | `model=model` | 单次；JSON 经 `parse_json_loose` 宽松修复，失败保留原文 | 静默回退原字段 + warning |
| L3 段落主调用（`stage3_structure._run_layer`） | 结构拆解 | `model=model`（**原首调硬编码 flash 已统一**） | 首调 + ≤2 次反馈重试 | 整片单段兜底（现有降级保留） |
| L4.5 全片成稿（`stage4_refine` 直调） | 成稿精修 | **`model=model`（原硬编码 pro 已移除；仅运维显式选 paid_pro 才走 DeepSeek）** | 单次；异常不阻塞主链路 | 不生成 markdown 成稿，主拆解照常落库 |
| 质量门定向修订（`self_review.revise_summary_on_gate`） | 闭环修订 | **本地 qwen3.5:latest（免费，`think:false`）** | **强制 1 轮**，不切 pro/DeepSeek | 失败记 reason，不阻塞拆解 |
