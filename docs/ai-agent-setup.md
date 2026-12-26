# AI-agent setup

Tell Claude Code, Codex or any coding agent that can read files and run commands in your project:

```text
Set up Valtrion in this project. Follow https://raw.githubusercontent.com/GORYNED/Valtrion/main/docs/ai-agent-setup.md
```

The agent reads the prompt below and does the rest; if yours cannot open links, paste the prompt itself. It works for any project and needs no plugin. Afterwards you ask for things in your own words ("run the tests", "why did it hang?", "update Valtrion"), and the agent looks up what to run in the [agent guide](agent-guide.md).

**For the agent:** "I" and "me" in the prompt are the person who asked you.

```text
Set up Valtrion in this project, then prove it works.

Valtrion runs a command as a supervised job with a timeout, stall detection,
a clear result and saved logs. Docs: https://github.com/GORYNED/Valtrion#readme
I talk to you in plain words and do not use a terminal: you run every command and
edit every file yourself, and tell me the outcome in my language.

1. Read the project's AGENTS.md or contributing notes and run `git status`.
   Find the check I most likely want repeated (usually the test command) and
   how this project already runs it. If it is unclear, ask me before changing anything.
2. Install Core: `pipx install valtrion`, then `valtrion --version`.
   Needs Python 3.10+. If pipx is missing, use a virtual environment outside the repo.
3. Run my real check as a job from the repo folder and read the output, not just the status:
   valtrion job start --project <name> --label <label> --cwd . --timeout-sec <limit> --stall-sec <limit> --watch -- <my command>
   Project name: the repo folder name. Limits: stall 60 s and timeout 900 s
   unless the check is silent for longer or needs more. Use the verbose form of
   the command (for example `-v`): after a hang the last line names the test.
   The end of the output shows the last lines the command printed, the path of
   console.log and `GDV-RESULT <status>`. If the command writes build output
   into the repo folder, name it with `--cleanup <relative path>` (repeatable):
   Valtrion removes it when the job ends (never tracked files) and job.json
   `cleanup` lists what was removed, kept and refused.
4. Tell later sessions, or they will run the check directly. Add this block, with
   the exact command from step 3, to the instruction file they load: CLAUDE.md if
   the project has one that does not import AGENTS.md, otherwise AGENTS.md (create
   it if there is none). If an earlier setup left such a block, replace it. Keep it
   this short and change nothing else in the file.

   ## Running tests and other long commands

   Run them through Valtrion, not directly: it stops a hang, keeps the log, and
   other sessions can see the job.

   - Tests: `<the full valtrion command from step 3>`
   - Only `GDV-RESULT PASS` is a success; `STALL` and `TIMEOUT` mean it hung and was
     stopped. Report the result together with the `Console log:` path.
   - If your shell gives up before the result, do not start it again: follow the
     job with `valtrion job watch <job id>`.
   - What is running now, in any session: `valtrion job list`. Answer from it at once;
     do not wait for a job to end.
   - The person asks in plain words; run the commands yourself. What to run for "stop
     it", "why did it hang", "show me", "update Valtrion" and the rest: `valtrion guide`.

   If the command is a `valtrion unity run`, write instead that only `STATUS PASS` is a
   success, that the log is the `-logFile` (give it an absolute path), and that it ends
   with the shell that started it (so run it in the background or with a long limit);
   leave out `job watch`.
   Run `valtrion guide` once. If the installed version does not know it, name
   https://github.com/GORYNED/Valtrion/blob/main/docs/agent-guide.md in the block instead.

5. If this is a Unity project (Assets, Packages, ProjectSettings), also read
   https://github.com/GORYNED/Valtrion/blob/main/docs/ai-agent-setup-detailed.md
   and follow its Unity path. Pin the Unity package to a release tag, for example
   https://github.com/GORYNED/Valtrion.git?path=integrations/unity/com.goryned.valtrion.unity#unity-v1.0.0
   and check the pair with `valtrion doctor --project <Unity project>`.
   For any other engine only command jobs are supported: do not invent an integration.
6. Report. First, in my language and without commands: what works now, what the check
   showed, and two or three sentences I can say to you from now on in this project.
   Then the evidence: files changed, installed version, exact commands, exit codes,
   log paths and anything you could not verify. Say PASS only for what you observed.
   A command job's PASS means exit 0; it is not app or device evidence.

Rules: run only trusted code. Do not publish, tag, release, merge or change
settings, credentials or CI (the block of step 4, the Valtrion package entry in
Packages/manifest.json and the test files this task needs are the only exceptions). Do not configure SSH
hosts or remote execution. My request covers `pipx install valtrion`; ask before
installing anything else for the whole machine (Python, pipx, Unity). Do not commit tokens, personal paths or device IDs.
Do not delete data or stop processes you did not start. Report a missing tool or
permission as BLOCKED instead of working around it.
Temporary copies (a clean checkout to reproduce something): create them only with
`valtrion workroot scratch create --name <name> [--project <name> --sha <sha> --source <url>]`,
work in the folder it prints, and release them in the same task with
`valtrion workroot scratch release <id>`. Never clone or copy elsewhere.
```

