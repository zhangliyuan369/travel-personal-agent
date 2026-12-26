# v0.18 质量工程基线

本版本先建设统一的评测轨迹和评分基础设施，再冻结黄金数据集。评测输入使用 JSONL，每条记录包含 `case_id`、`expected`、`actual`、延迟和成本。评分器同时检查最终状态、意图、工具轨迹、证据引用、记忆快照和可靠性断言。

## 本地运行

```bash
python -m evals.quality evals/data/quality_smoke.jsonl \
  --output var/evals/quality-smoke
```

输出包含：

- `summary.json` 汇总指标
- `gates.json` 发布门禁
- `report.md` 面试和评审使用的 Markdown 报告

发布门禁可以显式开启：

```bash
python -m evals.quality evals/data/quality_smoke.jsonl \
  --output var/evals/quality-smoke --enforce-gates
```

## 当前指标

| 维度 | 指标 |
| --- | --- |
| 正确性 | status accuracy、intent exact |
| 工具决策 | precision、recall、F1 |
| 证据 | citation precision、citation recall |
| 记忆 | 在声明 `expected.memory_keys` 的 case 上统计 memory precision、memory recall |
| 可靠性 | 幂等、恢复、权限等布尔断言 |
| 性能 | P50、P95、平均延迟 |
| 成本 | 平均成本、P50、P95 |

## 数据集分层

当前 smoke 集只用于验证评分器。完整评测采用分层结构：

- Smoke 集用于每次提交的快速回归
- Dev 集用于 Prompt、模型和工具调试
- Validation 集用于方案比较
- Golden 集用于人工复核和证据冻结
- Hidden 集用于发布前防止过拟合
- Reliability 集用于并发、幂等、超时、恢复和权限故障

黄金集的场景比例、标注规范和最终规模需要在人工复核流程确定后冻结。样本数量不能替代覆盖矩阵、证据依据、双人复核和仲裁记录。

当前 Dev 基线由 `python -m evals.devset --count 1000 --seed 20261225 --output var/evals/dev` 生成，覆盖七个能力层、500 个双轮 session，并在 `evals/data/dev/manifest.json` 保存 SHA-256。v2 记录执行协议，区分 Planner、直接 Skill、Trip Workspace 和安全拒绝。它适合开发回归和差异定位，不作为发布结论的唯一依据。

真实服务执行使用 `python -m evals.dev_runner`。Runner 只追加服务观测到 `actual` 字段，不改写 `expected`，并把评分输入、汇总、门禁和 Markdown 报告保存到同一输出目录。
