# Agent guide

For an AI agent that works with a person who uses Valtrion. The person says in plain words what they want; you choose the command, run it and
say what came out. `valtrion guide` prints this page for the installed version.

## How to work

- **Run the commands yourself.** Do not give the person commands to type or files to edit. When your shell cannot do something, say what is
  missing and what you need from them.
- **Look before you ask.** The project's `AGENTS.md` or `CLAUDE.md`, `tools/valtrion/README.md`, `valtrion job list` and
  `valtrion <command> --help` answer most questions. Ask only when the answer changes what you would do.
- **Answer in the person's language and words.** First the outcome, then what it means and what happens next. Give the command, the job id and
  the log path only as evidence, or when asked.
- **Stay free to answer.** Start a check that takes longer than a minute or two in the background of your shell, say that it runs, and report
  when it ends. A question in between gets its answer from the state now, not after the job.
- **Report what you observed.** Only `PASS` is a success. A job that has started has no result yet.

## What the person says, what you do

| The person says something like | You do |
| --- | --- |
| "Set up Valtrion here" | Follow <https://github.com/GORYNED/Valtrion/blob/main/docs/ai-agent-setup.md>. |
| "Run the tests", "check this" | Run the command written in the project's `AGENTS.md` or `CLAUDE.md`. If there is none: `valtrion job start --project <name> --label <label> --cwd . --timeout-sec <limit> --stall-sec <limit> --watch -- <command>`. In a Unity project use `valtrion unity run -- <Unity arguments>`. |
| "Run the failed ones again" | Unity tests: `valtrion unity run --rerun-failed <results.xml> -- <the same Unity arguments>`. A pipeline: `valtrion pipeline <file> --only-failed`. Any other command: start the job again with your test tool's own option for failed tests. |
| "What is running?", "is it stuck?" | `valtrion job list`, and answer at once from what it shows; it returns immediately. Do not wait for a job to end and do not use `job watch` here. How far a job has come: the end of `console.log` in its logs folder, or `valtrion job tail <job id>`. For each job say what it does, for how long, and what a waiting one waits for. A `valtrion unity run` that waits is not stuck: say that Unity has not started yet and what it waits for. |
| "How did it end?", "why did it fail?" | `valtrion job watch <job id>` waits for the end and prints the last output and the log path. Read the log, then explain the cause, not only the status. Device runs, pipelines and builds have no `console.log`: use `valtrion report --results <the logs folder that job list shows>`. A `valtrion unity run`: `valtrion job list` shows how the last ones ended, with the test that ran when one hung; `valtrion job status <id>` shows one. |
| "Stop it" | `valtrion job cancel <id>`, for a job and for a `valtrion unity run`. Stop only what the person means; if several could be meant, or another session started it, ask first. |
| "Show me what is going on" | `valtrion dashboard` opens a page in the browser of this machine. On macOS and Linux it keeps running until it is stopped, so start it in the background. No browser there? Pass on the link it prints. `valtrion dashboard --stop` ends it. |
| "Build it", "run it on my phone" | `valtrion devices --refresh`, then `valtrion build`, `valtrion run` or `valtrion pipeline` with the project's profile and plan (`tools/valtrion/`). If the project has no build method or plan yet, say so and offer to add it. |
| "Did it get slower?" | `valtrion compare <result.json> --plan <plan> --baselines <folder>`. A new baseline (`valtrion baseline promote`) changes what later runs are measured against: ask first. |
| "Something is wrong with Valtrion", "is everything ready?" | `valtrion doctor`, in a Unity project `valtrion doctor --project <Unity project>`. Fix what this task needs; what is missing for other platforms does not matter. |
| "Update Valtrion" | See [Update](#update). |
| "Use my other computer too" | `valtrion hosts add`, `valtrion hosts sync`, `valtrion doctor --host <id>`. It needs an SSH login with a key that already works. Name the computer and the login you will use, and get a yes first. |
| "Free some disk space" | `valtrion gc --dry-run`, say what would go, then `valtrion gc` after a yes. |
| "Remove Valtrion" | Ask: from this project, or from the whole computer? Project: take its block out of `AGENTS.md` or `CLAUDE.md` and, in Unity, its entry out of `Packages/manifest.json`. Computer, where other projects may use it too: when `valtrion job list` shows nothing running, waiting or held, `valtrion dashboard --stop`, then `pipx uninstall valtrion`. Saved logs stay in `.valtrion` in the home folder; delete them only when asked. |

For work on another computer add `--host <id>` to `valtrion job list`, `job watch` and `job cancel`.

**A `valtrion unity run` belongs to your shell.** Its first line names its id and its log, its last line is `STATUS <name>`. It ends when your
shell ends it, so start it where your shell can wait long enough, or in the background. Give `-logFile` an absolute path: a relative one starts
at the folder you call from, not at the project. First the run waits until its project and a Unity slot are free, also while Unity works in
another project without Valtrion. That wait is not part of `--timeout-sec`; `--lease-wait <seconds>` limits it. To stop the run use
`valtrion job cancel <id>`, or stop the command you started; it closes its Unity and gives its locks back. Never end a Unity process by name or
number: it may be the running work of another session. For the same reason never turn off the check that makes a run wait (`unityGuard` in
`host.json`) to get past other Unity work: tell the person what the run waits for and wait. Ask before you stop a run of another session.

Every option is in `valtrion <command> --help` and in the [command line reference](https://github.com/GORYNED/Valtrion/blob/main/docs/cli.md).

## What to tell the person about a result

| Status | Meaning | Next step |
| --- | --- | --- |
| `PASS` | The command ended without an error. | Say what was checked. It proves no more than the command itself checks. |
| `FAIL` | The check ran and found a problem. | Read the log, explain the cause, and fix it if that is part of the task. |
| `STALL` | Nothing moved for the stall limit, and Valtrion stopped it. If the reason says that the runner is silent or may be dead, look at `valtrion job list` first. | The last line of the log shows where it hung. Raise the limit only for a step that is known to be silent for longer. |
| `TIMEOUT` | It ran past the time limit; Valtrion stopped it. | Find out whether it hung or needs more time. |
| `BLOCKED` | Something was missing; nothing was proven. | The reason names it. Put it right yourself when the task allows it, then run again. A cancelled job ends this way too. "The host was unreachable" is no result: the job may still run there. |
| `CANCELLED` | Somebody stopped a `valtrion unity run`; nothing was proven. | The reason says whether Unity had started. Run it again only if the person wants the result. |
| `NEEDS_PERMISSION` | The person must allow something. | Say exactly what to do and where, then run again. |
| `NOTHING_TO_RUN` | `--rerun-failed` found no failed test; nothing ran. | Say so. It is not a new pass. |

If your shell gives up before the result, the job goes on: follow it with `valtrion job watch <job id>`. Before you start anything a second time,
make sure with `valtrion job list` that the first one is gone.

## What only the person can do

Ask for one thing at a time, in plain words, and carry on when it is done:

- plug in or unlock a device, tap "Trust" or "Allow debugging", answer a permission question of the system;
- sign in, enter a password, activate a Unity license;
- close an Editor in which they have the project open;
- agree to anything that deletes data, stops work you did not start, installs a program they did not ask for, publishes something or reaches
  another computer.

## Update

1. Note `valtrion --version`. `valtrion job list` must show nothing that runs, waits or is held; otherwise wait for it. End an open dashboard
   with `valtrion dashboard --stop` and open it again afterwards.
2. `pipx upgrade valtrion`, then `valtrion --version`. A copy in a virtual environment is updated with that environment's pip. If the version
   did not change although a newer one exists, the copy was pinned or installed from a checkout: say so, and after a yes run
   `pipx install --force valtrion`.
3. Read what changed since the old version in the [changelog](https://github.com/GORYNED/Valtrion/blob/main/CHANGELOG.md), above all a
   "Breaking" or "Changed default" entry, and adapt the project's commands when one of them is concerned.
4. `valtrion hosts` lists the other computers in use, if any. Name them, and after a yes run `valtrion hosts sync` to update them too.
5. In a Unity project: `valtrion doctor --project <Unity project>`. When it reports `BLOCKED` for the package, set the tag at the end of the
   package URL in `Packages/manifest.json` to a `unity-vX.Y.Z` that [compat.json](https://github.com/GORYNED/Valtrion/blob/main/compat.json)
   pairs with this version, let Unity resolve it with
   `valtrion unity run --no-offload --project-dir <Unity project> -- -batchmode -quit -logFile <log>`, and run doctor again.
6. Run the project's usual check once. Tell the person the old and the new version, what changes for them, and the result of that check.
