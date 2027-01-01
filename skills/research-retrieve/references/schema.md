# 数据契约 v0.9.1



## 唯一工作路径与存储

```text
PROJECT/
  sources/                # 原始本地文件与规范化网页快照（只读）
  library/
    sources.json           # 按来源身份和内容哈希登记已验收来源版本
    parsed/<parse-key>.json   # 每个源版本与解析后端的当前记录
    atoms/<job-key>.json
    atom-revisions/<checksum>.json
    verification.jsonl     # 研究者明确提交的核验与同源历史记录
    increments/<run>.json # 新增资料对上一冻结目录的增量判断；只存引用和理由
    web/                  # 仅网页导入时：registry, raw, events；未完成事务为 pending.json
    quarantine/           # 仅隔离未通过校验的记录
  output/<run-id>/
    plan.json             # 冻结原件清单及任务引用
    evidence.jsonl        # 下游研究模块的合并导出
    audit.json            # 检索与报告校验、状态、统计
    report.html           # 小文件自包含；大附件使用相对路径
    attachments/          # 附件总量超过16 MiB时生成
```

来源 ID 由项目相对来源路径确定，作用域为本项目；同路径版本按 source_hash 区分。已验收来源目录以来源 ID 为键，保留 current_hash、versions 和原件路径；书目编辑仍在应用草稿中，发布时登记其已确认快照。`claim_id` 标识逻辑主张，分类或展示字段改变不改变主张身份；明确同义修订通过 `submit --claim-links` 继承，不能仅因引文相同自动合并。`origin_id` 初始为 null，不推测独立性。原子复查凭据只绑定实质语义字段，程序后置身份字段由正式记录校验和绑定。书目目录保存已验收值及原件依据，不保存界面编辑草稿、图片草稿或候选项。

JSON 拒绝重复键及非有限数值。`parsed`、`evidence`、`plan.json` 为 `{ "payload": {...}, "checksum": "sha256:..." }`；checksum 是 payload 的规范化 UTF-8 JSON 哈希（字段排序、紧凑分隔符、禁止 NaN）。校验值用于检测意外损坏，不防持有本地写权限的攻击者重新计算。项目单写入者。`sources/` 全目录即授权范围；子集使用独立项目，不能靠研究选证排除未经授权的文件。计划与最终清点各一次，流式计算原件哈希，缓存未命中才加载原件解析；新解析时再次确认加载的字节匹配冻结版本。提交校验当前文件及冻结计划身份；应用单写入者可复用已加载的冻结计划，CLI 独立调用仍读计划，finish 再核对磁盘。没有工作区复制。计划先核对适配器字段及原图身份，再写入解析缓存。证据导出与原文 HTML 是交付物，不属于重复的内部缓存。

`skill_version` 是正式发布契约版本，不是 UI 或应用代码版本。界面、搜索方式或运行速度修改不改变原件解析键、证据键或冻结成果契约；只有实质契约改变才调整相应规则版本。仅接受当前定义的解析、检索、分类、校验和发布契约。缓存只有匹配当前键且通过完整校验才可复用。源文件变更须新建提取计划，研究问题变化只需选证；源文件删除时不出现在新报告。

## 续跑与纠错

提高到独立复查要求时不能用 same_context 缓存满足。常规 provisional 可复用，但保留状态。计划冻结每个已完整验收的缓存记录校验和、验收结果以及规则版本；交付时重新核对记录校验和和原件清单，完全相同才复用该结论，变更则阻塞并要求新计划。新提交记录在 submit 完整验收后，以带 checksum 的 `{run,key,record_checksum,coverage}` 凭据冻结于 `output/.retrieve-RUN/<KEY>.json`。计划 action 是冻结的初始决策，不改写为完成状态；续跑时先查看凭据，核对 run/key 和缓存记录校验和；有有效凭据直接跳过语义提取。需要确认提交时用相同缓存 payload 重试 submit（返回原验收结果，不再次完整验收）；凭据损坏或不匹配停止查明原因。无凭据且先前写入中断时，可用同一实际提交结果重试；不同内容不能覆盖已验收凭据。finish 使用同一验收入口核对，不重复完整验收。运行统计 metrics 与实质覆盖 profiles.coverage 分离。显式纠错使用新 RUN 的 `plan --correct KEY`，仅指定已验收键进入 scan，重新提取并复查；submit 检查原记录身份并禁止独立复查降级。旧正式 Run 不变。源文件或冻结记录身份不再匹配时阻塞。

