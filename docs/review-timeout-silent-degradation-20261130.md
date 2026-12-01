# 2026-11-29 星网渔业运行问题复盘与审阅超时定位

本文复盘 `outputs/research/proj-mx1x41ku90r9` 下最新一次完整运行（`请研究中国星网系统的建设将给中国沿海渔业_20261129_221231_8e2c`）暴露的问题，并对照 11-10 以来的历史运行定位审阅超时的真实原因。本文只做诊断，未改动任何代码；修复建议见末节，待确认后实施。

## 运行与配置快照

| 项 | 值 |
|---|---|
| 运行时间 | 2026-11-29 14:12:41Z → 15:17:59Z（本地 22:12–23:17，65 min 18 s） |
| 规模 | 16 轮、22 个任务、135 次模型调用、60 次工具调用 |
| 费用 | $0.941683（deepseek-v4-flash + Pro/moonshotai/Kimi-K2.6） |
| 稿件 | v3：8 节 / 90 段 / 20,008 字 / 26,272 字符；PDF 20 页，LaTeX 0 错误 |
| 交付 | 等级「研究备忘录」，accepted=false，7 条 blocking，三道门槛全部未通过 |
| 审阅 | 上一版有有效语义审阅（score 71，major_revision）；**最新版未审阅**（unreviewed，score 0） |
| 审阅模型 | `.env`：`REVIEWER_MODEL=Pro/moonshotai/Kimi-K2.6`、`REVIEWER_BASE_URL=https://api.siliconflow.cn/v1`、`KIMI_DISABLE_THINKING=1` |
| 预算 | `src/config.py` `LLM_TIMEOUT=300.0`；`src/agents/protocol.py:226` `max_wall_seconds: float = Field(default=600., gt=0)` |

## 问题清单

### P0-1 审阅模型别名失效后静默降级，「跑通」不等于「审过」

现象：11-28 10:04 与 11-29 20:53 两次运行都正常结束，但 `review-attempt.json` 是 `decision="unreviewed"`、`score=0`、`semantic_reviewed=false`。

证据：

- 11-28 10:04（`..._20261128_100435_7e94`）：审阅出现 `OpenAIConnectionError: Connection error.` 与 429 `Your credit balance is running low for account <org-2a094e4802c14b6296390d9216698f46>`。
- 11-29 20:53（`..._20261129_205317_7ff2`）：两次 `400 {"code":20012,"message":"Model does not exist. Please check it carefully."}`，成功调用 0 次。
- 用当前 key 实测：`https://api.moonshot.cn/v1/models` → 401 `Invalid Authentication`；`https://api.siliconflow.cn/v1/models` → 200、93 个模型，Kimi 只有 `Pro/moonshotai/Kimi-K2.6` 与 `moonshotai/Kimi-K2.7-Code`。说明该 key 一直是 SiliconFlow 的，`kimi-k2.6` 是它当时还支持的短别名，后被下架。

机制：`src/agents/review.py:237` 用 `except Exception` 包住审阅调用，异常只写入 `parse_note`，随后走零 LLM 的确定性检查继续。因此配置错不会让运行失败，只会让跨模型审阅悄悄消失。

风险：这类降级在日志里只表现为一条普通错误事件，dashboard 的「审阅」一栏看不出差异；历史通过率因此不可比较。

### P0-2 审阅墙钟预算不足，最新稿落在「未审阅」

证据（三次审阅任务的调用间隔，单位秒）：

| 任务 | 工具阶段 | 主审阅 | 复核 | 结果 |
|---|---|---|---|---|
| task-1ad3b138（v1） | 7.1 / 6.8 / 3.6 | 179.9 | 229.7 | completed，5 次调用，430 s |
| task-a5ed1276（v2） | 8.1 / 3.5 / 3.6 | **300 超时** | 258.5（compact 重试）→ 复核仅 20 s 被切断 | completed，4 次调用，600 s 到顶 |
| task-90fa445e（v3） | 12.2 / 8.4 / 4.5 | **300 超时** | 273 s 未完成 | partial，`TaskDeadlineExceeded` |

