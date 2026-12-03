# v0.1.5 修正及验收记录

基线：v0.1.4 完整包。本次发布 Master 0.1.5 / Retrieve 0.9.1 / Synthesize 0.5.1；现行契约 retrieve-6、web-4、synthesis-8，分类 taxonomy-1 不变。原包和原始 Word 均未改动，不提供旧契约迁移或兼容分支。

## 22 项逐项核验

专项用例位于 `tests/test_final_review.py`，其他证据为实际代码检查、回归测试与指令走查。编号与上一轮审计一致。

| 编号 | 修正 | 验收依据 |
|---|---|---|
| P0-01 | 正文每个主张段须以引用簇结束；禁止尾随无引用内容 | `test_P0_01_uncited_tail_all_block_types` |
| P0-02 | 摘要后台引用采用同一主张边界校验，发布版仍隐藏引用 | `test_P0_02_uncited_abstract` |
| P0-03 | 区分综合质量升级、上游质量不足及损坏，Master 对可升级成果新建 Run | `test_P0_03_quality_upgrade_end_to_end`、`test_P0_03_upstream_quality_or_corruption_blocks`、T25 |
| P0-04 | 网页字段类型使用共享校验，非法元数据不生成成功快照 | `test_P0_04_invalid_web_metadata_all_fields` |
| P0-05 | CSV、TSV、表格数值词法限定当前单元格；统计口径可由已定位关联引文支持 | `test_P0_05_csv_tsv_lexical_cell_boundaries` |
| P1-01 | 拒绝未支持的下划线强调和参考式链接等语法 | `test_P1_01_unsupported_inline_markup` |
| P1-02 | 书目身份包含作者及其他作品元数据；同名同年不同作者不误合并，重复 URL 仍拒绝 | `test_P1_02_distinct_homonymous_works` |
| P1-03 | 冻结凭据绑定 Run、证据身份和覆盖；续跑跳过已验收项，相同提交幂等 | `test_P1_03_resume_receipts_skip_validation`、T26 |
| P1-04 | 导入、解析与缓存复用共享网页元数据规则、完整性判定 | `test_P1_04_web_shared_status`、P0-04 |
| P1-05 | 引用组与原子单元精确映射，按段落行、列表项、表格单元边界验收；分隔符与实际渲染一致 | `test_P1_05_citation_grammar_and_render_boundaries` |
| P1-06 | 禁止裸证据 ID 进入摘要及标题 | `test_P1_06_bare_internal_id` |
| P2-01 | 删除 `paths`、`record` 单行转发，直接调用 `run_paths`、`load_record` | 静态核对 synthesize.py、原回归 |
| P2-02 | important 集合只构造一次 | 静态核对 synthesize.py |
| P2-03 | 将 `structural_headings` 并入唯一调用处 `appendix_layout` | 静态核对 report.py、报告回归 |
| P2-04 | 删除视觉转录位置无作用的 `/chars` 处理 | 静态核对 report.py、Word 工程回归 |
| P2-05 | HTML 与宿主快照完成采集后统一判定 issues/status | 静态核对 ingest.py、P1-04 |
| P2-06 | 发布读取一次 plan/evidence/audit，哈希与解析采用同一字节 | `test_P2_06_single_read_publication_bytes` |
| P2-07 | 删除整段引用集合重复判断，保留精确逐组验证 | 静态核对 synthesize.py、P1-05 |
| P2-08 | 综合冻结请求使用共享 `save_record` | 静态核对、请求恢复回归 |
| P2-09 | Master 仅跨阶段决策，专业 Skill 保留独立运行必要边界，三份指令精简 | 逐份指令走查及 T01–T26 |
| P2-10 | 详细专业规则集中于 reference，Skill 保留操作路径 | 指令与契约对照走查 |
| 旧标识 | User-Agent 直接使用当前 VERSION | 静态核对 ingest.py |

## 最终测试结果

164/164 通过（93 专业回归、23 集成、33 上轮专项、15 本轮专项），耗时 46.993 秒；失败 0。完整 unittest 日志 `tests/results/all-tests.txt`。22 项逐项修正均通过上述对应动态测试或静态核验。

## 二次审计追加修正

- 拒绝跨行、跨表格单元格的引用与强调标记不匹配，拒绝重复引用 ID 和无分隔并列引用。纳入 P1-05 的多反例测试。
- 验收凭据绑定 Run，并核验缓存记录身份；拒绝移植凭据或提交后修改记录。专项 `test_second_review_receipt_wrong_run_or_mutated_record`。
- 文件入口拒绝 FIFO 等非普通文件，避免读取阻塞。专项 `test_second_review_nonregular_input_fails_before_open`。
- 网页仅有标题、没有实质正文时不标记完整；P1-04 覆盖。统一书目身份指令及实际校验。
- 回归夹具调整：候选稿仅调整分号至逗号以符合引用语法；历史标注更新现行契约版本；同步更改旧测试中的接口名、错误顺序及同名作品条件。合法的跨单元格统计口径保留，拒绝的是跨单元格数字词法，不是有依据的关系锚点。

## 架构与工作流

- 保留三模块、六运行时 Python 文件、三空模块，无新增运行时依赖、总控状态机、兼容或迁移机制。
- Retrieve：plan → 缺凭据 scan → 双轮复查 → submit → finish；同请求恢复，不重复语义工作。Synthesize：验收 → reuse 或 prepare → 单元/逻辑/正文 → 复查 → finish；质量升级走新综合 Run，不改写原成果。
- Python 运行时 2483 → 2549 行，净增 66 行；新增量用于主张语法、边界检查、续跑与文件保护。三份 SKILL.md 从 12389 → 9406 UTF-8 字节，减少 24.1%。六文件 AST 编译通过；未用导入及重复顶层函数检查均为零。旧版本拒绝用例仍属必要负向测试，不是兼容逻辑。

## 工程样例

原 Word 字节一致；从零解析生成 77 块，136 条测试证据、136 单元、23 正文块、148 正文引用簇。两阶段均 provisional，结构验收通过，source_truth 为 unverified。只读 verify/reuse 实测通过，见 tests/results/sample-*.json。使用原有模拟转录、语义标注和候选稿，不是新研究或独立复查。

## 验收边界

规范化句段、分号和表格语法是确定性验收选择，逗号并列主张、实质证据支持、遗漏、作者别名、复查是否真正独立仍需要宿主语义审查。未执行真实 Agent Skills 宿主路由、真实独立语义复查、新视觉核对、实时网页刷新或浏览器视觉测试。26 项 Master 路由为指令走查及相关程序契约测试，不计为实际宿主测试。有限回归及静态检查不能证明所有输入、所有环境下绝对无缺陷。
