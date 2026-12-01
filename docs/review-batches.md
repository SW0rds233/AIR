# 分批审阅与恢复

长稿正文超过两个批次窗口（默认每批 6000 字符），或原审阅提示超过 24000 字符时，审阅自动分批；小稿保持原流程。正文按章节和块顺序分组，超长块按无遗漏字符窗口分开。标题、摘要和同时存在的正文/公式/结构化数据均计入覆盖。原稿引用编号保持不变。

每个正文窗口必须交回带当前原句锚点的 `consistency_digest`。正文完成后，将全部未关闭历史问题完整分组，逐条核查；随后使用全部正文摘要做跨章节一致性复核。摘要较长时比较每对摘要组，不会仅保留开头若干章节。跨章节复核是摘要辅助的语义审阅，不是对所有原文逐字同时比较的数学保证。

每批只在既有原文定位、元数据、日期、分项评分检查通过，并满足该批覆盖要求后保存检查点。模型失败、无效摘要或超大关联材料不会标记完成。单批提示超过 28000 字符时停止并说明原因，不能通过截断历史意见或引用材料伪造完成。

`AgentRuntime.review_checkpoint_service()` 使用 ResearchStore 的 `review_checkpoint` 对象保存操作进度；它不提交科研结论。键包含 problem/run、精确稿件身份与正文、证据/模型/验证/历史问题、审阅政策以及批次范围。当前检查点 schema 为 `grounded-review-batches/v2`，拒绝复用未覆盖标题摘要的旧检查点。任一相关输入变化都会失效。相同输入续跑复用已完成范围；未完成范围重试。中途返回的审阅不关闭历史问题、不派发正文改写。

只有全部正文、历史问题和全局批次完成，才允许产生独立语义审阅完成状态。最终报告仍经过现有审阅规则，六类分项先取各批最低分，再应用去重后的定位问题扣分上限；不会平均掉关键批次的低分。

报告新增 `review_coverage`：

- `status`：`complete` 或 `incomplete`。
- `completed`、`total`：当前已完成和已生成的批次数。`followup_plan_pending=true` 时后续计划尚未形成，`total` 不是最终分母。
- `completed_batch_ids`、`pending_batch_ids`、`reused_batch_ids`、`failed_batch_ids`：可审计的范围与恢复记录。
- `aggregation`：`minimum_per_category_then_grounded_issue_deductions`。
- `cross_section_method`：`grounded_digest_comparison`。
- `signature`、`errors`：输入指纹和未完成原因。

离线回归覆盖断开后续跑、改稿/改证据失效、超长块无损覆盖、历史意见不丢弃、摘要原句核查、全局失败门禁和最低分聚合。未使用真实模型验证运行时延、摘要质量或最终论文质量。
