"""Structured analysis stage."""
from pathlib import Path

from research_core import analyze
from research_core import common
from research_core import ingest
from research_app import calls, chatgpt, host, intake
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod

ROOT = Path(__file__).resolve().parents[2]
ANALYSIS_ROOT = ROOT / "skills/research-analyze"


WEB_ISSUE_TEXT = {
    "article/main container missing; host-rendered capture required": "未找到网页正文容器，需要浏览器渲染后的完整页面",
    "multiple article containers; boundary needs review": "页面含多个文章区块，正文边界需要人工确认",
    "generic main container; article boundary needs review": "页面正文容器不明确，文章边界需要人工确认",
    "hidden article text requires review": "页面含隐藏的正文文字，需要人工确认",
    "embedded visual/media requires inspection": "页面含图片或多媒体内容，需要人工检查",
    "table nested within another text block; order needs review": "表格嵌套在其他文本块中，顺序需要人工确认",
    "complex table spans/nesting require review": "页面含合并单元格或嵌套表格，需要人工确认",
    "unmapped article text requires review": "页面含未能识别归属的正文文字，需要人工确认",
    "no extractable article blocks": "未能提取到文章内容",
    "title missing": "网页缺少标题",
    "access/interstitial or incomplete content suspected": "页面疑似为访问限制、验证或不完整内容",
    "very short article; completeness uncertain": "页面正文过短，无法确认内容完整",
    "no extractable content": "未能提取到任何内容",
    "no extractable article body": "只提取到标题，未提取到文章正文",
    "capture is not complete source content": "抓取结果不是完整的原始内容",
}
WEB_ASSET_ISSUE_PREFIX = "unresolved web asset: "


def web_issue_text(issue):
    if issue in WEB_ISSUE_TEXT:
        return WEB_ISSUE_TEXT[issue]
    if issue.startswith(WEB_ASSET_ISSUE_PREFIX):
        return "页面含尚未转录或确认的图片/媒体：" + issue[len(WEB_ASSET_ISSUE_PREFIX):]
    raise ValueError("网页解析出现未识别的诊断项，未纳入资料：" + issue)


def analysis_prompt(*references):
    return (ANALYSIS_ROOT / "SKILL.md").read_text(encoding="utf-8") + "\n" + "\n".join(
        (ANALYSIS_ROOT / "references" / (name + ".md")).read_text(encoding="utf-8")
        for name in references)


def analysis_payload(folder, request, research, evidence):
    source = request["input"]["synthesis"]
    synthesis = None
    source_context = {}
    if source:
        final, _ = common.run_paths(folder, source["run"], "synthesize")
        synthesis = (final / "synthesis.md").read_text(encoding="utf-8")
        published = common.unseal(common.read_json(final / "synthesis.json"))
        sources = {row["source"] for row in evidence.values()}
        source_context = {name: fields for name, fields in published.get("source_context", {}).items()
                          if name in sources}
    return dict(task=request["task"], scope=request["input"]["retrieve"]["objective"],
                research=research, evidence=evidence, synthesis=synthesis,
                web_search_available=False, **({"source_context": source_context} if source_context else {}),
                **{key: request[key] for key in ("verification", "increments") if request.get(key)})


ANALYSIS_EVIDENCE_RULES = (
    "Check exact cited quotes, source metadata and the distinction between source statements, calculations "
    "and hypotheses. A source saying 'decreased 0.3 percent' directly supports '下降0.3%' or a signed rate "
    "of -0.3%; the direction is not an additional assumption. Only a newly calculated difference, ratio or "
    "other derived quantity needs to be labeled as a calculation with its inputs. A displayed decimal place "
    "does not establish the rounding method. Frozen evidence and input assessments are read-only: review "
    "the proposed output, not demand changes to input records. Increment assessments and synthesis are "
    "context, not independent source evidence; distinguish absent metadata from contradictions in quotes. "
    + synthesis_contracts_mod.SOURCE_CONTEXT_RULE
)


