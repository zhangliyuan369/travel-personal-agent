# 可恢复执行内核

[架构决策](adr/002-execution.md) · [执行状态机](../backend/src/travel/execution.py) · [PostgreSQL 仓储](../backend/src/travel/durable_store.py) · [故障注入测试](../tests/test_execution.py)

## 当前增量

状态机定义 `READY`、`RUNNING`、`RETRY`、`WAITING`、`RECONCILE`、`DONE`、`REVIEW` 和 `CANCELLED`。Planner 已支持通过 `TRAVEL_DURABLE_EXECUTION=active` 启用 PostgreSQL 租约和 fencing token。默认值仍为 `off`，便于先在影子环境完成故障演练，再切换生产流量。

一次 `/api/v1/plans` 请求会创建独立 durable run，领取短租约，完成现有 Planner 和 Journal 提交后写入受控 checkpoint，再记录 `DONE`、`WAITING` 或 `REVIEW`。异常会记录 `RETRY`，原始提示词和完整响应不会以明文进入 durable 表。异步请求的最小重放载荷保存于 `travel_execution_requests`，使用 `TRAVEL_EXECUTION_KEY` 进行 Fernet 加密，服务重启后由任意健康 API Worker 解密并恢复执行。Journal 仍是用户可见回执的事实来源，durable 表承担恢复、接管和审计职责。

启用后，客户端可以使用 `/api/v1/executions/{run_id}` 查询状态，使用 `/events?after=N` 断点读取事件，并通过 `POST /cancel` 请求取消。接口按服务端 owner 隔离，durable 未启用时统一返回 503。计划回执中的 `durable_run_id` 用于关联控制面记录。

异步入口 `POST /api/v1/executions` 接受同一份 `PlanTurn` 和 `Idempotency-Key`，立即返回 durable run，后台任务继续执行。客户端可以连接 `/events/stream?after=N` 接收 SSE 事件，断线后使用事件序号续读。每个 Worker 通过 PostgreSQL `SKIP LOCKED` 领取任务，租约由心跳续期，进程退出时运行中的任务会在租约过期后被其他 Worker 接管。相同 owner 和幂等键只允许一个指纹，竞争写入会返回冲突，避免并发重复执行。

核心不变量如下。

- 每次领取都会递增 fencing token
- Worker 提交检查点必须同时满足租约所有者、token 和租约有效期
- 租约过期后，迟到 Worker 不能提交结果
- 检查点 attempt 只能递增，旧结果不能覆盖新结果
- 取消任务会递增 token，并清除现有租约
- 事件序号在单个运行内严格递增
- 检查点只保存摘要、受控结果引用和摘要哈希，不保存原始提示词
- 请求重放载荷必须使用稳定的 `TRAVEL_EXECUTION_KEY` 加密，密钥变更前需先完成旧任务排空或迁移

## 已验证

5 个纯状态机测试覆盖租约过期、Worker 接管、迟到提交、取消任务、检查点乱序和非法状态迁移。2 个临时 PostgreSQL 测试覆盖 `SKIP LOCKED` 领取、reaper 接管、fencing token、检查点保存、事件读取和取消租约。Planner 集成测试覆盖成功 checkpoint、终态写入和异常转 `RETRY`。

`python -m evals.durable_recovery` 可以在隔离 PostgreSQL 上重复执行租约过期、迟到提交、Worker 接管、checkpoint 保存和终态校验，并输出机器可读摘要。启用 active 模式前生成一次 Fernet 密钥并写入密钥管理系统，再在维护窗口做断电、重复提交和密钥恢复演练。当前实现覆盖计划请求边界，工具节点级 checkpoint 仍需独立的数据契约和回放策略，暂不引入额外工作流框架。
