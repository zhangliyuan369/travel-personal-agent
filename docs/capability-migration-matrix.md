# 原项目功能迁移矩阵

[架构基线](architecture-v3.md) · [原技能目录](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/README.md) · [现有注册表](../backend/src/travel/skills.py) · [可编排意图](../backend/src/travel/intents.py) · [验证记录](verification-2026-12-23.md)

本表以原项目的 12 份 SKILL.md、前后端和运行时代码为需求来源。原文中的样例数字、假定配置和提示词代表历史行为或设计意图，不能直接作为有效的企业政策或线上实测结果。

**判定方法**　“部分”表示已有相关用户路径，仍缺关键业务行为。“待建”表示尚未找到等价的完整用户入口。“具备”仅覆盖标明的窄范围。每行最终需留下对应测试、业务状态断言和必要的交互证据，之后才能标为“完成”。验收编号是本表的需求编号，与仓库已有 S 编号分开使用。

## 一、业务能力

| 编号与原定义 | 现有基础及缺口 | 必须补齐的用户行为与新增验收 |
| --- | --- | --- |
| B01 [ask-question](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/ask-question/SKILL.md) | 部分。policy_query 支持条款引用、版本、权限和拒答，示例库限于差旅政策 | 覆盖标准、报销、预订、FAQ、紧急处理、平台、城市、环保。用同名不同版本及跨租户题核对引用。外部网页不能成为公司条款 |
| B02 [query-info](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/query-info/SKILL.md) | 部分。weather_query 支持预报。web_search 显式直调，未并入复合问答 | 天气和公开检索可同时请求，输出时间、来源、覆盖日及摘要。网页不可用仍保留天气，同名地先消歧 |
| B03 [plan-trip](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/plan-trip/SKILL.md) | 部分。已有固定活动、时间窗、给定日期和通勤排程，缺自动候选与跨日分配 | 只给起终点、日期、偏好也能生成交通、住宿、活动、开放时间和地图，补问必要缺项。候选需带依据，活动预算、天气和路线共同影响选择，锁定会议重新求解 |
| B04 [memory-query](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/memory-query/SKILL.md) | 部分。可读最近选择、偏好、指定任务。缺自然语言跨会话历史查询 | 能回答上次去杭州住哪家、当时为什么更换，返回对应行程和版本。删除后不可召回，无法确定时明示 |
| B05 [preference](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/preference/SKILL.md) | 部分。显式写入、按版本更新及清除单个酒店偏好 | 支持酒店列表、航司、座位、房型、餐食、常驻地、预算档和受控扩展字段，支持追加、替换、去重、撤销。临时改变绝不静默改写长期偏好 |
| B06 [budget-check](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/budget-check/SKILL.md) | 部分。可按城市、职级、生效期取住宿上限，其他主题可检索 | 将城市分档、特殊地区、餐饮、交通及例外转为版本化规则，返回分项标准及依据。历史样例标准可在隔离示例档重放，缺正式制度时只允许标注估算 |
| B07 [compare-fares](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/compare-fares/SKILL.md) | 部分。仅同程多酒店给定价格比较 | 比较高铁、航班、酒店及市内交通的价格区间、全程耗时、便利性及偏好。标注实时、用户给价、历史估算和失效时间，缺来源不冒充实时可订价格 |
| B08 [itinerary-lookup](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/itinerary-lookup/SKILL.md) | 待建。按 run_id 读取不能替代按地点和日期聚合 | 按城市、时间、频次查询已确认行程，排除取消项及重复版本，能从统计下钻对应行程 |
| B09 [weather-alert](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/weather-alert/SKILL.md) | 待建。已有天气数据和覆盖判断 | 结合具体活动、天气和交通提出行装、出行调整和注意事项。未覆盖日期标未知，缺实况的通用建议单列，重排必须重新校验 |
| B10 [expense-estimate](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/expense-estimate/SKILL.md) | 部分。住宿单价乘晚数，其他支出为给定合计 | 支持分项估算住宿、餐饮、城际、市内、活动，返回总额、上下界、超标额、比例与建议。防止“其他合计”与明细重复累计，缺项不能当零 |
| B11 [trip-compare](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/trip-compare/SKILL.md) | 待建。trip_compare 的比较对象是同一趟差旅的酒店，缺整程比较 | 同时比较两个城市顺序或多条完整行程。先过滤硬冲突，再以成本、总耗时、风险和偏好展示权衡。说明两者均不可行的原因 |
| B12 [conflict-check](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/skills/conflict-check/SKILL.md) | 待建。能校验本次日程的内部冲突，缺新计划与历史对照 | 对比已确认日程、跨城缓冲和新安排。识别重叠、重复或通勤不可达，展示受影响行程和最少调整时间。编辑时排除自身旧版本 |

当前 8 项部分覆盖，4 项尚缺等价入口。这个数字描述业务差距。新项目的基础注册是 5 个技能，高德配置增加 2 个，Tavily 增加 1 个。权限还会继续过滤可见集合。单工具可调用不代表多意图入口支持它。

