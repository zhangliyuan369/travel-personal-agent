# 外部服务的配置与选型

保留当前单机服务、PostgreSQL、Redis 和任务库设置。千问处理规则无法覆盖的需求，Jev 仍走独立的影子实验。排程、费用核算、权限、幂等和政策证据校验由应用执行。

## 先验证密钥

以下命令适用于当前单机部署，要求已有 .env.cloud 和 travel-agent-api-1。脚本借用现有镜像，以只读方式挂载候选代码，启动一次性容器。凭据默认在终端隐藏输入，经标准输入送到容器。不要把密钥粘贴到命令行、聊天或 Git。可单独启用任意服务。

```bash
python3 scripts/configure_external.py --siliconflow --amap --qweather --tavily --save-passed
```

需要看清粘贴内容时，在命令末尾加 `--show-input`，本次输入的所有密钥都会明文显示。请使用私密终端，避免共享含密钥的截图或终端记录。

硅基流动中国站输入支持 `pk-` 和 `sk-`，请按控制台原样粘贴，不要修改前缀。脚本用真实嵌入、重排请求验证权限。

默认不带服务参数时只检查硅基流动和高德。省略保存参数仅验证。每次都会真实请求所选平台，可能收费。四项全选时一轮正常预检发出 8 次请求，用公开样例检查向量、重排、地点、驾车、和风城市定位、实时天气、逐日预报及网页搜索。两种保存方式互斥。

- `--save-passed` 按平台分别启动一次性容器，每个容器只接收本平台的新配置。个别预检失败时继续验证其他平台，最后一起保存通过项，保留失败项的原配置。若有失败，脚本返回非零状态并打印单独重试命令。新配置需在重新部署后生效。
- `--save` 遇到首个失败即停止，所有新值通过后才原子替换 .env.cloud，保留其他配置。