## 文档记录与图表

`parsed/<parse-key>.json` payload: `source`（sources/相对路径）、`source_hash`、`size`、`backend`、`parse_version`、`adapter_hash`、`parse_status`（parsed/partial/failed）、`issues`、`chunks`、`visuals`、可选 `web`、`confirmation`。`parse_status: parsed` 表示程序解析完整，或研究者已确认在缺少所列内容的情况下继续处理（见「不完整解析的人工确认」）。每个 chunk: `chunk_id, location, kind, text, text_hash`。解析阶段识别结构标题；超长文本优先按临近句界切分，无法找到句界时保留连续字符位置，宿主需结合相邻块阅读。PDF chunk 另有 `page`（1基）及 `bbox`（解析器坐标）。位置和 ID 来自程序；DOCX 图表由宿主视觉转录；PDF 文字层之外内容、复杂表格、对象无法核验时阻塞。原始 DOCX/PDF 文档保持只读，`visuals` 仅存原图位置、哈希及处置元数据。解析记录只保存一份转录正文，并保留图表 method、review_note、status、resolved；完整状态不得含未解决图表。DOCX 单元格段落保留换行，原生线性数学文字保留；无法可靠表达的结构化公式标不完整。TXT、Markdown 和 CSV 自动识别 UTF-8（含 BOM）或 GBK。Markdown 保留原始行，识别的标题在 location 中标记层级。逗号 CSV 与 TSV 保留原始行，分号或制表符分隔的 CSV 按相同单元格边界序列化为逗号 CSV。显式视觉适配改变时更新当前解析记录。原始文件的解析能力受宿主、PyMuPDF 与格式限制。

所有宿主和 CLI 统一采用 `docx-6`，按完整行缩小图表转录块，同一原图的转录文本和字符位置连续保留；转录块置于原图在正文中的阅读位置（所在段落或表格之后），与所在章节标题和相邻正文共享上下文。块 ID 不变；`docx-5` 解析记录按新版本重新解析（适配器保留时无需重新转录），其原子缓存随解析校验和变化重新提取。

DOCX 补充适配器（输入文件，不需复制进缓存）：

```json
{"sources/report.docx":{"source_hash":"sha256:...","images":[{"location":"word/document.xml/image 1/word/media/image1.png","media_hash":"sha256:...","status":"transcribed","method":"visual_transcription","review_note":"已逐行核对原图及表头","text":"原图实际转录文字"}]}}
```

无研究文字的图片可用 `status: no_research_text` 并说明原因。`method` 为 `visual_transcription` 或 `ocr_reviewed`。不得替换原生正文；原图无法读取则不标完成。若唯一视觉解析缓存损坏且原适配器未保留，必须重新转录原图。

## 不完整解析的人工确认

适配器可带 `confirmation: {"confirmed_issues": ["…"], "confirmed_at": "ISO-8601"}`；该字段适用于所有解析后端，非 DOCX 适配器的 `images` 必须为空。仅当 `confirmed_issues` 与本次解析得到的问题清单完全一致、有可读取内容且不含 `unresolved visual` 时生效：解析记 `parsed`、`issues` 清空，`confirmation` 写入解析记录。原件哈希或问题清单变化即失效，须重新确认。图片仍逐张核对，不能用确认跳过。DOCX 中没有任何 drawing 引用、因而不进入图片核对的 `word/media` 文件另记 `unscanned pictures:` 问题。应用只在研究者于界面勾选核对声明并点击「确认并继续提取」时写入确认，不自动放行。`confirmation` 随计划任务和资料库验收记录保存；综合快照按来源携带 `confirmed_issues`，成稿「局限与说明」逐来源披露。

## PDF 解析