def analysis_dialogue_job(folder, state, generate):
    run = state["analysis_run"]
    _, work = analyze.paths(folder, run)
    task = state["analysis_request"]
    if not work.exists():
        analyze.prepare(folder, task["retrieve_run"], task["synthesis_run"], run, task["task"])
    request, research, evidence = analyze.context(folder, run)
    if (request["task"] != task["task"] or request["input"]["retrieve"]["retrieve_run"] != task["retrieve_run"]
            or (request["input"]["synthesis"] or {}).get("run") != task["synthesis_run"]):
        raise ValueError("分析任务与已选定的请求不一致")
    expected = state["analysis_revision"]
    if research["revision"] == expected + 1:
        state["phase"] = "analysis_review"
        state["analysis_revision"] = research["revision"]
        state.pop("analysis_reply", None)
        return
    if research["revision"] != expected or research["confirmed"]:
        raise ValueError("研究对话已更新")
    reply = state.get("analysis_reply")
    if reply:
        question = (research["next_question"] or {}).get("question") or f"修改研究契约（第{expected}轮）"
        research["decisions"].append(dict(question=question, answer=reply))
    review_scope = ("Review the proposed research questions, feasibility, gaps, and prior user decisions; "
                    "this is research planning, not a finished analytical report. Do not demand findings, "
                    "calculations or confidence ratings before execution. Keep genuinely distinct directions, "
                    "and do not repeat already settled decisions. " + ANALYSIS_EVIDENCE_RULES)
    instructions = (analysis_prompt("contract", "dialogue") +
                    "\nOnly return an object with directions, recommendation, proposal, next_question, gaps. "
                    "Every direction must include question, value, hypothesis, method, gap, limitation and evidence_ids "
                    "(use [] only for an explicitly identified evidence gap). Respect prior user decisions; "
                    "no fabricated browsing or user confirmation. This private-evidence model call has no web tools; "
                    "identify supplementation needs explicitly. The researcher may use separate public-search or "
                    "URL-capture actions. " + review_scope)
    payload = analysis_payload(folder, request, research, evidence)

    def check(response):
        common.fields(response, ("directions","recommendation","proposal","next_question","gaps"),
                      label="dialogue model response")
        analyze.validate_research(dict(research, **response, revision=expected+1), evidence)

    error = ""
    for attempt in range(3):
        try:
            response = collaboration.run(generate, instructions, dict(payload, validation_feedback=error),
                            stage="analysis-dialogue", expected={"directions": "list", "recommendation": "str", "gaps": "list"},
                            checkpoint=folder / "checkpoints" / run / f"dialogue-{expected}", attempt=attempt,
                            review_scope=review_scope, validate_result=check)
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except (ValueError, KeyError, TypeError) as exc:
            error = collaboration.feedback(exc)
        else:
            break
    else:
        raise ValueError("研究对话未通过验收：" + error)
    research.update(response, revision=expected+1)
    analyze.write_research(folder, run, research, expected)
    state["analysis_revision"] = research["revision"]
    state.pop("analysis_reply", None)
    state["phase"] = "analysis_review"


def analysis_execute_job(folder, state, generate):
    run = state["analysis_run"]
    final, work = analyze.paths(folder, run)
    if not final.exists():
        request, research, evidence = analyze.context(folder, run)
        expected = state["analysis_revision"]
        if not research["confirmed"]:
            research = analyze.confirm(folder, run, expected)
        elif research["revision"] != expected + 1:
            raise ValueError("分析确认版本不一致")
        payload = analysis_payload(folder, request, research, evidence)
        error = ""
        for attempt in range(3):
            review_audit = {}
            try:
                reviewed = collaboration.run(generate, analysis_prompt("contract", "methods") +
                    "\nReturn the complete candidate object exactly as specified. No external facts or invented review. "
                    "Challenge assumptions, alternatives, source dependence and uncertainty. " + ANALYSIS_EVIDENCE_RULES,
                    dict(payload, validation_feedback=error), stage="analysis", expected={"review": "dict"},
                    checkpoint=folder / "checkpoints" / run / "collaboration", attempt=attempt, audit=review_audit,
                    review_scope="Review actual methods, findings, counterevidence and coverage against the confirmed "
                                 "research contract. " + ANALYSIS_EVIDENCE_RULES)
                review = reviewed["review"]
                review["method"] = "same_context"
                review["origin"] = "应用后台双子 Agent 证据审查；凭据 " + review_audit["receipt_hash"]
                review.pop("first_context", None)
                review.pop("second_context", None)
                built = analyze.build(request, research, reviewed, evidence)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                error = collaboration.feedback(exc)
                continue
            common.write_json(work / "candidate.json", reviewed, overwrite=True)
            checked = analyze.publish_built(folder, run, built)
            break
        else:
            raise ValueError("分析候选稿未通过验收：" + error)
    else:
        checked = analyze.verify(folder, run)
    previous = [x for x in state.get("analysis_history", []) if x["run"] != run]
    state["analysis_history"] = previous + [dict(run=run, objective=state["analysis_request"]["task"]["objective"], status=checked["status"])]
    state["phase"] = "analysis_published"


