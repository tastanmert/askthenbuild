#!/usr/bin/env python3
"""Hold changes until the current request has a clear direction."""
import ast
import json
import os
import re
import select
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

OPTIONS = "CLAUDE_PLUGIN_OPTION_"
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
OPEN_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
CONNECTOR = re.compile(r"mcp__(?:[0-9a-f]{8}-[0-9a-f-]{27}|claude_ai_.+|claude-artifacts)")
CONNECTOR_WRITE = re.compile(r"(?:batch_)?(?:create|update|append|insert|delete|clear|write|edit|"
                             r"publish|apply|deploy|merge|copy|trash|share|use_figma)")
SQL_WRITE = re.compile(r"\b(insert\s+into|update\s+\S+\s+set|delete\s+from|alter|create|drop|"
                       r"truncate|grant|revoke)\b", re.I)
GIT_WRITE = re.compile(r"\bgit\s+(apply|commit|push|mv|rm|merge|rebase|reset|restore|clean|cherry-pick|revert)\b")
REMOTE = re.compile(r"\bgh\s+(pr|release|repo|issue)\s+(create|merge|close|edit|comment|delete)\b"
                    r"|\bvercel\s+(deploy|--prod|env\s+(add|rm)|remove|promote|rollback)\b"
                    r"|\bsupabase\s+(db\s+push|functions\s+deploy)\b")
CD = re.compile(r"""(?:^|(?<=[;&|\n(]))\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|)]+)""")
# Commands count only where a command can start, so searching for "npm publish" stays free.
START = (r"(?:^|[;&|\n(]|\b(?:then|do))[ \t]*(?:(?:sudo(?:[ \t]+-u[ \t]+\S+|[ \t]+-(?!u[ \t])\S+)*"
         r"|env|command|nohup|time|npx|bunx|pnpm[ \t]+dlx|\w+=\S*)[ \t]+)*")
RISKY = re.compile(START + r"""(?:
    git\s+(?:checkout\s(?:[^\n;&|]*\s)?(?:-f|--force|--|\.)(?!\S) | stash\b(?!\s+(?:list|show)\b)
            | switch\s(?:[^\n;&|]*\s)?(?:-f|--force|--discard-changes)(?!\S)
            | (?:branch|tag)\s(?:[^\n;&|]*\s)?(?:-[dD]|--delete)(?!\S) | worktree\s+remove\b)
    | (?:npm|pnpm|yarn(?:\s+npm)?|bun|cargo)\s+publish\b(?![^\n;&|]*--dry-run)
    | npm\s+unpublish\b | (?:python3?\s+-m\s+)?twine\s+upload\b | (?:gem|docker)\s+push\b
    | (?:netlify|wrangler|firebase|fly)\s+deploy\b | gh\s+release\s+upload\b | vercel\s+rm\b
    | supabase\s+(?:db\s+reset|functions\s+delete)\b)""", re.X)
# These name their targets, so temporary folders stay free.
FILE_VERB = re.compile(START + r"(rm|mv|cp|rsync|rmdir|unlink|truncate|shred)\s+([^\n;&|<>()]+)")
FIND = re.compile(START + r"find\s+([^\n;&|]*)")
FIND_DELETES = re.compile(r"\s-delete\b|\s-exec(?:dir)?\s+(?:sudo\s+)?rm\b")
XARGS_RM = re.compile(r"\|\s*xargs\s+(?:-\S+\s+(?:(?:\d+|\{\})\s+)?)*(?:sudo\s+)?rm\b")
HEREDOC = re.compile(r"""<<-?\s*["']?(\w+)["']?[^\n]*\n(.*?)^\s*\1\s*$""", re.S | re.M)
NOTE_WAIT = 2.0
CALL_WAIT = 20.0
AGENT_REPORT = re.compile(r"(?:Another Claude session sent a message:\s+)?<agent-message\b", re.I)
DECISIONS = re.compile(r"^[ \t#*_>\-]*My decisions[*_]*[ \t]*(?::|$)", re.I | re.M)
UNSURE = ("Not sure, show me an example", "Emin değilim, örnek göster")
NO_ANSWER = re.compile(r"\[(?:No preference\]|User dismissed|User did not answer)")
AUTO = re.compile(r"<(task-notification|ci-monitor-event|side-sessions-event|relay|wake|project|"
                  r"local-command|command-|bash-)", re.I)
APPROVALS = (r"(?:yes|yep|yeah|ok|okay|sure|go|go ahead|do it|continue|proceed|approved|sounds good|looks good|"
             r"lgtm|please|thanks|thank you|all of them|both|"
             r"evet|tamam|tamamdır|olur|okey|onay|onaylıyorum|onayladım|aynen|devam|devam et|başla|başlayalım|uygula|"
             r"yap|hadi|kabul|lütfen|teşekkürler|et|hepsini|ikisini de)")