PDF 统一使用 PyMuPDF 本地解析文字层，记录页码和坐标；识别到的有边框表格按行保存为带坐标的 csv_row；复杂图表、扫描件或无文本页标为 partial/failed，阻止完整性验收；partial 只能按上节由研究者确认后继续。只对可恢复的失败使用 `--retry-parse` 和新 RUN；同一 PDF 内容的 partial 不重复解析，图形、图像、扫描件无自动视觉适配器。修正原件或升级解析规则后才重新解析。

## 提交 result.json

宿主依据逐字表头和数值所在列归类。对事实或预测/估计类数值，带 `e` 的年度列（如 `2026e`）写为「估计数据」，带 `f` 的年度列（如 `2027f`）写为「预测数据」。两者均归「预测/估计数据」，`reference_period` 保存表头列名，包括后缀，分类理由记录该列名。视觉表格切分后沿用同图的原表头锚点，以相同规则处理各片段。无后缀的年度列沿用原有分类规则。

每份文档一个 JSON。超大型图表转录按完整行组分段，位置后缀为连续字符范围，仍对应同一原图。以下为示意字段，真实值必须从计划与原文读取。证据 ID 为 `validate.evidence_id(e)`，由原子版本、源路径和源哈希、块 ID、引文、引文位置、取值位置、摘要计算；不依赖分类。`quote_start` 为 Python 字符串零基字符位置。`value_start` 同理，`value_literal` 必须是引文内的原文取值；定性表格单元可保留 literal 和位置，但 value/unit=null、qualifier=literal。数字不自动换算单位。千分位、正负号及常见区间共享数值词法；数值锚点不得截断数字、区间或附着单位。表格/视觉转录/CSV/TSV 的数值词法和符号只能在当前单元格内匹配，不得跨列拼接数值。单位、限定词和方向由模型判定：单位用原文用词，程序只核对单位文字是否出现在该条引句或关联锚点中，查不到照存并在覆盖审计 `unresolved` 记「单位待核」（附 `evidence_id` 与原文引句），提取结果、选证页面、导出报告和综合稿局限同时标出。程序枚举原文打印的数值（日期、页码、序号、列表编号、链接和 CO2 类字母标签除外）与受支持分数；不保证识别任意自然语言数量表达。阿拉伯数字及受支持精确分数不能以定性锚点绕过校验；不支持的数量表达由宿主如实记录和核验。数值必须为合法数字、范围或受支持的分数，数值、正负号及字符偏移必须与引文匹配；未支持的量化表达不得伪造为确定数值。未知 `reference_period` 明示 unknown。每条数值证据另有程序计算的 `value_min`、`value_max`（JSON 数值）：单值两者相等，区间为上下界，受支持分数为其小数值（如 1/3）；非数值证据不得含这两个字段，校验要求与 `value` 一致。表格行证据（DOCX `table_row` 非首行、视觉转录 Markdown 表格数据行）必须在 `relation_anchors` 中包含所在表的逐字表头行：DOCX 为同表第 1 行，视觉转录为同一原图中位于该行之前、列数相同、紧随分隔行的最近表头；应用宿主自动附加，外部宿主自行提供，缺失则校验失败。下游以表头锚点按列解释数值（如「GDP占比」列），不得仅凭数据行猜测列义；界面「原文」以 `validate.display_quote` 显示表格行：仅有一个列数相同的非自身表格锚点时显示为「列名：值」，否则只列出单元格值；表头年份列（如 `2027f`）在模型未给出期间时由宿主写入 `reference_period`。`original_institution`（原始机构：句内点名的机构，否则所在章节标题指明其报告的机构；转引时为被引用机构，引用方记入 `attribution`）与 `publication_date`（报告发布时间，如章节标题中的「2026年10月」）必须逐字出现在主引文、关联锚点或网页来源元数据中（`publication_date` 可写作与原文「YYYY年M月[D日]」等价的 `YYYY-MM[-DD]`）；仅出现在所在章节标题时程序（应用及 CLI submit）附加该标题为关联锚点；应用宿主将仍无法定位的值留空，不推测、不翻译。应用宿主在文档全部块验收后，以复查记录 `replace` 方式（`replacement_ids` 指向数值记录、附 resolution）去除同块内与某条数值记录摘要完全相同的无数值副本，复查凭据随之重新绑定。机构、发布时间和地区由模型依据引文、表头、图注、章节标题和上下文判断，依据不足则留空（地区记 `unknown`）；程序不从标题、图注或地名推断，只为模型给出的值补可定位的锚点，已给出的值不覆盖。表格表头首列为「指标」时以行标签为指标，否则以非年份列名为指标（年份列且首列不是「指标」时指标保持 unknown，不把地区、行业等行标签当作指标）；模型未给期间时，若数值所在分句（去掉句首列表序号）只有这一个数值，取其中唯一的日期表达（如「2026年第一季度」「2027—2029年」「10月」），表格行取行标签中唯一的日期表达。同一块内摘要完全相同的首轮候选由程序标出并作为复查必查事项交模型修正（「从A到B」分别说明各数值的含义，或排除重复项）；这是复查提示，不是阻断校验。可选 `event_time` 保存原文明示的事件发生或生效时间表达，必须出现在主引文或关联引文中；不把统计期间、发布时间、采集时间当作事件时间。未知或不适用时省略或为 null。旧记录不补造时间。`source_block` 为该条所在的表或段，由程序在提交时按解析结构写入（覆盖提交值，模型不参与）：Word、PDF 表格行取所在表；xlsx、CSV、TSV 和 Markdown `|` 行取行号连续的一段（空行分开两张表，只含分隔符和空白的 CSV、TSV 行视为空行），HTML、网页取连续的表格行；表的标识为其首行位置，其余为单个解析单元；提交校验要求与解析结构一致。不进入主张身份。此前已验收的记录没有该字段，分组按原位置规则处理。跨块证据可用 relation_anchors；每个锚点保留真实连续引文及位置。网页证据额外 `web_source` 精确复制解析元数据中的 url/title/publisher/publication_date/capture_kind。

