（出处：`docs/03-development-log.md:430-437`）

5. **缺陷① 修复：ASR 提示词回声（真实语音被冲掉）**
   - 根因：上一轮为压繁体给 whisper 加了 `initial_prompt="请使用简体中文转写。"`，真实音频出现**整段退化为提示词回声**（实测 13 段全为「请使用简体中文转写。」），语音内容完全丢失
   - 修复（`app/media/transcribe.py`）：**移除 `initial_prompt`**；改为「多配置解码 + 退化后置检测 + 回退」——`_DECODE_ATTEMPTS = (novad, vad)` 逐个解码，`degenerate_reason()` 命中 `prompt_echo` / `repeated` / `empty` / `too_short` / `too_sparse` 即判退化，取「首个未退化」；全部退化时取字数最多者（宁可保留嘈杂文本，也不返回空/回声）
   - `ASR_PIPELINE_VERSION = 3`，结果附带 `pipeline_version / decode / degenerate`，退化时在拆解链路记 warning 并在进度文案带解码标识
6. **缺陷② 修复：素材复用短路（新策略对旧链接不生效）**
   - 根因：`media_prep.ensure_media()` 只要 `transcript + frames + media_status=ready` 就整体复用，抽帧策略或转写管线升级后旧素材不被重采 → 密帧与简体化对已拆解过的链接"看起来没生效"
   - 修复（`app/services/pipeline.py` + `app/services/media_prep.py`）：manifest 落 `media_spec = {frames_policy_version, asr_pipeline_version}`；`ensure_media()` 先跑 `media_spec_stale()` 比对当前版本，过期即**不再复用**、改走 `run_pipeline()` 重采集（重下载/重抽帧/重转写），并把原因写入 `manifest.recollect_reason`；版本一致时仍走复用，避免每次白白重采

（出处：`docs/03-development-log.md:486-490`）

- [ ] **后端需重启才生效**：本轮改动（transcribe / frames / pipeline / media_prep / videos / runtime_config）在当前 8000 进程上尚未加载，重启后新旧视频才会走新判定
- [ ] **前端 dist 未重建**：批量提交与进度常驻属前端改动，需 `cd frontend && npm run build` 后单端口界面才可见
- [ ] ASR 仍有同音错字（实测「宁感」应为「灵感」、「客厂」应为「课堂」），属 small 模型能力上限；拆解层可容错，如需更准可切 medium（耗时上升）——暂不改默认
- [ ] 「退化回退」分支仅以构造用例 + 单测覆盖，真实链路本轮未再触发退化（即修复已生效但缺真实故障样本复现）；后续再遇回声请留存原片
- [ ] 素材版本升级会导致**历史链接下次打开时全量重采一次**（预期行为）；如需豁免个别视频，手工在 manifest 写入 `media_spec` 即可
- [ ] 长视频仍为 90 帧上限（本轮未调整）；批量的并发度与失败重试策略未做压测

（出处：`docs/03-development-log.md:682-686`）

### 关键判断

- **本地 qwen3.5（9.7B）比 flash 好**——剪辑不写"无"了、成稿厚了、美妆残留清了
- **但还是有能力边界**——逐句漏写（模型没按格式输出全部句子）、输出格式不对（"句N"格式缺失）
- **L4.5 成稿用本地 qwen3.5，L1-L4 快速分析用云端 flash**——这个混合架构是对的
