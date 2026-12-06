"""金轩写作的 Streamlit 界面。"""
from base64 import b64encode
from contextlib import closing
import json
from datetime import datetime, timedelta, timezone
import html
import io
import os
import re
from secrets import token_urlsafe
import sys
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st
from filelock import Timeout

from research_app import chatgpt, host, transcription, library_admin, library_host, library_ingest, library_projects, library_sync, search, storage
from research_app.search import filter_information, institutions, publication_date
from research_app import workflow as app

route = st.session_state.get("route", "welcome" if chatgpt.local_mode() else "home")
in_project = bool(app.UUID.fullmatch(route.removeprefix("settings/")))
st.set_page_config(page_title="金轩写作", layout="wide",
                   initial_sidebar_state="collapsed" if in_project else "expanded")

BRAND_IMAGE = app.ROOT / "assets" / "jinxuan-brand.webp"
WELCOME_IMAGE = app.ROOT / "assets" / "welcome-ink.webp"

SIDEBAR_STYLE = """
<style>
[data-testid="stSidebar"] {
    background: #f1f5fa;
    border-right: 1px solid #dfe7ef;
}
[data-testid="stSidebarHeader"] { padding: .55rem .8rem .25rem; }
[data-testid="stSidebarUserContent"] { padding: .35rem 1rem 1.25rem; }
.jinxuan-brand {
    display: block;
    width: 14rem;
    max-width: 100%;
    height: auto;
    aspect-ratio: 2.65;
    object-fit: cover;
    object-position: center 52%;
    margin: 0 auto .65rem;
}
.jinxuan-brand-divider {
    height: 0;
    margin: 0;
    border: 0;
    border-top: 1px solid #d8e3ec;
}
.st-key-jinxuan-nav [data-testid="stVerticalBlock"] { gap: .4rem; }
.st-key-jinxuan-nav button {
    justify-content: flex-start;
    min-height: 2.45rem;
    padding: .35rem .7rem;
    border-radius: .5rem;
}
.st-key-jinxuan-nav button[kind="secondary"] {
    background: #e6f0f9;
    border-color: transparent;
    color: #1a5284;
    font-weight: 600;
}
.st-key-jinxuan-nav button[kind="secondary"]:hover { background: #dfeaf6; }
</style>
"""

WELCOME_STYLE = """
<style>
.st-key-welcome {
    max-width: 1120px;
    margin-inline: auto;
    padding: clamp(2rem, 3.3vw, 3.5rem) clamp(1.1rem, 5vw, 4rem) 1.2rem;
}
.st-key-welcome h1, .welcome-features h3 {
    color: #1a5284;
}
.st-key-welcome h1 {
    font-size: clamp(1.95rem, 4.7vw, 3.65rem);
    line-height: 1.22;
    letter-spacing: .055em;
    text-align: center;
    margin: .1em 0 .28em;
    padding: 0;
    text-wrap: balance;
}
.welcome-rule {
    display: flex;
    align-items: center;
    gap: .85rem;
    width: min(55%, 29rem);
    margin: 0 auto clamp(2rem, 4vw, 3.25rem);
}
.welcome-rule::before, .welcome-rule::after {
    content: "";
    flex: 1;
    height: 1px;
    background: linear-gradient(90deg, transparent, #3074b4);
}
.welcome-rule::after { transform: rotate(180deg); }
.welcome-rule span {
    display: grid;
    place-items: center;
    width: 1rem;
    height: 1rem;
    color: #1a5284;
    border: 1px solid currentColor;
}
.welcome-rule span::after {
    content: "";
    width: .45rem;
    height: .45rem;
    border: 1px solid currentColor;
}
.welcome-developers {
    margin: clamp(2.75rem, 5vw, 4.5rem) auto 0;
    text-align: center;
    color: #626b73;
    font-size: clamp(1rem, 1.65vw, 1.2rem);
    font-weight: 600;
    line-height: 1.55;
}
.welcome-feature-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1rem clamp(1.75rem, 5vw, 4rem);
}
.welcome-feature-grid h3 {
    font-size: clamp(1.12rem, 2.25vw, 1.42rem);
    width: fit-content;
    padding: 0 0 .4rem;
    margin: 0 0 .45rem;
    border-bottom: 2px solid #3074b4;
}
.welcome-feature-grid p { margin: 0; line-height: 1.65; font-size: .94rem; }
.welcome-art {
    display: block;
    width: min(100%, 32rem);
    height: auto;
    margin: .35rem auto 0;
    pointer-events: none;
}
@media (max-width: 740px) {
    .welcome-feature-grid { grid-template-columns: minmax(0, 1fr); gap: .95rem; }
    .st-key-welcome { padding-top: 2rem; }
    .st-key-welcome h1 { font-size: clamp(1.15rem, 6vw, 1.9rem); letter-spacing: .01em; }
    .welcome-rule { width: 72%; }
}
</style>
"""

LABELS = {"author": "作者 / 机构", "date": "发布日期", "title": "标题", "publisher": "发布方",
          "container": "期刊 / 容器", "doi": "DOI", "url": "原始网址", "volume": "卷",
          "issue": "期", "pages": "页码", "report_number": "报告编号", "version": "版本",
          "isbn": "ISBN", "editors": "编者"}
GENERAL_SOURCE_FIELDS = ("title", "author", "date", "publisher")
SOURCE_FORMS = {
    "book": ("图书", (*GENERAL_SOURCE_FIELDS, "version"), ("isbn", "doi", "url"),
             {"title": "书名", "date": "出版日期", "publisher": "出版社", "version": "版次"}),
    "journal_article": ("期刊", ("title", "author", "date", "container", "volume", "issue", "pages"),
                        ("doi", "url"), {"title": "文章标题", "container": "刊名"}),
    "report": ("报告", (*GENERAL_SOURCE_FIELDS, "report_number"), ("version", "doi", "url"),
               {"title": "报告标题", "publisher": "发布机构"}),
    "chapter": ("图书章节", ("title", "author", "date", "container", "editors", "pages", "publisher"),
                ("version", "isbn", "doi", "url"),
                {"title": "章节标题", "container": "书名", "publisher": "出版社", "version": "版次"}),
    "webpage": ("网页", (*GENERAL_SOURCE_FIELDS, "url"), (),
                {"title": "网页标题", "publisher": "网站名称"}),
    "other": ("其他", GENERAL_SOURCE_FIELDS, tuple(field for field in host.FIELDS if field not in GENERAL_SOURCE_FIELDS), {}),
}
PHASES = {
    "bibliography_queued": "AI 正在提取资料信息",
    "bibliography_review": "信息核对",
    "retrieve_queued": "正在提取并校验证据",
    "evidence_review": "原子信息已就绪",
    "synthesis_queued": "正在生成并校验综合稿",
    "draft_review": "待复核综合稿",
    "publish_queued": "正在生成交付文件",
    "published": "已交付",
    "analysis_explore_queued": "正在发现分析方向",
    "analysis_focus_queued": "正在收敛研究问题",
    "analysis_review": "待确认研究问题",
    "analysis_execute_queued": "正在分析及反向审查",
    "analysis_published": "情报分析已交付",
    "analysis_search_queued": "正在搜索公开资料",
    "analysis_web_queued": "正在获取并验收网页",
    "blocked": "运行受阻",
}
WAITING = {"bibliography_review", "draft_review", "analysis_review", "blocked"}
WORKBENCH_ACTIONS = {
    "bibliography_queued": "查看进度",
    "bibliography_review": "去核对",
    "retrieve_queued": "查看进度",
    "evidence_review": "查看原子信息",
    "synthesis_queued": "查看进度",
    "draft_review": "审阅稿件",
    "publish_queued": "查看进度",
    "published": "查看成果",
    "analysis_explore_queued": "查看进度",
    "analysis_focus_queued": "查看进度",
    "analysis_review": "继续研究对话",
    "analysis_execute_queued": "查看进度",
    "analysis_published": "查看研判",
    "analysis_search_queued": "查看进度",
    "analysis_web_queued": "查看进度",
    "blocked": "处理问题",
}
WORKBENCH_STYLE = """
<style>
.st-key-workbench h1 { font-size: clamp(1.75rem, 3vw, 2.125rem); }
.st-key-workbench [data-testid="stElementContainer"]:has(.workbench-project-copy) {
    flex: 1 1 16rem;
    min-width: 0;
}
.workbench-project-copy {
    display: grid;
    gap: .45rem;
    overflow-wrap: anywhere;
}
.workbench-project-copy h3 {
    margin: 0;
    padding: 0;
    font-size: 1.125rem;
    line-height: 1.35;
}
.workbench-project-status {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: .25rem .5rem;
    font-size: .875rem;
    line-height: 1.5;
}
.workbench-project-stage {
    padding: .1rem .45rem;
    border-radius: .35rem;
    background: #edf3f9;
    color: #214f75;
    font-weight: 600;
}
.workbench-project-copy .workbench-project-meta {
    margin: 0;
    color: #5c6874;
    font-size: .8125rem;
    line-height: 1.45;
}
.st-key-workbench [data-testid="stBaseButton-tertiary"] {
    color: #77525a;
    padding-inline: .5rem;
}
.st-key-workbench [data-testid="stBaseButton-tertiary"]:hover {
    color: #9c3346;
    background: #fcf0f2;
}
</style>
"""
METHODS = {"thematic": "按主题", "chronological": "按时间", "comparative": "比较",
           "viewpoint": "观点", "mechanism": "机制", "theoretical": "理论"}
AI_LABELS = {"deepseek": "DeepSeek API", "chatgpt": "OpenAI · ChatGPT 订阅"}
FEATURE_TABS = ("信息提取", "信息综合", "情报分析")


@st.cache_resource
def cached_background_worker(workflow_version):
    return app.BackgroundWorker()


def background_worker():
    return cached_background_worker(app.WORKER_VERSION)


def project_provider(state):
    provider = state["provider"]
    if provider not in app.AI_PROVIDERS or (provider == "chatgpt" and not chatgpt.local_mode()):
        raise ValueError("当前环境不支持项目保存的 AI 服务，不会自动切换。")
    return provider


def valid_key(key):
    return bool(key) and all(33 <= ord(char) <= 126 for char in key)


def anonymous_workspace():
    if "_workspace_token" not in st.session_state:
        st.session_state["_workspace_token"] = token_urlsafe(32)
    return st.session_state["_workspace_token"]


def credential_secret():
    if not chatgpt.local_mode():
        return config_value("RESEARCH_ACCESS_KEY") if shared_online() else anonymous_workspace()
    if sys.platform == "win32":
        return None
    secret = os.environ.get("RESEARCH_LOCAL_KEY", "").strip()
    if not secret:
        raise ValueError("非 Windows 本地开发须设置 RESEARCH_LOCAL_KEY 以保护项目密钥。")
    return secret


def credential(provider, folder):
    if provider == "deepseek":
        try:
            return app.read_project_key(folder, credential_secret()) or (config_value("RESEARCH_DEEPSEEK_API_KEY") if shared_online() else None)
        except (ValueError, OSError, Timeout):
            return None


def chatgpt_connection(location):
    st.caption("通过 Codex CLI 使用 ChatGPT 订阅。")
    with st.container(horizontal=True, gap="small"):
        login = st.button("打开 ChatGPT 登录", key=f"chatgpt-login-{location}")
        check = st.button("检查 ChatGPT 登录", key=f"chatgpt-check-{location}")
    if login:
        try:
            chatgpt.start_browser_login()
        except ValueError as exc:
            st.warning(str(exc))
        else:
            st.info("请在浏览器完成登录，再点击「检查 ChatGPT 登录」。")
    if check:
        try:
            chatgpt.check_login()
        except ValueError as exc:
            st.warning(str(exc))
        else:
            st.success("Codex 已使用 ChatGPT 登录。")


