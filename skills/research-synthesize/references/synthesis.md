# 综合规范与数据契约 v0.5.2

## 1. 上游接口与存储

运行环境：与 Retrieve 相同，综合本身仅用标准库。支持同包 Retrieve 的研究选证 Run（selection-2）。读取同一 Run 的 `plan.json`（payload/checksum）、`audit.json`、`evidence.jsonl`。报告及附件仅核验文件完整性，不提取正文作为研究输入。继承证据全部字段及 `status: unverified`。与 Retrieve 相邻部署，直接使用其 common.py 及唯一 read_publication 验收入口；不复制解析库或基础契约。

共享上游验收入口校验现行契约、计划与审计校验和、审计绑定的所有正式文件哈希、选证与冻结目录一致性、证据数量与唯一 ID。原文、分类、证据身份及业务验收由 Retrieve 保证。输入仅为冻结研究选证；对选入的每条证据记录处置。脚本不重新执行上游的原文、数值、分类语义及覆盖验收。

上游总体 `audit.status` 是 passed/provisional/blocked；`audit.report.report_status` 只表示报告结构验收，不能提升检索质量。blocked 阻止综合；选证仅接受完整目录。provisional 不得升级；综合自身状态另见第6节。空证据集不是无相关事实的证明；覆盖率分母为零时返回 null，不称 100%。

```
PROJECT/output/
  RETRIEVE_RUN/{plan.json,audit.json,evidence.jsonl,report.html}
  .synthesize-RUN/{request.json,candidate.json,candidate.md}  # 临时工作目录
  RUN/{synthesis.md,synthesis.html,synthesis.json}                         # 正式交付
```

准备阶段验收并冻结选证与任务。应用宿主将有原文锚定的标题、作者、出版者、日期作为可选 `source_context` 按原件冻结并随正式 JSON 交付，下游分析复用同一上下文；它不是新增证据或独立佐证。`finish` 重新验证冻结输入并整体发布。`reuse` 先验证原成果哈希和输入链，再判断任务与选证是否一致。

## 2. 任务与综合方法

TASK.json 示例（从用户指令提炼，不编造用户限制）：

```json
{
  "objective": "综合石油经济表现及影响因素",
  "language": "zh-CN",
  "scope_confirmation": "核对冻结的研究选证，确认覆盖用户要求的地域、期间及维度",
  "methods": ["thematic", "mechanism"]
}
```

仅接受上述四个任务字段。定长及文风定制留待 Write 阶段，不将其嵌入 objective。范围确认必须是宿主实际判断，不把示例文字照抄为验收结论。任务与上游范围不匹配时先补检索，不能用 scope_confirmation 掩盖。读者、用途、研究重点和必要的结构要求写入 objective，不得借此引入文风或字数限制。

方法、写作、证据归并及结构化草稿的唯一模型契约见 [模型契约](model.md)。应用与 CLI 使用同一编译器；宿主提供已确认书目与实际审查记录。

## 4. 确定性候选数据

程序从 draft 的主张生成 candidate.json（abstract、units、dispositions、paragraphs、review、limitations、references、notes）及 candidate.md。每个主张唯一生成单元和引用簇，段落标记对应有序单元；所有实际引用证据均为 included，未用证据为 omitted 并须有遗漏理由。联合引用不自动判为同义归并；重要性源于宿主判断，且研究选证为 direct 的预测/估计数据必须为重要（程序下限，校验拒绝降级）。正文主张陈述同一引文（来源、位置、起点及引文相同）中原始机构同于已引证据的另一证据的完整 value_literal（数值边界匹配，不按子串）及其 reference_period 中的每个年份，且该证据指标同于已引证据，或其数值在引文中只出现一次且未由主张已引证据给出时，编译器把该证据并入主张引用，处置为 included。每条 omitted 且重要的证据须在 limitations 中有且仅有一条程序生成的「未纳入重要证据：摘要（理由）」披露，过期披露被拒绝；因此 important_inclusion_rate 的分母包含这些遗漏。正文单元引用的证据若带 original_institution，单元文本须点名该机构（全称、去括注名称、括注简称，或所引原文未写全称时作为机构称谓使用的最长中文名称前缀（其后紧接「预计」「认为」「指出」等转述动词，如原文只写「惠誉预计」时的「惠誉」）；表格行连同其表头行检查）。编译正文时，主张仍未点名的机构由程序按 original_institution 以括注放在陈述该证据完整 value_literal（及紧随的百分号、千分号或「/日」类单位后缀）之后，该数值在主张中出现多次时只取所在分句含该证据 reference_period 全部年份的那一处，仍不唯一则不猜测、按正文未复述处理；定性证据的括注放在与所引原文有至少 8 个连续相同字符的最长匹配分句之后；正文未复述该证据时，在引用处注明「（所引资料：机构）」，不贴在其他机构的分句旁（表格行按单元格定位，未定位者在末格）。校验对未经编译的稿件仍拒绝未点名。编译时主张中不含数字、属于方法说明（口径可比性、归属推理、引文范围、资料缺口等）的「；」分句及括注被移入该主张附注（一般否定措辞须同时具有比较口径等方法语境），首个分句保留；模型草稿本身不被改写。论断各自成句（中文以「。」分隔）。论断正文（不含程序生成的引用标签与附注标记）超过 400 个汉字（250 词）的段落在论断边界均衡拆分为多个映射段落，整段附注随最后一段；某一章节下只有一个子标题时，该子标题被去除，其内容归入上级章节。摘要按所引证据首次出现的一级章节分段。摘要篇幅为写作目标，程序校验其正文证据引用与格式。正式发布时过长的正文和摘要在句子或分句边界分段，引用位置与证据映射沿用已验收稿件。应用宿主在主题分配后，把同一机构、同一 value_literal、同一指标、同一地域、同一参考期间（年度表头标记统一，季度和月度保留，任何字段未知时不强制归组）的文字与表格原子归入首个原子的主题，使同一事实由一个章节陈述。应用宿主的分节大稿合并后，另请 AI 对照终稿正文标出被正文否定或已不再对应正文的分节限制说明（含分节复核未决意见），同时识别已有较早条目完整表达的重复说明，程序删除被标出的条目；全局正文审查与全局摘要复核的未决意见针对终稿本身，不参与该核对，原样披露；分节复核未决意见带分节标题前缀，段号指分节内顺序。引用、编号、标题层级、附注、书目、覆盖由程序验收；数值表达、可比性与语义支持由实际审查判断，格式验收不能代替语义复查。

