"""Turn the pages saved by scripts/sis/scrape.js into catalog data and term schedules.

    python scripts/sis/parse_scrape.py sis_data/scrape-2026-12-01            # report only
    python scripts/sis/parse_scrape.py sis_data/scrape-2026-12-01 --write    # also update the catalog

Always writes, into the scrape folder:

* ``courses.json``: every undergraduate course in the SIS catalog, in the format of
  data/catalog/courses.json.
* ``schedule-<STRM>-<season>-<year>.csv``: one row per class (code, section, days, time,
  instructor, room, plus status, seats, dates and session for reference). Upload it in the
  admin page, Term schedules, for that term.
* ``report.md``: what changed against the catalog: new courses, changed titles, credits and
  descriptions, catalog courses SIS does not list, and classes per term.

With ``--write`` the SIS courses are merged into data/catalog/courses.json (or ``--catalog``):

* SIS values replace the title, credits, description and other SIS fields of a course.
  Prerequisite lists are re-read only when the description changed.
* A course that was added from a college curriculum because SIS did not list it loses the
  "not in the SIS course catalog yet" notice once SIS lists it.
* "This course has not been scheduled." is kept on a course with no classes in any scraped
  term and removed from one that has classes.
* Hand-kept fields (``offered_terms``) and courses SIS does not list are kept as they are.
* A course with ``sis_text_held`` keeps its description and prerequisites: SIS's text for it was
  found wrong (a rule that contradicts the curriculum). The latest SIS text is stored in
  ``sis_text_held.sis_description`` and the report lists it; delete ``sis_text_held`` to take SIS's
  text again once SIS is corrected.

Then seal the data (``python -m app.cli data-seal`` from api/) and validate it, as
docs/data-pipeline.md describes. Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CATALOG = ROOT / "data" / "catalog" / "courses.json"

NOT_SCHEDULED = "This course has not been scheduled."
NOT_IN_SIS = "not in the SIS course catalog yet"
HELD = "sis_text_held"
SEASONS = {"1": "fall", "2": "spring", "3": "summer"}
DAY_ABBREVIATIONS = {
    "Monday": "Mon",
    "Tuesday": "Tue",
    "Wednesday": "Wed",
    "Thursday": "Thu",
    "Friday": "Fri",
    "Saturday": "Sat",
    "Sunday": "Sun",
}
DAY_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]  # the Iraqi week starts on Sunday
CODE_RE = re.compile(r"\b([A-Z]{2,4})\s?-?(\d{3}[A-Z]?)\b")

# Span ids on the SIS course detail page (SSR_CRSE_DTL_FL) and the fields they fill.
DETAIL_FIELDS = {
    "code": "SSR_CRSE_DTL_WK_SSS_SUBJ_CATLG",
    "title": "DERIVED_CRSECAT_DESCR200",
    "career": "SSR_CRSE_OFF_VW_ACAD_CAREER",
    "units": "DERIVED_CRSECAT_UNITS_RANGE",
    "grading": "SSR_CRSE_OFF_VW_GRADING_BASIS",
    "campus": "CAMPUS_TBL_DESCR",
    "academic_group": "ACAD_GROUP_TBL_DESCR",
    "academic_org": "ACAD_ORG_TBL_DESCR",
    "enrollment_requirement": "DERIVED_CRSECAT_DESCR254A",
    "course_attribute": "DERIVED_CRSECAT_SSR_CRSE_ATTR_LONG",
    "description": "SSR_CRSE_OFF_VW_DESCRLONG",
}
SIS_FIELDS = (
    "title",
    "units",
    "career",
    "grading",
    "component",
    "campus",
    "academic_group",
    "academic_org",
    "course_attribute",
    "enrollment_requirement",
    "description",
)
REPORTED_FIELDS = ("title", "units", "description", "component")


def text_of(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    value = html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace("\xa0", " ")
    return "\n".join(re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in value.split("\n")).strip()


def one_line(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def span_values(page: str, span_id: str) -> list[str]:
    """Text of every element whose id is span_id, span_id$<n>$ or span_id$<row>."""
    pattern = re.compile(
        r"<(span|a)\b[^>]*\bid=['\"]" + re.escape(span_id) + r"(?:\$\d+\$)?(?:\$\d+)?['\"][^>]*>(.*?)</\1>",
        re.S,
    )
    return [text_of(m.group(2)) for m in pattern.finditer(page)]


def requisites(description: str, kind: str) -> list[dict[str, Any]]:
    """The scraper's prerequisite lists: each "Prerequisite: ..." sentence with the codes it names."""
    if kind == "prerequisites":
        pattern = r"(?<![-/])\bPre-?requisites?\s*(?:\([^)]*\))?\s*:?\s*(.+?)(?:\.\s|\.$|$)"
    else:
        pattern = r"\b(?:Co-?requisites?|Pre-?\s*/\s*co-?requisites?)\s*:?\s*(.+?)(?:\.\s|\.$|$)"
    found = []
    for match in re.finditer(pattern, description, re.I):
        sentence = match.group(1).strip()
        codes = list(dict.fromkeys(f"{s} {n}" for s, n in CODE_RE.findall(sentence)))
        found.append({"text": sentence, "codes": codes})
    return found


