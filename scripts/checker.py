#!/usr/bin/env python3
"""Ask Claude whether conferences in conferences.yaml have news, and propose changes.

The checker picks the conferences due for a check today (see `pick`), asks Claude
about each one in a separate session that can only read web pages, verifies each
answer (dates, edition, a quote from the cited page), and writes an updated
conferences.yaml and a Markdown report to an output directory. It never edits
the repository's conferences.yaml unless --apply is given. The GitHub workflow
.github/workflows/check-conferences.yml turns the output into a pull request.

What gets checked when (deadlines are Anywhere on Earth, Mondays are UTC):
- last deadline within WATCH_DAYS ahead or behind: every day (extensions);
- call open, last deadline further out: every day;
- next edition not announced, expected within SOON_DAYS or overdue: Mondays;
- next edition expected later: one Monday in four (the series take turns).

Usage:
  python3 scripts/checker.py pick [--date YYYY-MM-DD] [--all] [--only NAME ...]
  python3 scripts/checker.py run --out DIR [--date YYYY-MM-DD] [--all] [--only NAME ...] [--apply]
  python3 scripts/checker.py publish DIR [--repo CHECKOUT]   (in the GitHub workflow only)

Needs the `claude` command line, logged in or with CLAUDE_CODE_OAUTH_TOKEN set.
CHECKER_MODEL and CHECKER_EFFORT override the model and effort level.
"""

import argparse
import concurrent.futures
import copy
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate  # noqa: E402

ROOT = generate.ROOT
DATA = generate.DATA
PROMPT = Path(__file__).resolve().parent / "checker_prompt.md"

MODEL = os.environ.get("CHECKER_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("CHECKER_EFFORT", "high")
MAX_TURNS = 40
TIMEOUT_S = 20 * 60
WORKERS = 3
WATCH_DAYS = 7
SOON_DAYS = 120
BRANCH = "conference-checker"
ISSUE_TITLE = "Conference checker needs you"
USER_AGENT = "Mozilla/5.0 (compatible; conference-list-checker)"

# Fields that describe one edition; they go when an entry moves to the next edition.
EDITION_FIELDS = ["deadlines", "source", "previous", "pending", "when", "where", "homepage"]
# Changed fields that need their own evidence.
NEEDS_EVIDENCE = ["deadlines", "pending", "when", "where", "homepage"]
FIELD_ORDER = ["name", "deadlines", "source", "previous", "pending", "when", "where",
               "homepage", "website", "acceptance", "checker_notes"]
SUBFIELD_ORDER = ["label", "text", "date", "time", "extended_from", "url", "title"]

DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
LINK = {"type": "object", "additionalProperties": False, "required": ["text", "url", "title"],
        "properties": {"text": {"type": "string"}, "url": {"type": "string"},
                       "title": {"type": "string"}}}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "summary", "changes", "remove", "evidence", "notes"],
    "properties": {
        "status": {"enum": ["no_change", "update", "needs_human"]},
        "summary": {"type": "string"},
        "changes": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "deadlines": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["label", "date"],
                    "properties": {"label": {"type": "string"}, "date": DATE,
                                   "time": {"type": "string"}, "extended_from": DATE}}},
                "source": {"type": "object", "additionalProperties": False,
                           "required": ["url", "title"],
                           "properties": {"url": {"type": "string"}, "title": {"type": "string"}}},
                "pending": LINK,
                "when": LINK,
                "where": {"type": "string"},
                "homepage": {"type": "string"},
                "website": {"type": "string"},
            },
        },
        "remove": {"type": "array", "items": {"enum": ["pending", "when", "where", "homepage"]}},
        "evidence": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["field", "url", "quote"],
            "properties": {"field": {"enum": ["name", "deadlines", "source", "pending", "when",
                                              "where", "homepage", "website"]},
                           "url": {"type": "string"}, "quote": {"type": "string"}}}},
        "notes": {"type": "string"},
    },
}


