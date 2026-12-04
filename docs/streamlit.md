# 金轩写作

金轩写作是 Streamlit 个人研究工作台。上传 DOCX、PDF、HTML、TXT、XLSX 或 CSV 后，后台先提取上传资料本身的书目信息。确认资料信息并提交研究主题后，检索完成即显示原子信息清单，并提供检索报告、证据清单和审计记录下载。需要综合时，可在「信息综合」设置综合任务并审阅综合稿。

## Windows 双击启动

在 Windows x64 下完整解压项目，再双击根目录的 `Start-Jinxuan.bat`。应用就绪后会自动用 Windows 默认浏览器打开，只监听本机 `127.0.0.1`。本地启动免登录，按启动窗口里的 Ctrl+C 可停止应用。

项目内置 Python、所有应用依赖和 Codex CLI，首次启动也可以离线。移动项目时请将 `runtime` 目录与其余项目文件一起移动。

在「新建项目」页选择 AI 服务。项目会记住初始化时选择的服务。AI 提取、检索和综合都需要联网。

- **OpenAI · ChatGPT 订阅**可在本地版使用。选择此服务并点击「打开 ChatGPT 登录」。在浏览器完成登录后，点击「检查 ChatGPT 登录」。已有的本机 ChatGPT 登录可直接使用，多个项目共享本机当前登录的账号和 Codex 额度。 [Codex 登录文档](https://learn.chatgpt.com/docs/auth)
- **DeepSeek API**可在本地版和云端版使用。初始化时填写 API Key，之后同一项目的资料补充、检索和综合会自动复用。密钥单独加密保存。Windows 本地版由当前 Windows 用户保护，云端由部署配置中的 OIDC Cookie 密钥保护。旧项目会迁移当前会话里已有的 Key。原会话已结束且未加密保存过 Key 时，需要重新连接一次。

在项目初始化页的「AI 相关设置」中选择服务、模型和推理强度，并完成登录或填写 API Key。OpenAI 默认使用 `gpt-6-luna` 和 `max`，DeepSeek 默认使用 `deepseek-flash` 并关闭思考。初始化时保存的设置会用于该项目的 AI 调用。OpenAI 模型是否可用取决于当前账号和工作区。 [Codex 模型](https://learn.chatgpt.com/docs/models?surface=cli) [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

使用 ChatGPT 订阅解析资料时，应用会自动识别 DOCX 内嵌图片。已完成书目解析的旧项目在打开「信息核对」时会自动补做尚未运行的图片识别。识别出的表格会显示为可编辑网格，可逐格修改数值，并通过「编辑表头」修改列名。图注和其他说明可在文字栏修改。对照原图核对后，点击「保存图片核对结果」。

在「项目资料」卡片点击「添加资料」，选中文件后会自动上传并开始处理。当前批次处理完成后可以继续添加。

在「资料搜索」的研究主题下方勾选「AI 联网搜索」，可让 AI 根据主题和现有资料判断信息缺口。取得可核对的网页正文后，系统会随同上传资料一起提取和校验证据，将网页加入项目资料并附上原文链接。只取得可核对的段落时，结果标记为「网页正文摘录」。每次最多新增三份网页。关闭联网搜索后，系统会继续使用已经加入项目的网页。DeepSeek 使用项目已有的 API Key 调用搜索接口，并按成功请求计费。 [DeepSeek 搜索接口和计费](https://api-docs.deepseek.com/guides/search/index.html#billing)

检索同一份资料时，后台默认同时处理最多 3 批，并显示各批的阶段和已校验批数。每批依次完成两轮提取、对照裁决和校验。续跑时复用已保存的批次和提取轮次。启动应用前可将环境变量 `RESEARCH_RETRIEVAL_WORKERS` 设为 `1`、`2` 或 `3`，按服务并发额度调整。

后台任务结束后，可在工作区底部点击「返回项目设置」。确认后会删除当前项目的资料、核对记录、交付成果和已保存的项目 AI 连接，然后打开空白的「新建项目」初始化页。

## Streamlit 云端部署

云端以 `streamlit_app.py` 为入口，只提供 DeepSeek API。Streamlit Community Cloud 会读取根目录的 `requirements.txt`。在云端的 Secrets 设置中配置 OIDC，保持 `RESEARCH_LOCAL_DEV` 未设置。如需跨重启保留资料和成果，将 `RESEARCH_DATA_DIR` 指向部署环境提供的持久化磁盘，默认路径是仓库根目录下的 `.research-data/`。 [Streamlit 依赖配置](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies)

在 `.streamlit/secrets.toml` 配置 Streamlit OIDC 登录。将回调 URL 同时登记到身份提供商，使用项目自己的随机 Cookie 密钥。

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
