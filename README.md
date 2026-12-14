# 帧间 Frames

> 梁龙科技 · 爆款拆解驱动的 AI 创作工作台
>
> 前身：viral_analyzer（v1 代码遗失，本项目为 v2 重写）

帧间不是剪辑工具，而是一个**「帮你先想清楚拍什么、怎么拍」的创作工作台**。它把短视频的爆款结构拆开、量化、归档，再用 AI 把这些隐性创作经验翻译成普通创作者可直接调用的模板与建议。

---

## 一、它解决什么问题

短视频创作者最大的痛点不是「不会剪」，而是**「不知道该拍什么、为什么这么拍」**。一个爆款为什么爆，编导往往只能说出「感觉对了」，经验无法复用。

帧间的做法是：

1. **拆解**：把一条爆款视频拆成可量化的结构（画面 / 文案 / 节奏 / 情绪 / 卖点 / 钩子 / 转化）。
2. **沉淀**：拆解结果进本地库，形成结构化素材资产。
3. **生成**：用拆解出的规律 + 大模型，反向生成创作指南、分镜建议、文案。
4. **闭环**：作者用帧间产出的脚本去拍，拍完再拆解，数据飞轮越转越准。

---

## 二、运行原理（讲清楚它是怎么跑起来的）

帧间是一个**单端口本地 Web 应用**——启动后 `http://127.0.0.1:8000/` 就是完整界面，使用体验接近一个桌面 app。

### 2.1 技术栈

| 层 | 技术 |
|---|---|
| 前端 | React 18 + Vite + TypeScript |
| 后端 | FastAPI + SQLAlchemy(async) + aiosqlite |
| 数据库 | **本地 SQLite**（`backend/data/frames.db`），PostgreSQL 仅旧库迁移用 |
| AI | 云端 API 网关（DeepSeek 起步；本地 16GB 不跑大模型，重算力走云端） |
| 形态 | Web / PWA，未来用 Tauri 包壳 |

### 2.2 一条视频是怎么被拆解的（核心链路）

```
用户提交视频
   │
   ├─ 1. 采集      下载/定位视频源（yt-dlp / bilix 等）
   │
   ├─ 2. 音频 → 文案   本地 ASR（faster-whisper-small 离线）转写，强制简体
   │                  平台自带字幕 / OCR 仅作兜底，不用来当主链路
   │
   ├─ 3. 抽帧      短视频（<5 分钟）走密集关键帧档
   │                抽帧策略版本号 FRAMES_POLICY_VERSION = 2
   │                素材 manifest 记录 media_spec（媒体规格）
   │                策略升级后，旧链接自动重采集一次
   │
   ├─ 4. 多模态理解  画面 + 文案联合分析，产出七维结构化拆解
   │
   ├─ 5. 落库      拆解结果写入 SQLite，素材按 A+B 清理策略
   │                （拆解完清掉大原片，只留可复用的结构化数据 + 关键帧）
   │
   └─ 6. 生成      基于拆解规律 + 大模型生成创作指南 / 文案 / 分镜建议
```

### 2.3 批量与进度

- **批量提交**：一次最多 20 条视频。
- **进度常驻**：前端每 3 秒轮询 `/api/analyses/active`，拆解进度实时刷新，页面可离开再回来。

### 2.4 模型档位与计费（两个重要开关）

- **模型档位统一走 `runtime_config`**：默认免费档 `free_flash → flash`，创作台与五层拆解保持一致。
- **默认免计费模式**：`billing_enforced = false`。即拆解、创作指南、元素与产品 AI **不会因点数不足被 402 拦截**，AI 用量照常记账（不扣余额、不计入「今日已用」）。
  - 切回强制计费：改 `backend/data/runtime_config.json` 的 `billing_enforced = true`（改完即生效，无需重启）；或启动时注入环境变量 `FRAMES_BILLING_ENFORCED=1`（优先级更高）。**业务代码零改动**。

---

## 三、快速开始

> 前置：Python 3.11+（建议 3.12/3.13）；Node ≥ 20（仅重建前端时需要）。

### 方式一：双击（日常使用，推荐）

