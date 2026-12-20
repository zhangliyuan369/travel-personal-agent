# 评测、成本与 Langfuse 回读

[项目首页](../README.md) · [中文评测口径](language-evaluation.md) · [上报](../evals/publish.py) · [核验](../evals/verify.py)

## V0.14 云端验证

[云端评测记录](cloud-evaluation.md)包含实际调用与费用、模型路径的 P50/P95 和限流处理。核验器新增对每个模型调用的用量、费用和耗时检查。

## V0.13 本地实测

2026-12-20 在同一工作区运行了两项验证。Langfuse 项目凭据未配置，两项均将 OTLP Protobuf 和评分 JSON 发往[本地 HTTP 接收端](../tests/langfuse_sink.py)。接收端从报文解析节点、父子关系和评分，再通过两个查询接口返回，核验程序逐条比较。此阶段未验证云端入库。

| 运行 | 通过场景 | Trace | 读回节点 | 读回评分 | 模型调用 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定流程回归 | 16/16 | 34 | 193 | 186 | 0 |
| V0.12 初测失败的两道时长题 | 2/2 | 2 | 12 | 22 | 2 |

第二行使用真实千问接口，仅重跑 `only_days` 与 `shorter_stay`。两次请求共计 2,667 个输入 Token、91 个输出 Token、0 个报告的缓存命中 Token，按公开单价估算为 0.0006062 元。两道题已用于改进，不能拿这次复跑估计新问题的通过率。

## 本地定位与复跑

在仓库根目录使用同一虚拟环境。以下示例先跑纯规则基线，遇到无法识别的句子会正常生成报告并返回 1。第二条评测命令读取本地 `.env`，只对上次失败的场景启用模型兜底，可能产生调用费用。

```bash
python -m pip install -e ".[dev,agent,trace]"
python -m evals.e2e --suite probes --report var/evals/before.json
python -m dotenv -f .env run -- python -m evals.e2e --suite probes --llm --failed-from var/evals/before.json --report var/evals/recheck.json
```

1. 先看 `failures`。每个失败场景只列首个失败轮次、检查项、HTTP 状态、Trace ID 和提取校验原因。完整的各轮断言仍保留在 `cases`。异常提前退出且没有轮次时，场景仍计入分母。
2. 同一场景从第一轮开始重放，保持上下文与版本正确。复跑只按场景名选择当前代码中同版本的固定题目，不从旧报告执行输入。不会继承上次的模型或上报开关。没有失败、套件不匹配、未知题名或试图覆盖原报告时停止。
3. 查看 `rerun.now_passing` 和 `rerun.still_failing`。切换模型、检索模式或解析策略可能改变结果。专项复跑后仍应运行完整套件，检查其他任务有无退化。
4. 每次评测生成新的 `evaluation_id`，写入该次运行所有根节点的元数据。每轮独立生成 Trace ID，便于从报告找到提取、校验、调度和写入节点。一次任务至多有两次模型提取，第二次也计入用量与成本。

## 上报与核验

将测试项目的 `LANGFUSE_BASE_URL`、`LANGFUSE_PROJECT_ID`、`LANGFUSE_SECRET_KEY` 保存在本地环境或被 Git 忽略的 `.env`，不要把密钥写在命令行。下面的例子无需千问密钥。只有第一条命令向指定项目写入追踪和评分。

```bash
python -m dotenv -f .env run -- python -m evals.e2e --langfuse --report var/evals/published.json
python -m dotenv -f .env run -- python -m evals.verify --report var/evals/published.json
```

上报前检查 Trace ID，按 [OTLP 约定](https://langfuse.com/integrations/native/opentelemetry) 发送，再分批写入评分。收到部分拒绝时停止，不自动重发整批。报告中的 `langfuse.ok` 表示接口已接受提交。需用同一项目和同一版本的核验器确认最终可见性。

核验只使用 GET。按 Trace ID 从 [Observations v2](https://api.reference.langfuse.com/index.md) 分页取回节点，核对 ID、名称和父节点，不请求输入输出。按评分 ID 从 [Scores v3](https://langfuse.com/docs/api-and-data-platform/features/public-api) 分批取回分数，核对关联 Trace、名称、类型和值。只检查本次报告声明的记录，不要求项目中没有其他数据。布尔评分按写入端的 0/1 与读取端的布尔值转换后比较。

| 核验状态 | 退出码 | 处理方式 |
| --- | ---: | --- |
| verified | 0 | 所有预期节点与评分已匹配。任务是否通过仍以评测报告为准 |
| pending | 1 | 查询暂缺记录。评分可能延迟可见，稍后仅重跑核验。持续缺失时检查项目与上报情况 |
| error | 2 | 根据 stage 与 HTTP 状态检查报告、项目权限、服务版本或网络。错误输出不包含远端响应正文 |
| mismatch | 3 | 已找到记录但内容不符，按 affected_traces 定位，包括父子关系错误、分数漂移或关联错位 |

故障测试还覆盖空分页、游标循环、401、迟到记录、重复读取及评分类型错误。可用 `python -m pytest -q tests/test_observability.py tests/test_tracing.py` 在本地复现，无需云端密钥。

## 费用口径

[计价实现](../backend/src/travel/usage.py)依据[百炼 Qwen3.7 Flash 北京地域公开价](https://help.aliyun.com/zh/model-studio/qwen3-7-flash)。按每次在线文本请求独立计算，仅覆盖模型名、服务地址匹配且输入不超过 32,000 Token 的调用。普通输入、隐式缓存命中输入、输出每百万 Token 分别按 0.2、0.04、0.8 元估算。缓存命中是总输入的一部分，先扣除再按缓存价计算。未返回缓存明细时按普通输入估算。未考虑折扣、免费额度、套餐或实际结算差异。

服务在生成节点写入带币种的 `estimated_cost_cny` 元数据。语言评测还会上报同名的 `travel.estimated_cost_cny` 数值评分。未调用模型时报告成本为 0。缺少用量、无对应定价或显式缓存创建时不计算该轮成本，不发送该轮费用评分。只要有无法估算的调用或未记录完整轮次的异常，整次估算为 null。可通过 `priced_calls`、`unpriced_calls` 和 `usage_missing` 检查覆盖范围。
