# 可恢复执行内核

[架构决策](adr/002-execution.md) · [执行状态机](../backend/src/travel/execution.py) · [PostgreSQL 仓储](../backend/src/travel/durable_store.py) · [故障注入测试](../tests/test_execution.py)

## 当前增量

本阶段先实现纯业务层协议，暂不接入现有 `/plans` 请求。状态机定义 `READY`、`RUNNING`、`RETRY`、`WAITING`、`RECONCILE`、`DONE`、`REVIEW` 和 `CANCELLED`。数据库 Worker 后续只需要把这些不变量映射到 PostgreSQL 事务。

核心不变量如下。

- 每次领取都会递增 fencing token
- Worker 提交检查点必须同时满足租约所有者、token 和租约有效期
- 租约过期后，迟到 Worker 不能提交结果
- 检查点 attempt 只能递增，旧结果不能覆盖新结果
- 取消任务会递增 token，并清除现有租约
- 事件序号在单个运行内严格递增
- 检查点只保存摘要、受控结果引用和摘要哈希，不保存原始提示词

## 已验证

5 个纯状态机测试覆盖租约过期、Worker 接管、迟到提交、取消任务、检查点乱序和非法状态迁移。2 个临时 PostgreSQL 测试覆盖 `SKIP LOCKED` 领取、reaper 接管、fencing token、检查点保存、事件读取和取消租约。当前仓储不能代替生产迁移，也没有改变线上执行路径。

下一步把任务图和现有 Planner 的提交边界映射到这些表，先做影子执行和恢复演练。完成故障演练后，再评估 `pi-durable` 或其他工作流框架的接入成本。
