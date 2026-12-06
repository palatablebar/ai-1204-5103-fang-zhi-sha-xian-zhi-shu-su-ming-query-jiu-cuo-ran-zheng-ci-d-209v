# 接口与数据契约规范 (`SPEC.md`)

## 1. 模块依赖拓扑（严格 DAG）

```text
core/dye_wal_db (SQLite WAL + atomic JSON + policy digest)
  ├── M3 dye_vocab_registry
  │     ├── M2 fiber_blend_canon  (also imports M1 contracts)
  │     ├── M4 azo_ban_filter
  │     ├── M5 blend_intent_scorer (also imports M1, M2 contracts)
  │     └── M6 gray_edition_switch (invalidates M3 cache via service facade)
  ├── M1 count_parser (leaf)
  └── M7 textile_trace_store (imports contracts of M1..M6)
```

所有跨模块调用均通过各子包 `__init__.py`、`contracts.py` 或 `service.py` 公开门面衔接，禁止直接导入兄弟模块的内部引擎实现文件。

## 2. SQLite WAL 表结构

数据库默认开启 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=5000`：

- `dictionary_editions`: 存储 `edition_id`、`edition_slot`、`revision_seq`、`status`、`temperature`、`payload_sha256`。
- `fiber_vocab_terms`: 存储每个词典版本的俗名/错别字别名 `alias`、规范纤维代号 `canonical_code`、标准名称、编辑代价 `edit_cost` 与缺省比例。
- `dye_compliance_rules`: 存储禁用偶氮染料与色牢度规则，包含 `action`（`HARD_BLOCK` / `QUARANTINE` / `ALLOW_OVERRIDE` / `WARN`）、`priority`、`non_overridable`、`min_fastness` 及 UTC 生效窗 `[effective_from, effective_to)`。
- `edition_routing_state`: 存储各槽位当前 `stable_edition_id`、`gray_edition_id`、`gray_traffic_pct` 与乐观锁版本号 `cas_version`。
- `edition_switch_audit`: 记录每次切流、晋升、回滚及 `CONFLICT_STALE_CAS` 拒绝事件。
- `query_trace_ledger`: 持久化每条查询的活跃版本、支数切分、改写图、偶氮阻断单、校准意图与防篡改 `record_sha256`。

## 3. 核心业务规则与不变量

1. **字符级 Offset 不变量（M1）**：对任意提取的 `YarnCountSpan`，必满足 `raw_query[raw_start:raw_end] == raw_surface`。
2. **混纺比例守恒（M2）**：单成分显式或默认比例合计落在 `100 ± 1.5` 内才允许按比例微调至 `100.0`；负数或超出 `[95, 105]` 一律保留原值并标注退化标记，不静默篡改。
3. **缓存摘要绑定（M3）**：`composite_digest = SHA256(edition_id | revision_seq | payload_sha256 | policy_digest)`；词典载荷或策略 JSON 任一改动必须立即驱逐关联扩展缓存。
4. **合规拦截单调性（M4）**：`non_overridable=True` 的 `HARD_BLOCK` 规则严禁被任何 `ALLOW_OVERRIDE` 或 `WARN` 屏蔽，且结果与规则存储顺序无关。
5. **数值与拒识稳定性（M5）**：任意有限浮点 Logit（含 `±1500`）经 Max-Shift Softmax 后概率全部有限且和为 `1.0 ± 1e-9`；低于置信度/边际阈值或超过熵上限时必须输出 `abstained=True` 且 `selected_intent=None`。
6. **并发切流安全性（M6）**：乐观锁 `expected_cas_version` 与当前 `cas_version` 不一致时，路由表零变更并返回 HTTP 409 / `CONFLICT_STALE_CAS`。
7. **报告写入原子性（M7）**：JSON 导出先写入目标目录临时文件并执行 `flush + os.fsync`，最后经 `os.replace` 原子替换目标路径。

## 4. CLI 子命令

| 命令 | 说明 |
| :--- | :--- |
| `python3 -m yarn_spec_query.cli demo` | 运行正常采购样例、执行灰度晋升与陈旧 CAS 拒绝演练并输出 JSON |
| `python3 -m yarn_spec_query.cli degraded` | 运行脏数据与退化场景样例（全角/零宽/超限比例/偶氮冲突/极端 Logit） |
| `python3 -m yarn_spec_query.cli rewrite --query "..."` | 对单条搜索词执行 M1..M7 全链路解析与落库 |
| `python3 -m yarn_spec_query.cli promote-gray --db ... --expected-cas N` | 以乐观锁晋升当前灰度词典至稳定版 |
| `python3 -m yarn_spec_query.cli export-report --db ... --output ...` | 原子导出台账 JSON 报告及完整性校验结果 |

## 5. HTTP 诊断 API

服务监听 `--host` / `--port`（容器映射 `18303:8000`）：

- `GET /healthz`：健康检查、WAL 状态、路由状态与缓存遥测。
- `GET /routes`：返回全部 API 路由清单。
- `GET /api/editions`：查询词典版本清单、路由配置、缓存计数与切流审计。
- `GET /api/traces`、`GET /api/traces/<trace_id>`：分页查询台账汇总、单条证据与 SHA-256 完整性验真。
- `POST /api/count/parse`：M1 独立支数解析。
- `POST /api/query/rewrite`：M1..M7 全链路查询纠错、偶氮阻断、校准打分与台账落库。
- `POST /api/compliance/inspect`：M4 独立禁用偶氮染料与生效窗检查。
- `POST /api/intent/score`：M5 独立 Logit 数值稳定校准与拒识接口。
- `POST /api/edition/gray-traffic`、`POST /api/edition/promote`、`POST /api/edition/rollback`：M6 乐观锁 CAS 版本切换接口（陈旧 CAS 返回 `409 Conflict`）。
- `POST /api/report/export`：M7 原子 JSON 报告导出。