For the full step-by-step version, including a Unity Editor smoke test, use the [detailed guide](ai-agent-setup-detailed.md). A Unity project that uses Git LFS needs no extra setup in an agent's worktree: `valtrion unity run` turns LFS pointer files into their content before Unity starts, from a cache shared by every checkout on the host (see [`unity run`](cli.md#unity-run)). The [Quick Start](quick-start.md) shows the same flow by hand.

## Advice and enforcement

The block of step 4 is advice: an agent reads it at the start of a session and normally follows it, but can still run the tests directly. What must always hold belongs in your agent's own enforcement (a hook, a permission rule) or in CI. Valtrion installs none of these; it works the same with every agent.

**A check when the agent wants to stop.** Agents such as Claude Code run a stop hook and read its exit code: 2 sends the agent back to work with the text from stderr, while 1 and 3, which Valtrion returns for `FAIL` and for `STALL` or `TIMEOUT`, count as a broken hook and let the agent stop. Turn every result that is not `PASS` into 2 and send the output to stderr:

```sh
valtrion job start --project my-app --label stop-check --cwd . --timeout-sec 90 --stall-sec 30 --watch -- python -m pytest 1>&2 || { echo "Check did not pass"; exit 2; }
```

Keep the `echo`: with an empty stdout and "no such file" on stderr, which a failing test can print too, Claude Code takes the hook script itself for missing and lets the agent stop. Set the hook's own timeout above `--timeout-sec`, and keep the check short: it runs at every stop. `BLOCKED` (exit 2, for example a missing program) sends the agent back as well; when it cannot fix the cause, it depends on the agent whether it may stop after some attempts (Claude Code allows it after several blocked stops in a row).

**A long check.** An agent's shell may stop waiting for `--watch` before the job ends. The job goes on: `valtrion job watch <job id>` follows it to its result, so do not start it again. Without `--watch`, `job start` exits 0 as soon as the job has started; that is not a result.

**A check that cannot be weakened.** `PASS` means that the command exited 0. Valtrion does not know whether tests were deleted, skipped or changed, so protect the tests that matter with your agent's permission rules and repeat them in CI.

## Several agent sessions on one Unity project

Valtrion lets several sessions test one Unity project at the same time, each in its own folder:

- **One working copy per session.** Give every session its own checkout, for example a git worktree (`git worktree add`, or the worktree option of your agent). Two sessions never share a folder: they would edit the same files and fight over one `Library`.
- **One Editor per working copy.** `valtrion unity run` holds a lease on the project folder (`unity-project:<hash of the folder>`) while Unity runs. A second run on the same folder waits in a bounded queue (`--lease-wait`) and ends `BLOCKED` naming the holder if the folder is still busy; runs on other working copies take their own folder lease. An Editor started outside Valtrion holds a run when it has the same project open, runs tests or a build method, or its project cannot be read; after `--lease-wait` the run ends `BLOCKED`. An idle Editor of another project does not hold it.
- **The host decides how many Editors run at once.** Every run also takes one slot of the host's `unity-editor` capacity: 2 by default, or `unityEditorSlots` in `host.json` ([work-root.md](work-root.md)). A run waits in a fair queue for a free slot, or goes to another host marked for offloading ([cli.md](cli.md#offloading-editor-runs-to-another-host)).
- **Each working copy has its own `Library`.** The first import of a new copy is the slow part. A Unity Accelerator named in `host.json` (`unityAccelerator`) serves imported assets to every copy on the host, and Git LFS content comes from a cache shared by every checkout.
- **Keep reports out of the tracked tree.** Write `-testResults` and `-logFile` to a folder the project ignores, or outside the working copy, so a report never shows up as a changed file of the working copy.
