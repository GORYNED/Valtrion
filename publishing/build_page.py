#!/usr/bin/env python3
"""Builds page.html and page.ru.html, the Valtrion page that goryned.com puts between its header and footer.

The page follows one run on a time line: output, silence, the stop, then every way a run can end. It holds no
script; the motion is CSS.

Every value has one owner: project.json (title, facts, tags, links), descriptions/ (the lede) and
page.texts.json (what only the page says). Which endings a run has comes from core/valtrion/constants.py: the list must
name exactly those, and the number in its heading is counted from it. Run after changing any of them:

    python publishing/build_page.py           writes the pages and any missing image copy (needs Pillow)
    python publishing/build_page.py --check   fails when a committed page is out of date
"""

import html
import json
import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAGES = {"en": "page.html", "ru": "page.ru.html"}
# path under publishing/: (source, box cut out of it)
IMAGES = {
    "assets/page/runs.webp": ("../docs/images/dashboard-full.png", (140, 2255, 1780, 2726)),
}
BRAND = ROOT.parent / "core" / "valtrion" / "brandassets.py"
CONSTANTS = ROOT.parent / "core" / "valtrion" / "constants.py"
# the words a heading starts with; in Russian all of these take the same form of the noun
NUMBERS = {"en": "Five Six Seven Eight Nine Ten".split(), "ru": "Пять Шесть Семь Восемь Девять Десять".split()}

MONTHS = {
    "en": "January February March April May June July August September October November December".split(),
    "ru": "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(),
}
MONTH_NAMES_RU = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()
LABELS = {
    "en": {"released": "Release date", "updated": "Last update", "status": "Status"},
    "ru": {"released": "Дата релиза", "updated": "Последнее обновление", "status": "Статус"},
}
STATUS_RU = {"Active": "Активный", "Updating": "Обновляется", "Completed": "Завершён", "Closed": "Закрыт"}
TAGS_RU = {"Developer Tools": "Инструменты разработчика"}


def read(name):
    """Returns the text of a file under publishing/."""
    return (ROOT / name).read_text(encoding="utf-8")


def date_label(value, lang):
    """Writes a YYYY, YYYY-MM or YYYY-MM-DD date in the page language."""
    year, *rest = value.split("-")
    if not rest:
        return year
    month = int(rest[0]) - 1
    if len(rest) == 1:
        return f"{(MONTHS['en'] if lang == 'en' else MONTH_NAMES_RU)[month]} {year}"
    day = int(rest[1])
    return f"{MONTHS['en'][month]} {day}, {year}" if lang == "en" else f"{day} {MONTHS['ru'][month]} {year}"


def description(lang):
    """The first paragraph of the description."""
    return read(f"descriptions/{lang}.md").strip().split("\n\n")[0]


def image(path):
    """The size of a light copy of an image; the copy is made when it is missing."""
    source, box = IMAGES[path]
    target = ROOT / path
    if not target.exists() and "--check" in sys.argv:
        raise SystemExit(f"{path} is missing: run python publishing/build_page.py")
    from PIL import Image

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.open(ROOT / source).convert("RGB").crop(box).save(target, "WEBP", quality=90, method=6)
    with Image.open(target) as copy:
        return copy.size


def trident(key):
    """The mark, as an inline SVG whose gradient ids are unique on the page.

    Inline SVG needs no xmlns, and the site refuses a page that holds a plain http address."""
    svg = runpy.run_path(str(BRAND))["TRIDENT_SVG"]
    svg = re.sub(r' id="(?!vt)[^"]*"', "", svg)
    svg = re.sub(r'(id="|url\(#)vt', rf"\1valtrion-{key}-", svg)
    svg = svg.replace(' xmlns="http://www.w3.org/2000/svg"', "")
    return svg.replace('class="trident"', 'class="valtrion-trident"').replace("\n", "")


def pulse(start, step, count, base, height):
    """A path piece with one spike for each line of output."""
    path = ""
    for number in range(count):
        x = start + number * step
        path += f" L{x - 10} {base} L{x} {base - height} L{x + 9} {base + height // 2} L{x + 18} {base}"
    return path


