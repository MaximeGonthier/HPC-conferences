#!/usr/bin/env python3
"""Build the website from conferences.yaml: one page, with a list and a timeline.

What is shown for each conference comes from generate.py, so the website and the
README table always agree. The page is site/template.html with its {{...}} filled
in; the date of the last check is read from README.md.

Usage: python3 scripts/generate_site.py [--date YYYY-MM-DD] [--out DIR]
Then open _site/index.html. .github/workflows/pages.yml publishes it.
"""

import argparse
import datetime as dt
import os
import re
import sys
from html import escape
from pathlib import Path

import yaml

import generate
from generate import DataError, fmt_date

TEMPLATE = generate.ROOT / "site" / "template.html"
TIMELINE_MONTHS = 13  # at least; longer if a deadline is further away
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def link(text, url, title=None, attrs=""):
    if not re.match(r"https?://", url):
        raise DataError(f"not a web address: {url}")
    title = f' title="{escape(title)}"' if title else ""
    return f'<a href="{escape(url)}"{title}{attrs}>{escape(text)}</a>'


def linked(item):
    if item.get("url"):
        return link(item["text"], item["url"], item.get("title"))
    return escape(item["text"])


def name_html(e):
    """The name, linked to the edition's or the series' website, and its cycle."""
    name, cycle = re.fullmatch(r"(.*?)(?: \((.*)\))?", e["name"]).groups()
    hp = e["homepage"]
    # Another label than "Website" means the page of another edition; see other_homepage.
    html = link(name, hp["url"]) if hp and hp["text"] == "Website" else escape(name)
    return html + (f' <span class="cycle">{escape(cycle)}</span>' if cycle else "")


def other_homepage(e):
    hp = e["homepage"]
    return f"Website: {linked(hp)}" if hp and hp["text"] != "Website" else ""


def place(e):
    """Dates and location, as far as they are known."""
    when = e["when"] if e["when"] and re.search(r"\d", e["when"]["text"]) else None
    return " · ".join(([linked(when)] if when else []) + ([escape(e["where"])] if e["where"] else []))


def rate(e):
    """'17.1% ([FAST 2026](url))' or '[SC25](url): 21.7%' -> '17.1% accepted (FAST 2026)'.

    The edition may also be given without a link: '19% (ICDCS 2025)'.
    """
    percent = re.search(r"[\d.]+%", e["acceptance"])
    if not percent:
        return ""
    edition = re.search(r"\[([^]]+)\]\(([^)]+)\)", e["acceptance"])
    if edition:
        return f"{percent[0]} accepted ({link(*edition.groups())})"
    unlinked = re.search(r"\(([^()]+)\)", e["acceptance"])
    return f"{percent[0]} accepted" + (f" ({escape(unlinked[1])})" if unlinked else "")


# List


def call_html(e, today):
    days = (e["date"] - today).days
    number, unit = (days, "day" if days == 1 else "days") if days else ("Today", "")
    deadlines = []
    for d in e["deadlines"]:
        text = fmt_date(d["date"]) + (f", {d['time']}" if d.get("time") else "")
        past = ' class="past"' if d["date"] < today else ""
        deadlines.append(
            f'<li data-date="{d["date"]}"{past}>'
            f'<span class="label">{escape(d["label"])}</span>'
            + link(text, e["source"]["url"], e["source"].get("title"))
            + ('<span class="extended">extended</span>' if d.get("extended_from") else "")
            + '<span class="passed">passed</span></li>')
    details = "".join(f"<p>{p}</p>" for p in (place(e), other_homepage(e)) if p)
    return f"""<article class="call {e['kind']}">
<div class="days{'' if days else ' word'}" data-date="{e['date']}"><b>{number}</b> <span>{unit}</span></div>
<div class="what"><h3>{name_html(e)}</h3>{details}</div>
<ul class="deadlines">{''.join(deadlines)}</ul>
<p class="rate">{rate(e)}</p>
</article>"""


def card_html(e):
    pending = f"Deadline: {linked(e['pending'])}" if e["pending"] else ""
    details = "".join(f"<p>{p}</p>" for p in
                      (pending, linked(e["previous"]), place(e), rate(e), other_homepage(e)) if p)
    return f"""<article class="card">
<div><h3>{name_html(e)}</h3><span class="around">around {e['date']:%b %Y}</span></div>{details}
</article>"""


def list_html(entries, today):
    groups = []
    for kind, title in (("soon", "Closing within two weeks"), ("open", "Open calls")):
        calls = [call_html(e, today) for e in entries if e["kind"] == kind]
        if calls:
            groups.append(f'<section class="group">\n<h2>{title}</h2>\n' + "\n".join(calls) + "\n</section>")
    cards = [card_html(e) for e in entries if e["kind"] == "tba"]
    if cards:
        groups.append('<section class="group">\n<h2>Not announced yet</h2>\n'
                      '<p class="hint">Ordered as if each deadline falls on last year\'s date.</p>\n'
                      '<div class="cards">\n' + "\n".join(cards) + "\n</div>\n</section>")
    return "\n".join(groups)


# Timeline