def owner_identity():
    return "local-dev" if chatgpt.local_mode() else "anonymous:" + anonymous_workspace()


def sidebar():
    with st.sidebar:
        brand = b64encode(BRAND_IMAGE.read_bytes()).decode("ascii")
        st.html(SIDEBAR_STYLE +
                f'<img class="jinxuan-brand" src="data:image/webp;base64,{brand}" alt="金轩写作">'
                '<hr class="jinxuan-brand-divider">')
        with st.container(key="jinxuan-nav"):
            st.button("工作台", key="nav-home", type="secondary",
                      icon=":material/dashboard:", width="stretch",
                      on_click=lambda: st.session_state.update(route="home"))
            st.button("新建项目", key="nav-new", type="primary", icon=":material/add:",
                      width="stretch", on_click=lambda: st.session_state.update(route="shared-projects" if shared_online() else "new"))
        if shared_enabled():
            for label, page in (("资料库", "shared-library"), ("信息检索", "shared-search"), ("资料入库", "shared-intake"), ("研究项目", "shared-projects")):
                st.button(label, key="nav-"+page, width="stretch",
                          on_click=st.session_state.update, kwargs={"route": page})
        if shared_online():
            st.caption("在线统一资料库 · GitHub LFS")
            if st.button("退出资料库"):
                st.session_state.clear()
                st.rerun()
        elif not chatgpt.local_mode():
            st.caption("在线统一资料库尚未配置；当前为旧版隔离会话。")


def transition(folder, state, phase, **changes):
    provider = project_provider(state)
    key = credential(provider, folder)
    if phase in app.AI_JOBS:
        if provider == "deepseek" and not key:
            project_key_dialog(folder)
            return
    if state.get("shared_library"):
        try:
            with st.spinner("正在执行研究任务并保存成果……"):
                library_projects.run_job(shared_root(), folder.name, state["revision"], phase, api_key=key, **changes)
        except (ValueError, OSError, Timeout) as exc:
            st.error(str(exc).replace(key or "\\0", "[密钥已隐藏]"))
            return
        sync_and_rerun()
        return
    try:
        app.mutate(folder, state["revision"], state["phase"], phase=phase, **changes)
    except (ValueError, Timeout) as exc:
        st.warning(str(exc) if isinstance(exc, ValueError) else "后台仍在处理，请稍后重试。")
    else:
        if phase in app.JOBS:
            background_worker().submit(folder, key, state["revision"] + 1)
        st.rerun()


def active_project(folder):
    state = app.read_project(folder)
    if state is None:
        st.session_state["route"] = "home"
        st.rerun()
    return state


RETRIEVAL_STEPS = {
    "pending": "等待提取", "blocked": "资料解析待处理", "load": "读取已解析原文",
    "first_pass": "首轮信息提取", "first_reused": "恢复本批已完成的首轮结果",
    "first_missing": "首轮补查遗漏的原文块", "second_pass": "原文复查及修正",
    "extract_timeout_split": "首轮提取超时，分段补跑", "review_timeout_split": "原文复查超时，分段补跑",
    "second_missing": "第二轮补查遗漏的原文块", "validate_batch": "校验引文、数值及出处",
    "submit": "验收本份资料证据", "reused": "已复用通过校验的证据", "done": "本次证据校验完成",
}


def retrieval_batch_status(progress):
    label = RETRIEVAL_STEPS.get(progress["stage"], "处理中")
    if progress.get("missing"):
        label += f" · {progress['missing']} 块待补查（第 {progress['attempt']} 次）"
    if progress.get("split_blocks"):
        label += f" · {progress['split_blocks']} 个原文块，正在处理第 {progress['split_part']} / 2 组"
    return label


