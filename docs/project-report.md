# Travel Personal Agent 项目报告

> 当前版本：0.18.x · 生产模型：`qwen3.7-flash` · RAG：`BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3`

## 1. 项目定位

Travel Personal Agent 是一个面向真实差旅场景的企业级个人助手 Agent。系统围绕长期差旅工作区、预算核算、天气查询、政策检索、酒店比较、行程规划和酒店偏好记忆提供可审计的多轮任务执行能力。

项目的核心目标是让每次 Agent 执行都具备明确的输入边界、工具权限、证据来源、幂等语义、版本约束和可回放结果。

## 2. 架构摘要

### 2.1 请求与执行

- FastAPI 提供 `/api/v1/trips`、`/api/v1/plans`、`/api/v1/chat`、`/api/v1/skills` 和 `/api/v1/ask`。
- Planner 使用显式字段提取、依赖感知 DAG 和有限重试执行多意图任务。
- Registry 统一管理 Skill 的输入模型、输出模型、权限、超时和依赖关系。
- Journal 保存用户可见的版本化回执，并实现幂等键、乐观版本和历史回放。
- Trip Workspace 保存一次差旅的上下文、生命周期状态和追加事件，`trip_id` 会绑定后续计划并继承城市、日期、预算与排程信息。
- 工作区状态使用受控状态迁移和 `expected_version` 乐观锁，事件按序号追加并按 owner 隔离。
- Travel Memory Store 只接受显式同意的记忆写入，支持来源、作用域、有效期、版本和撤销事件。计划记录本轮读取的记忆快照，模型输出没有直接写权限。
- Quality Evaluation 基线统一评分任务状态、意图、工具轨迹、证据引用、记忆快照、可靠性断言、延迟和成本，并生成 JSON、Markdown 和发布门禁。
- Agent Console v1 作为独立 Web 交互层，通过 Nginx 同源代理访问 API，提供 token 登录、差旅对话、任务时间线、政策证据、记忆上下文和 durable 事件展示。前端不保存密码，不直接写记忆，也不执行预订或支付。
- Durable execution 在显式开启时为每个计划请求创建独立运行记录，使用 PostgreSQL 租约、fencing token、checkpoint、单调事件序列和跨进程 Worker 接管。
- 异步请求的重放载荷使用 Fernet 加密持久化，Worker 心跳续租，进程崩溃后由其他实例从 `READY` 或 `RETRY` 继续执行。
- 执行控制面提供状态查询、事件断点读取和 owner-scoped 取消接口，幂等重放不会创建孤儿 durable run。
- 异步执行入口提供后台任务提交、SSE 事件流和优雅关闭，长任务可以与 HTTP 请求生命周期分离。

### 2.2 数据边界

| 数据 | 存储 | 作用 |
| --- | --- | --- |
| 计划回执和幂等记录 | SQLite 或 PostgreSQL Journal | 用户可见事实来源 |
| 差旅工作区和生命周期事件 | SQLite 或 PostgreSQL | 长期差旅上下文与审计 |
| 差旅长期记忆和撤销事件 | SQLite 或 PostgreSQL | 显式同意的可过期个人记忆 |
| 长期酒店偏好 | PostgreSQL | 跨会话偏好 |
| 偏好缓存 | Redis | TTL 缓存与回填 |
| Durable run、事件和 checkpoint | PostgreSQL | 恢复、接管和审计 |
| 原始提示词和完整模型响应 | 请求载荷加密后进入 durable 表，完整模型响应不进入 durable 表 | 支持恢复，同时避免明文写入恢复日志 |

### 2.3 模型与检索

- 主模型使用 `qwen3.7-flash`，通过 AgentScope 结构化输出完成有限范围的字段提取和工具选择。
- 生产 RAG 固定使用 `BAAI/bge-m3` 作为嵌入模型，使用 `BAAI/bge-reranker-v2-m3` 作为重排模型。
- Qwen3 Embedding/Reranker 仅作为离线候选，不作为当前生产配置。
- 检索回答必须绑定证据和引用。缺少证据时进入拒答或补充信息路径。

## 3. 工程可靠性

- 外部模型和工具调用在数据库事务之外执行。
- 同一幂等键重放返回同一回执，同键异内容返回 409。
- 旧版本修改通过 `expected_version` 拒绝，避免覆盖新状态。
- Durable worker 失去租约后不能提交迟到结果，接管 Worker 通过 fencing token 获得新执行权。
- checkpoint 只接受递增 attempt，旧结果不能覆盖新结果。
- `TRAVEL_DURABLE_EXECUTION` 默认关闭，生产启用需要先完成故障演练。
- `TRAVEL_EXECUTION_KEY` 必须在所有 Worker 间保持一致，密钥轮换需要排空旧任务并重新配置。
- Trip Workspace 当前提供差旅上下文和生命周期管理，预订、支付、取消和外部订单状态仍需接入具备幂等回调的供应商接口。
- 长期记忆当前提供通用事实存储和快照审计，自动从自然语言中提取并写入记忆仍保持关闭，避免模型隐式学习用户偏好。
- 每个 Run 具备工具次数和总运行时间预算，供应商连续可重试失败会触发短时熔断。

