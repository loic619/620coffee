"""Arabica daily certified-stock report (.xls — OLE2 binary, parsed via xlrd).

Source: …/coffee_cert_stock_YYYYMMDD.xls — single sheet, 5 sections:
  • TOTAL BAGS CERTIFIED       (origin × 8 ports: ANT/BAR/HA-BR/HOU/MIAMI/NOLA/NY/VA)
  • TRANSITION BAGS CERTIFIED  (origin × 3 ports: ANT/BAR/HA-BR)
  • TODAY'S GRADING SUMMARY    (passed/failed bags — text or table)
  • Pending Grading Report     (origin × 8 ports)
  • Flagged for Rebagging      (origin × 8 ports, often empty)

Each origin row is bucketed into its ICE C-contract group (Group 0–4) via
ice_arabica_groups for the by_group rollups the certified-stocks panel needs.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

import xlrd

from ..ice_arabica_groups import group_of

log = logging.getLogger(__name__)

_AS_OF = re.compile(r"As of:\s*([A-Za-z]+ \d{1,2}, \d{4})")
_BAG_COUNT = re.compile(r"^\s*(\d[\d,]*|No)\s+Bags\s+(Passed|Failed)", re.IGNORECASE)
# Action-day (June-2026+) grading layout uses matrix sub-section headers
# instead of the old "N Bags Passed Today" one-liner.
_PASSED_HDR = re.compile(r"bags\s+passed\s+grading", re.IGNORECASE)
_FAILED_HDR = re.compile(r"bags\s+failed\s+grading", re.IGNORECASE)

_SECTION_TITLES = (
    ("total_certified", "TOTAL BAGS CERTIFIED"),
    ("transition",      "TRANSITION BAGS CERTIFIED"),
    ("grading_summary", "TODAY'S GRADING SUMMARY"),
    ("pending_grading", "PENDING GRADING REPORT"),
    ("rebagging",       "FLAGGED FOR REBAGGING"),
)


def _to_int(v) -> int | None:
    """Cell → bag count. A BLANK cell is 0 (ICE leaves zero cells empty in
    its matrices). A non-blank cell that is not a number is None — unknown,
    never 0 — and the caller records it as a parse issue. Thousands separators
    ("1,234") are numbers: they used to fall through to 0."""
    if v is None or isinstance(v, bool):
        return 0 if v is None else None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().replace(",", "")
    if s == "":
        return 0
    try:
        return int(float(s))
    except ValueError:
        return None


def _sum_known(values) -> int | None:
    """Sum that stays unknown if any term is unknown."""
    total = 0
    for v in values:
        if v is None:
            return None
        total += v
    return total


def _find_sections(sheet) -> dict[str, int]:
    """First occurrence of each section title (file body later mentions a
    "Transition Bags Certified data is..." explainer row that would otherwise
    overwrite the real section anchor)."""
    found: dict[str, int] = {}
    for r in range(sheet.nrows):
        cell = str(sheet.cell_value(r, 0)).strip().upper()
        for key, title in _SECTION_TITLES:
            if key in found:
                continue
            if cell.startswith(title):
                found[key] = r
                break
    return found


def _find_header_row(sheet, start_row: int, max_skip: int = 6) -> int | None:
    """First row after `start_row` whose row has 'Total' in some column (the
    "...|ANT|BAR|...|Total" header). Returns None if not found within max_skip,
    or if the next section's title comes first — otherwise a table missing its
    own header would borrow the following table's and parse as empty (0)."""
    for r in range(start_row + 1, min(start_row + 1 + max_skip, sheet.nrows)):
        first = str(sheet.cell_value(r, 0)).strip()
        up = first.upper()
        if (_PASSED_HDR.search(first) or _FAILED_HDR.search(first)
                or any(up.startswith(t) for _, t in _SECTION_TITLES)):
            return None
        cells = [str(sheet.cell_value(r, c)).strip() for c in range(sheet.ncols)]
        if any(c.lower() == "total" for c in cells):
            return r
    return None


