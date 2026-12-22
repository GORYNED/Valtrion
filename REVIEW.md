# Review instructions

Failure in this repository means one of these; each is always Important:

- A job is reported as `PASS` although its command failed, hung or never ran, or a healthy job is stopped.
- Something Valtrion did not create is deleted or stopped: user files, tracked files, another session's process or Editor.
- A real project, device, host, person, address or user folder gets into the public repository ([AGENTS.md](AGENTS.md)).
- An existing user breaks: exit codes 0 to 3, the last line `GDV-RESULT`, the `gdv.*/1` documents, `-gdv*` arguments and `GDV_*` variables.

How to report:

- A claim about behavior needs a file and a line as evidence.
- If a bug is part of a pattern, name every place.
- Code that starts processes or handles paths must hold on Windows, macOS and Linux and on Python 3.10 and newer. Say which of them you only read.
- When a default or an output changes, check that `docs/`, `examples/` and the setup prompts still say the truth.
- A new runtime dependency of Core, or a feature tied to one AI agent, needs the owner's decision.
- Skip what `python tools/check.py` already checks. Style and naming are a Nit; report five at most.