class Rejected(Exception):
    pass


# ---------------------------------------------------------------- the YAML file

def load(path=DATA):
    """Return (header text, [(entry, block text, separator)])."""
    text = path.read_text(encoding="utf-8")
    entries = yaml.safe_load(text)
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("- name:")]
    if len(starts) != len(entries):
        sys.exit(f"{path.name}: every entry must start with a '- name:' line")
    header = "".join(lines[: starts[0]])
    blocks = []
    for entry, start, end in zip(entries, starts, starts[1:] + [len(lines)]):
        chunk = lines[start:end]
        n = len(chunk)
        while n and not chunk[n - 1].strip():
            n -= 1
        blocks.append((entry, "".join(chunk[:n]), "".join(chunk[n:])))
    return header, blocks


def scalar(value, flow=False):
    """A YAML scalar, plain when it reads back unchanged, else double-quoted."""
    if isinstance(value, dt.date):
        return value.isoformat()
    s = str(value)
    probe = "{k: %s}" if flow else "k: %s"
    try:
        if s and yaml.safe_load(probe % s) == {"k": s}:
            return s
    except yaml.YAMLError:
        pass
    return json.dumps(s, ensure_ascii=False)


def ordered(d, order):
    keys = [k for k in order if k in d]
    return keys + [k for k in d if k not in keys]


def emit(entry):
    """The entry in the file's style."""
    out = []
    for i, key in enumerate(ordered(entry, FIELD_ORDER)):
        lead = "- " if i == 0 else "  "
        value = entry[key]
        if isinstance(value, list):
            out.append(f"{lead}{key}:")
            for item in value:
                pairs = ", ".join(f"{k}: {scalar(item[k], flow=True)}"
                                  for k in ordered(item, SUBFIELD_ORDER))
                out.append(f"    - {{{pairs}}}")
        elif isinstance(value, dict):
            out.append(f"{lead}{key}:")
            out += [f"    {k}: {scalar(value[k])}" for k in ordered(value, SUBFIELD_ORDER)]
        else:
            out.append(f"{lead}{key}: {scalar(value)}")
    return "\n".join(out) + "\n"


def dump(header, blocks):
    return header + "".join(block + sep for _, block, sep in blocks)


# ---------------------------------------------------------------- picking

def aoe_today():
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).date()


def run_dates(args):
    """(today, day): the AoE date, to compare with deadlines, and the UTC date of the run.

    The daily run starts before noon UTC, when the AoE date is still the day before,
    and GitHub may start it hours late, after the AoE date has changed. So the Monday
    checks and the date of the check go by the UTC date.
    """
    if args.date:
        return args.date, args.date
    return aoe_today(), dt.datetime.now(dt.timezone.utc).date()


def series(name):
    """'SIGMETRICS 2027 (winter)' -> 'SIGMETRICS', 'SC27' -> 'SC'."""
    m = re.match(r"[A-Za-z][A-Za-z-]*?(?=\d|\s|$)", name)
    return m.group() if m else name


def rolled_over(c, today):
    deadlines = c.get("deadlines") or []
    return bool(deadlines) and max(d["date"] for d in deadlines) < today


def situation(c, today):
    """(kind, key date): kind is 'deadline', 'open' or 'next'."""
    deadlines = c.get("deadlines") or []
    if deadlines:
        last = max(d["date"] for d in deadlines)
        days = (last - today).days
        if -WATCH_DAYS <= days <= WATCH_DAYS:
            return "deadline", last
        if days > WATCH_DAYS:
            return "open", last
        return "next", generate.one_year_later(last)
    return "next", generate.one_year_later(c["previous"]["date"])


