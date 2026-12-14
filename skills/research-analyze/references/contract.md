# analysis-2 数据契约

现行同包 Retrieve 0.9.1 / retrieve-8 / taxonomy-1，Synthesize 0.5.1 / synthesis-9。沿用 common.py、Retrieve 正式读入口及 Synthesize reuse；不解析 HTML，不复制证据。正式输入可为 Retrieve 选证 Run，或与之精确匹配的 Synthesize 正式成果。新的原子目录先按当前研究问题发布选证 Run。补充资料经授权后由 Retrieve 导入、增量提取和重新选证，新输入另建 Analyze Run。原冻结成果不变。不得把搜索预览或未经导入的网页作为正式证据。核验与同源关系是研究者明确提交的判断记录，不是新增原始证据，不自动提高整个成果的真实性等级。调用 `research_core.information.record_verification(project, run, evidence_id, status, supporting, contradicting, reason)`，支持/反驳为证据 ID 列表；调用 `research_core.information.record_origin(project, run, evidence_ids, origin_reference, reason)` 记录同源关系。两者的 `run` 为原子目录 Run。用 `research_core.selection.catalog(project, run)` 返回的第三项（按证据 ID 索引的证据映射）作为 `evidence`，调用 `research_core.information.verification_context(project, evidence)` 查看适用记录。Streamlit 情报分析入口的「信息核验与同源记录」使用项目写锁及当前目录版本，用户确认后才追加。已知同源记录不能作为独立核验的唯一依据；发现同源后此前失去独立佐证的核验不再应用，但历史记录不删除。调用 `record_origin` 时将 `origin_reference` 设为 `None`，明确撤回所选旧关联；撤回后不会自动恢复已失效的核验，须重新确认。分节综合仅接收该节证据范围内适用的核验记录；全局复查使用完整冻结记录。不同来源不自动证明独立，研究者须说明依据。新综合/分析运行冻结当前适用记录；不使用不在当前证据范围内或内容版本已变化的核验结论，不将同源转载视为独立佐证。

从 `research_core` 导入 `analyze`。`project` 为项目根目录，`run` 为分析 Run ID，`retrieve_run` 为正式 Retrieve 选证 Run ID。`synthesis_run` 传对应的 Synthesize Run ID，无综合成果时传 `None`。

- `analyze.prepare(project, retrieve_run, synthesis_run, run, task)` 冻结上游身份与任务，建立初始研究状态。`task` 为仅含 `objective`、`language`、`scope_confirmation`（真实授权范围确认）的字典，三个值均为非空字符串。严禁修改 request.json。
- `analyze.write_research(project, run, state, expected_revision)` 保存真实对话。`state` 为研究状态字典，`expected_revision` 为已保存的修订号，新状态的 `revision` 须为 `expected_revision + 1` 且 `confirmed` 为 `False`。
- `analyze.confirm(project, run, expected_revision)` 在研究契约完整、无待答问题且用户明确确认后，确认当前修订并将修订号加一。不允许模型自行确认。
- `analyze.finish(project, run)` 读取工作目录中的 candidate.json，研究契约已确认且候选满足规则时原子发布。
- `analyze.verify(project, run)` 只读核对输入与发布成果，返回 `status` 和 `output`。
- `analyze.reuse(project, retrieve_run, synthesis_run, run, task, contract)` 先验收 `run` 的原发布，再核对增量上下文、核验与同源记录、任务、已确认研究契约、实质 Retrieve 输入身份、Synthesize 快照与上游质量。`contract` 为包含 `question`、`scope`、`purpose`、`criteria`、`constraints` 的字典，五个值均为非空字符串。匹配时返回原发布的验收结果，比较不匹配时返回 `status='not_applicable'` 和 `reason`。

工作目录 output/.analyze-A/：带 checksum 的 request.json；research.json（带 checksum，通过 write_research 原子保存，revision 从 0 增长）；candidate.json。宿主自行生成内容并使用 Python 接口提交。研究草案、对话记录、方法产物均非独立事实证据。

research 字段：revision（整数）、directions（对象列表，question/value/hypothesis/method/gap/limitation 为非空字符串，evidence_ids 可空但说明缺证）、recommendation（字符串，可在初始状态空）、decisions（question/answer 非空）、proposal（null 或含 question/scope/purpose/criteria/constraints 五个非空字符串）、next_question（null 或 {question,recommendation}）、confirmed（布尔，真实用户确认，proposal 完整且无下一问题）、gaps（字符串数组）。已确认内容不可编辑；新决策不应覆盖已确认历史。初始空状态可以续跑。宿主用 write_research(project,run,state,expected_revision) 保存新状态；明确确认调用 confirm(project,run,expected_revision)，不让模型写 confirmed。Python 不能验证宿主是否如实记录用户授权。

candidate 字段：
- methods: [{id:M001,family,name,rationale,artifact,limitations,evidence_ids}]，artifact 为实际分析产物：{format:text,text:非空字符串} 或 {format:table,columns:非空且不重复字符串数组,rows:至少一行与列数匹配的非空字符串数组}，limitations 可空数组。
- hypotheses: [{id:H001,statement,supporting_evidence,contradicting_evidence,assessment}]，可为空（非解释性问题）。
- judgments: [{id:J001,kind,statement,method_ids,hypothesis_ids,supporting_evidence,contradicting_evidence,assumptions,rationale,alternatives,confidence,confidence_basis,limitations,revision_triggers}]。kind 为 inference/judgment/prediction/unknown；confidence 为 high/moderate/low/unknown。经验性肯定判断须直接关联至少一条真实证据；unknown 允许无证据但须披露缺口；prediction 另必填 time_horizon 非空字符串、conditions 非空字符串列表并说明依据；其他类型禁止这两字段。方法引用非空。数组可为空处由语义审查解释。assumptions/alternatives/limitations 为非空字符串数组或空数组；revision_triggers 必须非空。引用集合不得在同一判断中既支持又反驳。
- dispositions: 键必须精确覆盖全部输入 EID，每项 {status:used/unused,reason:非空字符串}，used 必须与方法、假设、研判实际引用一致。unused 须说明排除理由，不能隐藏重要反证。
- gaps: [{question,missing,priority,supplement,status}]；priority high/medium/low，status open/resolved/unavailable。重要未补足缺口需明确影响。
- review: {method,origin,findings,corrections,unresolved}；method same_context/independent_context；独立另填 first_context/second_context，两个实际隔离上下文身份不重复。findings 非空，corrections 可空；unresolved 非空时禁止发布（已披露的研究局限不属于未解决的审查错误）。
- limitations: 字符串列表。不得制造来源、假设、审查或置信度。

正式文件仅 analysis.json（冻结 request、research、candidate、audit、checksum）、analysis.md、analysis.html（由结构化对象同源渲染，核心摘要、可跳转的研判-方法逻辑架构图、研究契约、方法产物、假设、研判、缺口及来源索引）。所有 HTML 文本转义。只读 verify 检查正式文件集合、校验和、实际哈希、上游冻结身份及候选结构。程序验证只说明结构与引用完整，不证明语义有效或来源真实。状态取上游与本阶段较保守者：blocked / provisional / passed；现行研究选证状态为 provisional；独立复查只反映本阶段实际方法，不提升上游质量。阻塞的输入不发布分析。程序不把风险披露当作事实已验证。

增量评估是与历史资料库比较的辅助意见，不构成事实核验或新的原始证据。分析使用冻结的增量上下文，识别新增、变化、修正、分歧和重复报道；不得把不同媒体转载同一原始统计作为独立证据，也不得根据待判断记录推定全新信息。只引用实际纳入的原始证据。
