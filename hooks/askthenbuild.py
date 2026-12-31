#!/usr/bin/env python3
"""Hold changes until the current request has a clear direction."""
import ast
import hashlib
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
ANY_MCP_WRITE = {"apply_migration", "deploy_edge_function", "merge_branch", "reset_branch", "delete_branch"}
SQL_WRITE = re.compile(r"\b(insert\s+into|update\s+\S+\s+set|delete\s+from|alter|create|drop|"
                       r"truncate|grant|revoke)\b", re.I)
GIT_WRITE_CMDS = {"apply", "commit", "push", "mv", "rm", "merge", "rebase", "reset", "restore", "clean",
                  "cherry-pick", "revert"}
CD = re.compile(r"""(?:^|(?<=[;&|\n(]))\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|)]+)""")
# Commands count only where a command can start, so searching for "npm publish" stays free.
START_PREFIX = (r"(?:^|[;&|\n(]|\b(?:then|do|else|if|elif|while|until)\b|(?<!\S)[{!])[ \t]*(?:(?:sudo(?:[ \t]+-u[ \t]+\S+|[ \t]+-(?!u[ \t])\S+)*"
                r"|env|command|nohup|time|timeout(?:[ \t]+-\S+)*[ \t]+[\d.]+[smhd]?|npx|bunx|pnpm[ \t]+dlx|\w+=\S*)[ \t]+)*")
BIN = r"(?:(?:/[\w.+@-]+)+/)?"
START = START_PREFIX + BIN
GIT_CMD = re.compile(START + r"git\b(.*)")
REMOTE = re.compile(START + r"""(?:
    gh\s+(?:(?:pr|release|repo|issue)\s+(?:create|merge|close|edit|comment|delete)|workflow\s+run)\b
    | vercel\s+(?:deploy|--prod|env\s+(?:add|rm)|remove|promote|rollback)\b
    | supabase\s+(?:db\s+push|functions\s+deploy)\b)""", re.X)
RISKY = re.compile(START + r"""(?:
    (?:npm|pnpm|yarn(?:\s+npm)?|bun|cargo)\s+publish\b
    | (?:npm|pnpm|yarn|bun)\s+run\s+(?:deploy|release|publish)(?:[:\-_]\S*)?(?=\s|$)
    | npm\s+unpublish\b | (?:python3?\s+-m\s+)?twine\s+upload\b | (?:gem|docker)\s+push\b
    | (?:netlify|wrangler|firebase|fly)\s+deploy\b | gh\s+release\s+upload\b | vercel\s+rm\b
    | supabase\s+(?:db\s+reset|functions\s+delete)\b
    | (?:bash|sh|zsh)\s+(?:-\S+\s+)*(?:\S*/)?(?:deploy|release|publish)[\w.-]*\.sh\b)""", re.X)