def schedule(c, today, day, week_of):
    """Why the entry is due today, or None. week_of maps a series to its week (0-3)."""
    kind, date = situation(c, today)
    monday = day.weekday() == 0
    if kind == "deadline":
        return "daily: last deadline within a week"
    if kind == "open":
        return "daily: call open"
    if (date - today).days <= SOON_DAYS:
        return "weekly: next edition expected soon or overdue" if monday else None
    week = day.isocalendar()[1]
    if monday and week % 4 == week_of[series(c["name"])]:
        return "monthly: next edition expected later"
    return None


def pick(blocks, today, day, everything=False, only=None):
    # Monthly checks: the series take turns, in alphabetical order, over four weeks.
    names = sorted({series(c["name"]) for c, _, _ in blocks}, key=str.casefold)
    week_of = {name: i % 4 for i, name in enumerate(names)}
    jobs = []
    for i, (c, _, _) in enumerate(blocks):
        if only:
            if any(c["name"].casefold().startswith(o.casefold()) for o in only):
                jobs.append((i, "asked for by name"))
        elif everything:
            jobs.append((i, "full check"))
        else:
            why = schedule(c, today, day, week_of)
            if why:
                jobs.append((i, why))
    return jobs


# ---------------------------------------------------------------- asking Claude

def in_days(date, today):
    n = (date - today).days
    if n == 0:
        return "today"
    if n > 0:
        return f"in {n} day{'s' * (n != 1)}"
    return f"{-n} day{'s' * (n != -1)} ago"


def describe(c, today):
    """The situation paragraph of the prompt, and the name the answer may use."""
    name = c["name"]
    kind, date = situation(c, today)
    fd = generate.fmt_date(date)
    if kind in ("deadline", "open") and date >= today:
        text = (
            f"{name}'s call for papers is open. Its last deadline is {fd} ({in_days(date, today)}).\n"
            "Check:\n"
            "- whether any deadline in the entry was extended or changed, a deadline was added "
            "(for example a separate abstract registration), or a time zone other than AoE is now given;\n"
            f"- whether {name}'s dates (when), location (where) and homepage are announced and match the "
            "entry; fill them in if they are missing.\n"
        )
        return text, name
    if kind == "deadline":
        nxt = generate.next_edition_name(name)
        text = (
            f"{name}'s last deadline, {fd}, passed {in_days(date, today)}, so the table now shows {nxt} "
            "as not yet announced. Deadlines are often extended on or just after the deadline day.\n"
            "Check:\n"
            f"- whether {name}'s deadlines were extended (then give the new deadlines and keep the name "
            f"{name});\n"
            f"- whether {name}'s dates (when), location (where) and homepage are announced and match the "
            "entry.\n"
            f"Do not look for {nxt} in this check.\n"
        )
        return text, name
    if rolled_over(c, today):
        nxt = generate.next_edition_name(name)
        text = (
            f"{name}'s deadlines have passed, so the table shows {nxt} as not yet announced, with "
            f"{name}'s deadlines as the previous edition's. Going by last year, {nxt}'s main deadline "
            f"would be around {fd} ({in_days(date, today)}).\n"
            f"Look for {nxt}:\n"
            f"- its call for papers with deadlines: give name \"{nxt}\", deadlines, source, and when, "
            "where and homepage if announced;\n"
            f"- if there are no deadlines yet but {nxt}'s dates, location or website are announced: give "
            f"name \"{nxt}\" and those fields;\n"
            f"- if an official page lists {nxt}'s deadlines as TBD: give name \"{nxt}\" and pending.\n"
            "The checker turns the passed deadlines into the previous edition's and drops the old "
            "edition's source, when, where and homepage, unless you give new ones.\n"
        )
        return text, nxt
    text = (
        f"{name} is not yet announced in the table: the entry has no deadlines and shows the previous "
        f"edition's instead ({c['previous']['text']}). Going by last year, {name}'s main deadline "
        f"would be around {fd} ({in_days(date, today)}).\n"
        f"Look for {name} (keep this name):\n"
        "- its call for papers with deadlines: give deadlines, source, and when, where and homepage if "
        "announced (the checker then drops previous and pending);\n"
        f"- if there are no deadlines yet: {name}'s dates (when), location (where) and homepage, if "
        "announced and missing or different in the entry;\n"
        "- if an official page lists the deadlines as TBD: pending.\n"
    )
    return text, name