`review_timeout_retry` 出现 2 次（15:02:36、15:13:23），`llm_timeout` / `llm_error` 各 3 次。

机制：`src/agents/review.py:243-244` 在 `ModelCallTimeout` 后用 `_review_prompt(context, compact=True)` 重试一次；`:262` 在确定性一致性冲突存在时（`:258` 的 `contradictions` 非空）还会再发一次「待复核审阅草案」调用。工具阶段约 20 s + 主审阅 180–300 s + 复核 230 s ≈ 430–520 s，紧贴 600 s 墙；一旦主审阅碰到 300 s 上限，重试叠加就必然越界。

对比：11-17、11-20、11-27 三次运行的主审阅为 118–246 s、复核 118–160 s，单任务 130–362 s，尚有余量。历史运行里审阅也偶发 429 余额告警（11-13 `ee2c`、11-15 `85e3` 各 1 次），被 `review.py:237` 吞掉后继续，所以没有变成可见故障；真正紧的是单次 300 s 与 600 s 墙这两个数字本身——主审阅已经摸到 246 s。

补充事实：稿件没有变大。11-17 的 `manuscript-draft.md` 是 30,092 字符，本次是 26,272 字符，所以「内容变多导致超时」不成立。

### P0-3 未审阅被正确判为阻断项，但后果被放大

`progress.json` 的 delivery blocking 共 7 条：结论受阻 `clm-1b00776f6d0c`；未关闭义务 `obl-ffaa4a423f59` 结论写入正文；没有任何已确定结论；研究有效性门槛未通过；未核验结论 `clm-40983847ac8c` 被写成已证明；尚未尝试编译 `.tex`；最后一版未审阅。theory / delivery / publication 三闸全 false，`stop_reason` 为「任务墙钟预算耗尽」。

这是设计上的正确行为（没有语义审阅不得当成品交付），但叠加 P0-2 后，一次审阅超时就使整轮结果降级为备忘录。也就是说：审阅的可靠性直接决定交付等级。

### P1-1 证据通道受限（429 / 超时 / 主机推迟）

`http_rate_limited` 9 次（semanticscholar，`retry_after_seconds=60`，动作为 skip_host）、`http_host_deferred` 16 次、`network_error` 8 次（ReadTimeout：www.ygxb.ac.cn、doi.org、api.crossref.org；ConnectError：api.openalex.org、api.crossref.org）。4 个 evidence 任务各耗时 4.3–5.4 min，每任务可用来源 7–11/12，仅摘要 6–16 条。

后果：证据基数偏薄，`unresolved.md` 记下 94 条「其他缺口」（星网功能配置、频段、覆盖、时序、商业模式、AIS/IoT 载荷、渔业统计口径、资费与采纳率等），以及 6 条未确认正式出版来源。

### P1-2 结论链受阻

- `clm-1b00776f6d0c`：Z3 判定 unsupported，`closed=false`，结论「若净收益增量为正则收益增量大于成本增量」无法闭合。
- `clm-40983847ac8c`：两次 sympy 验证通过，但仍被判为「被写成已完成证明」——正文表述与验证状态不一致。
- 候选 `clm-7cd45107e8ff` 被 pydantic 拒绝：`域 'k' 的域 'Real（覆盖/取证能力乘数，相对基线标准化，k>=0）'`（把中文说明写进了域名）。

### P1-3 建模任务 blocked 与 schema 修复

`model_schema_repair` 触发 3 次（候选数 6 / 2 / 3）；1 个 modeling 任务 blocked（0 个可提交候选、10 处忠实度待核）。`gaps.json` 里 `p*D-c>=0` 与 `p<c/D` 的约束不可满足，被作为空真命题排除（这一点是正确的）。

### P2-1 审阅 issue 重复登记