REQUISITE_LINE = re.compile(r"^(?:Course\s+)?(?:Pre|Co)-?\s*(?:/\s*co-?)?\s*req", re.I)


def description_text(text: str) -> str:
    """The description on one line. SIS puts some requisites on a line of their own with no full
    stop ("Prerequisite: CSC 140" then the description), so a full stop is added after such a line
    to keep the rule apart from the next sentence. Other lines are joined as they are, since older
    descriptions break lines mid-sentence."""
    lines = [one_line(line) for line in text.split("\n") if line.strip()]
    for i, line in enumerate(lines[:-1]):
        if REQUISITE_LINE.match(line) and not re.search(r"[.!?;:,]$", line):
            lines[i] = line + "."
    return " ".join(lines)


def parse_detail(page: str) -> dict[str, Any] | None:
    values = {name: (span_values(page, span_id) or [""])[0] for name, span_id in DETAIL_FIELDS.items()}
    # SIS writes some topic courses as a range ("HIS 301-309", "ATH 398-99"); the catalog has
    # always used the first number, as the requirement lists do.
    code = re.sub(r"^([A-Z]{2,5} \d{3}[A-Z]?)-\d{2,3}$", r"\1", one_line(values["code"]))
    if not re.fullmatch(r"[A-Z]{2,5} \w{2,6}", code):
        return None
    components = [c for c in (one_line(v) for v in span_values(page, "DERIVED_CRSECAT_DESCR40")) if c]
    description = description_text(values["description"])
    course = {
        "code": code,
        "title": one_line(values["title"]) or code,
        "units": one_line(values["units"]) or None,
        "career": one_line(values["career"]) or None,
        "grading": one_line(values["grading"]) or None,
        "component": ", ".join(dict.fromkeys(components)) or None,
        "campus": one_line(values["campus"]) or None,
        "academic_group": one_line(values["academic_group"]) or None,
        "academic_org": one_line(values["academic_org"]) or None,
        "course_attribute": one_line(values["course_attribute"]) or None,
        "enrollment_requirement": one_line(values["enrollment_requirement"]) or None,
        "other_fields": {},
        "notices": [],
        "description": description,
        "prerequisites": requisites(description, "prerequisites"),
        "corequisites": requisites(description, "corequisites"),
    }
    return course


@dataclass
class ClassRow:
    code: str
    number: str
    component: str
    status: str
    session: str
    dates: str
    days: str
    time: str
    room: str
    instructor: str
    seats: str
    options: list[str] = field(default_factory=list)