SHORT_OK = re.compile(rf"{APPROVALS}(?:[\s,.!]+{APPROVALS})*[\s,.!]*")
APOSTROPHES = str.maketrans("\u2018\u2019", "''")
QUOTED = re.compile(r""" "[^"\n]*" | `[^`\n]*` | \u201c[^\u201d]*\u201d | \xab[^\xbb]*\xbb
                        | (?<!\w)'(?:[^'\n]|(?<=\w)'(?=\w))*' """, re.X)
CONTEXT = (
    "askthenbuild: the gate is closed for this request. Before the first file change, settle the direction with the "
    "user. If the goal, what must stay as it is, what done looks like, or a matter of taste is unclear and would "
    "change the result, look at the code first, then ask. Look up what the code, docs or history can tell you; ask "
    "only for preferences and for what only the user knows. If every likely answer leads to the same result, do not "
    "ask. If you do not know what the change is for, ask that first, as one open question in plain text with no "
    "suggested answers. Otherwise use AskUserQuestion: short questions with concrete options, the one that matters "
    "most first, as many rounds as you need. Leave a question that depends on another open answer for the next round. "
    "Write for someone who has not seen your work: what you are doing, what is undecided, what the answer changes, "
    "and what you would do yourself, so the user can accept it as a whole. For a matter of taste or looks, make the "
    "last option `Not sure, show me an example`; if it is chosen, show a concrete example and ask again. Point out "
    "what the user has not thought of and offer a better idea if you have one. If the request conflicts with an "
    "earlier decision or works against its own goal, stop, say why and ask. If the request is really clear, do not "
    "ask; write one visible line on its own, at most 150 characters, in the user's language but with this exact "
    "label: `{label}: <what you understood and why no question is needed>`. Longer text may not reach the gate. Write "
    "it only when you are about to change, delete or publish something, never for reading, research or answers, and "
    "only once per request unless a change is refused. That line is not enough for new behavior, a design direction, "
    "a deletion or a release that the user has not approved: ask with the question card. If a choice that changes "
    "what the user will see comes up later, while you work, stop and ask before you apply it; do not report it "
    "afterwards. When files changed, end your last message with `My decisions:` and one line for each smaller choice "
    "the request did not state and you made yourself, with the other way; write `My decisions: none.` if there was "
    "none. Reading, searching and running tests are always allowed."
)
STOP_CONTEXT = (
    "askthenbuild: files changed for this request and the last message has no `My decisions:` section. Add it now in "
    "the user's language but with this exact label: one line for each choice the request did not state and you made "
    "yourself, with what you did and the other way. If there was none, write `My decisions: none.` Do not repeat the "
    "previous message."
)
SKIP_CONTEXT = ("askthenbuild: the user asked you to start without questions. List your assumptions at the end "
                "under `My decisions:`, and still ask before anything that cannot be undone.")
DENY = (
    "askthenbuild: for this request no question has been answered and no `{label}:` line has been written yet. "
    "If something that changes the result is unclear, ask with AskUserQuestion. If the request is clear, write "
    "`{label}: <what you understood and why no question is needed>` as a line of its own, at most 150 characters, "
    "then repeat this step. If you already wrote it, it was too long to be recorded; write it again, shorter. "
    "Do not make this change with another tool."
)


def read_input():
    if sys.stdin.isatty():
        return {}
    try:
        ready = select.select([sys.stdin], [], [], 0.5)[0]
    except (OSError, TypeError, ValueError):
        ready = True  # Windows select only supports sockets.
    return json.loads(sys.stdin.read() or "{}") if ready else {}


def option_list(name):
    return [item.strip() for item in os.environ.get(OPTIONS + name, "").split(",") if item.strip()]


def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(state), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def cleanup(directory):
    cutoff = time.time() - 14 * 86400
    for path in directory.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:
            pass


def skips_questions(prompt):
    text = QUOTED.sub("\x00", prompt.translate(APOSTROPHES))
    for phrase in option_list("SKIP_PHRASE") or ["don't ask"]:
        words = r"\s+".join(re.escape(word) for word in phrase.translate(APOSTROPHES).split())
        if re.search(rf"""(?<![\w"'\x60\u201c\u201d\xab\xbb]){words}(?=[^\S\r\n]*(?:$|[\r\n,.!?;:)\]\}}\-\u2013\u2014]))""",
                     text, re.I):
            return True
    return False


