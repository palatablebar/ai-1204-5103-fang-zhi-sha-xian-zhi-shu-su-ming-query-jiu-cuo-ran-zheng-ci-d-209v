> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 纺织纱线支数俗名查询纠错与染整词典灰度生效 (`yarn_spec_query`)

面向面辅料采购搜索场景的纯 Python 3.11 标准库后端服务。将混杂英支（Ne/S）、公支（Nm）、旦尼尔（D）、特克斯（Tex）及方言俗名的采购搜索词解析为字符级对齐的支数规格，执行混纺比例规范化与束搜索改写图生成，结合 SQLite WAL 染整词典灰度版本执行禁用偶氮染料拦截、温度缩放意图校准拒识与台账持久化。

## 架构与模块划分

系统由 7 个物理隔离的领域子包与统一 SQLite WAL 持久层构成（严格无环依赖图）：

1. `count_parser`（M1）：混合支数（Ne/Nm/D/Tex、股数、长丝孔数）解析、统一 Tex 换算、包芯复丝 `+` 多段归并总特数、随归并成分切换的纤维联动换算基准与原文字符级 Offset 对齐。
2. `fiber_blend_canon`（M2）：混纺成分比例守恒校验与有界束搜索改写 DAG 生成（自动去重与预算剪枝），并向 M1 换算导出归并成分纤维权重。
3. `dye_vocab_registry`（M3）：SQLite WAL 染整词典快照加载、组合摘要（版本 + 载荷哈希 + 策略哈希）缓存失效控制。
4. `azo_ban_filter`（M4）：GB 18401 / OEKO-TEX 禁用偶氮染料与色牢度下限的多规则确定性优先级拦截及 UTC 左闭右开生效窗检查。
5. `blend_intent_scorer`（M5）：Max-Shift 数值稳定 LogSumExp / Softmax 意图打分、温度缩放校准、平票/低置信/高熵拒识与 ECE 评估。
6. `gray_edition_switch`（M6）：词典稳定版/灰度版哈希分桶路由、SQLite `BEGIN IMMEDIATE` 乐观锁 CAS 切流/晋升/回滚与陈旧更新拒绝。
7. `textile_trace_store`（M7）：全链路改写决策、禁用染料阻断单与退化标记的 WAL 台账持久化、防篡改校验及原子 JSON 报告导出。

## 本地运行（零第三方依赖）

要求 Python 3.11+（无需 `pip` 或任何外部依赖）：

```bash
# 运行完整单元测试与端到端集成测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准采购查询与灰度晋升演示（输出结构化 JSON）
PYTHONPATH=src python3 -m yarn_spec_query.cli demo

# 运行脏数据与退化边界演练（全角/零宽字符、非法比例、禁用偶氮冲突、极端 Logit）
PYTHONPATH=src python3 -m yarn_spec_query.cli degraded

# 单条查询实时改写与合规检查
PYTHONPATH=src python3 -m yarn_spec_query.cli rewrite --query "T/C 65/35 32Ne×75D 活性染"

# 启动内置 ThreadingHTTPServer 诊断 API 服务
PYTHONPATH=src python3 -m yarn_spec_query.server --host 127.0.0.1 --port 8000
```

## 容器部署

```bash
docker compose up --build
curl http://127.0.0.1:18303/healthz
curl http://127.0.0.1:18303/routes
```

## 核心文档

- 架构深度与陷阱锚点登记：[docs/DEPTH.md](docs/DEPTH.md)
- 数据契约、WAL 表结构与 HTTP/CLI 接口规范：[docs/SPEC.md](docs/SPEC.md)
- 运行策略配置：[configs/yarn_dye_policy.json](configs/yarn_dye_policy.json)
