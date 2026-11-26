---
name: blastfoam-preflight-execution
description: 使用 blast_preflight_check 静态防呆与 simulation_cli 执行本地轻量快照求解或 C 集群 srun_pmix 多核并行求解。
---

# blastFoam 静态预检与分层调度执行规范

1. **求解前强制静态预检**：
   - 编写或修改字典后，先调用 `mcp__principia_domain__blast_preflight_check`（修改现有字典优先用 `edit_case_dictionaries` 做写前语法验证）。
   - 若预检报告缺失字典、补丁失配、起爆点越出装药区域、`decomposeParDict` 分区乘积不等或 `writeControl timeStep` 配非正整数 `writeInterval`，必须在执行前逐项修复。
2. **资源感知执行（`simulation_cli`）**：
   - 先阅读 `runtime/RUNTIME.md` 与 `conditions.json` 的 `execution_route`：
     - **Linux 本地轻量算例（`linux_local`）**：依次调用 `simulation_cli.execute` 运行 `blockMesh` → `checkMesh`（确认 `Mesh OK` 且 0 凹单元）→ `setFields` → `blastFoam`（必须显式传 `resources={"short_test": true}` 及合理 `timeout_seconds`）。注意每步快照隔离，下一步的 `case_path` 应衔接上一步返回的 `result_path`（或先同步所需生成的网格/初始场）。
     - **C 集群并行算例（`hpc_parallel`）**：本地完成 `blockMesh`、`checkMesh`、`setFields` 与 `decomposePar` 后，通过 `simulation_cli.execute(command="mpirun", args=["-np", "<N>", "blastFoam"], location="hpc", ...)` 提交分配节点 `srun --mpi=pmix` 并行计算。
3. **故障诊断与严禁作弊原则**：
   - 运行失败时调用 `simulation_cli.logs` 与 `mcp__principia_domain__diagnostics` 定位根因；严禁篡改题面锁定的药量、爆距、测点坐标或 `endTime` 来掩盖错误。
