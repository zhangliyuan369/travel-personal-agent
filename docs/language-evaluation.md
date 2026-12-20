# 中文需求提取评测 · V0.11

[返回首页](../README.md) · [场景及人工期望值](../evals/language.py) · [执行器](../evals/e2e.py) · [失败分类](../evals/diagnostics.py)

本次验证一个具体问题。当用户换一种说法表达相同需求时，规则先处理明确输入，剩下的请求交给 AgentScope 结构化提取，能否正确驱动后续技能并保留业务状态？

## 评测口径

- `regression` 是原有 16 个流程回归场景，继续默认离线运行。
- `language` 是参与调优的 18 个开发场景，分为明确指令、天气、预算、多意图、多轮与偏好、禁止操作六组，每组 3 个。部分场景复用原有输入，不与其他套件相加计算成功率。
- `probes` 是调优后另写的 8 个问题，分为天气、预算、多意图、上下文四组。包含跨轮补晚数、出行天数与住宿晚数的区别、报出预算同时询问天气等情况。样本来自人工编写，未采集用户流量。
- 一个场景只运行一次，必须依次通过所有轮次的结果、执行轨迹和数据库检查。追问与拒绝操作也有各自的正确结果。出现意外 HTTP 状态时停止该场景，未完成的场景计为失败，继续评测其他场景。
- 只有标记 `allow_model=True` 的轮次允许最多一次模型调用。其他请求若产生模型调用，即使答对也会记为轨迹错误。模型只处理当前轮的文本提取，已有偏好和历史结果由服务端合并。
- 真实执行 FastAPI、AgentScope 2.0.13、预算核算、示例政策查询、调度与 SQLite 读写。天气服务使用杭州固定预报。评测不包含线上天气可用性、自由文本质量打分或实际报销审批。

## 运行方法

仓库根目录下，在同一虚拟环境运行。第一组命令不调用远端模型，规则不认识的说法会使基线返回非零退出码。

```bash
python -m pip install -e ".[dev,trace,agent]"
python -m evals.e2e --suite language --report var/evals/language-rules.json
python -m evals.e2e --suite probes --report var/evals/probes-rules.json
```

实测使用 [Qwen2.5-1.5B-Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/tree/91cad51170dc346986eccefdc2dd33a9da36ead9) 的 Q4_K_M 版本，文件 SHA-256 为 `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`。本机使用 llama.cpp b13535 的 CPU 服务。权重与服务程序均在仓库外。准备好模型文件后，在单独终端启动服务。

```bash
llama-server -m qwen2.5-1.5b-instruct-q4_k_m.gguf --host 127.0.0.1 --port 18081 -t 6 -ngl 0 -c 4096 -np 1 --temp 0 --seed 42 -n 256 --jinja --no-webui --alias travel-qwen
```

以下配置仅适用于这个本地服务。`local` 为 SDK 所需的占位值。使用其他服务时，需支持指定函数调用，通过本地密钥管理设置实际凭据。显式添加 `--llm` 才会把未匹配的评测文本发给所配置的模型服务，可能产生费用。

PowerShell

```powershell
$env:TRAVEL_MODEL = "travel-qwen"
$env:TRAVEL_MODEL_URL = "http://127.0.0.1:18081/v1"
$env:TRAVEL_MODEL_KEY = "local"
```

macOS / Linux

```bash
export TRAVEL_MODEL=travel-qwen
export TRAVEL_MODEL_URL=http://127.0.0.1:18081/v1
export TRAVEL_MODEL_KEY=local
```

两种环境均可运行以下命令。第三条单独复跑一个失败场景。

```bash
python -m evals.e2e --suite language --llm --report var/evals/language.json
python -m evals.e2e --suite probes --llm --report var/evals/probes.json
python -m evals.e2e --suite probes --llm --case forecast_with_allowance
```

## 实测结果

| 套件与配置 | 场景通过 | 模型调用 | 输入 Token | 输出 Token |
| --- | ---: | ---: | ---: | ---: |
| 开发集，V0.10 原有提取器接入本次评测 | 7/18 | 11 | 18,990 | 2,190 |
| 开发集，仅缩小模型字段范围并调整提示词 | 15/18 | 11 | 12,544 | 725 |
| 开发集，V0.11 仅启用规则 | 9/18 | 0 | — | — |
| 开发集，V0.11 规则加本地模型 | 18/18 | 9 | 10,248 | 498 |
| 新增问题，V0.11 仅启用规则 | 0/8 | 0 | — | — |
| 新增问题，V0.11 规则加本地模型 | 4/8 | 8 | 9,127 | 791 |

表中每行均为单次运行。开发集最终版本运行了 21 轮，其中 9 轮调用了模型。输入和输出 Token 仅累计服务实际返回的用量，缺失调用数由 `usage_missing` 记录。不同 CPU、推理服务或版本可能产生不同结果。开发集参与了调优，新增问题数量也较少，不能用这两组比例估计线上成功率。

### 从失败样本到代码调整

1. 原提取器向模型暴露完整行程参数，询问天气时曾生成虚构的活动列表。现将模型输出限制为天气、预算和酒店比较三类意图及相关字段。排程与政策仍由明确指令和结构化输入触发。
2. 模型曾漏掉独立的酒店报价，或把房价误作住宿上限。现在从原文核对独立报价，遇到冲突拒绝采用。住宿上限需能在原文中找到与标准、限额等表述相符的金额。
3. 遇到直接问是否下雨却未给城市的情况，先追问城市。明确的泛指比价问题与预算检查可直接并入任务图。

### 新增问题的失败记录

| 场景 | 观察到的行为 | 归类 |
| --- | --- | --- |
| ask_without_city | 未给城市，期望追问。模型返回 256 个输出 Token，服务未得到可用结构 | model_output |
| days_not_nights | 给出 4 天和总预算，期望保留天数并追问晚数等信息。提取校验未通过 | extraction_rejected |
| forecast_with_allowance | 同时问费用和天气，预算字段正确，但未调用天气工具 | routing |
| add_nights | 首轮已给预算与报价，第二轮补了 3 晚，提取校验未通过 | extraction_rejected |

分类只记录能观察到的失败环节。两次提取拒绝都返回了 HTTP 422，现有信号不足以确定具体是哪个字段导致拒绝。下一步可记录校验失败的字段名和错误码，继续排除原始文本与数值。

## 阅读报告与追踪

先看 `summary.groups` 和 `failure_counts`，再看每个场景中首个 `failure` 非空的轮次。每个失败场景只统计一次主因，所有不匹配项仍保留在该轮的 `outcome`、`trajectory`、`state` 数组里。定位时可用 `trace_id` 对照请求链路。报告没有请求原文、模型回复、密钥或服务地址。

仅显式添加 `--langfuse` 时导出。语言评测额外上报模型调用次数和已知的输入、输出 Token 数。若某次模型调用没有返回用量，报告会标明缺失，全部缺失时为 null。测试使用本地接收端核对 Trace 和评分，尚未验证外部项目入库。真实服务若在中途拒收，已成功发送的批次可能仍保留在服务端。
