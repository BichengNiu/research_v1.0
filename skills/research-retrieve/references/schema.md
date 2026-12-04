# 数据契约 v0.9.1

解析、引用定位、数值校验、复查与发布规则由本文件定义。默认无主题模式的存储、字段及研究选证见 [原子信息契约](atoms.md)。本文件中的主题合同、主题相关性和 `library/evidence/` 针对显式 `--topic` 兼容流程。

## 唯一工作路径与存储

```text
PROJECT/
  sources/                # 原始本地文件与规范化网页快照（只读）
  library/
    topics.json           # 主题合同，宿主登记语义等价别名
    parsed/<parse-key>.json   # 每个源版本与解析后端的当前记录
    evidence/<job-key>.json   # 文档×主题证据及统一复查记录
    web/                  # 仅网页导入时：registry, raw, events；未完成事务为 pending.json
    quarantine/           # 仅隔离未通过校验的记录
  output/<run-id>/
    plan.json             # 冻结清单、主题及任务引用
    evidence.jsonl        # 下游研究模块的合并导出
    audit.json            # 检索与报告校验、状态、统计
    report.html           # 小文件自包含；大附件使用相对路径
    attachments/          # 附件总量超过16 MiB时生成
```

JSON 拒绝重复键及非有限数值。`parsed`、`evidence`、`plan.json` 为 `{ "payload": {...}, "checksum": "sha256:..." }`；checksum 是 payload 的规范化 UTF-8 JSON 哈希（字段排序、紧凑分隔符、禁止 NaN）。校验值用于检测意外损坏，不防持有本地写权限的攻击者重新计算。项目单写入者。`sources/` 全目录即授权范围；子集使用独立项目，不能靠主题合同排除未经授权的文件。计划与最终清点各一次，流式计算原件哈希，缓存未命中才加载原件解析；新解析时再次确认加载的字节匹配冻结版本。提交只校验当前文件及有效主题；没有工作区复制。计划先核对所有主题、适配器字段及原图身份，再写入解析缓存。证据导出与原文 HTML 是交付物，不属于重复的内部缓存。

仅接受当前定义的解析、检索、分类、校验和发布契约。缓存只有匹配当前键且通过完整校验才可复用。源文件或主题变更须新建计划；源文件删除时不出现在新报告。

## 主题合同

`topics.json` 示例（键为稳定名称，可有确认等价的 aliases）：

```json
{"oil-2026":{"aliases":["2026年阿联酋油气经济表现"],"contract":{"subject":"2026年阿联酋石油经济表现","geography":"阿联酋及直接GCC对照","period":"2026及必要历史和2027展望","dimensions":["产量","出口","价格","收入","政策"],"include":["直接描述及原文明确联系"],"exclude":["一般无关宏观背景"],"relation_policy":"source_explicit","context_policy":"necessary_only","dependency":"document_local"}}}
```

合同字段必须完整；数组排序、去重后计算 hash。自由文本相似度不等于覆盖范围相同。计划查找明确登记的主题或别名，未知或歧义时报错；跨文档依赖须拆分为局部问题或明确阻塞。提高到独立复查要求时不能用 same_context 缓存满足。常规 provisional 可复用，但保留状态。计划冻结每个已完整验收的缓存记录校验和、验收结果以及规则版本；交付时重新核对记录校验和和原件清单，完全相同才复用该结论，变更则阻塞并要求新计划。新提交记录在 submit 完整验收后，以带 checksum 的 `{run,key,record_checksum,coverage}` 凭据冻结于 `output/.retrieve-RUN/<KEY>.json`。计划 action 是冻结的初始决策，不改写为完成状态；续跑时先查看凭据，核对 run/key 和缓存记录校验和；有有效凭据直接跳过语义提取。需要确认提交时用相同缓存 payload 重试 submit（返回原验收结果，不再次完整验收）；凭据损坏或不匹配停止查明原因。无凭据且先前写入中断时，可用同一实际提交结果重试；不同内容不能覆盖已验收凭据。finish 使用同一验收入口核对，不重复完整验收。运行统计 metrics 与实质覆盖 profiles.coverage 分离。显式纠错使用新 RUN 的 `plan --correct KEY`，仅指定已验收键进入 scan，重新提取并复查；submit 检查原记录身份并禁止独立复查降级。旧正式 Run 不变。源文件或主题不再匹配时阻塞。

