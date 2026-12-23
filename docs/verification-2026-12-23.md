# 2026-12-23 · 执行证据和未验证项

[架构基线](architecture-v3.md) · [迁移矩阵](capability-migration-matrix.md) · [云端验收手册](release-validation.md) · [历史模型实验](evaluation-v2.md)

本次在隔离 Linux 工作区验证。应用代码基于 [1bac8ab](https://github.com/zhangliyuan369/travel-personal-agent/blob/1bac8ab13b0249ae6bdbeb20dca72e849d41e171/backend/src/travel/policy.py)，相对 84fc1af 仅政策主题识别有变化。本次变更增加验收程序、测试与文档。没有对云主机执行发布、系统更新、凭据变更或数据迁移。

## 实验条件

Python 3.12.16、AgentScope 2.0.13、OR-Tools 9.15.6755、FastAPI 0.168.4、Pydantic 2.14.4。独立临时 PostgreSQL 16.2、Redis 6.2.14，仅监听回环。Compose 目标为 Redis 7，所以仍需验证目标版本。SDK 测试使用预设模型输出。天气 HTTP 与外部服务集成使用受控响应。下列数据均不代表生产可用性或在线成功率。

| 证据 | 结果 | 边界 |
| --- | --- | --- |
| 原有自动化测试 | 341 通过，1 跳过 | 原测试集合，未启用本地权重 |
| 加入[发布测试](../tests/test_verify_release.py)和[跨技能场景](../tests/test_trip_decision.py)后全量两次 | 每次 359 通过，1 跳过 | 首次并行评测用例产生一次 Pydantic 字段别名警告。将该警告视为错误单测通过，第二次全量未重现，保留观察 |
| 进程重启 | 真实启动两次 Uvicorn。首次成功提交，重启后 GET 及同键 POST 均等于原回执，SQLite 仅一行 | 不覆盖工具调用途中断电、模型续写或跨主机切换 |
| 任务库与缓存 | 临时 SQLite 和 PostgreSQL 都核对两轮计划、两种冲突与最终回执。临时 Redis 完成缓存探针 | PG 表可读与任务库选用 PG 是两个指标。缓存探针不能推算总体命中率 |
| 结构化三轮决策 | 政策、预算、酒店比较、天气、行程五个意图联动，偏好未改变，重放无新增版本 | 真实 CP-SAT、BM25 及 SQLite，天气 HTTP 替身，人工输入通勤和报价，无外部模型 |
| 固定回归 | 16/16 个场景，34 轮，41 次技能执行，模型调用 0 次 | 规则和 BM25，隔离 HTTP 服务，校验结果、轨迹和业务状态 |
| V2 合成开发集 | 203/300 个场景通过，共 985 轮，690 次技能执行，模型调用 0 次 | 纯规则，四个评测并行工作线程。语言理解 3/100，其他组共 200/200。97 个失败均为 unparsed |
| [政策专项](../evals/policy_cases.py) | BM25 首轮 Recall@4 为 21/25，22 个可答问题中 17 个首位命中。允许补检后证据集合完全匹配 22/22，正确拒答 8/8 | 30 个开发样例，5 份合成文件。首轮条款分母和最终问题分母不同。未运行本次线上 BGE 消融 |
| [排程专项](../evals/itinerary_cases.py) | 固定种子 8，336 例可行，164 例不可行，500/500 与独立枚举一致 | 单日 2–6 个活动，给定完整有向通勤。判定可行性和最多可安排活动数，不涵盖城市间真实交通或任意规模 |
| 脚本与格式 | Bash 语法、变更的 Python 文件 Ruff 检查与格式通过，模拟 Docker 命令检查配置分支 | 预检通过 Python 3.6 语法解析，在 Python 3.12 运行。未启动实际 Docker Compose |

跳过的是 tests/test_policy.py 的 test_real_model_inference。固定权重下载返回 HTTP 504。运行云端混合检索需另验 SiliconFlow，不能把本地词法结果作为外部模型效果。

## 可复现路径

在已安装项目及 dev、agent、trace、memory 依赖的隔离环境运行。完整存储测试需要设置 TRAVEL_TEST_POSTGRES_DSN 和 TRAVEL_TEST_REDIS_URL，二者必须仅指向一次性测试服务。缺少这些服务时检查跳过项。使用仓库的完整云检查脚本另需本地 BGE 权重。

```bash
python -m pytest -q -rs
python -m pytest -q tests/test_trip_decision.py tests/test_verify_release.py
python -m evals.itinerary_cases --count 500 --seed 8
python -m evals.policy_cases
python -m evals.e2e
python -m evals.e2e --suite v2 --split dev --workers 4
```

最后一条命令预计因未启用模型出现语言理解失败。用 [V2 清单](../evals/data/v2/manifest.json) 比较样本摘要，固定集共 300 个场景和 985 轮。独立留出集 150 个场景、530 轮，本次未运行。不要反复用留出集作开发调参。

## 历史模型数据如何解读

仓库记录的旧候选 d3f1720 使用真实千问，在同一份合成开发集上由旧基线 256/300 变为 296/300。新增 42、回退 2，净增 40。两组分别只跑一次。后续只选失败子集的稳定性实验为 9/12，4 道题中只有 1 道连续三次通过。样本有选择偏差。

本次纯规则结果与历史模型结果来自不同实现版本，不能相减当作模型增益。下一轮在同一代码、数据摘要、外部响应和重试预算下做配对实验。先验证常驻模型、工具、政策检索和追踪，再冻结候选，单独报告留出集。