def wait_for_note(transcript, offset, note, call_id):
    """Wait for the note or the call's own row: a message is recorded when it ends, but its tools can start earlier."""
    started = time.monotonic()
    until = started + (CALL_WAIT if call_id else NOTE_WAIT)
    pending = b""
    with open(transcript, "rb") as stream:
        stream.seek(offset)
        while True:
            while fragment := stream.readline():
                line = pending + fragment
                if not line.endswith(b"\n"):
                    pending = line
                    break
                pending = b""
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") != "assistant" or row.get("isSidechain"):
                    continue
                own_call = False
                for block in (row.get("message") or {}).get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    text = block.get("text") if block.get("type") == "text" else None
                    if block.get("type") == "tool_use":
                        own_call |= bool(call_id and block.get("id") == call_id)
                        if str(block.get("name")).endswith("update_plan"):
                            text = (block.get("input") or {}).get("intro")
                    match = note.search(text) if isinstance(text, str) else None
                    if match:
                        return match[0].strip(), round(time.monotonic() - started, 1)
                if own_call:
                    return None, round(time.monotonic() - started, 1)
            remaining = until - time.monotonic()
            if remaining <= 0:
                return None, round(time.monotonic() - started, 1)
            time.sleep(min(0.1, remaining))


def free_folders():
    home = Path.home()
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR", ""))
    if not config.is_absolute():
        config = home / ".claude"
    folders = (config / "plans", config / "projects", home / ".cache",
               tempfile.gettempdir(), "/tmp", "/var/folders", "/var/tmp", "/dev", *option_list("FREE_PATHS"))
    return tuple(Path(os.path.realpath(os.path.expanduser(folder))) for folder in folders)


def is_free(target, cwd, folders):
    target = os.path.expanduser(target.strip("\"'"))
    if not target or "$" in target or target.startswith("&"):
        return True
    full = Path(os.path.realpath(os.path.join(cwd or os.path.abspath(os.sep), target)))
    return any(folder == full or folder in full.parents for folder in folders)


def bash_writes(command, cwd, folders):
    names = dict(re.findall(r"""(?:^|[\s;&])(\w+)=("[^"]*"|'[^']*'|[^\s;&|]+)""", command))
    for _ in range(3):  # A variable can refer to another variable.
        command = re.sub(r"\$\{?(\w+)\}?", lambda m: names.get(m[1], m[0]).strip("\"'"), command)
    # A heredoc body and a quoted comparison are not shell redirections.
    shell = re.sub(r"""(<<-?\s*["']?(\w+)["']?[^\n]*\n).*?^[ \t]*\2[ \t]*$""", r"\1", command, flags=re.S | re.M)
    shell = re.sub(r"'[^']*'|\"[^\"]*\"", lambda m: "Q" if ">" in m[0] else m[0], shell)
    for text, check in ((shell, part_writes), (command, script_writes)):
        folder = cwd
        parts = CD.split(text)
        if check(parts[0], folder, folders):
            return True
        for destination, part in zip(parts[1::2], parts[2::2]):
            folder = os.path.join(folder or os.path.abspath(os.sep), os.path.expanduser(destination.strip("\"'")))
            if check(part, folder, folders):
                return True
    return False


def script_constants(body):
    """Names a script sets exactly once, to plain text. Anything less certain stays unknown."""
    try:
        nodes = list(ast.walk(ast.parse(body)))
    except Exception:
        return {}
    if any(isinstance(node, ast.alias) and node.name == "*" for node in nodes):
        return {}
    bound = [node.id for node in nodes if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)]
    bound += [node.arg for node in nodes if isinstance(node, ast.arg)]
    bound += [(node.asname or node.name).split(".")[0] for node in nodes if isinstance(node, ast.alias)]
    bound += [node.name for node in nodes
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler))]
    return {node.targets[0].id: node.value.value for node in nodes
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            and bound.count(node.targets[0].id) == 1}