review 包含 method（same_context 或 independent_context）、origin（实际审查来源）、coverage_note、fidelity_note（真实覆盖与忠实性检查记录）、unresolved（未解决问题列表，非空阻止交付）。independent_context 还须有来自实际独立执行的不同 first_context、second_context。不得声称未实际执行的审查。

## 5. 宿主书目、排版与审计规则

中文正文自然段首行缩进两个汉字：HTML 用 2em 首行缩进，Markdown 用两个全角空格；续行不缩进，标题、列表、表格、附注和 APA 书目保持原有格式。候选稿不手动缩进。

篇幅仅作审计统计，不作为验收门槛。统计候选正文映射块，排除标题、段落标记、规范证据引用、附注标记及脚本生成的书目。中文统计汉字（han_characters）；其他语言统计 Unicode 字母数字词（words，连字符或撇号连接的词为一词）。不要求精确适配非空格分词语言。自动说明支持中文/英文（非中文默认英文）。

- `references` 是逐份文献的数组。每项必填 `author`（APA 作者名或机构全名，可 null）、`date`（YYYY、YYYY-MM、YYYY-MM-DD 或 null）、`title`（真实标题或 null）、`provenance`（具体原件、章节/页或标题定位及元数据依据）、`evidence_ids`（引用该文献的证据 ID）。可选 `short_author`（已知机构简称）、`publisher`、`url`（真实 http/https 链接）、`description`（标题缺失时必填，客观资料描述）。证据只归属一份直接使用的文献，所有且仅纳入证据必须映射。按原件确认作品边界，不按机构名把不同报告合并；同一作品不得因添加转引说明或改写作者而重复登记；按规范化作者、题名或缺题描述、日期、容器及卷期页码、版本等元数据与 URL 检查重复；不同作者的同名同年作品不自动归并，作者别名与转引由宿主按原件核对。转载与原始作品区分，不将未见原报告冒充直接阅读。已有 publication_date 不得与书目冲突。未知作者、年份、标题如实留空；数据年份、预测年份不能替代出版年份；不能根据报告主题创造书名。书目显示字段不得包含内部证据、附注或加粗标记；渲染仅解释原始候选输入，不重复解释已生成 HTML。元数据语义真实性由 AI 对照原件检查。

- `finish` 把每个引用簇转换为带原文位置的作者—年份引用，如 `（阿联酋经济材料，第18段、图片4）`、`(ENBD, 2026, p. 3)`；中文缺出版年时不写 n.d.。位置由证据 location 转换（Word 段落及表格行、图片、脚注、页码、行号、网页段、工作表行）。同一主张多份作品以「；」分隔，各自链接到参考文献行；不同预测分别陈述或以明确比较共同引用，保留各自归属。同一作者同年多作品自动 a/b 区分。引用簇、unit_id 与真实证据 ID 的对应关系保留在 `publication.citation_groups`。参考文献行下列出所引证据的原始机构及其发布时间；HTML 每行参考文献提供可展开的原文位置、机构、发布时间与引文，不显示证据 ID 或内部路径。附注分两部分：「局限与说明」把 limitations 及程序过程说明按主题分条（范围说明、口径与可比性、时间与期间、来源与归属、数据缺口与不确定性、未纳入的重要证据、AI 复核未决意见、综合过程说明），证据 ID 换成「文献名+原文位置」（以「、」「/」「,」连写的一串 ID 合并为不重复的位置），仅中文成果中的 AI 复核未决意见转换复核术语，保留正文附注、其他局限和英文复核术语，复核意见只保留缺陷描述、去除「应…」类修改指令（独立成句者整句删除，句内「，应统一为…」类修改分句连同其后内容删除，引号内原文不动）；「正文注释」为按出现顺序编号的主张附注，HTML 可回跳。总标题不挂附注标记。

