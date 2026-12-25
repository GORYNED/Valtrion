# Valtrion Core

The Python CLI and library that drive Valtrion checks on local and SSH hosts.

Core handles host selection, resource locks, supervised jobs, platform providers, result collection and metric comparison. The runtime needs Python 3.10 or newer and uses only the standard library. Unity, device tools and project-defined build methods are required only for the checks that use them.

You do not have to use a terminal. Tell your coding agent: "Set up Valtrion in this project. Follow https://raw.githubusercontent.com/GORYNED/Valtrion/main/docs/ai-agent-setup.md", and from then on ask in your own words: "run the tests", "why did it hang?", "stop it", "update Valtrion". `valtrion guide` tells the agent which command answers which request.

Use `valtrion job start -- ...` to supervise an ordinary command without Unity. It retains process status, events and console output, with timeouts and resource leases. See the Quick Start for a Python data check, including failure and timeout cases. Command jobs do not produce app-side plan results for `compare` or `report`.

`valtrion job list` shows what is running or waiting now, in every project and session. The [AI-agent setup prompt](https://github.com/GORYNED/Valtrion/blob/main/docs/ai-agent-setup.md) also leaves a short instruction in the project, so that later sessions use Valtrion too.

Unity is the first and only ready application integration. The higher-level `run` and `pipeline` workflow, project discovery, build profiles and metric comparability still have Unity-specific assumptions. Platform providers are transport and lifecycle mechanisms, not proof of another engine integration.

Install with `pipx install valtrion` (update with `pipx upgrade valtrion`), or from a full repository checkout with `python tools/install.py --venv`. The Unity package is installed separately from Git with its own version; see the installation guide.

See the [repository README](https://github.com/GORYNED/Valtrion#readme), [Quick Start](https://github.com/GORYNED/Valtrion/blob/main/docs/quick-start.md), and [CLI reference](https://github.com/GORYNED/Valtrion/blob/main/docs/cli.md). Core and the Unity package have separate versions; the repository's `compat.json` defines compatible pairs.

Valtrion runs trusted project code with your permissions. See the [trust model](https://github.com/GORYNED/Valtrion/blob/main/docs/trust-model.md) before using it with a project or remote host.