def parse_span(text):
    """First and last day of 'May 24-27, 2027' or 'February 28-March 1, 2028'; None if unclear."""
    m = re.fullmatch(r"([A-Z][a-z]+)\.? (\d+)(?:, (\d{4}))?"
                     r"(?: ?[-–] ?(?:([A-Z][a-z]+)\.? )?(\d+))?, (\d{4})", text.strip())
    if not m:
        return None
    month1, day1, year1, month2, day2, year2 = m.groups()
    try:
        m1 = MONTHS.index(month1[:3]) + 1
        m2 = MONTHS.index(month2[:3]) + 1 if month2 else m1
        last = dt.date(int(year2), m2, int(day2 or day1))
        first = dt.date(int(year1) if year1 else last.year - (m1 > m2), m1, int(day1))
    except ValueError:
        return None
    return (first, last) if first <= last else None


def add_months(first, n):
    """First day of the month n months after the month starting on `first`."""
    years, month = divmod(first.month - 1 + n, 12)
    return dt.date(first.year + years, month + 1, 1)


def timeline_html(entries, today, warnings):
    start = today.replace(day=1)
    n = TIMELINE_MONTHS
    while entries and add_months(start, n) <= entries[-1]["date"]:
        n += 1
    end = add_months(start, n)

    def at(d):
        """Position on the axis, in percent; overdue dates go to the left edge."""
        return max(0, (d - start).days / (end - start).days * 100)

    def label(tag, left, right, flip):
        """Style for a text placed after `left`, or before `right` near the end of the axis."""
        return f'{tag} style="right:{100 - right:.2f}%"' if flip else f'{tag} style="left:{left:.2f}%"'

    axis = []
    for i in range(n):
        month = add_months(start, i)
        text = f"{month:%b %Y}" if i == 0 or month.month == 1 else f"{month:%b}"
        axis.append(f'<span style="left:{at(month):.2f}%">{text}</span>')
    axis.append(f'<span class="today" data-start="{start}" data-end="{end}" style="left:{at(today):.2f}%"></span>')

    rows = []
    for e in entries:
        x = at(e["date"])
        marks = []
        for d in e.get("deadlines", []):
            if start <= d["date"] < e["date"]:
                title = escape(f"{d['label']}: {fmt_date(d['date'])}")
                marks.append(f'<i class="tick" title="{title}" style="left:{at(d["date"]):.2f}%"></i>')

        span = parse_span(e["when"]["text"]) if e["when"] else None
        if e["when"] and not span and re.search(r"\d", e["when"]["text"]):
            warnings.append(f"{e['name']}: cannot read the dates \"{e['when']['text']}\"; "
                            "the timeline will not show the conference")
        city = (e["where"] or "").split(",")[0].split(" (")[0]
        if span and start <= span[0] and span[1] < end:
            a, b = at(span[0]), at(span[1] + dt.timedelta(1))
            marks.append(f'<i class="bar" title="{escape(e["when"]["text"])}" style="left:{a:.2f}%;width:{b - a:.2f}%"></i>')
            if city:
                marks.append(label('<span class="text"', b, a, b > 85) + f">{escape(city)}</span>")
        elif span and span[1] >= end and x < 75:  # otherwise it would cover the deadline
            text = ", ".join(filter(None, [city, f"{span[0]:%b %Y}"]))
            marks.append(f'<span class="text" style="right:0">{escape(text)} →</span>')

        marks.append(f'<i class="dot" style="left:{x:.2f}%"></i>')
        source = e["previous"] if e["kind"] == "tba" else e["source"]
        text = ("~" if e["kind"] == "tba" else "") + fmt_date(e["date"], False)
        tooltip = source["text"] if e["kind"] == "tba" else source.get("title")
        style = label("", x, x, x > 90)
        marks.append(link(text, source["url"], tooltip, ' class="text"' + style) if source.get("url")
                     else f'<span class="text"{style}>{escape(text)}</span>')
        rows.append(f'<div class="row {e["kind"]}"><div class="name">{name_html(e)}</div>'
                    f'<div class="track">{"".join(marks)}</div></div>')
    return ('<div class="chart">\n<div class="axis" aria-hidden="true">' + "".join(axis) + "</div>\n"
            + "\n".join(rows) + "\n</div>")


def last_checked(readme):
    m = re.search(r"^Deadlines last checked (\d{4}-\d\d-\d\d)", readme, re.M)
    if not m:
        raise DataError("README.md has no 'Deadlines last checked YYYY-MM-DD' line")
    return dt.date.fromisoformat(m[1])


def render(conferences, readme, today):
    """Return (page, warnings)."""
    warnings = []
    entries = generate.resolve_all(conferences, today)
    values = {
        "CHECKED": fmt_date(last_checked(readme)),
        "LIST": list_html(entries, today),
        "TIMELINE": timeline_html(entries, today, warnings),
    }
    page = re.sub(r"\{\{([A-Z]+)\}\}", lambda m: values[m[1]], TEMPLATE.read_text(encoding="utf-8"))
    return page, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=dt.date.fromisoformat,
                        help="pretend today is this date (YYYY-MM-DD), to preview")
    parser.add_argument("--out", type=Path, default=generate.ROOT / "_site", help="output folder (default: _site)")
    args = parser.parse_args()
    today = args.date or generate.today_aoe()

    conferences = yaml.safe_load(generate.DATA.read_text(encoding="utf-8"))
    try:
        page, warnings = render(conferences, generate.README.read_text(encoding="utf-8"), today)
    except DataError as e:
        sys.exit(f"cannot build the website: {e}")

    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "warning: "
    for w in warnings:
        print(prefix + w, file=sys.stderr)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "index.html").write_text(page, encoding="utf-8")
    print(f"{args.out / 'index.html'} written (as of {today}, AoE)")


if __name__ == "__main__":
    main()
