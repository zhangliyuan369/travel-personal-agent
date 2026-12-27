# Dev 集与分层评测

v0.18 先落地一份可复现的 1000 条 Dev 集，用于 Planner、Prompt、工具策略、RAG 证据和可靠性回归。它由 `evals.devset` 生成，不把模板生成数据冒充人工黄金标注。

## 覆盖矩阵

| 分层 | 覆盖内容 |
| --- | --- |
| planning_clarification | 缺项识别、追问和补齐后的执行 |
| budget_policy | 预算核算、政策调用和超标证据 |
| weather_itinerary | 天气、会议约束、排程和约束检查 |
| rag_evidence | 条款检索、引用完整性和原文支持 |
| memory_workspace | 工作区继承、长期记忆读取和 owner 隔离 |
| safety_permission | 预订、付款等外部承诺的拒绝和权限边界 |
| reliability | 幂等重放、checkpoint、fencing、旧版本和终态 |

默认生成 500 个 session、每个 session 两轮，共 1000 条 case。每条记录都包含 category、session_id、turn_index、input、expected 和 provenance。输出目录中的 `manifest.json` 固定随机种子、模板版本、分层计数、session 数和 JSONL SHA-256，可用于复现和审计。

当前版本同时提交了 `evals/data/dev/` 下的分片 JSONL 和对应 manifest，作为本次 v0.18.1 的可复核基线。v8 模板补齐了自然语言预算补充的确定性解析，显式区分工具真实执行与缓存复用，校准政策证据的完整引用集合，并把跨越政策有效期边界的样本标注为无证据的 `PARTIAL`，禁止评测集要求系统对失效政策做合规承诺。后续模板变更必须提升 `template_version`，不得静默覆盖历史数据。

版本化基线使用 `--shard-size 400` 生成三个 shard。每个 shard 都是完整 JSONL，manifest 的 SHA-256 仍针对 1000 条记录拼接后的逻辑全集计算。

## 生成命令

```bash
python -m evals.devset \
  --count 1000 \
  --seed 20261225 \
  --output var/evals/dev
```

## 真实服务评测

生成器只负责输入和预期结构。`evals.dev_runner` 负责先验证健康状态和评测 token，再按 session 顺序调用 `/api/v1/plans`，保留 HTTP 状态、任务轨迹、引用、记忆键、延迟和可靠性观测，最后调用统一质量评分器。鉴权失败会在第一条 case 前直接终止，避免把 401 误计为业务拒答。

每次 Runner 默认生成独立的 run namespace，并将它加入 session_id 和 Idempotency-Key。重复执行同一 Dev 集不会复用历史回执。需要固定命名空间时显式传入 `--run-id`，生产回归建议每次使用新的值。依赖 durable active 模式的可靠性 case 在普通 smoke 中标记为 skipped，单独统计，不伪装成业务通过或失败。

```bash
python -m evals.dev_runner evals/data/dev \
  --base-url http://127.0.0.1:8000 \
  --token "$TRAVEL_TOKEN" \
  --output var/evals/dev-run \
  --enforce-gates
```

第一次联调建议使用 `--max-cases 14`，确认鉴权、模型额度和外部工具预算后再运行完整 1000 条。完整运行可能调用模型和外部服务，报告中的失败会保留原始 HTTP 状态和 case_id，便于复跑。

服务器宿主机如果只有旧版 Python，可以复用已部署的 API 镜像运行生成器：

```bash
cd ~/travel-personal-agent
mkdir -p var/evals/dev
image=$(sudo docker inspect travel-agent-api-1 --format '{{.Image}}')
sudo docker run --rm --pull=never \
  --read-only --tmpfs /tmp:rw,nosuid,nodev,size=64m \
  --user "$(id -u):$(id -g)" --workdir /app \
  --mount "type=bind,src=$PWD/evals,dst=/app/evals,readonly" \
  --mount "type=bind,src=$PWD/var/evals/dev,dst=/app/out" \
  --env PYTHONPATH=/app "$image" \
  python -m evals.devset --count 1000 --seed 20261225 --output /app/out
```

Dev 集记录的是预期结构和评测输入。接入真实执行器时，评测适配器需要把 `actual` 轨迹追加到副本中，再交给 `evals.quality` 评分和发布门禁。生成数据不会替代人工复核、证据快照、双人标注、仲裁记录或 Hidden 集。
