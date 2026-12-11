# AGENTS.md — 帧间 Frames

## 0. 这个仓库是什么

梁龙科技 · 爆款拆解驱动的 AI 创作工作台。演示轨（v2 重写；v1 代码已遗失）。
FastAPI 后端 + Vite/React/TS 前端。前端 `frontend/`，后端 `backend/app/`。

后端模块大致是：`main.py` 入口，`routers/` 路由，`services/` 业务，`ai.py` 模型调用，
`models.py` / `db.py` 数据层，`media/` 媒体处理，`core/` 基础设施。

## 1. 跑起来 / 怎么验

```bash
cd backend && python3 -m pytest -q       # 配置在 backend/pytest.ini
cd frontend && npm run build             # 前端必须能构建通过
```

后端跑起来按 `run/` 里的脚本。

合入闸门（AI 改完代码先自检）：

```bash
run/install-git-hooks      # 新 clone / 换机器先装一次（.git/hooks 不进版本库）
run/aigen-gate              # 查未提交改动：硬编码密钥 / SQL 拼串 / str(uuid) / 无超时 / 未声明依赖
run/aigen-gate --all        # 全量盘点，看存量
```

FAIL 拦提交、WARN 只提示；第 1 条（先审假设）和第 6 条（退路）自动判不了，每次都会打印人工项。
误报出口只有两个：`tests/` 下的 `uuid_text` 不判（负向用例必须写得出错误写法），
以及同一行写明 `# aigen-gate: allow <check>` 的显式豁免 —— 别用 `--no-verify` 绕过。

## 2. 硬规则（这些踩过坑，别重来）

1. **改了提示词必须回写数据库。**
   改完内置提示词后必须执行 `backend/scripts/sync_prompts.py <db> <code>`，
   否则数据库里的 active 旧串会覆盖内置默认值，你改的东西**根本不生效**，而且看起来像没改。
2. **tl45 分章拼装的兜底逻辑不能想当然。**
   只有当 `db_content` 与内置 `_TL45` **完全相等**时才走拆分路径；
   不相等就整串当 DB 内容兜底使用。改这里要同时验证两种分支。
3. **`no_invented_story` 账本分两级，别把 hint 也算成失败。**
   账本实现在 `evidence_ledger.py`：`strong` = 命中幻影剧情词 / 主体词；
   `hint` = 纯低重合的弱提示，**不计入**。闸门 `_check_no_invented_story` 只数 strong。
   旧的没有 level 字段的条目按 strong 兼容处理。
4. 创作类输出不许有"凭空生成剧情"的路径。所有剧情必须有素材来源。
5. 前端不许直连模型 API，一律走后端。
6. **主键是 `Uuid` 列的，不许用裸 SQL 加字符串参数比 id。**
   SQLite 落库是 32 位**无横线** hex，`text()` 的字符串参数不做类型转换，
   传 `str(uuid)`（带横线）**永远匹配不上**，而且不会报错——只会静默返回空结果。
   一律走 ORM（`db.get(Model, uuid.UUID(s))`）或带类型列的 `select(...)`。
   已因此踩过三次：`stage1_anchor` 的落库验证每次成功都误报"commit 可能失败"；
   `self_review` 的自检 / 摘要重生成 / 闸门定向修订三条路径**全部空跑且无日志**
   （调用方都有 try/except 兜底，把问题彻底吞了）。回归测试见
   `tests/test_self_review_lookup.py`，里面有结构断言直接禁出现该写法。
7. **不许对共享会话做无差别 `db.expunge_all()`。**
   会话是调用方传进来的，里面除了脚本层还有 `BreakdownJob` / `Video`。
   一把 `expunge_all()` 会把它们**一起摘出会话**，之后 `set_progress` /
   `mark_done` / `mark_failed` 全写在游离对象上：不报错、`commit()` 照样返回成功，
   但 `breakdown_jobs` 那行**永远不会 UPDATE** —— job 永久卡 `running / 50%`，
   `evidence` 保持建表默认的 `{}`，日志里一个字都没有。
   已踩过：`purge_three_layer` 结尾的 `db.expunge_all()`，让三层管线迁移以来
   **每一次拆解都以 running 收场**（库里 38 条 done 全是 9 月旧五层链路留下的）。
   要清 identity map 就**按模型白名单摘**（见 `_expunge_script_layer`），
   终态写入前再用 `breakdown_jobs._reload_job` 兜一层。
   回归测试见 `tests/test_job_attach.py`，含结构断言禁 `purge_three_layer` 出现该写法。
