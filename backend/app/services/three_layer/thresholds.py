"""三件套共用的质量口径常量。

单独成一个模块，是为了让「同一个阈值写两遍」这件事**在结构上不可能发生**。

## 为什么需要这个模块

原先是这样的：

    validate.py:246          quality_score >= 60  → active / draft
    quality_feedback.py:41   DRAFT_THRESHOLD = 60  # 注释：与 validate.py 一致

注释是承诺，不是机制。两个模块之间零 import，谁改了另一边都不知道，
后果是 ``status`` 和 ``draft 统计`` 互相矛盾——**而且不报错**，
回放基线也查不出来（基线只比对输出，不比对两个模块的口径是否自洽）。

## 这里只放口径，不放部署参数

这些值是业务约定，不是环境配置。刻意**不**读环境变量：
一旦可以按环境覆盖，回放基线的「当时输出」就复现不出来，
护栏也就失去意义。
"""

from __future__ import annotations

#: 原话偏短阈值：quote 字数低于此值时只记 soft 提示，不拦截。
#: 提示文案随此常量自动生成，避免改了阈值忘了改文案。
QUOTE_MIN_CHARS = 8

#: 质量分 draft 线：quality_score 低于此值判 draft（不合格）。
#: validate 的 status 推导与 quality_feedback 的 draft 统计必须共用这一个值。
DRAFT_THRESHOLD = 60

#: 每个降级项扣多少分：quality_score = 100 − DOWNGRADE_PENALTY × 降级项数。
DOWNGRADE_PENALTY = 15.0
