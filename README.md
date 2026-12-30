# askthenbuild

A Claude Code plugin that makes Claude settle the direction with you before it changes a file.

When you send a new request, a gate closes. It opens when one of these happens:

- Claude asks you a question and you answer it. A question you skip or close, or one that times out, does not count.
- You approve a plan in plan mode.
- Claude writes one short line that says what it understood and why it has no question. It is told to write it once, only before a change, and not to use it for new behavior, a design direction, a deletion or a release you have not approved, and to ask instead.

Until then, edits are refused. Reading, searching and running tests always work, so Claude can look at your code before it asks.

Claude asks about choices that affect the result and offers concrete options when it can. For a question about taste, you can ask to see an example. After changing files, Claude ends with a `My decisions:` section listing the choices it made on its own and the alternatives.

```text
You     Make the settings page nicer.

Claude  (reads the page, then asks)
        What bothers you most about it?
        1. Too many options at once
        2. Hard to find the one you need
        3. It looks dated
```

```text
You     Rename getUser to fetchUser everywhere.

Claude  Clear: rename one function and its callers, behaviour stays the same.
        (edits the files)
```

A `CLAUDE.md` rule that says "ask when unsure" depends on Claude remembering it. This plugin is a hook, so an edit without an answer or a `Clear:` line does not go through. Claude still decides whether your request is clear. The plugin makes it decide before the first edit and show you the result.

## Install

In Claude Code:

```text
/plugin marketplace add tastanmert/askthenbuild
/plugin install askthenbuild@askthenbuild
```

Or from a shell:

```bash
claude plugin marketplace add tastanmert/askthenbuild
claude plugin install askthenbuild@askthenbuild
```

Then start a new session.

You need `python3` 3.9 or later on your `PATH`. The plugin uses only the standard library, makes no network requests and starts no other model.

## When it stays out of the way

- **You say so.** Add `don't ask` at the end of a request or before punctuation: "Add dark mode, don't ask." Claude lists its assumptions at the end.
- **Short approvals.** "yes", "ok, go ahead", "do that", "please do" and similar replies leave the gate open.
- **Button replies.** Picking a two-line reply button after Claude asks a question, or triggering the built-in commit and create-PR actions, leaves the gate open without extra instructions.
- **Nobody is there to answer.** Subagents and `claude -p` runs are never held.
- **Scratch work.** Temporary folders, `~/.cache` and Claude's own plan files are free, including `sed -i`/`perl -i` and script writes that target them. `--help` and git/publish `--dry-run` commands are free too.
- **Something breaks.** If the hook fails or cannot read the transcript, it allows the change.

## What it holds back

- `Edit`, `Write`, `MultiEdit` and `NotebookEdit`
- Bash commands that write or publish: redirects, `tee`, `sed -i`/`perl -i`, `rm`, `mv`, `cp`, `rsync`, `find -delete`, `git commit`, `git push`, `git checkout` on an existing file, `git stash`, `gh pr merge`, `gh workflow run`, `npm publish`, `npm run deploy`/`release`/`publish`, `./deploy.sh`, `vercel --prod`, `supabase db push`, inline script writes/deletes and similar. Turns that only run git/publish commands do not trigger the `My decisions:` reminder.
- claude.ai connector tools that create, change or delete something, plus `execute_sql` (writing queries), `apply_migration`, `deploy_edge_function`, `merge_branch`, `reset_branch` and `delete_branch` on any MCP server

## Settings

Change these in `/config`, or with `claude plugin configure askthenbuild`.

| Setting | Default | What it does |
|---|---|---|
| `note_label` | `Clear` | The word before Claude's one-line note |
| `skip_phrase` | `don't ask` | Lets Claude start without asking. Separate several with commas |
| `free_paths` | empty | Folders where Claude may always write, separated by commas |
| `connectors` | on | Also hold back connector and database/branch MCP tools |
| `question_log` | off | Keeps questions, answers, gate decisions (no prompt text), one-line notes and refusals in `questions.jsonl` in the plugin's data folder, on this computer only |

The skip phrase counts only at the end of a sentence or before punctuation, so "don't ask for my email in the form" does not trigger it.

## Limits

- This is a working habit, not a security boundary. It recognises common ways to write, delete or publish from Bash and inline scripts, but a script with dynamic paths or another tool can still get past it.
- Claude can call an unclear request clear. You see the line, so you can stop it there.
- It checks once per request. Claude is told to stop and ask when a choice comes up later in the work, but the gate is already open by then and does not enforce it.
- If you leave a session running and walk away, it may be waiting for your answer when you return. Use the skip phrase for those requests.
- The hook reads the session transcript to find the line and to detect button replies. If Claude Code changes that format, Claude may have to repeat the line or the gate may stop working. In rare cases the hook may wait up to 20 seconds for the transcript.
- Each new request adds about 1,600 characters of instructions to the context.

Tested on macOS. The unit tests also run on Linux. Windows is untested.

## Development

```bash
python3 -m unittest discover -s tests
claude --plugin-dir .
```

## License

MIT
