# 无主题原子信息契约 atom-1

逐块提取授权原件中的全部实质性主张。每条表达一个独立可引用的主张。保留主体、归属、范围、时期、条件、否定、来源的不确定性和数值口径。正文、表格、图注、脚注、已核验转录和方法说明均在提取范围内。目录、纯页眉或重复排版可记录为没有实质主张。数据点和来源对其作出的解释分别记录，使用原文锚点连接上下文。

## 模型提取字段

Atom: chunk_id, exact quote, summary (one independent claim in source language), subjects (nonempty array), indicator, information_type, information_subtype, classification_reason. Optional: geography, attribution, original_institution, publication_date, reference_period, event_time, basis, qualifier, attribute_tags. event_time is the exact source wording for the occurrence or effective date of an event, not the statistical reference period, report publication date or capture date; include a supporting relation anchor when outside the main quote. Omit it when unknown or not applicable. Compact model output with an unanchored optional date is left unspecified rather than fabricating a normalized date or blocking an otherwise faithful claim; the source quotation remains intact. For numeric claims supply string value/unit, reference_period (unknown if absent), and exact value_literal with the unit and sign if printed. Anchor each entire printed range and never invent computed values. For a verbal decrease of 0.2 percent, preserve value 0.2 and literal 0.2 percent, with decline in the claim; never insert an unprinted minus sign into the literal. For a named percent denominator use % and record basis. Use unknown unit where that source value has no stated unit. Preserve uncertainty, decline wording, and qualitative expressions such as 翻倍. When necessary include relation_anchors [{chunk_id,quote,quote_start}] for exact supporting context (unit, period, attribution); use exact header unit quotes. Supply quote_start/value_start only to disambiguate repeated text. Institution-only labels are attribution context. Omit unknown optional fields; do not invent facts.

程序核对引文、字符范围、字面数字、结构及完整性。自动枚举的数值是复查提示。模型需直接核对原文的主张覆盖、含义、口径、限定和归属，包括自动枚举未识别的数量表达。

## 宿主记录

正式证据的字段和精确偏移见 [数据契约](schema.md)。应用宿主填充 `id, source, source_hash, location, taxonomy_version, status`、网页来源、稳定的上传文件名 `report_label`、必要的字符偏移和缺失字段；外部宿主按契约自行提供。`status` 为 `unverified`；正式提交时程序填充项目内稳定的 `source_id`、`claim_id` 和 `origin_id`（未知为 null），不由模型生成。主体去重，未知地理和指标写 `unknown`，未说明的可空字段写 null。关联依据为空时记录空数组，不把原文未陈述的因果关系补入。书目标题从冻结书目记录读取。

提取对象无主题相关性字段。每个块记录首轮候选、对照原文直接复查后的结果及理由、保留的 ID，并对被替换或排除的候选逐条说明。在 `numeric_dispositions` 对未定位至信息点的数值逐条记录 `start,end,token,decision,reason`。无主题模式只允许 `metadata` 和 `context_only`。仍有实质主张无法裁决时记入 `unresolved`，随覆盖审计披露，不阻止提交。应用生成的逐块审查记录包含 review_receipt 哈希，覆盖审计绑定该哈希；选证 plan 的 review_receipts 绑定批次 ID 与处置结果。CLI 宿主自行声明真实复核方法，不伪造应用凭据。其余复查和数值格式见 [数据契约](schema.md)。

## 目录与下游独立选证

运行 `retrieve.py --project PROJECT plan --run R`。按计划提交，每个文档的 bundle 使用 `atom_version: "atom-1"`。原子缓存写入 `library/atoms/`。缓存键由文档解析身份、解析校验和、提取版本、分类版本及校验规则版本组成。相同资料供不同研究引用同一原子 ID。正式目录封存原文附件、信息点和覆盖审计。显式纠错通过新运行和 `--correct KEY` 执行。旧文档记录按校验和存入 `library/atom-revisions/`，发布审计以 `supersedes_record_checksum` 标记替代关系。证据 ID 不变；主张身份仅在语义内容不变或显式确认的同义修订中继承。CLI `submit --claim-links FILE` 仅用于授权纠错，FILE 为新证据 ID 到旧证据 ID 的一对一映射；须保持原文锚点和其他语义字段一致。不明确时创建新主张，不推测同源。

Retrieve 在全量目录发布后结束。综合或分析任务需要特定研究范围时，独立执行研究选证，逐项审查同项目冻结目录中的所有信息点。每个 ID 对应一个 `{role,reason}`，角色为 `direct`、`indirect`、`necessary_context` 或 `exclude`，理由应说明本次任务的范围判断及与研究问题的关系。保留相反证据、条件及必要解释。最终清单复制已验收信息点并附本次相关性，ID 保持一致。应用选证容量允许时整体处理，超限才分批并行；使用短编号，程序还原正式 ID。首轮逐条判断，第二轮直接检查每条信息的遗漏、误选和反证，仅返回发生变更的处置及完整已复查 ID；程序合并后执行全量验收。同一研究问题与选证策略（提示词、模型执行身份和容量参数）下，可复用已经验收且内容完全一致的旧信息作为首轮判断；新增、修订信息仍进行首轮判断，当前全集执行第二轮直接复查，避免新增证据导致旧处置失效。全集及策略一致时复用已验收全部处置与凭据，无须模型调用。旧选证不具备策略标识时不跨目录复用。选证为常规质量 `provisional`，不能把原文提取复查视为对本研究选证的独立复查。

`selection.py --project PROJECT --run S --catalog-run R --catalog-audit-hash HASH --question QUESTION --decisions FILE` 原子发布研究选证。FILE 为从原子 ID 映射到处置对象的 JSON；HASH 为目录 `audit.json` 文件字节的 SHA-256，形如 `sha256:…`。正式输出为 `plan.json`、`audit.json`、`evidence.jsonl` 与 `report.html`。用 Retrieve `verify --run S` 验证。综合与分析使用此选证运行。
