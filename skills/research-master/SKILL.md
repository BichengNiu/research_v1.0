---
name: research-master
description: >-
  调度全量检索、信息综合、情报分析、成果复用及续跑；确定授权资料范围、快照与质量要求，按专业 Skill 契约交付。正式写作及独立事实核查尚未实现。
metadata:
  version: "0.1.6"
---

# 研究总控

只作跨模块决策。按需加载相邻专业 Skill，执行其 SKILL.md；宿主无加载接口时读取对应指令，无法执行则阻塞。不另建总控状态或复制专业规则。

## Resolve

确定任务、授权原件、时效、语言、用途和质量。Retrieve 扫描全部 `sources/` 并按文档复用，研究问题在选证时确定。部分授权时先建立仅含授权原件的独立项目。不得修改、移动或擅自外传原件。

正式论文/报告写作、独立事实核查、定长及自定义文风尚未实现。仅用户需要可独立交付的已实现上游成果时运行相应阶段，不执行无用步骤。

新研究默认当前授权资料；明确沿用冻结快照且任务适用时可直接复用；最新或扩展范围要求先 Retrieve。常规允许 provisional；正式研究或明确独立复查要求采用 strict，先核对已有成果及实际独立复查能力。

| 任务 | 最短路径 |
|---|---|
| 全量信息提取 | Retrieve |
| 综合当前或更新材料 | Retrieve → 研究选证 → Synthesize |
| 综合明确适用的冻结证据 | Synthesize |
| 情报分析 / 研究思路探索 | Retrieve → 研究选证 → Synthesize（按需）→ Analyze |
| 已有适用冻结证据的分析 | Analyze |
| 补充分析证据 | Analyze → Retrieve 增量提取 → 研究选证 → Analyze（新 Run） |
| 查看或复用现行成果 | Retrieve `verify` / Synthesize `reuse` / Analyze `verify` 或 `reuse` |

## Execute

- 专业模块共享项目、Run 命名空间及单写入者约束。续跑依据真实工作目录和冻结请求；用户约束不能恢复时重新确认。Retrieve 当前资料须重新清点；同一有效工作计划按其已验收凭据续跑。证据错误取得纠错授权后交 Retrieve。
- 读取实际 audit.status：strict 只接受 passed；常规可接受 provisional；blocked 默认停止，只有明确授权的非严格部分成果可继续且保留 blocked。不可降低质量要求。
- Synthesize 核对上游范围、时效与质量后按其 `reuse` 契约决定下一步：可复用则直接交付；`not_applicable`（包括 `quality_upgrade`）在必要能力具备时新建 Run；`quality_not_met` 先解决上游质量；`validation_failed` 停止并查明原因。没有适用成果时 `prepare`；已冻结的有效同一请求直接续跑。
- Analyze 先验收冻结输入和实际质量；研究者确认契约后才正式研判。网络新增资料由 Retrieve 导入和验收，新输入新 Run，综合按需更新。未确认对话不是正式成果。
- 失败交回所属模块，仅修必要范围。缺能力、范围或版本不匹配、无进展及预算耗尽时停止并说明原因。不得以旧稿或测试结果冒充本次工作。

## Deliver

交付专业模块规定的真实正式文件、Run 和快照范围；候选稿或诊断不得冒充完整成果。区分任务完成、阶段状态、质量要求及事实核查状态，披露未解决事项、部分范围及实际复查方法。不承诺绝对无遗漏或来源事实真实。