def build_prompt(blocks, i, today):
    c, block, _ = blocks[i]
    text, _ = describe(c, today)
    related = [b for j, (o, b, _) in enumerate(blocks)
               if j != i and series(o["name"]) == series(c["name"])]
    related_text = ""
    if related:
        related_text = ("Other entries of the same series, for context only (they are checked "
                        "separately, don't report on them):\n```yaml\n" + "\n".join(related) + "\n```\n")
    notes = ""
    if c.get("checker_notes"):
        notes = f"The maintainer's notes for this conference: {c['checker_notes']}\n"
    template = PROMPT.read_text(encoding="utf-8")
    return (template.replace("{{TODAY}}", f"{today.isoformat()} ({today:%A})")
            .replace("{{SITUATION}}", text)
            .replace("{{ENTRY}}", block)
            .replace("{{RELATED}}", related_text)
            .replace("{{NOTES}}", notes))


def ask_claude(prompt):
    cmd = [
        "claude", "-p",
        "--restricted", "--strict-mcp-config", "--no-session-persistence",
        "--disable-slash-commands",
        "--tools", "WebFetch,WebSearch",
        "--allowedTools", "WebFetch,WebSearch",
        "--permission-mode", "dontAsk",
        "--model", MODEL, "--effort", EFFORT,
        "--max-turns", str(MAX_TURNS),
        "--output-format", "json",
        "--json-schema", json.dumps(SCHEMA),
    ]
    with tempfile.TemporaryDirectory() as cwd:  # nothing of the repository in reach
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                           timeout=TIMEOUT_S, cwd=cwd)
    try:
        result = json.loads(p.stdout)
    except json.JSONDecodeError:
        tail = (p.stderr or p.stdout).strip()[-500:]
        raise RuntimeError(f"claude exited with {p.returncode}: {tail}")
    usage = {"turns": result.get("num_turns"), "cost_usd": result.get("total_cost_usd") or 0}
    if result.get("is_error") or result.get("subtype") != "success" or not result.get("structured_output"):
        raise RuntimeError(f"claude stopped: {result.get('subtype')} {str(result.get('result'))[:300]}")
    return result["structured_output"], usage


# ---------------------------------------------------------------- checking answers

def parse_date(s):
    try:
        return dt.date.fromisoformat(s)
    except ValueError:  # e.g. 2027-02-30
        raise Rejected(f"{s} is not a valid date")


def previous_from(c):
    """The 'previous' field for an entry whose deadlines passed, as the table shows it."""
    deadlines = c["deadlines"]
    src = c["source"]
    title = src.get("title")
    if title and not title.startswith(c["name"]):
        title = f"{c['name']} {title}"
    prev = {"text": generate.passed_deadlines_text(c["name"], deadlines),
            "date": max(d["date"] for d in deadlines), "url": src["url"]}
    if title:
        prev["title"] = title
    return prev