def short_days(text: str) -> str:
    days = [DAY_ABBREVIATIONS.get(word, word) for word in text.split()]
    return " ".join(sorted(dict.fromkeys(days), key=lambda d: DAY_ORDER.index(d) if d in DAY_ORDER else 99))


def meetings(cell: str) -> tuple[str, str]:
    """'Monday Wednesday\\n9:30AM to 10:45AM' -> ('Mon Wed', '9:30AM–10:45AM'); several meetings
    are joined with '; '."""
    lines = [line for line in cell.split("\n") if line.strip()]
    days, times = [], []
    for line in lines:
        if re.search(r"\d{1,2}:\d{2}\s*[AP]M", line):
            times.append(re.sub(r"\s*to\s*", "–", line.strip()))
        elif all(word in DAY_ABBREVIATIONS for word in line.split()):
            days.append(short_days(line))
        else:  # "Multiple meeting schedules", "To be Announced"
            times.append(line.strip())
    return "; ".join(dict.fromkeys(days)), "; ".join(dict.fromkeys(times))


def cells(row: str) -> dict[str, str]:
    """A class table row's cells, keyed by their column class (OPTION_NSFF, SESSION, ...)."""
    result: dict[str, str] = {}
    for position, match in enumerate(re.finditer(r"<td\b([^>]*)>(.*?)</td>", row, re.S)):
        classes = re.search(r"class=['\"]([^'\"]*)['\"]", match.group(1))
        names = [c for c in (classes.group(1).split() if classes else []) if c.isupper() or "_" in c]
        names = [c for c in names if not c.startswith(("ps_", "psc_"))]
        key = names[0] if names else ("STATUS" if position == 1 else f"COL{position}")
        result[key] = match.group(2)
    return result


def per_component(cell: str) -> dict[str, str]:
    """Values of a cell split by the component index in their ids (..._1$, ..._2$), as SIS shows a
    lecture and its lab in one option."""
    parts: dict[str, list[str]] = {}
    for match in re.finditer(
        r"<(span|a)\b[^>]*\bid=['\"][A-Z0-9_]*?_(\d)(?:\$\d+\$)?\$\d+['\"][^>]*>(.*?)</\1>", cell, re.S
    ):
        parts.setdefault(match.group(2), []).append(text_of(match.group(3)))
    if not parts:
        value = text_of(cell)
        return {"1": value} if value else {}
    return {k: "\n".join(v) for k, v in parts.items()}


def parse_classes(page: str, code: str) -> list[ClassRow]:
    found: dict[str, ClassRow] = {}
    for row in re.findall(r"<tr\b[^>]*\bid=['\"]SSR_CLS_DTLS_VW\$\d+_row_\d+['\"][^>]*>.*?</tr>", page, re.S):
        c = cells(row)
        option = text_of(c.get("OPTION_NSFF", ""))
        # "Open / Enrolled" adds the signed-in student's own enrollment: keep only the class status.
        status = one_line(text_of(c.get("STATUS", ""))).split(" / ")[0]
        session = one_line(text_of(c.get("SESSION", "")))
        seats = one_line(text_of(c.get("SEATS", "")))
        comps = per_component(c.get("CMPNT_CLASS_NBR", ""))
        dates = per_component(c.get("DATES", ""))
        times = per_component(c.get("DAYS_TIMES", ""))
        rooms = per_component(c.get("ROOM", ""))
        teachers = per_component(c.get("INSTRUCTOR", ""))
        for index, label in comps.items():
            for line in label.split("\n"):
                m = re.match(r"(.+?)\s*-\s*(\d+)$", line.strip())
                if not m:
                    continue
                component, number = m.group(1), m.group(2)
                if number in found:
                    found[number].options.append(option)
                    continue
                days, time = meetings(times.get(index, ""))
                found[number] = ClassRow(
                    code=code,
                    number=number,
                    component=component,
                    status=status,
                    session=session,
                    dates=one_line(dates.get(index, "")).replace(" - ", "–"),
                    days=days,
                    time=time,
                    room="; ".join(dict.fromkeys(x for x in rooms.get(index, "").split("\n") if x)),
                    instructor="; ".join(dict.fromkeys(x for x in teachers.get(index, "").split("\n") if x)),
                    seats=seats,
                    options=[option],
                )
    return list(found.values())


