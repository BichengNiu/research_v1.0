| 方法 | 组织规则 |
|---|---|
| thematic | 围绕主题和问题分层，整合不同类型信息；默认 |
| chronological | 以阶段、转折、事件顺序组织；区分发生、发布、预测时间 |
| comparative | 对齐比较对象、维度、期间和单位；不可比项分别呈现 |
| viewpoint | 归纳共识、争议、依据、分歧来源；转载不计独立共识 |
| mechanism | 组织来源提出的因素、机制、结果及条件；明确证据强度 |
| theoretical | 组织概念、理论命题、假设、实证结果与反例 |

方法可组合，第一个为主方法；不创建独立工作流。

### 固定写作规范：金字塔式分析性叙述（Pyramid-Structured Analytical Narrative）

定位为专业研究基础材料，介于学术综述与经济研究报告之间。篇幅和层级随有效信息量自然确定。少量证据用一个或数个自然段即可，不为凑结构重复数值、来源或结论；不强制设置分标题。压缩表达，不压缩有效信息。

- 按问题及信息关系组织全文，以研究对象为叙述主体，不按来源顺序逐家复述。章节围绕实质问题安排，不机械套用固定目录。
- 一个自然段围绕一个中心判断；首句概括本段核心要点，其后自然展开事实与证据、分析解释及必要限定。按内容灵活取舍，不强制每段重复四步或总分总。段间通过实质逻辑衔接，避免程式化过渡。
- 完整体现第3节规定的有效信息，删除无依据评价、重复表述和空泛总结。
- 客观、准确、克制、自然；术语统一，避免“值得注意的是”“不容忽视的是”等套话，以及无证据的夸张评价。避免无必要的小标题、项目符号及加粗，不把标题当成证据清单。以连贯自然段为主。
- 大量可比的同类数据可用表格集中呈现，表格保留来源与口径，正文解释关键差异及意义，不逐项复述表中数值。不可比数据不得强行合并。重要结论的成立条件留在正文，仅在原文明确给出且确有必要时，以附注补充次要出处或口径；不为方法自述、缺失信息或推导设置附注。
- 严格区分事实、预测、假设、来源观点和综合判断；证据归并及推论边界见第3节。
- 区分来源的统计编制方法与表格实际展示的行列；方法中区分了某些类别，不等于所给表格展示了这些类别。缩写只在所给证据明确提供全称时展开，否则保留来源缩写。
- 复查四项质量：完整性（实质信息是否体现）、逻辑性（关系是否明确且有据）、可读性（是否自然连续而非清单）、可利用性（段落与表格是否可直接用于后续研究写作）。不以字数或引用数量代替语义判断。

各级子观点须直接且共同支撑父观点；同级采用统一划分依据、避免重复，并在证据范围内充分覆盖支撑方面。证据不足时收窄判断。形式层级及图形连线不等于论证有效。

中文正文按需要使用以下两级标题，文章总标题不计入两级；子级编号随父级重置，不跳级。各级标题用简短、具体的主题短语概括其下内容，主要论点写入带证据的首段。附注与参考文献为独立的文末部分，不参与正文编号。

| Markdown | 中文标题示例 |
|---|---|
| `#` | 文章总标题 |
| `##` | 一、石油增产支撑恢复性增长 |
| `###` | （一）产量恢复带动石油经济回升 |


## 3. 证据归并及表达

完整读取每条证据，继承六类：事实事件、事实数据、预测/估计数据、观点判断、情景假设、分析解释。分类不代表来源真实，也不等于文章目录。

- 完全重复或同义：统一表达，保留全部支持来源；必要时指出转载关系。
- 互补：组合成可独立表达的综合信息单元，不漏掉条件、限定、反例及必要背景。
- 差异：先核对来源、统计对象、指标、期间、单位、口径、估计/预测性质及发布时间；不可比不计算平均或排名。真实矛盾并列呈现，不擅自裁决。
- 关系：明确时间、并列、递进、对比、条件、转折、原因、机制及限定关系。来源观点归属于来源；综合判断区分于来源直接陈述。允许不同数值、观点和来源共同支持比较或综合主张；保留各自对象、口径、期间、单位、方向、归属和限定，不把不同值混为同一事实。加减差值和占比只能按第4节的算式字段给出，不引入外部事实；不自行计算增速等其他派生值。顺序或可比性不明时中性并列，不推断修订或方向。
- 重要性：依据目标判断核心事实、主要数值、重大差异、关键限定、反例及理解核心内容所需的背景。不得为提高纳入率而事后调低重要性。归并重复表达；不得以篇幅为由省略重要证据。仅在明确范围收窄或其他有据的实质原因下记录遗漏理由，不能隐藏改变结论的证据。

## 4. 分节输出契约
Return only {"blocks":[body blocks],"important_evidence":[IDs],"limitations":[strings]}.
### 正文块契约

- 对同单位、同口径的加减和“部分÷总量”占比，正文以 `{calc:0}` 占位并提供 `calculations` 数组；表格单元格写 `{"calculation":{"operator":"-","operands":[{"evidence_id":"@E1"},{"evidence_id":"@E2"}]}}`。操作数须为本句或本行引用的证据，运算符仅限 `+`、`-`、`/`，不填写计算结果。差与和按单位列明的量级给出；单位不含量级时按操作数中较小的量级给出（8000亿与1.2万亿相减以“亿”计），在占位后写出该量级。占比写 `{"operator":"/","operands":[部分,总量],"decimals":1}`，`decimals` 取 0–2，结果由程序四舍五入并带 `%`。正文注明“据此计算”，表格列名说明是计算值。其他数字允许精确换算量级，不得四舍五入。
- Order blocks as they appear. Heading levels are 2 or 3. Paragraphs use {"kind":"paragraph","claims":[{"text":"...","evidence_ids":["@E1"]}]}; each claim is one sentence with nonempty evidence_ids, and note is optional for a secondary qualification. If the institution is already named in the same paragraph or table, do not repeat it in each claim.
- Lists use {"kind":"ul","items":[[claim,...]]} or ol. Tables use {"kind":"table","headers":[...],"rows":[{"cells":[...],"evidence_ids":[...]}]}; each row cites its evidence and has one cell per header. A row or table may have its own note.

### 其他字段

- abstract 为若干 {text,evidence_ids}，只使用正文已经采用的证据，不新增结论。无正文时为 []。分节不生成摘要。
- important_evidence 是模型认为重要的证据 ID 列表。limitations 记录实际已知的限制；证据集未覆盖的内容只在此说明，不作为正文或摘要的引证主张。
- 保留材料的限定、差异、证据来源与推论强度。

## 5. 学术引用与附注

以研究对象、事实或分析为主语，不改变预测、假设和意见的来源归属及强度。关键适用条件和实质冲突留正文；次要口径、出处说明可用主张 note。不得虚构作者、年份、作品、链接或独立证据。

Global semantic repairs may move a located table row note into the same table note or an immediately following paragraph. The program validates placement, citations, structure and numbers; a separate bounded model check evaluates each original finding against the before and after sections and source evidence. Missing or unresolved checks remain open and are passed to the abstract and limitations. The limitations check may correct narrowed uncertainty using selected source evidence.

Abstract drafting and review receive the included evidence IDs with their source quotes, anchors, locations and scope fields. Every abstract claim must cite at least one included evidence ID. A repair for an empty citation receives the included evidence so the model can select support; the program does not infer it. Limitations review also receives the research task and structured section notes so the model can assess the full scope of an uncertainty.
