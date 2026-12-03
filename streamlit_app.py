"""金轩写作的 Streamlit 界面。"""
from base64 import b64encode
import html
import io
import re
import sys
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

import streamlit as st
from filelock import Timeout

from research_app import chatgpt, host
from research_app import workflow as app

st.set_page_config(page_title="金轩写作", layout="wide")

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
.st-key-welcome-actions { align-self: center; margin-top: .55rem; }
.st-key-welcome-actions [data-testid="stHorizontalBlock"] { justify-content: center; }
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
    "local_import_queued": "AI 正在提取资料信息",
    "bibliography_queued": "AI 正在提取资料信息",
    "bibliography_review": "信息核对",
    "retrieve_queued": "正在检索并校验证据",
    "evidence_review": "待复核证据",
    "synthesis_queued": "正在生成并校验综合稿",
    "draft_review": "待复核综合稿",
    "publish_queued": "正在生成交付文件",
    "published": "已交付",
    "blocked": "运行受阻",
}
WAITING = {"bibliography_review", "evidence_review", "draft_review", "blocked"}
METHODS = {"thematic": "按主题", "chronological": "按时间", "comparative": "比较",
           "viewpoint": "观点", "mechanism": "机制", "theoretical": "理论"}
AI_LABELS = {"deepseek": "DeepSeek API", "chatgpt": "OpenAI · ChatGPT 订阅"}
FEATURE_TABS = ("资料搜索", "信息综合", "主题研究", "文稿写作")


@st.cache_resource
def background_worker():
    return app.BackgroundWorker()


def project_provider(state):
    return state.get("provider", "deepseek") if chatgpt.local_mode() else "deepseek"


def valid_key(key):
    return bool(key) and all(33 <= ord(char) <= 126 for char in key)


def credential_secret():
    if chatgpt.local_mode() and sys.platform == "win32":
        return None
    try:
        secret = st.secrets["auth"]["cookie_secret"]
    except (FileNotFoundError, KeyError):
        raise ValueError("服务器尚未配置项目密钥保护，请联系管理员。") from None
    if not isinstance(secret, str) or not secret.strip():
        raise ValueError("服务器尚未配置项目密钥保护，请联系管理员。")
    return secret


def credential(provider, folder):
    if provider == "deepseek":
        try:
            secret = credential_secret()
            key = app.read_project_key(folder, secret)
            if key:
                return key
            legacy_keys = st.session_state.get("project_keys", {})
            key = legacy_keys.get(folder.name)
            if key:
                key = app.save_project_key(folder, key, secret, only_if_missing=True)
                del legacy_keys[folder.name]
            return key
        except (ValueError, OSError, Timeout):
            return None


def allow_submission(provider, key=None):
    if provider == "chatgpt":
        try:
            chatgpt.check_login()
        except ValueError as exc:
            st.warning(str(exc))
            return False
    elif not key:
        st.warning("请填写项目的 DeepSeek API Key。")
        return False
    return True


def chatgpt_connection(location):
    st.caption("通过本机 Codex CLI 使用 ChatGPT 订阅。")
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
    if chatgpt.local_mode():
        return "local-dev"
    if not st.user.is_logged_in:
        welcome_page(signed_out=True)
        st.stop()
    if not st.user.get("sub"):
        st.error("登录服务未提供账号标识")
        st.stop()
    identity = f"{st.user.get('iss', 'configured-provider')}:{st.user['sub']}"
    return identity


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
                      width="stretch", on_click=lambda: st.session_state.update(route="new"))
        if not chatgpt.local_mode():
            st.button("退出登录", type="tertiary", icon=":material/logout:", on_click=st.logout)


def transition(folder, state, phase, **changes):
    provider = project_provider(state)
    key = credential(provider, folder)
    if phase in app.AI_JOBS:
        if provider == "deepseek" and not key:
            project_key_dialog(folder)
            return
        if not allow_submission(provider, key):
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


