# 第3章专业系统：当前开发入口

更新于 2026-12-12。源码、Git、模型API与agent在Linux；Windows用于SSH维护及浏览器人工调试。按任务规模和资源需求选择执行位置：轻量建网、checkMesh、小规模初始化/预处理、摘要统计与绘图可在独立Linux本地执行；大型网格、长时或高资源求解、MPI并行及大型重构/后处理经yhbatch在超算分配节点执行。不得仅按命令名称一刀切；先核对工具、输入规模及CPU/内存/磁盘余量，并设置任务适用的超时和输出限制。公共登录节点仍只做轻量传输、提交和查询，不运行网格或求解。大结果留超算。

## 多框架评测与维护边界

- 评测编排见 multi_harness_runner_v2.py，模型逻辑请求和用量记录见 multi_harness_gateway.py。12 月 3 日外部基线与四个去组件配置沿用原批次文件，12 月 10 日专业系统重跑 48 题，消融完整组复用其中 18 题。主结果为 44/48 项工程通过，其中需计算 38/42、只读 6/6。物理对照、来源家族与分批限制见 Windows 稿件的 CHAPTER3_SOURCES.md。
- 三套外部基线使用独立评测账户的执行分支，专业配置采用应用账户。公开检索从手册、教程、规则和术语数据中匹配相关条目，不直接调用第2章的全图问答程序。各种工具事件的采集范围不同。
- 在 ace6dc9 之后的维护分支，逻辑配额取任务上限与层级上限中的较小值。每个逻辑请求的 attempts 分别记录上游尝试状态，不重复累计逻辑额度。失败尝试的用量未知，不能据此还原旧运行的传输次数。测试使用本地模拟响应。
- 已有同名工作区、开销记录目录或不成对的封存文件时，停止并保留原件。成对存在的文件按原逻辑跳过，跳过不等于完整性核验。任何新实验须另行确定授权、独立批次、运行身份、配额和停止条件。

## 早期维护入口

真实模型单方腔功能验收与Web基本交互已完成，均包含明确记录的维护恢复，不代表正式批量系统验收。Node/pnpm在workspace/runtime，旧控制实例源码副本已经清理。部署规则见[当前部署](../../deployment/dsh/README.md)，批量准备见[工程计划](PLAN.md)。

本目录包含不同开发批次的实现；旧批次授权、队列、launch intent和剩余额度不属于新批次。launch_integrated_attempt依赖launch_attempt、prepare_system_comparison等公共实现，不能把旧文件名直接理解为可安全删除的重复版本，也不能据入口存在直接运行。

2026-11-23 的维护入口不用于批量运行。deployment/acceptance仅支持固定方腔维护任务；deployment/web是人工调试入口，simulation_jobs_max=0，不可用作研究批次。正式批次须独立绑定任务包、运行身份、模型与节点预算、停止规则和独立复核。

实验、题集、研究设计和论文保留在Windows毕业工作区，Linux不依赖本README过去指向缺失同级目录的链接。Windows 的 DSH_REMOTE_WORKSPACE.md 提供部署信息，研究证据见 graduation-experiment-results/chapter3_end_to_end_evaluation/README.md。


2026-11-23 current simulation command entry: simulation_cli.execute/status/logs/cancel. Bounded local commands and short_test solvers use conservative scale/resource checks; scripts and heavy work use the scoped scheduler binding. The mesh_case/run_case MCP command tools and mesh-only backend have been retired. General shell remains available; no research planning or shell interception is added. See deployment/simulation_cli/README.md for actual capabilities, one-job grant consumption, evidence and unverified paths. No batch research or new model request was started.

## 2026-12-12 普通层流诊断和修复对照

独立运行目录为 /home/agent/workspace/runs/domain_full_20261212/。protocol.json 绑定首次生成前的输入、求解环境、模型、控制逻辑及三套方法。run_one.py 连接受控网关和统一求解服务。旧批次与当前实验均不可自动重启或沿用额度，复查原件使用 python3 -B audit_native.py，无模型调用。安装包、索引与基准的程序依赖仍放在同级 domain_pilot_20261212，不能仅因日期较早而删除。

本次使用 MultiHarnessGate(recover_length=True, max_upstream_attempts=32)，并分别绑定逻辑请求和单次输出上限。触及长度限制后拦截不完整答复，包括部分工具调用。仅当还有配额时，携带简明格式要求从最近一次完整对话生成一次；不执行被截断的动作，也不把前后两次正文拼接。两次用量分别保留，恢复记录含 recovery_of。传输重试同样受总上游尝试数约束。历史入口默认不打开该行为。离线复核使用 tests/test_stream_recovery.py；独立运行目录的 replay.json 记录真实截断和模拟下一条响应。

本次固定提交服务在隔离的普通层流算例上先检查版本，发现明确冲突会退回专业系统。每次提交均占一个名额。外部方法保留自身检查与修复，接收公共服务返回的执行日志。三套方法共享输入规则、资源与验收要求。
