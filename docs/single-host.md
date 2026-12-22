# 差旅 Agent 单机云部署

适用于个人开发、回归和私有演示。建议从 x86-64 Linux、4 核、8 GB 内存、至少 40 GB 可用磁盘起步。需要 Bash、curl、Git、Docker Engine 和支持 `up --wait` 的 Docker Compose 插件。可用云厂商的浏览器终端完成操作。无需 GPU。当前单个服务令牌映射到同一个用户，暂不适合面向多个用户开放。

## 先检查目标机器

在云主机终端运行。现有仓库可直接切到开发分支，跳过克隆。

```bash
git clone --branch codex/v2-budget-api --single-branch https://github.com/zhangliyuan369/travel-personal-agent.git
cd travel-personal-agent
docker info >/dev/null
docker compose version
bash scripts/deploy.sh network
```

最后一条只访问 JevModel 公开文档页，不发送密钥。HTTP 200 只能表明文档页面可达。若返回 403，先核查网络，暂缓 Jev 实验。基础服务不依赖 Jev。主机还需要访问 Docker Hub、Debian 软件源、PyPI 和 Hugging Face。先验证网络和实际费用，再决定是否长期使用该地域。

## 启动

```bash
bash scripts/deploy.sh up
bash scripts/deploy.sh status
curl -fsS http://127.0.0.1:8000/healthz
```

[部署脚本](../scripts/deploy.sh)在首次启动时生成权限为 600 的 .env.cloud，分别为接口、PostgreSQL、Redis 生成随机凭据。再次执行会复用原文件。已有数据卷却丢失配置时应先恢复原文件。不要在聊天、流水线或公开日志中输出该文件或展开后的 Compose 配置。

[Compose 配置](../compose.yaml)仅把 API 绑定到主机回环地址。数据库和缓存只连接内部网络。应用先检查并补齐约 1.17 GB 的模型文件，再启动一个 Uvicorn 进程。脚本等待健康检查并验证受保护的偏好接口，最长等待 20 分钟。启用下载的模型后，首次启动速度取决于网络。若超时，查看状态和日志后再决定是否重启。

```bash
docker compose -p travel-agent --env-file .env.cloud -f compose.yaml logs --tail=60 api
```

在主机上访问 127.0.0.1:8000。需要从其他设备连接时，优先使用私有隧道。不要向公网开放 8000、5432、6379。正式对外服务前需要 TLS、独立用户鉴权和授权隔离。

## 可选服务

已启动单机服务且有 sudo 权限时，可运行 `python3 scripts/configure_cloud.py <Langfuse项目ID>`（将尖括号及其中的文字替换为实际 ID）。按提示分别输入千问、Langfuse 和 JevModel 密钥。脚本使用百炼北京地域的 qwen3.7-flash 和 Langfuse 美国区，保留其他配置，只更新 API 容器并查询本机健康状态。健康状态仅反映功能开关，外部服务需要另行验证。JevModel 密钥保存在 .env.cloud 中，仅供显式启动的 `bash scripts/jev_cloud.sh --live` 评测使用，环境变量优先。

默认规则模式可直接查询示例政策、处理结构化差旅请求。启用千问时，使用云主机上的私有编辑器在 .env.cloud 中设置 TRAVEL_MODEL、TRAVEL_MODEL_KEY 和对应地域的 TRAVEL_MODEL_URL。启用上报时设置 TRAVEL_TRACING=1、LANGFUSE_BASE_URL、LANGFUSE_PROJECT_ID 和 LANGFUSE_SECRET_KEY。保存后再次执行 `bash scripts/deploy.sh up`。使用新生成的凭据，避免沿用曾公开过的密钥。

[Jev 影子实验](cloud-and-jev.md)使用单独的云端脚本和密钥。它仅发送冻结的合成问题。需要 uv 和能访问服务商的网络。JevModel 密钥不会注入常驻服务。

### 单独更换千问密钥

已按上文配置且服务正在运行时，若百炼返回 401 invalid_api_key，请在[华北2（北京）](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key)创建新的通用 API Key，在部署目录执行以下命令。按提示在终端中粘贴一次新密钥。

```bash
python3 scripts/configure_cloud.py --qwen-only
```

脚本先在 API 容器的临时进程中检测新密钥。提取失败时原配置和服务不变。通过后只替换 .env.cloud 中的 TRAVEL_MODEL_KEY，更新 API 容器并执行下文的完整核验。全程最多两次模型调用，可能计费。完整核验失败时保留已通过预检的新密钥。若仅 Langfuse 数据尚不可见，按下文用 Trace ID 重查。

## 核验千问和 Langfuse

在部署目录执行以下命令。它借用已运行的 API 容器读取配置，提交一条虚构预算，最多调用一次模型，成功后本机 SQLite 将保留一条测试回执。脚本校验亚朵两晚住宿 960 元、总支出 2460 元、结余 540 元，并按本次 Trace ID 从 Langfuse 查询模型节点。查询最多进行五次，不触发 Jev 评测。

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
| 计划、短期历史、幂等回执 | journal 卷中的 SQLite | 停止写入后备份整个卷，或使用 SQLite 在线备份 |
| BGE 权重、分词器 | bge 卷 | 可重新下载，按固定摘要校验 |
| 偏好缓存 | Redis 内存 | 丢失后从 PostgreSQL 回填 |

停止服务并保留卷用 `bash scripts/deploy.sh stop`。更新前备份数据库、回执和配置，核对当前分支后执行 `git pull --ff-only`，再执行 `bash scripts/deploy.sh up`。删除主机时本机卷也可能丢失，需保留异机备份。未迁移 SQLite 前不要启动多个 API 副本。

## 验证范围

在开发工作区通过 Compose 配置解析，核对了端口、内部网络、依赖健康检查和重复初始化。另用 `bash scripts/cloud_check.sh` 在隔离环境启动真实 PostgreSQL、Redis 和 BGE，验证 208 项测试、30 条政策问题，并在 [Uvicorn 重启测试](../scripts/cloud_smoke.py) 中检查未授权访问、偏好存储、缓存回填、历史计划和幂等重放。该工作区没有可用的 Docker 守护进程，尚未实际构建并启动这组容器。