@st.fragment(run_every=3)
def live_status(folder, key):
    state = active_project(folder)
    if state["phase"] not in app.JOBS:
        st.rerun()
    background_worker().submit(folder, key, state["revision"])
    st.info(PHASES[state["phase"]])
    if state["phase"] in {"bibliography_queued", "local_import_queued"}:
        st.progress(len(state["books"]) / len(state["sources"]),
                    text=f"已处理 {len(state['books'])} / {len(state['sources'])} 份资料")
    elif state["phase"] == "retrieve_queued" and state.get("progress", {}).get("total"):
        counts = state["progress"]
        st.progress(counts["done"] / counts["total"],
                    text=f"已验收 {counts['done']} / {counts['total']} 份资料")


def upload_materials(key, label="上传资料"):
    upload_mode = st.radio("上传方式", ("文件", "文件夹"), horizontal=True, key=f"{key}-upload-mode")
    directory = upload_mode == "文件夹"
    return st.file_uploader(label, type=list(app.FORMATS), accept_multiple_files="directory" if directory else True,
                            key=f"{key}-folder" if directory else f"{key}-files",
                            help="支持 DOCX、PDF、HTML、TXT、XLSX、CSV。"
                                 "每份最多 20 MiB，每个项目最多 20 份、共 60 MiB。")


def new_project(owner):
    st.header("新建项目")
    with st.container(border=True, key="new-project"):
        name = st.text_input("项目名称", max_chars=120)
        files = upload_materials("project")
        provider = "deepseek"
        if chatgpt.local_mode():
            provider = st.selectbox("项目 AI 服务", list(AI_LABELS), format_func=AI_LABELS.get,
                                    key="new-ai-provider")
        else:
            st.caption("项目 AI 服务 · DeepSeek API")
        project_key = ""
        if provider == "chatgpt":
            chatgpt_connection("new")
        with st.form("initialize-project", border=False):
            if provider == "deepseek":
                project_key = st.text_input("项目 DeepSeek API Key", type="password", max_chars=256).strip()
            initialize = st.form_submit_button("初始化项目", type="primary")
    if initialize:
        errors = app.project_input_errors(name, files)
        if project_key and not valid_key(project_key):
            errors.append("请输入有效的 DeepSeek API Key。")
        if errors:
            for error in errors:
                st.error(error)
            return
        key = project_key or None
        if not allow_submission(provider, key):
            return
        try:
            secret = credential_secret() if key else None
            folder = app.create(owner, name, [(file.name, file.getvalue()) for file in files],
                                online=True, provider=provider, api_key=key, credential_secret=secret)
        except (ValueError, OSError, Timeout) as exc:
            st.error(str(exc))
            return
        background_worker().submit(folder, key, revision=0)
        st.session_state["route"] = folder.name
        st.rerun()


def project_settings(folder):
    state = active_project(folder)
    provider = project_provider(state)
    key = credential(provider, folder)
    st.title("项目设置")
    st.subheader(state["name"])
    with st.container(border=True):
        with st.expander(f"已上传资料（{len(state['sources'])} 份）"):
            st.text("\n".join(row["label"] for row in state["sources"]))
        files = upload_materials(f"supplement-{folder.name}", "补充资料")
        if provider == "chatgpt":
            chatgpt_connection("settings-" + folder.name)
        st.caption("保存后回到信息核对，需要重新确认研究范围并运行检索和综合。已交付成果保留。")
    with st.container(horizontal=True):
        submit = st.button("保存补充资料", type="primary")
        cancel = st.button("取消")
    if submit:
        if not files:
            st.error("请上传需要补充的资料")
            return
        if provider == "deepseek" and not key:
            st.info("此项目没有可用的已保存连接。请连接一次，之后本项目会自动复用。")
            project_key_dialog(folder)
            return
        if not allow_submission(provider, key):
            return
        try:
            app.append_sources(folder, state["revision"], [(file.name, file.getvalue()) for file in files])
        except Timeout:
            st.warning("后台正在处理此项目，请稍后再保存补充资料。")
            return
        except (ValueError, OSError) as exc:
            st.error(str(exc))
            return
    if submit or cancel:
        st.session_state["route"] = folder.name
        st.rerun()