def merge(old, answer, today):
    """Apply an answer to an entry: (new entry, changed field names). Raises Rejected."""
    changes = copy.deepcopy(answer.get("changes") or {})
    new = copy.deepcopy(old)
    name = changes.pop("name", old["name"]).strip()
    if name != old["name"]:
        if not rolled_over(old, today) or name != generate.next_edition_name(old["name"]):
            raise Rejected(f'renames "{old["name"]}" to "{name}"; only an entry whose deadlines '
                           f'have passed can move to its next edition '
                           f'("{generate.next_edition_name(old["name"])}")')
        prev = previous_from(old)
        for f in EDITION_FIELDS:
            new.pop(f, None)
        new["previous"] = prev
        new["name"] = name
    for f in answer.get("remove") or []:
        new.pop(f, None)
    if "deadlines" in changes:
        known = {d["date"] for d in old.get("deadlines") or []}
        deadlines = []
        for d in changes["deadlines"]:
            item = {"label": d["label"].strip(), "date": parse_date(d["date"])}
            if d.get("time"):
                item["time"] = d["time"].strip()
            if d.get("extended_from"):
                item["extended_from"] = parse_date(d["extended_from"])
                if item["extended_from"] >= item["date"]:
                    raise Rejected(f"{item['label']}: extended to {item['date']}, which is not after "
                                   f"{item['extended_from']}")
            new_date = item["date"] not in known
            if new_date and not today - dt.timedelta(days=30) <= item["date"] <= today + dt.timedelta(days=730):
                raise Rejected(f"{item['label']} deadline {item['date']} is not between a month ago "
                               "and two years from now")
            deadlines.append(item)
        if not deadlines:
            raise Rejected("an empty deadline list")
        if [d["date"] for d in deadlines] != sorted(d["date"] for d in deadlines):
            raise Rejected("deadlines are not in date order")
        changes["deadlines"] = deadlines
        new.pop("previous", None)
        new.pop("pending", None)
    for f, v in changes.items():
        new[f] = v.strip() if isinstance(v, str) else v
    if new.get("deadlines") and not (new.get("source") or {}).get("url"):
        raise Rejected("deadlines without a source page")
    try:
        generate.check(new)
    except generate.DataError as e:
        raise Rejected(str(e))
    changed = [f for f in FIELD_ORDER if old.get(f) != new.get(f)]
    return new, changed


def page_text(url, cache):
    if url not in cache:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read(5_000_000)
                charset = r.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
            text = re.sub(r"(?s)<[^>]+>", " ", text)
            cache[url] = (normalize(html.unescape(text)), None)
        except urllib.error.HTTPError as e:
            cache[url] = (None, f"HTTP {e.code}")
        except Exception as e:  # network errors, timeouts, bad URLs
            cache[url] = (None, type(e).__name__)
    return cache[url]


def normalize(s):
    """Text for matching quotes: no whitespace at all, since removing HTML tags moves it around."""
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)
    s = re.sub(r"[\u2018\u2019]", "'", s)
    s = re.sub(r"[\u201c\u201d]", '"', s)
    return re.sub(r"\s+", "", s).casefold()


def verify(evidence, cache):
    """Add 'check' to each evidence item: found, not found, or why it could not be checked."""
    for ev in evidence:
        text, error = page_text(ev["url"], cache)
        if error:
            ev["check"] = f"could not fetch the page ({error})"
            continue
        parts = [normalize(p) for p in re.split(r"\.\.\.|…", ev["quote"]) if p.strip()]
        ev["check"] = "found" if parts and all(p in text for p in parts) else "not found"


def review(old, answer, today, cache):
    """Turn an answer into a result dict with outcome update/no_change/needs_human/rejected."""
    status = answer.get("status")
    result = {"answer": answer}
    if status == "no_change":
        return {**result, "outcome": "no_change"}
    if status == "needs_human":
        return {**result, "outcome": "needs_human"}
    try:
        new, changed = merge(old, answer, today)
        if not changed:
            return {**result, "outcome": "no_change"}
        evidence = answer.get("evidence") or []
        if not evidence:
            raise Rejected("no evidence given")
        cited = {ev["field"] for ev in evidence}
        missing = [f for f in changed if f in NEEDS_EVIDENCE and f not in cited
                   and f in (answer.get("changes") or {})]
        if missing:
            raise Rejected(f"no evidence for {', '.join(missing)}")
    except Rejected as e:
        return {**result, "outcome": "rejected", "reason": str(e)}
    verify(evidence, cache)
    return {**result, "outcome": "update", "new": new, "changed": changed}


# ---------------------------------------------------------------- the report