## 文档记录与图表

`parsed/<parse-key>.json` payload: `source`（sources/相对路径）、`source_hash`、`size`、`backend`、`parse_version`、`adapter_hash`、`parse_status`（parsed/partial/failed）、`issues`、`chunks`、`visuals`、可选 `web`。每个 chunk: `chunk_id, location, kind, text, text_hash`。解析阶段识别结构标题；超长文本优先按临近句界切分，无法找到句界时保留连续字符位置，宿主需结合相邻块阅读。PDF chunk 另有 `page`（1基）及 `bbox`（解析器坐标）。位置和 ID 来自程序；DOCX 图表由宿主视觉转录；PDF 文字层之外内容、复杂表格、对象无法核验时阻塞。原始 DOCX/PDF 文档保持只读，`visuals` 仅存原图位置、哈希及处置元数据。解析记录只保存一份转录正文，并保留图表 method、review_note、status、resolved；完整状态不得含未解决图表。DOCX 单元格段落保留换行，原生线性数学文字保留；无法可靠表达的结构化公式标不完整。CSV/TSV 保留原始行及单元格边界。显式视觉适配改变时更新当前解析记录。原始文件的解析能力受宿主、PyMuPDF 与格式限制。

DOCX 补充适配器（输入文件，不需复制进缓存）：

```json
{"sources/report.docx":{"source_hash":"sha256:...","images":[{"location":"word/document.xml/image 1/word/media/image1.png","media_hash":"sha256:...","status":"transcribed","method":"visual_transcription","review_note":"已逐行核对原图及表头","text":"原图实际转录文字"}]}}
```

无研究文字的图片可用 `status: no_research_text` 并说明原因。`method` 为 `visual_transcription` 或 `ocr_reviewed`。不得替换原生正文；原图无法读取则不标完成。若唯一视觉解析缓存损坏且原适配器未保留，必须重新转录原图。

## PDF 解析

PDF 统一使用 PyMuPDF 本地解析文字层，记录页码和坐标；复杂图表、扫描件或无文本页标为 partial/failed，阻止完整性验收。只对可恢复的失败使用 `--retry-parse` 和新 RUN；同一 PDF 内容的 partial 不重复解析，图形、图像、扫描件无自动视觉适配器。修正原件或升级解析规则后才重新解析。

## 提交 result.json

每份文档×主题一个 JSON。以下为示意字段，真实值必须从计划与原文读取。证据 ID 为 `validate.evidence_id(topic_hash,e)`，由主题哈希、块 ID、引文、引文位置、取值位置、摘要计算；不依赖分类。`quote_start` 为 Python 字符串零基字符位置。`value_start` 同理，`value_literal` 必须是引文内的原文取值；定性表格单元可保留 literal 和位置，但 value/unit=null、qualifier=literal。数字不自动换算单位。千分位、正负号及常见区间共享数值词法；数值锚点不得截断数字、区间或附着单位。表格/视觉转录/CSV/TSV 的数值词法、符号和局部限定词只能在当前单元格内匹配；复合单位可由已定位的真实表头或关联引文支持，不得跨列拼接数值。程序枚举表格、视觉转录、CSV/TSV 的独立裸数值单元格与受支持的带单位数值；不保证识别任意自然语言数量表达。限定词须与该数值的局部原文一致，不能借用邻近其他数值的限定词。阿拉伯数字及受支持精确分数不能以定性锚点绕过校验；不支持的数量表达由宿主如实记录和核验。数值必须为合法数字、范围或受支持的分数，正负号、单位、限定词及字符偏移必须与引文匹配；未支持的量化表达不得伪造为确定数值。未知 `reference_period` 明示 unknown。`context_for` 指向该文档中实际保留的非背景证据 ID。跨块证据可用 relation_anchors；每个锚点保留真实连续引文及位置。网页证据额外 `web_source` 精确复制解析元数据中的 url/title/publisher/publication_date/capture_kind。

