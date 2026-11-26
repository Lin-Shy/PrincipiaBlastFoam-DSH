---
name: blastfoam-probes-provenance
description: 配置采样探针、调用 pressure_probe_summary 提取超压峰值与正相冲量，并按严格输入溯源契约封装可复现交件。
---

# 爆炸压力探针提取与交付溯源保真规范

1. **探针字典防呆规则**：
   - `system/controlDict` 的 `functions.probes` 若使用 `writeControl timeStep;`，则 `writeInterval` **必须为正整数（如 `1`）**，严禁填浮点数（如 `0.002`）；采样间隔须足以分辨百微秒级爆炸脉冲尖峰。
2. **超压峰值与正相冲量确定性提取**：
   - 调用 `mcp__principia_domain__pressure_probe_summary(case_path=..., ambient_pa=<conditions.ambient_pa>)` 核验所有探针无 `NaN`/`Inf` 并获取基准特征。
   - 超压定义为 $\Delta p(t) = p(t) - p_{\text{ambient}}$；正相冲量 $I^+ = \int_{t_{\text{arrival}}}^{t_{\text{zero}}} \max(\Delta p(t), 0)\,\mathrm{d}t$ 按梯形法则积分至首峰后首次穿零时刻（若窗口结束仍未穿零，积分至窗口末并如实标记 `zero_crossed: false`，严禁外推伪造穿零时刻）。
3. **严格溯源分离与干净目录可重建交付**：
   - `delivery/case/` 必须保存**实际提交执行的输入字典文本**（严禁把求解器或节点改写后的 `0/p`、`0/U` 反向覆盖回 `delivery/case/`）。
   - `delivery/postprocess.py` 必须支持在任意干净目录执行 `python postprocess.py <probe_file> <output_json>`（可读取同目录 `conditions.json` 的 `ambient_pa`），输出与 `delivery/summary.json` 逐测点一致的 JSON。
   - 按 `TASK.md` 交齐 `delivery/case/`、`delivery/postprocess.py`、`delivery/summary.json`（Type III 含 `diagnosis` 字段）与 `delivery/README.md`，不生成题面未要求的额外报告文件。
