# Roadmap

Current implementation, known gaps and intended work; this is not a release schedule.

## CURRENT: implemented in this repository

- Core CLI and Python library: hosts and SSH, resource locks, detached jobs, pipelines, work folders, reports, baselines and metric comparison.
- Providers for `ios`, `android`, `windows`, `macos` and `editor`, with project-supplied build or test entry points.
- Unity package: development-only plan runner, custom steps, built-in steps, probes, heartbeat and structured results.
- Versioned JSON schemas and valid/invalid fixtures shared by Core and Unity contract tests.
- Installation from PyPI (Core) and a release tag (Unity package), SSH host synchronization, project discovery and Core/Unity compatibility checks.
- CI configuration for Core on Windows, macOS and Linux with Python 3.10 through 3.15 (the versions between on Linux only), plus contract checks and tests without Unity/mobile tooling.

Implementation is not a claim that every platform passed an end-to-end run on the current commit. A pull request says what was run for it; the [release-readiness record](docs/release-readiness.md) is the history of the first public release.

## KNOWN GAPS

- No written upgrade procedure beyond `compat.json` and the changelogs.
- Clean-machine verification on every supported host and real-device end-to-end coverage are incomplete until recorded with evidence.
- Adding the Unity package alone does not create project build methods or an Editor test runner.
- Core unit tests use fake platform tools. They do not replace Unity compilation, player builds, signing or device tests.
- The standalone `install`, `launch`, `push`, `pull`, `screenshot` and `logs` CLI commands are reserved placeholders. Use `run` and `pipeline`.
- There is no Linux player provider or app-side runner for another engine.
- Command jobs work without Unity, but do not generate `gdv.result/1` app results. Project discovery (`unityProject`, `GDV_UNITY_PROJECT`), profiles and comparison keys still have Unity assumptions; `run` and `pipeline` are not a general application integration API.
- There is no response-time commitment for vulnerability reports. See [SECURITY.md](SECURITY.md).

## INTENDED

- Define an application integration boundary beyond Unity, including project discovery and result/comparison metadata. Add a working integration example before claiming support for another engine or application. This release preparation does not redesign those contracts.

- Record reproducible installation and Unity integration checks from fresh environments, including platform-specific prerequisites and blockers.
- Maintain a tested platform matrix and an upgrade procedure for compatible Core/Unity pairs.
- Establish a sustainable support policy.
- Decide whether to distribute signed or integrity-checked release artifacts. Publication requires a separate maintainer decision.

## Out of scope for now

- Claims of support for engines other than Unity.
- A dependency on a particular AI agent.
- Running untrusted project code in a sandbox.