DEPLOY_SCRIPT = re.compile(START_PREFIX + r"(?:\.\.?/|/|[\w.-]+/)(?:deploy|release|publish)[\w.-]*\.sh\b")
SHELL_C = re.compile(START + r"""(?:bash|sh|zsh)\s+(?:-\S+\s+)*-\w*c\s+("(?:\\.|[^"\\])*"|'[^']*')""")
INPLACE = re.compile(START + r"(sed|perl)\b(.*)")
# These name their targets, so temporary folders stay free.
FILE_VERB = re.compile(START + r"(rm|mv|cp|rsync|rmdir|unlink|truncate|shred)\s+([^\n;&|<>()]+)")
FIND = re.compile(START + r"find\s+([^\n;&|]*)")
FIND_DELETES = re.compile(r"\s-delete\b|\s-exec(?:dir)?\s+(?:sudo\s+)?" + BIN + r"rm\b")
XARGS_RM = re.compile(r"\|\s*xargs\s+(?:-\S+\s+(?:(?:\d+|\{\})\s+)?)*(?:sudo\s+)?" + BIN + r"rm\b")
# Writing a script file counts too, since a later step runs it.
SCRIPT_FILE = re.compile(r">\s*[\"']?[^\s;&|]*\.(?:py|[cm]?js|ts|rb|pl|sh|zsh)\b")
INTERPRETER = re.compile(r"\b(?:python(?:\d+(?:\.\d+)*)?|node|ruby|perl|deno|bun|uv|osascript|sh|bash|zsh)\b")
QUOTE_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'[^\']*\'')
SEP_IN_QUOTE = re.compile(r"[;&|()<>\n]")
HEREDOC = re.compile(r"""<<-?\s*["']?(\w+)["']?[^\n]*\n(.*?)^\s*\1\s*$""", re.S | re.M)
NOTE_WAIT = 2.0
CALL_WAIT = 20.0
REPEAT_WINDOW = 2.0
AGENT_REPORT = re.compile(r"(?:Another Claude session sent a message:\s+)?<agent-message\b", re.I)
DECISIONS = re.compile(r"^[ \t#*_>\-]*My decisions[*_]*[ \t]*(?::|$)", re.I | re.M)
UNSURE = ("Not sure, show me an example", "Emin değilim, örnek göster")
NO_ANSWER = re.compile(r"\[(?:No preference\]|User dismissed|User did not answer)")
AUTO = re.compile(r"<(task-notification|ci-monitor-event|side-sessions-event|relay|wake|project|"
                  r"local-command|command-|bash-)", re.I)
APPROVALS = (r"(?:yes|yep|yeah|ok|okay|sure|go|go ahead|do it|do that|please do|continue|proceed|approved|sounds good|looks good|"
             r"lgtm|please|thanks|thank you|all of them|both|"
             r"evet|tamam|tamamdır|olur|okey|onay|onaylıyorum|onayladım|aynen|devam|devam et|başla|başlayalım|uygula|"
             r"yap|hadi|kabul|lütfen|teşekkürler|et|hepsini|ikisini de)")
SHORT_OK = re.compile(rf"{APPROVALS}(?:[\s,.!]+{APPROVALS})*[\s,.!]*")
APOSTROPHES = str.maketrans("\u2018\u2019", "''")
QUOTED = re.compile(r""" "[^"\n]*" | `[^`\n]*` | \u201c[^\u201d]*\u201d | \xab[^\xbb]*\xbb
                        | (?<!\w)'(?:[^'\n]|(?<=\w)'(?=\w))*' """, re.X)