def retrieval_batch_table(document, *, paused):
    verified = set(document["verified_batches"])
    failed = set(document["failed_batches"])
    settled = verified | failed
    active = {row["batch"]: row for row in document["active_batches"] if row["batch"] not in settled}
    queued = len(document["batch_ranges"]) - len(active) - len(settled)
    parts = []
    if active:
        parts.append(f"{len(active)} 批{'已暂停' if paused else '处理中'}")
    if queued:
        parts.append(f"{queued} 批{'待继续' if paused else '排队'}")
    if failed:
        parts.append(f"{len(failed)} 批需处理")
    st.caption(f"共 {document['blocks']} 个原文块 · " + " · ".join(
        [f"分 {document['batches']} 批处理", *parts]))
    completed, total = document["completed_batches"], document["batches"]
    st.progress(completed / total, text=f"已校验 {completed} / {total} 批")
    rows = []
    for row in document["batch_ranges"]:
        number = row["batch"]
        if number in failed:
            step = "提取未通过"
        elif number in active:
            step = retrieval_batch_status(active[number])
            if paused:
                step = "暂停于" + step
        elif number in verified:
            step = "已校验"
        else:
            step = "待继续" if paused else "等待处理"
        rows.append(f'<tr><th scope="row">第 {number} 批</th>'
                    f'<td>{row["block_start"]}–{row["block_end"]}</td><td>{html.escape(step)}</td></tr>')
    st.html('<div class="retrieval-batches"><table aria-label="提取批次">'
            '<thead><tr><th scope="col">批次</th><th scope="col">原文块</th>'
            '<th scope="col">当前步骤</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def retrieval_document_progress(name, document, *, paused):
    if "batch_ranges" in document:
        if document["stage"] == "done":
            st.caption(RETRIEVAL_STEPS["done"])
        if document["batches"]:
            retrieval_batch_table(document, paused=paused)
        return

    # Older in-progress snapshots only record the identities of active batches.
    if document["stage"] == "batches":
        completed, total = document["completed_batches"], document["batches"]
        st.progress(completed / total if total else 1.0, text=f"已校验 {completed} / {total} 批")
    for progress in document.get("active_batches", [document]):
        detail = [name]
        if "batch" in progress:
            detail.append(f"第 {progress['batch']} / {progress['batches']} 批")
            detail.append(f"原文块 {progress['block_start']}–{progress['block_end']} / {progress['blocks']}")
        detail.append(retrieval_batch_status(progress))
        st.text(" · ".join(detail))


def retrieval_progress(state):
    counts = state.get("progress") or {}
    stage = counts.get("stage")
    if stage == "web":
        st.caption("正在根据项目资料识别信息缺口、搜索和核对网页正文。")
        return
    if stage == "plan":
        st.caption("正在检查资料是否可读取，并查找可复用的检索结果。")
    elif stage == "finish":
        if state["phase"] == "blocked":
            st.caption("证据验收未完成。")
    elif stage == "increment":
        st.caption("正在比对新增信息的实质增量。" if state["phase"] != "blocked" else "增量评估尚未完成，继续处理时复用已验收提取结果。")
    if counts.get("total", 0) > 1:
        st.progress(counts["done"] / counts["total"],
                    text=f"已验收 {counts['done']} / {counts['total']} 份资料")
    names = {row["source"]: row["label"] for row in state["sources"]}
    st.html("""<style>
    .retrieval-batches { overflow-x: auto; }
    .retrieval-batches table { width: 100%; margin: 0; border-collapse: collapse; }
    .retrieval-batches th, .retrieval-batches td {
        padding: .48rem .7rem; text-align: left; border: 0;
        border-bottom: 1px solid rgba(128, 128, 128, .25);
    }
    .retrieval-batches thead { background: rgba(128, 128, 128, .08); }
    .retrieval-batches th:first-child, .retrieval-batches td:nth-child(2) { white-space: nowrap; }
    </style>""")
    multi = len(names) > 1
    for source, document in counts.get("documents", {}).items():
        name = names.get(source, source)
        paused = state["phase"] == "blocked"
        if multi and "batch_ranges" in document:
            with st.expander(name, expanded=document["stage"] == "batches"):
                retrieval_document_progress(name, document, paused=paused)
        else:
            if "batch_ranges" in document:
                st.text(name)
            retrieval_document_progress(name, document, paused=paused)
    if not counts.get("documents") and len(names) == 1:
        st.text(next(iter(names.values())))


@st.fragment(run_every=3)
def live_status(folder, key):
    state = active_project(folder)
    if state["phase"] not in app.JOBS:
        st.rerun()
    background_worker().submit(folder, key, state["revision"])
    finishing = state["phase"] == "retrieve_queued" and (state.get("progress") or {}).get("stage") in {"finish", "increment"}
    st.info("正在验收证据并生成报告" if finishing else PHASES[state["phase"]])
    if state["phase"] in {"bibliography_queued"}:
        done, total = len(state["books"]), len(state["sources"])
        if total:
            st.progress(done / total, text=f"已处理 {done} / {total} 份资料")
    elif state["phase"] == "retrieve_queued":
        retrieval_progress(state)


def upload_materials(key, label="上传资料"):
    upload_mode = st.radio("上传方式", ("文件", "文件夹"), horizontal=True, key=f"{key}-upload-mode")
    directory = upload_mode == "文件夹"
    return st.file_uploader(label, type=list(app.FORMATS), accept_multiple_files="directory" if directory else True,
                            key=f"{key}-folder" if directory else f"{key}-files",
                            help="支持 DOCX、PDF、HTML、TXT、XLSX、CSV。"
                                 "每份最多 20 MiB，每个项目最多 20 份、共 60 MiB。")


def new_project(owner, *, intake=False):
    st.header("资料入库" if intake else "新建项目")
    with st.container(border=True, key="new-project"):
        name = "资料入库" if intake else st.text_input("项目名称", max_chars=120)
        files = upload_materials("project")
        with st.container(key="new-project-ai", border=True):
            st.markdown("#### AI 相关设置")
            provider = "deepseek"
            if chatgpt.local_mode():
                provider = st.selectbox("项目 AI 服务", list(AI_LABELS), format_func=AI_LABELS.get,
                                        key="new-ai-provider")
            else:
                st.caption("项目 AI 服务 · DeepSeek API")
            if provider == "deepseek":
                st.warning("DeepSeek 无法识别资料中的图片。信息提取默认跳过图片；如需纳入图表数据，请在提取前手动转录并保存。")
            project_key = ""
            if provider == "chatgpt":
                chatgpt_connection("new")
            service = app.AI_PROVIDERS[provider]
            with st.form("initialize-project", border=False):
                model_col, effort_col = st.columns(2)
                model_name = model_col.selectbox("AI 模型", service.MODELS, key=f"new-ai-{provider}-model")
                reasoning_effort = effort_col.selectbox(
                    "推理强度", service.REASONING_EFFORTS,
                    index=service.REASONING_EFFORTS.index(service.DEFAULT_REASONING_EFFORT),
                    format_func=lambda effort: "关闭" if effort == "none" else effort,
                    key=f"new-ai-{provider}-effort")
                if provider == "deepseek":
                    project_key = st.text_input("项目 DeepSeek API Key", type="password", max_chars=256).strip()
                initialize = st.form_submit_button("初始化入库批次" if intake else "初始化项目", type="primary")
    if initialize:
        errors = app.project_input_errors(name, files)
        if intake and provider == "deepseek" and not project_key:
            errors.append("请填写 DeepSeek API Key。")
        if project_key and not valid_key(project_key):
            errors.append("请输入有效的 DeepSeek API Key。")
        if errors:
            for error in errors:
                st.error(error)
            return
        key = project_key or None
        try:
            if provider == "deepseek" and not key:
                raise ValueError("请填写项目的 DeepSeek API Key。")
            secret = credential_secret() if key else None
            with st.spinner("正在初始化项目并提取资料信息……"):
                uploads = [(file.name, file.getvalue()) for file in files]
                settings = {"model_name": model_name, "reasoning_effort": reasoning_effort}
                if intake:
                    folder, duplicates = library_ingest.initialize_batch(shared_root(), uploads,
                        provider=provider, api_key=key, credential_secret=secret, ai_settings=settings)
                    if duplicates:
                        st.warning("已跳过重复资料：" + "、".join(duplicates))
                    if folder is None:
                        return
                else:
                    folder = app.initialize(owner, name, uploads, provider=provider, api_key=key,
                                            credential_secret=secret, ai_settings=settings)
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else "初始化失败，请检查资料或连接后重试。"
            if key:
                message = message.replace(key, "[密钥已隐藏]")
            st.error(message or "初始化失败，请重试。")
            return
        st.session_state["route"] = ("intake/" if intake else "") + folder.name
        st.rerun()


def add_project_materials(folder, state):
    st.html("""<style>
    .st-key-project-materials-title [data-testid="stCaptionContainer"] p {
        color: #707b86;
        font-size: .8125rem;
    }
    .st-key-project-materials-add-row > [data-testid="stLayoutWrapper"]:has([data-testid="stBaseButton-secondary"]) {
        flex: 0 0 2rem;
        width: 2rem;
    }
    .st-key-project-add-materials [data-testid="stFileUploaderDropzone"] {
        padding: 0;
        border: 0;
        min-height: 0;
        background: transparent;
        box-shadow: none;
    }
    .st-key-project-add-materials [data-testid="stFileUploaderDropzoneInstructions"],
    .st-key-project-add-materials [data-testid="stBaseButton-secondary"] > * {
        display: none;
    }
    .st-key-project-add-materials [data-testid="stBaseButton-secondary"] {
        width: 2rem;
        height: 2rem;
        min-height: 0;
        padding: 0;
        border-radius: .45rem;
        font-size: 1.375rem;
        line-height: 1;
    }
    .st-key-project-add-materials [data-testid="stBaseButton-secondary"]::after {
        content: "+" / "添加资料";
    }
    </style>""")
    if not app.can_add_sources(state):
        st.caption("当前资料处理完成后可继续添加。")
        return
    with st.container(horizontal=True, horizontal_alignment="center", key="project-materials-add-row"):
        with st.container(key="project-add-materials", width="content"):
            files = st.file_uploader("添加资料", type=list(app.FORMATS), accept_multiple_files=True,
                                     label_visibility="collapsed",
                                     key=f"add-materials-{folder.name}-{state['revision']}")
    if not files:
        return

    provider = project_provider(state)
    key = credential(provider, folder)
    if provider == "deepseek" and not key:
        st.warning("请填写项目的 DeepSeek API Key。")
        if st.button("连接 DeepSeek", key="connect-add-materials-" + folder.name):
            project_key_dialog(folder)
        return
    try:
        app.append_sources(folder, state["revision"], [(file.name, file.getvalue()) for file in files])
    except Timeout:
        st.warning("项目正在处理，请稍后再试。")
    except (ValueError, OSError) as exc:
        st.error(str(exc))
    else:
        background_worker().submit(folder, key, state["revision"] + 1)
        st.rerun()


def project_materials(folder, state, *, select=False):
    source_names = {row["source"]: row["label"] for row in state["sources"]}
    with st.container(border=True):
        st.markdown("#### 项目资料")
        st.caption(f"{len(source_names)} 份资料")
        source = None
        if select:
            def source_label(source):
                book = state["books"][source]
                review = ("自动确认" if book.get("auto_confirmed") else
                          "已确认" if book.get("confirmed") else "资料信息待确认")
                return f"{source_names[source]} · {review}"

            source = st.radio("选择资料", list(source_names), format_func=source_label,
                              key=f"bibliography-source-{folder.name}", label_visibility="collapsed", horizontal=True)
            st.caption("「资料信息待确认」的文件需要人工核对。逐份选中文件，在「资料信息」核对类型、标题和作者等，"
                       "未知字段可留空。点击「确认资料信息」后，文件显示「已确认」。标为「自动确认」的文件已完成这一步。")
        elif source_names:
            with st.container(horizontal=True, gap="medium"):
                for name in source_names.values():
                    st.text(name, width="content")
        if folder.parent.name != ".intake":
            add_project_materials(folder, state)
    return source


def edit_transcription(text, key):
    parts = transcription.split_transcription(text)
    if not any(isinstance(part, transcription.Table) for part in parts):
        return st.text_area("转录（保留表头、行列及单位）", value=text, key=key).strip()

    import pandas as pd

    edited = []
    for index, part in enumerate(parts):
        part_key = f"{key}-{index}"
        if not isinstance(part, transcription.Table):
            edited.append(st.text_area("说明文字", value=part, key=part_key).strip())
            continue
        columns = [f"column_{n}" for n in range(len(part.header))]
        config = {column: st.column_config.TextColumn(label or f"第 {n} 列")
                  for n, (column, label) in enumerate(zip(columns, part.header, strict=True), 1)}
        frame = pd.DataFrame(part.rows, columns=columns, dtype="string")
        result = st.data_editor(frame, hide_index=True, num_rows="dynamic", width="stretch",
                                column_config=config, key=part_key)
        with st.expander("编辑表头"):
            header = tuple(st.text_input(f"第 {n} 列表头", value=label, key=f"{part_key}-header-{n}").strip()
                           for n, label in enumerate(part.header, 1))
        rows = tuple(result.fillna("").itertuples(index=False, name=None))
        edited.append(part.markdown(header, rows))
    return "\n\n".join(part for part in edited if part)


def source_images(folder, state, source):
    """A single session-local image cache; invalidate on source version/stat change."""
    path = folder / source
    expected = next(row["hash"] for row in state["sources"] if row["source"] == source)
    stat = path.stat()
    identity = (str(path), expected, stat.st_mtime_ns, stat.st_size)
    cached = st.session_state.get("_source_images")
    if cached is None or cached[0] != identity:
        raw = path.read_bytes()
        if app.common.digest(raw) != expected:
            raise ValueError("原件已变化，请重新初始化资料。")
        cached = (identity, app.ingest.images(raw))
        st.session_state["_source_images"] = cached
    return cached[1]


def visuals(folder, state, source, *, inline=False, items=None):
    if not source.endswith(".docx"):
        return
    if items is None:
        items = source_images(folder, state, source)
    if not items:
        return
    saved = {entry["location"]: entry for entry in state["adapters"].get(source, {}).get("images", [])}
    with (st.container() if inline else st.expander("原图核对与转录")):
        key = f"{folder.name}-{source}-{state['revision']}"
        drafts = {row["location"]: row for row in state["books"][source]["images"]}
        with st.form("visual-" + key, border=not inline):
            entries = []
            if state["provider"] == "deepseek":
                st.caption("手动转录需要纳入的信息，留空的图片不参与提取。")
            pages = st.tabs([f"图片 {index + 1}" for index in range(len(items))])
            for index, (meta, raw) in enumerate(items):
                with pages[index]:
                    earlier = saved.get(meta["location"], {})
                    try:
                        st.image(raw, width="stretch")
                    except Exception:
                        st.warning("浏览器无法预览此图，请从原件打开核对。")
                    else:
                        st.divider(gap="xxsmall")
                    draft = drafts.get(meta["location"], {})
                    draft_text = draft.get("draft", "") if draft.get("media_hash") == meta["media_hash"] else ""
                    if state["provider"] == "deepseek":
                        text = edit_transcription(earlier.get("text", ""), f"{key}-text-{index}")
                        skipped = not text
                    else:
                        text = edit_transcription(earlier.get("text", draft_text), f"{key}-text-{index}")
                        skipped = st.checkbox("该图无需录入", key=f"{key}-empty-{index}",
                                              value=earlier.get("status") == "no_research_text" and not draft_text)
                        if skipped:
                            text = ""
                        elif not text:
                            continue
                    status = "no_research_text" if skipped else "transcribed"
                    if (earlier.get("media_hash") == meta["media_hash"] and earlier.get("status") == status
                            and earlier.get("text", "") == text):
                        entries.append(earlier)
                        continue
                    entry = {field: meta[field] for field in ("location", "media_hash")}
                    note = ("用户选择本次不提取图片（DeepSeek 未识别）" if state["provider"] == "deepseek"
                            else "用户已确认该图无需录入") if skipped else "用户已提交图片转录"
                    entry.update(method="visual_transcription", review_note=note, status=status)
                    if text:
                        entry["text"] = text
                    entries.append(entry)
            if st.form_submit_button("保存图片核对结果", type="primary", width="stretch"):
                if len(entries) != len(items):
                    st.warning("请为每张图片填写转录，或勾选「该图无需录入」。")
                    return
                digest = next(row["hash"] for row in state["sources"] if row["source"] == source)
                adapters = state["adapters"] | {source: {"source_hash": digest, "images": entries}}
                transition(folder, state, state["phase"], adapters=adapters)


def bibliography_page(folder, state):
    source_names = {row["source"]: row["label"] for row in state["sources"]}

    with st.container(key="bibliography-workspace"):
        st.html("""<style>
        .st-key-bibliography-workspace [data-testid="stRadio"] [role="radiogroup"] {
            flex-wrap: wrap;
        }
        .st-key-bibliography-workspace [data-testid="stRadio"] label {
            align-items: flex-start;
            padding: .5rem .65rem;
            border-radius: .4rem;
            max-width: 100%;
            overflow-wrap: anywhere;
        }
        .st-key-bibliography-workspace [data-testid="stRadio"] label:has(input:checked) {
            background: #e6f0f9;
            color: #1a5284;
            font-weight: 600;
        }
        .st-key-bibliography-workspace [data-testid="stCodeBlock"] pre {
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }
        .st-key-bibliography-workspace [data-testid="stExpander"] > details {
            border: 0;
        }
        </style>""")
        source = project_materials(folder, state, select=bool(source_names))
        if source is None:
            st.warning("当前项目没有资料。")
            return

        original, metadata = st.columns(2, gap="medium")
        book = state["books"][source]
        if not isinstance(book.get("images"), list) or book.get("source_type") not in SOURCE_FORMS:
            st.error("资料核对记录不完整，请新建项目重新初始化；原有交付文件保留。")
            return
        key = f"{folder.name}-{source}-{state['revision']}"
        with original, st.container(border=True):
            st.markdown("#### 图表转录")
            pictures = source_images(folder, state, source) if book["images"] else []
            if pictures:
                visuals(folder, state, source, inline=True, items=pictures)
                completed = {entry["location"] for entry in state["adapters"].get(source, {}).get("images", [])}
                if all(meta["location"] in completed for meta, _ in pictures):
                    st.caption("图片已全部核对")
            else:
                preview, = st.tabs(["原文"])
                with preview:
                    st.caption("出版信息线索预览；正式全文解析在信息提取阶段执行。")
                    if book.get("preview"):
                        block = st.selectbox("原文位置", book["preview"],
                                             format_func=lambda row: row["location"], key="preview-" + key)
                        st.text(block["text"])
                    st.download_button("下载原件", (folder / source).read_bytes, file_name=source_names[source],
                                       key="original-" + key)
        with metadata, st.container(border=True):
            st.markdown("#### 资料信息")
            if state["online"] and (book["fields"].get("title") or book["fields"].get("doi")):
                if st.button("联网核对出版信息", key="lookup-" + key):
                    with st.spinner("正在联网核对出版信息……"):
                        updated = app.lookup_book(book)
                    transition(folder, state, state["phase"], books=state["books"] | {source: updated})
            note = book["note"]
            candidates = book["candidates"]
            source_type = st.selectbox("资料类型", list(SOURCE_FORMS),
                                      index=list(SOURCE_FORMS).index(book["source_type"]),
                                      format_func=lambda value: SOURCE_FORMS[value][0], key="source-type-" + key)
            _, primary_fields, other_fields, labels = SOURCE_FORMS[source_type]
            if note and note != "没有足够的 DOI 或标题用于匹配":
                st.caption(note)
            selected = None
            if candidates:
                selected = st.selectbox("联网候选", [None, *range(len(candidates))],
                    format_func=lambda index: "保留当前书目" if index is None else
                    (candidates[index]["fields"].get("title", "书目") + " · " + candidates[index]["source"]),
                    key="candidate-" + key)
            initial = {field: row.copy() for field, row in book["fields"].items()}
            if selected is not None:
                candidate = candidates[selected]
                st.caption(f"查询时间 {candidate['checked']}")
                st.link_button("查看候选来源", candidate["source"])
                if candidate["conflicts"]:
                    fields = "、".join(LABELS[field] for field in candidate["conflicts"])
                    st.caption(f"请核对与原件不一致的字段：{fields}")
                for field, value in candidate["fields"].items():
                    if field not in initial or initial[field]["value"] != value:
                        initial[field] = dict(value=value, status="人工选择联网候选",
                                              source=candidate["source"], checked=candidate["checked"])

            with st.form(f"book-{key}-{selected}-{source_type}", border=False):
                values = {}
                sections = [(st.container(), primary_fields)]
                if other_fields:
                    sections.append((st.expander("更多字段"), other_fields))
                for section, fields in sections:
                    with section:
                        for field in fields:
                            previous = initial.get(field, {})
                            value = st.text_input(labels.get(field, LABELS[field]),
                                                  value=previous.get("value", ""), max_chars=500).strip()
                            if previous:
                                st.caption(f"{previous['status']} · {previous['source']}")
                                if previous.get("quote"):
                                    st.text(previous["quote"])
                            if value:
                                values[field] = (previous if value == previous.get("value") else
                                                 dict(value=value, status="人工修订", source="研究者录入"))
                if st.form_submit_button("确认资料信息", type="primary", width="stretch"):
                    shown_fields = {*primary_fields, *other_fields}
                    updated = {field: row for field, row in book["fields"].items() if field not in shown_fields}
                    confirmed = dict(book, fields=updated | values, source_type=source_type,
                                     confirmed=True, auto_confirmed=False)
                    transition(folder, state, state["phase"], books=state["books"] | {source: confirmed})


def inline_parse_warnings(folder, state):
    labels = {row["source"]: row["label"] for row in state["sources"]}
    _, pending = app.extraction_readiness(state)
    for source, images in pending.items():
        if state["provider"] == "deepseek":
            st.caption(f"{labels[source]} 有 {len(images)} 张未转录图片，开始提取时默认跳过。需要纳入时请先手动转录并保存。")
            if state["phase"] == "blocked":
                visuals(folder, state, source, inline=True)
            continue
        ready = sum("draft" in image for image in images)
        count = len(images)
        detail = (f"{count} 张图片的转录草稿已生成，等待核对。" if ready == count else
                  f"{count} 张图片待处理，其中 {ready} 张已有转录草稿。")
        location = "下方" if state["phase"] == "blocked" else "「项目资料」中选中该文件后，在「图表转录」里"
        st.warning(f"{labels[source]} 的 {detail}请在{location}核对原图并点击「保存图片核对结果」。")
        if state["phase"] == "blocked":
            visuals(folder, state, source, inline=True)
    for issue in state.get("parse_issues", []):
        st.warning(f"{labels.get(issue['source'], issue['source'])} 解析未完成。{issue['reason']}")


def extraction_form(folder, state):
    pending_books, pending_images = app.extraction_readiness(state)
    notice_key = f"pending-bibliography-{folder.name}"
    if not pending_books:
        st.session_state.pop(notice_key, None)
    blocked = state["phase"] == "blocked"
    initialization_failed = blocked and state.get("retry") in {"bibliography_queued"}
    show_pause = blocked and not (initialization_failed or pending_images or state.get("parse_issues"))
    with st.container(border=True, key="information-extraction"):
        st.markdown("#### 信息提取")
        st.caption("逐份提取授权原件中的事实、数据、观点和分析，供多个研究问题复用。")
        if show_pause:
            st.warning(f"提取暂停。{state.get('error') or '请继续提取。'}")
        if st.button("开始提取", type="primary", disabled=initialization_failed):
            if pending_books:
                st.session_state[notice_key] = True
            elif pending_images and state["provider"] != "deepseek":
                st.warning("请先核对并保存全部图片。")
            elif (blocked and not pending_images and state.get("retry") == "retrieve_queued"
                  and state.get("retrieve_run")
                  and not state.get("parse_issues")):
                transition(folder, state, "retrieve_queued", error=None)
            else:
                changes = {}
                if pending_images:
                    adapters = dict(state["adapters"])
                    for source, images in pending_images.items():
                        existing = adapters.get(source, {}).get("images", [])
                        pending_locations = {image["location"] for image in images}
                        entries = [entry for entry in existing if entry["location"] not in pending_locations]
                        entries.extend(dict(location=image["location"], media_hash=image["media_hash"],
                                            method="visual_transcription", status="no_research_text",
                                            review_note="用户开始提取，选择跳过未转录图片（DeepSeek 未识别）")
                                       for image in images)
                        digest = next(row["hash"] for row in state["sources"] if row["source"] == source)
                        adapters[source] = dict(source_hash=digest, images=entries)
                    changes["adapters"] = adapters
                transition(folder, state, "retrieve_queued", retrieve_run=uuid4().hex,
                           frozen_books=state["books"], feedback=[], correct=[], progress=None,
                           parse_issues=[], error=None,
                           synthesis_selection=None, **changes)
        inline_parse_warnings(folder, state)
        if initialization_failed:
            st.warning(f"资料初始化遇到问题。{state.get('error') or '请重试资料解析。'}")
            if st.button("重试资料解析"):
                transition(folder, state, state["retry"], error=None)
        elif show_pause:
            retrieval_progress(state)
    if pending_books and notice_key in st.session_state:
        with st.expander("待确认的资料信息", key=notice_key, on_change="rerun"):
            st.caption("在「项目资料」逐份选中下列文件，对照原件核对已有信息，再点击「确认资料信息」。"
                       "暂无记录的字段可留空。")
            for row in pending_books:
                book = state["books"].get(row["source"], {})
                source_type = book.get("source_type")
                form = SOURCE_FORMS.get(source_type)
                type_label, primary_fields, _, labels = form or SOURCE_FORMS["other"]
                fields = book.get("fields", {})
                type_status = f"{type_label}（待核对）" if form else "待选择"
                details = [f"资料类型 · {type_status}"]
                for field in dict.fromkeys((*primary_fields, *fields)):
                    value = fields.get(field, {}).get("value")
                    label = labels.get(field, LABELS.get(field, field))
                    details.append(f"{label} · {value or '暂无记录'}")
                with st.container(gap="xxsmall"):
                    st.html(f"<strong>{html.escape(row['label'])}</strong>")
                    st.text("\n".join(details), width="stretch")


def show_quote(row, chunks, label=None):
    st.caption(f"{label or row['source']} · {row['location']}")
    if web := row.get("web_source"):
        if web["capture_kind"] == "article_excerpt":
            st.caption("网页正文摘录 · 未覆盖全部页面内容")
        st.link_button("打开网页原文", web["url"])
    block = chunks.get(row["chunk_id"])
    if not block:
        st.text(row["quote"])
        return
    text, start = block["text"], row["quote_start"]
    end = start + len(row["quote"])
    markup = html.escape(text[:start]) + "<mark>" + html.escape(text[start:end]) + "</mark>"
    st.html('<p style="white-space:pre-wrap;overflow-wrap:anywhere">' +
            markup + html.escape(text[end:]) + '</p>')


def verified_publication_view(folder, run):
    cache = st.session_state.setdefault("_verified_publication_view", {})
    return app.publication_view(folder, run, cache)


VERIFICATION_LABELS = {"unverified": "未核实", "partially_verified": "部分核实",
                       "verified": "已核实", "contradicted": "存在反证"}


def retrieval_results(owner, folder, state):
    run = state["catalog_run"]
    result_dir = folder / "output" / run
    if not result_dir.is_dir():
        st.error("原子资料库发布文件缺失。")
        return

    publication = verified_publication_view(folder, run)
    _, audit, evidence, _ = publication
    assessment = app.increments.read_assessment(folder, run, current=publication)
    delta = assessment.get("decisions", {})
    history_delta = app.increments.context(folder, run, evidence).get("decisions", {}) if assessment else {}
    labels = {row["source"]: row["label"] for row in state["sources"]}
    books = app.information.source_books(folder, evidence) or state.get("frozen_books", state.get("books", {}))
    verification = app.information.verification_context(folder, evidence)
    prefix = "catalog-" + run
    defaults = {"query": "", "source": None, "category": "全部", "subtype": None, "period": None, "subject": None,
                "event": None, "published": None, "institution": None, "origin": None, "verification": None}
    if history_delta:
        defaults["increment"] = None
    if delta:
        with st.expander("新增资料增量评估", expanded=True):
            counts = assessment["metrics"]["counts"]
            st.caption("相对于上一版资料库；模型比对不等于事实核验。")
            st.write(" · ".join(f"{label} {counts.get(kind, 0)} 条" for kind, label in app.increments.LABELS.items()))
            by_source = {}
            for eid, row in delta.items():
                source_name = evidence[eid]["source"]
                by_source.setdefault(source_name, []).append(row["relation"])
            for name, relations in by_source.items():
                if all(kind == "duplicate" for kind in relations):
                    st.caption(f"「{labels.get(name, name)}」未发现实质或证据增量，原件仍保留，请按研究需要判断是否使用。")
            st.dataframe([{"信息点": evidence[eid]["summary"], "来源": labels.get(evidence[eid]["source"], evidence[eid]["source"]),
                           "增量类型": app.increments.LABELS[row["relation"]], "具体增量": row["increment"],
                           "判断依据": row["reason"], "关联证据": "、".join(ref["evidence_id"] for ref in row["related_ids"])}
                          for eid, row in delta.items()], hide_index=True, width="stretch")
    def reset_filters():
        for name, value in defaults.items():
            st.session_state[f"{prefix}-{name}"] = value

    search, source_filter, class_filter, subtype_filter, period_filter, subject_filter = st.columns([3, 1.5, 1.3, 1.3, 1.2, 1.5])
    query = search.text_input("搜索信息", placeholder="信息点、原文、主体、指标或来源",
                              key=f"{prefix}-query").strip().casefold()
    sources = list(dict.fromkeys(row["source"] for row in evidence.values()))
    source = source_filter.selectbox("来源", [None, *sources], format_func=lambda item: labels.get(item, "全部"),
                                     key=f"{prefix}-source")
    classes = sorted({row["information_type"] for row in evidence.values()})
    category = class_filter.selectbox("一级分类", ["全部", *classes], key=f"{prefix}-category")
    subtypes = sorted({row["information_subtype"] for row in evidence.values()
                       if category == "全部" or row["information_type"] == category})
    if st.session_state.get(f"{prefix}-subtype") not in [None, *subtypes]:
        st.session_state[f"{prefix}-subtype"] = None
    subtype = subtype_filter.selectbox("二级分类", [None, *subtypes],
                                       format_func=lambda item: item or "全部", key=f"{prefix}-subtype")
    periods = sorted({row.get("reference_period") or "unknown" for row in evidence.values()})
    subjects = sorted({term for row in evidence.values() for term in row.get("subjects", [])})
    period = period_filter.selectbox("时期", [None, *periods],
                                     format_func=lambda item: "全部" if item is None else "未注明" if item == "unknown" else item,
                                     key=f"{prefix}-period")
    subject = subject_filter.selectbox("主体或概念", [None, *subjects], format_func=lambda item: item or "全部",
                                       key=f"{prefix}-subject")
    with st.expander("更多筛选"):
        event_col, date_col, institution_col, origin_col, verification_col = st.columns(5)
        events = sorted({row.get("event_time") or "unknown" for row in evidence.values()})
        dates = sorted({publication_date(row, books.get(row["source"])) or "unknown" for row in evidence.values()})
        organizations = sorted({value for row in evidence.values() for value in institutions(row, books.get(row["source"]))})
        origins = {row["origin_id"]: row["origin_reference"] for row in verification.get("origins", {}).values()}
        def display_time(value):
            return "全部" if value is None else "未注明" if value == "unknown" else value
        event_time = event_col.selectbox("事件时间", [None, *events], format_func=display_time, key=f"{prefix}-event")
        published = date_col.selectbox("发布时间", [None, *dates], format_func=display_time, key=f"{prefix}-published")
        institution = institution_col.selectbox("机构或作者", [None, *organizations],
                                                 format_func=lambda value: value or "全部", key=f"{prefix}-institution")
        origin = origin_col.selectbox("信息起源", [None, "unknown", *sorted(origins)],
                                      format_func=lambda value: "全部" if value is None else origins.get(value, "未知"),
                                      key=f"{prefix}-origin")
        status = verification_col.selectbox("核验状态", [None, *VERIFICATION_LABELS],
                                            format_func=lambda value: VERIFICATION_LABELS.get(value, "全部"),
                                            key=f"{prefix}-verification")
    rows = filter_information(evidence.values(), query=query, source=source, category=category,
                              subtype=subtype, period=period, subject=subject, labels=labels, books=books,
                              event_time=event_time, published=published, institution=institution, origin=origin,
                              verification_status=status, verification=verification)
    if history_delta:
        relation = st.selectbox("增量类型", [None, *app.increments.LABELS],
                                format_func=lambda item: app.increments.LABELS.get(item, "全部"), key=f"{prefix}-increment")
        if relation is not None:
            rows = [row for row in rows if history_delta.get(row["id"], {}).get("relation") == relation]
    with st.container(horizontal=True, horizontal_alignment="distribute"):
        st.caption(f"匹配 {len(rows)} / {len(evidence)} 条")
        st.button("重置筛选", key=f"{prefix}-reset", on_click=reset_filters, type="tertiary")
    if rows:
        st.dataframe([{
            "信息点": row["summary"], "分类": row["information_type"], "细类": row["information_subtype"],
            "期间": "未注明" if row.get("reference_period") in (None, "", "unknown") else row["reference_period"],
            "数值": row.get("value_literal"), "来源": labels.get(row["source"], row["source"]),
            "核验状态": VERIFICATION_LABELS[verification.get("judgments", {}).get(row["id"], {}).get("status", "unverified")],
            **({"增量类型": app.increments.LABELS.get(history_delta.get(row["id"], {}).get("relation"), "既有信息")} if history_delta else {}),
        } for row in rows], hide_index=True, width="stretch", height=420,
            column_config={"信息点": st.column_config.TextColumn(width="large")})
    else:
        st.info("没有符合筛选条件的原子信息。" if evidence else "这次运行没有提取到原子信息。")
    with st.container(horizontal=True, gap="small"):
        def result_archive():
            archive = io.BytesIO()
            with ZipFile(archive, "w", ZIP_DEFLATED) as zip_file:
                for relative in ("evidence.jsonl", "audit.json", "report.html"):
                    zip_file.write(result_dir / relative, relative)
                for relative in audit["files"]:
                    if relative.startswith("attachments/"):
                        zip_file.write(result_dir / relative, relative)
            return archive.getvalue()

        st.download_button("下载结果", result_archive, "retrieval.zip", mime="application/zip", type="primary")
        if state["phase"] in {"evidence_review", "published", "analysis_published"}:
            st.button("进入信息综合", type="primary", key=f"{prefix}-next",
                      on_click=lambda: st.session_state.update({f"tabs-{folder.name}-{state['phase']}": FEATURE_TABS[1]}))
        return_to_new_project(owner, folder, state)
    return True


def synthesis_setup_form(folder, state):
    previous = state.get("task") or {}
    languages = {"zh-CN": "中文", "en": "English"}
    catalog = state.get("catalog_run")
    with st.container(border=True):
        st.markdown("#### 综合设置")
        st.caption("使用已冻结研究证据进行综合写作。" if state.get("shared_library") else "从冻结原子资料库按研究问题逐项选证，再综合写作。")
        with st.form("synthesis-setup-" + folder.name, border=False):
            question = (state["objective"] if state.get("shared_library") else
                        st.text_input("研究问题与纳入范围", key="synthesis-selection-question").strip())
            objective = st.text_area("综合目标与用途", value=previous.get("objective", "")).strip()
            language_column, method_column = st.columns(2)
            with language_column:
                language = st.selectbox("输出语言", list(languages), index=int(previous.get("language") == "en"),
                                        format_func=languages.get)
            with method_column:
                methods = st.multiselect("综合方法", list(METHODS), default=previous.get("methods", ["thematic"]),
                                         format_func=METHODS.get)
            if st.form_submit_button("开始综合", type="primary"):
                if not question:
                    st.error("请填写研究问题与纳入范围。")
                elif not objective:
                    st.error("请填写综合目标与用途。")
                elif not methods:
                    st.error("请至少选择一种综合方法。")
                else:
                    task = app.synthesize.task_config(dict(objective=objective, language=language, methods=methods,
                        scope_confirmation=f"研究者确认研究问题「{question}」及所选冻结资料范围。"))
                    selection = None if state.get("shared_library") else app.new_selection(
                        folder, catalog, question, policy=app.selection_policy([state["provider"], state["ai_settings"]]))
                    transition(folder, state, "synthesis_queued", synth_run=uuid4().hex, task=task,
                               synthesis_selection=selection,
                               retrieve_run=selection["run"] if selection else catalog,
                               feedback=[])


def draft_view(folder, state, published=False):
    run = state["synth_run"]
    final, work = app.common.run_paths(folder, run, "synthesize")
    retrieval = state["retrieve_run"]
    plan, audit, by_id, _ = verified_publication_view(folder, retrieval)
    view = app.read((final / "synthesis.json") if published else (work / "candidate.json"))
    if published:
        st.subheader("综合成果")
        st.caption(f"验收 {view['audit']['status']} · 来源未独立核查 · Run {run}")
        text = (final / "synthesis.md").read_text(encoding="utf-8")
    else:
        st.subheader("复核综合稿")
        st.caption("候选稿 · 来源未独立核查")
        text = (work / "candidate.md").read_text(encoding="utf-8")
    with st.expander("本次研究选证"):
        st.text(plan["selection"]["objective"])
        counts = audit["selection"]
        st.caption(f"逐项审查 {counts['reviewed']} 条，选入 {counts['included']} 条。")
        report = folder / "output" / retrieval / "report.html"
        st.download_button("下载选证报告", report.read_bytes, "selection.html", mime="text/html",
                           key="selection-report-" + run)
    rows = view["paragraphs"]
    units = {unit["id"]: unit for unit in view["units"]}
    left, right = st.columns([2, 3])
    with left:
        outline = [line.lstrip("# ") for line in text.splitlines() if line.startswith("#")]
        with st.expander("逻辑提纲", expanded=True):
            for title in outline:
                st.text(title)
        paragraph = st.selectbox("审阅段落", [row["id"] for row in rows], key="para-" + run)
    with right:
        safe_text = re.sub(r"<[^>]*>", "", text)
        if paragraph and not published:
            match = re.search(r"<!--\s*" + re.escape(paragraph) + r"\s*-->\s*(.*?)(?=\n\s*(?:<!-- P|#)|\Z)",
                              text, flags=re.S)
            if match:
                safe_text = match[1]
        with st.container(height=420, border=True):
            st.markdown(safe_text)
        if paragraph:
            record = next(row for row in rows if row["id"] == paragraph)
            ids = list(dict.fromkeys(eid for uid in record["unit_ids"] for eid in units[uid]["evidence_ids"]))
            if ids:
                eid = st.selectbox("引用与原文", ids, format_func=lambda eid: by_id[eid]["summary"],
                                   key="ref-" + run)
                labels = {row["source"]: row["label"] for row in state["sources"]}
                show_quote(by_id[eid], {}, labels.get(by_id[eid]["source"]))

    if not published:
        with st.form("return-draft-" + run):
            note = st.text_area("修订意见")
            if st.form_submit_button("退回综合稿"):
                if not note.strip():
                    st.warning("请填写修订意见。")
                else:
                    transition(folder, state, "synthesis_queued", synth_run=uuid4().hex,
                               feedback=state["feedback"] + [{"paragraph": paragraph, "note": note.strip(),
                                                               "source_run": run}])
        if st.button("确认交付", type="primary"):
            transition(folder, state, "publish_queued")
        return
    with st.expander("验收详情与下载", expanded=True):
        st.json(view["audit"])
        st.download_button("下载综合 HTML", (final / "synthesis.html").read_bytes,
                           "synthesis.html", mime="text/html")
        st.download_button("下载综合 Markdown", (final / "synthesis.md").read_bytes, "synthesis.md")
        st.download_button("下载综合 JSON", (final / "synthesis.json").read_bytes, "synthesis.json")
    objective = st.text_area("沿用已冻结证据发起综合", value=state["task"]["objective"],
                             key="reuse-objective-" + run)
    if st.button("发起新综合", disabled=state["phase"] not in {"published","analysis_published"} or not objective.strip()):
        transition(folder, state, "synthesis_queued", synth_run=uuid4().hex, retrieve_run=retrieval,
                   synthesis_selection=None, task=state["task"] | {"objective": objective.strip()}, feedback=[])


@st.dialog("连接 DeepSeek")
def project_key_dialog(folder):
    with st.form("connect-deepseek-" + folder.name, border=False):
        key = st.text_input("项目 DeepSeek API Key", type="password", max_chars=256).strip()
        submit = st.form_submit_button("保存密钥", type="primary")
    if submit:
        if not valid_key(key):
            st.error("请输入有效的 DeepSeek API Key。")
            return
        try:
            app.save_project_key(folder, key, credential_secret())
        except (ValueError, OSError, Timeout) as exc:
            st.error(str(exc))
            return
        st.rerun()


def project_job_status(folder, state):
    phase = state["phase"]
    provider = project_provider(state)
    key = credential(provider, folder)
    if phase in app.AI_JOBS and provider == "deepseek" and not key:
        if state.get("pending_upload"):
            st.info("资料已上传。连接 DeepSeek 后，AI 会提取资料信息。")
        if st.button("输入 DeepSeek API Key 以继续任务"):
            project_key_dialog(folder)
    elif phase in app.JOBS:
        live_status(folder, key)
    elif phase == "blocked":
        if state.get("retry") in {"synthesis_queued", "publish_queued"}:
            st.error(state["error"])
        if provider == "deepseek" and state.get("retry") in app.AI_JOBS:
            if st.button("更新 DeepSeek API Key"):
                project_key_dialog(folder)
        elif provider == "chatgpt" and "登录" in (state.get("error") or ""):
            chatgpt_connection("retry-" + folder.name)



def analysis_web_controls(folder, state):
    with st.expander("补充公开资料"):
        if project_provider(state) == "chatgpt" and chatgpt.local_mode():
            with st.form("public-search-"+folder.name):
                query=st.text_input("公开搜索词（不得含私有材料或敏感信息）")
                approved=st.checkbox("确认仅将以上公开搜索词发送给联网搜索")
                if st.form_submit_button("搜索公开资料"):
                    if approved and query.strip():
                        transition(folder,state,"analysis_search_queued",analysis_web_query=query.strip(),analysis_return_phase=state["phase"])
                    else:
                        st.warning("请填写并确认公开搜索词。")
        else:
            st.caption("当前模型宿主没有通用搜索能力；可直接提供公开网页地址。")
        rows=state.get("analysis_web_results",[])
        for row in rows:
            st.text(row["title"]+" | "+row["reason"])
            st.text(row["url"])
        with st.form("public-capture-"+folder.name):
            url=st.text_input("公开网页 HTTPS 地址")
            approved=st.checkbox("确认有权获取网页，并在导入后重新检索整个授权资料范围")
            if st.form_submit_button("导入公开网页"):
                if approved and url.strip():
                    transition(folder,state,"analysis_web_queued",analysis_web_url=url.strip(),analysis_return_phase=state["phase"])
                else:
                    st.warning("请填写地址并确认。")


def information_review_controls(folder, state):
    run = state.get("catalog_run")
    if not run or state["phase"] not in {"evidence_review", "published", "analysis_published"}:
        return
    with st.expander("信息核验与同源记录"):
        try:
            _, _, atoms, _ = verified_publication_view(folder, run)
        except (ValueError, OSError, KeyError) as exc:
            st.error(str(exc))
            return
        if not atoms:
            return
        st.caption("仅记录研究者明确确认的核验及同源判断。原始信息与历史成果不会被改写。")
        delta = app.increments.context(folder, run, atoms).get("decisions", {})
        if delta:
            st.caption("增量分类仅是核验线索，重复或同源转载不作为独立佐证；请确认原始出处。")
        kind = st.radio("记录类型", ["verification", "origin"], format_func=lambda k: "核验" if k == "verification" else "同源关联",
                        horizontal=True, key=f"review-kind-{run}")
        def label(eid):
            row = atoms[eid]
            relation = app.increments.LABELS.get(delta.get(eid, {}).get("relation"), "")
            return f"{row['summary'][:100]} · {row['report_label']} · {eid}" + (f" · {relation}" if relation else "")
        with st.form(f"information-review-{run}-{kind}", clear_on_submit=True):
            if kind == "verification":
                target = st.selectbox("待核验信息", list(atoms), format_func=label)
                status = st.selectbox("核验结果", list(VERIFICATION_LABELS), format_func=VERIFICATION_LABELS.get)
                supporting = st.multiselect("支持信息", list(atoms), format_func=label)
                contradicting = st.multiselect("反驳信息", list(atoms), format_func=label)
                record = dict(evidence_id=target, status=status, supporting=supporting, contradicting=contradicting)
            else:
                members = st.multiselect("同源信息", list(atoms), format_func=label)
                reference = st.text_input("明确的原始来源（报告、网址或原始声明）")
                retract = st.checkbox("撤回所选信息的旧同源关联（不删除历史记录）")
                record = dict(evidence_ids=members, origin_reference=None if retract else reference)
            record["reason"] = st.text_area("判断依据（说明来源、适用范围和独立性）")
            if st.form_submit_button("确认并保存记录"):
                try:
                    app.record_information_review(folder, state["revision"], run, kind, record)
                except (ValueError, OSError, KeyError, Timeout) as exc:
                    st.warning(str(exc))
                else:
                    st.rerun()


def analysis_page(folder, state):
    phase = state["phase"]
    run = state.get("analysis_run")
    if phase.startswith("analysis_") or (phase == "blocked" and state.get("retry", "").startswith("analysis_")):
        project_job_status(folder, state)
        if phase == "blocked":
            if st.button("继续情报分析", key="analysis-retry"):
                transition(folder, state, state["retry"], error=None)
            if state.get("catalog_run") and state.get("retry") == "analysis_explore_queued":
                if st.button("返回资料库重新选证", key="analysis-reselect"):
                    transition(folder, state, "evidence_review", error=None)
            if state.get("retry") in {"analysis_search_queued","analysis_web_queued"} and st.button("返回补充前的研究状态"):
                transition(folder,state,state["analysis_return_phase"],error=None)
            return
        if phase in app.JOBS:
            return
    st.caption("分析使用已冻结证据。新增资料请先入统一资料库。" if state.get("shared_library") else "分析使用已验收冻结证据。联网搜索与私有材料模型调用隔离；网页正式导入后提取新增资料。")
    if not state.get("shared_library"):
        information_review_controls(folder, state)
    if phase in {"analysis_review","published","analysis_published","evidence_review"} and state["online"] and not state.get("shared_library"):
        analysis_web_controls(folder,state)
    if phase == "analysis_review":
        try:
            request, research, evidence = app.analyze.context(folder, run)
        except (OSError, ValueError, KeyError) as exc:
            st.error(str(exc))
            return
        left, right = st.columns([2, 3])
        with left:
            st.subheader("研究契约")
            if research["proposal"]:
                for key, label in (("question","核心问题"),("scope","范围"),("purpose","目的"),("criteria","判断标准"),("constraints","限制")):
                    st.text(label + "：" + research["proposal"][key])
            if research["gaps"]:
                st.text("信息缺口")
                for gap in research["gaps"]:
                    st.text(gap)
        with right:
            st.subheader("研究对话")
            for direction in research["directions"]:
                with st.expander(direction["question"]):
                    for key in ("value","hypothesis","method","gap","limitation"):
                        st.text(direction[key])
                    for eid in direction["evidence_ids"]:
                        e = evidence[eid]
                        st.text(f"{eid} | {e['source']} | {e['location']}\n{e['quote']}")
            st.text(research["recommendation"])
            for decision in research["decisions"]:
                with st.chat_message("assistant"):
                    st.text(decision["question"])
                with st.chat_message("user"):
                    st.text(decision["answer"])
            question = research["next_question"]
            if question:
                st.text(question["question"])
                st.text("建议：" + question["recommendation"])
            with st.form("analysis-dialogue-" + run + str(research["revision"])):
                reply = st.text_area("研究意见或回答")
                if st.form_submit_button("继续聚焦"):
                    if reply.strip():
                        transition(folder, state, "analysis_focus_queued",
                                   analysis_revision=research["revision"], analysis_reply=reply.strip())
                    else:
                        st.warning("请填写研究意见。")
            if research["proposal"] and not question and st.button("确认研究契约并执行分析", type="primary"):
                transition(folder, state, "analysis_execute_queued", analysis_revision=research["revision"])
            if state.get("catalog_run") and st.button("更换研究问题并重新选证"):
                transition(folder, state, "evidence_review")
        return
    history = state.get("analysis_history", [])
    if history:
        selected = st.selectbox("已交付情报分析", history, index=len(history)-1,
                                format_func=lambda row: row["objective"]+" · "+row["run"])
        try:
            checked = app.analyze.verify(folder, selected["run"])
            final, _ = app.analyze.paths(folder, selected["run"])
            body = app.common.unseal(app.read(final/"analysis.json"))
        except (OSError, ValueError, KeyError) as exc:
            st.error(str(exc))
        else:
            st.caption(f"验收 {checked['status']} · 来源未独立核查")
            for judgment in body["candidate"]["judgments"]:
                with st.expander(judgment["statement"], expanded=True):
                    st.text("置信度："+judgment["confidence"]+"；"+judgment["confidence_basis"])
                    st.text(judgment["rationale"])
                    st.json(judgment)
            with st.expander("分析方法、假设、证据缺口及审查"):
                st.json(body["candidate"])
            for name, mime in (("analysis.html","text/html"),("analysis.md","text/markdown"),("analysis.json","application/json")):
                st.download_button("下载 "+name, (final/name).read_bytes(), name, mime=mime)
    if phase not in {"published","analysis_published","evidence_review"}:
        st.info("请先完成检索或综合。")
        return
    choices = list(state["history"])
    current = state.get("catalog_run")
    if current and (folder/"output"/current/"audit.json").exists():
        if not any(row["retrieve_run"] == current for row in choices):
            choices.append(dict(retrieve_run=current,synth_run=None))
    if not choices:
        st.info("请先完成并交付检索成果。")
        return
    source = st.selectbox("使用已冻结检索或综合材料", choices, index=len(choices)-1,
                          format_func=lambda row: row["synth_run"] or
                          ("全量信息库" if row["retrieve_run"] == state.get("catalog_run") else "检索：" + row["retrieve_run"]),
                          key="analysis-input")
    retrieval, synthesis = source["retrieve_run"], source["synth_run"]
    with st.form("new-analysis"):
        objective = st.text_area("研究主题或具体研究问题")
        confirmed_scope = st.checkbox("确认使用上述冻结证据范围，理解来源尚未独立核查")
        if st.form_submit_button("发现分析方向", type="primary"):
            if not objective.strip() or not confirmed_scope:
                st.warning("请填写主题并确认范围。")
            else:
                task = dict(objective=objective.strip(), language="zh-CN",
                            scope_confirmation="研究者明确确认使用冻结检索范围 "+retrieval)
                selection = None
                if retrieval == state.get("catalog_run") and not state.get("shared_library"):
                    policy = app.selection_policy([state["provider"], state["ai_settings"]])
                    selection = app.new_selection(folder, retrieval, task["objective"], policy=policy)
                    retrieval = selection["run"]
                transition(folder, state, "analysis_explore_queued", analysis_run=uuid4().hex,
                           analysis_request=dict(retrieve_run=retrieval, synthesis_run=synthesis,
                                                 task=task, selection=selection),
                           analysis_revision=0, analysis_reply=None)


def project_page(owner, folder):
    state = active_project(folder)
    phase = state["phase"]
    extracting = phase == "retrieve_queued"
    extraction_blocked = phase == "blocked" and state.get("retry") == "retrieve_queued"
    st.title(state["name"])
    st.html("""<style>
    [data-testid="stTabs"][class*="st-key-tabs-"] > div > [role="tablist"] > [role="tab"] p {
        font-size: 1.125rem;
    }
    </style>""")
    search_tab, synthesis_tab = FEATURE_TABS[:2]
    active = search_tab
    if (phase in {"synthesis_queued", "draft_review", "publish_queued", "published"}
            or (phase == "blocked" and state.get("retry") in {"synthesis_queued", "publish_queued"})):
        active = synthesis_tab
    if phase.startswith("analysis_") or (phase == "blocked" and state.get("retry", "").startswith("analysis_")):
        active = FEATURE_TABS[2]
    tabs = st.tabs(FEATURE_TABS, default=active, on_change="rerun",
                   key=f"tabs-{folder.name}-{phase}")
    active_index = FEATURE_TABS.index(active)
    if phase in app.JOBS and not tabs[active_index].open:
        project_job_status(folder, state)
    if tabs[2].open:
        with tabs[2]:
            analysis_page(folder, state)
    catalog_visible = False
    if tabs[0].open:
        with tabs[0]:
            if active == search_tab:
                project_job_status(folder, state)
            if extraction_blocked:
                extraction_form(folder, state)
            if phase != "bibliography_review" and not extracting and (
                not state.get("catalog_run") or extraction_blocked
            ):
                project_materials(folder, state)
            if phase == "bibliography_review":
                bibliography_page(folder, state)
                extraction_form(folder, state)
            elif phase in {"evidence_review"}:
                catalog_visible = retrieval_results(owner, folder, state)
            elif phase == "blocked" and active == search_tab and not extraction_blocked:
                extraction_form(folder, state)
            elif not extracting and not extraction_blocked and (material_run := state.get("catalog_run")) and (
                folder / "output" / material_run
            ).is_dir():
                catalog_visible = retrieval_results(owner, folder, state)
            elif phase not in app.JOBS and not extraction_blocked:
                st.caption("可在「信息综合」中通过引用查回原文。")
    history_rows = state["history"]
    if tabs[1].open:
        with tabs[1]:
            if active == synthesis_tab:
                project_job_status(folder, state)
            if phase in {"evidence_review"} or (
                state.get("catalog_run") and phase in {"published", "analysis_published"}
            ):
                synthesis_setup_form(folder, state)
            elif phase == "draft_review":
                draft_view(folder, state)
            elif phase == "blocked" and active == synthesis_tab:
                if st.button("继续此运行"):
                    transition(folder, state, state["retry"], error=None)
                if state.get("catalog_run") and st.button("返回资料库重新选证"):
                    transition(folder, state, "evidence_review", error=None, synthesis_selection=None,
                               retrieve_run=state["catalog_run"])
            elif not state["history"] and active != synthesis_tab:
                st.info("检索结果就绪后可开始综合。")
            if history_rows:
                history = st.selectbox("已交付运行", history_rows,
                                       index=len(history_rows) - 1,
                                       format_func=lambda row: row["synth_run"])
                historical_view = dict(state, **history)
                if phase != "draft_review":
                    draft_view(folder, historical_view, published=True)

    if not extracting and not catalog_visible:
        return_to_new_project(owner, folder, state)


def return_to_new_project(owner, folder, state):
    busy = state["phase"] in app.JOBS
    if st.button("返回新建项目", key="settings-" + folder.name, disabled=busy,
                 help="任务结束后可以返回新建项目。" if busy else None) and not busy:
        delete_project_dialog(owner, folder.name, state["name"], reset=True)


@st.dialog("删除项目")
def delete_project_dialog(owner, project_id, name, *, reset=False):
    st.text(name)
    st.write("确认后将删除当前项目的资料、核对记录、交付成果和本项目保存的 AI 连接，且无法恢复。")
    with st.container(horizontal=True):
        confirm = st.button("清空并返回新建项目" if reset else "确认删除项目", type="primary")
        cancel = st.button("取消")
    if confirm:
        try:
            app.delete_project(owner, project_id, require_idle=reset)
        except Timeout:
            st.warning("项目正在处理，请稍后再删除。")
            return
        except OSError:
            st.error("删除未完成。请关闭占用项目文件的程序后重试。")
            return
        except ValueError as exc:
            st.error(str(exc))
            return
        if reset:
            workspace_token = st.session_state.get("_workspace_token")
            st.session_state.clear()
            if workspace_token:
                st.session_state["_workspace_token"] = workspace_token
            st.session_state["route"] = "new"
    if confirm or cancel:
        st.rerun()


def welcome_page():
    descriptions = (
        "在上传的文档、网页文件和表格中查找相关资料，定位原文，并辅助核对书目信息。",
        "归并不同来源的证据，比较一致与分歧之处，形成可追溯原文的综合材料。",
        "基于原始证据发现分析方向，通过研究对话聚焦问题，并形成可追溯的综合研判。",
    )
    cards = "".join(f"<article><h3>{html.escape(title)}</h3><p>{html.escape(description)}</p></article>"
                    for title, description in zip(FEATURE_TABS, descriptions, strict=True))
    artwork = "data:image/webp;base64," + b64encode(WELCOME_IMAGE.read_bytes()).decode("ascii")
    with st.container(key="welcome"):
        st.html(WELCOME_STYLE)
        st.title("欢迎使用金轩写作系统", anchor=False)
        st.html('<div class="welcome-rule" aria-hidden="true"><span></span></div>'
                '<section class="welcome-features" aria-label="功能介绍">'
                f'<div class="welcome-feature-grid">{cards}</div></section>')
        st.html('<p class="welcome-developers">中国驻阿联酋大使馆经商处 | 国家发展改革委国家信息中心</p>'
                f'<img class="welcome-art" src="{artwork}" alt="" width="1440" height="480">')



def workbench_status(state):
    phase = state["phase"]
    stage = PHASES[phase]
    details = []
    books = state["books"]
    if phase == "bibliography_review":
        pending_books = len(state["sources"]) - sum(bool(book.get("confirmed")) for book in books.values())
        pending_images = sum(len(app.pending_visuals(state, source)) for source in books)
        if pending_books:
            details.append(f"{pending_books} 份资料信息待确认")
        if pending_images:
            details.append(f"{pending_images} 张图片待核对")
        if not pending_books and not pending_images:
            details.append("待提取原子信息")
    elif phase == "bibliography_queued":
        details.append(f"已处理 {len(books)} / {len(state['sources'])} 份资料")
    elif phase == "retrieve_queued" and (progress := state.get("progress")) and progress["total"]:
        details.append(f"已验收 {progress['done']} / {progress['total']} 份资料")
    elif phase == "blocked" and state.get("parse_issues"):
        details.append(f"{len(state['parse_issues'])} 项资料问题待处理")
    return stage, " · ".join(details)


def updated_label(timestamp, now):
    updated = datetime.fromtimestamp(timestamp, tz=now.tzinfo)
    if updated.date() == now.date():
        return f"今天 {updated:%H:%M} 更新"
    if updated.date() == now.date() - timedelta(days=1):
        return f"昨天 {updated:%H:%M} 更新"
    return f"{updated:%Y-%m-%d %H:%M} 更新"


def workbench(owner, project_paths):
    entries = []
    for path in project_paths:
        state = app.read_project(path.parent)
        if state is None:
            continue
        try:
            updated = path.stat().st_mtime
        except FileNotFoundError:
            continue
        phase = state["phase"]
        priority = 0 if phase in WAITING else 1 if phase in app.JOBS else 2
        entries.append((priority, updated, path.parent.name, state))
    entries.sort(key=lambda entry: (entry[0], -entry[1]))

    try:
        local_timezone = ZoneInfo(st.context.timezone) if st.context.timezone else timezone.utc
    except (ValueError, ZoneInfoNotFoundError):
        local_timezone = timezone.utc
    now = datetime.now(local_timezone)

    with st.container(key="workbench", width="stretch", gap="small"):
        st.html(WORKBENCH_STYLE)
        with st.container(gap="xxsmall"):
            st.title("工作台", anchor=False)
            if entries:
                pending = sum(priority == 0 for priority, *_ in entries)
                st.caption(f"{len(entries)} 个项目 · {pending} 个待你处理")
        if not entries:
            st.info("还没有项目。新建项目后，上传资料即可开始整理书目。")
            return
        for _, updated, project_id, state in entries:
            with st.container(border=True, horizontal=True, horizontal_alignment="right",
                              vertical_alignment="center", gap="small", key=f"workbench-{project_id}"):
                stage, detail = workbench_status(state)
                detail_html = f"<span>{html.escape(detail)}</span>" if detail else ""
                st.html(
                    '<div class="workbench-project-copy">'
                    f'<h3>{html.escape(state["name"])}</h3>'
                    '<div class="workbench-project-status">'
                    f'<span class="workbench-project-stage">{html.escape(stage)}</span>{detail_html}</div>'
                    f'<p class="workbench-project-meta">{len(state["sources"])} 份资料 · '
                    f'{updated_label(updated, now)}</p></div>',
                    width="content",
                )
                with st.container(horizontal=True, horizontal_alignment="right", gap="xsmall", width="content"):
                    st.button(WORKBENCH_ACTIONS[state["phase"]], key=project_id, type="primary",
                              on_click=st.session_state.update, kwargs={"route": project_id})
                    if st.button("删除项目", key="delete-" + project_id, type="tertiary"):
                        delete_project_dialog(owner, project_id, state["name"])


def config_value(name):
    if name in os.environ:
        return os.environ[name]
    try:
        return str(st.secrets.get(name, ""))
    except (FileNotFoundError, KeyError):
        return ""


def shared_online():
    return not chatgpt.local_mode() and any(config_value(k) for k in
        ("RESEARCH_DATA_REPO", "RESEARCH_DATA_TOKEN", "RESEARCH_ACCESS_KEY"))


def shared_enabled():
    return chatgpt.local_mode() or shared_online()


@st.cache_resource
def open_library_host(data_root, repository="", token=""):
    remote = library_host.github_remote(data_root, repository, token) if repository else None
    deployment = library_host.LibraryHost(data_root, remote)
    deployment.open()
    return deployment


def shared_host():
    if chatgpt.local_mode():
        return open_library_host(str(app.data_root()))
    if not library_host.authorized(config_value("RESEARCH_ACCESS_KEY"), st.session_state.get("_library_access")):
        raise ValueError("未授权访问统一资料库")
    return open_library_host(str(app.data_root()), config_value("RESEARCH_DATA_REPO"), config_value("RESEARCH_DATA_TOKEN"))


def shared_root():
    return shared_host().root


def ensure_synced():
    try:
        deployment = shared_host()
        if deployment.has_local_changes():
            deployment.sync()
        if deployment.has_local_changes():
            raise library_sync.SyncError("concurrent local writes remain")
    except (library_sync.SyncError, OSError, Timeout, ValueError):
        st.error("本地事务已保存，但远端同步未完成；请重试同步。")
        return False
    return True


def sync_and_rerun(page=None):
    if page:
        st.session_state["route"] = page
    if ensure_synced():
        st.rerun()


def library_change(action, *args):
    try:
        action(*args)
    except (ValueError, OSError, Timeout) as exc:
        st.error(str(exc))
    else:
        sync_and_rerun()


def online_library_access():
    repository, token, secret = (config_value(k) for k in
        ("RESEARCH_DATA_REPO", "RESEARCH_DATA_TOKEN", "RESEARCH_ACCESS_KEY"))
    if not repository or not token or len(secret) < 24:
        st.error("在线统一资料库配置不完整：需要私有数据仓库、授权令牌和至少 24 字符的访问密钥。")
        return False
    if not library_host.authorized(secret, st.session_state.get("_library_access")):
        with st.form("library-access"):
            supplied = st.text_input("资料库访问密钥", type="password")
            if st.form_submit_button("进入工作台"):
                if library_host.authorized(secret, supplied):
                    st.session_state["_library_access"] = supplied
                    st.rerun()
                st.error("访问密钥无效。")
        return False
    try:
        deployment = shared_host()
        if deployment.has_local_changes():
            st.warning("有本地事务尚未同步至远端。")
            if st.button("重试同步", type="primary"):
                sync_and_rerun()
            return False
    except (library_sync.SyncError, OSError, Timeout, ValueError):
        st.error("在线资料库无法打开，请检查私有仓库、Git LFS 和授权配置。")
        return False
    return True


def shared_intake_page(owner):
    root = shared_root()
    batches = [p.parent for p in sorted((root / ".intake").glob("*/state.json"))
               if app.UUID.fullmatch(p.parent.name) and app.read_project(p.parent)["phase"] != "library_committed"]
    if batches:
        st.title("资料入库")
        for folder in batches:
            st.button("继续入库批次", key="resume-"+folder.name,
                      on_click=st.session_state.update, kwargs={"route": "intake/"+folder.name})
        return
    new_project(owner, intake=True)


def intake_batch_page(folder):
    state = active_project(folder)
    phase = state["phase"]
    st.title("资料入库")
    if phase == "library_committed":
        st.success("资料已入统一库。")
        if st.button("返回资料库", type="primary") and ensure_synced():
            try:
                library_ingest.finish_batch(shared_root(), folder)
            except (ValueError, OSError, Timeout) as exc:
                st.error(str(exc))
            else:
                st.session_state["route"] = "shared-library"
                st.rerun()
        return
    if phase == "evidence_review":
        _, _, atoms, _ = app.retrieve.read_publication(folder, state["catalog_run"], allow_selection=False)
        st.dataframe([{"信息": a["summary"], "来源": a["source"], "原文": a["quote"]}
                      for a in atoms.values()], hide_index=True, width="stretch")
        if st.button("确认入库", type="primary"):
            key = credential(state["provider"], folder)
            if state["provider"] == "deepseek" and not key:
                project_key_dialog(folder)
                return
            try:
                with st.spinner("正在评估全库增量并提交……"):
                    library_ingest.publish_batch(shared_root(), folder, app.job_generator(state, key, compact=False))
            except (ValueError, OSError, Timeout) as exc:
                st.error(str(exc).replace(key or "\\0", "[密钥已隐藏]"))
                return
            sync_and_rerun()
        return
    project_job_status(folder, state)
    if phase == "bibliography_review":
        bibliography_page(folder, state)
        extraction_form(folder, state)
    elif phase == "blocked":
        extraction_form(folder, state)


def shared_projects_page():
    root = shared_root()
    st.title("研究项目")
    with st.form("shared-new-project"):
        name = st.text_input("项目名称", max_chars=120)
        objective = st.text_area("研究问题")
        provider = st.selectbox("AI 服务", list(AI_LABELS) if chatgpt.local_mode() else ["deepseek"], format_func=AI_LABELS.get)
        if st.form_submit_button("创建研究项目", type="primary"):
            try:
                pid = library_projects.create(root, name, objective, provider=provider)
            except ValueError as exc:
                st.error(str(exc))
            else:
                sync_and_rerun("shared-project/" + pid)
    with closing(storage.open_library(root / "research.db")) as db:
        for row in library_projects.list_projects(db):
            with st.container(border=True):
                st.subheader(row["name"])
                st.text(row["objective"])
                st.button("打开研究项目", key="shared-open-" + row["id"],
                          on_click=st.session_state.update, kwargs={"route": "shared-project/" + row["id"]})


def shared_project_page(pid):
    root = shared_root()
    try:
        folder = library_projects.folder_for(root, pid)
        with closing(storage.open_library(root / "research.db")) as db:
            state = library_projects.read_state(db, pid)
        folder.mkdir(parents=True, exist_ok=True)
        if state.get("catalog_run") and not (folder / "output").is_dir():
            state = library_projects.restore_project(root, pid)
    except (ValueError, OSError, Timeout) as exc:
        st.error(str(exc))
        return
    st.title(state["name"])
    st.text(state["objective"])
    if state["provider"] == "chatgpt":
        chatgpt_connection("shared-" + pid)
    phase = state["phase"]
    tabs = ("研究选证", "信息综合", "情报分析")
    default = tabs[2] if phase.startswith("analysis_") or state.get("retry", "").startswith("analysis_") else (
        tabs[1] if phase in {"draft_review", "published"} or state.get("retry") in {"synthesis_queued", "publish_queued"} else tabs[0])
    views = st.tabs(tabs, default=default, on_change="rerun", key="shared-tabs-" + pid + "-" + phase)
    if views[0].open:
        with views[0]:
            query = st.text_input("研究范围关键词", help="留空表示全部已启用信息，AI 逐项选证。")
            confirmed = st.checkbox("确认研究范围")
            if st.button("开始选证", type="primary"):
                if not confirmed:
                    st.warning("请先确认研究范围。")
                else:
                    key = credential(state["provider"], folder)
                    if state["provider"] == "deepseek" and not key:
                        project_key_dialog(folder)
                    else:
                        try:
                            with st.spinner("正在逐项审查共享证据……"):
                                library_projects.select(root, pid, {"query": query}, "研究者确认范围",
                                    app.job_generator(state, key, compact=False))
                        except (ValueError, OSError, Timeout) as exc:
                            st.error(str(exc).replace(key or "\\0", "[密钥已隐藏]"))
                        else:
                            sync_and_rerun()
            if run := state.get("catalog_run"):
                _, audit, atoms, _ = library_projects.read_selection(root, pid, run)
                st.caption(f"已选入 {len(atoms)} 条冻结证据")
                st.dataframe([{"信息": a["summary"], "原文": a["quote"], "来源": a["source"]}
                              for a in atoms.values()], hide_index=True, width="stretch")
                report = folder / "output" / run / "report.html"
                st.download_button("下载选证报告", report.read_bytes, file_name="selection.html", mime="text/html")
    if views[1].open:
        with views[1]:
            if not state.get("catalog_run"):
                st.info("请先完成研究选证。")
            elif phase == "draft_review":
                draft_view(folder, state)
            elif phase == "blocked" and state.get("retry") in {"synthesis_queued", "publish_queued"}:
                project_job_status(folder, state)
                if st.button("继续此运行"):
                    transition(folder, state, state["retry"], error=None)
                if st.button("返回冻结证据"):
                    transition(folder, state, "evidence_review", error=None)
            elif phase in {"evidence_review", "published", "analysis_published"}:
                synthesis_setup_form(folder, state)
            if state["history"] and phase != "draft_review":
                historical = st.selectbox("已交付运行", state["history"], index=len(state["history"])-1,
                                          format_func=lambda row: row["synth_run"])
                draft_view(folder, dict(state, **historical), published=True)
    if views[2].open:
        with views[2]:
            analysis_page(folder, state)


def shared_catalog_page(page):
    root = shared_root()
    with closing(storage.open_library(root / "research.db")) as db:
        st.title("资料库" if page == "shared-library" else "信息检索")
        sql = ("SELECT s.hash,s.path,coalesce(nullif(json_extract(s.metadata,'$.bibliography.title.value'),''),"
               "nullif(json_extract(s.metadata,'$.label'),''),s.path),d.current_hash=s.hash "
               "FROM source_versions s JOIN sources d ON d.id=s.source_id")
        if page == "shared-search":
            sql += " WHERE d.current_hash=s.hash"
        sources = db.execute(sql + " ORDER BY s.path").fetchall()
        if page == "shared-library":
            if not sources:
                st.info("尚无已验收资料。")
                return
            digest, relative, title, active = st.selectbox("资料版本", sources, format_func=lambda row: row[2])
            st.caption("已启用" if active else "已停用")
            source_id, _, metadata = library_admin.source_version(db, digest)
            path = app.common.safe_path(root / relative)
            if app.common.file_digest(path)[0] != digest:
                st.error("原件校验失败。")
                return
            st.download_button("下载原件", path.read_bytes, file_name=metadata.get("label", path.name))
            st.dataframe([{"字段": LABELS.get(k, k), "内容": v.get("value", "")}
                          for k, v in metadata.get("bibliography", {}).items()],
                         hide_index=True, width="stretch")
            with st.expander("修订资料信息"):
                with st.form("book-revision-" + digest):
                    types = list(SOURCE_FORMS)
                    source_type = st.selectbox("资料类型", types,
                        index=types.index(metadata.get("source_type", "other")) if metadata.get("source_type") in types else types.index("other"),
                        format_func=lambda k: SOURCE_FORMS[k][0])
                    fields = metadata.get("bibliography", {})
                    values = {k: st.text_input(LABELS.get(k, k), value=fields.get(k, {}).get("value", ""))
                              for k in host.FIELDS}
                    reason = st.text_input("书目修订依据")
                    if st.form_submit_button("保存书目"):
                        library_change(library_admin.update_book, db, digest, values, source_type, reason)
            with st.form("source-availability-" + digest):
                confirmed = st.checkbox("确认改变启用状态，已冻结的研究不受影响")
                if st.form_submit_button("停用资料" if active else "重新启用资料"):
                    if confirmed:
                        library_change(library_admin.set_source_active, db, source_id, None if active else digest)
                    else:
                        st.warning("请先确认。")
            return
        query = st.text_input("搜索信息")
        names = {path: title for _, path, title, _ in sources}
        source = st.selectbox("资料来源", [None, *names], format_func=lambda p: names.get(p, "全部"))
        category = st.text_input("信息分类", help="留空表示全部分类")
        labels = app.increments.LABELS
        relation = st.selectbox("增量关系", [None, *labels], format_func=lambda r: labels.get(r, "全部"))
        page_number = int(st.number_input("页码", min_value=1, value=1, step=1))
        rows = search.query_library(db, query=query, source=source, category=category or "全部",
                                    relation=relation, limit=100, offset=(page_number-1)*100)
        if not rows:
            st.info("没有匹配的信息。")
            return
        deltas = {v: json.loads(payload) for v, payload in db.execute(
            "SELECT target_hash,payload FROM increments WHERE target_hash IN (" +
            ",".join("?" for _ in rows) + ")", [v for v, _ in rows])}
        results = []
        for version, atom in rows:
            delta = deltas.get(version, {})
            results.append({"信息": atom["summary"], "分类": atom.get("information_type", ""),
                            "来源": names.get(atom["source"], atom["source"]), "原文": atom["quote"],
                            "增量关系": labels.get(delta.get("relation", "pending"), "待判断"),
                            "新增内容": delta.get("increment", "")})
        st.dataframe(results, hide_index=True, width="stretch")
        with st.expander("信息管理与核验"):
            by_version = dict(rows)
            version = st.selectbox("待管理信息", list(by_version),
                                   format_func=lambda v: by_version[v]["summary"])
            atom = by_version[version]
            st.text(atom["quote"])
            with st.form("revise-" + version):
                summary = st.text_area("信息摘要", atom["summary"])
                reason = st.text_input("修订依据")
                if st.form_submit_button("保存修订"):
                    library_change(library_admin.revise_atom, db, version, {"summary": summary}, reason)
            with st.form("withdraw-" + version):
                reason = st.text_input("撤回依据")
                confirmed = st.checkbox("确认撤回当前信息，保留历史版本")
                if st.form_submit_button("撤回信息"):
                    if confirmed:
                        library_change(library_admin.withdraw_atom, db, version, reason)
                    else:
                        st.warning("请先确认。")
            related = [v for v in by_version if v != version]
            label = lambda v: by_version[v]["summary"] + " · " + names.get(by_version[v]["source"], by_version[v]["source"])
            with st.form("verify-" + version):
                status = st.selectbox("核验结果", list(VERIFICATION_LABELS), format_func=VERIFICATION_LABELS.get)
                supporting = st.multiselect("支持信息（本页）", related, format_func=label)
                contradicting = st.multiselect("反驳信息（本页）", related, format_func=label)
                reason = st.text_area("核验依据")
                if st.form_submit_button("保存核验"):
                    library_change(library_admin.record_verification, db, version, status, supporting, contradicting, reason)
            with st.form("origin-" + version):
                members = st.multiselect("同源信息（本页）", list(by_version), default=[version], format_func=label)
                reference = st.text_input("明确原始出处")
                retract = st.checkbox("撤回所选同源关联")
                reason = st.text_area("同源判断依据")
                if st.form_submit_button("保存同源记录"):
                    library_change(library_admin.record_origin, db, members, None if retract else reference, reason)


if shared_online() and not online_library_access():
    st.stop()

owner = owner_identity()
sidebar()
if in_project and st.session_state.get("last_route") != route:
    # Reapply the entry preference when the browser remembers a manually expanded sidebar.
    st.html("""
    <script>
    requestAnimationFrame(() => {
        const button = document.querySelector('[data-testid="stSidebarCollapseButton"] button[aria-expanded="true"]');
        if (button) button.click();
    });
    </script>
    """, unsafe_allow_javascript=True)
st.session_state["last_route"] = route

if route == "welcome":
    welcome_page()
elif route == "shared-intake" and shared_enabled():
    shared_intake_page(owner)
elif route.startswith("intake/") and shared_enabled() and app.UUID.fullmatch(route[7:]):
    intake_batch_page(shared_root() / ".intake" / route[7:])
elif route == "shared-projects" and shared_enabled():
    shared_projects_page()
elif route.startswith("shared-project/") and shared_enabled() and app.UUID.fullmatch(route[15:]):
    shared_project_page(route[15:])
elif route in {"shared-library", "shared-search"} and shared_enabled():
    shared_catalog_page(route)
elif shared_online():
    shared_projects_page()
elif route in {"new", "setup"}:
    new_project(owner)
else:
    project_paths = app.projects(owner)
    project_id = route.removeprefix("settings/")
    project_folder = next((path.parent for path in project_paths if path.parent.name == project_id), None)
    if project_folder:
        project_page(owner, project_folder)
    else:
        workbench(owner, project_paths)