```json
{
  "topic_hash":"sha256:...",
  "parse_checksum":"sha256:...",
  "retrieval_version":"retrieve-6",
  "review_method":"same_context",
  "review_provenance":{"origin":"本次实际复查方法"},
  "evidence":[{
    "id":"E...","source":"sources/report.txt","source_hash":"sha256:...","chunk_id":"CH...","location":"line 1",
    "quote":"石油GDP增长7%。","quote_start":0,"summary":"石油GDP增长7%","topics":["油气GDP"],
    "geography":"UAE","reference_period":"2026","indicator":"石油GDP增速","value":"7","unit":"%","value_literal":"7%","value_start":7,
    "basis":null,"qualifier":null,"original_institution":null,"publication_date":null,"report_label":"报告",
    "relevance":"direct","relevance_reason":"直接描述石油经济产出","relation_anchors":[],"status":"unverified",
    "information_type":"事实数据","information_subtype":"变化数据","taxonomy_version":"taxonomy-1","classification_reason":"资料作为实际增长率报告","attribute_tags":[]
  }],
  "reviews":[{
    "chunk_id":"CH...",
    "first_pass":{"decision":"exclude","candidates":[],"reason":"首轮实际排除理由"},
    "second_pass":{"decision":"include","candidates":["E..."],"reason":"第二轮识别石油GDP"},
    "final_ids":["E..."],"resolution":"复查确认符合主题，补入证据",
    "numeric_dispositions":[],"relevance_candidates":[],"unresolved":[]
  }]
}
```

`first_pass/second_pass` 分别记录真实候选与理由。未保留候选必须在同一块的 `rejected_candidates` 中逐项登记 `id,summary,quote,quote_start,decision,reason`，ID 对应两轮候选的并集减去最终集合；`decision` 为 exclude 或 replace，replace 另有非空 `replacement_ids` 指向本块最终证据。最终证据必须至少出现在一轮候选中。裁决仍写入 `resolution`；不是从最终记录反推两个相同账本。每块必有一条 reviews；即使排除或无证据也需实际判断。`decision=include` 必须有候选，`exclude` 候选为空。任一轮集合与最终集合不同或两轮不同必须有裁决。未完成块不得伪造；未裁决事项写入 unresolved，阻止提交。

`numeric_dispositions` 对程序 `numbers` 返回无 evidence_ids 的每个候选记录 `start,end,token,decision,reason`；decision 为 out_of_scope、metadata、context_only。相关则补证据并重新枚举。`relevance_candidates` 保存被排除的争议候选：`quote,summary,decision:"exclude",reason`；未解决的候选放 unresolved。允许为空，不需要另建账本。

正式对象执行字段白名单校验：bundle、证据、复查、两轮判断、排除候选、数值处置、关联锚点、解析记录及图表记录均禁止未定义字段。`review_provenance.scope` 可选，用于实际复查范围说明；其余字段按本节定义。`resolution`、`rejected_candidates` 可在无分歧时省略。所有复查方式必须提供非空 `review_provenance.origin` 说明本次实际复查方法及来源；`independent_context` 另须提供不同的 `review_provenance.first_context` 与 `second_context`。标识去除首尾空白后必须不同。这些标识由宿主提供，脚本无法证明独立性；未确实运行不得填写。仅接受 same_context 与 independent_context 两种真实复查方式。仅接受 taxonomy-1。分类字段缺失、错误或不符合当前规范均为校验失败；无效缓存统一隔离并重新提取。一级和二级均必须符合 taxonomy.md；分类无法解决则阻塞。

## 网页获取