CONTEXT = (
    "askthenbuild: the gate is closed for this request; the first change is refused until the direction is "
    "settled. Read the code first. Ask only what the code, docs or history cannot tell you and whose answer "
    "changes the result: the purpose, a preference, what must stay as it is, what done looks like. If you do not "
    "know what the change is for, ask only that first, as one open question in plain text. Otherwise use "
    "AskUserQuestion with concrete options, the one that matters most first, as many rounds as you need; leave a "
    "question that depends on another answer for the next round. Write for someone who has not seen your work: "
    "what you are doing, what is undecided, what the answer changes and what you would do. For taste or looks, "
    "make the last option `Not sure, show me an example`; if it is chosen, show one and ask again. Point out what"
    " the user has not thought of. If the request conflicts with an earlier decision or its own goal, stop, say "
    "why and ask. New behavior, a design direction, a deletion or a release the user has not approved always needs the question card. Otherwise, right before the first change, write one visible line on its own, at most 150 "
    "characters, in the user's language but with this exact label: `{label}: <what you will change>; <what you "
    "leave alone or assume>`. Write it once per request, never for reading, research or answers. If a choice the "
    "user will see comes up later, stop and ask before you apply it. When files changed, end your last message "
    "with `My decisions:` and one line for each choice the request did not state, with the other way, or `My "
    "decisions: none.`"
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
    "askthenbuild: no answered question and no `{label}:` line was found for this request. If the purpose, a "
    "preference or the scope is open, ask with AskUserQuestion. If not, write `{label}: <what you will change>; "
    "<what you leave alone or assume>` as a line of its own, at most 150 characters, and repeat this step. If you"
    " already wrote it, write it again, shorter. Do not make this change with another tool."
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


def merge_kind(first, second):
    return "file" if "file" in (first, second) else (first or second)


def mask_quotes(text):
    return QUOTE_RE.sub(lambda m: SEP_IN_QUOTE.sub("_", m[0]), text)


def split_cd(masked, raw, cwd):
    folder = cwd
    pos = 0
    for match in CD.finditer(masked):
        yield masked[pos:match.start()], raw[pos:match.start()], folder
        dest = raw[match.start(1):match.end(1)].strip("\"'")
        folder = os.path.join(folder or os.path.abspath(os.sep), os.path.expanduser(dest))
        pos = match.end()
    yield masked[pos:], raw[pos:], folder


def bash_writes(command, cwd, folders, depth=0):
    names = {"HOME": str(Path.home()), "PWD": cwd or os.path.abspath(os.sep)}
    names.update(re.findall(r"""(?:^|[\s;&])(\w+)=("[^"]*"|'[^']*'|[^\s;&|]+)""", command))
    for _ in range(3):  # A variable can refer to another variable.
        command = re.sub(r"\$\{?(\w+)\}?", lambda m: names.get(m[1], m[0]).strip("\"'"), command)
    # A heredoc body and a quoted comparison are not shell redirections.
    no_heredoc = re.sub(r"""(<<-?\s*["']?(\w+)["']?[^\n]*\n).*?^[ \t]*\2[ \t]*$""", r"\1", command, flags=re.S | re.M)
    # An apostrophe in a comment does not open a quote.
    no_heredoc = re.sub(r"^[ \t]*#[^\n]*", "", no_heredoc, flags=re.M)
    masked = mask_quotes(no_heredoc)
    masked = re.sub(r"\[\[[^\n]*?\]\]|\$?\(\([^\n]*?\)\)", lambda m: re.sub(r"[<>]", "_", m[0]), masked)
    kind = None
    for m_part, r_part, folder in split_cd(masked, no_heredoc, cwd):
        kind = merge_kind(kind, part_writes(m_part, r_part, folder, folders, depth))
        if kind == "file":
            return "file"
    if (INTERPRETER.search(no_heredoc) or SCRIPT_FILE.search(no_heredoc)):
        folder = cwd
        parts = CD.split(command)
        if script_writes(parts[0], folder, folders):
            return "file"
        for destination, part in zip(parts[1::2], parts[2::2]):
            folder = os.path.join(folder or os.path.abspath(os.sep), os.path.expanduser(destination.strip("\"'")))
            if script_writes(part, folder, folders):
                return "file"
    return kind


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
    known_only = (
        r"""Path\(([^)\n]+)\)\.(?:unlink|rmdir)\(""",
        r"""\bos\.(?:remove|unlink)\(([^,\n)]+)""",
        r"""\bshutil\.rmtree\(([^,\n)]+)""",
        r"""\b(?:os\.(?:rename|replace)|shutil\.move)\(([^,\n)]+),\s*([^,\n)]+)""",
    )
    for pattern in known_only:
        for match in re.finditer(pattern, text):
            names = next((names for start, end, names in bodies if start <= match.start() < end), {})
            for expr in match.groups():
                target = constant_path(expr, names)
                if target is not None and not is_free(target, cwd, folders):
                    return True
    return False


def file_targets(shell):
    """Paths that rm, cp, find -delete and similar commands would change."""
    targets = []
    for verb, args in FILE_VERB.findall(shell):
        if verb in ("truncate", "shred"):
            args = re.sub(r"(?<!\S)(?:-[sn]|--size|--iterations)\s+\S+", "", args)
        paths = [arg for arg in re.findall(r'"(?:\\.|[^"\\])*"|\'[^\']*\'|\S+', args) if not arg.startswith("-")]
        targets += paths[-1:] if verb in ("cp", "rsync") else paths
    searches = [args for args in FIND.findall(shell) if FIND_DELETES.search(args)]
    for args in searches:
        targets += re.split(r"(?:^|\s)(?:-|!|\\?\()", args)[0].split() or ["."]
    return targets


def inplace_writes(seg, cwd, folders):
    match = INPLACE.search(seg)
    if not match:
        return False
    tool, rest = match[1], match[2]
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|\'[^\']*\'|\S+', rest)
    in_place, has_script, files, i = False, False, [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            files.extend(tokens[i + 1:])
            break
        if tok.startswith("-") and tok != "-":
            if tool == "sed":
                if tok == "--in-place" or tok.startswith("--in-place="):
                    in_place = True
                elif tok in ("--expression", "--file"):
                    has_script = True
                    i += 1
                elif tok.startswith(("--expression=", "--file=")):
                    has_script = True
                elif not tok.startswith("--"):
                    if "i" in tok[1:]:
                        in_place = True
                        if tok.endswith("i") and i + 1 < len(tokens) and tokens[i + 1] in ("''", '""'):
                            i += 1
                    if "e" in tok[1:] or "f" in tok[1:]:
                        has_script = True
                        if tok.endswith(("e", "f")):
                            i += 1
            else:
                if not tok.startswith(("--", "-M", "-m", "-I")):
                    if "i" in tok[1:]:
                        in_place = True
                        if tok.endswith("i") and i + 1 < len(tokens) and tokens[i + 1] in ("''", '""'):
                            i += 1
                    elif tok.endswith(("e", "E")):
                        has_script = True
                        i += 1
                    elif tok in ("-I", "-M"):
                        i += 1
        elif not has_script:
            has_script = True
        else:
            files.append(tok)
        i += 1
    if not in_place:
        return False
    return any(not is_free(target, cwd, folders) for target in (files or ["."]))


def git_writes(seg, cwd, folders):
    match = GIT_CMD.search(seg)
    if not match:
        return False
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|\'[^\']*\'|\S+', match[1])
    git_cwd, i = cwd, 0
    while i < len(tokens) and tokens[i].startswith("-"):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            git_cwd = os.path.join(git_cwd or os.path.abspath(os.sep), os.path.expanduser(tokens[i + 1].strip("\"'")))
            i += 2
        elif tok.startswith("-C") and len(tok) > 2:
            git_cwd = os.path.join(git_cwd or os.path.abspath(os.sep), os.path.expanduser(tok[2:].strip("\"'")))
            i += 1
        elif tok in ("-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env") and i + 1 < len(tokens):
            i += 2
        else:
            i += 1
    if i >= len(tokens) or is_free(".", git_cwd, folders):
        return False
    subcmd, args = tokens[i], tokens[i + 1:]
    if subcmd in GIT_WRITE_CMDS:
        return True
    if subcmd == "stash":
        return not (args and args[0] in ("list", "show"))
    if subcmd == "switch":
        return any(arg in ("-f", "--force", "--discard-changes") for arg in args)
    if subcmd in ("branch", "tag"):
        return any(arg in ("-d", "-D", "--delete") for arg in args)
    if subcmd == "worktree":
        return bool(args and args[0] == "remove")
    if subcmd == "checkout":
        if any(arg in ("-f", "--force", "--", ".") for arg in args):
            return True
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg in ("-b", "-B", "--orphan", "--conflict", "-U", "--unified"):
                skip_next = True
                continue
            if arg.startswith("-"):
                continue
            name = os.path.expanduser(arg.strip("\"'"))
            if name and os.path.exists(os.path.join(git_cwd or os.path.abspath(os.sep), name)):
                return True
    return False