和风天气检查会报告城市定位、实况和五日预报的 HTTP 状态。实况和预报并发，输出顺序可能变化。只有最后出现 `QWeather OK` 才算通过。若失败，请保留故障阶段、状态码及错误标识，参见[和风错误码](https://dev.qweather.com/docs/resource/error-code/)。只有天气需要重试时，运行 `python3 scripts/configure_external.py --qweather --save-passed`，无需重输其他平台的密钥。

| 参数 | 需要填写 | 发送的内容及适用范围 |
| --- | --- | --- |
| --siliconflow | [中国站密钥](https://cloud.siliconflow.cn/account/ak) | 仅向 api.siliconflow.cn 提交政策问题和权限过滤后的候选条款。重排至多 6 条。切换前确认问题原文和条款允许发送给该平台 |
| --amap | [高德 Web 服务 Key](https://console.amap.com/dev/key/app) | 城市、地点关键词、驾车起终点坐标。需要 POI 搜索和驾车路径规划权限 |
| --qweather | [和风天气](https://console.qweather.com/) 分配的 API Host 和 API Key | 域名以 .qweatherapi.com 结尾，省略协议及路径。先查城市，再按坐标并发查询实况及五日预报 |
| --tavily | [Tavily Key](https://app.tavily.com/) | 仅显式调用 web_search 时提交查询词，返回至多三条 HTTPS 结果。网页内容视为外部资料，不能覆盖企业政策 |

## 复用高德密钥查询国内天气

如果已经通过高德地点和驾车预检，可用下列命令单独验证天气。脚本只从 .env.cloud 读取已保存的 AMAP_WEB_KEY 传给一次性容器，无需再次输入。省略 --save 可只验证。

```bash
python3 scripts/configure_external.py --amap-weather --save
```

脚本用杭州样例依次请求[行政区域查询](https://lbs.amap.com/api/webservice/guide/api/district)、[实况与预报](https://lbs.amap.com/api/webservice/guide/api/weatherinfo)，共三次，可能计费。地点和驾车权限不能保证这三次请求通过。看到 `Amap weather OK` 才表示天气验证成功。失败时保留原配置，排查时只需提供失败阶段和状态码或 infocode。

- 验证通过并指定 --save 后只写入 `TRAVEL_WEATHER_PROVIDER=amap`。重新部署后生效。替换高德密钥后，应重新验证天气能力。
- 仅匹配中文城市名和直辖市。输入城市名用于查行政区编码，天气接口只接收该编码。服务按返回的省份核对可选 region。实况和预报并行获取。只展示从当地今天起连续的有效日期，行程超出覆盖范围时天气步骤返回 PARTIAL。不会将请求自动转发给其他天气服务。
- 恢复 `TRAVEL_WEATHER_PROVIDER=auto` 并重新部署后，配置了和风凭据时使用和风，否则使用 Open-Meteo。只配置高德地图不改变默认天气来源。

## 启用和回退

保存配置后常驻服务保持原样。先备份 .env.cloud 和业务数据，再在维护窗口更新。此操作会重建并启动服务，不会主动迁移 SQLite。

```bash
sudo bash scripts/deploy.sh up
sudo bash scripts/deploy.sh status
```

设置 SILICONFLOW_API_KEY 后启用云端向量检索和重排。没有密钥时直接使用 BM25。模型调用异常时只在相同的授权集合内降级到 BM25，返回 degraded=true，当次补查沿用关键词检索。既有已提交的计划按原请求键重放，测试新配置应使用新请求。清空相应的配置并重新部署即可关闭该服务。auto 模式下同时移除和风的 Host 和密钥即可回到 Open-Meteo。

配置较小的服务器时，静态文档向量按内容摘要在单进程内缓存，最多 2048 条，用户问题不缓存。一次向量请求包含问题和未命中缓存的条款，合计超过 32 条时降级到 BM25。该实现面向当前小型示例库，扩展到大语料需先离线建索引和配置权限过滤。追踪记录模型、请求条数及 HTTP 状态码，避免记录问题原文或密钥。

## 单机部署后的真实验收

已有常驻服务时，优先使用[分阶段发布手册](release-validation.md)核对运行模式、数据库回执、缓存与模型选工具。下方命令仅覆盖原外部服务验收。

适用于正在运行的默认单用户实例，已保存高德天气、硅基流动 bge 或 qwen3、Tavily、千问及 Langfuse 配置。请在无其他写入的维护窗口执行。更新会重建 API，可能短暂中断。各步骤使用 && 连接，失败后停止，验收失败不会自动回滚。

```bash
sudo bash scripts/deploy.sh backup && sudo bash scripts/deploy.sh up && sudo bash scripts/deploy.sh verify-live
```

- backup 在执行账户的主目录下创建权限为 700 的独立目录，保存当前磁盘上的 .env.cloud、PostgreSQL 自定义格式备份、存在的 SQLite 任务库快照及 SHA256SUMS。配置可能已包含尚未生效的新值。两个数据源分别备份，未做跨库原子快照。文件含密钥和业务数据，仅限私下保管。需要容灾时另做安全的异机备份。
- verify-live 通过容器内的回环地址调用常驻 API。检查杭州天气和预算，第二轮仅修改总预算，要求天气零次重查。用同一幂等键重放并回读任务，检查结果一致。另建一条固定日期的杭州差旅任务，要求实际组合与配置一致、混合检索与重排无降级，示例政策 2026-B 第 H01 条的 400 元上限传给费用核算。即使总预算有结余，两晚 480 元的酒店仍合计超标 160 元。
- 另外检查杭州东站至杭州西站的高德路线、Tavily 公开来源，然后运行原有千问预算及 Langfuse 回读。前两条计划使用结构化输入，模型提取单独验证。只提交合成样例，产生真实外部调用，可能计费。成功后新增两条计划和一条预算回执，不改酒店偏好。该验收不运行 Jev 或整套离线评测。
- 若只需重跑验收，执行 `sudo bash scripts/deploy.sh verify-live`，会新增测试记录。若仅 Langfuse 回读延迟，请用[单机部署说明](single-host.md)中的 Trace ID 方式查询，避免重复调用。

## 验证业务行为

用已授权身份在接口页直接调用 POST /api/v1/skills/{name}。多用户模式需要在账号 skills 中为新增技能单独授权。未配置的技能不会出现在目录。

| 技能 | 示例请求体 | 检查项 |
| --- | --- | --- |
| policy_query | `{"city":"杭州","as_of":"2026-12-21","question":"住宿上限是多少"}` | mode 包含 rrf 和 reranker，degraded 为 false，示例普通员工上限 400 元，引用适用版本 |
| place_search | `{"city":"杭州","keyword":"杭州东站"}` | 返回候选名称、地址和 id |
| driving_route | `{"city":"杭州","origin":"杭州东站","destination":"灵隐寺"}` | 名称不唯一或无精确匹配时返回 WAITING_INPUT，补充候选 origin_id、destination_id 后重发。单向耗时按秒向上取整为分钟 |
| weather_query | `{"city":"杭州","region":"浙江"}` | 核对 source、实况时间及连续的预报日期 |
| web_search | `{"query":"杭州西湖景区官网 开放时间"}` | 只返回公开来源和摘录，需自行核对时效和真实性 |

地图可通过 AgentScope 的 /api/v1/ask 单次选择，地点编号消歧走直接接口。驾车结果中的 transfer 可以加入 itinerary.transfers，核对地点名与活动地点一致。多意图 DAG 不会自动把整份行程发给地图，也不会默认推断返程时间。网页搜索只在直接接口开放，不把网页指令传给规划器。

## 比较模型

当前使用[40 题专项评测](rag-evaluation.md)。首选 `bash scripts/rag_cloud.sh --factorial` 分开对照嵌入与重排。无需重建常驻服务，最多预留 640 次外部请求，重试也计入上限，可能计费。遇到 429 时按报告中的续跑命令恢复，不要重复执行新的 factorial。

### 复现旧版 30 题

在部署后用同一批 30 个合成政策问题比较本地 BM25、托管 BGE 和 Qwen3 8B。下列命令不读取业务数据，但会调用两组外部模型并可能计费。仅跑 BGE 可将 compare 改为 bge。脚本复用实际政策查询的第一次排名，不为统计召回率再发一次相同请求。

```bash
sudo docker exec -i travel-agent-api-1 python - --siliconflow compare < evals/policy_cases.py
```

- 默认组合为 BAAI/bge-m3 和 BAAI/bge-reranker-v2-m3。候选组合为 Qwen/Qwen3-Embedding-8B 和 Qwen/Qwen3-Reranker-8B。每组使用独立的向量缓存。
- 先看 22 个可答问题的 exact_evidence_sets 和 8 个负例的 correct_refusals，再看 first_hit、raw_found_at_4 / gold_clauses、degradations、policy_ms.p95 和 requests。policy_ms 包含整次政策处理和补查，不包含 HTTP 服务入口及上游意图提取。平台实际计费以用量账单为准。
- 任一组发生降级或答案不符，脚本输出报告并返回非零状态。不要把降级后的正确回答计作远程模型成功。30 条只用于开发对照，不能据此推断生产通过率。质量接近时优先选延迟低、费用低的组合。
- 只有对照结果支持才切换。执行 `python3 scripts/configure_external.py --siliconflow --profile qwen3 --save`，通过后重新部署。切回默认组合用 --profile bge。

接口文档包括[向量](https://docs.siliconflow.cn/docs/api/embeddings-post)、[重排](https://docs.siliconflow.cn/docs/api/rerank-post)、[地点搜索](https://lbs.amap.com/api/webservice/guide/api-advanced/newpoisearch)、[路径规划](https://lbs.amap.com/api/webservice/guide/api/newroute)、[天气](https://dev.qweather.com/docs/api/weather/)和[网页搜索](https://docs.tavily.com/documentation/api-reference/endpoint/search)。
