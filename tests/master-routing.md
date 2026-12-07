# 当前 Master 路由验收

| 任务 | 唯一执行路径 |
|---|---|
| 原件全量提取 | Retrieve plan → 提交原子复核 → finish |
| 新研究问题 | 冻结完整目录 → selection.py 逐项选证 |
| 综合 | 选证 Run → Synthesize prepare / compile / finish，或已验收相同请求 reuse |
| 情报分析 | 选证 Run（可关联同源综合）→ Analyze prepare / focus / confirm / finish |
| 新增授权资料 | Retrieve 增量提取 → 新选证 Run → 新分析 |
| 纠错 | 经授权的 Retrieve plan --correct KEY |
| 断点 | 同一当前契约和冻结身份下继续；损坏或版本不符明确阻断 |
| 部分或独立复查 | Retrieve CLI 可输出授权部分目录或实际独立复查目录；正式选证仅接受完整目录，选证状态 provisional，不承诺全链路 strict |

运行受影响功能的 unittest；实际宿主语义、模型质量和在线性能需独立评估。旧契约负向测试用于验证拒绝，不是迁移功能。
