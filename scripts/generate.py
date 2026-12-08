#!/usr/bin/env python3
"""Regenerate the conference table in README.md from conferences.yaml.

The table goes between the conferences:start and conferences:end markers in
README.md; the rest of the README is left alone. Status badges and ordering are
computed from today's date (Anywhere on Earth):

- a call whose last deadline is within CLOSING_SOON_DAYS is "Closing soon";
- once the last deadline has passed, the row shows the next edition as
  "Not yet announced", with the passed deadlines as the previous edition's;
- rows without announced deadlines sort as if the previous edition's deadline
  recurs one year later.

Usage: python3 scripts/generate.py [--date YYYY-MM-DD]
"""

import argparse
import datetime as dt
import os
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "conferences.yaml"
README = ROOT / "README.md"
START = "<!-- conferences:start -->"
END = "<!-- conferences:end -->"
CLOSING_SOON_DAYS = 14

HEADER = [
    "| Conference | Deadline | When | Where | Homepage | Acceptance rate (previous edition) |",
    "|---|---|---|---|---|---|",
]
BADGES = {
    "open": ("Open", "Open-brightgreen"),
    "soon": ("Closing soon", "Closing_soon-orange"),
    "tba": ("Not yet announced", "Not_yet_announced-lightgrey"),
}
NOT_ANNOUNCED = "Not announced"


class DataError(Exception):
    pass


def badge(kind):
    alt, slug = BADGES[kind]
    return f'<picture><img alt="{alt}" src="https://img.shields.io/badge/{slug}"></picture>'


def link(text, url, title=None):
    return f'[{text}]({url} "{title}")' if title else f"[{text}]({url})"


def linked(item):
    """Render {text, url, title} as a link, or just the text if there is no url."""
    if item.get("url"):
        return link(item["text"], item["url"], item.get("title"))
    return item["text"]


def fmt_date(d, with_year=True):
    s = f"{d:%b} {d.day}"
    return f"{s}, {d.year}" if with_year else s


def one_year_later(d):
    try:
        return d.replace(year=d.year + 1)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + 1, day=28)


def next_edition_name(name):
    """ICPE 2027 -> ICPE 2028, SC27 -> SC28, SPAA 2027 (cycle 2) -> SPAA 2028 (cycle 2)."""
    m = re.search(r"20\d\d", name)
    if m:
        return name[: m.start()] + str(int(m.group()) + 1) + name[m.end() :]
    m = re.search(r"(?<=[A-Za-z])\d\d\b", name)
    if m:
        return name[: m.start()] + f"{int(m.group()) + 1:02d}" + name[m.end() :]
    raise DataError(f"{name}: cannot find the edition year in the name")


def lower_label(label):
    # "Abstract" -> "abstract", but keep acronyms such as "ARR".
    return label[0].lower() + label[1:] if label[1:2].islower() else label


def passed_deadlines_text(name, deadlines):
    """e.g. 'HPDC 2026 was abstract Jan 29, paper Feb 5, 2026', plus ' (extended)'."""
    extended = " (extended)" if any(d.get("extended_from") for d in deadlines) else ""
    if len(deadlines) == 1:
        return f"{name} was {fmt_date(deadlines[0]['date'])}{extended}"
    years = {d["date"].year for d in deadlines}
    if len(years) == 1:
        parts = [f"{lower_label(d['label'])} {fmt_date(d['date'], False)}" for d in deadlines]
        return f"{name} was {', '.join(parts)}, {years.pop()}{extended}"
    parts = [f"{lower_label(d['label'])} {fmt_date(d['date'])}" for d in deadlines]
    return f"{name} was {', '.join(parts)}{extended}"


def check(c):
    name = c.get("name")
    if not isinstance(name, str):
        raise DataError(f"entry without a name: {c}")
    deadlines = c.get("deadlines") or []
    for d in deadlines:
        if not isinstance(d.get("date"), dt.date):
            raise DataError(f"{name}: deadline date must be written YYYY-MM-DD, got {d.get('date')!r}")
        if not d.get("label"):
            raise DataError(f"{name}: every deadline needs a label")
        if "extended_from" in d and not isinstance(d["extended_from"], dt.date):
            raise DataError(f"{name}: extended_from must be written YYYY-MM-DD, got {d['extended_from']!r}")
    if deadlines and not (c.get("source") or {}).get("url"):
        raise DataError(f"{name}: announced deadlines need a source url")
    if not deadlines:
        prev = c.get("previous")
        if not prev or not isinstance(prev.get("date"), dt.date) or not prev.get("text"):
            raise DataError(f"{name}: without deadlines, give previous: text and date (YYYY-MM-DD)")
    next_edition_name(name)