## 二、产品、接口与运行能力

| 编号与原项目依据 | 现状 | 迁移与增强验收 |
| --- | --- | --- |
| X01 [意图识别](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/agents/intention_agent.py) | 部分 | 统一聊天入口覆盖多意图、时间锚点、指代消解、补问、纠错、历史摘要、修改和简单直达。保留现有 chat、plans、ask 协议，提供原请求与响应的适配测试 |
| X02 [敏感请求](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/utils/sensitive_router.py) | 待建 | 在外发模型前分流投诉、退款操作、紧急求助。只问制度可继续检索。租户配置人工通道，未配置时不展示虚构号码。断言外部调用次数为零 |
| X03 [声明式技能](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/utils/skill_loader.py)及[按需加载](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/agents/lazy_agent_registry.py) | 部分 | 注册清单包含能力、版本、权限、输入输出、依赖及重放策略。支持按需加载详细说明、能力发现与校验，文档不能自行授权或执行代码 |
| X04 [调度器](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/agents/skill_dispatcher.py) | 部分 | 保留缺项门控、快速路径、上游信息消费、结果校验、受限纠错、局部复用、失败隔离和最终汇总。用无关慢分支证明依赖就绪即可运行，补跨请求并发限制 |
| X05 [会话接口](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/server.py) | 部分 | 按身份提供状态、偏好、行程历史、聊天记录、会话列举与删除、追踪及统计。旧客户端 user_id 不参与授权。租户间同名会话互不可见 |
| X06 [CLI](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/cli.py) | 待建 | Rich 客户端恢复 help、status、health、clear、history、preferences、exit 和自然语言多轮。clear 只结束当前任务，对齐网页行为 |
| X07 [聊天与卡片](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/web-next/src/components/Chat.tsx) | 待建 | Next.js、TypeScript 恢复会话切换、删除、记忆抽屉及消息卡片。按授权的消息 ID 和版本重放，避免“最新行程”覆盖旧卡片。新增 SSE 断线续读 |
| X08 [行程手册](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/web-next/src/app/trip/page.tsx) | 待建 | MapLibre 路线总览、日期筛选、每日时间轴、交通住宿及注意事项。逐点标明地点是否确认，缺经纬度时保留清单 |
| X09 [差旅足迹](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/web-next/src/app/history/page.tsx) | 待建 | 历史地图、常去目的地、时间线。跨会话聚合按有效行程去重，用户切换后清除缓存 |
| X10 [数据洞察](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/web-next/src/app/insights/page.tsx) | 待建 | 费用与限额、冲突甘特图、方案比价、天气建议四类卡片。金额、时间和证据引用须与指定版本回执一致 |
| X11 [可恢复执行](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/services/pi-durable/src/tasks/skill_gen.ts) | 部分 | 已提交回执可重放。需覆盖原有任务分派记录、模型轮次、生成与解析分段恢复。用故障注入验证重启后无需重做已保存生成，持续不可用时安全停止 |
| X12 [容错与幂等](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/utils/circuit_breaker.py) | 部分 | 现有版本冲突、同键重放和天气重试。补齐按供应商的熔断、预算、限流与探测恢复。不可用时绝不把写操作切到不一致的本地数据库 |
| X13 [指标](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/utils/metrics.py)与[执行追踪](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/utils/execution_tracer.py) | 部分 | 保留健康检查、可读执行历史和聚合指标。按权限查询脱敏 Trace、失败原因和重试。限制采样、保留期及高基数标签 |
| X14 [原评测集](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/tests/eval/cases.json)和[失败回流](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/tests/eval/backflow.py) | 部分 | 独立导入原 100 条单轮及 3 组多轮，保留 rubric 与分层。先核对环境假设和旧标准，再做双版本差异评审。线上失败需脱敏去重并人工定标后回流开发集 |
| X15 [原记忆](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/context/memory_manager.py)与[后端](https://github.com/zhangliyuan369/chailv-Personal-Agent/blob/2aa61c8f953bfb1f5d43bb3338174597917afd91/server.py) | 部分 | 支持本地运行、服务端持久化和经用户确认的历史迁移。区分摘要、偏好、聊天、已确认行程。预检冲突、计数对账、可重复导入、回退演练，保留原数据 |

## 三、验收规则

- 每条需求绑定输入、旧行为依据、预期输出、允许调用的工具与次数、应写和禁写的数据、失败路径、测试证据及版本。特定功能在部署前置条件不足时保留为待验证。
- 先验证旧行为，再验证增强项。比如 B11 需要完整行程对比证据，酒店比价通过不能销项。X11 需要中断中的执行记录，完成后的再次读取不能销项。
- 对旧版可能猜测的价格、政策或自动记忆，保留估算、查询和偏好维护的用户目标，改为来源标注、明确确认、授权隔离。用旧规则的隔离样例检查兼容，用正式政策检查实际权限。
- 不将原项目 12 个技能、新项目 S 编号、新版注册工具数和测试用例总数相互换算。B01–B12 与 X01–X15 全部留有证据后才能宣称完整替代。
