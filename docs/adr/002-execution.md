# ADR 002 · 从已提交回执演进到可恢复执行

**状态**　已提交回执与版本冲突控制已实现。以下任务队列、租约、检查点、事件重连和副作用台账是提案。[架构基线](../architecture-v3.md)

## 哪一刻算成功

当前 [Planner](../../backend/src/travel/planning.py) 先检查回执与期望版本，在写事务之外运行模型和工具，随后 [Journal](../../backend/src/travel/runs.py) 在提交时重新检查。进程内按请求键分组加锁，PostgreSQL 路径增加按用户和接口的事务锁，数据库唯一约束兜底。

| 中断位置 | 现在 | 目标 |
| --- | --- | --- |
| 回执已落库，客户端未收到 | 原键和原内容重放同一回执 | 保持，回读还须重新授权 |
| 一批工具已完成，最终回执未提交 | 重试可能重做已完成工作 | 已落检查点的节点按授权、有效期和版本复用 |
| 模型已响应，解析进程退出 | 可能重新推理 | 落库的模型结构化响应可重新解析。响应未存且服务方无幂等接口时可能重复计费 |
| 外部系统已处理，调用端超时 | 当前工具以只读为主 | 将未知效果单独挂起，凭外部操作号对账，无法核实时转人工 |

## 目标协议

同一镜像两种进程角色，API 接单，Worker 执行。保留同步短查询。迁移到 PostgreSQL 并验证后再开放可恢复路径。先用单一数据库队列。只有需要将已提交事件投递到独立系统时，再增加事务 Outbox 和幂等消费者。

| 对象 | 主键或唯一约束 | 不变量 |
| --- | --- | --- |
| 请求 | owner、接口、幂等键 | 同键同指纹返回同一运行号或原回执，同键异参 409。先查键再校验旧版本 |
| 运行与轮次 | owner、run_id、turn_version | 提交新一轮需比较当前版本。在途同版本修改先返回冲突或要求取消，不能覆盖当前执行 |
| 图修订 | run_id、turn_version、revision | 一次规划对应一个不可变修订。修复后旧修订失去发布资格 |
| 节点尝试 | 轮次、修订、node_id、attempt | 领取使用短事务，保存 lease_until 与递增 fencing_token。远程调用不持有数据库锁 |
| 检查点 | 节点、阶段、输入摘要、逻辑请求号 | 存脱敏输入引用、调用状态、受控结果、校验版本与过期时间。禁止将原始提示词、密钥或敏感正文写进可观测平台 |
| 外部操作 | 租户、业务操作号、确认版本 | 预订等写操作必须与用户确认的价格和条款绑定。重试沿用业务操作号，不能把 attempt 当业务键 |
| 事件 | run_id、event_seq | 在事务内分配每个运行的单调序号。SSE 带游标续读，越权拒绝，过期游标重读最新快照 |

领取使用 [PostgreSQL 16 的 SKIP LOCKED](https://www.postgresql.org/docs/16/sql-select.html#SQL-FOR-UPDATE-SHARE) 读取就绪任务，按最早执行时间排序并监测队首等待。该读取允许不一致视图，只用于队列消费。提交时同时检查运行未取消、版本、图修订、租约所有者、令牌和租约有效期。受影响行数为零就丢弃迟到结果。成功时写检查点、解锁后继和事件，全部在同一事务中。任务租约与外部副作用幂等是两套独立约束。

```mermaid
stateDiagram-v2
    [*] --> Ready
    Ready --> Running : 领取
    Running --> Waiting : 缺失输入
    Waiting --> Ready : 用户补充
    Running --> Ready : 租约到期且可安全重试
    Running --> Reconcile : 外部结果未知
    Reconcile --> Done : 确认已完成
    Reconcile --> Review : 无法核实
    Running --> Done : 原子提交
    Running --> Review : 超过重试预算
    Running --> Cancelled : 取消并撤销写资格
```

## 为什么不直接恢复原 Node 服务

原 [pi-durable 调度](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/services/pi-durable/src/tasks/pipeline.ts) 和 [模型轮次恢复](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/services/pi-durable/src/tasks/skill_gen.ts) 是能力对照。现有 FastAPI 与 Python 工具共享类型和状态，单机先验证数据库方案可减少跨语言回调与两套状态同步。代价是自行承担心跳、版本兼容、过期回收与可观测性。若长时间等待、补偿、跨服务活动逐步成为主体，将同一故障集用于 pi-durable 或 Temporal 原型比较，再决定是否维护自建实现。

## 失败注入与放行条件

1. 分别在接单提交后、工具成功保存后、生成保存与解析之间、最终提交后断开响应。校验已完成阶段不会再次调用，未保存阶段允许按预算重试。
2. 让执行者 A 失去租约，B 接管提交，A 延迟返回。要求迟到写入为零，版本连续，最终回执只有一份。
3. 在恢复前撤权、修改政策版本、取消任务或让报价过期。阻断旧结果发布，明确补问或重新计算。
4. 模拟重复事件、投递中断和未知外部写入。记录重复物理调用次数、重复业务写入次数、恢复时延和人工介入比例。任何重复写入或越权均阻断试点。

采用至少一次调度和业务去重。外部服务无法提供可核对操作号时，不承诺全局恰好一次。投递边界可参照 [Transactional Outbox](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)。
