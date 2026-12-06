# 架构深度与工程陷阱登记

- 项目名称：纺织纱线支数俗名查询纠错与染整词典灰度生效（`yarn_spec_query`）
- 所属方向：`AI/ML - 搜索与推荐`
- 运行形态：纯后端 CLI + stdlib HTTP API（Python 3.11 零第三方依赖）
- 主业务流：面辅料采购混杂纱线支数搜索词 + SQLite WAL 染整灰度词典 -> 标准支数成分改写图 + 禁偶氮染料词条阻断单 + 校准意图决策 + 持久化审计台账

## 跨模块状态传播链

`gray_edition_switch`（M6）在 SQLite WAL 中以乐观锁 CAS 原子切换/晋升词典版本并通知 `dye_vocab_registry`（M3）失效陈旧快照与扩展缓存 -> `dye_vocab_registry`（M3）按 `(edition_id, revision_seq, payload_sha256, policy_digest)` 重载最新词汇与合规规则 -> `fiber_blend_canon`（M2）、`azo_ban_filter`（M4）与 `blend_intent_scorer`（M5）在同一活跃版本快照下执行改写图生成、禁用偶氮阻断与温度缩放打分 -> `textile_trace_store`（M7）将版本号、摘要、阻断单、改写图与防篡改校验和写入 WAL 台账并原子导出 JSON 报告。

## 功能模块

| 编号 | 模块子包 | 核心职责 | 核心文件 | 独立测试 |
| :--- | :--- | :--- | :--- | :--- |
| M1 | `count_parser` | 英支 Ne/S、公支 Nm、旦尼尔 D、特克斯 Tex 混写切分、Tex 换算、包芯复丝 `+` 多段归并总特数、纤维联动换算基准切换与原文字符级 Offset 对齐 | `src/yarn_spec_query/count_parser/contracts.py`, `src/yarn_spec_query/count_parser/span_tokenizer.py`, `src/yarn_spec_query/count_parser/service.py` | `tests/test_count_parser.py` |
| M2 | `fiber_blend_canon` | 混纺成分比例守恒校验与有界束搜索改写 DAG 生成（状态去重、编辑预算剪枝） | `src/yarn_spec_query/fiber_blend_canon/contracts.py`, `src/yarn_spec_query/fiber_blend_canon/beam_rewriter.py`, `src/yarn_spec_query/fiber_blend_canon/service.py` | `tests/test_fiber_blend_canon.py` |
| M3 | `dye_vocab_registry` | SQLite WAL 染整词典快照加载、组合摘要校验与扩展缓存失效控制 | `src/yarn_spec_query/dye_vocab_registry/contracts.py`, `src/yarn_spec_query/dye_vocab_registry/snapshot_cache.py`, `src/yarn_spec_query/dye_vocab_registry/service.py` | `tests/test_dye_vocab_registry.py` |
| M4 | `azo_ban_filter` | 禁用偶氮染料与色牢度下限多规则确定性优先级拦截及 UTC 左闭右开生效窗检查 | `src/yarn_spec_query/azo_ban_filter/contracts.py`, `src/yarn_spec_query/azo_ban_filter/compliance_gate.py`, `src/yarn_spec_query/azo_ban_filter/service.py` | `tests/test_azo_ban_filter.py` |
| M5 | `blend_intent_scorer` | 数值稳定 LogSumExp / Softmax 意图打分、温度缩放校准、平票/低置信拒识与 ECE 评估 | `src/yarn_spec_query/blend_intent_scorer/contracts.py`, `src/yarn_spec_query/blend_intent_scorer/calibrated_ranker.py`, `src/yarn_spec_query/blend_intent_scorer/service.py` | `tests/test_blend_intent_scorer.py` |
| M6 | `gray_edition_switch` | 词典灰度/稳定版本哈希分桶路由、SQLite `BEGIN IMMEDIATE` 乐观锁 CAS 切流与陈旧更新拒绝 | `src/yarn_spec_query/gray_edition_switch/contracts.py`, `src/yarn_spec_query/gray_edition_switch/edition_arbiter.py`, `src/yarn_spec_query/gray_edition_switch/service.py` | `tests/test_gray_edition_switch.py` |
| M7 | `textile_trace_store` | 改写决策与拦截证据 SQLite WAL 台账持久化、防篡改摘要校验及原子 JSON 报告导出 | `src/yarn_spec_query/textile_trace_store/contracts.py`, `src/yarn_spec_query/textile_trace_store/ledger_exporter.py`, `src/yarn_spec_query/textile_trace_store/service.py` | `tests/test_textile_trace_store.py` |

## 陷阱登记