`review_issue.json` 17 条（13 open / 4 resolved；major 9、minor 6、advisory 2；citation 6、science 3、fidelity 3、readability 3、completeness 2）。同一问题在 v2 被重新登记为新 ID（如 `review-ff3f7c5e8ee2`、`review-13ad196f9bfa`），使「问题数 12→6→1」的收敛曲线不可直接采信。

### P2-2 变更提案与问题数量失衡

全程 `change_proposed` 246 次，而实际 open 问题 13 条，单轮改写在 15 次以上，修补成本高且难以审阅。

### P2-3 新颖性检索未开展

`novelty_review.md` 仅 70 字节：「未开展新颖性检索; 不得宣称原创」。研究备忘录因此不能声明新颖性，这属于流程缺口而非本次故障。

## 根因

1. **供应商侧别名下架**：SiliconFlow 撤掉 `kimi-k2.6` 短名，配置未跟着改，审阅调用从「真跑」变成「必失败」。
2. **失败被吞**：`review.py:237` 的宽泛 `except` 把配置错误降级为「少一次 LLM 审阅」，运行照常结束，问题被推迟到交付阶段才发现。
3. **预算贴边**：`LLM_TIMEOUT` 默认 300 自 8-21 起未改，`max_wall_seconds=600` 自 11-14 起未改；但 11-28 的 review.py 改动（+227 行）把审阅材料变大（`previous_issues` 从 `[:24]` 改成全部、以已发布稿件做 grounding），单次调用从 120–180 s 抬到 180–300 s，一次重试就撑爆 600 s。
4. **无启动自检**：配置里的模型名只在使用时才校验，别名失效要等跑到审阅阶段才暴露。

## 修复建议（待确认）

优先级从高到低：

1. **review 角色单独墙钟**：`src/agents/supervisor.py:638` 目前对所有角色统一发 `TaskBudget()`（600 s）。给 review 传 1,200–1,800 s，`LLM_TIMEOUT` 提到 420 s，使「主审阅 + 复核」在单任务内可完成。
2. **审阅材料裁剪**：`src/agents/review.py` 的 `_review_materials` 恢复 `previous_issues` 上限（如 16 条），claims / models 只送被引用子集，正文按章节预算截断而非全文直塞。
3. **降级可观测**：`review.py:237` 的 `except` 改为记录 warning 级事件并写入 run audit（含异常类型与模型名），让「审阅未执行」在事件流里显式可见，而不是只体现在 `parse_note`。
4. **启动自检模型**：初始化时用 `/models` 校验 `REVIEWER_MODEL` 是否存在，不存在直接报错退出，避免 400 被吞。
5. **429 冷却跨任务共享**：把 `http_rate_limited` 的冷却窗口提到进程级，减少 16 次主机推迟与 9 次限流的重复付出。
6. **domain 校验前置**：`formal_spec` 的 domain 只允许 `Real` / `Int`，中文说明改到 `description` 字段，避免 pydantic 拒单。

验证方式建议：修完后重跑同一提示，检查 `review-attempt.json` 的 `semantic_reviewed=true`、`current=true`，审阅单任务耗时 < 墙钟，且 `stop_reason` 不再出现「墙钟预算耗尽」。

## 证据索引

- 运行目录：`E:\AIR\outputs\research\proj-mx1x41ku90r9\请研究中国星网系统的建设将给中国沿海渔业_20261129_221231_8e2c`
- 事件流：`progress/events.jsonl`（1293 行）
- 审阅记录：`progress/review_issue.json`、`progress/review-attempt.json`
- 交付状态：`progress/progress.json` 的 `run_finished.delivery`
- 缺口清单：`snap-b6d130f3/unresolved.md`、`gaps.json`、`novelty_review.md`
- 历史对照运行：`..._20261117_223849_33f9`、`..._20261120_211720_1f54`、`..._20261127_223035_0f6a`、`..._20261128_082013_c6de`、`..._20261128_100435_7e94`、`..._20261129_205317_7ff2`
