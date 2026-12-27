# travel-personal-agent

**V2 · 0.18.1 · 长期记忆差旅助手**　[Agent Console 前端工作台](docs/frontend-console.md)　[开发进度](docs/progress.md) · [项目报告](docs/project-report.md) · [最初的系统设计](docs/04-architecture.md)

[V3 架构基线与演进计划](docs/architecture-v3.md) · [原项目迁移矩阵](docs/capability-migration-matrix.md) · [单机发布验收](docs/release-validation.md) · [部署与验证记录](docs/verification-2026-12-23.md) · [云端检索模型评测](docs/rag-evaluation.md)

[外部 API 配置与模型对照](docs/external-services.md)　支持硅基流动、高德地图与天气、和风天气与 Tavily。

[单机云部署](docs/single-host.md)　准备好 Docker 和 Compose 后，可在云主机终端运行 `bash scripts/deploy.sh up`。

[云端完整测试与 Jev 意图路由实验](docs/cloud-and-jev.md)　Linux 云工作区可运行 `bash scripts/cloud_check.sh`，无需在个人电脑上启动数据库。

[Agent 质量评测基线](docs/quality-evaluation.md)　统一计算任务正确性、工具轨迹、引用、记忆、可靠性、延迟和成本，并生成发布门禁。

[可复现 Dev 集](docs/dev-evaluation.md)　1000 条七层分布、500 个双轮 session、固定种子和 SHA-256 manifest，用于开发回归，不替代人工黄金集。

[可复现 Dev 集](docs/dev-evaluation.md)　1000 条七层分布、500 个双轮 session、固定种子和 SHA-256 manifest，用于开发回归，不替代人工黄金集。

已接入 S03 天气查询、S07 行程排程、S08 差旅政策查询、S09 费用估算、S10 酒店方案比较及 S11 冲突检查。系统提供 owner-scoped 的差旅工作区，保存行程上下文、生命周期状态和追加事件，并将工作区上下文注入后续计划。提供一间房的住宿晚数、各酒店单晚报价、全程非住宿费用合计与总预算，服务分别核算总支出和住宿超标额。报价来自请求，住宿上限可由适用条款提供，单位为人民币元。服务不查询实时房价，也不会判定审批结果。

### 差旅工作区

`POST /api/v1/trips` 创建一个长期差旅工作区。工作区拥有独立的 `trip_id`、会话、行程上下文、版本和生命周期状态。后续 `POST /api/v1/plans` 请求可以携带同一个 `trip_id`，计划会继承工作区中的城市、日期、预算和排程条件，提交成功后追加 `plan_committed` 事件。

工作区状态通过 `PATCH /api/v1/trips/{trip_id}` 以版本号推进，允许 `PLANNING`、`CONFIRMED`、`IN_PROGRESS`、`COMPLETED` 和 `CANCELLED` 的受控迁移。`GET /api/v1/trips/{trip_id}/events` 返回审计事件。工作区和计划均按认证 owner 隔离。

### 长期记忆治理

`POST /api/v1/memories` 只接受显式 `consent=true` 的记忆写入。每条记忆带有类型、键、来源、作用域、版本和可选过期时间，支持按工作区读取和通过 `POST /api/v1/memories/{memory_id}/revoke` 撤销。模型输出不会直接写入记忆。计划返回的 `memory_context` 记录本轮读取到的有效记忆键值，便于审计和回放。

## 在本机启动

需要 Python 3.11+，测试环境使用 Python 3.12。下面的命令在仓库根目录运行。

Windows PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
$env:TRAVEL_TOKEN = [guid]::NewGuid().ToString("N")
$env:TRAVEL_TOKEN
.\.venv\Scripts\python.exe -m uvicorn travel.main:from_env --factory --host 127.0.0.1
```

macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
export TRAVEL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe())')"
echo "$TRAVEL_TOKEN"
python -m uvicorn travel.main:from_env --factory --host 127.0.0.1
```

## 差旅政策问答与住宿核算

运行 `python examples/policy.py` 即可用临时数据库体验[四轮对话](examples/policy.py)，不需要外部账号。示例中的公司政策、职级和酒店价格均为虚构。

| 用户输入 | 可核对的结果 |
| --- | --- |
| 杭州出差住亚朵每晚480元，按照公司差旅政策能报销吗？如果超标，有没有其他合适的酒店？ | 追问出发日期，避免取错版本 |
| 2026-12-21，住两晚 | 引用 H01 的 2026-B 版和超标条款 A02。上限每晚 400 元，两晚超标 160 元，提示特批要求 |
| 补充总预算 3000 元、非住宿费用 1500 元、全季每晚 380 元并要求比较 | 亚朵总价 2460 元、全季 2260 元。两者都在总预算内，只有全季符合住宿标准 |
| 改去青岛并重新提供两家报价和非住宿费用 | 无适用的当地住宿条款。仍计算总费用，停止判断超标与推荐，整轮为 PARTIAL |

在已启动的服务上，用 Bearer token 调用 `POST /api/v1/skills/policy_query` 可单独验证第二轮。响应中的 `result.citations` 包含文件名、标题、条款号、版本、有效期和原文。

```json
{
  "city":"杭州", "as_of":"2026-12-21", "question":"酒店住宿能报销吗",
  "hotels":[{"name":"亚朵","nightly":480}], "nights":2
}
```

多轮调用走 `POST /api/v1/plans`，沿用下文的请求键和版本规则。也可以提交结构化输入。这里把出发日作为入住第一天。

```json
{
  "session_id":"S1",
  "updates":{
    "city":"杭州", "departure":"2026-12-21", "policy_question":"酒店住宿能报销吗",
    "budget":{"nights":2,"hotels":[{"name":"亚朵","nightly":480}]}
  }
}
```

### 云端嵌入与重排