8. **侧车写库一律另开会话，不许在调用方会话上 `commit()`。**
   典型是余额刷新：`_resolve_target` 原来在解析用的会话上 `commit()` 写
   `ai_providers`，而三层管线正持写事务 → `database is locked` → SQLAlchemy
   自动 rollback 并把该会话的 ORM 对象**全部 expire** → 回到调用方读 `p.key`
   抛 `PendingRollbackError`。表相是「L5 R15 定点深度化调用失败」，跟余额毫无
   表面关系，且 `except: pass` 挡不住（异常发生在 try 之后）。
   正确姿势见 `ai_provider.refresh_balance_standalone`：只读一次配置 → **关闭读事务**
   → 网络请求 → 新开写连接更新单行；调用方 `_resolve_target` 先取标量、判 30 分钟
   staleness 再触发，异常一律吞。别在别人的会话上顺手 `commit()`，也别在长事务里发 HTTP。

## 3. 双模型编排协议（DeepSeek × Qwen）

> **实际后端以 `~/.dsh/workflow/bin/dual check` 为准。**
> 当前：`deepseek` 可用（方案推演 / 审查）；`qwen` 未配 Key 时由 `glm` 顶 builder 位；
> 两个都不可用时，按本节末尾的降级方案，用两次独立会话模拟异源。

### 分工依据

| 环节 | 交给谁 | 为什么 |
| --- | --- | --- |
| 通读 `services/` 与 `ai.py` 梳理链路 | **DeepSeek** | 长上下文便宜，一次吃下整个后端 |
| 提示词策略推演、拆解维度设计 | **DeepSeek** | 中文语义与推理都强，适合"这样拆会不会漏" |
| 写服务实现、路由、前端组件 | **Qwen** | 代码专精，产出可直接跑 |
| 结构化产出（提示词 JSON、schema、表结构） | **Qwen** | 格式更稳 |
| 中文文案、分镜说明、注释与文档 | **DeepSeek** | 表达自然 |
| 交叉审查 | **反着来** | 见下 |

### 流水线（七步，不许跳）

```
① 定方案   DeepSeek 通读相关代码 → 出 3 个候选方案 + 各自代价
② 定契约   DeepSeek 出接口/数据结构/提示词的草案
③ 写实现   Qwen 严格按契约写，只动②列出的文件
④ 自验     Qwen 跑 pytest + npm run build + 实际跑一次生成，贴真实输出
⑤ 异源审   DeepSeek 只看 diff + 真实输出，不看 Qwen 的解释
⑥ 裁决     两边都命中→必修；单边且可复现→修；单边不可复现→记录不修
⑦ 落库     修完重跑；若动过提示词，务必再跑一次 sync_prompts.py 并确认生效
```

**⑤ 不许看作者解释**，否则变复述。

### 交接物（`review-request.md`，不提交）

```markdown
## 改动范围
<git diff --stat>

## 意图
<一句话>

## 自验证据
<命令>
<pytest 汇总行 + build 结果 + 一次真实生成的输出片段>

## 请重点审查
1. 提示词改动是否真的落到了 active 记录？（有没有跑 sync_prompts.py）
2. tl45 两种分支都验证了吗？
```

### 为什么异源

同模型自审 = 检查自己的思路。换模型只能看代码和输出。

### 降级方案

单模型可用时：第二次独立会话，只给 diff + 输出，不给需求与解释，temperature 调高。

### 成本守则

DeepSeek 干长输入短输出（通读、推演、审查）；Qwen 干短输入长输出（写实现）。

## 4. Findings 分级与准入

| 级别 | 定义 | 处理 |
| --- | --- | --- |
| **Important** | 错误结果 / 崩溃 / 契约破坏 / 凭空生成剧情，且能复现 | 必修 |
| **Nit** | 命名、格式、可读性 | 可修可留 |
| **Pre-existing** | 改动前就有的老问题 | 单独记 |

不标级别 = 审查无效。

## 4.5 改校验规则的正确姿势（回放基线）

`validate.py` / `quality_gate.py` 里散着阈值：`similarity >= 0.8`、`quote < 8 字`、
`MIN_VERBATIM_RATE`、`PASS_SCORE`、`quality_score >= 60`……**动任何一个之前先回放**，
不要靠"跑一次看看"。