def homepage(c, rolled_over):
    """Return the homepage as {text, url}, or None if there is none."""
    hp, website = c.get("homepage"), c.get("website")
    if rolled_over:
        # The next edition has no page yet: use the series website, or the
        # passed edition's page labelled with its name.
        if website:
            return {"text": "Website", "url": website}
        if hp:
            return {"text": c["name"], "url": hp if isinstance(hp, str) else hp["url"]}
        return None
    if isinstance(hp, dict):
        return hp
    if hp or website:
        return {"text": "Website", "url": hp or website}
    return None


def resolve(c, today):
    """What to show for one entry on a given day; used for the table and the website.

    kind is "open", "soon" or "tba", and date is the main deadline or, for "tba",
    the previous edition's one year later. "tba" entries have previous and maybe
    pending; the others have deadlines and source.
    """
    e = {"name": c["name"], "when": c.get("when"), "where": c.get("where"),
         "acceptance": c.get("acceptance") or "N/A"}
    deadlines = c.get("deadlines") or []
    if not deadlines:
        return e | {"kind": "tba", "date": one_year_later(c["previous"]["date"]),
                    "previous": c["previous"], "pending": c.get("pending"),
                    "homepage": homepage(c, False)}
    last = max(d["date"] for d in deadlines)
    src = c["source"]
    if today <= last:
        kind = "soon" if (last - today).days <= CLOSING_SOON_DAYS else "open"
        return e | {"kind": kind, "date": last, "deadlines": deadlines, "source": src,
                    "homepage": homepage(c, False)}
    # Deadline passed: show the next edition until someone fills it in.
    title = src.get("title")
    if title and not title.startswith(c["name"]):
        title = f"{c['name']} {title}"
    previous = {"text": passed_deadlines_text(c["name"], deadlines), "url": src["url"], "title": title}
    return e | {"kind": "tba", "date": one_year_later(last), "previous": previous, "pending": None,
                "homepage": homepage(c, True),
                "name": next_edition_name(c["name"]), "when": None, "where": None}


def row(e):
    """Render a resolved entry as a table row."""
    if e["kind"] == "tba":
        pending = linked(e["pending"]) if e["pending"] else NOT_ANNOUNCED
        deadline = pending + "<br>" + linked(e["previous"])
    else:
        lines = []
        for d in e["deadlines"]:
            line = f"{d['label']}: {fmt_date(d['date'])}"
            if d.get("time"):
                line += f", {d['time']}"
            if d.get("extended_from"):
                line += " (extended)"
            lines.append(line)
        deadline = link("<br>".join(lines), e["source"]["url"], e["source"].get("title"))
    cells = [
        e["name"],
        badge(e["kind"]) + "<br>" + deadline,
        linked(e["when"]) if e["when"] else NOT_ANNOUNCED,
        e["where"] or NOT_ANNOUNCED,
        linked(e["homepage"]) if e["homepage"] else NOT_ANNOUNCED,
        e["acceptance"],
    ]
    return "| " + " | ".join(cells) + " |"


def resolve_all(conferences, today):
    """Check and resolve every entry, sorted by date."""
    for c in conferences:
        check(c)
    # Stable sort: ties keep file order.
    return sorted((resolve(c, today) for c in conferences), key=lambda e: e["date"])


def render(conferences, today):
    entries = resolve_all(conferences, today)
    warnings = [
        f"{e['name']}: expected around {fmt_date(e['date'])} but still not announced; "
        "check for a new call for papers"
        for e in entries if e["date"] < today
    ]
    return "\n".join(HEADER + [row(e) for e in entries]), warnings


def today_aoe():
    # Anywhere on Earth is UTC-12.
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).date()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=dt.date.fromisoformat,
                        help="pretend today is this date (YYYY-MM-DD), to preview")
    args = parser.parse_args()
    today = args.date or today_aoe()

    conferences = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    try:
        table, warnings = render(conferences, today)
    except DataError as e:
        sys.exit(f"conferences.yaml: {e}")

    readme = README.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if len(pattern.findall(readme)) != 1:
        sys.exit(f"README.md must contain exactly one {START} ... {END} block")
    block = (f"{START}\n<!-- Generated from conferences.yaml by scripts/generate.py; "
             f"edit that file, not this table. -->\n\n{table}\n\n{END}")
    new = pattern.sub(lambda _: block, readme)

    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "warning: "
    for w in warnings:
        print(prefix + w, file=sys.stderr)
    if new != readme:
        README.write_text(new, encoding="utf-8")
        print(f"README.md updated (as of {today}, AoE)")
    else:
        print(f"README.md already up to date (as of {today}, AoE)")


if __name__ == "__main__":
    main()
