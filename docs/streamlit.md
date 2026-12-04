# 金轩写作

金轩写作是 Streamlit 个人研究工作台。上传 DOCX、PDF、HTML、TXT、XLSX 或 CSV 后，后台先提取上传资料本身的书目信息。确认资料信息并提交研究主题后，检索完成即显示原子信息清单，并提供检索报告、证据清单和审计记录下载。需要综合时，可在「信息综合」设置综合任务并审阅综合稿。

## Windows 双击启动

在 Windows x64 下完整解压项目，再双击根目录的 `Start-Jinxuan.bat`。应用就绪后会自动用 Windows 默认浏览器打开，只监听本机 `127.0.0.1`。本地启动免登录，按启动窗口里的 Ctrl+C 可停止应用。

项目内置 Python、所有应用依赖和 Codex CLI，首次启动也可以离线。移动项目时请将 `runtime` 目录与其余项目文件一起移动。

在「新建项目」页选择 AI 服务。项目会记住初始化时选择的服务。AI 提取、检索和综合都需要联网。

- **OpenAI · ChatGPT 订阅**可在本地版使用。选择此服务并点击「打开 ChatGPT 登录」。在浏览器完成登录后，点击「检查 ChatGPT 登录」。已有的本机 ChatGPT 登录可直接使用，多个项目共享本机当前登录的账号和 Codex 额度。 [Codex 登录文档](https://learn.chatgpt.com/docs/auth)
- **DeepSeek API**可在本地版和云端版使用。初始化时填写 API Key，之后同一项目的资料补充、检索和综合会自动复用。密钥单独加密保存。Windows 本地版由当前 Windows 用户保护，云端由部署配置中的 OIDC Cookie 密钥保护。旧项目会迁移当前会话里已有的 Key。原会话已结束且未加密保存过 Key 时，需要重新连接一次。

使用 ChatGPT 订阅解析资料时，应用会自动识别 DOCX 内嵌图片。已完成书目解析的旧项目在打开「信息核对」时会自动补做尚未运行的图片识别。识别出的表格会显示为可编辑网格，可逐格修改数值，并通过「编辑表头」修改列名。图注和其他说明可在文字栏修改。对照原图核对后，点击「保存图片核对结果」。

在「项目资料」卡片点击「添加资料」，选中文件后会自动上传并开始处理。当前批次处理完成后可以继续添加。

后台任务结束后，可在工作区底部点击「返回项目设置」。确认后会删除当前项目的资料、核对记录、交付成果和已保存的项目 AI 连接，然后打开空白的「新建项目」初始化页。

## Streamlit 云端部署

云端以 `streamlit_app.py` 为入口，只提供 DeepSeek API。Streamlit Community Cloud 会读取根目录的 `requirements.txt`。在云端的 Secrets 设置中配置 OIDC，保持 `RESEARCH_LOCAL_DEV` 未设置。如需跨重启保留资料和成果，将 `RESEARCH_DATA_DIR` 指向部署环境提供的持久化磁盘，默认路径是仓库根目录下的 `.research-data/`。 [Streamlit 依赖配置](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies)

在 Streamlit Community Cloud 的 Manage app → Settings → Secrets 中配置以下 TOML；本地云端模拟可使用 `.streamlit/secrets.toml`。未配置或配置不完整时，应用显示配置提示并阻止项目访问。将回调 URL 同时登记到身份提供商，使用项目自己的随机 Cookie 密钥。

```toml
[auth]
redirect_uri = "https://your-host.example/oauth2callback"
cookie_secret = "replace-with-a-long-random-secret"
client_id = "your-client-id"
client_secret = "your-client-secret"
server_metadata_url = "https://your-idp.example/.well-known/openid-configuration"
```

联网补齐书目默认启用，使用 Crossref、DataCite 和资料所载的 HTTPS 网址，查询时只发送用于匹配的书目信息。运行默认采用同上下文复查，书目确认和阶段验收不代表独立事实核查。独立复查及发现、写作、事实核查模块留待后续接入。扫描型 PDF、未核对的图表及没有缓存值的 XLSX 公式会提示解析不全。

## 验证

```powershell
.\runtime\python\python.exe -s -B -X utf8 -m unittest discover -s tests -p 'test_streamlit_workflow.py' -v
```

测试以模拟模型验证两个复核关口及真实 Skill 发布，并检查 HTML 和 XLSX 的解析。配置模型与 OIDC 后，部署验收使用自有授权资料另行跑一次完整流程。

## 情报分析（开发候选）

在已交付检索或综合成果的项目内打开情报分析页，确认冻结证据范围，填写问题，提交研究意见直至确认契约，再执行研判。结果提供 HTML、Markdown 和 JSON。私有证据模型调用不启用搜索。本地 Codex 的独立公开搜索入口只接收用户确认的公开搜索词；DeepSeek 可输入公开 HTTPS URL。正式网页获取固定公开 IP、无重定向、只接受完整 HTML；不完整时不改变资料范围。成功后交既有书目确认和 Retrieve 新检索路径。应用审查为 same_context，保留 provisional 状态。
