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
        if self._testMethodName != "test_waits_for_late_transcript":
            source = HOOK.read_text(encoding="utf-8")
            self.assertIn("NOTE_WAIT = 2.0", source)
            shortened = self.home / HOOK.name
            shortened.write_text(source.replace("NOTE_WAIT = 2.0", "NOTE_WAIT = 0.0"), encoding="utf-8")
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
                    self.assertEqual(gated(dict(tool_name=tool, tool_input=inputs, cwd=PROJECT)), blocked)
                    if matcher is not None:
                        self.assertIsNotNone(matcher.fullmatch(tool))

    def test_new_request_closes_gate_and_retries_stay_closed(self):
        self.assertIn("the gate is closed", self.submit()["additionalContext"])
        self.assertTrue(self.denied())
        self.assertTrue(self.denied())

    def test_reminder_asks_about_unapproved_changes_and_later_choices(self):
        context = self.submit()["additionalContext"]
        for part in ("not enough for new behavior", "ask with the question card", "ask before you apply it",
                     "only when you are about to change, delete or publish something",
                     "never for reading, research or answers", "only once per request unless a change is refused",
                     "one open question in plain text with no suggested answers", "depends on another open answer",
                     "what the answer changes", "what you would do yourself"):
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
                         {"open": False, "offset": self.transcript.stat().st_size})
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
            ("mcp__local__execute_sql", {"query": "CREATE TABLE items (id int)"}, False),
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


if __name__ == "__main__":
    unittest.main()
