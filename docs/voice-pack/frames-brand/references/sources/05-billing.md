（出处：`docs/05-points-billing.md:5-6`）

> 定位：AI 用量真实成本 → 点数定价 → 账户/余额/充值/扣点闭环 → 防亏损红线
> 配套：docs/02-technical-architecture.md（AI 网关） · docs/03-development-log.md · UsageView（含 BillingPanel）

（出处：`docs/05-points-billing.md:44-54`）

## 4. 防亏损红线（服务端强制执行）

1. **动作前预检**：调用前检查余额 ≥ 动作点数，不足返回 `402 INSUFFICIENT_POINTS`，不发起 AI 调用。
2. **成功后扣点**：AI 动作成功完成后落扣点流水；失败不扣（避免用户为失败买单）。
3. **日消费上限**：单账户每日扣点上限（默认 3000 点，配置可调），达上限当日拒绝新动作，防止被脚本打穿。
4. **免费体验限一次**：`free_claimed=true` 后不可重复领取。

### 4.1 免计费模式开关（v0.3，默认开启）

充值渠道上线前，上述 1/3 两条红线默认**不生效**（`precheck` 不校验余额与日上限），
创作台/拆解/对话不再因「点数不足」被 402 拦死；第 2 条语义改为「只记用量、不扣余额」。

（出处：`docs/05-points-billing.md:56-63`）

| 项 | 说明 |
|---|---|
| 开关名 | `billing_enforced`（`false` = 免计费，**默认**；`true` = 强制计费） |
| 取值优先级 | 环境变量 `FRAMES_BILLING_ENFORCED`（`1/true/yes/on`）> `backend/data/runtime_config.json` > 默认 `false` |
| 生效方式 | 改 JSON **无需重启**（每次调用现读）；环境变量需重启/随进程注入，适合部署侧一键强制 |
| 免计费下流水 | `type="free_usage"`（点数记负、备注带「免计费模式，未扣点」），**不计入**「今日已用」与日上限 |
| 不受影响 | AI 真实调用与 `ai_usage_logs`（用量账）照常记录；动作价目表仍展示（仅作参考） |
| 切换回计费 | 充值渠道上线后：`runtime_config.json` 改 `"billing_enforced": true` 即可，业务代码零改动 |