def term_name(strm: str) -> tuple[str, int, str]:
    """'2702' -> ('spring', 2027, '2026/2027 Spring')."""
    season = SEASONS.get(strm[-1], "term")
    end_year = 2000 + int(strm[:2])
    year = end_year - 1 if season == "fall" else end_year
    return season, year, f"{end_year - 1}/{end_year} {season.title()}"


def load_scrape(folder: Path) -> tuple[dict[str, dict[str, Any]], dict[str, list[ClassRow]], list[str]]:
    """Every course in the SIS catalog (all careers) and the classes of each term.

    SIS can hold one code under several course IDs (an old and a new version, placeholder
    codes such as ATH 3XX). The version kept is the one with classes in a scraped term, then the
    one with a description, then the first."""
    candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    problems: list[str] = []
    for path in sorted((folder / "detail").glob("*.html")):
        course = parse_detail(path.read_text(encoding="utf-8", errors="replace"))
        if course is None:
            problems.append(f"{path.name}: no course code found")
            continue
        if not course["career"]:  # an empty record: no career, title or credits
            continue
        candidates.setdefault(course["code"], []).append((path.stem, course))
    page_classes: dict[str, dict[str, list[ClassRow]]] = {}
    for path in sorted((folder / "classes").glob("*.html")):
        crse, nbr, strm = path.stem.split("_")
        key = f"{crse}_{nbr}"
        page = path.read_text(encoding="utf-8", errors="replace")
        page_classes.setdefault(key, {})[strm] = parse_classes(page, "")
    courses: dict[str, dict[str, Any]] = {}
    schedules: dict[str, dict[str, ClassRow]] = {}
    for code, versions in candidates.items():
        ranked = sorted(
            versions,
            key=lambda kv: (
                not any(page_classes.get(kv[0], {}).values()),
                not kv[1]["description"],
                kv[0],
            ),
        )
        key, course = ranked[0]
        courses[code] = course
        if len(versions) > 1:
            others = ", ".join(k for k, _ in ranked[1:])
            problems.append(f"{code}: SIS has {len(versions)} versions; kept {key}, not {others}")
        for k, _ in versions:  # classes listed under any version of the code
            for strm, rows in page_classes.get(k, {}).items():
                for row in rows:
                    row.code = code
                    schedules.setdefault(strm, {}).setdefault(row.number, row)
    return courses, {strm: list(rows.values()) for strm, rows in schedules.items()}, problems


def write_schedule(path: Path, rows: list[ClassRow]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["code", "section", "days", "time", "instructor", "room", "status", "seats", "dates", "session"]
        )
        for r in sorted(rows, key=lambda r: (r.code, r.component != "Lecture", int(r.number))):
            writer.writerow(
                [
                    r.code,
                    f"{r.component} {r.number}"[:20],
                    r.days,
                    r.time,
                    r.instructor,
                    r.room,
                    r.status,
                    r.seats,
                    r.dates,
                    r.session,
                ]
            )


# The course codes the app accepts (app/domain/codes.py). SIS also lists pre-college courses with
# two-digit numbers (ASP 10, EFP 21: Academic Success and English foundation), which are not added.
VALID_CODE = re.compile(r"^[A-Z]{2,4} (?:\d{3}[A-Z]?|\dXX|XXX)$")


def is_placeholder(code: str) -> bool:
    """Requirement-list placeholders such as ATH 3XX or YYY 999, whose titles come from the lists."""
    return "XX" in code or code.startswith("YYY")


