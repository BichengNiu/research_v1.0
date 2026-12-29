"""Claude subscription transport, driven by a fake Claude Code CLI."""
from base64 import b64decode
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research_app import claude, host, jobs as jobs_mod, projects as projects_mod
from research_app.stages.extraction import contracts as contracts_mod

FAKE_CLI = textwrap.dedent('''
    import json, os, sys, time
    from pathlib import Path
    sys.stdin.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    scenario = json.loads(Path(os.environ["FAKE_SCENARIO"]).read_text(encoding="utf-8"))
    log = Path(os.environ["FAKE_LOG"])
    if "auth" in args:
        log.write_text(json.dumps({"args": args}), encoding="utf-8")
        print(json.dumps(scenario["auth"]))
        sys.exit(0 if scenario["auth"].get("loggedIn") else 1)
    if "--system-prompt-file" in args:
        stdin = sys.stdin.read()
        system = Path(args[args.index("--system-prompt-file") + 1]).read_text(encoding="utf-8")
        log.write_text(json.dumps({"args": args, "stdin": stdin, "system": system, "cwd": os.getcwd(),
                                   "files": os.listdir(".")}), encoding="utf-8")
        time.sleep(scenario.get("sleep", 0))
        sys.stderr.write(scenario.get("stderr", ""))
        for event in scenario["events"]:
            print(json.dumps(event))
        sys.exit(scenario.get("exit", 0))
    for line in sys.stdin:
        request = json.loads(line)
        if request["request"]["subtype"] == "get_usage":
            log.write_text(line, encoding="utf-8")
            print(json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": request["request_id"], "response": scenario["usage"]}}), flush=True)
''')

AUTH = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty", subscriptionType="pro")


def result(text="", **extra):
    return dict(type="result", subtype="success", is_error=False, api_error_status=None, result=text) | extra


def failure(text, status, **extra):
    return result(text, is_error=True, api_error_status=status, **extra)


