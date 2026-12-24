# 差旅 Agent 单机云部署

适用于个人开发、回归和私有演示。建议从 x86-64 Linux、4 核、8 GB 内存、至少 40 GB 可用磁盘起步。需要 Bash、curl、Git、Docker Engine 和支持 `up --wait` 的 Docker Compose 插件。可用云厂商的浏览器终端完成操作。无需 GPU。默认所有请求使用同一个服务身份。小范围试点可单独开启[多用户模式](#多用户试点)。

## 先检查目标机器

在云主机终端运行。现有仓库可直接切到开发分支，跳过克隆。

```bash
git clone --branch codex/v2-budget-api --single-branch https://github.com/zhangliyuan369/travel-personal-agent.git
cd travel-personal-agent
docker info >/dev/null
docker compose version
bash scripts/deploy.sh network
```

最后一条只访问 JevModel 公开文档页，不发送密钥。HTTP 200 只能表明文档页面可达。若返回 403，先核查网络，暂缓 Jev 实验。基础服务不依赖 Jev。主机还需要访问 Docker Hub、Debian 软件源、PyPI 及启用的外部 API。先验证网络和实际费用，再决定是否长期使用该地域。

## 启动

```bash
bash scripts/deploy.sh up
bash scripts/deploy.sh status
curl -fsS http://127.0.0.1:8000/healthz
```

[部署脚本](../scripts/deploy.sh)在首次启动时生成权限为 600 的 .env.cloud，分别为接口、PostgreSQL、Redis 生成随机凭据。再次执行会复用原文件。已有数据卷却丢失配置时应先恢复原文件。不要在聊天、流水线或公开日志中输出该文件或展开后的 Compose 配置。

[Compose 配置](../compose.yaml)仅把 API 绑定到主机回环地址。数据库和缓存只连接内部网络。服务直接启动一个 Uvicorn 进程，不依赖本地模型。脚本等待健康检查，单用户模式验证偏好接口，多用户模式验证旧令牌被拒绝，最长等待 20 分钟。若超时，查看状态和日志后再决定是否重启。

```bash
docker compose -p travel-agent --env-file .env.cloud -f compose.yaml logs --tail=60 api
```

在主机上访问 127.0.0.1:8000。需要从其他设备连接时，优先使用私有隧道。不要向公网开放 8000、5432、6379。正式对外服务前需要 TLS、独立用户鉴权和授权隔离。

## 可选服务

[外部 API 配置与模型对照](external-services.md)介绍如何在小内存主机启用云端向量检索、重排、地点及路线查询、天气预报与公开搜索。未配置硅基流动时使用 BM25。新版不再挂载旧的 bge 卷，更新不会主动删除它。

已启动单机服务且有 sudo 权限时，可运行 `python3 scripts/configure_cloud.py <Langfuse项目ID>`（将尖括号及其中的文字替换为实际 ID）。按提示分别输入千问、Langfuse 和 JevModel 密钥。脚本使用百炼北京地域的 qwen3.7-flash 和 Langfuse 美国区，保留其他配置，只更新 API 容器并查询本机健康状态。健康状态仅反映功能开关，外部服务需要另行验证。JevModel 密钥保存在 .env.cloud 中，仅供显式启动的 `bash scripts/jev_cloud.sh --live` 评测使用，环境变量优先。

默认规则模式可直接查询示例政策、处理结构化差旅请求。启用千问时，使用云主机上的私有编辑器在 .env.cloud 中设置 TRAVEL_MODEL、TRAVEL_MODEL_KEY 和对应地域的 TRAVEL_MODEL_URL。启用上报时设置 TRAVEL_TRACING=1、LANGFUSE_BASE_URL、LANGFUSE_PROJECT_ID 和 LANGFUSE_SECRET_KEY。保存后再次执行 `bash scripts/deploy.sh up`。使用新生成的凭据，避免沿用曾公开过的密钥。

[Jev 影子实验](cloud-and-jev.md)使用单独的云端脚本和密钥。它仅发送冻结的合成问题。需要 uv 或 Python 3.11+、venv、pip 及能访问服务商的网络。JevModel 密钥不会注入常驻服务。

### 单独更换千问密钥

已按上文配置且服务正在运行时，若百炼返回 401 invalid_api_key，请在[华北2（北京）](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key)创建新的通用 API Key，在部署目录执行以下命令。按提示在终端中粘贴一次新密钥。

```bash
python3 scripts/configure_cloud.py --qwen-only
```

脚本先在 API 容器的临时进程中检测新密钥。提取失败时原配置和服务不变。通过后只替换 .env.cloud 中的 TRAVEL_MODEL_KEY，更新 API 容器并执行下文的完整核验。全程最多两次模型调用，可能计费。完整核验失败时保留已通过预检的新密钥。若仅 Langfuse 数据尚不可见，按下文用 Trace ID 重查。

## 核验千问和 Langfuse

以下核验适用于默认单用户模式。它借用已运行的 API 容器读取配置，提交一条虚构预算，最多调用一次模型，成功后当前任务库将保留一条测试回执。脚本校验亚朵两晚住宿 960 元、总支出 2460 元、结余 540 元，并按本次 Trace ID 从 Langfuse 查询模型节点。查询最多进行五次，不触发 Jev 评测。

```bash
sudo docker exec -i travel-agent-api-1 python - < scripts/verify_cloud.py
```

若平台暂未显示完整记录，把下面的 TRACE_ID 替换为刚才输出的 32 位标识，仅重查追踪。重新执行上一条命令会产生新的预算请求。

```bash
sudo docker exec -i travel-agent-api-1 python - TRACE_ID < scripts/verify_cloud.py
```

### 预算请求返回 502 时

在同一容器的独立进程中运行以下命令。它仅支持单机脚本配置的百炼北京 qwen3.7-flash，使用相同的 AgentScope 提取器和样例，最多发出一次可能计费的新请求。它不会重启服务、写入回执或上报追踪。输出仅包含上游 HTTP 状态、已知错误码、异常类型和提取检查结果。诊断使用 SDK 内部的 HTTP 客户端钩子，升级 SDK 后需复测。

```bash
sudo docker exec -i travel-agent-api-1 python - --diagnose < scripts/verify_cloud.py
```

若百炼返回 200 但字段检查失败，检查结构化输出、字段来源校验和 SDK 版本。若提取通过，重新执行完整核验，确认常驻进程及 Langfuse 的状态。本次诊断无法还原先前失败请求的上游响应。

## 状态与维护

| 数据 | 位置 | 恢复方式 |
| --- | --- | --- |
| 长期酒店偏好 | PostgreSQL 的 pgdata 卷 | 定期导出数据库并验证恢复 |
| 计划、短期历史、幂等回执 | 默认在 journal 卷，可迁入 pgdata | 切换前保留 SQLite 快照，切换后纳入 PostgreSQL 备份 |
| 偏好缓存 | Redis 内存 | 丢失后从 PostgreSQL 回填 |

停止服务并保留卷用 `bash scripts/deploy.sh stop`。更新前备份数据库、回执和配置，核对当前分支后执行 `git pull --ff-only`，再执行 `bash scripts/deploy.sh up`。删除主机时本机卷也可能丢失，需保留异机备份。未迁移 SQLite 前不要启动多个 API 副本。

## 迁移任务记录

原有安装保持 SQLite 任务库和 PostgreSQL 偏好库。只读预检使用已有镜像、只读挂载的候选代码和现有卷，另起一次性容器。保留 PostgreSQL 和当前 API 运行即可。预检不调用模型，不重建或重启常驻服务。

```bash
sudo bash scripts/deploy.sh migration-check
```

核对 `mode=check` 和 `verified` 中的源记录数。每个版本计一条，`turns` 为预算回执，`plan_turns` 为计划回执。已在 PostgreSQL 保存偏好的部署，SQLite 源的 `travel_preferences` 通常为 0。若预期有记录却显示 0，先核对卷和项目名。预检执行时服务仍可写入，正式导入必须在停写后再次核对。

### 维护窗口内切换

1. 备份 .env.cloud。先构建新镜像，再停止所有写入任务和 API，保持数据库运行。备份整个 journal 卷和 PostgreSQL 数据库，验证备份可恢复。

```bash
sudo docker compose -p travel-agent --env-file .env.cloud -f compose.yaml build api
sudo docker compose -p travel-agent --env-file .env.cloud -f compose.yaml stop api
```

2. 完成备份后，重新预检，计数符合预期才单独执行导入。导入校验任务编号、版本连续性、会话和同用户已有记录。相同源可重复导入，历史冲突会中止。数据和迁移摘要一起提交，建表步骤独立，失败后可能留下空表。

```bash
sudo bash scripts/deploy.sh migration-check
```

```bash
sudo docker compose -p travel-agent --env-file .env.cloud -f compose.yaml run --rm --no-deps -T api python -m travel.migrate --apply
```

3. 核对 `mode=apply` 的计数，再在 .env.cloud 中单独设置 `TRAVEL_JOURNAL_BACKEND=postgres`，运行 `sudo bash scripts/deploy.sh up`。先保留原鉴权方式，用原令牌读取旧计划，重放原请求并核对版本和偏好。SQLite 文件中有记录但没有匹配的迁移摘要时，服务拒绝启动。保留原卷，切勿用旧版服务继续写入。

4. 尚未开放写入时可恢复旧配置及配套备份。新库收到写入后，直接切回 SQLite 会看不到新记录，必须先停写并核对增量。当前没有反向同步。新建的空部署可直接启用 PostgreSQL。

两实例同时提交时，模型调用在事务外进行。每个用户在同一接口的提交阶段串行检查幂等键和预期版本。相同请求返回同一回执，同键异内容或旧版本修改返回 409。这个机制保护已提交的状态，跨实例仍可能重复调用外部模型。默认关闭 durable execution，工具节点级断点续跑和自动故障切换需要单独演练。

### 可选的 durable execution

完成隔离 PostgreSQL 故障演练后，可以为计划接口打开带租约和 fencing token 的 durable execution。它与现有 Journal 分工，Journal 保存用户可见回执，durable 表保存运行状态、事件和受控 checkpoint。默认关闭，开启前必须使用 PostgreSQL DSN，并先在维护窗口执行完整回归。

```dotenv
TRAVEL_DURABLE_EXECUTION=active
TRAVEL_WORKER_ID=api-1
```

当前版本覆盖计划请求边界的恢复记录。工具节点级断点续跑和多副本自动接管仍需单独演练后再开放。

## 多用户试点

建议在迁移验收后独立切换。用密码管理器为每人生成独立的高熵随机令牌，例如由 32 个随机字节生成的十六进制串。保管原文，只把令牌字符串的 SHA-256 小写十六进制摘要放入列表。可以在可信终端运行下面一行，按隐藏提示输入令牌，命令只输出摘要。

```bash
python3 -c 'import getpass,hashlib; print(hashlib.sha256(getpass.getpass("Token ").encode()).hexdigest())'
```

在 .env.cloud 中添加以下两行，将占位符换成两个不同的摘要。保留 Compose 要求的 TRAVEL_TOKEN，多用户模式下旧令牌无法访问 API，也不能复用为试点令牌。

```dotenv
TRAVEL_AUTH_MODE=accounts
TRAVEL_ACCOUNTS='[{"tenant":"demo","user":"alice","token_sha256":"ALICE_DIGEST","skills":["budget_estimate","trip_compare","policy_query"],"documents":["travel"]},{"tenant":"demo","user":"bob","token_sha256":"BOB_DIGEST","skills":["weather_query"]}]'
```

执行 `sudo bash scripts/deploy.sh up` 重新加载。服务端用租户和用户组成身份，原有 local 历史保留在原身份下。不得将同一身份重新分配给别人。成员或权限变更需更新配置并重建 API 容器。静态令牌适合私有试点，尚未接入企业身份平台。自带示例政策的租户为 demo，默认职级为 staff，授权查询需明确列出 documents。

分别验证旧令牌返回 401，Alice 可读偏好，Bob 读偏好返回 403。再用两个有预算权限的账号创建同名会话，确认读取对方计划返回 404。默认的 verify_cloud.py 和 --qwen-only 完整核验使用旧令牌，需在切换前完成。

## 验证范围

2026-12-23 单机部署已通过[常驻服务探针](verification-2026-12-23.md)，包括千问、硅基流动 BGE、高德、Tavily 和 Langfuse 回读。去除镜像内本地推理依赖和引入新评测均在该次验收之后，需在下一次发布重新验证。常规回归用临时 PostgreSQL 和 Redis，以及 [Uvicorn 重启测试](../scripts/cloud_smoke.py)检查未授权访问、偏好存储、缓存回填、历史计划和幂等重放。