| 平台 | 启动 | 停止 |
|---|---|---|
| macOS | 双击 `run/启动帧间.command` | 双击 `run/停止帧间.command` |
| Windows | 双击 `run/启动帧间.bat` | 双击 `run/停止帧间.bat` |

启动窗口可直接关闭，服务在后台运行，成功会自动打开浏览器。

### 方式二：终端

```bash
run/start          # 启动（默认 8000，自动开浏览器）
run/status         # 查看状态
run/stop           # 停止
run/start --port 8080 --no-browser   # 其他端口 / 不开浏览器
```

首次准备：

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

若界面是旧版，在 `frontend/` 执行 `npm run build` 生成 `frontend/dist`。

### 方式三：开发模式（前后端分离）

```bash
# 后端
cd backend
.venv/bin/uvicorn app.main:app --port 8000 --reload

# 前端（另开终端）
cd frontend
npm install         # 首次
npm run dev         # 开发服务器 → 5173
```

---

## 四、健康检查 / 验证演示是否正常

```bash
# 服务是否起来
run/status

# 数据库是否正常
curl http://127.0.0.1:8000/api/health/db      # 期望 {"database":"ok"}

# 界面是否可访问（浏览器打开）
# http://127.0.0.1:8000/

# 提示词漂移检查（只读，不写库；0=一致 1=漂移 2=异常）
PYTHONPATH=backend python backend/scripts/check_prompt_drift.py backend/data/frames.db
```

实测（2026-11-06）：`run/start` 约 3.3 秒就绪，`/api/health/db` 返回 ok，OpenAPI 暴露 75 条路由，前端 `dist` 齐全，单端口可直接演示。

---

## 五、目录结构

```
frames/
├── backend/              # FastAPI 后端
│   ├── app/              # 业务代码（routers / services / media / ...）
│   ├── data/             # frames.db + runtime_config.json + 日志
│   ├── migrations/       # 数据库迁移
│   ├── tests/            # 测试
│   └── requirements.txt
├── frontend/             # React 前端（dist 为构建产物）
├── docs/                 # 产品 / 架构 / 日志 / 数据模型 / 计费等文档
├── run/                  # 跨平台启动脚本（start/status/stop + 双击入口）
└── README.md
```

---

## 六、关键文档

| 文档 | 内容 |
|---|---|
| [docs/01-product-design.md](docs/01-product-design.md) | 产品定位、用户、数据飞轮、功能模块、形态决策 |
| [docs/02-technical-architecture.md](docs/02-technical-architecture.md) | 技术选型、目录、启动、配置、网关设计 |
| [docs/03-development-log.md](docs/03-development-log.md) | **开发日志与断点续传手册（每次开发后必更）** |
| [docs/04-data-model.md](docs/04-data-model.md) | 数据库模型 |
| [docs/05-points-billing.md](docs/05-points-billing.md) | 点数计费与防亏损（含免计费开关） |
| [docs/13-app-launcher.md](docs/13-app-launcher.md) | 类 app 启动体验：单端口托管 + 启动器 |
| [docs/14-拆解蓝图-设计.md](docs/14-拆解蓝图-设计.md) | **拆解蓝图**：一页式五块输出（钩子/骨架/节奏/抄什么/数据参照系）与取舍口径 |

> 断点续传第一入口：先读 `docs/03-development-log.md` 最新记录，确认当前进度与下一步。

---

## 七、已知情况与依赖说明

- 本地依赖较重的模块（人声分离 `torch/torchaudio/demucs`、图像 `PIL`、繁简 `zhconv` 等）为**懒加载**，不装不影响主服务启动，仅影响对应局部功能。
- `requirements.txt` 含 `asyncpg`，是历史 PostgreSQL → SQLite 迁移遗留，正常 SQLite 运行用不到。
- 数据库已是本地 SQLite，**无需额外部署 PG**。

---

## 八、状态

| 项 | 状态 |
|---|---|
| 后端可启动 | ✅ 已验证（8000 端口，3.3s 就绪） |
| 数据库 | ✅ SQLite ok |
| 前端界面 | ✅ dist 已构建，单端口托管 |
| 拆解链路 | ✅ 批量 + 进度轮询可用 |
| 计费 | 默认免计费（演示友好） |

---

*帧间 —— 先想清楚，再开机。*
