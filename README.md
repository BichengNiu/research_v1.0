# Jinxuan Research Skills — v0.1.6（开发候选）

Windows x64 下双击项目根目录的 `Start-Jinxuan.bat` 启动金轩写作。项目已内置 Python、应用依赖和 Codex CLI，可以离线启动。AI 连接方式见 [金轩写作启动指南](docs/streamlit.md)。

Master 0.1.6 / Retrieve 0.9.1 / Synthesize 0.5.1。Analyze 0.1.0 为情报分析开发候选，Write、Verify 尚未实现。Retrieve 支持原始 HTML 和 XLSX 资料，Synthesize 直接使用同包 Retrieve 的基础契约和正式发布验收入口。

## 使用

四个 Skill 目录保持相邻部署，交给支持 Agent Skills 的宿主。单写入者、共享 Run ID；Retrieve 扫描整个授权 `sources/`。子集使用独立项目。按 Master 确认范围、任务和质量；专业模块详细指令见各自 SKILL.md 及 references。独立复查须有实际宿主能力，不因部分交付授权降低要求。明确授权的证据纠错以新 Run 的 `plan --correct KEY` 进入现有主路径；原正式成果不变。

## 全量信息提取与跨主题复用

资料核对完成后，在 Streamlit 点击「开始提取」。每份文档逐块拆解为可定位原文的事实、数据、观点、假设和分析。发起综合或情报分析时填写研究问题，在已冻结的资料库上逐项选证。同一资料库支持多项研究，共享信息点 ID。新增资料仅提取新文档和变化的版本。历史主题报告可校验，也可从同一批原件补建全量资料库。

命令行提取使用 `retrieve.py --project PROJECT plan --run R --atoms`，按计划提交并发布。研究选证使用 `selection.py`，将选证 Run 交给 Synthesize 或 Analyze。 [原子信息与选证契约](skills/research-retrieve/references/atoms.md)

## 数据契约

Retrieve：retrieve-6 / taxonomy-1；解析版本按后端区分。计划冻结已验收缓存及网页抓取凭据；submit 完整验收，finish 核验冻结身份后整体发布，未完成可续跑。网页快照与登记表通过待提交事务恢复，未完成事务阻止检索。`verify` 只读验收。Synthesize：synthesis-8，唯一支持同包 Retrieve；原子主张与引用簇精确映射，复用先核验原成果完整性再判断任务适用性。Analyze：analysis-1；证据处置、研究确认、结构化方法产物、原子发布与复用。默认提取使用 atom-1，研究选证使用 selection-1，旧主题成果继续使用原契约验收。

## 目录

- `skills/`：四个现行开发模块。
- `project/`：未改动的原始 Word、主题合同、综合任务及空输出目录。旧版缓存和正式输出不进入现行运行环境（原 v0.1.4 压缩包未改动）。
- `tests/fixtures/`：工程测试模拟标注、视觉转录、候选稿；不是正式研究输入。
- `tests/results/word-regression/`：由冷启动测试重建的检索和综合交付格式样例，**仅工程测试用途**。没有实际新语义提取、独立视觉核对或事实核查。
- `tests/results/`：实测日志；`docs/acceptance.md`：22 项修正、二次复审及逐项验收记录。

## 情报分析

详见 [Analyze Skill](skills/research-analyze/SKILL.md) 与 [数据契约](skills/research-analyze/references/contract.md)。支持基于冻结证据发现方向、研究对话确认、结构化方法研判及正式成果验收。应用支持显式授权的公开 HTTPS 网页获取、Retrieve 正式导入及重新检索；本地 Codex 宿主提供隔离的公开搜索入口，须实际观察搜索工具事件。DeepSeek 无通用搜索能力，可输入已知公开 URL 或上传授权原件。来源事实仍未独立核查。

## 验证

Windows 发行包可直接用内置 Python 运行测试。

```powershell
.\runtime\python\python.exe -s -B -X utf8 -m unittest discover -s tests -v
```

从源码验证或检查发行文件时，可使用以下命令。

```sh
python -m pip install -r requirements-app.txt
python -m unittest discover -s tests -v
sha256sum -c SHA256SUMS.txt
sha256sum -c runtime/SHA256SUMS.txt
```

在 Windows PowerShell 中运行测试时，先为 Python 和测试启动的子进程启用 UTF-8。

```powershell
$env:PYTHONUTF8 = '1'
python -m unittest discover -s tests -v
```

工程样例只读验收（不要据此进行研究结论推断）：

```sh
python skills/research-retrieve/scripts/retrieve.py --project tests/results/word-regression verify --run retrieve-current
python skills/research-synthesize/scripts/synthesize.py reuse --project tests/results/word-regression --retrieve-run retrieve-current --run synthesis-current --task tests/fixtures/task.json
```

原始 Word 冷启动生成 77 个解析块、测试夹具 136 条证据，综合按逐主张映射组织。两阶段均 provisional、来源 unverified。该工程回归不等于新研究成果；真实宿主调度、独立上下文、新视觉复查和外部事实核查不属于本轮程序测试覆盖。不存在可以证明任意输入绝对无缺陷的有限测试。