def cell(v):
    if v is None:
        return "–"
    if isinstance(v, list):
        lines = []
        for d in v:
            line = f"{d['label']}: {generate.fmt_date(d['date'])}"
            if d.get("time"):
                line += f", {d['time']}"
            if d.get("extended_from"):
                line += f" (extended from {generate.fmt_date(d['extended_from'])})"
            lines.append(line)
        s = "<br>".join(lines)
    elif isinstance(v, dict):
        label = v.get("text") or v.get("title") or v.get("url")
        s = f"[{label}]({v['url']})" if v.get("url") else str(label)
    else:
        s = str(v)
    return s.replace("|", "\\|").replace("\n", " ")


def quote_md(s):
    return " ".join(s.split()).replace("|", "\\|")


CHECK_MARK = {"found": "✅ quote found on the page", "not found": "⚠️ quote NOT found on the page"}


def report(results, day, scope):
    updates = [r for r in results if r["outcome"] == "update"]
    needs = [r for r in results if r["outcome"] == "needs_human"]
    rejected = [r for r in results if r["outcome"] == "rejected"]
    failed = [r for r in results if r["outcome"] == "failed"]
    unchanged = [r for r in results if r["outcome"] == "no_change"]
    out = [f"### Conference check, {day.isoformat()} ({scope})", ""]
    if updates:
        out += ["#### Proposed changes", ""]
    for r in updates:
        old, new, a = r["old"], r["new"], r["answer"]
        title = old["name"] if new["name"] == old["name"] else f"{old['name']} → {new['name']}"
        out += [f"**{title}**: {a['summary']}", "", "| Field | Before | After |", "|---|---|---|"]
        out += [f"| {f} | {cell(old.get(f))} | {cell(new.get(f))} |" for f in r["changed"]]
        out += ["", "Evidence:"]
        for ev in a["evidence"]:
            mark = CHECK_MARK.get(ev.get("check"), f"⚠️ {ev.get('check')}")
            out.append(f"- {ev['field']}: “{quote_md(ev['quote'])}” ([page]({ev['url']})) {mark}")
        if a.get("notes"):
            out += ["", f"Notes: {a['notes']}"]
        out.append("")
    if needs:
        out += ["#### Needs you", ""]
        for r in needs:
            a = r["answer"]
            out.append(f"- <!-- needs:{r['old']['name']} -->**{r['old']['name']}**: {a['summary']} "
                       f"{a.get('notes', '')}".rstrip())
            for ev in a.get("evidence") or []:
                out.append(f"  - “{quote_md(ev['quote'])}” ([page]({ev['url']}))")
        out.append("")
    if rejected:
        out += ["#### Answers the checker rejected", ""]
        for r in rejected:
            out.append(f"- **{r['old']['name']}**: {r['reason']}. Claude said: {r['answer']['summary']}")
        out.append("")
    if failed:
        out += ["#### Checks that failed", ""]
        out += [f"- **{r['old']['name']}**: {r['error']}" for r in failed]
        out.append("")
    if unchanged:
        out += ["Checked, nothing new: " + ", ".join(r["old"]["name"] for r in unchanged) + ".", ""]
    if not results:
        out += ["Nothing was due for a check.", ""]
    turns = sum((r.get("usage") or {}).get("turns") or 0 for r in results)
    cost = sum((r.get("usage") or {}).get("cost_usd") or 0 for r in results)
    out.append(f"<sub>{len(results)} conference(s) checked with {MODEL} (effort {EFFORT}): "
               f"{turns} turns, ${cost:.2f} at API list prices.</sub>")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- commands

def cmd_pick(args):
    _, blocks = load(args.data)
    today, day = run_dates(args)
    jobs = pick(blocks, today, day, args.all, args.only)
    print(f"Due for a check on {day} ({day:%A}; AoE date {today}):")
    for i, why in jobs:
        c = blocks[i][0]
        kind, date = situation(c, today)
        print(f"- {c['name']} [{why}; {kind}, key date {date}]")
    if not jobs:
        print("- nothing")