def visuals(folder, state, source, *, inline=False):
    if not source.endswith(".docx"):
        return
    items = app.ingest.images((folder / source).read_bytes())
    if not items:
        return
    saved = {entry["location"]: entry for entry in state["adapters"].get(source, {}).get("images", [])}
    with (st.container() if inline else st.expander("原图核对与转录")):
        key = f"{folder.name}-{source}-{state['revision']}"
        with st.form("visual-" + key):
            entries = []
            pages = st.tabs([f"图片 {index + 1}" for index in range(len(items))])
            for index, (meta, raw) in enumerate(items):
                with pages[index]:
                    earlier = saved.get(meta["location"], {})
                    try:
                        st.image(raw, width="stretch")
                    except Exception:
                        st.warning("浏览器无法预览此图，请从原件打开核对。")
                    text = st.text_area("转录（保留表头、行列及单位）",
                                        value=earlier.get("text", ""), key=f"{key}-text-{index}").strip()
                    skipped = st.checkbox("已核对，该图无需录入", key=f"{key}-empty-{index}",
                                          value=earlier.get("status") == "no_research_text")
                    if bool(text) == skipped:
                        continue
                    status = "no_research_text" if skipped else "transcribed"
                    if (earlier.get("media_hash") == meta["media_hash"] and earlier.get("status") == status
                            and earlier.get("text", "") == text):
                        entries.append(earlier)
                        continue
                    entry = {field: meta[field] for field in ("location", "media_hash")}
                    note = "用户已确认该图无需录入" if skipped else "用户已提交图片转录"
                    entry.update(method="visual_transcription", review_note=note, status=status)
                    if text:
                        entry["text"] = text
                    entries.append(entry)
            if st.form_submit_button("保存图片核对结果", type="primary", width="stretch"):
                if len(entries) != len(items):
                    st.warning("请为每张图片填写转录，或留空并勾选「已核对，该图无需录入」。")
                    return
                digest = next(row["hash"] for row in state["sources"] if row["source"] == source)
                adapters = state["adapters"] | {source: {"source_hash": digest, "images": entries}}
                transition(folder, state, state["phase"], adapters=adapters)


