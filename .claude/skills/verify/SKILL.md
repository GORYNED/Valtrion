---
name: verify
description: Check a change to Valtrion by really using it - install this checkout and run jobs with the installed command. Use before committing a change to Core, its command line, the dashboard or the setup guides.
---

The tests use fakes. This skill shows that the installed command does what a user sees.

1. Install this checkout and run the pass, fail and timeout cases, in a new folder that Git ignores:

   ```sh
   python examples/python-check/verify_example.py .verification/<new name>
   ```

   It prints the three cases and exits 0. `install.log` in that folder ends with the path of the installed `valtrion`.
2. With that command, use the part that changed the way a user would, from a folder outside the repository. Set `VALTRION_HOME` and
   `GDV_WORK_ROOT` to folders below `.verification/<new name>` first, so that the jobs of this machine stay untouched. Leave `VALTRION_HOME` alone for a run that uses a real device or Unity: its leases live there, and
   with another folder two sessions could take the same device.
3. Try one thing that must fail (a failing command, a missing folder, a wrong option) and look at the exit code too: 0 `PASS`, 1 `FAIL`,
   2 `BLOCKED`, 3 `STALL` or `TIMEOUT`.
4. For the dashboard, start `valtrion dashboard --no-open --no-tray` (on macOS and Linux it stays in the terminal: run it in the background), open the
   page it prints, take a screenshot and end it with `valtrion dashboard --stop`. For a Unity change, use a real Editor, or say that it was
   not run.
5. Run `python tools/check.py`.

Report the commands, their output and exit codes, and what you did not run. The output holds local paths and host names: keep it out of commits
and pull requests.