def cmd_run(args):
    header, blocks = load(args.data)
    today, day = run_dates(args)
    jobs = pick(blocks, today, day, args.all, args.only)
    scope = ("all conferences" if args.all else "selected: " + ", ".join(args.only) if args.only
             else "scheduled checks")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print(f"{day} (AoE date {today}): {len(jobs)} conference(s) to check with {MODEL}", flush=True)

    def check(job):
        i, why = job
        c = blocks[i][0]
        try:
            answer, usage = ask_claude(build_prompt(blocks, i, today))
        except Exception as e:
            return {"index": i, "old": c, "why": why, "outcome": "failed", "error": str(e)}
        return {"index": i, "old": c, "why": why, "answer": answer, "usage": usage}

    results = []
    cache = {}
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        for r in pool.map(check, jobs):
            if "answer" in r:
                try:
                    r.update(review(r["old"], r["answer"], today, cache))
                except Exception as e:  # one odd answer must not lose the other results
                    r.update(outcome="failed", error=f"could not process the answer: {e!r}")
            results.append(r)
            print(f"- {r['old']['name']}: {r['outcome']} "
                  f"{r.get('reason') or r.get('error') or (r.get('answer') or {}).get('summary', '')}",
                  flush=True)

    for r in results:
        if r["outcome"] == "update":
            entry, _, sep = blocks[r["index"]]
            blocks[r["index"]] = (r["new"], emit(r["new"]), sep)
    text = dump(header, blocks)
    try:
        generate.render(yaml.safe_load(text), today)
    except generate.DataError as e:  # should not happen: each entry was checked
        sys.exit(f"the updated file does not render: {e}")
    (out / "conferences.yaml").write_text(text, encoding="utf-8")
    md = report(results, day, scope)
    (out / "report.md").write_text(md, encoding="utf-8")
    updates = [r for r in results if r["outcome"] == "update"]
    names = [r["new"]["name"] for r in updates]
    meta = {
        "date": day.isoformat(),
        "changed": bool(updates),
        "needs_human": any(r["outcome"] == "needs_human" for r in results),
        "commit_title": "Checker: " + ", ".join(names) if names else "",
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    raw = [{k: v for k, v in r.items() if k not in ("old", "new", "index")} for r in results]
    (out / "results.json").write_text(json.dumps(raw, indent=2, default=str) + "\n", encoding="utf-8")
    if args.apply and updates:
        args.data.write_text(text, encoding="utf-8")
        print(f"Updated {args.data}")
    print(f"Report: {out / 'report.md'}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={str(meta['changed']).lower()}\n")
            f.write(f"needs_human={str(meta['needs_human']).lower()}\n")
            f.write(f"failed={sum(r['outcome'] == 'failed' for r in results)}\n")
            f.write(f"checked={len(results)}\n")
            f.write(f"date={meta['date']}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(md)


def sh(*cmd, capture=False, cwd=None):
    p = subprocess.run(cmd, check=True, text=True, capture_output=capture, cwd=cwd)
    return p.stdout.strip() if capture else None


PR_INTRO = """The conference checker ([workflow]({repo}/blob/main/.github/workflows/check-conferences.yml), \
[script]({repo}/blob/main/scripts/checker.py)) asked Claude to check the official conference pages. \
Each change below cites the page and the quote it came from; the checker fetched each page \
again to look for the quote. Review, edit this branch if needed, and merge: the table is \
regenerated after the merge. While this pull request is open, later runs add their changes \
to it as new commits and comments.

"""


def cmd_publish(args):
    """Commit the checker's output to the PR branch and open or update the PR (CI only)."""
    out = Path(args.dir)
    meta = json.loads((out / "meta.json").read_text())
    md = (out / "report.md").read_text()
    run_url = os.environ.get("RUN_URL")
    if run_url:
        md += f"\n<sub>[Workflow run]({run_url})</sub>\n"
    repo_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
    body = out / "body.md"
    prs = json.loads(sh("gh", "pr", "list", "--head", BRANCH, "--state", "open",
                        "--json", "number,headRefOid,isCrossRepository", capture=True))
    prs = [pr for pr in prs if not pr["isCrossRepository"]]  # not from forks
    if meta["changed"]:
        repo = args.repo
        shutil.copyfile(out / "conferences.yaml", repo / "conferences.yaml")
        sh("git", "config", "user.name", "github-actions[bot]", cwd=repo)
        sh("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com",
           cwd=repo)
        sh("git", "commit", "-m", meta["commit_title"], "-m", f"Conference check of {meta['date']}.",
           "conferences.yaml", cwd=repo)
        if prs:  # the run started from the PR's head: don't overwrite anything pushed since
            sh("git", "push", f"--force-with-lease=refs/heads/{BRANCH}:{prs[0]['headRefOid']}",
               "origin", f"HEAD:refs/heads/{BRANCH}", cwd=repo)
            body.write_text(md, encoding="utf-8")
            sh("gh", "pr", "comment", str(prs[0]["number"]), "--body-file", str(body))
        else:
            sh("git", "push", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=repo)
            body.write_text(PR_INTRO.format(repo=repo_url) + md, encoding="utf-8")
            sh("gh", "pr", "create", "--base", "main", "--head", BRANCH,
               "--title", "Conference updates found by the checker", "--body-file", str(body))
        return
    if not meta["needs_human"]:
        return
    # Nothing to commit, but something for the maintainer: one open issue collects it.
    # A conference reported there in the last week is not reported again.
    issues = json.loads(sh("gh", "issue", "list", "--state", "open", "--search",
                           f'"{ISSUE_TITLE}" in:title', "--json", "number,title", capture=True))
    issues = [i for i in issues if i["title"] == ISSUE_TITLE]
    if issues:
        number = str(issues[0]["number"])
        view = json.loads(sh("gh", "issue", "view", number, "--json", "body,comments", capture=True))
        week_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).isoformat()
        recent = view["body"] + "".join(c["body"] for c in view["comments"]
                                        if c["createdAt"] >= week_ago)
        fresh = [m for m in re.findall(r"<!-- needs:(.*?) -->", md)
                 if f"<!-- needs:{m} -->" not in recent]
        if not fresh:
            return
        body.write_text(md, encoding="utf-8")
        sh("gh", "issue", "comment", number, "--body-file", str(body))
    else:
        intro = ("The conference checker found something it could not settle on its own. "
                 "Later findings are added as comments; close this issue once they are handled.\n\n")
        body.write_text(intro + md, encoding="utf-8")
        sh("gh", "issue", "create", "--title", ISSUE_TITLE, "--body-file", str(body))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("pick", "run"):
        p = sub.add_parser(name)
        p.add_argument("--date", type=dt.date.fromisoformat,
                       help="pretend today is this date (YYYY-MM-DD), both AoE and UTC")
        p.add_argument("--all", action="store_true", help="check every conference")
        p.add_argument("--data", type=Path, default=DATA, help="the conference file (default: %(default)s)")
        p.add_argument("--only", metavar="NAME", action="append",
                       help="check the conferences whose name starts with NAME (repeatable)")
    sub.choices["run"].add_argument("--out", required=True, help="directory for the results")
    sub.choices["run"].add_argument("--apply", action="store_true",
                                    help="also write the changes to conferences.yaml")
    p = sub.add_parser("publish")
    p.add_argument("dir", help="the output directory of run")
    p.add_argument("--repo", type=Path, default=ROOT,
                   help="checkout of the branch to commit to (default: this repository)")
    args = parser.parse_args()
    {"pick": cmd_pick, "run": cmd_run, "publish": cmd_publish}[args.command](args)


if __name__ == "__main__":
    main()