def bibliography_page(folder, state):
    st.subheader("信息核对")
    st.caption("管理项目资料，提取并核验书目信息，为研究提供可靠依据。")
    source_names = {row["source"]: row["label"] for row in state["sources"]}
    if not source_names:
        st.warning("当前项目没有资料。")
        return

    def source_label(source):
        book = state["books"][source]
        review = ("自动确认" if book.get("auto_confirmed") else
                  "已确认" if book.get("confirmed") else "书目待确认")
        return f"{source_names[source]} · {review}"

    with st.container(key="bibliography-workspace"):
        st.html("""<style>
        .st-key-bibliography-workspace [data-testid="stRadio"] label {
            align-items: flex-start;
            padding: .5rem .65rem;
            border-radius: .4rem;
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
        </style>""")
        files, original, metadata = st.columns([1.2, 2.75, 2.05], gap="medium")
        with files, st.container(border=True):
            st.markdown(f"#### 项目资料（{len(source_names)}）")
            source = st.radio("选择资料", list(source_names), format_func=source_label,
                              key=f"bibliography-source-{folder.name}", label_visibility="collapsed")
        book = state["books"][source]
        key = f"{folder.name}-{source}-{state['revision']}"
        with original, st.container(border=True):
            st.markdown("#### 图片核对")
            document = app.parsed_upload(folder, source, state["adapters"].get(source))
            pending_images = sum(not item["resolved"] for item in document["visuals"])
            if pending_images:
                st.caption(f"{pending_images} 张图片待核对")
            elif document["parse_status"] == "failed" and not document["visuals"]:
                st.warning("无法读取正文，请下载并检查原件。")
            elif document["issues"]:
                status = "图片已核对，仍有内容待复核" if document["visuals"] else "部分内容待复核"
                st.caption(status)
            elif document["visuals"]:
                st.caption("图片已全部核对")
            else:
                st.caption("正文已解析")
            if document["visuals"]:
                visuals(folder, state, source, inline=True)
            else:
                with st.expander("查看原文"):
                    if document["chunks"]:
                        chunk = st.selectbox("原文位置", document["chunks"],
                                             format_func=lambda row: row["location"], key="preview-" + key)
                        st.text(chunk["text"])
                    else:
                        st.caption("暂无可读正文。")
                    st.download_button("下载原件", (folder / source).read_bytes(), file_name=source_names[source],
                                       key="original-" + key)
                if document["issues"]:
                    with st.expander("技术详情"):
                        for issue in document["issues"]:
                            st.text(issue)
        with metadata, st.container(border=True):
            st.markdown("#### 资料信息核对")
            if book["note"]:
                note = book["note"]
                if note == "没有足够的 DOI 或标题用于匹配":
                    note = "缺少标题或 DOI，暂未联网匹配，可手动填写。"
                st.caption(note)
            candidates = book["candidates"]
            selected = None
            if candidates:
                selected = st.selectbox("联网候选", [None, *range(len(candidates))],
                                        format_func=lambda index: "保留当前书目" if index is None else
                                        (candidates[index]["fields"].get("title", "书目") + " · " +
                                         candidates[index]["source"]), key="candidate-" + key)
            candidate = candidates[selected] if selected is not None else None
            if candidate:
                st.caption(f"查询时间 {candidate['checked']}")
                st.link_button("查看候选来源", candidate["source"])
                if candidate["conflicts"]:
                    st.caption("请核对与原件不一致的字段：" + "、".join(LABELS[field] for field in candidate["conflicts"]))
            initial = {field: row.copy() for field, row in book["fields"].items()}
            if candidate:
                for field, value in candidate["fields"].items():
                    if field not in initial or initial[field]["value"] != value:
                        initial[field] = dict(value=value, status="人工选择联网候选",
                                              source=candidate["source"], checked=candidate["checked"])
            confirmed_type = book.get("source_type")
            default_type = confirmed_type if confirmed_type in SOURCE_FORMS else "other"
            source_tabs = st.tabs([form[0] for form in SOURCE_FORMS.values()], default=SOURCE_FORMS[default_type][0],
                                  key="source-type-" + key)
            for source_type, tab in zip(SOURCE_FORMS, source_tabs, strict=True):
                _, primary_fields, other_fields, labels = SOURCE_FORMS[source_type]
                with tab, st.form(f"book-{key}-{selected}-{source_type}"):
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
                    st.caption("未知字段可留空。")
                    if st.form_submit_button("确认资料信息", type="primary", width="stretch"):
                        shown_fields = {*primary_fields, *other_fields}
                        updated = {field: row for field, row in book["fields"].items() if field not in shown_fields}
                        confirmed = dict(book, fields=updated | values, source_type=source_type,
                                         confirmed=True, auto_confirmed=False)
                        transition(folder, state, state["phase"], books=state["books"] | {source: confirmed})
    st.subheader("研究范围")
    with st.form("scope-" + folder.name):
        subject = st.text_input("主题", value=state.get("scope", {}).get("subject", state["name"]))
        geography = st.text_input("地域 / 对象")
        period = st.text_input("期间")
        dimensions = st.text_area("研究维度（每行一项）")
        include = st.text_area("纳入范围（每行一项）")
        exclude = st.text_area("排除范围（每行一项）")
        objective = st.text_area("综合目标与用途")
        language = st.selectbox("输出语言", ["zh-CN", "en"], format_func={"zh-CN": "中文", "en": "English"}.get)
        methods = st.multiselect("综合方法", list(METHODS), default=["thematic"], format_func=METHODS.get)
        if st.form_submit_button("确认范围并开始检索", type="primary",
                                 disabled=not all(book.get("confirmed") for book in state["books"].values())):
            lines = lambda value: [line.strip() for line in value.splitlines() if line.strip()]
            scope = dict(subject=subject, geography=geography, period=period, dimensions=lines(dimensions),
                         include=lines(include), exclude=lines(exclude), relation_policy="source_explicit",
                         context_policy="necessary_only", dependency="document_local")
            try:
                scope = app.retrieve.normalized_contract(scope)
                task = app.synthesize.task_config(dict(objective=objective.strip(), language=language,
                    methods=methods, scope_confirmation="研究者确认本项目授权资料与主题范围：" + subject))
            except ValueError as exc:
                st.error(f"请填写完整的研究范围和综合任务。{exc}")
            else:
                transition(folder, state, "retrieve_queued", retrieve_run=uuid4().hex,
                           scope=scope, task=task, frozen_books=state["books"], feedback=[],
                           correct=[], progress=None, parse_issues=[])