def constant_path(expression, names):
    """The path an expression spells out, or None when part of it is unknown."""
    def value(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return names[node.id]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return value(node.left) + value(node.right)
        if isinstance(node, ast.JoinedStr):
            return "".join(map(value, node.values))
        if isinstance(node, ast.FormattedValue) and node.conversion == -1 and node.format_spec is None:
            return value(node.value)
        raise ValueError
    try:
        return value(ast.parse(expression.strip(), mode="eval").body)
    except Exception:
        return None


def script_writes(text, cwd, folders):
    patterns = (
        r"""(?:Path\(["']([^"'\n]+)["']\))?\.write_(?:text|bytes)\(""",
        r"""\bopen\((?:["']([^"'\n]+)["']|([^,\n]+)),\s*(?:mode\s*=\s*)?["'][wax]""",
    )
    bodies = [(match.start(2), match.end(2), script_constants(match[2])) for match in HEREDOC.finditer(text)]
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            target = match[1]
            if target is None and match.lastindex == 2:
                names = next((names for start, end, names in bodies if start <= match.start() < end), {})
                target = constant_path(match[2], names)
            if not is_free(target or ".", cwd, folders):
                return True
    return False


def file_targets(shell):
    """Paths that rm, cp, find -delete and similar commands would change."""
    targets = []
    for verb, args in FILE_VERB.findall(shell):
        if verb in ("truncate", "shred"):
            args = re.sub(r"(?<!\S)(?:-[sn]|--size|--iterations)\s+\S+", "", args)
        paths = [arg for arg in re.findall(r"\"[^\"]+\"|'[^']+'|\S+", args) if not arg.startswith("-")]
        targets += paths[-1:] if verb in ("cp", "rsync") else paths
    searches = [args for args in FIND.findall(shell) if FIND_DELETES.search(args)]
    for match in XARGS_RM.finditer(shell):
        source = FIND.match(re.split(r"[\n;&]", shell[:match.start()])[-1].strip())
        searches.append(source[1] if source else "")
    for args in searches:
        targets += re.split(r"(?:^|\s)(?:-|!|\\?\()", args)[0].split() or ["."]
    return targets


def part_writes(shell, cwd, folders):
    path = r"""("[^"]+"|'[^']+'|[^\s;&|<>()]+)"""
    targets = re.findall(r"(?<![<>=\-&\d])(?:&|1)?>{1,2}\|?\s*" + path, shell)
    targets += re.findall(r"\btee\s+(?:-a\s+)?" + path, shell)
    targets += file_targets(shell)
    if any(not is_free(target, cwd, folders) for target in targets):
        return True
    for folder, rest in re.findall(r"\bgit\s+-C\s+" + path + r"\s+([^\n;&|]+)", shell):
        if not is_free(folder, cwd, folders) and (GIT_WRITE.search("git " + rest) or RISKY.search("git " + rest)):
            return True
    return not is_free(".", cwd, folders) and bool(
        REMOTE.search(shell) or GIT_WRITE.search(shell) or RISKY.search(shell)
        or re.search(r"\b(sed|perl)\s+(-\S+\s+)*-\w*i", shell))


def gated(data):
    tool, inputs, cwd = data.get("tool_name") or "", data.get("tool_input") or {}, data.get("cwd")
    if tool in EDIT_TOOLS:
        return not is_free(inputs.get("file_path") or inputs.get("notebook_path") or "", cwd, free_folders())
    if tool == "Bash":
        return bash_writes(inputs.get("command") or "", cwd, free_folders())
    if os.environ.get(OPTIONS + "CONNECTORS", "true").strip().lower() in {"false", "0"}:
        return False
    server, _, operation = tool.rpartition("__")
    if CONNECTOR.fullmatch(server):
        if operation == "execute_sql":
            return bool(SQL_WRITE.search(inputs.get("query") or ""))
        return bool(CONNECTOR_WRITE.match(operation))
    return False


def answer_text(answer):
    return ", ".join(map(str, answer)) if isinstance(answer, list) else str(answer or "")


def answer_status(text, annotation, timed_out=False):
    if timed_out:
        return "skipped"
    if str(annotation.get("notes") or "").strip():
        return None
    text = text.strip()
    if not text or annotation.get("unanswered") or NO_ANSWER.match(text):
        return "skipped"
    if text.startswith(UNSURE):
        return "unsure"
    return None


def answered(response):
    """True when the user really answered at least one question on the card."""
    if not isinstance(response, dict):
        return bool(response) and not (isinstance(response, str) and response.strip().startswith(UNSURE))
    if response.get("afkTimeoutMs"):
        return False  # Nobody was there; the card closed by itself.
    if answer_status(answer_text(response.get("response")), {}) is None:
        return True
    annotations = response.get("annotations") or {}
    return any(answer_status(answer_text(answer), annotations.get(question) or {}) is None
               for question, answer in (response.get("answers") or {}).items())


def append_log(path, data, event, **fields):
    record = dict(t=datetime.now().isoformat(timespec="seconds"), session=data["session_id"],
                  prompt_id=data.get("prompt_id"), event=event, **fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def log_event(path, data, event, **fields):
    if path is None:
        return
    try:
        append_log(path, data, event, **fields)
    except Exception:
        pass


def log_questions(path, data):
    if path is None:
        return
    try:
        response = data.get("tool_response")
        if not isinstance(response, dict):
            response = {"response": response}
        questions = (data.get("tool_input") or {}).get("questions") or response.get("questions") or []
        for question in questions:
            title = question.get("question")
            answer = (response.get("answers") or {}).get(title)
            annotation = (response.get("annotations") or {}).get(title) or {}
            text = answer_text(answer)
            card_answer = not text.strip() and bool(answer_text(response.get("response")).strip())
            if card_answer:
                text = answer_text(response["response"])
            labels = [option["label"] for option in question.get("options") or []]
            recommended = next((label for label in labels if "(Recommended)" in label or "(Önerilen)" in label), None)
            result = answer_status(text, annotation, response.get("afkTimeoutMs"))
            if result is None:
                selections = answer if isinstance(answer, list) else text.split(", ")
                if card_answer:
                    result = "own"
                elif text == recommended:
                    result = "recommended"
                elif text in labels or (question.get("multiSelect") and all(item in labels for item in selections)):
                    result = "other"
                else:
                    result = "own"
            append_log(path, data, "question", header=question.get("header"), question=title, options=labels,
                       recommended=recommended, answer=text, notes=annotation.get("notes"), result=result)
    except Exception:
        pass


def emit(event, **fields):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **fields}}))