def _parse_matrix(sheet, section_row: int) -> dict:
    """Parse an origin × port matrix section. Returns a rich roll-up:
        {ports, by_origin, by_port, by_group, grand_total,
         printed_total, verified, issues, duplicate_labels}

    ABSENT IS NOT ZERO, here too:
      • no header row found → grand_total None (unknown), verified False;
      • a non-blank cell that is not a number → that cell, its origin total
        and the grand total are None, verified False;
      • the summed total disagrees with the printed "Total in Bags" row →
        grand_total None, verified False (we cannot tell which is wrong, so
        we store neither rather than a wrong number).
    A repeated origin label is SUMMED (and logged), never overwritten: each
    row is bags ICE counted in its printed total, so overwriting loses bags
    and breaks the reconciliation, while summing keeps every bag and lets the
    printed-total check confirm the result.
    """
    title = str(sheet.cell_value(section_row, 0)).strip()
    header_row = _find_header_row(sheet, section_row)
    if header_row is None:
        why = f"{title!r} (row {section_row}): no header row with 'Total' found"
        log.warning("arabica matrix %s — stored as null, not 0", why)
        return {"ports": [], "by_origin": {}, "by_port": {}, "by_group": {},
                "grand_total": None, "printed_total": None, "verified": False,
                "issues": [why], "duplicate_labels": []}

    headers = [str(sheet.cell_value(header_row, c)).strip() for c in range(sheet.ncols)]
    port_cols: list[tuple[int, str]] = []   # (col_idx, port_code)
    total_col: int | None = None
    for c, h in enumerate(headers):
        if c == 0 or not h:
            continue
        if h.lower() == "total":
            total_col = c
        else:
            port_cols.append((c, h))

    issues: list[str] = []
    duplicates: list[str] = []
    printed_total: int | None = None

    def _cell(r: int, c: int, label: str, col_name: str) -> int | None:
        raw = sheet.cell_value(r, c)
        v = _to_int(raw)
        if v is None:
            issues.append(f"{title!r} row {r} {label!r}/{col_name}: unparseable cell {raw!r}")
        return v

    by_origin: dict[str, dict] = {}
    r = header_row + 1
    while r < sheet.nrows:
        label = str(sheet.cell_value(r, 0)).strip()
        low = label.lower()
        if not label:
            r += 1; continue
        if low.startswith("total in bags") or low.startswith("total"):
            if total_col is not None:
                printed_total = _cell(r, total_col, label, "Total")
            break
        ports = {p: _cell(r, c, label, p) for c, p in port_cols}
        origin_total = (_cell(r, total_col, label, "Total") if total_col is not None
                        else _sum_known(ports.values()))
        grp = group_of(label) or "Unknown"
        if label in by_origin:
            # SPT-3: sum, never overwrite. See docstring.
            duplicates.append(label)
            log.warning("arabica matrix %r: origin %r repeated at row %d — rows summed",
                        title, label, r)
            prev = by_origin[label]
            ports = {p: _sum_known((prev["by_port"].get(p, 0), v)) for p, v in ports.items()}
            origin_total = _sum_known((prev["total"], origin_total))
        by_origin[label] = {"by_port": ports, "group": grp, "total": origin_total}
        r += 1

    by_port = {p: _sum_known(o["by_port"].get(p, 0) for o in by_origin.values()) for _, p in port_cols}
    by_group: dict[str, int | None] = {}
    for o in by_origin.values():
        g = o["group"]
        by_group[g] = _sum_known((by_group.get(g, 0), o["total"]))
    computed_total = _sum_known(o["total"] for o in by_origin.values())
    grand_total = computed_total

    # SPT-2: reconcile against what ICE printed, when it printed one.
    if (grand_total is not None and printed_total is not None
            and grand_total != printed_total):
        issues.append(f"{title!r}: summed total {grand_total} != printed total {printed_total}")
        grand_total = None
    if grand_total is None and not issues:   # defensive: never None without a reason
        issues.append(f"{title!r}: total could not be computed")
    if issues:
        grand_total = None
        for msg in issues:
            log.warning("arabica matrix unverified — %s — stored as null, not 0", msg)

    return {
        "ports":            [p for _, p in port_cols],
        "by_origin":        by_origin,
        "by_port":          by_port,
        "by_group":         by_group,
        "grand_total":      grand_total,
        "printed_total":    printed_total,
        "verified":         not issues,
        "issues":           issues,
        "duplicate_labels": duplicates,
    }