def show_quote(row, chunks, label=None):
    st.caption(f"{label or row['source']} · {row['location']}")
    block = chunks.get(row["chunk_id"])
    if not block:
        st.text(row["quote"])
        return
    text, start = block["text"], row["quote_start"]
    end = start + len(row["quote"])
    markup = html.escape(text[:start]) + "<mark>" + html.escape(text[start:end]) + "</mark>"
    st.html('<p style="white-space:pre-wrap;overflow-wrap:anywhere">' +
            markup + html.escape(text[end:]) + '</p>')


def review_evidence(folder, state):
    records = app.evidence_view(folder, state)
    evidence = [(job, row) for job, _, bundle in records for row in bundle["evidence"]]
    chunks = {chunk["chunk_id"]: chunk for _, doc, _ in records for chunk in doc["chunks"]}
    reviews = {row["chunk_id"]: row for _, _, bundle in records for row in bundle["reviews"]}
    labels = {row["source"]: row["label"] for row in state["sources"]}
    st.subheader("复核证据")
    st.caption(f"已验收 {len(records)} 份资料，{len(evidence)} 条证据 · 同上下文复查 · 来源未独立核查")
    left, right = st.columns([2, 3])
    selected = None
    with left:
        query = st.text_input("搜索证据")
        source = st.selectbox("来源", [None, *labels], format_func=lambda value: labels.get(value, "全部"))
        category = st.selectbox("分类", ["全部", *sorted({row["information_type"] for _, row in evidence})])
        disputed = st.checkbox("仅显示两轮有分歧的证据")
        rows = [(job, row) for job, row in evidence
                if (not source or row["source"] == source)
                and (category == "全部" or row["information_type"] == category)
                and query.casefold() in (row["summary"] + row["quote"]).casefold()
                and (not disputed or reviews[row["chunk_id"]]["first_pass"]["candidates"] !=
                     reviews[row["chunk_id"]]["second_pass"]["candidates"])]
        if rows:
            selected = st.selectbox("证据", rows, format_func=lambda pair: pair[1]["summary"])
        else:
            st.info("没有符合当前条件的证据。")
    with right:
        if selected:
            job, row = selected
            show_quote(row, chunks, labels[row["source"]])
            record = reviews[row["chunk_id"]]
            for phase, label in (("first_pass", "首轮"), ("second_pass", "第二轮")):
                st.text(f"{label}：{record[phase]['reason']}")
            if record.get("resolution"):
                st.text(record["resolution"])
            if row.get("value_literal"):
                st.text(f"数值锚点：{row['value_literal']}")
            if record.get("numeric_dispositions"):
                with st.expander("数值处置"):
                    st.json(record["numeric_dispositions"])
            with st.form("return-evidence-" + row["id"]):
                feedback = st.text_area("修订意见")
                if st.form_submit_button("退回此证据"):
                    if not feedback.strip():
                        st.warning("请填写修订意见。")
                    else:
                        note = {"evidence": row["id"], "source": row["source"], "note": feedback.strip()}
                        transition(folder, state, "retrieve_queued", retrieve_run=uuid4().hex,
                                   correct=[job["key"]], feedback=state["feedback"] + [note],
                                   progress=None, parse_issues=[])
    with st.expander("逐块复查与数值处置"):
        if reviews:
            chunk_id = st.selectbox("检查原文块", list(reviews), format_func=lambda cid: chunks[cid]["location"])
            st.text(chunks[chunk_id]["text"])
            review = reviews[chunk_id]
            st.text(f"首轮：{review['first_pass']['reason']}")
            st.text(f"第二轮：{review['second_pass']['reason']}")
            if review.get("resolution"):
                st.text(review["resolution"])
            if review.get("numeric_dispositions"):
                st.json(review["numeric_dispositions"])
    if st.button("确认并开始综合", type="primary"):
        transition(folder, state, "synthesis_queued", synth_run=uuid4().hex)


