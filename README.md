# travel-personal-agent

**V2 · 0.2.0 · 差旅预算比较 API**　[开发进度](docs/progress.md) · [最初的系统设计](docs/04-architecture.md)

第一条可运行的业务流程覆盖 S09 费用估算和 S10 方案比较。提供一间房的住宿晚数、各酒店单晚报价、全程非住宿费用合计与总预算，服务分别核算总支出和住宿超标额。所有金额来自请求，单位为人民币元。服务不查询实时房价，也不会判定审批结果。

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
- 当前同步返回核算结果。原设计中的异步队列、SSE、行程规划、政策检索、Langfuse 与长期记忆尚未接入。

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

## 可选的 AgentScope 文本提取

在同一虚拟环境中运行 `python -m pip install -e ".[dev,agent]"`，设置 TRAVEL_MODEL、TRAVEL_MODEL_KEY 和可选的 TRAVEL_MODEL_URL（兼容 Chat Completions 且支持指定工具调用的服务根地址，通常以 /v1 结尾），再启动服务。默认关闭，不需要密钥即可运行上述案例。

若启用，规则无法完整解析时会把当前 message 发送给所配置的模型服务，可能产生费用。AgentScope 2.0 负责结构化提取。服务检查阿拉伯数字金额、明确的晚数和酒店名是否出现在原文，核算始终由 Python 执行。请复核返回的 budget，数字存在也可能被模型分错类别。不要将敏感资料或密钥写入聊天消息。

## 存储与测试

默认数据库为 `var/travel.sqlite3`，可通过 TRAVEL_DB 更改文件路径。数据库存储报价、回执和请求指纹，本地启动工厂只使用一个固定用户 local，轮换令牌不会切换身份。请仅在个人本机运行。单进程对同键的文本请求合并调用，跨进程只保证一个版本落库。

在安装开发依赖的 Python 环境运行以下命令。未安装 agent 依赖时会跳过模型适配器测试，该测试使用实际 SDK 和预设的模型服务响应。

```bash
python -m pytest -q
python -m ruff check backend tests evals
python -m ruff format --check backend tests evals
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
| [06 请求生命周期](docs/06-request-lifecycle.md) | 接单后进程崩溃或响应丢失怎么办？ | API 草案、Run 状态机、可靠投递与验收用例 |
