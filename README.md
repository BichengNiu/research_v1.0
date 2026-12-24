# Jinxuan Research Skills — v0.1.6（开发候选）

Windows x64 下双击项目根目录的 `Start-Jinxuan.bat` 启动金轩写作。项目已内置 Python、应用依赖和 Codex CLI，可以离线启动。使用 Claude 订阅需另行安装 Claude Code CLI。AI 连接方式见 [金轩写作启动指南](docs/streamlit.md)。

Master 0.1.6 / Retrieve 0.9.1 / Synthesize 0.5.2。Analyze 0.1.0 为情报分析开发候选，Write、Verify 尚未实现。Retrieve 支持原始 HTML 和 XLSX 资料，Synthesize 直接使用同包 Retrieve 的基础契约和正式发布验收入口。

## 使用

四个 Skill 目录保持相邻部署，交给支持 Agent Skills 的宿主。单写入者、共享 Run ID；Retrieve 扫描整个授权 `sources/`。子集使用独立项目。按 Master 确认范围、任务和质量；专业模块详细指令见各自 SKILL.md 及 references。独立复查须有实际宿主能力，不因部分交付授权降低要求。明确授权的证据纠错以新 Run 的 `plan --correct KEY` 进入现有主路径；原正式成果不变。

## 全量信息提取与跨主题复用

资料核对完成后，在 Streamlit 点击「开始提取」。每份文档逐块拆解为可定位原文的事实、数据、观点、假设和分析。发起综合或情报分析时填写研究问题，在已选定的资料库上逐项查找相关信息。同一资料库支持多项研究，共享信息点 ID。新增资料仅提取新文档和变化的版本。只接受当前契约；原始资料保持只读。

研究选证 Run 交给 Synthesize 或 Analyze。 [原子信息与选证契约](skills/research-retrieve/references/atoms.md)

## 数据契约

Retrieve 使用 retrieve-8、taxonomy-1 和 atom-1。计划冻结已验收缓存及网页抓取凭据，提交时验收，发布时核对冻结身份，并支持断点续跑。Synthesize（synthesis-10）和 Analyze（analysis-2）从同包 Retrieve 的 selection-2 选证 Run 读取证据。选证质量为 provisional。

## 目录

- `skills/`：四个现行开发模块。
- `project/`：原始 Word 和综合任务示例。
- `tests/fixtures/`：工程测试模拟标注、视觉转录、候选稿；不是正式研究输入。
- [验收规范](docs/acceptance.md)：当前测试及发布质量门禁。

## 情报分析

详见 [Analyze Skill](skills/research-analyze/SKILL.md) 与 [数据契约](skills/research-analyze/references/contract.md)。支持基于已选定的相关信息发现方向、研究对话确认、结构化方法研判及正式成果验收。应用支持显式授权的公开 HTTPS 网页获取、Retrieve 正式导入及重新检索；本地 Codex 宿主提供隔离的公开搜索入口，须实际观察搜索工具事件。DeepSeek 无通用搜索能力，可输入已知公开 URL 或上传授权原件。来源事实仍未独立核查。

## 验证

Windows 发行包可直接用内置 Python 运行相关测试。

```powershell
.\runtime\python\python.exe -s -B -X utf8 tests/run_related.py research_app/stages/synthesis/collaboration.py
```

从源码验证或检查发行文件时，可使用以下命令。

```sh
python -m pip install -r requirements-app.txt
python tests/run_related.py research_app/stages/synthesis/collaboration.py
sha256sum -c SHA256SUMS.txt
sha256sum -c runtime/SHA256SUMS.txt
```

在 Windows PowerShell 中运行测试时，先为 Python 和测试启动的子进程启用 UTF-8。

```powershell
$env:PYTHONUTF8 = '1'
python tests/run_related.py research_app/stages/synthesis/collaboration.py
```

现行 Word 工程回归通过 `tests/test_master_integration.py` 在临时项目中重建原子目录和相关信息选取。测试从原件和模拟标注现场构建，不使用历史发布结果。

原始 Word 冷启动生成 83 个解析块（73 个正文块，另含 `tests/fixtures/word-visuals.json` 中 4 张图片转录拆出的 10 块；跳过图片时为 73 块）、测试夹具 136 条证据，综合按逐主张映射组织。两阶段均 provisional、来源 unverified。该工程回归不等于新研究成果；真实宿主调度、独立上下文、新视觉复查和外部事实核查不属于本轮程序测试覆盖。不存在可以证明任意输入绝对无缺陷的有限测试。
