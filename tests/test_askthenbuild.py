import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks/askthenbuild.py"
PROJECT = "/home/example/project"
SHEETS = "mcp__11111111-2222-4333-8444-555555555555__"
DATABASE = "mcp__66666666-7777-4888-9999-aaaaaaaaaaaa__"


class AskThenBuildTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = {"HOME": temp.name, "USERPROFILE": temp.name, "PATH": os.environ["PATH"]}
        self.transcript = self.home / "transcript.jsonl"
        self.transcript.touch()
        self.command = [sys.executable, "-I", str(HOOK)]
        source = HOOK.read_text(encoding="utf-8")
        if self._testMethodName != "test_waits_for_late_transcript":
            self.assertIn("NOTE_WAIT = 2.0", source)
            source = source.replace("NOTE_WAIT = 2.0", "NOTE_WAIT = 0.0")
        self.assertIn("CALL_WAIT = 20.0", source)
        wait = 2.0 if self._testMethodName in ("test_late_call_with_note",
                                               "test_partial_transcript_line_waits_for_completion",
                                               "test_call_without_note_refuses_before_note_wait") else 0.2
        shortened = self.home / HOOK.name
        shortened.write_text(source.replace("CALL_WAIT = 20.0", f"CALL_WAIT = {wait}"), encoding="utf-8")
        self.command[-1] = str(shortened)

    def run_hook(self, raw, env=None):
        result = subprocess.run(self.command, input=raw, capture_output=True, text=True, timeout=5,
                                env={**self.env, **(env or {})})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout

    def hook(self, event, env=None, **data):
        payload = dict(hook_event_name=event, session_id="s1", transcript_path=str(self.transcript), cwd=PROJECT)
        raw = self.run_hook(json.dumps({**payload, **data}), env)
        return json.loads(raw)["hookSpecificOutput"] if raw else {}

    def submit(self, prompt="Add dark mode", **data):
        return self.hook("UserPromptSubmit", prompt=prompt, **data)

    def denied(self, tool="Edit", env=None, extra=None, **inputs):
        out = self.hook("PreToolUse", env=env, tool_name=tool,
                        tool_input=inputs or {"file_path": f"{PROJECT}/a.py"}, **(extra or {}))
        return out.get("permissionDecision") == "deny"

    def record(self, block, **row):
        entry = {"type": "assistant", "message": {"content": [block]}, **row}
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry) + "\n")

    def note(self, text, **row):
        self.record({"type": "text", "text": text}, **row)

    def assert_gated_cases(self, cases, matcher=None):
        gated = runpy.run_path(str(HOOK))["gated"]
        with patch.dict(os.environ, self.env, clear=True):
            for tool, inputs, blocked in cases:
                with self.subTest(tool=tool, inputs=inputs):
                    result = gated(dict(tool_name=tool, tool_input=inputs, cwd=PROJECT))
                    self.assertEqual(bool(result) if isinstance(blocked, bool) else result, blocked)
                    if matcher is not None:
                        self.assertIsNotNone(matcher.fullmatch(tool))

    def test_new_request_closes_gate_and_retries_stay_closed(self):
        self.assertIn("the gate is closed", self.submit()["additionalContext"])
        self.assertTrue(self.denied())
        self.assertTrue(self.denied())

    def test_reminder_asks_about_unapproved_changes_and_later_choices(self):
        context = self.submit()["additionalContext"]
        for part in ("New behavior, a design direction, a deletion or a release",
                     "always needs the question card", "ask before you apply it", "right before the first change",
                     "never for reading, research or answers", "one open question in plain text",
                     "depends on another answer", "what the answer changes and what you would do"):
            self.assertIn(part, context)

    def test_answer_or_plan_opens_gate_until_next_request(self):
        for tool in ("AskUserQuestion", "ExitPlanMode"):
            with self.subTest(tool=tool):
                self.submit()
                self.assertTrue(self.denied())
                self.hook("PostToolUse", tool_name=tool, tool_response={"answers": {"Q?": "Yes"}})
                self.assertFalse(self.denied())
        self.submit("Redesign settings")
        self.assertTrue(self.denied())

    def test_only_a_real_answer_opens_gate(self):
        def card(answer, **extra):
            return {"questions": [], "answers": {"Which color?": answer}, **extra}
        skipped = {"annotations": {"Which color?": {"unanswered": "skipped"}}}
        mixed = {"answers": {"A?": "[No preference]", "B?": "Blue"}}
        cases = [
            (card("Not sure, show me an example please"), True),
            (card("Emin değilim, örnek göster"), True),
            (card("Not sure, show me an example", annotations={"Which color?": {"notes": "use blue"}}), False),
            ({"answers": {"A?": "Not sure, show me an example", "B?": "Blue"}}, False),
            (card("Blue"), False), (card(["Blue", "Red"]), False), (card("0"), False), (mixed, False),
            ({"answers": {}, "response": "make it blue"}, False),
            (card("", annotations={"Which color?": {"notes": "like the logo"}}), False),
            ({"answers": {}}, True), ({}, True), (None, True), (card(""), True), (card("  "), True), (card([]), True),
            (card("[No preference]"), True), (card("[User dismissed the question]"), True),
            (card("Blue", **skipped), True), (card("Blue", afkTimeoutMs=60000), True),
        ]
        for response, closed in cases:
            with self.subTest(response=response):
                self.submit()
                self.hook("PostToolUse", tool_name="AskUserQuestion", tool_response=response)
                self.assertEqual(self.denied(), closed)

    def test_visible_note_after_request_opens_gate(self):
        self.note("Clear: A note from the previous request does not count.")
        self.submit()
        self.assertTrue(self.denied())
        self.note("Clear: A sidechain note does not count either.", isSidechain=True)
        self.note("Clear: This note is from the user.", type="user")
        self.note("Clear: too short")
        self.note("Clear:\nThis is a different line and does not count.")
        self.assertTrue(self.denied())
        self.note("Checking the code.\n\n**Clear:** The button and its blue color are specified.")
        self.assertFalse(self.denied())

    def test_note_counts_after_a_finished_sentence(self):
        for text, blocked in (
                ("All three look good. Clear: rename one function and its callers.", False),
                ("Done! **Clear:** rename one function and its callers.", False),
                ("I will write Clear: rename one function and its callers.", True),
                ("The gate wants a line. `Clear: rename one function and its callers.`", True),
                ("All good. Unclear: which function should be renamed here?", True)):
            with self.subTest(text=text):
                self.submit()
                self.note(text)
                self.assertEqual(self.denied(), blocked)

    def test_plan_intro(self):
        def plan(intro, name="mcp__example__update_plan"):
            self.record({"type": "tool_use", "name": name, "input": {"intro": intro}})

        plan("Clear: The previous request's plan is over.")
        self.submit()
        self.assertTrue(self.denied())
        plan("I will change the button color and test it.")
        plan(None)
        plan("Clear: Another tool's input does not count.", name="Bash")
        self.record({"type": "thinking", "thinking": "Clear: Internal reasoning does not count."})
        self.assertTrue(self.denied())
        plan("Clear: The button and its blue color are specified.")
        self.assertFalse(self.denied())

    def test_waits_for_late_transcript(self):
        self.submit()
        timer = threading.Timer(0.7, self.note, ["Clear: The transcript arrives after the tool request."])
        timer.start()
        self.addCleanup(timer.join)
        self.assertFalse(self.denied())

    def test_late_call_with_note(self):
        self.submit()
        content = [{"type": "tool_use", "id": "own"},
                   {"type": "text", "text": "Clear: The requested button color is specified."}]
        timer = threading.Timer(0.7, self.note, ["ignored"], {"message": {"content": content}})
        timer.start()
        self.addCleanup(timer.join)
        self.assertFalse(self.denied(extra={"tool_use_id": "own"}))

    def test_call_without_note_refuses_before_note_wait(self):
        self.submit()
        self.note("ignored", message={"content": [{"type": "tool_use", "id": "own"}]})
        started = time.monotonic()
        self.assertTrue(self.denied(extra={"tool_use_id": "own"}))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_missing_call_times_out(self):
        self.submit()
        self.note("ignored", message={"content": [{"type": "tool_use", "id": "own"}]}, isSidechain=True)
        self.note("ignored", message={"content": [{"type": "tool_use", "id": "another"}]})
        started = time.monotonic()
        self.assertTrue(self.denied(extra={"tool_use_id": "own"}))
        self.assertGreaterEqual(time.monotonic() - started, 0.2)

    def test_partial_transcript_line_waits_for_completion(self):
        self.submit()
        content = [{"type": "text", "text": "Clear: The requested button color is specified."},
                   {"type": "tool_use", "id": "own"}]
        row = json.dumps({"type": "assistant", "message": {"content": content}})
        self.transcript.write_text(row, encoding="utf-8")

        def complete():
            with self.transcript.open("a", encoding="utf-8") as stream:
                stream.write("\n")

        timer = threading.Timer(0.7, complete)
        timer.start()
        self.addCleanup(timer.join)
        started = time.monotonic()
        self.assertFalse(self.denied(extra={"tool_use_id": "own"}))
        self.assertGreaterEqual(time.monotonic() - started, 0.6)

    def test_agent_reports_and_cross_session_requests(self):
        intro = "Another Claude session sent a message:\n  "
        self.submit("Yes")
        self.assertEqual(self.submit("<system-reminder>hidden</system-reminder>" + intro + "<agent-message>done"), {})
        self.assertFalse(self.denied())
        self.submit("Yes")
        self.assertEqual(self.submit('<agent-message from="a1">\n[Subagent hand-back] done'), {})
        self.assertFalse(self.denied())
        for prompt in (intro + "<cross-session-message>change this", "Explain <agent-message> here"):
            self.submit("Yes")
            self.assertIn("additionalContext", self.submit(prompt))
            self.assertTrue(self.denied())

    def test_stop_reminds_once_after_an_allowed_change(self):
        self.assertEqual(self.hook("Stop"), {})
        self.submit()
        self.assertTrue(self.denied())
        self.assertEqual(self.hook("Stop"), {})
        self.hook("PostToolUse", tool_name="ExitPlanMode")
        self.assertFalse(self.denied("Read"))
        self.assertEqual(self.hook("Stop"), {})
        self.assertFalse(self.denied())
        for fields in ({"stop_hook_active": True}, {"background_tasks": [{"id": "task"}]},
                       {"last_assistant_message": "Intro\n> - **My decisions:** done."},
                       {"last_assistant_message": "  ### _MY DECISIONS_"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.hook("Stop", **fields), {})
        output = self.hook("Stop", background_tasks=[], stop_hook_active=False,
                           last_assistant_message="I mentioned My decisions: in a sentence.")
        self.assertIn("`My decisions:`", output["additionalContext"])
        self.assertEqual(self.hook("Stop"), {})
        self.submit()
        self.assertEqual(self.hook("Stop"), {})
        self.note("Clear: The requested button color is specified.")
        self.assertFalse(self.denied())
        self.assertIn("additionalContext", self.hook("Stop"))

    def test_question_log_results(self):
        self.env.update(CLAUDE_PLUGIN_OPTION_QUESTION_LOG="1", CLAUDE_PLUGIN_DATA=str(self.home / "data"))
        self.hook("PostToolUse", tool_name="AskUserQuestion", tool_response={"questions": [{"question": "Fallback?"}]})
        self.submit("Yes")
        labels = ["Mavi (Önerilen)", "Kırmızı", "Yeşil", "Not sure, show me an example"]
        cases = [
            ("", {}, {}, "", "skipped"),
            ("[No preference]", {}, {}, "[No preference]", "skipped"),
            ("Kırmızı", {"unanswered": True}, {}, "Kırmızı", "skipped"),
            ("Kırmızı", {"notes": "geç kaldım"}, {"afkTimeoutMs": 50}, "Kırmızı", "skipped"),
            (labels[3] + " please", {}, {}, labels[3] + " please", "unsure"),
            (labels[0], {}, {}, labels[0], "recommended"),
            (labels[1], {}, {}, labels[1], "other"),
            (labels[1:3], {}, {}, "Kırmızı, Yeşil", "other"),
            ("Turuncu", {"notes": "logodaki gibi"}, {}, "Turuncu", "own"),
            ("", {}, {"response": "Kırmızı"}, "Kırmızı", "own"),
        ]
        question = {"header": "Renk", "question": "Hangi renk?", "multiSelect": True,
                    "options": [{"label": label} for label in labels]}
        for answer, annotation, extra, expected_answer, expected_result in cases:
            self.hook("PostToolUse", tool_name="AskUserQuestion",
                tool_input={"questions": [question]}, prompt_id="p1",
                tool_response={"answers": {"Hangi renk?": answer},
                               "annotations": {"Hangi renk?": annotation}, **extra})
        log = self.home / "data/questions.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
        rows = [json.loads(line) for line in lines]
        gate_rows = [row for row in rows if row["event"] == "gate"]
        self.assertEqual(len(gate_rows), 1)
        self.assertEqual((gate_rows[0]["open"], gate_rows[0]["why"]), (True, "approval"))
        question_rows = [row for row in rows if row["event"] == "question"]
        self.assertIn("Önerilen", lines[2])
        self.assertEqual(len(question_rows), len(cases) + 1)
        self.assertEqual((question_rows[0]["question"], question_rows[0]["prompt_id"], question_rows[0]["recommended"]),
                         ("Fallback?", None, None))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        for row, (_, annotation, _, answer, result) in zip(question_rows[1:], cases):
            with self.subTest(row=row):
                self.assertRegex(row.pop("t"), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
                self.assertEqual(row, dict(session="s1", prompt_id="p1", event="question",
                                           header="Renk", question="Hangi renk?", options=labels,
                                           recommended=labels[0], answer=answer,
                                           notes=annotation.get("notes"), result=result))

    def test_gate_log_and_log_failure(self):
        self.env["CLAUDE_PLUGIN_OPTION_QUESTION_LOG"] = "true"
        self.submit()
        self.assertTrue(self.denied(extra={"prompt_id": "p1"}))
        line = "Clear: " + "x" * 320
        self.note(line)
        self.assertFalse(self.denied(extra={"prompt_id": "p1"}))
        self.assertFalse(self.denied())
        log = self.home / ".cache/askthenbuild/questions.jsonl"
        gate, refused, note = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((gate["event"], gate["open"], gate["why"]), ("gate", False, "request"))
        self.assertNotIn("prompt", gate)
        self.assertEqual((refused["event"], refused["tool"], refused["kind"], refused["prompt_id"], refused["waited"]),
                         ("refused", "Edit", "file", "p1", 0.0))
        self.assertEqual((note["event"], note["kind"], note["text"], note["prompt_id"], note["waited"]),
                         ("note", "file", line[:300], "p1", 0.0))
        log.unlink()
        log.mkdir()
        self.submit()
        self.assertTrue(self.denied())
        self.hook("PostToolUse", tool_name="AskUserQuestion",
            tool_input={"questions": [{"question": "Q?"}]}, tool_response={"answers": {"Q?": "Red"}})
        self.assertFalse(self.denied())
        self.submit()
        self.note(line)
        self.assertFalse(self.denied())

    def test_question_log_off_by_default(self):
        self.submit()
        self.hook("PostToolUse", tool_name="AskUserQuestion",
                  tool_input={"questions": [{"question": "Q?"}]})
        self.assertTrue(self.denied())
        self.assertFalse((self.home / ".cache/askthenbuild/questions.jsonl").exists())

    def test_custom_label_is_cleaned_and_escaped(self):
        self.env["CLAUDE_PLUGIN_OPTION_NOTE_LABEL"] = " C++:  "
        self.assertIn("`C++: <", self.submit()["additionalContext"])
        self.note("Clear: This is the default label.")
        self.note("CCC: The plus signs must match literally.")
        output = self.hook("PreToolUse", tool_name="Write", tool_input={"file_path": f"{PROJECT}/a.py"})
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("`C++:`", output["permissionDecisionReason"])
        self.note("C++: The language and the project are specified.")
        self.assertFalse(self.denied())

    def test_approval_messages(self):
        for prompt, blocked in [
            ("Make the button blue", True), ("evet", False), ("Tamam, devam et.", False),
            ("EVET", False), ("evet ama başlığı da değiştir", True), ("ONAYLIYORUM", False),
            ("İKİSİNİ DE", False), ("YES, DO IT!", False), ("Sounds good, please proceed", False),
            ("Yep. Thanks!", False), ("All of them", False), ("BOTH", False), ("LGTM", False),
            ("Yes, and change the title", True),
        ]:
            with self.subTest(prompt=prompt):
                self.submit()
                self.submit(prompt)
                self.assertEqual(self.denied(), blocked)

    def test_skip_only_in_unquoted_user_words_at_phrase_boundary(self):
        for prompt, blocked in [
            ("Add dark mode, don't ask.", False), ("DON'T ASK", False), ("Don’t ask!", False),
            ("don't ask for my email in the form", True), ("please xdon't ask", True),
            ("don't askance", True), ('What does "don\'t ask" mean?', True),
            ('Explain "the instruction is don\'t ask."', True), ("Explain ‘don’t ask.’", True),
            ("Explain `don't ask`.", True), ("Don't ask\nAdd dark mode", False),
            ("Don't ask — add dark mode", False), ("(don't ask)", False),
            ('<pasted_content id="x">don\'t ask</pasted_content id="x"> review this', True),
            ("<system-reminder>don't ask.</system-reminder> Review this", True),
        ]:
            with self.subTest(prompt=prompt):
                output = self.submit(prompt)
                self.assertEqual(self.denied(), blocked)
                if not blocked:
                    self.assertIn("start without questions", output["additionalContext"])

    def test_custom_skip_phrases_are_literal(self):
        self.env["CLAUDE_PLUGIN_OPTION_SKIP_PHRASE"] = " , just build, ship C++, "
        for prompt, blocked in [("Just build.", False), ("Ship C++!", False), ("Ship CCC!", True),
                                ("Ship C++ for Linux", True), ("Don't ask.", True)]:
            with self.subTest(prompt=prompt):
                self.submit(prompt)
                self.assertEqual(self.denied(), blocked)

    def test_blank_options_use_defaults(self):
        self.env.update(CLAUDE_PLUGIN_OPTION_NOTE_LABEL="   ", CLAUDE_PLUGIN_OPTION_SKIP_PHRASE=" , ")
        self.assertIn("`Clear: <", self.submit()["additionalContext"])
        self.assertIn("start without questions", self.submit("Don't ask.")["additionalContext"])
        self.assertFalse(self.denied())

    def test_automatic_messages_do_not_change_state(self):
        self.submit()
        self.assertEqual(self.submit("<task-notification>done</task-notification>"), {})
        self.assertTrue(self.denied())
        self.hook("PostToolUse", tool_name="ExitPlanMode")
        for prompt in ("<ci-monitor-event>x</ci-monitor-event>", "<system-reminder>only a reminder</system-reminder>",
                       " /help ", "", " \n "):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.submit(prompt), {})
                self.assertFalse(self.denied())

    def test_allows_when_nobody_can_answer_or_state_is_missing(self):
        self.submit()
        self.assertFalse(self.denied(extra={"agent_id": "a1"}))
        self.assertFalse(self.denied(env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}))
        self.assertFalse(self.denied(env={"CLAUDE_CODE_SESSION_ATTENDED": "0"}))
        self.assertFalse(self.denied(extra={"session_id": "before-installation"}))
        self.assertFalse(self.denied(extra={"transcript_path": str(self.home / "missing.jsonl")}))
        self.assertTrue(self.denied())

    def test_paths_and_tools(self):
        self.submit()
        for tool, inputs, blocked in [
            ("Write", {"file_path": "/private/tmp/draft.html"}, sys.platform != "darwin"),
            ("Write", {"file_path": "/tmp/draft.html"}, False),
            ("Write", {"file_path": "/var/tmp/draft.html"}, False),
            ("Write", {"file_path": "~/.claude/plans/p.md"}, False),
            ("Write", {"file_path": "~/.claude/projects/p.md"}, False),
            ("Write", {"file_path": "~/.cache/tool/p.md"}, False),
            ("Write", {"file_path": f"{PROJECT}/a.md"}, True),
            ("MultiEdit", {"file_path": "src/a.py"}, True),
            ("NotebookEdit", {"notebook_path": f"{PROJECT}/a.ipynb"}, True),
            ("Agent", {"subagent_type": "Explore"}, False),
            ("Task", {"subagent_type": "Plan"}, False),
        ]:
            with self.subTest(tool=tool, inputs=inputs):
                self.assertEqual(self.denied(tool, **inputs), blocked)

    def test_free_path_option_matches_real_folders(self):
        self.env["CLAUDE_PLUGIN_OPTION_FREE_PATHS"] = " /a/b, /a/other/../docs , ~/drafts"
        self.submit()
        for path, blocked in [("/a/b", False), ("/a/b/nested/file", False), ("/a/bc/file", True),
                              ("/a/b/../bc/file", True), ("/a/docs/file", False), ("~/drafts/file", False)]:
            with self.subTest(path=path):
                self.assertEqual(self.denied("Write", file_path=path), blocked)
        self.assertFalse(self.denied("Bash", command="echo x >/a/b/out.txt"))
        self.assertTrue(self.denied("Bash", command="echo x >/a/bc/out.txt"))

    def test_config_dir_overrides_default_when_absolute(self):
        self.submit()
        for subfolder in ("plans", "projects"):
            path = f"/a/config/{subfolder}/note.md"
            self.assertFalse(self.denied(env={"CLAUDE_CONFIG_DIR": "/a/config"}, file_path=path))
            self.assertTrue(self.denied(env={"CLAUDE_CONFIG_DIR": "a/config"}, file_path=path))
        self.assertTrue(self.denied(env={"CLAUDE_CONFIG_DIR": "/a/config"}, file_path="/a/config/settings.json"))

    def test_state_directory_offset_and_expiration(self):
        fallback = self.home / ".cache/askthenbuild"
        self.note("An existing transcript entry.")
        self.submit()
        self.assertEqual(json.loads((fallback / "s1.json").read_text(encoding="utf-8")),
                         {"open": False, "changed": False, "offset": self.transcript.stat().st_size})
        data = self.home / "plugin-data"
        directory = data / "state"
        directory.mkdir(parents=True)
        expired = directory / "expired.json"
        expired.write_text("{}", encoding="utf-8")
        old = time.time() - 15 * 86400
        os.utime(expired, (old, old))
        self.env["CLAUDE_PLUGIN_DATA"] = str(data)
        self.submit("Don't ask.")
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["s1.json"])
        self.assertTrue(json.loads((directory / "s1.json").read_text(encoding="utf-8"))["open"])
        self.assertFalse(self.denied())

    def test_bash(self):
        cases = [
            ("git status --short 2>/dev/null | head", False), ("npm test 2>&1", False),
            ("ls > /tmp/list.txt", False), ("S=/tmp/x; jq . a.json > $S/b.json", False),
            ("awk '$1 >= 3' a.txt", False), ("grep -n 'a => b' src/x.ts", False),
            ('grep "a > b" src/x.ts', False), ('echo "x" > "src/a b.ts"', True),
            ("python3 - <<'E'\nif a > b: print(a)\nE", False),
            ("echo x > src/a.ts", True), ("cat > src/a.ts <<'E'\nx\nE", True),
            ("echo x | tee -a README.md", True), ("sed -i '' 's/a/b/' src/a.ts", True),
            ("sed -n 1,5p src/a.ts", False), ("git commit -m x", True),
            ("cd /tmp/example && git commit -m x", False),
            ("python3 - <<'E'\nPath('a').write_text('x')\nE", True),
            (f"cd /tmp/a && sed -i '' s/a/b/ f; cd {PROJECT} && sed -i '' s/a/b/ f", True),
            ("cd /tmp/a && sed -i '' s/a/b/ f", False), ("S=/tmp/x; cd $S; echo a > b.txt", False),
            ("python3 - <<'E'\nopen('a.ts','w').write(s)\nE\ncd /tmp/a; ls", True),
            ("cd /tmp/a; python3 - <<'E'\nopen('a.ts','w').write(s)\nE", False),
            ("python3 -c \"open('/tmp/a.ts','w').write(s)\"", False),
            ("python3 - <<'E'\nS='/tmp/x'\nopen(S+'/a','w').write(s)\nE", False),
            ("python3 - <<'E'\nS='/tmp/x'\nopen(f'{S}/a','w').write(s)\nE", False),
            ("cat > /tmp/y.py <<'E'\nS='/tmp/x'\nopen(S+'/a.sql','w').write(s)\nE", False),
            ("python3 - <<'E'\nS='src'\nopen(S+'/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nopen(S+'/../../home/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nS='src'\nopen(S+'/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nfor S in names:\n    open(S,'w').write(s)\nE", True),
            ("python3 - <<'E'\np='/tmp/x'\ndef f(p):\n    open(p,'w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nfrom paths import *\nopen(S+'/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x/'\nopen(S+name,'w').write(s)\nE", True),
            ("S=/tmp/x; python3 - <<'E'\nopen(S+'/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nE\npython3 - <<'E'\nopen(S+'/a','w').write(s)\nE", True),
            ("python3 - <<'E'\nS='/tmp/x'\nopen(S+'/a','w').write(s)\nopen('src/a','w').write(s)\nE", True),
            (f"cd /tmp; python3 -c \"Path('{PROJECT}/a').write_text('x')\"", True),
            (f"S=/tmp/x; R={PROJECT}; K=$R/docs; cd $S; cp a.py $K/a.py", True),
            ("rm -rf build", True), ("rm -rf /tmp/x", False), ("cp a.png /tmp/b.png", False),
            ("cp /tmp/b.png a.png", True), ("mv local /tmp/x", True), ("mv /tmp/x /tmp/y", False),
            ("rsync -a /tmp/source ./", True), ("rsync -a ./ /tmp/target/", False),
            ("git merge x", True), ("git reset --hard", True), ("git status && git log | head", False),
            (f"git -C {PROJECT} push", True), ("git -C /tmp/x commit -m a", False),
            ("gh pr view 3", False), ("gh pr merge 3", True), ("vercel env ls", False),
            ("vercel --prod", True), ("supabase db push", True), ("supabase functions deploy foo", True),
            ('grep -rn "rm -rf" .', False),
            ("sudo rm -rf src", True), ("sudo -n rm -rf src", True),
            ("command rm a.txt", True), ("env A=1 rm a.txt", True),
            ("rmdir src", True), ("unlink a.txt", True), ("truncate -s 0 a.txt", True),
            ("shred -u a.txt", True), ('find . -name "*.js" -delete', True),
            (r"find src -type f -exec rm {} \;", True),
            ("find src -name x | xargs rm -f", True), ("git ls-files | xargs rm", True),
            ("git checkout -- .", True), ("git checkout -- src/a.ts", True),
            ("git checkout .", True), ("git checkout HEAD -- a", True),
            ("git checkout -f main", True), ("git switch --discard-changes main", True),
            ("git stash", True), ("git stash push -m x", True), ("git stash drop", True),
            ("git stash clear", True), ("git stash pop", True),
            ("git branch -D old", True), ("git branch -d old", True),
            ("git tag -d v1", True), ("git worktree remove x", True),
            (f"git -C {PROJECT} checkout -- .", True), (f"git -C {PROJECT} stash", True),
            ("npm publish", True), ("pnpm publish", True), ("yarn publish", True),
            ("yarn npm publish", True), ("bun publish", True), ("npm unpublish x", True),
            ("cargo publish", True), ("twine upload dist/*", True),
            ("python3 -m twine upload dist/*", True), ("gem push a.gem", True),
            ("docker push x/y", True), ("netlify deploy --prod", True),
            ("wrangler deploy", True), ("npx wrangler deploy", True), ("firebase deploy", True),
            ("fly deploy", True), ("gh release upload v1 a.zip", True), ("vercel rm x", True),
            ("supabase db reset", True), ("supabase functions delete foo", True),
            ("sudo rm -rf /tmp/x", False), ("find /tmp/x -delete", False),
            ("find /tmp/x -type f | xargs rm", False), ("truncate -s 0 /tmp/a", False),
            ("rmdir /tmp/x", False), ('find . -name "*.js"', False),
            (r"find . -name x -exec grep -n a {} \;", False),
            ('find . -type f | xargs grep -n "rm"', False),
            ("git checkout main", False), ("git checkout -b new", False),
            ("git switch main", False), ("git switch -c new", False),
            ("git stash list", False), ("git stash show -p", False),
            ("git branch", False), ("git branch -a", False), ("git branch new", False),
            ("git tag", False), ("git worktree list", False),
            ("cd /tmp/x && git checkout -- .", False), ("git -C /tmp/x stash", False),
            ("npm publish --dry-run", False), ("cargo publish --dry-run", False),
            ("npm test", False), ("npm run build", False), ("docker ps", False),
            ("gh release view v1", False), ("netlify status", False),
            ('grep -rn "npm publish" .', False), ('grep -rn "git stash" docs', False),
            ('echo "find . -delete"', False), ("man truncate", False),
            ('git log --grep="docker push"', False),
            ("true; nohup env A=1 time bunx wrangler deploy", True),
            ("if true; then pnpm dlx wrangler deploy; fi", True),
            ("while true; do command cp a b; done", True),
            ("true & (unlink a.txt)", True), ("true\nshred a.txt", True),
            ("sudo -u root time truncate --size 0 /tmp/a", False),
            (r"find /tmp/x -exec sudo rm {} \;", False),
            ("find . -print0 | xargs -0 -I {} rm {}", True), ("sudo -u bob rm -rf src", True),
            ("cd /tmp/x && bun publish", False),
            ("a " * 10000, False), ("sudo " * 4000, False),
        ]
        self.assert_gated_cases(("Bash", {"command": command}, blocked) for command, blocked in cases)

    def test_connectors_and_sql(self):
        self.submit()
        for tool, inputs, blocked in [
            (SHEETS + "update_values", {}, True), (SHEETS + "batch_clear_values", {}, True),
            (SHEETS + "get_values", {}, False), (DATABASE + "apply_migration", {}, True),
            (DATABASE + "execute_sql", {"query": "select created_at from x where s='update'"}, False),
            (DATABASE + "execute_sql", {"query": "UPDATE x SET a=1"}, True),
            ("mcp__claude-artifacts__publish_files", {}, True),
            ("mcp__claude-artifacts__read_artifact", {}, False),
            ("mcp__claude_ai_My_Connector__append_rows", {}, True),
            ("mcp__claude_ai_My_Connector__get_rows", {}, False),
            ("mcp__claude_ai_My_Connector__execute_sql", {"query": "CREATE TABLE items (id int)"}, True),
            ("mcp__local__execute_sql", {"query": "CREATE TABLE items (id int)"}, True),
        ]:
            with self.subTest(tool=tool, inputs=inputs):
                self.assertEqual(self.denied(tool, **inputs), blocked)
        for option in ("false", "0", "true", "1"):
            enabled = option in ("true", "1")
            env = {"CLAUDE_PLUGIN_OPTION_CONNECTORS": option}
            self.assertEqual(self.denied(SHEETS + "update_values", env=env), enabled)
            self.assertEqual(self.denied(DATABASE + "execute_sql", env=env, query="DROP TABLE items"), enabled)
            self.assertTrue(self.denied(env=env))

    def test_manifest_versions_and_matcher(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["timeout"], 30)
        self.assertNotIn("matcher", hooks["Stop"][0])
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["timeout"], 10)
        matcher = re.compile(hooks["PreToolUse"][0]["matcher"])
        cases = {
            "Edit": {"file_path": "a"}, "Write": {"file_path": "a"}, "MultiEdit": {"file_path": "a"},
            "NotebookEdit": {"notebook_path": "a"}, "Bash": {"command": "echo x > a"},
        }
        verbs = ("create", "update", "append", "insert", "delete", "clear", "write", "edit", "publish",
                 "apply", "deploy", "merge", "copy", "trash", "share", "use_figma", "batch_update", "execute_sql")
        for server in (SHEETS, "mcp__claude_ai_My_Connector__", "mcp__claude-artifacts__"):
            for verb in verbs:
                cases[server + verb] = {"query": "UPDATE x SET a=1"}
        self.assert_gated_cases(((tool, inputs, True) for tool, inputs in cases.items()), matcher)
        plugin, marketplace = (json.loads((ROOT / ".claude-plugin" / name).read_text(encoding="utf-8"))
                               for name in ("plugin.json", "marketplace.json"))
        entry = next(item for item in marketplace["plugins"] if item["name"] == plugin["name"])
        self.assertEqual(plugin["version"], entry["version"])
        option = plugin["userConfig"]["question_log"]
        self.assertEqual(option["type"], "boolean")
        self.assertIs(option["default"], False)

    def test_malformed_stdin_fails_open_without_output(self):
        for raw in ("", "{", "[]", "null",
                    '{"hook_event_name":"PreToolUse","session_id":"s1","tool_name":"Edit","tool_input":null}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.run_hook(raw), "")

    def test_reads_stdin_when_select_cannot_poll_it(self):
        read_input = runpy.run_path(str(HOOK))["read_input"]
        with patch("sys.stdin", io.StringIO('{"hook_event_name":"PreToolUse"}')):
            with patch("select.select", side_effect=OSError("stdin is not a socket")):
                self.assertEqual(read_input(), {"hook_event_name": "PreToolUse"})

    def test_command_start_quotes_help_dry_run_and_subshell(self):
        cases = [
            ("git merge-base --is-ancestor a b", None),
            ("git merge-tree a b", None),
            ("rg 'git push' docs/", None),
            ('rg "git commit|git push" .', None),
            ("git log --grep='git commit'", None),
            ("gh pr create --help", None),
            ("git push --dry-run", None),
            ('rm "/tmp/a (1).txt"', None),
            ("git push", "publish"),
            ("cd x && git commit -m y", "publish"),
            ('git commit -m "a (b); c"', "publish"),
            ('bash -c "git push"', "publish"),
            ('bash -lc "rm src/a.py"', "file"),
            ("sh -c 'git commit -m x'", "publish"),
            ("cd /tmp && bash -c 'git push'", None),
            ("gh pr create --title x", "publish"),
        ]
        self.assert_gated_cases(("Bash", {"command": cmd}, expected) for cmd, expected in cases)

    def test_inplace_conditions_interpreters_and_sql(self):
        bash_cases = [
            ("sed -i '' 's/a/b/' /tmp/f", None),
            ("sed -i.bak 's/a/b/' /tmp/f", None),
            ("sed -i.bak -e 's/a/b/' /tmp/a /tmp/b", None),
            ("perl -pi -e 's/a/b/' /tmp/f", None),
            ("sed -i '' 's/a/b/' src/f", "file"),
            ("sed -i.bak -e 's/a/b/' /tmp/a src/b", "file"),
            ("perl -pi -e 's/a/b/' src/f", "file"),
            ("sed -i '' 's/a/b/'", "file"),
            ("if [[ $a > 2 ]]; then echo ok; fi", None),
            ("if (( a > b )); then echo ok; fi", None),
            ("x=$(( a > b ))", None),
            ("(( a > b )) && echo x > src/a.txt", "file"),
            ("cat > /tmp/brief.md <<'EOF'\nopen(p, 'w')\nEOF", None),
            ("cat > /tmp/x.py <<'EOF'\nopen('src/a.py', 'w')\nEOF\npython3 /tmp/x.py", "file"),
        ]
        self.assert_gated_cases(("Bash", {"command": cmd}, expected) for cmd, expected in bash_cases)
        sql_cases = [
            ("mcp__any__execute_sql", {"query": "select * from t where n ilike '%drop%'"}, None),
            ("mcp__any__execute_sql", {"query": "select * from t -- drop table t"}, None),
            ("mcp__any__execute_sql", {"query": "select /* delete from t */ 1"}, None),
            ("mcp__any__execute_sql", {"query": "drop table t"}, "file"),
            ("mcp__any__execute_sql", {"query": "EXECUTE 'DROP TABLE t'"}, "file"),
            ("mcp__any__execute_sql", {"query": "DO 'BEGIN DELETE FROM t; END'"}, "file"),
        ]
        self.assert_gated_cases(sql_cases)

    def test_escapes_and_script_deletes(self):
        gated = runpy.run_path(str(HOOK))["gated"]
        env = {"HOME": "/home/example", "USERPROFILE": "/home/example", "PATH": os.environ["PATH"]}
        cases = [
            ("rm $HOME/a.txt", "file"),
            ("rm ${HOME}/.cache/a.txt", None),
            ("echo x > $PWD/a.txt", "file"),
            ("rm $UNKNOWN/a.txt", None),
            ("/bin/rm -rf build", "file"),
            ("/bin/rm -rf /tmp/x", None),
            ("/usr/bin/git commit -m x", "publish"),
            ("git -c user.name=a commit -m x", "publish"),
            ("git --no-pager commit -m x", "publish"),
            ("git -C /tmp/x -c user.name=a commit -m x", None),
            (f"git -C {PROJECT} -c user.name=a push", "publish"),
            ("git checkout existing.py", "publish"),
            ("git checkout main-branch", None),
            ("npm run deploy", "publish"),
            ("pnpm run release", "publish"),
            ("yarn run publish", "publish"),
            ("bun run release:prod", "publish"),
            ("./deploy.sh", "publish"),
            ("bash scripts/release.sh", "publish"),
            ("gh workflow run ci.yml", "publish"),
            ("gh workflow run --help", None),
            ('python3 -c "Path(\'src/a.py\').unlink()"', "file"),
            ('python3 -c "Path(\'/tmp/a.py\').unlink()"', None),
            ('python3 -c "Path(p).unlink()"', None),
            ('python3 -c "Path(\'src/dir\').rmdir()"', "file"),
            ('python3 -c "os.remove(\'src/a.py\')"', "file"),
            ('python3 -c "os.unlink(\'/tmp/a.py\')"', None),
            ('python3 -c "os.rename(\'/tmp/a\', \'src/b\')"', "file"),
            ('python3 -c "os.replace(\'/tmp/a\', \'/tmp/b\')"', None),
            ('python3 -c "shutil.rmtree(\'build\')"', "file"),
            ('python3 -c "shutil.move(a, b)"', None),
            ("python3 - <<'EOF'\nP = 'src/a.py'\nPath(P).unlink()\nEOF", "file"),
            ("python3 - <<'EOF'\nP = '/tmp/a.py'\nPath(P).unlink()\nEOF", None),
        ]
        with patch.dict(os.environ, env, clear=True), patch("os.path.exists", side_effect=lambda p: p == f"{PROJECT}/existing.py"):
            for cmd, expected in cases:
                with self.subTest(cmd=cmd):
                    self.assertEqual(gated(dict(tool_name="Bash", tool_input={"command": cmd}, cwd=PROJECT)), expected)

    def test_any_mcp_operations_and_matcher(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        matcher = re.compile(hooks["PreToolUse"][0]["matcher"])
        for op in ("apply_migration", "deploy_edge_function", "merge_branch", "reset_branch", "delete_branch"):
            tool = f"mcp__supabase_local__{op}"
            self.assertIsNotNone(matcher.fullmatch(tool))
            self.assert_gated_cases([(tool, {}, "file")])
        self.assertIsNone(matcher.fullmatch("mcp__ccd_turn__update_plan"))
        self.assert_gated_cases([("mcp__ccd_turn__update_plan", {}, None)])
        self.submit()
        env = {"CLAUDE_PLUGIN_OPTION_CONNECTORS": "false"}
        self.assertFalse(self.denied("mcp__supabase_local__apply_migration", env=env))
        self.assertFalse(self.denied("mcp__supabase_local__execute_sql", env=env, query="DROP TABLE t"))

    def test_publish_kind_and_stop_behavior(self):
        self.env["CLAUDE_PLUGIN_OPTION_QUESTION_LOG"] = "true"
        self.submit()
        self.assertTrue(self.denied("Bash", command="git push"))
        self.note("Clear: pushing the already committed branch to origin.")
        self.assertFalse(self.denied("Bash", command="git push"))
        self.assertEqual(self.hook("Stop"), {})
        self.assertFalse(self.denied("Edit", file_path=f"{PROJECT}/a.py"))
        self.assertIn("additionalContext", self.hook("Stop"))
        self.assert_gated_cases([("Bash", {"command": "echo x > src/a.txt && git push"}, "file")])
        log = self.home / ".cache/askthenbuild/questions.jsonl"
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["event"], r.get("kind")) for r in rows],
                         [("gate", None), ("refused", "publish"), ("note", "publish")])

    def test_button_approval_approvals_and_gate_log(self):
        self.env["CLAUDE_PLUGIN_OPTION_QUESTION_LOG"] = "true"
        plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertNotIn("anywhere", plugin["userConfig"]["skip_phrase"]["description"].lower())
        for prompt in ("do that", "please do", "Yes, please do!"):
            self.submit()
            self.assertEqual(self.submit(prompt), {})
            self.assertFalse(self.denied())
        # 9b: exact commit prompt and <create-pr-command>
        for prompt in ("Çalışma ağacındaki değişiklikleri anlamlı bir mesajla commit edin.",
                       "<create-pr-command>\nCreate PR"):
            self.assertEqual(self.submit(prompt), {})
            self.assertFalse(self.denied())
        # 9a: valid two-line button reply after assistant question
        self.note("Which option should I use? *`")
        self.assertEqual(self.submit("Option A\nUse the blue theme"), {})
        self.assertFalse(self.denied())
        # Self already written to transcript + tool_result ignored
        self.note("Proceed with migration?")
        self.record({"type": "tool_result", "tool_use_id": "1", "content": "ok"}, type="user")
        self.record({"type": "text", "text": "Yes, migrate\nApply to dev"}, type="user")
        self.assertEqual(self.submit("Yes, migrate\nApply to dev"), {})
        self.assertFalse(self.denied())
        # Another real user message after assistant question breaks button
        self.note("Proceed?")
        self.record({"type": "text", "text": "Wait a second"}, type="user")
        self.assertIn("additionalContext", self.submit("Option A\nApply now"))
        self.assertTrue(self.denied())
        # Sidechain assistant question ignored, non-question assistant ignored, invalid shapes ignored
        self.note("Done.")
        self.note("Sidechain question?", isSidechain=True)
        self.assertIn("additionalContext", self.submit("Option A\nApply now"))
        self.assertTrue(self.denied())
        self.note("Which one?")
        for bad in ("Single line", "Line 1\n\nLine 2", "L1\nL2\nL3", "A" * 61 + "\nB",
                    "A\n" + "B" * 300, "Option?\nDetails", "Option\nDetails?",
                    "Option:\nDetails", "Option,\nDetails",
                    "Option A\n<pasted_content>x</pasted_content>"):
            with self.subTest(bad=bad):
                self.assertIn("additionalContext", self.submit(bad))
                self.assertTrue(self.denied())
        # Missing transcript fails closed (not button)
        self.assertIn("additionalContext", self.submit("Option A\nApply now", transcript_path=str(self.home / "nope.jsonl")))
        self.assertTrue(self.denied())
        # Large transcript (>256 KB) with truncated first line
        big = self.home / "big.jsonl"
        with big.open("w", encoding="utf-8") as stream:
            for _ in range(3000):
                stream.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 100}]}}) + "\n")
            stream.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Ready?"}]}}) + "\n")
        self.assertEqual(self.submit("Ship it\nDeploy now", transcript_path=str(big)), {})
        self.assertFalse(self.denied())
        # Verify gate log has all why values and no prompt text
        log = self.home / ".cache/askthenbuild/questions.jsonl"
        self.submit("Add dark mode, don't ask.")
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if json.loads(line)["event"] == "gate"]
        self.assertTrue({"skip", "approval", "button", "request"}.issubset({r["why"] for r in rows}))
        for row in rows:
            self.assertNotIn("prompt", row)

    def test_repeated_run_for_one_message(self):
        self.env["CLAUDE_PLUGIN_OPTION_QUESTION_LOG"] = "true"
        question, button = "Which option?", "Option A is right\nUse the blue theme"
        self.note(question)
        # Same message twice: the approval stays, also when only spacing changed or text was added.
        for i, second in enumerate((button, button.replace("\n", " "), button + "\nadded by the app", "added\n" + button)):
            with self.subTest(second=second):
                n = {"prompt_id": f"p{i}"}
                self.assertEqual(self.submit(button, **n), {})
                self.assertEqual(self.submit(second, **n), {})
                self.assertFalse(self.denied())
        # Same request twice: instructions once, gate still closed; the order does not matter for an approval.
        self.assertIn("additionalContext", self.submit(prompt_id="k1"))
        self.assertEqual(self.submit(prompt_id="k1"), {})
        self.assertTrue(self.denied())
        self.assertIn("additionalContext", self.submit(button.replace("\n", " "), prompt_id="k2"))
        self.assertEqual(self.submit(button, prompt_id="k2"), {})
        self.assertFalse(self.denied())
        # An answer given between the two runs is kept.
        self.submit(prompt_id="k3")
        self.hook("PostToolUse", tool_name="AskUserQuestion", tool_response={"answers": {"Q?": "Blue"}})
        self.submit(prompt_id="k3")
        self.assertFalse(self.denied())
        # A different message still closes the gate, even right after an approval in the same turn.
        self.assertEqual(self.submit("ok", prompt_id="k4"), {})
        self.assertIn("additionalContext", self.submit("ok, delete the old screens too", prompt_id="k4"))
        self.assertTrue(self.denied())
        # A new request, or the same one later, is handled as before.
        self.submit("ok", prompt_id="k5")
        self.assertIn("additionalContext", self.submit(prompt_id="k6"))
        path = self.home / ".cache/askthenbuild/s1.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("dark", json.dumps(state))
        path.write_text(json.dumps({**state, "at": state["at"] - 60}), encoding="utf-8")
        self.assertIn("additionalContext", self.submit(prompt_id="k6"))
        path.write_text(json.dumps({"prompt_id": "k6"}), encoding="utf-8")
        self.assertIn("additionalContext", self.submit(prompt_id="k6"))
        log = self.home / ".cache/askthenbuild/questions.jsonl"
        events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events.count("repeat"), 7)

    def test_commands_hidden_by_quotes_and_comments(self):
        self.submit()
        for command in ('git commit -m "add --help flag"', 'echo "$(rm -rf src)"', "# it's\ngit push\n# isn't",
                        "if git push; then echo a; fi", "timeout 60 git push", "{ git push; }",
                        "find . \\( -name a -o -name b \\) -delete"):
            with self.subTest(command):
                self.assertTrue(self.denied("Bash", command=command))
        for command in ("perl -MList::Util=sum -e 'print 1' a.txt", 'echo "' + "\\" * 80 + "\n"):
            with self.subTest(command):
                self.assertFalse(self.denied("Bash", command=command))


if __name__ == "__main__":
    unittest.main()