服务没有配置 `SILICONFLOW_API_KEY` 时使用 BM25 词法检索。配置后通过硅基流动进行向量检索和重排。`TRAVEL_RAG_PROFILE=bge` 固定使用当前生产组合 `BAAI/bge-m3` 和 `BAAI/bge-reranker-v2-m3`。Qwen3 Embedding 8B 和 Qwen3 Reranker 8B 仅保留为离线候选。模型异常时在同一授权范围内回退 BM25 并标记 `degraded=true`。默认部署和云端回归无需本地模型或权重下载。历史离线实验入口独立保留。

[40 题专项评测](docs/rag-evaluation.md)分别对照嵌入和重排，记录首轮召回、排序、补检、引用、拒答与耗时。在已安装项目的环境运行 `python -m evals.rag` 只测 BM25，无外部调用。云端对照需要显式选择，可能计费。

### 证据与权限

- [示例语料](backend/src/travel/policies) 共 5 份 Markdown、11 条条款。每份首行为 JSON 元数据，城市 `*` 表示通用条款，有效期含首尾日。每段以 `## 条款号 主题` 开头，正文最多 400 字。支持住宿、超标特批、住宿票据、铁路、餐补、市内用车、航班和报销时限八类主题。
- 本机启动默认使用示例公司的普通员工身份。自有语料可通过 `create_app` 的 `policies` 参数传入 `PolicyService(root=Path("company_policies"), scopes={"alice": Scope(tenant="acme", grade="staff", documents={"travel"})})`。这两个类分别来自 `travel.policy` 和 `travel.retrieval`。授权映射由服务端维护，键为认证后的用户标识。自有语料未授权时禁止查询。更换文件后重启服务。
- 检索前按租户、文档权限、职级、城市与日期过滤。中文 BM25 使用相邻双字切分。混合模式将 BM25 和向量各自的前 6 条用 RRF 融合（常数 60），对前 6 条重排，保留 4 条。按缺失主题最多补检一次。当前数据量适合本地内存检索，无需向量数据库。
- 规则识别问题主题，直接引用条款并用 Decimal 核算金额。住宿条款应明确写出“住宿费上限为每人每晚 400 元”这类唯一金额。证据缺失、同主题适用条款重叠、住宿跨越版本边界时停止给出报销结论。系统不执行审批。对任意格式的企业制度仍需人工整理和验证。
- 住宿政策查询先于相关核算与比价。用户自定的上限更严时取较低值。政策金额不会写回用户输入，每次新请求重新查询。同键重放保留历史回执，读取时重新核对用户权限与政策范围。

### 历史检索对照结果

以下记录来自旧开发集，未使用本次云端四组对照。[30 条固定开发用例](evals/policy_cases.py)中有 22 道可回答问题，共标注 25 个目标条款，其余 8 道预期拒答。首轮按条款号与版本计分，补检后比较完整证据集合。

| 方法 | 首条命中的问题数 | 首轮 Recall@4 | 最多补检一次后证据集合完全匹配 | 正确拒答 |
| --- | --- | --- | --- | --- |
| BM25 | 17/22 | 21/25（84%） | 22/22 | 8/8 |
| BM25 + BGE-M3 + RRF + 重排 | 20/22 | 25/25（100%） | 22/22 | 8/8 |

这组开发样本中，混合检索提高了首轮召回，补检后的最终证据覆盖相同。数据量较小，且问题主题由规则识别。这些数字只衡量示例语料上的检索和证据选择，不能推算线上准确率或完整任务 Pass@1。

## 行程排程与冲突检查

运行 `python examples/itinerary.py` 可在临时数据库中完成四轮对话，无需模型和地图账号。要在服务上复现，使用 `POST /api/v1/plans`，每轮换新 Idempotency-Key，后续轮次带上同一 session_id、run_id 和最新 expected_version。

| 本轮消息 | 结果 |
| --- | --- |
| 2026-12-21从北京去杭州出差三天，第二天下午两点到四点开会，有空去趟西湖 | 保留固定会议，追问地点和西湖的时间窗 |
| 会议地点是会展中心，第二天16:00-17:20必去西湖60分钟 | 西湖改为必去，追问从会展中心到西湖的通勤时长 |
| 会展中心到西湖通勤30分钟 | 会议 16:00 结束，西湖最晚 16:20 开始，少 10 分钟。任务返回 FAILED 和 infeasible |
| 第二天16:00-18:00必去西湖60分钟 | 保留原会议，预留半小时通勤，16:30–17:30 游览西湖 |

**结构化输入**　以下请求等价于直接提交已补齐的条件。

```json
{
  "session_id": "hangzhou",
  "updates": {
    "city": "杭州",
    "departure": "2026-12-21",
    "days": 3,
    "itinerary": {
      "activities": [
        {"name":"会议","place":"会展中心","day":2,"start":"14:00","end":"16:00"},
        {"name":"西湖","place":"西湖","day":2,"start":"16:00","end":"18:00","duration":60,"required":true}
      ],
      "transfers": [{"origin":"会展中心","destination":"西湖","minutes":30}]
    }
  }
}
```