## 4. 已完成的实测验收

### 4.1 自动化回归

最新 cloud check 结果为：

```text
415 passed, 1 deselected
```

Uvicorn 重启、鉴权、PostgreSQL、Redis、回执重放和 lexical retrieval 均通过。唯一 deselected 用例是历史本地模型推理用例，当前项目不部署本地模型。

### 4.2 政策和 RAG 回归

- 政策案例 30 条，22 条可回答，8 条负例全部正确拒答。
- `degradations: 0`。
- RAG 开发集 26 条问题全部回答通过，14 条负例全部正确拒答。
- 证据引用 39/39 正确，verbatim support 39/39。
- BM25 首轮 Recall@4 为 `0.7436`，补检后 26/26 找齐证据。

### 4.3 Durable recovery drill

恢复演练输出的事件链为：

```text
READY → RUNNING → RETRY → RUNNING → DONE
```

租约过期、迟到 Worker 拒绝、fencing token 递增、checkpoint 持久化、单调事件序列和终态完成均通过。


### 4.5 1000 条全量 Dev 与 Durable 回归

v8 Dev 集在启用 durable execution 的真实服务上分批执行，覆盖 500 个双轮 session，共 1000 条 case。结果如下：

| 指标 | 结果 |
| --- | ---: |
| 执行 / 总量 | 1000 / 1000 |
| 通过 | 1000 |
| 通过率 | 100% |
| 状态准确率 | 100% |
| 意图准确率 | 100% |
| 工具 Precision / Recall / F1 | 100% / 100% / 100% |
| 引用 Precision / Recall | 100% / 100% |
| 延迟 P50 / P95 | 151 ms / 1.33 s |

Durable 断言全部通过。checkpoint 持久化 71/71，fencing token 递增 71/71，幂等 142/142，owner 隔离 71/71，重放 71/71，旧版本拒绝 71/71，终态完成 71/71。评测门禁全部通过。

v8 额外覆盖了跨越 2026-12-31 政策有效期的杭州住宿行程。服务正确返回无完整证据的 PARTIAL，评测集同步将这类场景标注为无证据 PARTIAL，并加入回归测试。重新执行边界样本后，1000 条全量 Dev case 全部通过，避免把安全拒答误判为质量失败。

### 4.4 BGE 生产候选对照

此前离线对照中，BGE/BGE 的 Dense Recall@4 为 `0.9744`，Rerank Recall@4 为 `0.9487`，Rerank MRR 为 `0.9295`，nDCG@4 为 `0.9325`。最终答案 26/26 通过，负例拒答 14/14 通过。

## 5. 当前限制

- Durable execution 当前覆盖计划请求边界，工具节点级 checkpoint 仍需单独设计。
- 当前跨进程接管依赖 PostgreSQL 轮询和租约，尚未拆分独立消息队列，也未实现工具节点级 checkpoint。
- 自动化恢复演练使用临时 PostgreSQL，生产启用前还需要维护窗口和真实备份恢复验证。
- 当前评测集以合成和规则冻结样本为主，尚未形成经过人工复核的黄金数据集。
- 在线长期仪表盘和跨版本趋势存储仍需在质量评分器稳定后接入，当前已能生成单次 JSON 和 Markdown 报告。
- v0.18.2 已加入统一质量评分器、门禁基础设施和可复现 Dev 集，黄金数据集的最终规模、标注规范和人工仲裁流程将在单独讨论后冻结。

## 6. 后续评测计划

黄金数据集将在单独讨论后冻结，计划包含以下维度：

- 任务可回答性和正确拒答
- 意图识别与字段抽取
- 工具选择、参数正确性和调用顺序
- RAG 证据召回、重排、引用精度和证据完整性
- 多轮状态、记忆范围和权限隔离
- 幂等、并发、恢复和人工复核路径
- 延迟、成本、失败率和降级行为

冻结后再生成开发集、验证集、测试集和隐藏集，并把每次模型、检索器、Prompt 或工具变更绑定到同一份评测报告。

## 7. 发布结论

当前版本已经具备稳定单机部署、可审计任务回执、可验证的 RAG 质量和 durable recovery 原型。v0.18.2 提供了 1000 条、500 个双轮 session 的可复现 Dev 集和可审计 manifest，并完成 1000/1000 全量 durable 回归，用于开发回归。生产 durable 开关仍保持关闭，下一阶段应先完成真实环境的故障注入、备份恢复和成本观测，再决定是否开放 active 模式。人工复核的 Golden、Validation 和 Hidden 集仍需按标注协议单独冻结。
