（出处：`backend/app/services/three_layer/prompts/tl5.py:27-35`）

通用要求：
- 每类 2~4 条高质量积木，宁缺毋滥；重复套路合并为一条。
- 所有枚举字段（hook_type / position / topic_type / value_type / copy_type / rhetoric / category /
  abstraction_level）必须从上面给出的取值里逐字选择，不得自造新值，也不得照抄字段说明文字。
- sentence_pattern 必须是从原片抽象出的句式骨架（含 [变量] 占位），不得直接复制整句原话；
  quote 才是原片原话，两者不要写成一模一样。
- mechanism / usage_steps 禁止画面照搬（不得复述 raw_shot 的画面描述），禁止只写功能标签。
- source_line_no 必须是真实行号，服务端据此写溯源表 ref_element_source（无源不得输出）。
- code 全小写、三段式，如 topic.pain.office_anxiety / method.struct.conclusion_first。

（出处：`backend/app/services/three_layer/prompts/tl5.py:56-60`）

- 【输出前必做字数与深度自检】mechanism < 60 字、imagination < 50 字、或命中套话
  （"激发好奇/引发共鸣/吸引注意"且未点名具体机制；"迁移到其他领域"类场景置换）即为不合格，
  必须按上面的四要素/三要素扩写后再输出，宁可 80 字也不要 28 字。
- usage_steps（手法库）≥30 字，步骤化，合格="先抛出反常识结论 → 再逐条拆解依据 → 然后用括号句
  回扣主题，每步说清观众注意力的变化"；不合格="讲结论/铺垫/展开"这类标签式短句。