def better_title(old: str | None, new: str) -> str:
    """SIS keeps some titles cut at 30 characters; keep the full title the catalog already has."""
    old = one_line(old or "")
    if old and len(new) >= 25 and old.startswith(new.rstrip()) and len(old) > len(new):
        return old
    return new


def merge(
    catalog: dict[str, dict[str, Any]], sis: dict[str, dict[str, Any]], scheduled: set[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    changes: dict[str, list[str]] = {"added": [], "updated": [], "now_in_sis": []}
    result = {code: dict(course) for code, course in catalog.items()}
    for code, new in sis.items():
        old = result.get(code)
        undergraduate = new["career"] == "Undergraduate"
        if is_placeholder(code) or (old is None and not (undergraduate and VALID_CODE.match(code))):
            continue  # the planner is for undergraduates; graduate courses already listed stay current
        notices = list((old or {}).get("notices", []))
        if undergraduate:  # classes are only scraped for undergraduate courses
            notices = [n for n in notices if n != NOT_SCHEDULED]
            if code not in scheduled:
                notices.append(NOT_SCHEDULED)
        if any(NOT_IN_SIS in n for n in notices):
            changes["now_in_sis"].append(code)
            notices = [n for n in notices if NOT_IN_SIS not in n]
        if old is None:
            result[code] = {**new, "notices": notices}
            changes["added"].append(code)
            continue
        merged = dict(old)
        for name in SIS_FIELDS:
            merged[name] = new[name]
        merged["title"] = better_title(old.get("title"), new["title"])
        if HELD in old:
            merged["description"] = old.get("description")
            merged[HELD] = {**old[HELD], "sis_description": new["description"]}
        elif one_line(old.get("description") or "") != new["description"]:
            merged["prerequisites"], merged["corequisites"] = new["prerequisites"], new["corequisites"]
        merged["notices"] = notices
        if merged != old:
            changes["updated"].append(code)
        result[code] = merged
    return {code: result[code] for code in sorted(result)}, changes


def report(
    folder: Path,
    catalog: dict[str, dict[str, Any]],
    sis: dict[str, dict[str, Any]],
    schedules: dict[str, list[ClassRow]],
    problems: list[str],
) -> str:
    lines = [f"# SIS scrape {folder.name}", ""]
    undergraduate = sum(1 for c in sis.values() if c["career"] == "Undergraduate")
    lines.append(
        f"Courses in SIS: {len(sis)} ({undergraduate} undergraduate). Courses in the catalog: {len(catalog)}."
    )
    lines.append("")
    for strm in sorted(schedules):
        rows = schedules[strm]
        _, _, label = term_name(strm)
        lines.append(
            f"- {label} (term {strm}): {len(rows)} classes of {len({r.code for r in rows})} courses; "
            f"{sum(1 for r in rows if not r.days)} without fixed days"
        )
    new = sorted(
        c for c in set(sis) - set(catalog) if sis[c]["career"] == "Undergraduate" and VALID_CODE.match(c)
    )
    not_added = sorted(
        c for c in set(sis) - set(catalog) if sis[c]["career"] == "Undergraduate" and not VALID_CODE.match(c)
    )
    gone = sorted(
        code
        for code, c in catalog.items()
        if code not in sis and not any(NOT_IN_SIS in n for n in c.get("notices", []))
    )
    still_missing = sorted(
        code
        for code, c in catalog.items()
        if code not in sis and any(NOT_IN_SIS in n for n in c.get("notices", []))
    )
    now_listed = sorted(
        code
        for code, c in catalog.items()
        if code in sis and any(NOT_IN_SIS in n for n in c.get("notices", []))
    )
    lines += ["", f"## New in SIS ({len(new)})", ""]
    lines += [f"- {c}: {sis[c]['title']} ({sis[c]['units']} credits)" for c in new] or ["None."]
    if not_added:
        lines += [
            "",
            f"Not added, as their codes are not course codes the app accepts: {', '.join(not_added)}",
        ]
    lines += ["", f"## Courses from the college curricula that SIS now lists ({len(now_listed)})", ""]
    for c in now_listed:
        diffs = [
            f"{f}: {catalog[c].get(f)!r} → {sis[c].get(f)!r}"
            for f in ("title", "units")
            if one_line(str(catalog[c].get(f) or "")) != one_line(str(sis[c].get(f) or ""))
        ]
        lines.append(f"- {c}: {sis[c]['title']}" + (f" ({'; '.join(diffs)})" if diffs else ""))
    if not now_listed:
        lines.append("None.")
    lines += ["", "## Changed in SIS", ""]
    changed = 0
    for code in sorted(set(sis) & set(catalog)):
        if is_placeholder(code):
            continue
        old, new_c = catalog[code], dict(sis[code])
        new_c["title"] = better_title(old.get("title"), new_c["title"])
        diffs = [
            name
            for name in REPORTED_FIELDS
            if one_line(str(old.get(name) or "")) != one_line(str(new_c.get(name) or ""))
        ]
        if not diffs or code in now_listed:
            continue
        changed += 1
        parts = []
        for name in diffs:
            if name == "description":
                parts.append("description")
            else:
                parts.append(f"{name} {old.get(name)!r} → {new_c.get(name)!r}")
        lines.append(f"- {code}: " + "; ".join(parts))
    if not changed:
        lines.append("None.")
    lines += ["", f"## In the catalog (from SIS before) but no longer listed by SIS ({len(gone)})", ""]
    lines += [f"- {c}: {catalog[c].get('title')}" for c in gone] or ["None."]
    lines += ["", f"## From the college curricula and still not in SIS ({len(still_missing)})", ""]
    lines.append(", ".join(still_missing) or "None.")
    unknown = sorted({r.code for rows in schedules.values() for r in rows} - set(catalog) - set(sis))
    if unknown:
        lines += ["", "## Scheduled courses missing from the catalog", "", ", ".join(unknown)]
    held = sorted(code for code, c in catalog.items() if HELD in c)
    if held:
        lines += ["", f"## Held: SIS text not taken ({len(held)})", ""]
        for code in held:
            sis_text = sis.get(code, {}).get("description", "")
            same = one_line(sis_text) == one_line(catalog[code][HELD].get("sis_description", ""))
            note = "SIS text unchanged since held" if same else "SIS text changed since held: check it"
            lines.append(f"- {code}: {note}. SIS now says: {sis_text[:300]}")
    if problems:
        lines += ["", "## Notes on the SIS pages", ""] + [f"- {p}" for p in problems]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("folder", type=Path, help="Folder scripts/sis/scrape.js wrote")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--write", action="store_true", help="Merge the SIS courses into the catalog")
    args = parser.parse_args(argv)

    sis, schedules, problems = load_scrape(args.folder)
    if not sis:
        print(f"No course pages in {args.folder / 'detail'}", file=sys.stderr)
        return 1
    catalog = json.loads(args.catalog.read_text(encoding="utf-8")) if args.catalog.exists() else {}

    (args.folder / "courses.json").write_text(
        json.dumps(sis, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for strm, rows in schedules.items():
        season, year, _ = term_name(strm)
        write_schedule(args.folder / f"schedule-{strm}-{season}-{year}.csv", rows)
    text = report(args.folder, catalog, sis, schedules, problems)
    (args.folder / "report.md").write_text(text, encoding="utf-8")
    print(text[:1500])

    if args.write:
        scheduled = {r.code for rows in schedules.values() for r in rows}
        merged, changes = merge(catalog, sis, scheduled)
        args.catalog.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(
            f"Wrote {args.catalog}: {len(changes['added'])} added, {len(changes['updated'])} updated "
            f"({len(changes['now_in_sis'])} now listed by SIS), {len(merged)} courses"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
