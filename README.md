# Jinxuan Research Skills — v0.1.5

Master 0.1.5 / Retrieve 0.9.1 / Synthesize 0.5.1。Discover、Write、Verify 保持空目录。三个现行模块、六个 Python 运行时文件，无新增运行时依赖、旧版接受、迁移或降级回退。Synthesize 直接使用同包 Retrieve 的基础契约和正式发布验收入口。

## 使用

三个 Skill 目录保持相邻部署，交给支持 Agent Skills 的宿主。单写入者、共享 Run ID；Retrieve 扫描整个授权 `sources/`。子集使用独立项目。按 Master 确认范围、任务和质量；专业模块详细指令见各自 SKILL.md 及 references。独立复查须有实际宿主能力，不因部分交付授权降低要求。明确授权的证据纠错以新 Run 的 `plan --correct KEY` 进入现有主路径；原正式成果不变。

## 数据契约

Retrieve：retrieve-6 / taxonomy-1；解析版本按后端区分。计划冻结已验收缓存及网页抓取凭据；submit 完整验收，finish 核验冻结身份后整体发布，未完成可续跑。网页快照与登记表通过待提交事务恢复，未完成事务阻止检索。`verify` 只读验收。Synthesize：synthesis-8，唯一支持同包 Retrieve；原子主张与引用簇精确映射，复用先核验原成果完整性再判断任务适用性。所有运行时接口仅接受现行契约。

## 目录

- `skills/`：三个现行模块、三个空目录。
- `project/`：未改动的原始 Word、主题合同、综合任务及空输出目录。旧版缓存和正式输出不进入现行运行环境（原 v0.1.4 压缩包未改动）。
- `tests/fixtures/`：工程测试模拟标注、视觉转录、候选稿；不是正式研究输入。
- `tests/results/word-regression/`：由冷启动测试重建的检索和综合交付格式样例，**仅工程测试用途**。没有实际新语义提取、独立视觉核对或事实核查。
- `tests/results/`：实测日志；`docs/acceptance.md`：22 项修正、二次复审及逐项验收记录。

## 验证

```sh
python -m pip install -r skills/research-retrieve/requirements.txt
python -m unittest discover -s tests -v
sha256sum -c SHA256SUMS.txt
```

工程样例只读验收（不要据此进行研究结论推断）：

```sh
python skills/research-retrieve/scripts/retrieve.py --project tests/results/word-regression verify --run retrieve-current
python skills/research-synthesize/scripts/synthesize.py reuse --project tests/results/word-regression --retrieve-run retrieve-current --run synthesis-current --task tests/fixtures/task.json
```

原始 Word 冷启动生成 77 个解析块、测试夹具 136 条证据，综合按逐主张映射组织。两阶段均 provisional、来源 unverified。该工程回归不等于新研究成果；真实宿主调度、独立上下文、新视觉复查和外部事实核查不属于本轮程序测试覆盖。不存在可以证明任意输入绝对无缺陷的有限测试。
