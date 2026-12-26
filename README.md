<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="publishing/assets/valtrion-readme-dark.png">
    <img src="publishing/assets/valtrion-readme-light.png" alt="Valtrion: cross-platform device validation. Build, run, verify." width="100%">
  </picture>
</p>

# Valtrion

**Run a test or app check as a supervised job: with a time limit, hang detection, a clear result and saved logs.**

When a check hangs, fails halfway or runs on another machine, all you have is terminal scrollback. Valtrion runs the command for you, stops it when it takes too long or stops making progress, and keeps the status, events and console output so you can see what actually ran.

It works with any command. For Unity apps it also runs test plans inside the app and collects screenshots and metrics.

You do not have to use a terminal: say what you want in your own words, and your AI agent installs Valtrion, runs the checks and explains the results.

## Start: tell your agent

Open your project in Claude Code, Codex or another coding agent that can run commands, and paste:

```text
Set up Valtrion in this project. Follow https://raw.githubusercontent.com/GORYNED/Valtrion/main/docs/ai-agent-setup.md
```

The agent finds your check, installs Valtrion, runs the check once and leaves a short note in the project, so that later sessions know what to do. From then on just ask, in any language:

| You say | The agent |
| --- | --- |
| "Run the tests." | runs them as a supervised job and tells you the result |
| "What is running? Is it stuck?" | lists the jobs of all projects and sessions |
| "Why did it fail?" | reads the saved log and explains the cause |
| "Stop it." | stops that job and what it started |
| "Show me what is going on." | opens the [dashboard](#see-what-is-running) |
| "Update Valtrion." | updates it, reads what changed and runs your check again |

It comes back to you only for what a person has to do or decide: unlock a phone, sign in, allow something, or agree before data is deleted. The whole list is in the [agent guide](docs/agent-guide.md).

**Are you an AI agent asked to set this up?** Follow the prompt in [docs/ai-agent-setup.md](docs/ai-agent-setup.md) (as plain text: <https://raw.githubusercontent.com/GORYNED/Valtrion/main/docs/ai-agent-setup.md>). Installing is not enough: its step 4 adds a short block to the project's `AGENTS.md` or `CLAUDE.md`, and without that block later sessions do not know that Valtrion is there. After that, `valtrion guide` says which command answers which request.

## How it works

1. You, or your agent, give Valtrion a command: your tests, a data check, or a Unity plan.
2. It runs the command on this machine or on an SSH host you configured, with limits you set.
3. It ends the job with one result (`PASS`, `FAIL`, `TIMEOUT`, or `STALL` when there was no progress for too long) and writes `job.json`, `events.jsonl` and `console.log`.

Your command supplies the assertions. For a plain command, `PASS` means it exited with code 0.

## Install by hand

Your agent does this and the next steps for you; they are here for those who prefer a terminal. You need Python 3.10 or newer. The command-line tool ("Core") has no other dependencies.

```sh
pipx install valtrion
valtrion --version
```

No `pipx`? See [installation](docs/install.md) for a virtual-environment install.

Using Unity? Add the package from Git: Window → Package Manager → + → Add package from git URL:

```text
https://github.com/GORYNED/Valtrion.git?path=integrations/unity/com.goryned.valtrion.unity#unity-v1.0.0
```

The Unity package has its own version. [compat.json](compat.json) lists which Core versions it works with, and `valtrion doctor --project <Unity project>` checks the pair.

## Try it in a minute

A check that passes:

```sh
valtrion job start --project demo --label hello --timeout-sec 30 --stall-sec 10 --watch -- python -c "print('hello')"
```

The last line is `GDV-RESULT PASS job=...` and the exit code is 0. A command that hangs is stopped instead of waiting forever:

```sh
valtrion job start --project demo --label hang --timeout-sec 60 --stall-sec 5 --watch -- python -c "import time; time.sleep(600)"
```

The result is `STALL`: no progress for 5 seconds. Above the result line are the last lines the command printed and the path of its log.

More: the [Quick Start](docs/quick-start.md) covers a real failure, a timeout and how to read the results.

## See what is running

```sh
valtrion job list
valtrion dashboard
```

`job list` prints the jobs that are running or waiting now, in every project and session, and the ones that ended last. With `dashboard` a page opens (and, on Windows, an icon appears in the tray) that shows what is happening right now: which Unity runs and devices are busy, how far the tests have come, how much memory and disk are left, and who is waiting. It only shows; it changes nothing. [More](docs/cli.md#dashboard).

<p align="center">
  <img src="docs/images/dashboard-overview.png" alt="The Valtrion dashboard during a Unity test run: one of two Editor slots busy with a progress bar and the test that runs now, one Android phone free, memory and disk." width="100%">
</p>

## Update

```sh
pipx upgrade valtrion
```

For Unity, change the tag at the end of the Git URL in `Packages/manifest.json` to a newer `unity-vX.Y.Z`, then run `valtrion doctor`. Read the [Core](CHANGELOG.md) and [Unity](integrations/unity/com.goryned.valtrion.unity/CHANGELOG.md) changelogs first.

## What you get today

| Area | What it provides |
| --- | --- |
| Command jobs | Local or SSH execution, timeouts, stall detection, locks for shared devices, saved logs and events |
| Unity integration | Plan steps inside the Editor or a development player: C# steps, heartbeat, results, metrics, screenshots |
| App pipelines | Build, install, run and collect on the Editor, Android, iOS, Windows and macOS (see [providers](docs/providers.md)) (your project supplies the build and test entry points) |
| Reviewing a change | Reading the results of runs, and comparing metrics with a saved baseline |

## Status and limits

Valtrion is stable software under the [MIT license](LICENSE) from version 1.0.0 (Core is on PyPI). The [roadmap](ROADMAP.md) lists the known gaps.

- Unity is the only application integration. Other engines can use command jobs only. The Unity package needs Unity 6000.6 or newer.
- Standalone `install`, `launch`, `push`, `pull`, `screenshot` and `logs` commands are not implemented yet. Use `run` or `pipeline` workflows. `build` (build only, published and reused by key) is implemented.
- Checks run trusted code with your permissions. Read the [trust model](docs/trust-model.md) before using an unfamiliar project or remote host.

## Learn more

[Agent guide](docs/agent-guide.md) · [AI-agent setup](docs/ai-agent-setup.md) · [Quick Start](docs/quick-start.md) · [Unity Quick Start](docs/unity-quick-start.md) · [Installation](docs/install.md) · [CLI](docs/cli.md) · [Overview](docs/overview.md) · [Providers](docs/providers.md) · [Unity package](integrations/unity/com.goryned.valtrion.unity/Documentation~/index.md) · [Architecture](docs/ARCHITECTURE.md) · [Releasing](docs/releasing.md) · [Roadmap](ROADMAP.md)

Development: [CONTRIBUTING.md](CONTRIBUTING.md). Vulnerabilities: [SECURITY.md](SECURITY.md). Support: [SUPPORT.md](SUPPORT.md). Governance: [GOVERNANCE.md](GOVERNANCE.md). Names and logos: [TRADEMARKS.md](TRADEMARKS.md).