class FakeCli(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        script = self.scratch / "fake_claude.py"
        script.write_text(FAKE_CLI, encoding="utf-8")
        env = dict(os.environ, FAKE_SCENARIO=str(self.scratch / "scenario.json"),
                   FAKE_LOG=str(self.scratch / "log.json"))
        patched = patch.object(claude, "claude_process", return_value=([sys.executable, str(script)], env))
        patched.start()
        self.addCleanup(patched.stop)
        self.scenario(events=[result('{"ok": true}')])

    def scenario(self, **value):
        (self.scratch / "scenario.json").write_text(json.dumps(value), encoding="utf-8")

    def log(self):
        return json.loads((self.scratch / "log.json").read_text(encoding="utf-8"))

    def sent(self):
        return [json.loads(line) for line in self.log()["stdin"].splitlines()]


class Generate(FakeCli):
    def test_call_is_isolated_and_keeps_instructions_and_payload_apart(self):
        self.assertEqual(claude.generate("整理资料。", {"text": "数据"}), {"ok": True})
        log = self.log()
        args = log["args"]
        for flag, value in (("--model", "claude-sonnet-5-6"), ("--effort", "medium"), ("--tools", ""),
                            ("--setting-sources", ""), ("--input-format", "stream-json"),
                            ("--output-format", "stream-json"), ("--name", "research")):
            self.assertEqual(args[args.index(flag) + 1], value)
        for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands",
                     "--no-session-persistence", "--verbose"):
            self.assertIn(flag, args)
        self.assertNotIn("--append-system-prompt", args)
        self.assertIn("整理资料。", log["system"])
        self.assertNotIn("数据", log["system"])
        self.assertNotIn(str(ROOT), log["cwd"])
        message, = self.sent()
        content, = message["message"]["content"]
        self.assertEqual(json.loads(content["text"].partition("\n")[2]), {"text": "数据"})

    def test_output_schema_travels_on_stdin_and_returns_structured_output(self):
        # Extraction schemas exceed the Windows command-line limit.
        schema = {"type": "object", "description": "x" * 100_000}
        self.scenario(events=[result("ignored", structured_output={"rows": []})])
        self.assertEqual(claude.generate("提取。", {}, output_schema=schema, reasoning_effort="max"), {"rows": []})
        control, message = self.sent()
        self.assertEqual(control["type"], "control_request")
        self.assertEqual(control["request"], {"subtype": "initialize", "jsonSchema": schema})
        self.assertEqual(message["type"], "user")
        self.assertNotIn("Do not use tools", self.log()["system"])

    def test_images_are_inline_blocks_and_no_tool_is_enabled(self):
        raw = BytesIO()
        Image.new("RGB", (2, 3), "white").save(raw, "JPEG")
        self.scenario(events=[result('{"first": "甲", "second": "乙"}')])
        self.assertEqual(claude.transcribe_image_pair(raw.getvalue(), raw.getvalue()), ("甲", "乙"))
        content = self.sent()[-1]["message"]["content"]
        self.assertEqual([block["type"] for block in content], ["text", "image", "image"])
        source = content[1]["source"]
        self.assertEqual((source["type"], source["media_type"]), ("base64", "image/png"))
        self.assertEqual(Image.open(BytesIO(b64decode(source["data"]))).size, (2, 3))
        args = self.log()["args"]
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.scenario(events=[result('{"text": " 图表 "}')])
        self.assertEqual(claude.transcribe_image(raw.getvalue()), "图表")
        with self.assertRaisesRegex(ValueError, "无法读取这张图片"):
            claude.transcribe_image(b"not an image")

    def test_failures_are_classified_and_keep_the_cli_reason(self):
        limit = "You've hit your session limit · resets 3pm"
        cases = (
            (dict(events=[failure(limit, 429)], exit=1), host.ModelQuotaError, "订阅额度已用完"),
            (dict(events=[{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
                          failure("API Error: Request rejected (429)", 429)], exit=1),
             host.ModelQuotaError, "订阅额度已用完"),
            (dict(events=[failure("Failed to authenticate. API Error: 401 Invalid bearer token", 401)], exit=1),
             host.ModelAuthError, "Claude 登录"),
            (dict(events=[failure("API Error: Overloaded", 529)], exit=1), host.ModelNetworkError, "稍后"),
            (dict(events=[failure("API Error: Connection error.", None)], exit=1), host.ModelNetworkError, "网络"),
            (dict(events=[failure("There's an issue with the selected model", 404)], exit=1),
             host.ModelTransportError, "claude-sonnet-5-6 / medium"),
            (dict(events=[], stderr="boom", exit=1), host.ModelTransportError, "Claude 调用失败"),
            (dict(events=[result("", subtype="error_max_structured_output_retries", is_error=True)], exit=1),
             host.InvalidModelOutput, "JSON"),
            (dict(events=[result("not json")]), host.InvalidModelOutput, "JSON"),
            (dict(events=[result("[1]")]), host.InvalidModelOutput, "JSON"),
        )
        for scenario, expected, message in cases:
            with self.subTest(message=message, scenario=scenario):
                self.scenario(**scenario)
                with self.assertRaises(expected) as raised:
                    claude.generate("ask", {})
                self.assertIs(type(raised.exception), expected)
                self.assertIn(message, str(raised.exception))
                if scenario.get("exit"):
                    reason = scenario["events"][-1]["result"] if scenario["events"] else scenario["stderr"]
                    self.assertIn(reason, str(raised.exception.__cause__))

    def test_deadline_raises_the_shared_timeout_error(self):
        self.scenario(events=[result('{"ok": true}')], sleep=5)
        with self.assertRaisesRegex(host.ModelTimeoutError, "1 秒"):
            claude.generate("ask", {}, timeout=1)

    def test_cassette_records_and_replays_without_the_cli(self):
        path = self.scratch / "cassette.jsonl"
        with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"record:{path}"}):
            self.assertEqual(claude.generate("ask", {"n": 1}), {"ok": True})
        with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"replay:{path}"}), \
                patch.object(claude, "claude_process", side_effect=AssertionError("cli call")):
            self.assertEqual(claude.generate("ask", {"n": 1}), {"ok": True})


class Login(FakeCli):
    def test_only_a_claude_subscription_login_passes(self):
        self.scenario(auth=AUTH)
        claude.check_login()
        args = self.log()["args"]
        self.assertEqual(args, ["--setting-sources", "", "auth", "status"])
        for change in (dict(loggedIn=False), dict(authMethod="api_key"), dict(apiProvider="bedrock"),
                       dict(subscriptionType=None)):
            with self.subTest(change=change):
                self.scenario(auth=AUTH | change)
                with self.assertRaisesRegex(ValueError, "打开 Claude 登录"):
                    claude.check_login()

    def test_quota_probe_reads_the_subscription_windows_without_a_model_call(self):
        for usage, expected in ((100, False), (58, True), (None, None)):
            with self.subTest(usage=usage):
                self.scenario(usage=dict(rate_limits_available=True, rate_limits={
                    "five_hour": {"utilization": 12}, "seven_day": {"utilization": usage}, "seven_day_opus": None}))
                self.assertIs(claude.quota_available(), expected)
                self.assertEqual(json.loads((self.scratch / "log.json").read_text())["request"]["subtype"], "get_usage")
        self.scenario(usage=dict(rate_limits_available=False, rate_limits=None))
        self.assertIsNone(claude.quota_available())