def main():
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli" or os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return
    data = read_input()
    event, session = data.get("hook_event_name"), data.get("session_id")
    if not session or "agent_id" in data:
        return
    name = re.sub(r"[^\w-]", "", session)[:80] + ".json"
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    directory = Path(plugin_data) / "state" if plugin_data else Path.home() / ".cache/askthenbuild"
    path = directory / name
    log_path = None
    if os.environ.get(OPTIONS + "QUESTION_LOG", "").strip().lower() in {"true", "1"}:
        log_path = (Path(plugin_data) if plugin_data else directory) / "questions.jsonl"
    label = os.environ.get(OPTIONS + "NOTE_LABEL", "").strip().rstrip(":").strip() or "Clear"
    transcript = data.get("transcript_path")
    if event == "UserPromptSubmit":
        prompt = re.sub(r"<system-reminder>.*?</system-reminder>", "", data.get("prompt") or "", flags=re.S)
        prompt = re.sub(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", "\x00", prompt, flags=re.S).strip()
        if not prompt or AUTO.match(prompt) or AGENT_REPORT.match(prompt) or prompt.startswith("/"):
            return
        skip = skips_questions(prompt)
        opened = skip or any(SHORT_OK.fullmatch(lower) for lower in (
            prompt.lower(), prompt.replace("\u0130", "i").replace("I", "\u0131").lower()))
        try:
            offset = os.path.getsize(transcript)
        except FileNotFoundError:
            offset = 0  # The first request can arrive before the transcript exists.
        save(path, {"open": opened, "changed": False, "offset": offset})
        cleanup(directory)
        if skip or not opened:
            emit(event, additionalContext=SKIP_CONTEXT if skip else CONTEXT.format(label=label))
        return
    tool = data.get("tool_name")
    if event == "PostToolUse" and tool == "AskUserQuestion":
        log_questions(log_path, data)
    state = json.loads(path.read_text(encoding="utf-8"))
    if event == "Stop":
        if (state.get("changed") and not state.get("reminded") and data.get("stop_hook_active") is not True
                and not data.get("background_tasks") and not DECISIONS.search(data.get("last_assistant_message") or "")):
            save(path, {**state, "reminded": True})
            emit(event, additionalContext=STOP_CONTEXT)
    elif event == "PostToolUse" and tool in OPEN_TOOLS:
        if not state.get("open") and (tool != "AskUserQuestion" or answered(data.get("tool_response"))):
            save(path, {**state, "open": True})
    elif event == "PreToolUse" and gated(data):
        if state.get("open"):
            if not state.get("changed"):
                save(path, {**state, "changed": True})
            return
        # The note may also follow a finished sentence on the same line.
        note = re.compile(rf"(?:^[ \t*_>`\-]*|(?<=[.!?…][ \t])[*_]*){re.escape(label)}[*_`]*:[*_`]*[ \t]*\S.{{14,}}", re.M)
        try:
            found, waited = wait_for_note(transcript, state.get("offset", 0), note, data.get("tool_use_id"))
        except (OSError, TypeError):
            if not state.get("changed"):
                save(path, {**state, "changed": True})
            return
        if found is None:
            log_event(log_path, data, "refused", tool=tool, waited=waited)
            emit(event, permissionDecision="deny", permissionDecisionReason=DENY.format(label=label))
            return
        save(path, {**state, "open": True, "changed": True})
        log_event(log_path, data, "note", text=found[:300], waited=waited)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