- 自然语言使用[明确句式](backend/src/travel/itinerary_text.py)，同名活动与同方向路线按名称更新。文本模式中的“会议”指同一个活动。多场会议请使用各自不同的名称，提交结构化输入。updates.itinerary 每次整体替换，省略时沿用已有活动。修改已确定的城市、省份或出发日期会清空原排程条件，避免无意间移动固定会议。
- 时间采用目的地当地 24 小时制，day 从 1 开始。每个活动指定某一天，最多 20 项，跨午夜活动需拆分。未给 duration 时占满整个时间窗，给出分钟数时可在窗内调整起点。required 默认为 true。未指定任何活动的日期不会自动填充景点。
- transfers 为用户提供的单向通勤时间，不推断反向。可另给 itinerary.transfer_minutes 作为不同地点的统一耗时，有明确路线时优先使用路线值。同一地点按 0 分钟处理。仅检查同一天相邻活动之间的通勤，不推断首末段、跨日移动、营业时间或实时路况。
- [求解器](backend/src/travel/itinerary.py) 按日运行 OR-Tools CP-SAT。每个活动对应一个节点，选中的相邻节点之间必须留足通勤。必去活动不可跳过。先尽量多安排活动，再减少未确认路线，最后倾向较早开始。未知路线只能用于提出补充问题。需要未确认路线时没有可交付的日程。
- 返回前，独立校验器按原始条件核对日期、地点、必去项、时间窗、时长和通勤。结果在 tasks 中的 itinerary_plan.result 下，visits 列出已排活动，skipped 列出未排的可选项。infeasible 表示已确认的冲突或活动越界，solver_timeout 表示超时且未取得解。限时内找到可行解时可以交付，不承诺全局最优。
- 费用、天气、排程分别计算。只改预算可复用已校验的排程。只改通勤可复用未变化的费用结果。费用核算依赖已提供的报价，当前求解器没有活动费用或天气约束。

**专项评测**　运行 `python evals/itinerary_cases.py --count 500 --seed 8` 可复现[枚举对照实验](evals/itinerary_cases.py)。每例为单日 2–6 个活动，提供完整的有向通勤时间。独立基线按活动数量从大到小枚举所有候选顺序，遇到可行顺序即停止。核对是否有解及最多能安排几项。固定样本中 336 例可行、164 例不可行，500 例判断均一致。此结果只度量合成输入下的求解正确性。自然语言、多轮修改、回执重放和校验拦截另由 `python -m pytest -q tests/test_itinerary.py` 验证。

## 跨会话酒店偏好

安装开发依赖后运行 `python examples/memory.py`。示例使用独立的临时 SQLite 库和示例房价，不接触现有偏好，不需要模型和天气服务。它先保存亚朵，再模拟本次改住全季，最后从新会话核验长期偏好。

### 如何写入、读取和清除

先通过已认证的 `GET /api/v1/preferences` 读取当前版本。新用户返回 `{"version":0,"hotel":null}`。保存时调用 `PUT /api/v1/preferences`，附上新的 Idempotency-Key。两种请求体任选其一。

```json
{"expected_version":0,"message":"请记住，我以后出差优先住亚朵"}
```

```json
{"expected_version":0,"hotel":"亚朵"}
```

接口按服务端认证身份操作，要求具有预算或比价权限。仅识别上述明确的保存句式及少量变体，其他酒店名可直接提交 hotel。普通聊天、计划执行和模型输出都不会写入长期偏好。写成功后版本递增。最近一次写入用相同键、原版本和同一酒店重试可返回当前回执。旧版本更新返回 409，请重新读取并确认。清除时提交最新版本与显式的 `"hotel":null`。清除影响后续偏好读取，已提交的历史计划及其原回执仍保留。

### 如何应用偏好

在 `POST /api/v1/plans` 的 message 中加入下列短句，或在请求体顶层与 message 或 updates 并列提供 hotel_request。新计划默认不读取偏好。

| 消息中的独立短句 | hotel_request | 作用 |
| --- | --- | --- |
| 酒店按之前的偏好 | `{"mode":"saved"}` | 读取当前用户的长期酒店偏好，后续修改同一计划时重新校验版本 |
| 这次住全季 | `{"mode":"temporary","hotel":"全季"}` | 在该计划内覆盖长期偏好，保留原报价和预算 |
| 还是住刚才那家 | `{"mode":"recent"}` | 只在当前用户、同一 session_id 的最近 10 条计划回执中找有权访问的明确选择 |
| 这次不考虑酒店偏好 | `{"mode":"off"}` | 关闭该计划的偏好应用，保留长期记录 |

同一轮给出本次酒店和历史偏好时，本次酒店优先。两条互相矛盾的临时选择返回 422。短期记忆仅引用酒店名，不继承其他计划的价格、住宿标准或行程。推荐结果不会自动成为偏好。未找到偏好时追问本次选择。仅提到“下周”时，pending_week_start 记录该周周一，实际 start_date 仍为空，天气任务等待具体日期。

返回的 hotel_choice 区分来源 source、偏好 preferred 与推荐 recommended。酒店名按完整名称匹配。优先选择同时满足总预算和用户提供的住宿标准的偏好酒店，否则从已核算的可行报价中找总价最低的备选。缺少标准时仅展示核算结果。此处没有对接企业报销审批。例如亚朵每晚 480 元、全季每晚 380 元，两晚均在总预算内。住宿标准每晚 500 元时可推荐偏好的亚朵，标准降至 400 元时改为建议全季。

### 可选 PostgreSQL 和 Redis

默认在本机 SQLite 保存偏好。安装 `python -m pip install -e ".[dev,memory]"` 后，可在服务端设置以下环境变量再启动。密钥由本地环境注入，不要提交到仓库。

| 变量 | 行为 |
| --- | --- |
| TRAVEL_POSTGRES_DSN | 指向独立 PostgreSQL 数据库，启动时建 travel_preferences 表。默认只替换长期偏好存储。切换后端不会自动迁移旧数据 |
| TRAVEL_JOURNAL_BACKEND | 默认 sqlite。设为 postgres 后，预算回执、计划版本、幂等记录和最近 10 轮历史与长期偏好共用 PostgreSQL，需配置 DSN |
| TRAVEL_REDIS_URL | 启用 Redis 偏好缓存，TTL 300 秒。未配置时直接读取数据库，Redis 断开或缓存格式损坏时回源 |

每次更新在数据库事务中校验版本并生成随机缓存标识，提交后删除旧缓存。读取时先查数据库的当前标识，再读 Redis，即使旧请求晚到并回填旧键，后续读取也不会使用旧键。此策略每次仍有一次数据库查询，单字段偏好可保持缓存关闭。已配置的数据库启动失败会阻止启动。运行中无法读取偏好时，计划仍可返回费用核算结果并提示偏好不可用。