| 陷阱编号 | 场景与反朴素风险 | 工程处理策略 | 处理位置 | 验证测试 |
| :--- | :--- | :--- | :--- | :--- |
| TRAP-19 | 禁用偶氮染料与环保白名单/色牢度预警同屏命中时，朴素首命中或列表顺序敏感会导致低优先级豁免屏蔽致癌禁用染料 | 全量匹配后按 `(non_overridable_hard_block, priority, severity_rank, rule_id)` 确定性排序，锁定 `HARD_BLOCK` 不可被 `ALLOW_OVERRIDE` 或 `WARN` 覆盖并记录被压制规则 | `src/yarn_spec_query/azo_ban_filter/compliance_gate.py:59` | `tests/test_azo_ban_filter.py::TestAzoBanFilter::test_trap_19_hard_block_cannot_be_masked_by_allow_override_or_rule_order` |
| TRAP-25 | 法规禁用词条携带 `+08:00` 与 `Z` 混合时间戳，朴素字符串比较或闭区间 `<=` 会在跨时区或到期瞬间误拦/漏拦 | 强制解析为带时区 UTC `datetime` 并拒绝无时区 naive 时间戳，严格按左闭右开 `[effective_from_utc, effective_to_utc)` 判定生效状态 | `src/yarn_spec_query/azo_ban_filter/compliance_gate.py:42` | `tests/test_azo_ban_filter.py::TestAzoBanFilter::test_trap_25_half_open_window_exact_boundaries_and_timezone_alignment` |
| TRAP-26 | 多操作员并发调整灰度流量或晋升词典版本时，朴素读改写会静默覆盖新提交导致词典回退或分流错乱 | 在 SQLite `BEGIN IMMEDIATE` 事务内执行 `WHERE slot_name = ? AND cas_version = ?` 乐观锁 CAS 更新，陈旧版本返回 `CONFLICT_STALE_CAS` 并落库审计 | `src/yarn_spec_query/gray_edition_switch/edition_arbiter.py:142` | `tests/test_gray_edition_switch.py::TestGrayEditionSwitch::test_trap_26_stale_cas_traffic_update_rejected_without_mutation` |
| TRAP-31 | 原始意图 Logit 出现极大正值（如 `1500.0`）或极小负值（如 `-1500.0`）时，直接 `math.exp` 会抛出 `OverflowError` 或全部下溢为 `0.0/0.0` | 采用 Max-Shift `stable_logsumexp` 并在对数空间计算 `exp(z_i - lse)`，对 `NaN`/`Inf` 输入返回 `REJECT_NON_FINITE` 降级决策 | `src/yarn_spec_query/blend_intent_scorer/calibrated_ranker.py:29` | `tests/test_blend_intent_scorer.py::TestBlendIntentScorer::test_trap_31_extreme_positive_and_negative_logits_stay_finite` |
| TRAP-44 | 未校准过自信分数或近乎平票的噪声查询强行输出单一改写意图，会导致采购召回大面积错配 | 引入版本温度参数 `z_i / T` 缩放，结合最低置信度、Top-2 边际差与归一化香农熵联合门控触发 `ABSTAIN` 拒识，并提供分桶 ECE 校准度量 | `src/yarn_spec_query/blend_intent_scorer/calibrated_ranker.py:159` | `tests/test_blend_intent_scorer.py::TestBlendIntentScorer::test_trap_44_temperature_scaling_calibrates_overconfident_logits_and_abstains` |
| TRAP-45 | 采购词含全角数字、`½`/`™` 等 NFKC 长度膨胀字符或零宽空格 `\u200b` 时，直接拿归一化字符串索引切原串会错位截断 | 在逐字符归一化阶段构建 `norm_to_raw` 映射表，所有提取的 `YarnCountSpan` 通过 `project_span` 投影回原文精确 `[raw_start, raw_end)` 切片 | `src/yarn_spec_query/count_parser/span_tokenizer.py:64` | `tests/test_count_parser.py::TestCountParser::test_trap_45_fullwidth_nfkc_expansion_and_zero_width_alignment` |
| TRAP-49 | 多别名混纺查询若做笛卡尔积展开会引发组合爆炸，且非法比例和（如 120% 或负数）被静默归一化会污染成分配方 | 束搜索按 `beam_width` 与 `max_edit_cost` 剪枝并对等价规范签名去重保留最优路径；严格校验 100% 比例守恒并显式标记超限/负值退化 | `src/yarn_spec_query/fiber_blend_canon/beam_rewriter.py:289` | `tests/test_fiber_blend_canon.py::TestFiberBlendCanon::test_trap_49_beam_width_and_canonical_deduplication_prevent_explosion` |
| TRAP-54 | 词典行变更、灰度切换或策略 JSON 权重修改后，仅按查询词做键的内存缓存会持续返回过期同义词与旧改写结果 | 将快照与扩展缓存绑定至 `(edition_id, revision_seq, payload_sha256, policy_digest)` 组合摘要并探测 SQLite WAL `PRAGMA data_version`，任一维度漂移即自动失效重载 | `src/yarn_spec_query/dye_vocab_registry/snapshot_cache.py:151` | `tests/test_dye_vocab_registry.py::TestDyeVocabRegistry::test_trap_54_policy_digest_change_invalidates_snapshot_and_expansion_cache` |
| TRAP-63 | 包芯复丝多段支数被孤立折算再套纯棉系数，且跨步纤维联动补全若重新分词会错乱原文 offset；词典/策略中纤维特征更新后旧换算缓存继续返回偏差数值 | `+` 连接段在归一化文本上句法归并为 `CompositeCountGroup`（总特数=各段和，offset 继承成员 span）；纤维联动换算只在既有 span 上 `dataclasses.replace` 数值字段，绝不重新分词，异常 span 不重算；换算经 M3 `cached_expansion` 绑定组合摘要（缓存键含原始查询串以防全角变体串扰），纤维特征任一漂移即作废 | `src/yarn_spec_query/count_parser/span_tokenizer.py:157`, `src/yarn_spec_query/count_parser/service.py:70`, `src/yarn_spec_query/cli.py:116` | `tests/test_count_parser.py::TestCoreSpunCompositeGrouping`, `tests/test_count_parser.py::TestFiberLinkedRecount`, `tests/test_end_to_end.py::TestEndToEndYarnSpecSystem::test_recount_cache_invalidated_when_fiber_features_update` |