class Process(unittest.TestCase):
    def test_redirecting_variables_are_removed_and_the_npm_shim_is_bypassed(self):
        with TemporaryDirectory() as scratch:
            shim = Path(scratch) / "claude.CMD"
            executable = Path(scratch) / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
            executable.parent.mkdir(parents=True)
            shim.touch()
            executable.touch()
            redirecting = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL",
                           "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_OAUTH_TOKEN",
                           "CLAUDECODE", "CLAUDE_EFFORT", "CLAUDE_CODE_EFFORT_LEVEL", "MAX_THINKING_TOKENS")
            with patch.dict(os.environ, dict.fromkeys(redirecting, "x") | {
                    "RESEARCH_LOCAL_DEV": "1", "CLAUDE_CONFIG_DIR": scratch}), \
                    patch.object(claude.shutil, "which", return_value=str(shim)):
                command, env = claude.claude_process()
            self.assertEqual(command, [str(executable)])
            self.assertFalse(set(redirecting) & {name.upper() for name in env})
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], scratch)
            # Without it the CLI replaces @path text in source material with that local file.
            for name in ("CLAUDE_CODE_DISABLE_ATTACHMENTS", "CLAUDE_CODE_DISABLE_CLAUDE_MDS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
                         "CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK", "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"):
                self.assertEqual(env[name], "1")

    def test_online_deployment_and_missing_cli_are_refused(self):
        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "0"}), self.assertRaisesRegex(ValueError, "仅支持本地版"):
            claude.claude_process()
        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}), \
                patch.object(claude.shutil, "which", return_value=None), \
                self.assertRaisesRegex(ValueError, "安装"):
            claude.claude_process()


class Application(FakeCli):
    def state(self, phase, effort="high"):
        return dict(provider="claude", phase=phase,
                    ai_settings=dict(model_name="claude-sonnet-5-6", reasoning_effort=effort))

    def test_claude_is_selectable_without_changing_the_defaults(self):
        self.assertEqual(projects_mod.resolve_ai_settings("claude"),
                         dict(model_name="claude-sonnet-5-6", reasoning_effort="medium"))
        self.assertEqual(claude.REASONING_EFFORTS, ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(projects_mod.resolve_ai_settings("chatgpt"),
                         dict(model_name="gpt-6.2-sol", reasoning_effort="medium"))
        self.assertEqual(projects_mod.resolve_ai_settings("chatgpt", {"model_name": "gpt-6.1-terra", "reasoning_effort": "high"}),
                         dict(model_name="gpt-6.1-terra", reasoning_effort="high"))

    def test_job_generator_runs_every_stage_through_the_cli(self):
        self.scenario(auth=AUTH, events=[result('{"ok": true}')])
        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}):
            generate = jobs_mod.job_generator(self.state("selection_queued"), None, compact=False)
            self.assertEqual(generate("选证。", {"n": 1}), {"ok": True})
            args = self.log()["args"]
            self.assertEqual(args[args.index("--effort") + 1], "high")

            first = dict(reasons={"1": "Quantitative fact"}, evidence=[{
                "source_id": "n1", "claim": "The unemployment rate was 4%.", "subjects": ["unemployment"],
                "class": "水平数据", "why": "Observed level", "details": [], "relation_anchors": []}])
            self.scenario(auth=AUTH, events=[result("", structured_output=first)])
            extract = jobs_mod.job_generator(self.state("retrieve_queued"), None)
            chunk = dict(chunk_id="a" * 64, text="The unemployment rate was 4%.", kind="paragraph")
            response = extract(contracts_mod.EXTRACT_PROMPT,
                               dict(target=[chunk], adjacent=[], validation_feedback={}, human_feedback=[]))
        self.assertEqual(len(response["evidence"]), 1)
        control, _ = self.sent()
        self.assertEqual(control["request"]["jsonSchema"]["required"], ["reasons", "evidence"])

    def test_job_generator_refuses_the_online_deployment(self):
        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "0"}), self.assertRaisesRegex(ValueError, "不可用"):
            jobs_mod.job_generator(self.state("selection_queued"), None)


if __name__ == "__main__":
    unittest.main()