```bash
cd backend
.venv/bin/python scripts/replay_baseline.py status   # 看有多少条真实样本
.venv/bin/python scripts/replay_baseline.py check    # 改完规则后跑：有漂移退出码非 0
.venv/bin/python scripts/replay_baseline.py check -v # 逐条打印字段级差异
.venv/bin/python scripts/replay_baseline.py freeze   # 确认新行为对 → 刷新基线
.venv/bin/python scripts/replay_baseline.py contract-audit  # 契约还漏了哪些差异路径
```

样本来自 `data/frames.db` 的真实行（句 / 段 / 元素库）与真实原料链，
不是手搓 fixture。播种：`scripts/replay_baseline.py seed`（幂等，重复跑不重复录）。

分级口径写在 **`backend/replay.contract.yaml`**，改口径改配置，不改代码：

| 级别 | 含义 | 处理 |
| --- | --- | --- |
| **语义翻转** | 行 `status` 翻了（active↔draft↔rejected）、`hard` 命中变了、闸门 `passed` 翻或 `critical_failed` 变 | **逐条人工确认**，不能批量接受 |
| **程度变化** | 结论没翻，只是 `quality_score` / 闸门 `score` / 软提示漂移 | 确认方向合理后可批量接受 |
| **忽略** | `label` / `row_type` 这类回显字段 | 不算变化 |

实测样例：把"原话偏短"软提示阈值从 8 字调到 20 字，看起来只是提示语变严，
回放显示 **258 条原本 active 的句子掉成 draft**——这正是回放要解决的问题。

两点约定：

- **闸门样本（`gate`）靠生产自然积累**，在 `pipeline.py` 里由 `replay_guard.record` 旁路录制
  （默认开，`REPLAY_CAPTURE=0` 可关，失败只记 warning 不阻塞拆解）。
  回放机制由通用包 **replay_guard**（`~/Projects/replay_guard`）提供，本仓不再维护自己的实现。
  **不要**手工伪造 gate payload——复现 pipeline 的组装逻辑稍有偏差，
  得到的是一份"看起来像真的"假基线，比没有基线更危险。
- 样本落在 `backend/.replay/`，已忽略，不入库。**换机器后要先 `seed` 再 `check`**，
  否则 0 条样本会误报"全绿"。

### 两个已踩过的坑（不要重犯）

**一、回放期间必须关闭录制。**

`check` / `freeze` 会重跑业务函数，而业务函数上挂着 `@replayable`，
于是每跑一次回放就往样本目录**再录一条**。实测 `freeze` 一次，validate 样本
9 条涨到 18 条。

真正危险的不是文件变多——新录的样本由**当前代码自己产出**，冻结之后就成了
「代码自己证明自己对」。基线随每次重放持续扩张，最终永远全绿，护栏彻底失效。

现由 `replay_guard.no_capture()` 强制关闭（`replay_sample` 与 `refine` 都已包住；
`refine` 原先直接调分发函数，绕过了守卫）。**验收标准：`freeze` 必须幂等**——
连续跑两次，样本数不变。

**二、阈值只能有一处定义。**

曾经 `validate.py` 判 draft 用 `60`、`quality_feedback.py` 又写一份 `60`，
中间靠一行注释「与 validate.py 一致」维系。两个模块零 import，改一处就会出现
`status` 与 draft 统计互相矛盾，**而且不报错**；回放也查不出来——基线只比对输出，
不比对两个模块的口径是否自洽。

现统一到 `app/services/three_layer/thresholds.py`（`QUOTE_MIN_CHARS` /
`DRAFT_THRESHOLD` / `DOWNGRADE_PENALTY`），`tests/test_thresholds.py` 用 `is`
锁住「同一对象」而非「相等的字面量」，并锁边界行为一致。

一句话：**注释是承诺，不是机制。** 想让它不再出错，得让它在结构上不可能发生。

## 5. 什么时候必须停下来问人

- 要改提示词模板的结构或变量位
- 要动 `_TL45` 的拆分判据
- 要改 `evidence_ledger` 的 strong / hint 判定
- 要动闸门（gate）的通过条件（先按 §4.5 回放看影响面，再决定）
- 要改数据库 schema 或写迁移
- 要动对外 API 返回结构（前端在吃）
- 单次改动 > 400 行
- pytest 由绿变红

## 6. 禁区

- 不许跳过 `sync_prompts.py` 就说"提示词改好了"
- 不许把 `hint` 级账本条目当失败计数
- 不许为了跑通而放宽闸门
- 不许在代码里硬编码 API Key，一律环境变量