def trace(lang, texts):
    """The run on a time line: across on a wide screen, downwards on a phone."""
    e = html.escape
    run = texts["trace"]
    seconds, lines, unit = run["seconds"], run["lines"], run["unit"][lang]

    def x(second):
        return 90 + second * 108

    last = len(lines) - 1
    name = e(run["description"][lang])
    out = [f'<svg class="valtrion-trace" viewBox="0 0 1440 330" role="img" aria-label="{name}">',
           f'  <desc>{name}</desc>',
           f'  <path class="valtrion-live" d="M30 190{pulse(x(0), 108, len(lines), 190, 68)}"/>',
           f'  <path class="valtrion-flat" d="M{x(last) + 18} 190 L1340 190"/>']
    for number, line in enumerate(lines):
        y = 24 + number * 29
        out.append(f'  <line class="valtrion-lead" x1="{x(number)}" y1="{y + 8}" x2="{x(number)}" y2="118"/>')
        out.append(f'  <text class="valtrion-log" lang="en" x="{x(number) - 6}" y="{y}">{e(line)}</text>')
    for number in range(1, seconds + 1):
        at = x(last + number)
        out.append(f'  <line class="valtrion-tick" x1="{at}" y1="182" x2="{at}" y2="198"/>')
        out.append(f'  <text class="valtrion-second" x="{at}" y="232" text-anchor="middle" font-size="{12 + number * 2.4:.0f}" '
                   f'opacity="{0.35 + number * 0.08:.2f}">{number} {unit}</text>')
    out.append(f'  <text class="valtrion-quiet" x="{x(last + seconds / 2)}" y="160" text-anchor="middle">{e(run["quiet"][lang])}</text>')
    out.append('  <g class="valtrion-stamp">')
    out.append(f'    <g transform="translate(1326 142) scale(.36)">{trident("wide").split(">", 1)[1].rsplit("</svg>", 1)[0]}</g>')
    out.append(f'    <text class="valtrion-verdict" lang="en" x="1420" y="314" text-anchor="end">{e(run["status"])}</text>')
    out.append(f'    <text class="valtrion-reason" lang="en" x="1140" y="300" text-anchor="end">{e(run["reason"])}</text>')
    out.append("  </g>")
    out.append("</svg>")

    out.append('<div class="valtrion-fall">')
    for line in lines:
        out.append(f'  <p class="valtrion-row" lang="en">{e(line)}</p>')
    out.append('  <div class="valtrion-gap">')
    step = max(1, seconds // 4)
    for number in range(step, seconds, step):
        out.append(f"    <p>{number} {unit}</p>")
    out.append(f'    <p>{e(run["quietTotal"][lang])}</p>')
    out.append("  </div>")
    out.append(f'  <div class="valtrion-end">{trident("tall")}<div><p class="valtrion-vword" lang="en">{e(run["status"])}</p>'
               f'<p class="valtrion-vreason" lang="en">{e(run["reason"])}</p></div></div>')
    out.append("</div>")
    return out


def check_endings(items, shown):
    """Fails unless the page lists every way a run can end, once, and shows one that Core knows."""
    core = runpy.run_path(str(CONSTANTS))
    known = [*core["STATUSES"], core["CANCELLED"]]
    values = [item["value"] for item in items]
    if sorted(values) != sorted(known):
        raise SystemExit(f"page.texts.json lists the endings {values}; core/valtrion/constants.py has {known}")
    if shown not in known or [value for value in values if core["exit_code_for_status"](value) == 0] != ["PASS"]:
        raise SystemExit("the trace must end in a known status, and only PASS may be a success")


def shape(value):
    """The drawing of one ending: how the line of that run looks."""
    beat = pulse(30, 52, 3, 30, 20)
    paths = {
        "PASS": [("valtrion-live", f"M0 30{beat} L214 30")],
        "FAIL": [("valtrion-live", f"M0 30{beat} L170 30"), ("valtrion-bad", "M170 30 L188 6 L204 54")],
        "TIMEOUT": [("valtrion-live", f"M0 30{pulse(30, 40, 5, 30, 20)} L218 30"), ("valtrion-bad", "M222 4 L222 56")],
        "STALL": [("valtrion-live", f"M0 30{beat} L152 30"), ("valtrion-flat", "M152 30 L218 30"),
                  ("valtrion-bad", "M224 14 L224 46")],
        "BLOCKED": [("valtrion-live", "M0 30 L34 30"), ("valtrion-wait", "M46 18 L70 42 M70 18 L46 42"),
                    ("valtrion-ghost", "M86 30 L236 30")],
        "NEEDS_PERMISSION": [("valtrion-live", f"M0 30{beat} L156 30"), ("valtrion-wait", "M164 10 L164 50 M176 10 L176 50"),
                             ("valtrion-ghost", "M188 30 L236 30")],
        "CANCELLED": [("valtrion-live", f"M0 30{beat} L156 30"), ("valtrion-off", "M166 18 L190 18 L190 42 L166 42 Z"),
                      ("valtrion-ghost", "M202 30 L236 30")],
    }
    svg = '<svg class="valtrion-shape" viewBox="0 0 240 60" focusable="false">'
    svg += "".join(f'<path class="{kind}" d="{path}"/>' for kind, path in paths[value])
    if value == "PASS":
        svg += '<circle class="valtrion-dot" cx="220" cy="30" r="7"/>'
    return svg + "</svg>"


def render(lang, project, texts):
    """Returns one language's page."""
    e = html.escape
    title = project["title"]
    hero, endings, evidence = texts["hero"], texts["endings"], texts["evidence"]
    agent, unity, setup = texts["agent"], texts["unity"], texts["setup"]
    github = project["links"]["github"]
    check_endings(endings["items"], texts["trace"]["status"])

    facts = [(LABELS[lang][key], date_label(project[key], lang)) for key in ("released", "updated") if key in project]
    status = project["status"] if lang == "en" else STATUS_RU[project["status"]]
    facts.append((LABELS[lang]["status"], status))
    tags = project["tags"] if lang == "en" else [TAGS_RU.get(tag, tag) for tag in project["tags"]]

    out = []

    def add(depth, line):
        """Appends a line at an indent depth."""
        out.append("  " * depth + line)

    count = NUMBERS[lang][len(endings["items"]) - 5]

    def section(name, block):
        """Opens a section on the line, with its heading."""
        add(2, f'<section class="valtrion-section valtrion-{name}">')
        add(3, f"<h2>{e(block['title'][lang].replace('{count}', count))}</h2>")

    add(0, "<!-- Built by build_page.py; do not edit by hand. -->")
    add(0, '<div class="valtrion-page">')

    add(1, '<section class="valtrion-hero">')
    add(2, '<div class="valtrion-wrap valtrion-top">')
    add(3, f'<p class="valtrion-name">{trident("name")}<span>{e(title)}</span></p>')
    add(3, '<div class="valtrion-hero-copy">')
    first, second = hero["title"][lang]
    add(4, f"<h1><span>{e(first)}</span> <span>{e(second)}</span></h1>")
    add(4, f'<p class="valtrion-sub">{e(hero["sub"][lang])}</p>')
    add(4, '<div class="valtrion-links">')
    add(5, f'<a class="valtrion-button valtrion-solid" href="#valtrion-setup">{e(hero["setup"][lang])}</a>')
    add(5, f'<a class="valtrion-button" href="{e(github)}">{e(hero["github"][lang])}</a>')
    add(4, "</div>")
    add(3, "</div>")
    add(2, "</div>")
    for line in trace(lang, texts):
        add(2, line)
    add(2, f'<div class="valtrion-wrap"><p class="valtrion-caption">{e(texts["trace"]["caption"][lang])}</p></div>')
    add(1, "</section>")

    add(1, '<div class="valtrion-wrap valtrion-flow">')

    section("endings", endings)
    add(3, f'<p class="valtrion-body">{e(description(lang))}</p>')
    add(3, '<ul class="valtrion-ways">')
    for item in endings["items"]:
        value = item["value"]
        add(4, f'<li class="valtrion-way valtrion-{value.lower()}">')
        add(5, f"<h3>{value.replace('_', '_<wbr>')}</h3>")
        add(5, shape(value))
        add(5, "<div>")
        add(6, f"<p>{e(item['text'][lang])}</p>")
        if "output" in item:
            add(6, f'<p class="valtrion-output" lang="en"><code>{e(item["output"])}</code></p>')
        add(5, "</div>")
        add(4, "</li>")
    add(3, "</ul>")
    add(2, "</section>")

    section("evidence", evidence)
    add(3, f'<p class="valtrion-body">{e(evidence["body"][lang])}</p>')
    add(3, '<dl class="valtrion-files">')
    for item in evidence["files"]:
        add(4, "<div>")
        add(5, f'<dt><code>{e(item["name"])}</code><span>{e(item["text"][lang])}</span></dt>')
        excerpt = e(item["excerpt"], quote=False).replace("\n", "<br>")
        add(5, f'<dd lang="en"><code>{excerpt}</code></dd>')
        add(4, "</div>")
    add(3, "</dl>")
    add(2, "</section>")

    section("agent", agent)
    add(3, '<dl class="valtrion-asks">')
    for ask in agent["asks"]:
        add(4, f"<div><dt>{e(ask['say'][lang])}</dt><dd>{e(ask['does'][lang])}</dd></div>")
    add(3, "</dl>")
    add(2, "</section>")

    section("unity", unity)
    add(3, f'<p class="valtrion-body">{e(unity["body"][lang])}</p>')
    add(3, f'<p class="valtrion-found" lang="en"><code>{e(unity["output"])}</code></p>')
    width, height = image("assets/page/runs.webp")
    add(3, '<figure class="valtrion-shot" tabindex="0">')
    add(4, f'<img src="assets/page/runs.webp" alt="{e(unity["alt"][lang])}" width="{width}" height="{height}" '
           'loading="lazy" decoding="async">')
    add(3, "</figure>")
    add(3, f'<p class="valtrion-body valtrion-small">{e(unity["pipelines"][lang])}</p>')
    add(2, "</section>")

    add(2, '<section class="valtrion-section valtrion-setup" id="valtrion-setup">')
    add(3, f"<h2>{e(setup['title'][lang])}</h2>")
    add(3, f'<p class="valtrion-body">{e(setup["body"][lang])}</p>')
    add(3, f'<p class="valtrion-prompt" lang="en"><code>{e(setup["prompt"])}</code></p>')
    add(3, f'<p class="valtrion-hand">{e(setup["byHand"][lang])} <code>{e(setup["install"])}</code></p>')
    add(3, '<div class="valtrion-links">')
    add(4, f'<a class="valtrion-button valtrion-solid" href="{e(github)}">{e(hero["github"][lang])}</a>')
    add(4, f'<a class="valtrion-button" href="{e(texts["quickStartUrl"])}">{e(setup["quickStart"][lang])}</a>')
    add(3, "</div>")
    add(3, f"<h3>{e(setup['limitsTitle'][lang])}</h3>")
    add(3, '<ul class="valtrion-limits">')
    for item in setup["limits"]:
        add(4, f"<li>{e(item[lang])}</li>")
    add(3, "</ul>")
    add(3, '<dl class="valtrion-facts">')
    for label, value in facts:
        add(4, f"<div><dt>{label}</dt><dd>{e(value)}</dd></div>")
    add(3, "</dl>")
    add(3, f'<p class="valtrion-tags">{"".join(f"<span>{e(tag)}</span> " for tag in tags).strip()}</p>')
    add(2, "</section>")

    add(1, "</div>")
    add(0, "</div>")
    return "\n".join(out) + "\n"


def main():
    """Writes both pages, or with --check fails when one is out of date."""
    project = json.loads(read("project.json"))
    texts = json.loads(read("page.texts.json"))
    stale = []
    for lang, name in PAGES.items():
        page = render(lang, project, texts)
        if "--check" not in sys.argv:
            (ROOT / name).write_text(page, encoding="utf-8", newline="\n")
        elif not (ROOT / name).exists() or read(name) != page:
            stale.append(name)
    if stale:
        raise SystemExit(f"Out of date: {', '.join(stale)}. Run python publishing/build_page.py")


if __name__ == "__main__":
    main()