def analysis_search_job(folder, state, _generate):
    if not state["online"] or state["provider"] != "chatgpt" or not chatgpt.local_mode():
        raise ValueError("当前宿主不支持通用联网搜索；可输入已知公开网页地址")
    query = state["analysis_web_query"]
    if not isinstance(query,str) or not query.strip() or len(query)>1000:
        raise ValueError("公开检索词不能为空或超过 1000 字符")
    chatgpt.check_login()
    result = calls.bounded(chatgpt.generate)(
        "Search the public web for the approved query. Prefer primary sources. "
        "Return {results:[{title,url,reason}]}, at most 8; no private project data. "
        "Links are discovery leads, not accepted evidence.",
        {"public_query":query}, public_search=True, **state["ai_settings"])
    common.fields(result, ("results",), label="public search")
    rows = common.sequence(result["results"], "public search results")
    if len(rows)>8:
        raise ValueError("网络候选超过限制")
    urls=set()
    for row in rows:
        common.fields(row, ("title","url","reason"), label="search result")
        if not all(common.nonempty(row[k]) for k in ("title","url","reason")):
            raise ValueError("网络候选字段缺失")
        url=ingest.url_key(row["url"])
        if not url.startswith("https://") or url in urls:
            raise ValueError("无效或重复的公开网页地址")
        urls.add(url)
        row["url"]=url
    state["analysis_web_results"]=rows
    state["phase"]=state["analysis_return_phase"]


WEB_PREVIEW_BLOCKS=12
WEB_PREVIEW_CHARS=1500


def analysis_web_job(folder, state, _generate, *, path_prefix='web'):
    if not state["online"]:
        raise ValueError("项目未授权网络访问")
    url=ingest.url_key(state["analysis_web_url"])
    if not url.startswith("https://"):
        raise ValueError("仅接受明确确认的公开 HTTPS 网页")
    sources, store = folder/"sources", folder/"library/web"
    ingest.recover_web(sources, store)
    registry=store/"registry.json"
    existing=common.read_json(registry).get(url) if registry.exists() else None
    existing_source = "sources/"+existing["path"] if existing else None
    if existing_source and any(row["source"]==existing_source for row in state["sources"]):
        raise ValueError("该网页已在项目中；直接使用现有快照或重新检索")
    if len(state["sources"])>=20:
        raise ValueError("资料数量超过限制")
    if existing and existing["status"] == "parsed":
        receipt = ingest.import_web(url, sources, store, fetcher=host.public_html, path_prefix=path_prefix)
    else:
        # Preflight exact captured bytes before changing the corpus. Never fetch from private addresses.
        raw, final_url, http = host.public_html(url)
        preview=ingest.parse_html(raw,final_url)
        units,issues,_=ingest.snapshot_units(preview)
        if ingest.parse_status(units,issues)!="parsed":
            raise ValueError("网页未完整解析，未纳入资料；请上传可授权的完整原件。原因："+"；".join(web_issue_text(x) for x in issues))
        existing_size=sum(common.source_path(sources,r["source"]).stat().st_size for r in state["sources"])
        if existing_size+len(common.canonical(preview))+1>60*1024*1024:
            raise ValueError("资料总大小超过限制")
        receipt=ingest.import_web(url,sources,store,fetcher=lambda _:(raw,final_url,http),path_prefix=path_prefix)
    if receipt["status"]!="parsed":
        raise ValueError("网页正式导入失败")
    source="sources/"+receipt["path"]
    document=intake.parsed_upload(folder,source,persist=True)
    metadata=document["web"]
    fields={}
    for k,value in (("title",metadata.get("title")),("publisher",metadata.get("publisher")),
                    ("date",metadata.get("publication_date")),("url",metadata.get("url"))):
        if common.nonempty(value):
            fields[k]=dict(value=value,status="原件提取",source="网页快照元数据")
    state["sources"].append(dict(label=metadata.get("title") or url,source=source,hash=receipt["source_hash"]))
    chunks=document["chunks"]
    preview=[dict(location=c["location"],text=c["text"][:WEB_PREVIEW_CHARS]) for c in chunks[:WEB_PREVIEW_BLOCKS]]
    truncated=len(chunks)>WEB_PREVIEW_BLOCKS or any(len(c["text"])>WEB_PREVIEW_CHARS for c in chunks[:WEB_PREVIEW_BLOCKS])
    state["books"][source]=dict(fields=fields,candidates=[],note="",preview=preview,preview_truncated=truncated,images=[],
                                 confirmed=False,auto_confirmed=False,source_type="webpage")
    assets=common.read_json(folder/source)["assets"]
    if skipped:=sum(asset.get("status")=="image_not_read" for asset in assets):
        state["books"][source]["skipped_images"]=skipped
    for key in ("task","frozen_books","retrieve_run","synth_run","correct","progress","parse_issues",
                "catalog_run",
                "analysis_run","analysis_request","analysis_revision","analysis_reply","analysis_web_query",
                "analysis_web_url","analysis_web_results","analysis_return_phase","retry"):
        state.pop(key,None)
    state.update(phase="bibliography_review",feedback=[])