`publication_date` 仅接受有效公历日期或年月、年份精度（如 `2026年10月`、`2026-10`、`2026-10-15`）。主持程序清空无效候选值，提交校验拒绝无效日期。「报告」等泛称不能作为 `original_institution`。已明确识别的机构标题限制在本节；拉丁字母标签（如 `IMF：`）只在结构标题块中视为机构，普通段落中的此类标签仅在冒号后紧接「《」或「YYYY年M月」报告标题时才视为来源标题，`PMI：`、`CPI：` 等指标小节不作机构，`Source`、`Note`、`Figure`、`Table`、`Chart` 等版式标签一律不作机构；视觉转录的「数据来源」图注只列单一具名来源时由模型记为机构（「Wind，作者整理」等多来源或整理说明不算），程序在图注含该值时补图注锚点；仅由前节标题支撑的报告日期在改属本节时清除，引文内可定位的日期保留。可选 `report_title` 保存当前机构报告标题，必须逐字锚定。相同汇编文件内，机构、报告标题及日期可共同区分报告版本。转引记录的 `original_institution` 保存被引用机构，`attribution` 保存引用机构，并保留直接引文和署名锚点。`attribution` 只能是记录所在章节标题点名的报告机构（引用方），且不同于 `original_institution`；章节标题附为关联锚点。机构名后仅跟「认为/称/表示/指出/材料/报告」时规范化为该机构；原因短语、列举的其他主体、残缺名及与原始机构相同的自引，由宿主（应用及 CLI submit）清空，提交校验拒绝，原始机构保持不变。

升降方向写在主张中；数值变化原文用词表达时，模型另给可选 `value_direction`（`up`/`down`，持平或水平值可记 `level`），程序只校验取值合法且记录带数值，不从原文推断。已核验的同块数值记录仅在取值位置和其余记录字段均一致时合并，复查保留被替换记录及替代 ID。报告在量值、单位、指标、地区、期间与来源字段均一致时关联图表与正文中的不同出处。


