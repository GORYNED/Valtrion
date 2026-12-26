#!/usr/bin/env python3
"""Builds page.html and page.ru.html, the Valtrion page that goryned.com puts between its header and footer.

Every value has one owner: project.json (title, facts, tags, links), descriptions/ (the lede and the steps) and
page.texts.json (what only the page says). Run after changing any of them:

    python publishing/build_page.py           writes the pages and any missing image copy (needs Pillow)
    python publishing/build_page.py --check   fails when a committed page is out of date
"""

import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAGES = {"en": "page.html", "ru": "page.ru.html"}
# path under publishing/: (source, width of the light copy)
IMAGES = {
    "assets/page/symbol.webp": ("assets/valtrion-symbol-square-light.png", 512),
    "assets/page/dashboard.webp": ("../docs/images/dashboard-overview.png", 1600),
}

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
    """The first paragraph and the list of steps."""
    blocks = read(f"descriptions/{lang}.md").strip().split("\n\n")
    steps = next(block for block in blocks if block.startswith("- "))
    return blocks[0], [line[2:] for line in steps.split("\n")]


def image(path):
    """The size of a light copy of an image; the copy is made when it is missing."""
    source, width = IMAGES[path]
    target = ROOT / path
    if not target.exists() and "--check" in sys.argv:
        raise SystemExit(f"{path} is missing: run python publishing/build_page.py")
    from PIL import Image

    if not target.exists():
        original = Image.open(ROOT / source).convert("RGB")
        target.parent.mkdir(parents=True, exist_ok=True)
        height = round(original.height * width / original.width)
        original.resize((width, height), Image.LANCZOS).save(target, "WEBP", quality=86, method=6)
    with Image.open(target) as copy:
        return copy.size


def img(path, alt, extra):
    """An <img> for a light copy, with its real size and the extra attributes."""
    width, height = image(path)
    return f'<img src="{path}" alt="{html.escape(alt)}" width="{width}" height="{height}" {extra}>'


def render(lang, project, texts):
    """Returns one language's page."""
    e = html.escape
    lede, steps = description(lang)
    title = project["title"]
    blocks = {block["type"]: block for block in texts["blocks"]}
    hero = texts["hero"]

    facts = [(LABELS[lang][key], date_label(project[key], lang)) for key in ("released", "updated") if key in project]
    status = project["status"] if lang == "en" else STATUS_RU[project["status"]]
    facts.append((LABELS[lang]["status"], status))
    tags = project["tags"] if lang == "en" else [TAGS_RU.get(tag, tag) for tag in project["tags"]]

    out = []

    def add(depth, line):
        """Appends a line at an indent depth."""
        out.append("  " * depth + line)

    def links(depth):
        """Appends the GitHub and Quick Start buttons."""
        add(depth, '<div class="valtrion-links">')
        add(depth + 1, f'<a class="valtrion-button" href="{e(project["links"]["github"])}">{e(hero["github"][lang])}</a>')
        add(depth + 1, f'<a class="valtrion-button valtrion-button-quiet" href="{e(texts["quickStartUrl"])}">{e(hero["quickStart"][lang])}</a>')
        add(depth, "</div>")

    def section(kind):
        """Opens a section with the label and title of its block."""
        add(1, '<section class="valtrion-section">')
        add(2, '<div class="valtrion-heading">')
        add(3, f'<p class="valtrion-label">{e(blocks[kind]["label"][lang])}</p>')
        add(3, f'<h2>{e(blocks[kind]["title"][lang])}</h2>')
        add(2, "</div>")

    add(0, "<!-- Built by build_page.py; do not edit by hand. -->")
    add(0, '<div class="valtrion-page">')
    add(1, '<section class="valtrion-hero">')
    add(2, '<div class="valtrion-hero-copy">')
    add(3, f'<p class="valtrion-kicker">{e(hero["kicker"][lang])}</p>')
    add(3, f"<h1>{e(title)}</h1>")
    add(3, f'<p class="valtrion-tagline">{e(hero["tagline"][lang])}</p>')
    add(3, f'<p class="valtrion-lede">{e(lede)}</p>')
    add(3, f'<p class="valtrion-command">{e(hero["install"])}</p>')
    links(3)
    add(3, '<dl class="valtrion-facts">')
    for label, value in facts:
        add(4, f"<div><dt>{label}</dt><dd>{e(value)}</dd></div>")
    add(3, "</dl>")
    add(3, '<div class="valtrion-tags">')
    for tag in tags:
        add(4, f"<span>{e(tag)}</span>")
    add(3, "</div>")
    add(2, "</div>")
    symbol = img("assets/page/symbol.webp", "", 'decoding="async"')
    add(2, f'<figure class="valtrion-symbol">{symbol}</figure>')
    add(1, "</section>")

    section("steps")
    add(2, '<div class="valtrion-steps">')
    for number, step in enumerate(steps, 1):
        add(3, "<article>")
        add(4, f'<p class="valtrion-number" aria-hidden="true">{number}</p>')
        add(4, f"<p>{e(step)}</p>")
        add(3, "</article>")
    add(2, "</div>")
    add(1, "</section>")

    section("results")
    add(2, '<div class="valtrion-results">')
    for item in blocks["results"]["items"]:
        add(3, f'<article class="valtrion-{item["value"].lower()}">')
        add(4, f"<h3>{e(item['value'])}</h3>")
        add(4, f"<p>{e(item['text'][lang])}</p>")
        add(3, "</article>")
    add(2, "</div>")
    add(1, "</section>")

    section("dashboard")
    add(2, f'<p class="valtrion-body">{e(blocks["dashboard"]["body"][lang])}</p>')
    add(2, '<figure class="valtrion-shot">')
    shot = img("assets/page/dashboard.webp", blocks["dashboard"]["alt"][lang], 'loading="lazy" decoding="async"')
    add(3, f'<a href="assets/page/dashboard.webp">{shot}</a>')
    add(2, "</figure>")
    add(1, "</section>")

    agent = blocks["agent"]
    section("agent")
    add(2, f'<p class="valtrion-body">{e(agent["body"][lang])}</p>')
    add(2, f'<p class="valtrion-command valtrion-prompt" lang="en">{e(agent["prompt"])}</p>')
    add(2, '<dl class="valtrion-asks">')
    for ask in agent["asks"]:
        add(3, f"<div><dt>{e(ask['say'][lang])}</dt><dd>{e(ask['does'][lang])}</dd></div>")
    add(2, "</dl>")
    add(1, "</section>")

    section("limits")
    add(2, '<ul class="valtrion-limits">')
    for item in blocks["limits"]["items"]:
        add(3, f"<li>{e(item[lang])}</li>")
    add(2, "</ul>")
    add(1, "</section>")

    add(1, '<section class="valtrion-cta">')
    add(2, "<div>")
    add(3, f'<p class="valtrion-label">{e(texts["cta"]["label"][lang])}</p>')
    add(3, f"<h2>{e(title)}</h2>")
    add(2, "</div>")
    links(2)
    add(1, "</section>")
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