def part_writes(shell, raw, cwd, folders, depth=0):
    path = r"""("[^"]+"|'[^']+'|[^\s;&|<>()]+)"""
    targets = re.findall(r"(?<![<>=\-&\d])(?:&|1)?>{1,2}\|?\s*" + path, shell)
    for match in XARGS_RM.finditer(shell):
        source = FIND.match(re.split(r"[\n;&]", shell[:match.start()])[-1].strip())
        args = source[1] if source else ""
        targets += re.split(r"(?:^|\s)(?:-|!|\\?\()", args)[0].split() or ["."]
    if any(not is_free(target, cwd, folders) for target in targets):
        return "file"
    kind = None
    if depth < 3:
        for quoted in QUOTE_RE.findall(raw):
            for inner in re.findall(r"\$\(([^()]+)\)", quoted) if quoted.startswith('"') else ():
                kind = merge_kind(kind, bash_writes(inner, cwd, folders, depth + 1))
        for match in SHELL_C.finditer(shell):
            quoted = raw[match.start(1):match.end(1)]
            inner = quoted[1:-1]
            if quoted.startswith('"'):
                inner = re.sub(r'\\(["\\$`])', r"\1", inner)
            kind = merge_kind(kind, bash_writes(inner, cwd, folders, depth + 1))
            if kind == "file":
                return "file"
    for seg in re.split(r"(?:(?<!\\)[;&|\n()])+", shell):
        seg = seg.strip()
        if not seg or re.search(r"(?<!\S)--help(?!\S)", QUOTE_RE.sub("Q", seg)):
            continue
        seg_targets = re.findall(START + r"tee\s+(?:-\S+\s+)*" + path, seg) + file_targets(seg)
        if any(not is_free(target, cwd, folders) for target in seg_targets) or inplace_writes(seg, cwd, folders):
            return "file"
        if re.search(r"(?<!\S)--dry-run(?!\S)", QUOTE_RE.sub("Q", seg)):
            continue
        if git_writes(seg, cwd, folders):
            kind = "publish"
        elif not is_free(".", cwd, folders) and (REMOTE.search(seg) or RISKY.search(seg) or DEPLOY_SCRIPT.search(seg)):
            kind = "publish"
    return kind


