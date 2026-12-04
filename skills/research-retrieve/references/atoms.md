# 无主题原子信息契约 atom-1

逐块提取授权原件中的全部实质性主张。每条表达一个独立可引用的主张。保留主体、归属、范围、时期、条件、否定、来源的不确定性和数值口径。正文、表格、图注、脚注、已核验转录和方法说明均在提取范围内。目录、纯页眉或重复排版可记录为没有实质主张。数据点和来源对其作出的解释分别记录，使用原文锚点连接上下文。

## 模型提取字段

- `chunk_id, quote, quote_start, summary`。使用准确的连续原文和零基字符位置。摘要可独立理解，保留限定及归属。
- `subjects` 为非空、去重的主体和概念名称数组。可选 `attribution` 为原文明确的主张归属。地理 `geography`、指标或主张维度 `indicator` 为非空字符串，原文未说明时写 `unknown`。机构 `original_institution`、发布日期 `publication_date`、期间 `reference_period`、口径 `basis` 缺失时填 null，数值主张的未知期间写 `unknown`。有来源标题可填 `report_label`。
- `value, unit, qualifier` 必填，无对应内容时为 null。有数值时 `value` 和 `unit` 为字符串，`value_literal` 必须是引文内原样取值，`value_start` 为块内零基字符位置。保留正负号、区间、限定和原单位。表头、分母及必要脚注由原文锚点支持。
- `relation_anchors` 是补充的 `{chunk_id,quote,quote_start}` 数组，可引用可见的相邻块。无需补充时为空数组。不把原文未陈述的因果关系补入。
- `information_type, information_subtype, classification_reason, attribute_tags` 按六类规范。宿主填写 `id, source, source_hash, location, taxonomy_version, status` 及网页来源；`status` 为 `unverified`。

提取对象无主题相关性字段。每个块两轮分别记录候选和理由，裁决保留的 ID，并对被替换或排除的候选逐条说明。在 `numeric_dispositions` 对未定位至信息点的数值逐条记录 `start,end,token,decision,reason`。无主题模式只允许 `metadata` 和 `context_only`。仍有实质主张无法裁决时记入 `unresolved`。旧字段 `relevance_candidates` 始终为空。其余复查和数值格式见 [数据契约](schema.md)。

## 目录与研究选证

运行 `retrieve.py --project PROJECT plan --run R --atoms`。省略模式时默认 `--atoms`。按计划提交，每个文档的 bundle 使用 `atom_version: "atom-1"` 代替 `topic_hash`。版本化计划的 `topics` 为空，原子缓存写入 `library/atoms/`。缓存键由文档解析身份、解析校验和、提取版本、分类版本及校验规则版本组成。相同资料供不同研究引用同一原子 ID。正式目录封存原文附件、信息点和覆盖审计。显式纠错通过新运行和 `--correct KEY` 执行。旧文档记录按校验和存入 `library/atom-revisions/`，发布审计以 `supersedes_record_checksum` 标记替代关系。

研究选证逐项审查同项目冻结目录中的所有信息点。每个 ID 对应一个 `{role,reason}`，角色为 `direct`、`indirect`、`necessary_context` 或 `exclude`，理由应说明本次任务的范围判断及与研究问题的关系。保留相反证据、条件及必要解释。最终清单复制已验收信息点并附本次相关性，ID 保持一致。选证为常规质量 `provisional`，不能把原文提取复查视为对本研究选证的独立复查。

`selection.py --project PROJECT --run S --catalog-run R --catalog-audit-hash HASH --question QUESTION --decisions FILE` 原子发布研究选证。FILE 为从原子 ID 映射到处置对象的 JSON；HASH 为目录 `audit.json` 文件字节的 SHA-256，形如 `sha256:…`。正式输出为 `plan.json`、`audit.json`、`evidence.jsonl` 与 `report.html`。用 Retrieve `verify --run S` 验证。综合与分析使用此选证运行或已发布的旧主题运行。

旧主题报告继续支持原契约和 `plan --topic`。旧主题缓存的覆盖来自旧范围，迁移时由原件重新建立全量目录。