- 书目按作者排序、同作者日期及标题排序；报告采用 APA 7 风格的作者、日期、斜体题名、不同于作者的出版机构及已知 URL。缺日期用 n.d.；缺题名用方括号事实描述，缺作者用题名/描述置首。用户指定的编号及多来源压缩是 APA 书目 + 自定义文内混合格式，不声称严格 APA 文内格式。默认 `type: report`；另支持 `book`（可选 edition）、`journal_article`（container 为期刊名，可选 volume、issue、pages）、`chapter`（container 为书名、editors 为 APA 编辑者格式，可选 edition、pages）、`webpage`。DOI 使用真实 https://doi.org/ 链接写入 url。个人作者及编辑者按 APA 姓氏、名字首字母及标点写入，short_author 写入适当的文内姓氏表达（如 Smith et al.）；不同类型必填字段不足时不得猜测。暂不涵盖法律、影音、数据集等专门 APA 类型。

当同一文献内的图表明确署名数据来源时，中文发布稿可补充数据归属。程序仅匹配同一地域、期间、行业和实际增速的记录，在对应数值旁标明报告机构引自统计机构，并标注图表位置。名义增速、增加值和占比保留各自原有来源。该显示说明沿用候选稿的引用、证据处置和审计统计。

## 6. 交付与复用

`synthesis.md` = 总标题、无可见引用的分段摘要、纯文本逻辑提纲、渲染后正文、附注及参考文献，是不含 HTML 标签、锚点、段落注释或 HTML 实体的纯 Markdown（正文注释标记为「〔注n〕」，英文为 `[n1]`），可直接转换为 Word 或纯文本；`synthesis.html` 为独立阅读版，逻辑架构图位于摘要之后、正文之前，为静态可点击树形图，无外部依赖。节点由正文标题唯一生成，保留全部层级、编号、原文及顺序；没有分级标题时只显示总标题。图中连线表示层级，不表示因果。Markdown 提纲与图共享相同节点及顺序，以缩进列表表示层级。`synthesis.json` = 冻结 request（schema_version、skill_version、run、input、task）+ candidate 的 abstract、units、dispositions、paragraphs、review、limitations 六字段 + publication（唯一规范化 references、notes（正文注释）、limitations（按主题分组的局限与说明 `{topic, items}`）、citation_groups（含生成的 label）、logic_tree）+ audit（脚本计算）。正式 JSON 顶层另有 `checksum`；候选数据仍为第4节八字段，版本由冻结 request 的 synthesis-10 标识；正式 JSON 不重复存储候选 references/notes，不存手填反向索引。只接受本版准备的 Run。audit 包含 status（总体）、synthesis_status（本阶段）、structural_status、semantic_review、source_truth、Markdown 与 HTML 哈希、正文篇幅、摘要独立篇幅、逻辑节点数、处置覆盖及重要证据纳入统计。publication.logic_tree 为顺序节点表 `{id, level, title, parent}`，总标题 parent 为 null；各 heading-N 锚点对应正文真实标题。`publication.citation_groups` 只记录正文引用；摘要证据标记直接保留在 `abstract` 字段，不再重复生成摘要引用簇，不参与正文覆盖率。语义审查标记 host_reported，不冒充程序验证。上游状态保存在 input.retrieval_status；本阶段 synthesis_status 在结构通过且实际隔离复查由宿主申报时为 passed，同上下文复查为 provisional；总体 status 取 blocked、provisional、passed 中较保守者。未完成语义审查阻止发布；附注的「综合过程说明」明确同上下文复查及来源未独立核查的限制。passed 不证明实际独立性或语义正确。important_inclusion_rate 的分母是宿主判定的重要证据，不是独立人工金标准。空分母返回 null。无实际语义审查不得 finish。

下游读取 `input.retrieve_run` 对应的原始导出并比较 plan_hash、audit_hash、evidence_hash，核对 synthesis.md 的 markdown_hash；只有当前任务适用且哈希一致才使用。ID 链为段落 → 单元 → 真实证据 → 原件位置。下游不得仅凭综合文字进行事实核查。来源未验证，局限必须传递；阅读版通过附注提示。

实质输入身份、任务及现行契约一致的既有合格结果可复用；只改研究重点或结构可在新 Run 复用适用单元并重新生成处置、段落和审查。输入变化时新 Run 重新评估全部处置，复用语义仍适用且通过现行校验的单元。脚本运行失败返回 2。成功/provisional 返回 0，不能以退出码代替读取 audit。无脚本或文件能力时明确阻塞，可提供未验收草稿，不伪造正式输出。