```json
{
  "atom_version":"atom-1",
  "parse_checksum":"sha256:...",
  "retrieval_version":"retrieve-8",
  "review_method":"same_context",
  "review_provenance":{"origin":"本次实际复查方法"},
  "evidence":[{
    "id":"E...","source":"sources/report.txt","source_hash":"sha256:...","chunk_id":"CH...","location":"line 1",
    "quote":"石油GDP增长7%。","quote_start":0,"summary":"石油GDP增长7%","subjects":["油气GDP"],
    "geography":"UAE","reference_period":"2026","indicator":"石油GDP增速","value":"7","unit":"%","value_literal":"7%","value_start":7,
    "basis":null,"qualifier":null,"original_institution":null,"publication_date":null,"report_label":"报告",
    "relation_anchors":[],"status":"unverified",
    "information_type":"事实数据","information_subtype":"变化数据","taxonomy_version":"taxonomy-1","classification_reason":"资料作为实际增长率报告","attribute_tags":[]
  }],
  "reviews":[{
    "chunk_id":"CH...",
    "first_pass":{"decision":"exclude","candidates":[],"reason":"首轮实际排除理由"},
    "second_pass":{"decision":"include","candidates":["E..."],"reason":"第二轮识别石油GDP"},
    "final_ids":["E..."],"resolution":"复查确认遗漏主张，补入证据",
    "numeric_dispositions":[],"unresolved":[]
  }]
}
```

`first_pass/second_pass` 分别记录真实候选与理由。未保留候选必须在同一块的 `rejected_candidates` 中逐项登记 `id,summary,quote,quote_start,decision,reason`，ID 对应两轮候选的并集减去最终集合；`decision` 为 exclude 或 replace，replace 另有非空 `replacement_ids` 指向本块最终证据。最终证据必须至少出现在一轮候选中。裁决仍写入 `resolution`；不是从最终记录反推两个相同账本。每块必有一条 reviews；即使排除或无证据也需实际判断。`decision=include` 必须有候选，`exclude` 候选为空。任一轮集合与最终集合不同或两轮不同必须有裁决。未完成块不得伪造；未裁决事项写入 unresolved：这是模型复核意见，不阻止提交；程序逐条列入覆盖审计的 `unresolved` 供研究者核查，并使该文档至多为 provisional。

`numeric_dispositions` 对程序 `numbers` 返回无 evidence_ids 的候选记录 `start,end,token,decision,reason`；decision 为 metadata、context_only。相关则补证据并重新枚举。缺处置的数值、被排除的表格数据单元格数值（有逐字表头的表格数据行中非首列单元格）和处置为 context_only 的数值不阻止提交，程序逐条列入覆盖审计 `unresolved`；应用提取时对缺处置和表格单元格排除提示模型补一次。引句或锚点无法定位、数值与原文不等的条目，应用重试后仍错只扣下该条并列入 `unresolved`；该清单在定向补提结束后按最终记录生成，按数值在原文中的位置对应（无数值的条目按主张）。数字枚举只排除日期、序号等非数量写法：日期规则不跨单元格，带百分号或小数的数一律保留。“年”只在前面是 19/20 开头的四位年份（含年份并列与“2024—25年”式缩写）或带“第”的序数时按日期排除，其余整数（如“经过5年”“25年”）列为候选，是否实质数值由模型决定。

正式对象执行字段白名单校验：bundle、证据、复查、两轮判断、排除候选、数值处置、关联锚点、解析记录及图表记录均禁止未定义字段。`review_provenance.scope` 可选，用于实际复查范围说明；其余字段按本节定义。`resolution`、`rejected_candidates` 可在无分歧时省略。所有复查方式必须提供非空 `review_provenance.origin` 说明本次实际复查方法及来源；`independent_context` 另须提供不同的 `review_provenance.first_context` 与 `second_context`。标识去除首尾空白后必须不同。这些标识由宿主提供，脚本无法证明独立性；未确实运行不得填写。仅接受 same_context 与 independent_context 两种真实复查方式。仅接受 taxonomy-1。分类字段缺失、错误或不符合当前规范均为校验失败；无效缓存统一隔离并重新提取。一级和二级均必须符合 taxonomy.md；分类无法解决则阻塞。

## 网页获取