默认使用单用户 local。私有试点可通过 TRAVEL_AUTH_MODE=accounts 和 TRAVEL_ACCOUNTS 配置用户、租户、技能和政策范围。参见[只读检查、迁移和用户隔离](docs/single-host.md#迁移任务记录)。追踪中的 plan.memory 仅记录来源、是否命中与是否不可用，不上传酒店名。

用 `python -m pytest -q tests/test_memory.py` 检查隔离、选择优先级、运行结果和真实写入状态。另可用独立的测试库设置 TRAVEL_TEST_POSTGRES_DSN 和 TRAVEL_TEST_REDIS_URL 后运行 `python -m pytest -q tests/test_preference_services.py`。集成测试会建表并写入随机测试用户，未提供测试服务时自动跳过。

## 四轮跑通天气、酒店比较与预算核算

启动上面的本地服务后，另开终端，在项目根目录使用同一虚拟环境和同一 TRAVEL_TOKEN。运行 [examples/plan.py](examples/plan.py)，Windows PowerShell 用 `.\.venv\Scripts\python.exe examples/plan.py`，macOS / Linux 用 `.venv/bin/python examples/plan.py`。脚本请求真实 Open-Meteo 服务，使用示例报价，无需模型密钥。也可以在 [接口页面](http://127.0.0.1:8000/docs) 手动提交以下请求。

**第一轮**　在 Authorize 中填写服务令牌，选择 `POST /api/v1/plans`。每次新建任务使用全新的 Idempotency-Key，例如随机 UUID。

```json
{
  "session_id":"S001",
  "message":"明天从北京去杭州出差三天，预算3000元，帮我查一下天气，比较亚朵和全季的住宿费用，再看看预算够不够。"
}
```

返回 intents、共享信息 trip、每项任务 tasks、待补字段 missing 以及汇总 answer。酒店晚数必须单独确认。同名地点不明确时，补充省州后再查预报。

**第二轮**　换一个新的 Idempotency-Key，填入真实 run_id 和刚返回的 version。

```json
{
  "session_id":"S001",
  "run_id":"4b5697d0-e1fe-4910-99b0-d3ec8a6a236d",
  "expected_version":1,
  "message":"省份浙江，住2晚，非住宿费用合计1500元，亚朵每晚480元"
}
```

此时亚朵总价为 2460 元，仍需全季报价才能比较。天气服务异常不阻止费用核算。

**第三轮**　沿用同一 run_id 和 session_id，expected_version 改成 2，换新请求键，message 填“全季每晚380元，住宿标准每晚400元”。也可用下列 updates 替代 message，两者选一。

```json
{
  "session_id":"S001",
  "run_id":"4b5697d0-e1fe-4910-99b0-d3ec8a6a236d",
  "expected_version":2,
  "updates":{"budget":{"hotels":[{"name":"全季","nightly":380}],"nightly_cap":400}}
}
```

酒店按名称合并报价。全季合计 2260 元，比亚朵少 200 元。亚朵两晚合计超住宿标准 160 元。若用户只修改预算，仍使用已有报价。修改已明确的目的地会清除原省份、报价、住宿标准和非住宿费用，等待新数据。

**第四轮**　沿用任务，换新请求键，expected_version 改成 3，message 填“预算改成2200元”。此时亚朵超预算 260 元，全季超预算 60 元。仅预算和比较需要重新计算。若上次天气查询超时，系统会保留失败提示，用户可在下一轮发送“查天气”单独重试。

| 业务状态 | 处理方式 |
| --- | --- |
| WAITING_INPUT | 查看 missing 和各任务状态，补齐本轮缺项 |
| PARTIAL | 部分任务失败或预报范围不完全覆盖行程，查看 tasks |
| FAILED | 查看 tasks 的 error。若排程无解，修改冲突约束后用新请求键继续同一任务 |
| SUCCEEDED | 所有请求均已执行，仍需查看预算和住宿超标额 |

- `GET /api/v1/plans/{run_id}` 获取最新版本。同键同内容重发返回原回执，旧版本修改或同键不同内容返回 409。预算聊天与多意图请求的键空间相互独立。
- updates 可包含 intents、origin、city、region、departure、days、hotel_names、budget、itinerary、policy_question。新意图追加到原任务，空值不清除历史字段。支持 weather_query、trip_compare、budget_estimate、itinerary_plan、policy_query。变更酒店名单请在 updates 中提供完整 hotel_names。
- 日期支持今天、明天、后天、下周一至下周日以及 YYYY-MM-DD，按北京时间在该轮解析后固定。天气以目的地当地日历日匹配。指定日期未指定天数时只取当天，未指定日期时展示当前情况和可用的逐日预报。地点、出发日期和天数均未变化时，天气结果可在同一北京时间自然日内复用 30 分钟。
- 先用规则解析明确的中文短句，无法匹配时可选用 AgentScope 结构化解析，这会将本轮消息发送到所配置的模型服务。也可直接提交结构化 updates。不在数据库写事务中等待模型和天气服务。高德地点与驾车查询通过单项技能提供，尚未接入自动订票或实时酒店询价。

## 任务依赖、失败与重算

`/api/v1/plans` 从授权后的意图生成本轮依赖图。服务端注册技能时声明可选依赖，用户和模型都不能自行指定依赖或注入上游结果。[调度器](backend/src/travel/dag.py) 先检查缺失节点和环，再通过 asyncio.TaskGroup 启动任务。任务只等待自己的前置节点。接口等到整轮结束后一次返回，tasks 按用户意图顺序展示。

| 情况 | 行为 |
| --- | --- |
| 天气、预算、比价同时请求 | 天气与核算并发。核算一完成，比价就读入该结果排序，不等待天气，不重复核算 |
| 只要求比价 | 直接调用比价技能，在其中核算报价，不额外请求预算技能权限 |
| 缺少第二份报价 | 可先核算已提供的报价，仅比价等待补充。缺项任务不调用工具 |
| 预算核算失败且比价输入齐全 | 比价记录 dependency_failed，调用次数为 0，独立的天气结果仍可用 |
| 天气超时、网络错误或收到无 Retry-After 的 502、503、504 | 仅在多意图接口内，等待 150 毫秒后最多重试一次。一次天气技能调用上限 12 秒，两次合计含等待上限 15 秒。限流、格式错误、缺参均不自动重试 |
| 天气失败后仅改费用 | 天气任务记录 previous_failure，调用次数为 0。明确再查天气或更改地点、日期、天数后可再次执行 |
| 已有结果且仅修改一部分输入 | 先应用出行变更和报价失效规则，再检查缺项。核算输入未变可复用成功结果。重新核算会使下游比价失效。天气单独判断时效 |

**读取执行记录**　每个 task 的 depends_on 记录前置任务，attempts 表示本轮技能调用次数。一次天气技能可能包含地理编码和预报两次 HTTP 请求。reused 表示复用前一版本结果。start_ms 是依赖就绪后相对本轮调度开始的偏移，duration_ms 包含节点自身执行和重试等待。execution_ms 是整张图的实际耗时，排除意图提取、存储和 HTTP 往返。并发节点耗时不可直接相加。

**本地统计**　运行 `python evals/plan_metrics.py var/travel.sqlite3`，若自定义 TRAVEL_DB 请替换路径。工具只读已提交的 plan_turns，按有无技能调用分别统计整轮耗时。每项技能仅对实际执行的节点计算 P50 和 P95，按升序取第 ⌈样本数 × 分位数⌉ 项。另列出额外尝试次数、复用次数、未执行次数和执行后失败的节点数。同键重放不新增样本，缺少计时字段的旧记录排除。样本少时只适合调试，无法推断线上端到端延迟。

## 原有预算对话

打开 [接口页面](http://127.0.0.1:8000/docs)。在 Authorize 中粘贴上一步生成的本机令牌，不加 Bearer 前缀。展开 `POST /api/v1/chat`，点击 Try it out，在 Idempotency-Key 填 `R001`，请求体替换为以下内容。

```json
{
  "session_id": "S001",
  "message": "总预算3000元，住2晚，非住宿费用合计1500元，酒店亚朵每晚480元，酒店全季每晚380元，住宿标准每晚400元"
}
```

第一轮预计返回亚朵 2460 元、全季 2260 元。两者均在总预算内，亚朵两晚合计超住宿标准 160 元。第二轮把 Idempotency-Key 换成 `R002`，用实际返回的 run_id 替换下面的示例 UUID。

```json
{
  "session_id": "S001",
  "run_id": "4b5697d0-e1fe-4910-99b0-d3ec8a6a236d",
  "expected_version": 1,
  "message": "预算改成2200元"
}
```

这时两个方案分别超预算 260 元和 60 元。用 `GET /api/v1/runs/{run_id}` 可查询当前版本。

## 输入与返回约定

- 每次使用 message 或 budget 其中之一。离线文本规则按上例中的明确短句匹配，也可只给出“住2晚”等一项。无法整体匹配且未配置模型时返回 422。非标准句子可直接用结构化输入。
- HTTP 200 表示本轮处理结束。缺少数据时返回 WAITING_INPUT 和缺失字段，补充时带上 run_id 与最新 expected_version。SUCCEEDED 表示核算完成，即使所有选项都超预算也会返回差额。
- 提交新一轮时换请求键。相同用户、相同键与内容返回当时的回执。请求键冲突或版本过期返回 409。修改同一预算任务生成下一版回执。更新中省略的字段保留，显式 null 清空该字段，更新 hotels 会整组替换。改变住宿晚数不会自动推算其他费用。
- 金额最多两位小数，建议用字符串提交，返回值以十进制字符串表示。缺失 nightly_cap 时超标额为 null。非住宿费用为零需要显式填 0。
- 当前同步返回核算结果。原设计中的异步队列与 SSE 尚未接入。酒店偏好请使用 /api/v1/plans。

等价的结构化请求如下。

```json
{
  "session_id": "S001",
  "budget": {
    "limit": "3000", "nights": 2, "other_total": "1500", "nightly_cap": "400",
    "hotels": [{"name": "亚朵", "nightly": "480"}, {"name": "全季", "nightly": "380"}]
  }
}
```

## 直接调用五个只读技能

在接口页面完成授权后，用 `GET /api/v1/skills` 查看可用技能、超时和输入输出 Schema。展开 `POST /api/v1/skills/{name}`，在 name 填技能名，请求体直接放参数。此路径不要求模型、session_id 或幂等键，不修改聊天回执。响应包含 skill 和 result，需检查 result.status。

| 技能名 | 输入 | 结果 |
| --- | --- | --- |
| budget_estimate | 上例中 budget 的内部对象 | 各项费用、余额和住宿超标额，缺项时列出 missing |
| trip_compare | 同一行程的至少两个酒店报价，其他字段与估算相同 | 按总价排序，列出并列最低价酒店 cheapest、最高最低差价 price_spread、同时满足两项标准的 within_both_limits |
| itinerary_plan | 上文 itinerary 内的字段，加上 start_date 和 days | 每项活动的日期、起止时间及前序通勤，或待补信息和冲突原因 |
| policy_query | 城市 city、日期 as_of、问题 question，可选 hotels 和 nights | 适用条款、版本、住宿标准与超标额，或无法判断的原因 |
| weather_query | 城市 city，可选省州 region | 当地实况和逐日预报，含时区、时间和来源。高德按实际返回日期覆盖，和风与 Open-Meteo 为五天 |
| place_search | city、keyword | 高德地点候选和编号，需配置 AMAP_WEB_KEY |
| driving_route | city、origin、destination，可选 origin_id、destination_id | 高德驾车距离和单向通勤分钟数 |
| web_search | query | Tavily 公开网页摘要，只支持显式调用 |

例如，name 填 `trip_compare`，提交以下内容。

```json
{
  "limit":3000, "nights":2, "other_total":1500, "nightly_cap":400,
  "hotels":[{"name":"亚朵","nightly":480},{"name":"全季","nightly":380}]
}
```

全季总费用 2260 元，亚朵 2460 元，价差 200 元。两者均在总预算内，全季符合每晚住宿标准。若不提供 nightly_cap，within_both_limits 为 null。已提供全部信息但没有方案符合两项条件时返回空数组。

再将 name 改为 `weather_query`，提交以下内容。

```json
{"city":"杭州","region":"浙江"}
```

未启用高德天气或和风天气时，天气调用把城市名发送给 [Open-Meteo 地理编码](https://open-meteo.com/en/docs/geocoding-api)，在服务端按省州过滤前三个候选，再将坐标发送给 [Open-Meteo 天气服务](https://open-meteo.com/en/docs)。优先使用中文地名。没有唯一匹配时返回 WAITING_INPUT，核对 candidates 后重新提交完整参数。该接口不记忆上次的地点。请结合返回的当地时间与日期阅读数据。服务不可用或数据不完整返回 502，超时返回 504。

## 使用 AgentScope 选择一个技能

配置下文的模型后，`POST /api/v1/ask` 接受单条只读问题，例如 `{"message":"浙江杭州这五天天气如何？"}`。此入口会向模型服务发送本轮问题，每次请求都可能产生费用。服务先筛选授权工具，再通过 AgentScope Toolkit 生成可见工具列表。模型只负责提出一次调用，应用核对参数后执行工具并直接返回结构化结果。模型没有选择工具或提出多个调用时返回 422。未配置模型时返回 503，可改用上面的直接调用。

这两个入口不读取历史记录。多意图对话请用 /api/v1/plans。仅需连续补充或修改预算请使用 `/api/v1/chat`。默认本机身份可直接调用五个技能。/ask 默认开放天气、预算与比价，启用高德后增加地点和驾车查询。排程约束必须由结构化输入或已支持的文本句式提供。嵌入应用时可向 create_app 传入 grants，按服务端用户标识指定允许的技能集合，未列出的用户没有权限。工具查询和执行共用同一份授权配置。

## 可选的 AgentScope 文本提取

在同一虚拟环境中运行 `python -m pip install -e ".[dev,agent]"`，设置 TRAVEL_MODEL、TRAVEL_MODEL_KEY 和可选的 TRAVEL_MODEL_URL（兼容 Chat Completions 且支持指定工具调用的服务根地址，通常以 /v1 结尾），再启动服务。默认关闭，不需要密钥即可运行上述案例。

若启用，规则无法完整解析时会把当前 message 发送给所配置的模型服务，可能产生费用。AgentScope 2.0 负责结构化提取。服务检查阿拉伯数字金额、明确的晚数和酒店名是否出现在原文，核算始终由 Python 执行。请复核返回的 budget，数字存在也可能被模型分错类别。不要将敏感资料或密钥写入聊天消息。

在 `/api/v1/plans` 中，若只缺住宿晚数，回复“三晚”即可。只缺总预算或非住宿费用时，可直接回复金额或 0。还有多个缺项时，单独回复数字会返回 422，原计划保持不变。使用模型时，服务还会传递限定范围内的已有任务名和待填字段名，历史消息、偏好与报价保留在服务端。

若提取结构无效、遗漏了明确的需求或误推住宿晚数，服务会附上固定错误码和纠正提示，最多重新提取一次，两次共用 25 秒。模型服务异常、没有原文依据的城市或金额直接失败。只有校验通过才进入调度。

在 /api/v1/chat 中，每轮文本提取创建独立的 BudgetAgent。它只能调用一次 GenerateStructuredOutput，模型和 SDK 重试都已关闭。模型请求超时 20 秒，提取流程总超时 25 秒。规则命中与已完成请求的回放不会调用模型。只有通过校验的结果才能写入新版本，提取失败可用原请求键重试。

### 用本地配置测试百炼

安装 `python -m pip install -e ".[dev,agent,trace]"`。首次使用时将 [.env.example](.env.example) 复制为 `.env`，只在本地文件中填写与接入地域匹配的密钥。已有配置时请勿覆盖。不要提交或分享 `.env`。项目不会自动读取该文件。

在已激活的虚拟环境中，从仓库根目录运行下面的命令。它显式加载配置，使用一条虚构的预算与天气需求测试模型，可能产生调用费用。天气响应固定。预期 `passed` 和 `skill_calls` 均为 1。常规路径 `model_calls` 为 1，触发一次修复时为 2。

```bash
python -m dotenv -f .env run -- python -m evals.e2e --suite probes --case forecast_with_allowance --llm
```

要让本地服务也读取该文件，先按启动说明设置应用自己的 `TRAVEL_TOKEN`，然后运行 `python -m uvicorn travel.main:from_env --factory --host 127.0.0.1 --env-file .env`。两个凭据用途不同。北京地域兼容接口上的 Qwen3.7 Flash 和 Plus 会显式关闭思考模式，便于 AgentScope 指定结构化输出函数。

## V2 泛化与长对话评测

[评测方法和一键运行](docs/evaluation-v2.md) · 450 条新增合成会话，开发 300 条，留出 150 条。纯规则开发基线 201/300，尚未运行 V2 留出集。原 500 条继续作为 V1 回归。

## 500 条分层会话评测

[实验方法、首测结果与复现命令](docs/stratified-evaluation.md)覆盖 7 类任务，按场景模板划分为开发集 400 条和测试集 100 条。分别记录规则验收、模型调用与抽样回答质量。数据、预期和校验值见[冻结语料](evals/data/v1/manifest.json)。

## 真实模型与中文需求提取评测

[V0.14 千问与 Langfuse 云端评测](docs/cloud-evaluation.md)覆盖 38 个已知回归场景。46 轮请求中有 23 轮调用了千问，这部分请求的 P50 为 3.83 秒，P95 为 7.86 秒。已从美区项目读回并核对全部 253 个节点和 429 个评分。

[复现步骤、逐组结果与失败记录](docs/language-evaluation.md) · [中文场景](evals/language.py) · [新增验证场景](evals/holdout.py)

在仓库根目录运行。默认仅使用规则。配置好 TRAVEL_MODEL、TRAVEL_MODEL_KEY、TRAVEL_MODEL_URL 并显式加上 `--llm` 后，只有规则无法完整识别的请求才交给 AgentScope。模型只能提取天气、预算和酒店比较相关的字段。语料使用固定的虚构行程，天气返回固定数据。回归未全部通过时命令返回 1，仍会保存报告。

```bash
python -m pip install -e ".[dev,agent,trace]"
python -m evals.e2e --suite language --report var/evals/language-rules.json
python -m evals.e2e --suite language --llm --report var/evals/language.json
python -m evals.e2e --suite probes --llm --report var/evals/probes.json
python -m evals.e2e --suite holdout --llm --report var/evals/holdout.json
```

Qwen3.7 Flash 首次运行新增的 12 个场景时通过 10 个。两个失败场景均涉及行程天数，后续已纳入回归。详见评测记录中的分组结果和调用量。报告按场景记录首次失败环节，保留每轮的检查结果、调用次数和模型用量。默认的 16 个端到端回归场景仍使用无生成模型的路径。

## 可选的 Langfuse 追踪

[失败复跑、模型费用与上报核验](docs/observability.md)提供完整命令、指标解释与本地实测记录。所有评测默认关闭上报。

本项目通过独立的 OpenTelemetry Provider 向 [Langfuse OTLP 接收端](https://langfuse.com/integrations/native/opentelemetry) 批量发送数据。可单独安装 `python -m pip install -e ".[dev,trace]"`，也可用 `.[dev,agent,trace,memory]` 启用 Agent、追踪与外部记忆依赖。在启动服务的终端配置以下环境变量，密钥请通过本地凭据管理方式注入。

| 变量 | 值 |
| --- | --- |
| TRAVEL_TRACING | 设为 1 开启，其他值或未设置时关闭 |
| LANGFUSE_BASE_URL | 所在区域的服务根地址，如 https://cloud.langfuse.com 或本机 http://localhost:3000，程序自动追加 /api/public/otel/v1/traces |
| LANGFUSE_PROJECT_ID | 项目 ID，取自项目设置 |
| LANGFUSE_SECRET_KEY | 对应项目的 Secret Key，仅服务端使用 |

1. 检查 `GET /healthz` 中的 tracing。true 只表示导出器配置完成，不能证明平台已接收数据。
2. 提交上面的报价请求，复制响应头 X-Trace-Id，在 Langfuse 中按 ID 查找。每个被采样的请求独立追踪。同一预算的多次修改可按根节点 metadata.run_id 关联。追踪遵循 OpenTelemetry 采样设置，未采样的请求没有该响应头。
3. 展开 travel.chat。首次文本请求经过 turn.preflight 和 budget.route。只有需要模型时才有 budget.extract 和子节点 budget.model。写入新版本时 turn.commit 下有 budget.assess。同键重放沿用原回执，不重复核算。
4. 追踪包含执行耗时、路由、结果状态、服务端生成的任务 UUID、版本、计数、模型名及服务商返回的 Token 数。业务埋点不采集用户原文、报价、用户身份、会话标识、请求键或异常原文。追踪覆盖预算聊天、只读技能与多意图任务。travel.plan 下的 plan.extract、plan.task 与 plan.commit 分别记录提取、各项任务状态及版本提交。根节点另记调度耗时、重试及复用计数，plan.task 记录依赖、调用次数、起始偏移和耗时。技能根节点 travel.skills 下记录 `skill.<名称>`，模型选工具时另有 skills.select。鉴权失败、进入处理器之前的校验失败和 GET 接口未埋点。

未配置密钥或缺少追踪依赖时，服务记录警告并关闭追踪。异步导出失败或队列满时可能丢失追踪，不改变预算回执。不要将此追踪用作业务审计账本。

## 端到端回归与 Langfuse 评分

从仓库根目录运行以下命令。首条评测命令在进程内启动 FastAPI，用临时 SQLite、固定的天气响应、示例政策和规则解析完成整套回归。最后一条命令只复跑单个场景。

```bash
python -m pip install -e ".[dev,trace]"
python -m evals.e2e --report var/evals/latest.json
python -m evals.e2e --case policy_followup
```

每个场景有独立数据库。评测命令不读取生产数据库、模型服务或天气服务配置。

[场景定义](evals/scenarios.py)覆盖 16 个任务、34 次计划请求。包含五项技能联合调用、预算边界、报价追问、政策失效、偏好覆盖、行程冲突修复、天气重试与限流，以及重复请求、旧版本写入和跨用户访问。以 `request_replay` 为例，第二轮应取回与第一轮相同的回执，实际工具调用为零，数据库仍只有一个版本。第三轮沿用同一请求键但修改内容，应返回 409，且不引入新记录。

| 检查维度 | 判定依据 |
| --- | --- |
| 任务结果 outcome | HTTP 状态、业务状态、指定的结构化字段和必要回答片段。正确拒答、追问和冲突提示按各自的期望判定 |
| 执行轨迹 trajectory | 从实际 OpenTelemetry span 统计各技能调用次数，对照预期意图和任务回执。检查前置依赖的先后关系，允许独立节点并行 |
| 环境状态 state | 每轮从数据库回读全部历史版本和偏好，同时用原用户和另一用户请求最新回执，检查误写、重复记录和越权读取 |
| 效率 | 每轮从提交请求到收到响应的耗时和技能调用次数。P50/P95 取升序第 ⌈样本数 × 分位数⌉ 项，排除准备数据、回读和上传时间 |
| 可靠性 | 天气超时或连续 503 最多尝试两次，429 不重试。用例还验证失败后独立任务能否完成、同键重放是否引发额外调用 |

**统计口径**　每个场景只执行一次，包含规定的多轮交互、最多一次结构化提取修复和内部工具重试。全部轮次通过才算一个成功任务。场景异常仍留在分母。报告中的 `task_pass_at_1` 是本次通过场景数除以所选场景数。它用于开发回归，无法代表真实流量下的模型表现。政策检索的 30 道开发题与排程的 500 个合成样本单独统计。

**排查失败**　查看报告的 `summary.failed_cases`，再按场景名定位 `cases[].turns[]` 中的错误字段和 `trace_id`。例如，回答金额正确但出现 `trajectory.skill_calls` 时，应核对重复调用或缓存失效。[评测器测试](tests/test_e2e.py)故意引入错误金额、重复执行、偏好误写、场景崩溃和检索降级来检查评分逻辑。

**可选上报**　配置上表中的三个 LANGFUSE 变量，并为评测使用独立的测试项目。仅显式添加 `--langfuse` 时发送，独立于在线服务的 `TRAVEL_TRACING` 开关。

```bash
python -m evals.e2e --langfuse --report var/evals/export.json
python -m evals.verify --report var/evals/export.json
```

[导出器](evals/publish.py)核对每轮响应的 Trace ID 后，先发送 OTLP，再向 [Langfuse Scores API](https://langfuse.com/docs/evaluation/evaluation-methods/scores-via-sdk) 分批提交评分。每轮有 `travel.outcome`、`travel.trajectory`、`travel.state`、`travel.latency_ms` 和 `travel.skill_calls` 五项。每个场景仅在末轮记录一次 `travel.task_pass`。完整运行对应 34 条 Trace 和 186 个评分。评分 ID 由评测版本、Trace ID 和指标名确定，备注只包含版本、检索方式、场景名和轮次。重新运行会产生新的 Trace ID。

评测命令成功退出码为 0，回归失败为 1，导出失败为 2。导出错误会记录失败阶段，已完成的本地评测结果仍写入报告。第二条命令只读回节点与分数。verified 表示已匹配，pending 时可稍后重复核验，不必再次运行评测。自动化测试使用本机接收端，真实云端联调单独运行。

## 存储与测试

默认数据库为 `var/travel.sqlite3`，可通过 TRAVEL_DB 更改文件路径。数据库存储报价、回执和请求指纹，本地启动工厂只使用一个固定用户 local，轮换令牌不会切换身份。请仅在个人本机运行。单进程对同键的文本请求合并调用，跨进程只保证一个版本落库。

在安装开发依赖的 Python 环境运行以下命令。仅安装 dev 时会跳过依赖 agent 或 trace 的集成测试。测试使用实际 AgentScope SDK、预设模型与天气响应、本机 OTLP 接收端。两项数据库联调测试另需配置隔离的 PostgreSQL 与 Redis。

```bash
python -m pytest -q
python -m ruff check backend tests evals examples
python -m ruff format --check backend tests evals examples
```

如本机另有 [V1 仓库](https://github.com/zhangliyuan369/chailv-Personal-Agent/tree/2aa61c8f953bfb1f5d43bb3338174597917afd91)，可运行 `python evals/audit_v1.py ../chailv-Personal-Agent/tests/eval/cases.json`。脚本统计用例，并测试旧规则是否会接受“我不知道。”和多余的工具调用。negative_control_passed 是误通过的反例数，不能作为模型任务成功率。

## 原设计中的完整差旅场景

> 12 月 21 日从北京去杭州出差三天，预算 3000 元，酒店按之前的偏好。第二天下午两点到四点开会，有空去趟西湖。再查一下天气和住宿报销政策。

这个例子里有三个需要分别判断的问题。

- **行程排得下吗？** 会议时间固定，西湖游览可以调整。缺少会议地点时，先问清地点再确认通勤时间。
- **总预算够吗？** 假设交通、餐饮和市内出行合计 1500 元，两晚住宿每晚 480 元，总支出 2460 元。
- **住宿能按标准报销吗？** 假设住宿标准为每晚 400 元，两晚共超出 160 元。需要说明审批条件，并给出合规备选。

以上均为模拟数据。第一版只规划和解释方案，预订、支付和实际提交审批暂不在范围内。

## 设计文档

| 模块 | 关键问题 | 当前产出 |
| --- | --- | --- |
| [01 需求与验收](docs/01-requirements.md) | 如何区分必须满足的条件与个人偏好？ | 用户场景、费用对照、验收条件 |
| [02 Agent 与技能](docs/02-agents-and-skills.md) | 谁做决策，谁执行，谁能写数据？ | 三个 Agent、十二项 Skill、状态所有权 |
| [03 运行框架](docs/03-runtime.md) | 哪一层处理工具调用与中断恢复？ | AgentScope、pi-durable 与业务层分工 |
| [04 总体架构](docs/04-architecture.md) | 如何并行查询，修改需求后重算什么？ | 部署边界、任务依赖图、关键路径 |
| [05 工程组织](docs/05-engineering.md) | 如何切换真实工具与模拟环境？ | 目录规划、依赖关系、评测隔离 |
| [06 请求生命周期](docs/06-request-lifecycle.md) | 接单后进程崩溃或响应丢失怎么办？ | API 草案、Run 状态机、可靠投递与验收用例 |\n\n前端工作台默认由 Compose 的 `web` 服务提供，监听 `127.0.0.1:8080`，通过 Nginx 反向代理访问 API。
