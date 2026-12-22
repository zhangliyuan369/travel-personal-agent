# 在云端运行测试与 Jev 路由实验

[项目首页](../README.md) · [分层会话评测](stratified-evaluation.md) · 2026-12-22

## 云端开发与回归

在 Linux x86-64 云工作区使用普通用户，准备 Bash、uv、Python 3.12 和可访问 Python 包及 Hugging Face 的网络。在仓库根目录运行

```bash
bash scripts/cloud_check.sh
```

[脚本](../scripts/cloud_check.sh)创建临时 Python 环境，校验并复用 models/ 下的 BGE-M3、重排模型与分词器。首次下载共约 1.17 GB。临时 PostgreSQL 和 Redis 使用随机密码，只监听本机。脚本运行所有测试，发现跳过项也会报错，随后执行 30 条政策问答对照。测试结束会清理临时服务、数据库和虚拟环境，保留模型文件。完整检查无需 Docker 或模型 API 密钥。

2026-12-21 补测有 208 项通过，0 项跳过，2 条 Python 弃用警告。混合检索找齐 22 题证据，8 题正确拒答，未发生降级。另启动一次临时 Uvicorn 服务，使用真实千问配置验证费用追问，并在同一实例检查偏好写入、缓存 TTL 和杭州政策混合检索。脚本内的自动测试不调用付费 API。

## 常驻服务的边界

当前脚本只用于测试。若要连续提供服务，可先在一台有持久盘的云主机上运行单实例 FastAPI，BGE 权重放在该主机，复用云端千问和 Langfuse。给 PostgreSQL 和 Redis 配置独立私网地址。应用启动时读取 TRAVEL_BGE_DIR、TRAVEL_POSTGRES_DSN 和 TRAVEL_REDIS_URL，带 TEST 的变量只供测试使用。

当前 PostgreSQL 只保存长期酒店偏好，Redis 缓存这些偏好。TRAVEL_DB 指向的 SQLite 仍保存计划、版本和幂等回执，必须保留在持久卷上。部署多副本前先迁移共享状态。当前 from_env 只将一个服务令牌映射到同一个用户，接入多用户前需要独立身份和权限映射。

## Jev 意图路由影子评测

