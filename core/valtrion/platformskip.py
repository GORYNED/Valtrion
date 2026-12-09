"""Tests that do not apply to the platform of a Unity run.

A test that calls `Assume.That(...)` (or `Assert.Inconclusive`) to skip itself on the wrong platform ends `Inconclusive` in NUnit, and
Unity exits with code 2 for a run that has one, though nothing failed. The result file does not say why a test was inconclusive, and
the message text is not evidence, so the runner does not read it. A project says so explicitly instead: the test (or its fixture, or
its assembly) carries the NUnit category `Valtrion.PlatformSpecific`.

`judge` reads the NUnit 3 result file of a run that Unity ended with exit code 2 and says whether every reason for that code is a test
that carries the category. Then the run is a pass. Anything else stays a failure: a failed or errored test, a failed suite, an
inconclusive test without the category, a file that cannot be read or that counts differently from its test cases.
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.parsers import expat

CATEGORY = "Valtrion.PlatformSpecific"


@dataclass(frozen=True)
class Verdict:
    ok: bool
    skipped: int = 0
    reason: str = ""


class _Declared(Exception):
    pass


def judge(text: str) -> Verdict:
    """`Verdict(ok=True, skipped=N)` when the run has no failure and exactly the N inconclusive tests it counts all carry the category."""
    run: dict | None = None
    stack: list[tuple[str, dict, list[str]]] = []  # (element, its attributes, categories it declares) of the open test cases and suites
    inconclusive = {True: 0, False: 0}  # carries the category -> number of inconclusive test cases
    failed = 0

    def refuse(*_: object) -> None:
        raise _Declared()

    def start(name: str, attributes: dict) -> None:
        nonlocal run
        if run is None:
            if name != "test-run":
                raise ValueError(f"the result file is a <{name}>, not a <test-run>")
            run = attributes
        if name in ("test-case", "test-suite"):
            stack.append((name, attributes, []))
        elif name == "property" and stack and attributes.get("name") == "Category":
            stack[-1][2].append(attributes.get("value", ""))

    def end(name: str) -> None:
        nonlocal failed
        if name not in ("test-case", "test-suite") or not stack:
            return
        _, attributes, own = stack.pop()
        if name != "test-case":
            return
        result = attributes.get("result", "")
        if result == "Inconclusive":
            inconclusive[CATEGORY in own or any(CATEGORY in values for _, _, values in stack)] += 1
        elif result in ("Failed", "Error"):
            failed += 1

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(text, True)
    except _Declared:
        return Verdict(False, reason="the result file declares a document type or an entity")
    except expat.ExpatError as error:
        return Verdict(False, reason=f"the result file is not readable XML ({error})")
    except ValueError as error:
        return Verdict(False, reason=str(error))
    if run is None:
        return Verdict(False, reason="the result file has no element")
    if run.get("failed") != "0":
        return Verdict(False, reason=f"the test run has failed={run.get('failed')!r}")
    if failed:
        return Verdict(False, reason="a test case of the result file failed")
    marked, unmarked = inconclusive[True], inconclusive[False]
    if unmarked:
        return Verdict(False, reason=f"{unmarked} inconclusive test(s) without the category {CATEGORY}")
    if marked == 0:
        return Verdict(False, reason="no inconclusive test carries the category")
    if run.get("inconclusive") != str(marked):
        return Verdict(False, reason=f"the test run counts inconclusive={run.get('inconclusive')!r}, its test cases {marked}")
    return Verdict(True, skipped=marked)