`ingest.import_web(url, sources, store, refresh=…, html=…, host=…, final_url=…)`。宿主快照 schema `research-web/v1`：`url,title,publisher,publication_date,language,canonical_hint,capture_kind,status,issues,assets,units`；units 为 `{kind,text}`（heading,paragraph,table_caption,table_row,footnote,visual_text）。`capture_kind` 为 html、host_rendered、article_excerpt、search_preview、failed；html/host_rendered 的 parsed 要求完整正文已核查。article_excerpt 仅表示已核对的网页可见正文段落，不代表全页覆盖。该类型仅用于允许摘录的联网检索，保留原始 HTML、URL 和摘录标识。每个网页资产记录 `kind,url,alt` 等原始信息；仅当宿主实际核验后可标 `status:no_research_text` 和 `review_note`，或 `status:transcribed`、`review_note` 和指向 `visual_text` 的零基 `unit_index`。HTML 解析对 `img`、`svg`、`canvas` 自动标 `status:image_not_read`：图片内容不读取，只导入页面文字，应用须告知跳过的张数；视频、iframe、嵌入对象不适用。未经处置的资产强制标 partial。缺任何文字块标 failed；只有标题而无正文标 partial；复杂结构、嵌套表格的阅读顺序不确定或部分预览标 partial 或 failed；表格行尽量保留。元数据字段（title、publisher、publication_date、language、canonical_hint）只能为非空字符串或 null，导入与解析共用校验及状态判定；所有合法 JSON 网页快照均保留来源元数据，不依赖 `.web.json` 文件名。HTTP读取不支持 JS；宿主获取能力、版权和权限优先。不得保存不允许复制的完整网页；此时以许可片段入库，标部分资料。HTTP公共地址检查只是基础防护，需要宿主网络隔离防止 DNS 重绑定；不跟随文章中的链接。默认使用已有快照而非当前网页；刷新先获取并校验，再发布本次实际捕获结果。替换前将此前快照的原始字节按 SHA-256 保存在 `library/web/snapshots/<hash>.json`，事件记录 `previous_hash`，内容未变化不重复归档。刷新失败保留旧快照作为历史版本，当前记录标为失败或不完整并阻塞检索；不得把历史快照当成本次成功采集。快照与登记表通过带校验和的 pending.json 事务协调；I/O 中断时 plan/finish 阻塞，重试导入器按原事务恢复后再获取。原始 HTML 归档复用前核验哈希。计划冻结 web_captures（来源、内容哈希、URL、状态、抓取时间、原始归档哈希），不把抓取时间混入语义内容身份。

## 核验与同源记录

`library/verification.jsonl` 是单写者追加式校验链。记录绑定冻结目录、证据内容哈希、明确判断和依据；`verification` 类型记录状态、支持与反驳引用及 supersedes，`origin` 类型记录已知同源证据及原始出处。历史原子记录不覆写；同源标识通过当前核验记录读取。未知来源保持未知，不依据机构名称猜测独立性。综合和分析冻结适用的记录。核验更新不改变历史成果，且不自动提升其整体 source_truth。

## 验收与下游

未发布计划位于 `output/.retrieve-RUN/plan.json`。`finish` 将冻结计划、证据、HTML、附件及审计先写入同文件系统暂存目录，整体重命名到 `output/RUN/`；中途失败不发布，保留原工作计划。`audit.json` 中 `files` 绑定除审计自身外全部正式文件的 SHA-256，顶层 `checksum` 是其余字段的规范化 JSON 哈希。`verify` 只读检查当前契约、完整文件集及哈希，不重新读取原件。`finish` 默认在检索阻塞时返回诊断（退出码2），不写入 audit.json、evidence.jsonl、report.html，尚未完成的 scan 可继续提交。仅明确授权部分交付且没有独立复查要求时使用 `finish --allow-partial`，写入阻塞的正式部分成果；发布后不能再提交或覆盖。报告渲染阶段同样先验收再发布，结构失败时默认只返回诊断，临时附件自动清理；仅非严格任务且明确授权才发布阻塞报告。`audit.json` 包含解析、两轮覆盖、数值候选、分类、证据定位、缓存操作及报告状态。`passed` 表示结构及宿主申报的独立复查要求通过，不保证真实语义召回；`provisional` 表示同上下文；`blocked` 表示存在未解决问题，报告只作部分成果。正式研究报告须由下游 Verify 独立核查客观真实性。`evidence.jsonl` 是后续 Skill 的唯一导出数据契约，`audit.json` 提供原件范围及覆盖情况；保留原始位置与状态。`report_status` 仅代表实际 HTML 结构及附件校验，独立于 `retrieval_status`；结构正确的部分报告仍可报告 passed，但总体检索依旧 blocked，HTML 明示部分结果。报告通过不能提升检索质量。