def sql_writes(query):
    if not query:
        return False
    cleaned = re.sub(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/",
                     lambda m: m[0] if m[0].startswith("'") else " ", query, flags=re.S)
    if not re.search(r"\b(?:execute|do)\b", cleaned, re.I):
        cleaned = re.sub(r"'(?:''|[^'])*'", "''", cleaned)
    return bool(SQL_WRITE.search(cleaned))


def gated(data):
    tool, inputs, cwd = data.get("tool_name") or "", data.get("tool_input") or {}, data.get("cwd")
    if tool in EDIT_TOOLS:
        return "file" if not is_free(inputs.get("file_path") or inputs.get("notebook_path") or "", cwd, free_folders()) else None
    if tool == "Bash":
        return bash_writes(inputs.get("command") or "", cwd, free_folders())
    if os.environ.get(OPTIONS + "CONNECTORS", "true").strip().lower() in {"false", "0"}:
        return None
    if tool.startswith("mcp__"):
        server, _, operation = tool.rpartition("__")
        if operation == "execute_sql":
            return "file" if sql_writes(inputs.get("query") or "") else None
        if operation in ANY_MCP_WRITE:
            return "file"
        if CONNECTOR.fullmatch(server) and CONNECTOR_WRITE.match(operation):
            return "file"
    return None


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


def row_text(row, user=False):
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [block.get("text") for block in content
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                 and block.get("text").strip()]
        if not parts:
            return None
        text = "\n".join(parts)
    else:
        return None
    if user:
        text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    return text.strip() or None