def draft_view(folder, state, published=False):
    run = state["synth_run"]
    final, work = app.common.run_paths(folder, run, "synthesize")
    retrieval = state["retrieve_run"]
    _, _, by_id, _ = app.retrieve.read_publication(folder, retrieval)
    view = app.read((final / "synthesis.json") if published else (work / "candidate.json"))
    if published:
        st.subheader("综合成果")
        st.caption(f"验收 {view['audit']['status']} · 来源未独立核查 · Run {run}")
        text = (final / "synthesis.md").read_text(encoding="utf-8")
    else:
        st.subheader("复核综合稿")
        st.caption("候选稿 · 来源未独立核查")
        text = (work / "candidate.md").read_text(encoding="utf-8")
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
                chunks = {chunk["chunk_id"]: chunk for _, doc, _ in app.evidence_view(folder, state)
                          for chunk in doc["chunks"]}
                show_quote(by_id[eid], chunks, labels.get(by_id[eid]["source"]))
    if not published:
        with st.form("return-draft-" + run):
            note = st.text_area("修订意见")
            if st.form_submit_button("退回综合稿"):
                if not note.strip():
                    st.warning("请填写修订意见。")
                else:
                    transition(folder, state, "synthesis_queued", synth_run=uuid4().hex,
                               feedback=state["feedback"] + [{"paragraph": paragraph, "note": note.strip()}])
        if st.button("确认交付", type="primary"):
            transition(folder, state, "publish_queued")
        return
    with st.expander("验收详情与下载", expanded=True):
        st.json(view["audit"])
        st.download_button("下载综合 HTML", (final / "synthesis.html").read_bytes(),
                           "synthesis.html", mime="text/html")
        st.download_button("下载综合 Markdown", (final / "synthesis.md").read_bytes(), "synthesis.md")
        st.download_button("下载综合 JSON", (final / "synthesis.json").read_bytes(), "synthesis.json")
        evidence_dir = folder / "output" / retrieval
        if not (evidence_dir / "attachments").exists():
            st.download_button("下载证据报告", (evidence_dir / "report.html").read_bytes(),
                               "report.html", mime="text/html")
        archive = io.BytesIO()
        with ZipFile(archive, "w", ZIP_DEFLATED) as zip_file:
            for path in evidence_dir.rglob("*"):
                if path.is_file():
                    zip_file.write(path, path.relative_to(evidence_dir))
        st.download_button("下载证据报告、附件与审计", archive.getvalue(), "retrieval.zip")
    objective = st.text_area("沿用已冻结证据发起综合", value=state["task"]["objective"],
                             key="reuse-objective-" + run)
    if st.button("发起新综合", disabled=state["phase"] != "published" or not objective.strip()):
        transition(folder, state, "synthesis_queued", synth_run=uuid4().hex,
                   task=state["task"] | {"objective": objective.strip()}, feedback=[])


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
            st.info("补充资料已保存。连接 DeepSeek 后，AI 会提取资料信息。")
        if st.button("输入 DeepSeek API Key 以继续任务"):
            project_key_dialog(folder)
    elif phase in app.JOBS:
        live_status(folder, key)
    elif phase == "blocked":
        st.error(state["error"])
        if provider == "deepseek" and state.get("retry") in app.AI_JOBS:
            if st.button("更新 DeepSeek API Key"):
                project_key_dialog(folder)


