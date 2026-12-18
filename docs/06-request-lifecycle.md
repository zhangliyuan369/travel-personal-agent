# 06 · FastAPI 受理协议与任务生命周期

[项目首页](../README.md) · [进度与下一模块](progress.md)

**接口草案，尚未部署。** 一次 HTTP 请求对应一次通信，Run 表示持续到任务结束的业务执行。一个 Run 可以收到多次补充信息，同一请求也可能因网络原因发送多次。

## 1. 提交消息

`POST /api/v1/chat`。假设会话已经建立。下面的标识仅为示例。

| 位置 | 字段 | 约定 |
| --- | --- | --- |
| 请求头 | `Authorization` | 登录凭证，对应的用户和租户由服务端验证 |
| 请求头 | `Idempotency-Key` | 本次请求的 `request_id`，如 `R001`。网络重发沿用原值 |
| 请求头 | `Content-Type` | `application/json` |
| 请求体 | `session_id` | 必填，如 `S001`。服务端校验资源归属 |
| 请求体 | `message` | 必填，去除首尾空白后暂限 1–5000 字符 |
| 请求体 | `timezone` | 可选，例 `Asia/Shanghai`。将相对日期解析到用户当地时间 |
| 请求体 | `trip_id`、`trip_version` | 修改行程时提供目标和版本，新建时可省略 |
| 请求体 | `attachments` | 暂限 5 个授权附件引用 |

`user_id` 和 `tenant_id` 由服务端确定。格式不合法的空消息在入口拒绝。只说“帮我去杭州出差”属于有效消息，交由业务层判断缺少哪些信息。

## 2. 受理与可靠投递

```mermaid
sequenceDiagram
    participant C as 前端
    participant A as FastAPI
    participant P as PostgreSQL
    participant W as 投递器
    participant D as pi-durable
    C->>A: 提交消息 S001 / R001
    A->>A: 验证身份、权限和字段
    A->>P: 同一事务登记请求、消息、Run 和 Outbox
    P-->>A: 提交成功
    A-->>C: 202 Accepted 与 RUN001
    W->>P: 领取待投递事件
    W->>D: 使用稳定操作键启动 RUN001
    D-->>W: 确认接收或返回已有任务
    W->>P: 标记投递成功
    C->>A: 查询状态或订阅事件
    A-->>C: 返回当前进度或结果
```

只有数据库提交成功后才能返回已受理。提交后，返回 HTTP 响应与后台投递可以独立推进。不得在受理事务中等待大模型、外部工具或用户确认。

首次受理返回 `202 Accepted`，包括 `request_id=R001`、`session_id=S001`、`run_id=RUN001`、`status=QUEUED` 以及以下地址。

| 操作 | 接口草案 |
| --- | --- |
| 查询状态与结果 | `GET /api/v1/runs/RUN001` |
| 订阅事件 | `GET /api/v1/runs/RUN001/events` |
| 申请取消 | `POST /api/v1/runs/RUN001/cancel` |
| 确认待审批操作 | `POST /api/v1/runs/RUN001/confirm` |

查询成功可以返回 HTTP 200 和业务状态 `FAILED`。前端要检查业务状态。SSE 连接断开不取消任务，重连时先取得状态，再按事件序号补齐缺失进度。

## 3. 状态与后续消息

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> RUNNING
    QUEUED --> CANCELLED
    RUNNING --> WAITING_INPUT
    WAITING_INPUT --> RUNNING
    RUNNING --> WAITING_APPROVAL
    WAITING_APPROVAL --> RUNNING
    RUNNING --> RETRYING
    RETRYING --> RUNNING
    RUNNING --> SUCCEEDED
    RUNNING --> FAILED
    RUNNING --> CANCELLED
    RUNNING --> TIMED_OUT
    WAITING_INPUT --> CANCELLED
    WAITING_APPROVAL --> CANCELLED
```

上图只列主路径。等待期限、拒绝审批和取消竞态需在后续模块补全。已保存的终态不得因迟到的回调被覆盖。

| 操作 | 请求标识 | Run 归属 |
| --- | --- | --- |
| 首次规划 | R001 | 创建 RUN001 |
| 发送后未收到响应，再发相同内容 | R001 | 取回 RUN001 |
| 回答会议地点追问 | R002 | 校验等待项后恢复 RUN001 |
| 修改已生成行程的预算 | R003 | 创建 RUN002，关联同一行程及预期版本 |

后续设计需为补充消息明确关联原 Run 与等待项，避免依靠“最近一次任务”猜测。首次启动可用 Run 标识去重。恢复、取消和审批应分别使用自己的操作键，同一操作重试才复用该键。

## 4. 故障与验收清单

以下均为待执行用例。

| 场景 | 预期行为 | 如何确认 |
| --- | --- | --- |
| 空白消息 | 422 | 查不到新 Run，模型调用数为 0 |
| 登录失效或无权访问会话 | 401 或按资源策略返回 403/404 | 不泄露他人会话内容 |
| 同键同内容并发提交 | 复用任务 | 在同租户、用户和操作范围内只有一条逻辑请求、一个 Run |
| 同键不同内容 | 409 | 原请求及原结果不变 |
| 事务提交前崩溃 | 整体回滚 | 不留下孤立消息或待投递事件 |
| 提交成功后响应丢失 | 原键重发可查回任务 | 只有一份启动事件 |
| 投递前崩溃 | 重启后继续投递 | 无永久滞留的待执行任务 |
| 接收成功但回执丢失 | 允许重复投递，接收方去重 | 只有一个实际根任务，写操作无重复 |
| 缺少出发日期 | WAITING_INPUT | 补充信息后恢复同一 Run |
| 前端刷新 | 继续执行 | 重连可读到完整结果 |
| 旧行程版本写回 | 409 或节点结果标记过期 | 当前版本保持不变 |

将请求幂等、事件投递去重和业务写入幂等分别验证。任务检查点不能单独证明外部写操作只发生了一次。

参考资料 · [FastAPI 请求体](https://fastapi.tiangolo.com/tutorial/body/) · [HTTP 202](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Status/202) · [事务发件箱模式](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)
