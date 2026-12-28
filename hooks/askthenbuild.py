#!/usr/bin/env python3
"""Hold changes until the current request has a clear direction."""
import json
import os
import re
import select
import sys
import tempfile
import time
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
NOTE_WAIT = 2.0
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
    "askthenbuild: the gate is closed for this request. Before the first file change, settle the direction with the user. "
    "If the goal, what must stay as it is, what done looks like, or a matter of taste is unclear and would change the "
    "result, look at the code first, then ask. If you do not know what the change is for, ask that first, as one open "
    "question in plain text with no suggested answers. Otherwise use AskUserQuestion: short questions with concrete "
    "options, the one that matters most first, as many rounds as you need. Leave a question that depends on another open "
    "answer for the next round. Say in one sentence what the answer changes, and what you would do yourself, so the user "
    "can accept it as a whole. Point out what the user has not thought of and offer a better idea "
    "if you have one. If the request conflicts with an earlier decision or works against its own goal, stop, say why and "
    "ask. If the request is really clear, do not ask; write one visible line on its own, at most 150 characters, in the "
    "user's language but with this exact label: `{label}: <what you understood and why no question is needed>`. Longer "
    "text may not reach the gate. Write it only when you are about to change, delete or publish something, never for "
    "reading, research or answers, and only once per request unless a change is refused. "
    "That line is not enough for new behavior, a design direction, a deletion or a release "
    "that the user has not approved: ask with the question card. If a choice that changes what the user will see comes up "
    "later, while you work, stop and ask before you apply it; do not report it afterwards. Do not ask what the request or "
    "the code already answers. Reading, searching and running tests are always allowed."
)
SKIP_CONTEXT = ("askthenbuild: the user asked you to start without questions. List your assumptions at the end, "
                "and still ask before anything that cannot be undone.")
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


def has_note(transcript, offset, note):
    with open(transcript, "rb") as stream:
        stream.seek(offset)
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue  # The writer may still be appending this line.
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            for block in (row.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                text = block.get("text") if block.get("type") == "text" else None
                if block.get("type") == "tool_use" and str(block.get("name")).endswith("update_plan"):
                    text = (block.get("input") or {}).get("intro")
                if isinstance(text, str) and note.search(text):
                    return True
    return False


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


def script_writes(text, cwd, folders):
    patterns = (
        r"""(?:Path\(["']([^"'\n]+)["']\))?\.write_(?:text|bytes)\(""",
        r"""\bopen\((?:["']([^"'\n]+)["']|[^,\n]+),\s*(?:mode\s*=\s*)?["'][wax]""",
    )
    return any(not is_free(match[1] or ".", cwd, folders)
               for pattern in patterns for match in re.finditer(pattern, text))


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


def answered(response):
    """True when the user really answered at least one question on the card."""
    if not isinstance(response, dict):
        return bool(response)
    if response.get("afkTimeoutMs"):
        return False  # Nobody was there; the card closed by itself.
    if str(response.get("response") or "").strip():
        return True
    notes = response.get("annotations") or {}
    for question, answer in (response.get("answers") or {}).items():
        note = notes.get(question) or {}
        text = " ".join(map(str, answer)) if isinstance(answer, list) else str(answer or "")
        if str(note.get("notes") or "").strip():
            return True
        if text.strip() and not note.get("unanswered") and not NO_ANSWER.match(text.strip()):
            return True
    return False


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
    label = os.environ.get(OPTIONS + "NOTE_LABEL", "").strip().rstrip(":").strip() or "Clear"
    transcript = data.get("transcript_path")
    if event == "UserPromptSubmit":
        prompt = re.sub(r"<system-reminder>.*?</system-reminder>", "", data.get("prompt") or "", flags=re.S)
        prompt = re.sub(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", "\x00", prompt, flags=re.S).strip()
        if not prompt or AUTO.match(prompt) or prompt.startswith("/"):
            return
        skip = skips_questions(prompt)
        opened = skip or any(SHORT_OK.fullmatch(lower) for lower in (
            prompt.lower(), prompt.replace("\u0130", "i").replace("I", "\u0131").lower()))
        try:
            offset = os.path.getsize(transcript)
        except FileNotFoundError:
            offset = 0  # The first request can arrive before the transcript exists.
        save(path, {"open": opened, "offset": offset})
        cleanup(directory)
        if skip or not opened:
            emit(event, additionalContext=SKIP_CONTEXT if skip else CONTEXT.format(label=label))
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    if state["open"]:
        return
    if event == "PostToolUse" and data.get("tool_name") in OPEN_TOOLS:
        if data["tool_name"] != "AskUserQuestion" or answered(data.get("tool_response")):
            save(path, {**state, "open": True})
    elif event == "PreToolUse" and gated(data):
        note = re.compile(rf"^[ \t*_>`\-]*{re.escape(label)}[*_`]*:[*_`]*[ \t]*\S.{{14,}}", re.M)
        # The transcript can lag behind a visible response.
        until = time.monotonic() + NOTE_WAIT
        while not has_note(transcript, state["offset"], note):
            remaining = until - time.monotonic()
            if remaining <= 0:
                emit(event, permissionDecision="deny", permissionDecisionReason=DENY.format(label=label))
                return
            time.sleep(min(0.1, remaining))
        save(path, {**state, "open": True})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