def is_button_approval(raw_prompt, has_pasted, transcript):
    if (raw_prompt == "Çalışma ağacındaki değişiklikleri anlamlı bir mesajla commit edin."
            or raw_prompt.startswith("<create-pr-command>")):
        return True
    if has_pasted or len(raw_prompt) > 300:
        return False
    lines = raw_prompt.splitlines()
    if (len(lines) != 2 or not lines[0].strip() or not lines[1].strip() or len(lines[0]) > 60
            or lines[0].rstrip().endswith(("?", ":", ",")) or lines[1].rstrip().endswith("?")):
        return False
    if not transcript:
        return False
    try:
        with open(transcript, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            start = max(0, stream.tell() - 262144)
            stream.seek(start)
            chunk = stream.read()
    except (OSError, TypeError):
        return False
    if start > 0:
        chunk = chunk.split(b"\n", 1)[1] if b"\n" in chunk else b""
    seen_self = False
    for line in reversed(chunk.splitlines()):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("isSidechain"):
            continue
        kind = row.get("type")
        if kind == "user":
            text = row_text(row, user=True)
            if text is None:
                continue
            if not seen_self and text == raw_prompt:
                seen_self = True
                continue
            return False
        if kind == "assistant":
            text = row_text(row)
            if text is not None:
                return text.rstrip(" \t\r\n*_`").endswith("?")
    return False


def fingerprint(text):
    """Length and hash of the prompt, so its text is never stored."""
    text = " ".join(text.split())
    return [len(text), hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()]


def same_prompt(before, prompt):
    """True for the same text, or for one that only got something added before or after it."""
    text, (length, digest) = " ".join(prompt.split()), before
    if len(text) == length or (length >= 20 and len(text) > length):
        return digest in (fingerprint(text[:length])[1], fingerprint(text[-length:])[1])
    return False


def previous_run(path, prompt_id):
    """State left by a run for the same prompt moments ago; Claude Code can run the hook twice for one message."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if prompt_id and state["prompt_id"] == prompt_id and 0 <= time.time() - state["at"] <= REPEAT_WINDOW:
            return state
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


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
        raw = re.sub(r"<system-reminder>.*?</system-reminder>", "", data.get("prompt") or "", flags=re.S)
        has_pasted = bool(re.search(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", raw, flags=re.S))
        prompt = re.sub(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", "\x00", raw, flags=re.S).strip()
        if not prompt or AUTO.match(prompt) or AGENT_REPORT.match(prompt) or prompt.startswith("/"):
            return
        skip = skips_questions(prompt)
        approval = not skip and any(SHORT_OK.fullmatch(lower) for lower in (
            prompt.lower(), prompt.replace("\u0130", "i").replace("I", "\u0131").lower()))
        button = not skip and not approval and is_button_approval(raw.strip(), has_pasted, transcript)
        why = "skip" if skip else "approval" if approval else "button" if button else "request"
        opened = why != "request"
        prompt_id = data.get("prompt_id")
        previous = previous_run(path, prompt_id)
        if previous and same_prompt(previous["prompt"], prompt):
            if opened and not previous["open"]:
                save(path, {**previous, "open": True})
            log_event(log_path, data, "repeat", open=opened or previous["open"], why=why)
            return
        try:
            offset = os.path.getsize(transcript)
        except FileNotFoundError:
            offset = 0  # The first request can arrive before the transcript exists.
        state = {"open": opened, "changed": False, "offset": offset}
        if prompt_id:
            state.update(prompt_id=prompt_id, at=time.time(), prompt=fingerprint(prompt))
        save(path, state)
        log_event(log_path, data, "gate", open=opened, why=why)
        cleanup(directory)
        reminded = previous and not previous["open"]  # The same turn already carries the instructions.
        if skip or not (opened or reminded):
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
    elif event == "PreToolUse":
        kind = gated(data)
        if not kind:
            return
        if state.get("open"):
            if kind == "file" and not state.get("changed"):
                save(path, {**state, "changed": True})
            return
        # The note may also follow a finished sentence on the same line.
        note = re.compile(rf"(?:^[ \t*_>`\-]*|(?<=[.!?…][ \t])[*_]*){re.escape(label)}[*_`]*:[*_`]*[ \t]*\S.{{14,}}", re.M)
        try:
            found, waited = wait_for_note(transcript, state.get("offset", 0), note, data.get("tool_use_id"))
        except (OSError, TypeError):
            if kind == "file" and not state.get("changed"):
                save(path, {**state, "changed": True})
            return
        if found is None:
            log_event(log_path, data, "refused", tool=tool, kind=kind, waited=waited)
            emit(event, permissionDecision="deny", permissionDecisionReason=DENY.format(label=label))
            return
        save(path, {**state, "open": True, "changed": bool(state.get("changed") or kind == "file")})
        log_event(log_path, data, "note", kind=kind, text=found[:300], waited=waited)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