def project_page(folder):
    state = active_project(folder)
    phase = state["phase"]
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
    tabs = st.tabs([*FEATURE_TABS, "文稿校对"], default=active,
                   key=f"tabs-{folder.name}-{phase}")
    for index, message in ((2, "研究问题与资料线索"), (3, "正式文稿编写与导出"),
                           (4, "文稿文字校验与事实核查")):
        with tabs[index]:
            st.info(f"{message}尚未开放。")
    with tabs[0]:
        if st.button("返回项目设置", key="settings-" + folder.name):
            st.session_state["route"] = "settings/" + folder.name
            st.rerun()
        if active == search_tab:
            project_job_status(folder, state)
        if phase == "bibliography_review":
            bibliography_page(folder, state)
        elif phase == "evidence_review":
            review_evidence(folder, state)
        elif phase == "blocked" and active == search_tab:
            if state.get("parse_issues"):
                labels = {row["source"]: row["label"] for row in state["sources"]}
                for issue in state["parse_issues"]:
                    st.text(f"{labels[issue['source']]} · {issue['reason']}")
                    if issue["source"].endswith(".docx") and state["books"][issue["source"]]["parse_status"] != "failed":
                        visuals(folder, state, issue["source"])
                if st.button("按当前图表核对新建检索运行"):
                    transition(folder, state, "retrieve_queued", retrieve_run=uuid4().hex,
                               correct=[], parse_issues=[], progress=None)
            elif st.button("继续此运行"):
                transition(folder, state, state["retry"], error=None)
        elif phase not in app.JOBS:
            st.caption("证据已确认。可在「信息综合」中通过引用查回原文。")
    with tabs[1]:
        if active == synthesis_tab:
            project_job_status(folder, state)
        if phase == "draft_review":
            draft_view(folder, state)
        elif phase == "blocked" and active == synthesis_tab:
            if st.button("继续此运行"):
                transition(folder, state, state["retry"], error=None)
        elif not state["history"] and active != synthesis_tab:
            st.info("确认检索证据后开始综合。")
        if state["history"]:
            history = st.selectbox("已交付运行", state["history"],
                                   index=len(state["history"]) - 1,
                                   format_func=lambda row: row["synth_run"])
            historical_view = dict(state, **history)
            if phase != "draft_review":
                draft_view(folder, historical_view, published=True)


@st.dialog("删除项目")
def delete_project_dialog(owner, project_id, name):
    st.text(name)
    st.write("删除后将清除该项目的资料、核对记录和已交付成果，且无法恢复。")
    with st.container(horizontal=True):
        confirm = st.button("确认删除项目", type="primary")
        cancel = st.button("取消")
    if confirm:
        try:
            app.delete_project(owner, project_id)
        except Timeout:
            st.warning("项目正在处理，请稍后再删除。")
            return
        except OSError:
            st.error("删除未完成。请关闭占用项目文件的程序后重试。")
            return
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state.get("project_keys", {}).pop(project_id, None)
    if confirm or cancel:
        st.rerun()


def welcome_page(signed_out=False):
    descriptions = (
        "在上传的文档、网页文件和表格中查找相关资料，定位原文，并辅助核对书目信息。",
        "归并不同来源的证据，比较一致与分歧之处，形成可追溯原文的综合材料。",
        "深入挖掘综合性材料，辅助发现新的研究方向并补充相关资料。",
        "辅助生成最终文稿，并自动完成事实和文字校验。",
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
        if signed_out:
            with st.container(key="welcome-actions", horizontal=True, horizontal_alignment="center"):
                st.button("登录", type="primary", on_click=st.login)
        st.html('<p class="welcome-developers">中国驻阿联酋大使馆经商处 | 国家信息中心</p>'
                f'<img class="welcome-art" src="{artwork}" alt="" width="1440" height="480">')


owner = owner_identity()
route = st.session_state.setdefault("route", "welcome")
sidebar()

if route == "welcome":
    welcome_page()
elif route == "new":
    new_project(owner)
else:
    project_paths = app.projects(owner)
    project_id = route.removeprefix("settings/")
    project_folder = next((path.parent for path in project_paths if path.parent.name == project_id), None)
    if project_folder and route.startswith("settings/"):
        project_settings(project_folder)
    elif project_folder:
        project_page(project_folder)
    else:
        st.title("研究工作台")
        entries = []
        for path in project_paths:
            state = app.read_project(path.parent)
            if state is not None:
                entries.append((path, state))
        if not entries:
            st.info("新建一个项目，上传资料并开始整理书目。")
        else:
            entries.sort(key=lambda pair: pair[1]["phase"] not in WAITING)
            for path, state in entries:
                content, action = st.columns([4, 2])
                project_id = path.parent.name
                with content:
                    st.subheader(state["name"])
                    st.caption(PHASES[state["phase"]])
                with action, st.container(horizontal=True, horizontal_alignment="right"):
                    label = "继续处理" if state["phase"] in WAITING else "查看项目"
                    if st.button(label, key=project_id):
                        st.session_state["route"] = project_id
                        st.rerun()
                    if st.button("删除项目", key="delete-" + project_id, type="primary"):
                        delete_project_dialog(owner, project_id, state["name"])