def _parse_grading_summary(sheet, section_row: int) -> dict:
    """Parse "TODAY'S GRADING SUMMARY" in BOTH layouts:

    • No-action / legacy text:  "No Bags Passed Today" / "825 Bags Passed Today"
      (a leading "No" or integer before "Bags Passed/Failed"). No origin detail.
    • Action-day matrix (ICE format from June 2026): a "BAGS PASSED GRADING"
      header followed by an origin × port table ending in a "Total in Bags"
      row; then "BAGS FAILED GRADING" with its own table. We capture the FULL
      matrix for each (by_origin × by_port), not just the grand total, so the
      certified-stocks model can attribute gradings to (origin, port) cohorts.

    ABSENT IS NOT ZERO. A count is set only when an ICE line was matched
    ("No Bags Passed Today" is a real 0). If the section exists but no line
    matches — an unknown wording — the count is None and a warning is logged,
    so an unparsed report can never enter the history as a genuine zero.
    """
    passed: int | None = None
    failed: int | None = None
    passed_text = failed_text = None
    # Per-(origin, port) grading matrices — only present on action-day (matrix)
    # reports; None on legacy/no-action days. Shape mirrors _parse_matrix:
    #   {ports, by_origin: {origin: {by_port, group, total}}, by_port, by_group, grand_total}
    passed_detail: dict | None = None
    failed_detail: dict | None = None
    issues: list[str] = []
    seen: set[str] = set()     # sub-sections found (matched line or matrix header)
    for r in range(section_row + 1, min(section_row + 40, sheet.nrows)):
        text = str(sheet.cell_value(r, 0)).strip()
        low = text.lower()
        if "pending grading" in low or "flagged for rebagging" in low:
            break
        if not text:
            continue
        # Matrix sub-section headers (new format) — parse the whole table.
        # An unverified matrix (no header, garbage cell, total mismatch) gives
        # a None count and no source text — never a 0.
        if _PASSED_HDR.search(low):
            passed_detail = _parse_matrix(sheet, r)
            passed = passed_detail["grand_total"]
            passed_text = f"{passed} bags passed (matrix)" if passed is not None else None
            issues.extend(passed_detail["issues"])
            seen.add("passed")
            continue
        if _FAILED_HDR.search(low):
            failed_detail = _parse_matrix(sheet, r)
            failed = failed_detail["grand_total"]
            failed_text = f"{failed} bags failed (matrix)" if failed is not None else None
            issues.extend(failed_detail["issues"])
            seen.add("failed")
            continue
        # Legacy one-liner: "No|123 Bags Passed/Failed …".
        m = _BAG_COUNT.match(text)
        if m:
            token, kind = m.group(1), m.group(2).lower()
            n = 0 if token.lower() == "no" else int(token.replace(",", ""))
            if kind == "passed":
                passed = n; passed_text = text
            else:
                failed = n; failed_text = text
            seen.add(kind)
    missing = [k for k in ("passed", "failed") if k not in seen]
    if missing:
        log.warning("arabica grading summary (row %d): no ICE line matched for %s — "
                    "stored as null, not 0", section_row, "/".join(missing))
        issues.append(f"grading summary: no ICE line matched for {'/'.join(missing)}")
    return {
        # False when either count is unknown: a matrix that failed to parse or
        # reconcile, or a sub-section whose wording was not recognised.
        "verified":          not issues,
        "issues":            issues,
        "passed_today_bags": passed,
        "failed_today_bags": failed,
        "passed_text":       passed_text,
        "failed_text":       failed_text,
        "passed_detail":     passed_detail,
        "failed_detail":     failed_detail,
    }


def parse_arabica_xls(content: bytes) -> dict:
    wb = xlrd.open_workbook(file_contents=content)
    sheet = wb.sheet_by_index(0)

    # Report date — "As of: May 27, 2026  1:34:30PM" lives in the first ~4 rows.
    report_date_iso: str | None = None
    for r in range(min(5, sheet.nrows)):
        v = str(sheet.cell_value(r, 0))
        m = _AS_OF.search(v)
        if m:
            # ICE switched to abbreviated month names ("Jun 1, 2026") in
            # mid-2026; accept both abbreviated (%b) and full (%B).
            for fmt in ("%b %d, %Y", "%B %d, %Y"):
                try:
                    report_date_iso = datetime.strptime(m.group(1), fmt).date().isoformat()
                    break
                except ValueError:
                    continue
            break

    sections = _find_sections(sheet)
    if "grading_summary" not in sections:
        log.warning("arabica report %s: no TODAY'S GRADING SUMMARY section — "
                    "grading stored as null, not 0", report_date_iso)
    out = {
        "report_date":    report_date_iso,
        "total_certified": _parse_matrix(sheet, sections["total_certified"]) if "total_certified" in sections else None,
        "transition":      _parse_matrix(sheet, sections["transition"])      if "transition"      in sections else None,
        "pending_grading": _parse_matrix(sheet, sections["pending_grading"]) if "pending_grading" in sections else None,
        "rebagging":       _parse_matrix(sheet, sections["rebagging"])      if "rebagging"      in sections else None,
        "grading_today":   _parse_grading_summary(sheet, sections["grading_summary"]) if "grading_summary" in sections else None,
    }
    return out