[实验程序](../evals/jev.py)单独运行。按照 [JevModel 的 System One 接口](https://jevmodel.org/docs/)将一条虚构请求作为 state，附带三个独立的 Choice 问题，分别判断天气、费用估算和酒店比价。每项分别判断存在与否，因此可以同时命中多个意图。发送内容不含标准答案、会话 ID、偏好记录或规则预测。Jev 只提供候选标签，不提取金额、决定授权、写入数据库或改变主流程。

只取冻结语料中 single 和 multi 两组的单轮题，要求所有目标意图均在上述范围内。标准答案包含因缺少参数而调用 0 次的技能。每题用独立的应用和数据库跑现有规则，通过 HTTP 返回的意图集合与预期完全相同才命中。HTTP 422 记为规则拒绝。测试题已经用于 V0.15，以下对照属于已知题回归。

### 2026-12-22 云端结果

来自单机 Docker 运行的终端汇总，评测代码版本为 `61b8a26`。请求模型别名为 `jev-latest`，单条请求判断三个标签。开发集和测试集的 errors、not_run 均为 0。valid 只代表接口返回结构可解析。

| 集合 | 规则完全匹配 | 规则拒绝 | Jev 完全匹配 | Jev 补对 / 判错原本正确的题 | Jev 请求 P50 / P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 开发集 | 50/70 | 20 | 61/70（87.14%） | 20 / 9 | 1082 / 1176 ms |
| 测试集 | 20/40 | 20 | 35/40（87.50%） | 20 / 5 | 744 / 851 ms |

全量 Jev 命中 96/110，规则命中 70/110。一般情况下，gained 可能含规则给出错误标签的样本。本次两组的规则命中数与拒绝数之和都等于题数，规则接受的题全部正确，且 gained 等于拒绝数。因此按汇总推算，如果只在规则拒绝时采用 Jev，意图集合可命中 110/110，只会调用 Jev 40 次。这是对同一批结果的事后推算，尚未部署该策略，也没有测量相对于当前规则加千问流程的成本或端到端效果。

复查冻结数据，110 条来自 11 个模板族，每族 10 条。规则拒绝集中于 informal_cap、informal_rain、informal_bill、informal_comparison。前两类的预期状态均为 WAITING_INPUT。Jev 没有提取这些请求里的城市、报价和晚数。后续验证需使用新模板，纳入规则误判、否定、越界请求和缺失字段，比较完整任务状态、千问调用数和端到端延迟。保留应用中的权限检查、输入校验和禁止操作判断，不能把所有 HTTP 422 都转交模型。

### 从现有报告离线回放

把最后一个参数替换为同一次运行输出的报告目录。只读脚本使用 Python 标准库，校验两份报告的样本、摘要和语料版本。它按规则是否拒绝选择预测，再与标准答案比较。输出含按模板统计的漏判和多判，以及被选中请求原有的 Jev 耗时分位数。回放不发送请求，也不改动原报告。

```bash
python3 scripts/jev_replay.py var/evals/jevmodel.XXXXXXXX
```

### 已部署单机 Docker 的云主机

在部署目录执行下面一条命令。需要本机运行中的 travel-agent-api-1 和 sudo 权限。脚本按容器镜像 ID 启动独立的临时容器，只读挂载 evals 目录并写入本次报告目录。规则对照使用镜像内的应用代码。不会读取常驻服务数据库，也无需在宿主机安装 uv。若修改了应用代码，重建部署镜像后再评测新版本。

```bash
bash scripts/jev_cloud.sh --docker --live
```

去掉 `--live` 可以离线验证。在线时仅通过标准输入将 Jev 密钥传给临时容器，不挂载 .env.cloud。每组首条及每十条显示进度。valid 表示返回格式可用，是否识别正确见 exact。每轮开始会打印报告路径，第二次执行会重新计费。开发集 70 条和测试集 40 条分别输出，首条开发题兼作试跑。请先确认两组 errors 和 not_run 均为零，再比较两组结果。

### 在有 uv 的云工作区运行

使用可以访问 jevmodel.org 的 Linux 云工作区，在开发分支仓库根目录运行。需要 Bash 和 uv。脚本会创建临时 Python 3.12 环境，结束后自动清理。以下两条命令按需选择。

```bash
# 离线跑规则基线
bash scripts/jev_cloud.sh
# 真实评测，最多 110 次请求
bash scripts/jev_cloud.sh --live
```

[云端脚本](../scripts/jev_cloud.sh)优先从 JEVMODEL_API_KEY 读取 JevModel 密钥，然后尝试 .env.cloud 中的同名字段。两者均未配置时会在交互终端隐藏输入。每次运行将结果写入独立的 var/evals/jevmodel.* 目录。首条开发集请求计入 70 条开发集配额，不重复试跑。只有开发集无接口错误才会继续 40 条测试题。每条出错后不再发送后续请求，已开始的集合仍会完成离线规则对照。若返回 http_403_html，先检查当前运行环境能否打开服务商公开文档页，不应据此判定密钥失效。

### 分步运行

在安装了开发与追踪依赖的云端 Python 环境运行。默认只跑规则，以下命令不会请求 Jev。

```bash
python -m pip install -e ".[dev,trace]"
python -m evals.jev --split dev --report var/evals/jev-dev-rules.json
python -m evals.jev --split test --report var/evals/jev-test-rules.json
```

在云端任务环境中注入所选服务签发的密钥。默认服务是 JevModel。两个入口分别读取各自的变量，不会在鉴权失败后换域名重试。请求使用 Bearer 认证，禁止跟随重定向。

| 选项 | 请求地址 | 密钥环境变量 |
| --- | --- | --- |
| `--provider jevmodel`（默认） | `https://jevmodel.org/v1/systemone` | `JEVMODEL_API_KEY` |
| `--provider typesafe` | `https://api.typesafe.ai/v1/systemone` | `TYPESAFE_API_KEY` |

仅显式添加 `--live` 才会发送虚构问题并可能消耗额度。项目不会自动读取 .env 文件。如需单独测试连接，可改用以下命令。不要在同一次完整实验前重复执行。

```bash
python -m evals.jev --split dev --provider jevmodel --live --limit 1 --report var/evals/jev-pilot.json
```

完整对照省略 --limit，每题最多一次外部请求，无自动重试。发生网络、认证或响应格式错误时停止后续付费调用，继续计算规则结果。核对 valid、errors 和 not_run，再比较 exact、gained 和 lost。请求耗时和 token 分开记录。部分完成的报告不能代表全量结果。报告的 provider 标明服务，model 为请求别名 jev-latest，rows[].jev.model 保存服务端返回的模型名称。

本实验只评估意图集合。例如“去杭州要带伞吗，另外算算预算够不够”需要同时识别天气与费用。即使标签正确，城市、时间和金额仍要提取并校验。要证明可以减少千问调用，下一步还要验证参数齐全时的规则执行、缺项追问、端到端成功率和总耗时。