HTML 为精简阅读视图：原子信息检索解析报告，正文仅有全部信息点和标签、原文核验两节。仅展示命中原文及必要标题，完整解析记录与审计留在资料库及 audit.json；原件可下载（仅授权且可合法保存的原件）；总附件超过16 MiB时使用相邻相对路径附件，原件流式复制，附件与冻结的原件哈希比较，不再次读取原件计算相同哈希；图表只读取命中原图。表格按读者字段（信息点、引文、指标、地区、时期、数值、机构等）搜索，提供六类及原始机构筛选、数值与时期列、“查看原文”和每段返回索引链接；原文核验按文件折叠，跳转或打印时自动展开，仍为单文件离线可读，不提供全文切换或技术验收附录。重叠高亮保留准确的证据 ID 与角色配对。HTML 的 appendix_chunks 和 appendix_return_links 统计实际展示单元，chunks 统计全部解析块。

应用直接复查：review_provenance.protocol 为 direct-review 时，每块 review_receipt 为实际验收判断（除凭据本身）与按 ID 排序的该块最终证据的规范化哈希；覆盖审计保留逐块映射。活动证据缓存只接受 direct-review 或外部宿主真实复查（无应用协议字段）；不支持旧应用协议。旧缓存校验失败后隔离并重新提取，历史正式发布文件不修改。外部宿主不伪造应用协议。应用选证的 review_receipts 覆盖所有 ID，result_hash 绑定最终逐条 decisions，receipt_hash 绑定冻结请求、分组判断及入选信息分类；正式发布后清理临时检查点。历史已发布记录不重写。选入证据有单位待核时，选证 plan 写入 `unit_doubts`（证据 ID 列表），report.html 只按该列表标记；没有该字段的历史选证按原样渲染和校验。retrieve-8 的未映射数值审计包含契约支持的中文分数。retrieve-7 正式目录仍按冻结文件校验；待处理计划应重新建立。

## 新资料增量评估

应用新增资料时冻结上次已验收目录。沿用原件哈希拒绝完全重复文件；来源目录追加已解析正文哈希，正文一致不等于已证实来源独立。新资料仍保留原始证据，提取验收之后、应用正式交付之前，仅比对新增或内容版本变化的原子。评估绑定两次目录校验值及证据内容哈希；七类关系为 new、supplement、update、correction、conflict、corroboration、duplicate，另有 pending。候选有限时不能直接判为全新；同批按固定顺序与此前新增信息比较；同一文档内，来源哈希、引文（忽略空白）、数值、数值字面、单位、已知期间、已知指标、口径、限定、地区、原始机构与主体及摘要全部一致的后一条记为 duplicate 并关联该摘要的首条（忽略上下文锚点）；上述字段一致但摘要措辞不同时，程序只配对，把前面各种措辞的首条作为候选交给增量评估模型判断是否重复（指标或期间为 unknown 时不配对，不跨文档配对，原子照常保留）。某条增量判断经一次修复仍未通过程序校验时，只把该条记为 pending（不写检查点），其余照常入库；模型服务本身的错误（网络、额度、登录）仍中止本批。待判断表示系统未能确认与已有资料的关系，信息已入库、可检索选证，仅作参考上下文，不阻塞。AI 判断不等于事实核验，不改写原子、不自动删资料。同一原始发布者同一统计期间的明确修订归为 correction；已有序列下一期数据归为 update；同源转载及相同实质的转述归为 duplicate，不能按表述差异计作补充。独立佐证必须在判断理由中逐字引用新增原文的独立取证依据；不同媒体转载不能当作独立证据。已完成批次以校验记录续跑，首次建库不调用评估模型。

评估结果以目录版本绑定，每次新增资料沿上一评估校验链继续；后续综合和分析只使用当前范围内且证据版本仍匹配的记录。正文哈希相同是比对线索，不自动抹除不同来源的证据。重复信息保留，供研究者决定是否使用。独立核验由研究者明确提交，评估模型不更新核验状态。