`ingest.py web URL --project PROJECT [--refresh] [--html FILE | --host-capture FILE]`。宿主快照 schema `research-web/v1`：`url,title,publisher,publication_date,language,canonical_hint,capture_kind,status,issues,assets,units`；units 为 `{kind,text}`（heading,paragraph,table_caption,table_row,footnote,visual_text）。`capture_kind` 为 html、host_rendered、article_excerpt、search_preview、failed；html/host_rendered 的 parsed 要求完整正文已核查。article_excerpt 仅表示已核对的网页可见正文段落，不代表全页覆盖。该类型仅用于允许摘录的联网检索，保留原始 HTML、URL 和摘录标识。每个网页资产记录 `kind,url,alt` 等原始信息；仅当宿主实际核验后可标 `status:no_research_text` 和 `review_note`，或 `status:transcribed`、`review_note` 和指向 `visual_text` 的零基 `unit_index`。未经处置的资产强制标 partial。缺任何文字块标 failed；只有标题而无正文标 partial；复杂结构、嵌套表格的阅读顺序不确定或部分预览标 partial 或 failed；表格行尽量保留。元数据字段（title、publisher、publication_date、language、canonical_hint）只能为非空字符串或 null，导入与解析共用校验及状态判定；所有合法 JSON 网页快照均保留来源元数据，不依赖 `.web.json` 文件名。HTTP读取不支持 JS；宿主获取能力、版权和权限优先。不得保存不允许复制的完整网页；此时以许可片段入库，标部分资料。HTTP公共地址检查只是基础防护，需要宿主网络隔离防止 DNS 重绑定；不跟随文章中的链接。默认使用已有快照而非当前网页；刷新失败记录本次实际失败或不完整的快照，检索阻塞；不得使用此前快照替代。快照与登记表通过带校验和的 pending.json 事务协调；I/O 中断时 plan/finish 阻塞，重试导入器按原事务恢复后再获取。原始 HTML 归档复用前核验哈希。计划冻结 web_captures（来源、内容哈希、URL、状态、抓取时间、原始归档哈希），不把抓取时间混入语义内容身份。

## 验收与下游

未发布计划位于 `output/.retrieve-RUN/plan.json`。`finish` 将冻结计划、证据、HTML、附件及审计先写入同文件系统暂存目录，整体重命名到 `output/RUN/`；中途失败不发布，保留原工作计划。`audit.json` 中 `files` 绑定除审计自身外全部正式文件的 SHA-256，顶层 `checksum` 是其余字段的规范化 JSON 哈希。`verify` 只读检查当前契约、完整文件集及哈希，不重新读取原件。`finish` 默认在检索阻塞时返回诊断（退出码2），不写入 audit.json、evidence.jsonl、report.html，尚未完成的 scan 可继续提交。仅明确授权部分交付且没有独立复查要求时使用 `finish --allow-partial`，写入阻塞的正式部分成果；发布后不能再提交或覆盖。报告渲染阶段同样先验收再发布，结构失败时默认只返回诊断，临时附件自动清理；仅非严格任务且明确授权才发布阻塞报告。`audit.json` 包含解析、两轮覆盖、数值候选、分类、证据定位、缓存操作及报告状态。`passed` 表示结构及宿主申报的独立复查要求通过，不保证真实语义召回；`provisional` 表示同上下文；`blocked` 表示存在未解决问题，报告只作部分成果。正式研究报告须由下游 Verify 独立核查客观真实性。`evidence.jsonl` 是后续 Skill 的唯一导出数据契约，`audit.json` 提供覆盖和主题范围；保留原始位置与状态。`report_status` 仅代表实际 HTML 结构及附件校验，独立于 `retrieval_status`；结构正确的部分报告仍可报告 passed，但总体检索依旧 blocked，HTML 明示部分结果。报告通过不能提升检索质量。

HTML 为精简阅读视图：题为“主题”检索解析报告，正文仅有全部信息点和标签、原文核验两节。仅展示命中原文及必要标题，完整解析记录与审计留在资料库及 audit.json；原件可下载（仅授权且可合法保存的原件）；总附件超过16 MiB时使用相邻相对路径附件，原件流式复制，附件与冻结的原件哈希比较，不再次读取原件计算相同哈希；图表只读取命中原图。表格按完整证据字段搜索，保留六类筛选、“查看原文”和每段返回索引链接，不提供全文切换或技术验收附录。重叠高亮保留准确的证据 ID 与角色配对。HTML 的 appendix_chunks 和 appendix_return_links 统计实际展示单元，chunks 统计全部解析块。
