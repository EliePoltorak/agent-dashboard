#!/usr/bin/env python3
"""
muse_usage_for_dashboard.py -- Muse Code usage for a quota dashboard (Windows)

Runs `muse usage --json` on Muse Code 1.4.13 or newer. Non-JSON
stdout goes through the compatibility text parser.

Usage (Windows, in PowerShell or cmd):
    python muse_usage_for_dashboard.py
    python muse_usage_for_dashboard.py --out muse_usage.json
    python muse_usage_for_dashboard.py --self-test

Output (stdout, or the --out file) is JSON like:
    {
      "provider": "muse_code",
      "source": "muse usage --json",
      "ok": true,
      "collected_at": "2026-11-21T18:30:00",
      "tier": "Power Usage",
      "five_hour_used_percent": 12.0,
      "five_hour_resets_at_ms": 1793961242000,
      "weekly_used_percent": 34.0,
      "weekly_resets_at_ms": 1794182400000,
      "raw": "<stdout from muse>",
      "parse_notes": []
    }

Unknown fields are null. JSON resets use `five_hour_resets_at_ms` and
`weekly_resets_at_ms`. Text resets retain their original strings and
relative durations, when available. `raw` retains the CLI output.
"""

import argparse
import contextlib
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

# Older Muse versions can treat the unknown usage subcommand as a prompt.
MIN_USAGE_VERSION = (1, 4, 13)
VERSION_TTL = 900
VERSION_TIMEOUT = 20  # allow for a cold start of the Windows PowerShell launcher
MAX_RESET_MS = 253_402_300_799_999  # end of year 9999, within the supported date range
VERSION_LINE = re.compile(
    r"(?:Muse(?: Code)?\s+)?v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})"
    r"(?:-R[0-9]+(?:\.[0-9]+)?)?(?:\s+\([0-9.]+-R[0-9.]+\))?",
    re.I,
)
_version_cache = None

# Keywords that identify the two allowances. Keep them broad on purpose.
FIVE_HOUR_KEYS = ("5-hour", "5 hour", "5h", "session", "window")
WEEKLY_KEYS = ("weekly", "week", "7-day", "7 day", "7d")
BARE_KEYS = ("session", "window")  # too common in other labels ("Context window", "Session ID"): count only as the whole label, optionally after "current"


SKIP_LINE = r"\boff\b|discount|threshold|budget|\balert|\bwarn\w*\s+(?:at|when|above|over|threshold)\b|\b(?:extra|overage|bonus|credits?)\b"  # a line about something else that happens to name a window (extra/overage usage, credits): skipped whole, so a real window line carrying such a remark reads as unknown (the safe side; narrower rules would read extra-credit figures and resets as the window's)
ADJ_WORDS = r"(?:not\s+(?:yet\s+)?used|used|left|remain(?:s|ing)?|avail(?:able)?|free|unused|to go)"  # right after the %: "unused"/"not used"/"available"/"free" are the left family, never "used"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # colour / cursor codes a terminal-aware CLI may print even when piped
PCT = r"(?<![\d.,+-])(\d+(?:[.,]\d+)?)\s*%"  # "12,5%" is 12.5; the lookbehind keeps a match from starting inside a number, and a sign ("-5%", "+5%") is never read as the bare figure


def _first_percent(line):
    """The first percentage, as USED: its own direction word right after it ("88% remaining", "66% not used") binds to it, not to a later number on the line.

    With no word right after the %, a "used" or "left/remain(s|ing)" decides only as a label word before the figure ("5-hour remaining: 88%") or after
    "of limit/allowance/quota/plan" ("66% of limit remaining"), and only on a line with no other number before a reset word and not beside a time, a count or a negation; else None.
    On a "usage" line the only word that decides is "usage left/remaining" in the label ("5-hour usage remaining: 88%"); any other left/remaining there is unknown.
    A word followed by ":" or another % figure labels the next column, and one followed by a duration is about time ("34%  Remaining: 66%"), not this figure; bound figures that disagree are unknown; "free"/"available"/"unused" elsewhere are adjectives
    ("34% of the free tier") and are ignored, and "not (yet) used" anywhere is ambiguous: None. A bare % with no direction word counts as used only on a "usage" line, else None."""
    m = re.search(PCT + r"(?:\s*(" + ADJ_WORDS + r")\b)?", line, re.I)
    if not m:
        return None
    if re.search(r"(?:\bof|/)\s*$", line[:m.start()], re.I) or re.search(r"\d\s+of\b[^\d%]*$", line[:m.start()], re.I):
        return None  # "12 of 100%", "12/100%", "12 of your 100% allowance": the % is a total, not the figure
    if re.search(r"\((?:limit|total|max(?:imum)?|cap)\s*:?\s*$", line[:m.start()], re.I):
        return None  # "12 of 50 messages (limit 100%)": a limit, not the figure
    def bound(x):  # a word right after the % that is not the next column's label ("34%  Remaining: 66%")
        return x.group(2) and not re.match(r"\s*(?:tier|trial|plan|models?)\b", line[x.end():], re.I) and not re.match(r"\s*[:=]|\s*\d+(?:[.,]\d+)?\s*(?:%|(?:d|h|m|s|days?|hours?|hrs?|mins?|minutes?|weeks?)(?![a-z]))", line[x.end():], re.I)
    words = [x for x in re.finditer(PCT + r"(?:\s*(" + ADJ_WORDS + r")\b)?", line, re.I) if bound(x)]
    if len(words) > 1 and len({round(float(x.group(1).replace(",", ".")) if re.match(r"used", x.group(2), re.I) else 100 - float(x.group(1).replace(",", ".")), 1) for x in words}) > 1:
        return None  # "Opus 5% used, all models 34% used": bound figures that disagree: unknown
    if not bound(m) and len(re.findall(PCT, line)) > 1:
        return None  # "Weekly limit 100%: 34% used": two figures and none bound to the first: unknown
    pct = float(m.group(1).replace(",", "."))
    if m.group(2) and not bound(m):
        return None  # "34% free 4 hours", "34% used 2 days ago", "34%  Remaining: 66%": the word may not describe this figure: unknown
    word = re.sub(r"\s+", " ", (m.group(2) or "").lower())
    if not word:  # none right after the %: "5-hour remaining: 88%", "88% of limit remaining"; both words and none bound is ambiguous
        if re.search(r"\bnot\s+(?:yet\s+)?used\b", line, re.I):
            return None
        if re.search(r"\b(?:avail(?:able)?|unused|free)\b(?!\s+(?:tier|plan|trial|models?|soon)\b)", line, re.I):
            return None  # "Weekly usage: 66% of limit available", "(unused)": the left family away from the %: unknown, never the "usage" default
        used, left = re.search(r"\bused\b", line, re.I), re.search(r"\b(?:left|remain(?:s|ing)?)\b", line, re.I)
        if left and not used and ((re.search(r"\busage\b", line, re.I) and not (left.start() < m.start() and re.search(r"\busage\s+$", line[:left.start()], re.I))) or (left.start() > m.end() and not re.fullmatch(
                r"\s*of\s+(?:the\s+|your\s+)?(?:limit|allowance|quota|plan)\s*", line[m.end():left.start()], re.I))):
            return None  # an unbound word on a "usage" line, or after the figure, may be about anything ("34% · a day left", "Opus remaining: low"): only a label word ("Weekly remaining: 66%") sets the direction
        if used and not left and used.start() > m.end() and not re.fullmatch(
                r"\s*of\s+(?:the\s+|your\s+)?(?:limit|allowance|quota|plan)\s*", line[m.end():used.start()], re.I):
            return None  # "66% (1,700 of 5,000 tokens used)", "88% · 4 prompts used": a later "used" may be about a count: unknown
        if left or used:
            rest = re.split(r"\bresets?\b", line[:m.start()] + " " + line[m.end():], maxsplit=1, flags=re.I)[0]
            rest = re.sub(r"(?<![\w.,])(?:5\s*-?\s*h(?:ours?|rs?)?|7\s*-?\s*d(?:ays?)?)(?![a-z0-9])", " ", rest, flags=re.I)  # the window's own name ("5-hour", "7 days", "5h")
            if re.search(r"\d", rest) or re.search(r"\b(?:left|remain\w*|used)\s+(?:time|until|before|requests?|prompts?|messages?|tokens?|calls?)\b|\b(?:time|requests?|prompts?|messages?|tokens?|calls?)\s+(?:left|remain\w*|used)\b", line, re.I):
                return None  # an unbound left/remaining may be about another number, a time or a count ("requests left: 120", "remaining time: 4d"): unknown, never flipped
        dur = r"(?<![\w.,])(?:\d+(?:[.,]\d+)?\s*(?:d|h|m|s|days?|hours?|hrs?|mins?|minutes?|weeks?|wks?)(?![a-z])\s*)+"  # "4h 12m", "4h12m", "2 days"
        before = re.search(dur + r"\W{0,3}$", line[:left.start()], re.I) if left else None
        if before and not line[:before.start()].strip() and re.fullmatch(r"(?:5h|7d)\s*", before.group(0), re.I):
            before = None  # "5h left: 88%", "7d remaining: 66%": the window label at the start of the line, not a time
        if left and (before or re.match(r"\W{0,3}" + dur, line[left.end():], re.I)
                     or re.search(r"(?<!-)\b(?:time|days|hours|minutes|day|hour|minute|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\s*$", line[:left.start()], re.I)
                     or re.search(r"\b(?:nothing|none|not|no)\b(?:\s+\w+)?\s*$", line[:left.start()], re.I)):
            return None  # "(remaining: 4h 12m)", "(2 days left)", "days left: 2": the word may be about time (or a window named "last 7 days"): unknown, never flipped or guessed
        if used and left:
            return None
        if left and left.start() > m.end() and re.search(r"\d", line[m.end():left.start()]):
            return None  # "34% (3 days left)": the word is about time, not the allowance
        if not used and not left:
            return pct if re.search(r"\busage\b", line, re.I) else None  # "Weekly usage: 34%" is used; a bare "5-hour: 88%" could be either: unknown
        word = "left" if left else "used"
    return pct if word == "used" else 100 - pct


ALL_KEYS = FIVE_HOUR_KEYS + WEEKLY_KEYS


def _label(line):
    # Window names count only in the label: "Weekly usage: 34% used across all sessions" is weekly, not 5-hour.
    # "Resets in 5 hours" / "Weekly limit resets in 5h": a duration after "reset" is not a window name either.
    return re.split(r":|\d+(?:[.,]\d+)?\s*%|\bresets?\b", line, maxsplit=1, flags=re.I)[0]


def _has_key(line, keys):
    low = _label(line).lower().strip()
    for k in keys:
        if k in BARE_KEYS:
            if re.fullmatch(r"(?:current\s+)?" + k, low):
                return True
        elif re.search(r"(?<!\w)" + re.escape(k) + r"s?(?!\w)", low):  # "Last 5 hours", "Last 7 days"
            return True
    return False


def _find_percent(lines, keys):
    """% on the lines naming `keys`. A label line with no % borrows the next line only if that line starts with the figure, is not a skip line and names no window.

    A line naming both windows is ambiguous and is skipped. A line that names the window and shows a % that cannot be read (ambiguous direction) makes the window
    unknown: a later, different line ("Weekly extra usage: 5% used") is never taken instead. So is a readable % outside 0..100 ("105% used"), and a signed one ("-5%" never reads as 5).
    Scans on after a readable figure: a second line naming the window with a DIFFERENT figure ("Last week: 90%" / "This week: 34%") is ambiguous: None, never a guess. Equal figures agree (to 0.05); once a figure is found, a later line with no readable figure, or an unreadable % after a reset word, does not count.
    """
    found = None
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, [k for k in ALL_KEYS if k not in keys]) or re.search(SKIP_LINE, line, re.I):
            continue
        src = line
        pct = _first_percent(src)
        if pct is None:
            m = re.search(r"\d\s*%", src)
            if m and (found is None or not re.search(r"\bresets?\b", src[:m.start()], re.I)):
                return None  # the window's own line has a % we cannot read: unknown, not another line's figure ("Weekly: 34% of limit" after "Weekly (Opus): 5% used")
            continue  # no %, or after a found figure a % that follows a reset word ("Weekly resets Monday, 34% of limit"): not a figure line
        if not 0 <= pct <= 100:
            return None  # out of range (105%): unknown, not a later line's figure
        if found is not None and abs(found - pct) > 0.05:  # tolerance: "12.3% used" / "87.7% left" agree despite float rounding
            return None  # two lines for this window disagree: unknown, not the first
        if found is None:
            found = pct  # the first figure is kept: an agreeing "left" line's 100 - x carries float noise
    return found


RESET_UNIT = r"(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|d|h|m|s)(?![a-z])"
RESET_MULT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _reset_seconds(text):
    """Relative reset text -> seconds, or None. Absolute times ("Monday 2 PM") and anything doubtful stay text.

    Rules: starts with "in" + a duration of number+unit parts (d/h/m/s, words ok) joined by space, comma or "and", summed ("in 1 day, 2 hours" 93600, "in 2h and 3m" 7380).
    None when: no part uses h/m/s (day-only text, e.g. "in 3 days": whole days drift up to a day between reads and would fake a window reset); a part has an unknown unit or
    bare number ("in 2h, 3 weeks"); the total is over 8 days (a week plus a day of slack); the rest starts with "ago"/"later"; the total is 0. A clock time or "(remark)" after the duration is ignored ("in 46m (11:40 PM)" 2760)."""
    m = re.fullmatch(r"in\s+(.*)", (text or "").strip(), re.I | re.S)
    if not m:
        return None
    rest, total, units = m.group(1), 0, set()
    dur = r"(\d+)\s*(" + RESET_UNIT + ")"
    while True:
        d = re.match(dur, rest, re.I)
        if not d:
            break
        total += int(d.group(1)) * RESET_MULT[d.group(2)[0].lower()]
        units.add(d.group(2)[0].lower())
        rest = rest[d.end():]
        nxt = rest[re.match(r"\s*(?:,|\band\b)?\s*", rest, re.I).end():]
        if re.match(dur, nxt, re.I):
            rest = nxt
        elif nxt[:1].isdigit() and not re.match(r"\d{1,2}:\d{2}|\d{1,2}\s*[ap]m\b", nxt, re.I):
            return None  # a further number with an unknown unit ("3 weeks") or none
    if not units or not units & set("hms") or total == 0 or total > 8 * 86400 or (rest and not re.match(r"[,\s(]", rest)) or re.match(r"(?:ago|later)\b", nxt, re.I):
        return None
    return total


PAST_RESET = r"\b(?:last|previous|prior|since)\s+(?:the\s+)?resets?\b|\bresets?\s+(?:since|was)\b|\bresets?\b[^\u00b7|;]{0,40}?\bago\b"  # "last reset Dec 5", "reset was Dec 5", "reset 2h ago": a past reset, not the next one


def _names_other(text, others):
    """Whether `text` (lower case) names another window ("5-hour", "5 hours", "weekly") or a period that is no window here ("daily", "monthly")."""
    return any(re.search(r"(?<![a-z0-9])" + re.escape(k) + r"s?(?![a-z])", text) for k in others) or bool(re.search(r"\b(?:daily|hourly|monthly|billing)\b", text))


FIGURE = r"\d\s*%|[$\u20ac\u00a3]\s*\d|\d\s*(?:/|of)\s*[$\u20ac\u00a3]?\d|(?<!\d)\d{1,9}(?:[.,]\d+)?\s*(?:[a-z]+\s+){0,2}(?:left|remaining|used|spent)\b|\b(?:left|remaining|used|spent|credits?|tokens?|messages?|requests?|prompts?|balance)\b[^:\d]{0,20}:\s*[$\u20ac\u00a3]?\d|(?<![\d,.])\d[\d,.]{0,15}\s*[kmb]?\s+(?:credits?|tokens?|messages?|requests?|prompts?)\b"  # a usage figure ("120 left", "Credits left: 120", "12 messages"), not "Plan: Max 5x" or "Updated 12:30 PM"


COUNT_WORD = r"\b(?:used|left|remaining|spent|available|credits?|tokens?|messages?|requests?|prompts?)\b"


def _not_a_time(got):
    """A reset text that is a counter ("1/3 used") or a cadence ("every 5 hours"). A count word or "every" counts only in the first part (before "(", "\u00b7", "|", ";", "," or ". "), so "in 2h (12 left)" stays a time; an empty first part is no time; a bare N/M or "N of M" first part with a count word anywhere is a counter."""
    head = re.split(r"[(\u00b7|;,]|\.\s", got, maxsplit=1)[0]
    if not head.strip():
        return True  # "resets (12 left)": nothing before the remark
    if re.fullmatch(r"\s*\d+\s*(?:/|of)\s*\d+\s*", head) and re.search(COUNT_WORD, got, re.I):
        return True  # "1/3 (used)": a ratio with a count word after it is a counter, not a date
    return bool(re.search(COUNT_WORD, head, re.I) or re.match(r"\s*every\b", head, re.I))


def _find_reset(lines, keys):
    """Text after 'reset' on a line naming `keys`, or on the unlabeled line right after one (only when no reset line comes before the first window, and every window line and every later figure line has its own reset, on it or as a "Resets <time>" line under it; a past reset is none). Two that differ (labelled, or unlabelled) are ambiguous: None. Else None."""
    others = [k for k in ALL_KEYS if k not in keys]
    found = []
    for line in lines:  # an explicitly labeled reset wins over an adjacent unlabeled one
        if _has_key(line, keys) and not _has_key(line, others) and re.search(r"\bresets?\b", line, re.I) and not re.search(SKIP_LINE, line, re.I):
            if re.search(PAST_RESET, line, re.I):
                continue  # "(last reset Dec 5)": a past reset, not the next one
            head = line[len(_label(line)):re.search(r"\bresets?\b", line, re.I).start()].lower()
            if _names_other(head, others) or re.search(r"\b(?:\d+|five|seven)\s*-?\s*(?:h|hrs?|hours?|d|days?)\b", head):
                found.append(None)  # "Weekly: 34% used · 5-hour resets in 46m": another window's reset on this line: unknown
                continue
            got = _clean_reset(line)
            if got is not None and _not_a_time(got):
                found.append(None)  # "Weekly resets: 1/3 used": a counter, not a time
                continue
            if got is not None and _names_other(re.sub(r"^in\s+(?:\d+(?:[.,]\d+)?\s*[a-z]+\s*)+", "", got, flags=re.I).lower(), others):
                got = None  # "resets in 2h (5-hour)": the remark names another window or period
                found.append(None)
            if got is not None and got not in found:  # a counter line ("Weekly reset credits: 2") is not a time: keep searching
                found.append(got)
    if found:
        return found[0] if len(found) == 1 else None  # (a None entry, another window's reset, keeps the result unknown)  # two labeled resets for the window that differ: unknown, not the first
    heads = [k for k, ln in enumerate(lines) if re.match(r"\s*resets?\b", ln, re.I)]
    wins = [k for k, ln in enumerate(lines) if _has_key(ln, ALL_KEYS) and not re.search(SKIP_LINE, ln, re.I)
            and (re.search(r"\d\s*%", ln) or (k + 1 < len(lines) and re.match(r"\s*[\d.,]+\s*%", lines[k + 1])))]  # window lines with a figure, as _find_percent reads them
    if heads and wins and heads[0] < wins[0]:
        return None  # a reset line before the first window line: resets may be printed above their windows, so an unlabelled one is never borrowed
    def _reset_line(ln):  # a "Resets <time>" line: not "Reset credits: 2", "Resets: never" or a past reset
        return bool(re.match(r"\s*resets?\b", ln, re.I)) and _time_reset(ln)
    def _time_reset(ln):  # a reset on this line that reads as a next reset time: not a counter, a cadence, "never" or a past reset
        if not re.search(r"\bresets?\b", ln, re.I) or re.search(PAST_RESET, ln, re.I):
            return False
        got = _clean_reset(ln)
        if got and _not_a_time(got):
            return False  # "Resets: 1/3 used": a counter, not a time
        return bool(got and re.match(r"(?:in|at|on|by)?\s*(?:(?:about|around|approx\.?|approximately|roughly|under|less than|nearly|almost)\s+)?(?:~?\d+(?:[.,]\d+)?\s*(?:d|h|m|s|days?|hours?|hrs?|mins?|minutes?|secs?|seconds?|weeks?|wks?)(?![a-z])|(?:an?|a few|a couple of)\s+(?:days?|hours?|minutes?|mins?|weeks?)\b|\d{1,2}(?::\d{2}|\s*[ap]\.?m\b)|\d{1,4}[/.-]\d|\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b|today|tomorrow|tonight|next\b|midnight|noon)", got.strip(), re.I))
    def _own_reset(k, fig=False):  # the window's figure line (its own, or the next one under a label-only header; `fig`: k itself), then a reset on it or right under it
        f = k if fig or re.search(r"\d\s*%", lines[k]) else k + 1
        own = _time_reset(lines[f])  # "(last reset 1h ago)", "(resets every 5 hours)" or "(resets: 1/3 used)" is no reset of its own
        return bool(own or (f + 1 < len(lines) and _reset_line(lines[f + 1])))
    covered = {k if re.search(r"\d\s*%", lines[k]) else k + 1 for k in wins}
    extra = [k for k in range(wins[0] + 1, len(lines)) if k not in covered and re.search(FIGURE, lines[k], re.I)
             and not _reset_line(lines[k])] if wins else []  # any figure after the first window ("Extra usage: $5 / $20 spent", "5-hour: 30 of 50 messages"): its reset may be the one above it
    below = [_own_reset(k) for k in wins] + [_own_reset(k, True) for k in extra]
    if any(below) and not all(below):
        return None  # "Weekly: 0% used\nResets in 4h\n5-hour: 12% used": one window with a reset under it and one without: it may be printed above the next window
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, others) or re.search(SKIP_LINE, line, re.I):
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if i and (_has_key(lines[i - 1], others) or re.search(r"\d\s*%", lines[i - 1])) and not _time_reset(lines[i - 1]):
            continue  # "5-hour: ..\nWeekly: ..\nResets in 2h": one reset under a block of window lines is not this window's
        if _reset_line(nxt) and not re.search(SKIP_LINE, nxt, re.I) and not _has_key(nxt, ALL_KEYS):  # the same test the layout check used
            got = _clean_reset(nxt)
            if got is not None and _names_other(re.sub(r"^in\s+(?:\d+(?:[.,]\d+)?\s*[a-z]+\s*)+", "", got, flags=re.I).lower(), others):
                got = None  # "Weekly: 34% used\nResets in 2h (5-hour)": another window's reset
                found.append(None)
            if got is not None and got not in found:
                found.append(got)
    return found[0] if len(found) == 1 else None  # two unlabelled resets under the window's lines that differ: unknown, not the first


def _clean_reset(line):
    # "Resets Nov 24 at 2:00 PM" -> "Nov 24 at 2:00 PM"
    # "Weekly limit resets ..." -> keep the tail after 'reset(s)'.
    if len(re.findall(r"\bresets?\b", line, re.I)) > 1:
        return None  # "2d until reset, resets Monday": two reset words, no single text
    m = re.search(r"\bresets?\b\s*(?:at\s*)?(.+)$", line, re.IGNORECASE)
    if m:
        src, cut = m.group(1)[:300], None  # a reset text is short; the cap bounds the scan below on a padded or hostile line
        for sep in re.finditer(r"[\u00b7|;,/(]|\s[-\u2013\u2014]\s|\s{2,}", src):  # "in 3h · Weekly: 34% used": stop before the next figure's segment
            if re.search(r"\d\s*%", re.split(r"[\u00b7|;,/(]|\s[-\u2013\u2014]\s|\s{2,}", src[sep.end():], maxsplit=1)[0]):
                cut = sep.start()
                break
        if cut is None and len(m.group(1)) > 300:
            return None  # a reset text longer than the cap with no cut: unknown, never a countdown cut short
        tail = src[:cut].strip(" .:-|")  # "in 3h · Weekly: 34% used": stop before the next figure's segment
        depth = 0
        for i, ch in enumerate(tail):  # "5-hour: 12% used (resets in 3h) (approx)": cut at the first unmatched ")", the close of the remark we cut into
            depth += (ch == "(") - (ch == ")")
            if depth < 0:
                tail = tail[:i].rstrip(" .:-")
                break
        c = re.match(r"([A-Za-z][A-Za-z ]*):\s*(.*)$", tail)
        # A counter, not a time: "Weekly reset credits: 2" (label says credit/count/left/remaining, or the value is a bare integer); "Resets Monday: 2 PM" is a time.
        if not tail:
            return None  # "Monday 2 PM until reset", a lone "Reset": nothing after the word, never the whole line
        if re.fullmatch(r"\d+", tail.strip()):
            return None  # "resets: 2": a bare count, no time
        return None if c and (re.search(r"credit|count|left|remaining", c.group(1), re.I) or re.fullmatch(r"\d+", c.group(2).strip())) else tail
    return None


def _find_tier(lines):
    # Only an explicit "Plan: X" / "Tier: X" label; a plan name elsewhere in the text is not trusted.
    for line in lines:
        m = re.match(r"(?:current\s+)?(?:plan|tier|subscription)\s*(?::|\s[-\u2013\u2014]\s)\s*(.+)$", line, re.IGNORECASE)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def _usage_result(raw, source):
    return {
        "provider": "muse_code",
        "source": source,
        "ok": True,
        "collected_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "tier": None,
        "five_hour_used_percent": None,
        "five_hour_resets_at": None,
        "five_hour_resets_at_ms": None,
        "five_hour_resets_in_s": None,
        "weekly_used_percent": None,
        "weekly_resets_at": None,
        "weekly_resets_at_ms": None,
        "weekly_resets_in_s": None,
        "raw": raw,
        "parse_notes": [],
    }


def parse_usage_text(raw):
    """Parse `muse usage` text. Returns a dict; unknown fields are None."""
    raw = ANSI.sub("", raw)
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    lines = [ln if len(ln) <= 500 else "\u2026" for ln in lines]  # no usage line is this long: an overlong one reads as a blank placeholder (keeps line adjacency), and bounds every pattern's cost
    # Join a split label and figure before parsing so both the direction
    # ("remaining") and the adjacent reset stay with the same allowance.
    joined = []
    for line in lines:
        if (joined and re.match(r"\d+(?:[.,]\d+)?\s*%", line)
                and _has_key(joined[-1], ALL_KEYS) and not _has_key(line, ALL_KEYS)
                and not re.search(r"\d\s*%|\bresets?\b", joined[-1], re.I)
                and not re.search(SKIP_LINE, line, re.I) and not re.search(SKIP_LINE, joined[-1], re.I)):
            joined[-1] += " " + line
        else:
            joined.append(line)
    lines = joined
    notes = []

    five = _find_percent(lines, FIVE_HOUR_KEYS)
    weekly = _find_percent(lines, WEEKLY_KEYS)

    if five is None and weekly is None and re.search(r"\d\s*%", raw):
        notes.append("Percentages found but none labeled 5-hour/weekly; left unknown.")

    five_reset = _find_reset(lines, FIVE_HOUR_KEYS)
    weekly_reset = _find_reset(lines, WEEKLY_KEYS)

    if five is None:
        notes.append("5-hour usage % not found in text.")
    if weekly is None:
        notes.append("Weekly usage % not found in text.")

    return {
        **_usage_result(raw, "muse usage"),
        "tier": _find_tier(lines),
        "five_hour_used_percent": five,
        "five_hour_resets_at": five_reset,
        "five_hour_resets_in_s": _reset_seconds(five_reset),
        "weekly_used_percent": weekly,
        "weekly_resets_at": weekly_reset,
        "weekly_resets_in_s": _reset_seconds(weekly_reset),
        "parse_notes": notes,
    }


EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _redact(text):
    """An account address the CLI printed must not travel into an error or a note."""
    return EMAIL.sub("<email>", text)


def _kill_tree(proc):
    """Kill `muse` and everything it started: on Windows `muse` is a .cmd shim, and killing cmd.exe alone leaves the real CLI running and holding the pipes.
    Bounded: taskkill 5 s + wait 2 s, plus one shared 2 s reader grace per invocation."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass  # not reaped: give up on it rather than block


def _run_muse(argv, *, timeout, text, **kwargs):
    """Drain both pipes with a shared deadline even when a launcher child holds them open."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    # Two daemon readers drain the pipes to EOF, so a grandchild that inherited a pipe copy and outlives `muse` cannot turn a finished run into a timeout:
    # on exit we wait only 2 s for EOF and keep whatever was read. communicate() would block until every holder of the pipe closed it.
    bufs = ([], [])

    def _drain(pipe, buf):
        try:
            for chunk in iter(lambda: pipe.read1(4096), b""):
                buf.append(chunk)
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=_drain, args=(p, b), daemon=True) for p, b in ((proc.stdout, bufs[0]), (proc.stderr, bufs[1]))]
    for t in readers:
        t.start()

    def _join_readers():  # ONE 2 s deadline for both threads, not 2 s each
        deadline = time.monotonic() + 2
        for t in readers:
            t.join(max(0.0, deadline - time.monotonic()))

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        _join_readers()
        raise
    _join_readers()
    out, err = (b"".join(b).decode("utf-8", "replace") for b in bufs)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _usage_json(stdout):
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        # The launcher can put a notice on its own line before or after the
        # allowance. Recover only one complete JSON object.
        decoder = json.JSONDecoder()
        data, end = None, 0
        for start in re.finditer(r"(?m)^[ \t]*(?:\ufeff[ \t]*)?\{", stdout):
            offset = start.end() - 1
            if offset < end:
                continue
            try:
                candidate, end = decoder.raw_decode(stdout, offset)
            except json.JSONDecodeError:
                continue
            if stdout[end:].partition("\n")[0].strip():
                continue
            if data is not None:
                return None
            data = candidate
        if data is None:
            raise
        return data


def parse_usage(raw):
    """Use the text parser for non-JSON output from a supported Muse version."""
    try:
        data = _usage_json(raw.removeprefix("\ufeff"))
    except json.JSONDecodeError:
        return parse_usage_text(raw)

    result = _usage_result(raw, "muse usage --json")
    schema = data.get("schemaVersion", 1) if isinstance(data, dict) else None
    data = data if type(schema) is int and schema == 1 else {}
    allowance = data.get("allowance")
    if not isinstance(allowance, dict):
        details = []
        for field, limit in (("reason", 60), ("hint", 150)):
            detail = data.get(field)
            if isinstance(detail, str) and (detail := " ".join(detail.split())):
                details.append(_redact(detail)[:limit])
        if allowance is None and data.get("reason") == "server_sent_no_usage":
            # Idle: no window is open, so there is no usage yet. Not a failure and not 0%.
            result["allowance_reason"] = "server_sent_no_usage"
            result["parse_notes"].append("Muse reports no usage yet (idle).")
        elif details or ("allowance" in data and allowance is None):
            result.update(ok=False, error=" ".join(["Muse usage unavailable.", *details]))
        else:
            result["parse_notes"].append("Muse did not report a recognised allowance.")
        return result

    tier = allowance.get("tier")
    if isinstance(tier, str):
        result["tier"] = tier.strip() or None
    for key, prefix, label in (("window", "five_hour", "5-hour"), ("weekly", "weekly", "Weekly")):
        period = allowance.get(key)
        period = period if isinstance(period, dict) else {}
        used = period.get("usedPercent")
        if type(used) in (int, float) and 0 <= used <= 100:
            result[prefix + "_used_percent"] = used
        else:
            result["parse_notes"].append(label + " usage % not reported by Muse.")
        reset = period.get("resetsAtMs")
        if type(reset) is int and 1000 <= reset <= MAX_RESET_MS:
            result[prefix + "_resets_at_ms"] = reset
    return result


def _version_cache_key(exe):
    """Notice launcher switches and executable replacements between polls."""
    try:
        path = Path(exe).resolve()
        stat = path.stat()
        try:
            with path.with_name(".muse-version").open("rb") as marker:
                version = marker.read(128)
        except FileNotFoundError:
            if path.suffix.lower() in (".bat", ".cmd", ".ps1"):
                return None  # a script shim can change its target independently
            version = None
    except (OSError, RuntimeError):
        return None
    return path, stat.st_ino, stat.st_size, stat.st_mtime_ns, version


def _muse_version(exe, run, env, timeout):
    global _version_cache
    key = _version_cache_key(exe)
    now = time.monotonic()
    cached = _version_cache
    if key is not None and cached and cached[0] == key and now < cached[1]:
        return cached[2]

    proc = run([exe, "--version"], timeout=min(VERSION_TIMEOUT, timeout), text=True, env=env, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        return None
    # A launcher notice can accompany the version line on stdout. Ambiguity
    # still blocks the usage command.
    versions = {
        tuple(int(part) for part in match.groups())
        for line in proc.stdout.splitlines()
        if (match := VERSION_LINE.fullmatch(line.strip()))
    }
    if len(versions) != 1:
        return None
    version = versions.pop()
    if key is not None:
        _version_cache = (key, now + VERSION_TTL, version)
    return version


def collect_usage(exe, timeout=60, *, run=_run_muse):
    """Return the exit status and dashboard reading for one guarded Muse poll."""
    env = dict(os.environ, MUSE_NO_AUTO_UPDATE="1", MUSE_LOGIN="0", MUSE_LAUNCHER_INSTALL="0",
               MUSE_INTERNAL_UPDATE="0")
    source = "muse usage --json"
    raw = ""
    code = 2
    command = "muse --version"
    try:
        if not exe:
            error = "`muse` was not found on PATH. Install / log in to Muse Code first, then retry."
        elif (version := _muse_version(exe, run, env, timeout)) is None:
            error = "Could not verify the Muse Code version."
        elif version < MIN_USAGE_VERSION:
            error = "Update Muse to see its usage (requires Muse Code 1.4.13 or later)."
        else:
            command = source
            proc = run([exe, "usage", "--json"], timeout=timeout, text=True, env=env, stdin=subprocess.DEVNULL)
            if proc.returncode == 0:
                reading = parse_usage((proc.stdout if ANSI.sub("", proc.stdout).strip() else proc.stderr).strip())
                return (0 if reading["ok"] else 2), reading
            code = proc.returncode
            raw = "\n".join(out.strip() for out in (proc.stdout, proc.stderr) if out and out.strip())
            first = _redact(next((ln.strip() for text in (proc.stderr, proc.stdout)
                                  for ln in ANSI.sub("", text or "").splitlines() if ln.strip()), ""))[:120]
            error = "`%s` exited with code %d%s" % (command, code, ": " + first if first else ".")
    except subprocess.TimeoutExpired:
        error = "`%s` timed out." % command
    except OSError as exc:
        error = "`%s` failed (%s)" % (command, type(exc).__name__)
    return code, {**_usage_result(raw, source), "ok": False, "error": error}


def self_test():
    """Check structured output and illustrative text samples."""
    samples = [
        (
            "Plan: Power Usage\n5-hour usage: 12% used\nResets at 11:00 PM\nWeekly usage: 34% used\nWeekly limit resets Nov 24 at 2:00 PM\n",
            12.0, 34.0, "Power Usage",
        ),
        (
            "Weekly: 61% used, resets Monday\n5 hour: 8% used\n",
            8.0, 61.0, None,
        ),
        (
            "Usage\n5-hour allowance 45%\nWeekly allowance 70%\n",
            None, None, None,  # no direction word and no "usage" on the line: could be used or left
        ),
        # Unknown stays unknown: none of these may be guessed.
        ("CPU 10%\ndisk 20%\n", None, None, None),
        ("powered by the engine\n", None, None, None),
        ("Current session\nWeekly allowance 70%\n", None, None, None),
        # Two lines naming one window: differing readable figures are ambiguous (None); equal ones agree.
        ("Current week (Opus): 5% used\nCurrent week (all models): 34% used\n", None, None, None),
        ("Last week: 90% used\nThis week: 34% used\n", None, None, None),
        ("Weekly per-model limit: 90% used\nWeekly usage: 10% used\n", None, None, None),
        ("Weekly: 20% used\nWeekly: 20% used\n", None, 20.0, None),
        ("Weekly: 34% used\nWeekly resets Monday, 34% of limit\n", None, 34.0, None),  # a later unreadable % does not void a found figure
        ("Weekly: 12.3% used\nWeekly: 87.7% left\n", None, 12.3, None),  # used/left agree despite float rounding
        ("Weekly usage: 12 of 100%\n", None, None, None),  # a total after "of" is not the figure
        ("Weekly: used 12 of your 100% allowance\n", None, None, None),
        ("Weekly limit 100%: 34% used\n", None, None, None),  # two figures, none bound to the first
        ("Weekly usage alert at 80%\nWeekly: 34% used\n", None, 34.0, None),  # an alert line is skipped
        ("Weekly usage: 1,200 of 5,000 tokens (24%)\n", None, 24.0, None),  # a ratio before the figure: the % is not the "of" total
        ("Weekly (7 of 7 days): 34% used\n", None, 34.0, None),
        ("Weekly: 90% used (warning)\n", None, 90.0, None),  # a warning remark does not hide the figure
        ("5-hour usage: 12% (remaining: 4h 12m)\n", None, None, None),  # "remaining" about time: unknown, not flipped
        ("5-hour usage: 12% · time remaining 4h\n", None, None, None),
        ("Weekly usage: 34% — days left: 2\n", None, None, None),
        ("Weekly usage (2 days left): 34%\n", None, None, None),
        ("Weekly: 66% left\n", None, 34.0, None),  # a bound "left" still flips
        ("7d remaining: 66%\n", None, 34.0, None),  # the "7d" label is not a duration
        ("Usage (last 7 days) remaining: 66%\n", None, None, None),  # a spelled-out window name beside the word: unknown, never 66 used
        ("Usage (last 5 hours) remaining: 88%\n", None, None, None),
        ("5h left: 88%\n", 12.0, None, None),
        ("Weekly usage: 34% · remaining time: 4d\n", None, None, None),  # an unbound word about time or a count: unknown
        ("Weekly usage: 34% · requests left: 120\n", None, None, None),
        ("5-hour usage: 12% · prompts remaining: 44\n", None, None, None),
        ("Weekly usage: 34% · remaining: Mon 2 PM\n", None, None, None),
        ("Weekly: requests left 120 · usage 34%\n", None, None, None),
        ("Weekly (7d left): 34%\n", None, None, None),
        ("Weekly usage: 34% — a day left\n", None, None, None),  # an unbound word on a usage line or after the figure: unknown
        ("Weekly usage: 34% · remaining: next week\n", None, None, None),
        ("Weekly usage: 34% (remaining in 7d)\n", None, None, None),
        ("5h left, usage 12%\n", None, None, None),
        ("Weekly: 66% · one day left\n", None, None, None),
        ("Weekly: 66% of limit remaining\n", None, 34.0, None),
        ("5-hour usage remaining: 88%\n", 12.0, None, None),  # "usage remaining" in the label is the allowance
        ("Weekly: a day left · 66%\n", None, None, None),  # a time word before the word: unknown
        ("Monday left 66%\n", None, None, None),
        ("Weekly: nothing left: 34%\n", None, None, None),  # a negated word: unknown
        ("Weekly  Used: 34%  Remaining: 66%  Resets Monday\n", None, None, None),  # a word that labels the next column is not bound
        ("5-hour   Remaining 88%   Used 12%\n", None, None, None),
        ("Weekly: 34% used 12 of 35 messages\n", None, 34.0, None),  # a count after the word does not unbind it
        ("Weekly: no usage left: 34%\n", None, None, None),
        ("Weekly usage 34% remaining 4h\n", None, None, None),
        ("Weekly usage: 34% free 4 hours\n", None, None, None),
        ("Weekly usage: 66% of limit available\n", None, None, None),  # the left family away from the %: unknown
        ("Weekly usage available: 66%\n", None, None, None),
        ("Weekly usage: 66% (unused)\n", None, None, None),
        ("Weekly usage: 34% free tier\n", None, None, None),
        ("Weekly usage: 66% avail\n", None, 34.0, None),  # "avail" is "available"  # "free" naming a tier is not the direction  # an unbound word after the %: unknown, never the "usage" default  # a word followed by a duration is about time
        ("Weekly: 34%\tRemaining\t66%\n", None, None, None),
        ("Weekly usage: 34%  free: 66%\n", None, None, None),
        ("Weekly: Opus 5% used, all models 34% used\n", None, None, None),  # bound figures that disagree: unknown
        ("Weekly: not remaining: 34%\n", None, None, None),
        ("Weekly usage: 34% · remaining: Monday\n", None, None, None),
        ("Weekly: 66% (1,700 of 5,000 tokens used)\n", None, None, None),  # a later "used" about a count: unknown
        ("5-hour: 88% · 4 prompts used\n", None, None, None),
        ("Weekly used: 34%\n", None, 34.0, None),
        ("Weekly: 34% of limit used\n", None, 34.0, None),
        ("5-hour remaining: 88% (resets in 4h 12m)\n", 12.0, None, None),  # text after a reset word does not count
        ("5-hour usage: 12% (remaining: 5h)\n", None, None, None),  # "5h" after the word is time, not the label
        ("Weekly usage: 34% (remaining: 7d)\n", None, None, None),
        ("5-hour usage: 12% (remaining: 4h12m)\n", None, None, None),  # a compact duration is one duration
        ("Weekly usage warning at 80%\nWeekly: 34% used\n", None, 34.0, None),  # a warning threshold line is skipped
        ("Weekly usage: 12 of 50 messages (limit 100%)\n", None, None, None),
        ("Current week (Opus): 5% used\nCurrent week (all models): 34%\n", None, None, None),  # a later unreadable figure line still voids the window
        ("Weekly (Opus): 5% used\nWeekly: 34% of limit\n", None, None, None),
    ]
    ok = True
    for raw, want_five, want_weekly, want_tier in samples:
        got = parse_usage_text(raw)
        good = (
            got["five_hour_used_percent"] == want_five
            and got["weekly_used_percent"] == want_weekly
            and got["tier"] == want_tier
        )
        print(("PASS" if good else "FAIL"), repr(raw[:40]), "->", got["five_hour_used_percent"], got["weekly_used_percent"], got["tier"])
        ok = ok and good
    r = parse_usage_text("Account resets tomorrow\nWeekly 5% used, resets Monday\n")
    good = r["five_hour_resets_at"] is None and r["weekly_resets_at"] == "Monday"
    print(("PASS" if good else "FAIL"), "unrelated reset line not copied to 5-hour ->", r["five_hour_resets_at"], r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("5-hour usage: 12% used\nResets at 11:00 PM\n")
    good = r["five_hour_resets_at"] == "11:00 PM" and r["weekly_resets_at"] is None
    print(("PASS" if good else "FAIL"), "reset on the line after the label ->", r["five_hour_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly usage: 34% used across all sessions\nWeekly limit resets Monday\nAlert threshold: 90%\n")
    good = r["weekly_used_percent"] == 34.0 and r["five_hour_used_percent"] is None
    print(("PASS" if good else "FAIL"), "'sessions' after the label is not a 5-hour label; a later % is not weekly ->", r["weekly_used_percent"])
    ok = ok and good
    r = parse_usage_text("Weekly usage: 34%\nAccount resets tomorrow\nWeekly limit resets Monday\n")
    good = r["weekly_resets_at"] == "Monday"
    print(("PASS" if good else "FAIL"), "labeled weekly reset beats an adjacent unlabeled one ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly: 34% used · 5-hour resets in 46m\n")
    good = r["weekly_resets_at"] is None and r["weekly_used_percent"] == 34.0
    print(("PASS" if good else "FAIL"), "another window's reset on the weekly line is not the weekly reset ->", r["weekly_resets_at"])
    ok = ok and good
    for t in ("Weekly: 34% used\nResets in 2h (5-hour)\n", "Weekly: 34% used · resets in 5h 12m (5-hour window)\n", "Weekly: 34% used, daily limit resets in 5h\n"):
        r = parse_usage_text(t)
        good = r["weekly_resets_at"] is None and r["weekly_used_percent"] == 34.0
        print(("PASS" if good else "FAIL"), "a reset that names another window or period is not this window's ->", repr(t), r["weekly_resets_at"])
        ok = ok and good
    r = parse_usage_text("Weekly: 34% used, resets in 5h\n")
    good = r["weekly_resets_at"] == "in 5h"
    print(("PASS" if good else "FAIL"), "a plain countdown is not a window name ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("5-hour: 12% used, resets in 2h  30m\n")
    good = r["five_hour_resets_in_s"] == 9000 and r["five_hour_resets_at"] == "in 2h  30m"
    print(("PASS" if good else "FAIL"), "a wide gap inside a countdown is kept ->", r["five_hour_resets_at"], r["five_hour_resets_in_s"])
    ok = ok and good
    t0 = time.time()
    parse_usage_text("Weekly: reset" + "1" * 100000 + "\n")
    parse_usage_text("Weekly: 34% used, resets in 2h" + " - 1" * 30000 + "\n")
    parse_usage_text("Weekly: 34% used, resets in 2h" + " " * 3000 + "x\n")
    good = time.time() - t0 < 1
    print(("PASS" if good else "FAIL"), "a padded reset line parses in linear time ->", round(time.time() - t0, 3))
    ok = ok and good
    r = parse_usage_text("Resets in 3d 4h\nWeekly usage: 34% used\nResets in 4h 12m\n5-hour usage: 12% used\n")
    good = r["weekly_resets_at"] is None
    print(("PASS" if good else "FAIL"), "a reset printed above the next window is not this window's ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly: 34% used (reset since Dec 5)\n")
    good = r["weekly_resets_at"] is None
    print(("PASS" if good else "FAIL"), "'reset since' is a past reset ->", r["weekly_resets_at"])
    ok = ok and good
    for t in ("Resets in 3d 4h\nWeekly limit: 34% used\nResets in 4h 12m\nSession limit: 12% used\n", "Resets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\nReset times are local\n"):
        r = parse_usage_text(t)
        good = r["weekly_resets_at"] is None
        print(("PASS" if good else "FAIL"), "a reset above another figure line (an unknown label, or a footer after it) is not weekly's ->", r["weekly_resets_at"])
        ok = ok and good
    r = parse_usage_text("Overall: 30% used (resets every month)\nWeekly: 34% used\nResets in 4h\n5-hour: 12% used\nResets in 2h\n")
    good = r["weekly_resets_at"] is None and r["five_hour_resets_at"] == "in 2h"
    print(("PASS" if good else "FAIL"), "a cadence on the figure line above is no reset of its own: the reset under the block is not weekly's ->", r["weekly_resets_at"], r["five_hour_resets_at"])
    ok = ok and good
    for t, want in (("5-hour: 12% used \u00b7 resets in 2h (12 left)\n", "in 2h (12 left)"), ("5-hour resets: 1/3 used\n5-hour: 12% used\n", None), ("5-hour: 12% used \u00b7 resets: 1/3 (used)\n", None), ("5-hour: 12% used \u00b7 resets (12 left)\n", None), ("5-hour: 12% used \u00b7 resets; 12 left\n", None), ("5-hour: 12% used \u00b7 resets: 2\n", None), ("5-hour: 12% used \u00b7 resets: 1 of 3 (used)\n", None), ("5-hour: 12% used \u00b7 resets every 5 hours\n", None)):
        got = parse_usage_text(t)["five_hour_resets_at"]
        good = got == want
        print(("PASS" if good else "FAIL"), "a counter or a cadence is no reset time; a counter remark after a time keeps the time ->", repr(t), got)
        ok = ok and good
    for t in ("Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\n", "5-hour: 0% used\nResets in 2h\nWeekly: 97% used\n", "Rate limits (5h / 7d)\nResets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\n",
              "Extra usage: 5% used\nResets in 46m\n5-hour: 12% used\nResets in 5d\nWeekly: 20% used\n", "Overall: 30% used\nResets in 46m\n5-hour: 12% used\nResets in 5d\nWeekly: 20% used\n",
              "Resets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\nResets Jan 1\nExtra usage: 5% used\n", "Resets in 3d 4h\nWeekly: 34% used\nResets Jan 1\nExtra usage: 5% used\n", "Weekly: 34% used (last reset Dec 5)\n5-hour: 12% used\nResets in 2h\n",
              "5-hour: 0% used\nResets in 2d 3h\nWeekly: 34% used\nResets in 5h\nExtra usage: 5% used\n", "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nResets in 2d 3h\nOpus: 30% used\n",
              "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nResets Jan 1\nExtra usage: 5% used\n",
              "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nResets in 2d 3h\nExtra usage: $5.00 / $20.00 spent\n", "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nResets in 2d 3h\nCredits: 120 left\n",
              "Weekly: 0% used\nResets in 2h\n5-hour: 30 of 50 messages\n", "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used (last reset 1h ago)\n",
              "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nResets in 2d 3h\nExtra usage: 5% used\nResets 2 days ago\n", "Weekly: 0% used\nResets in 4h 12m\n5-hour: 12% used\nReset credits: 2 available\n",
              "Weekly: 30% used\nResets around 9 PM\n5-hour: 12% used\n", "5-hour: 0% used\nResets in 6d 2h\nWeekly: 30% used\nResets in 3d 4h\nCredits left: 120\n",
              "5-hour: 0% used\nResets in 6d 2h\nWeekly: 30% used\nResets in 3d 4h\nTokens used: 12,345\n",
              "5-hour: 0% used\nResets in 3h\nWeekly: 30% used\nResets in 3d 4h\nOpus: 1.2M tokens\n", "5-hour: 0% used\nResets in 3h\nWeekly: 30% used\nResets in 3d 4h\nCredit balance: 120\n", "5-hour: 12% used\nResets in 2h\nWeekly: 30% used\nResets: 1/3 used\n", "5-hour: 12% used\nResets every 5 hours\nWeekly: 30% used\nResets in 2d\n", "Weekly: 30% used\nResets in 4h\n5-hour: 12% used\nResets every 5 hours\n",
              "Weekly: 30% used\nResets in 4h\n5-hour: 12% used (resets every 5 hours)\n", "Weekly: 30% used\nResets in 4h\n5-hour: 12% used (resets: 1/3 used)\n"):
        r = parse_usage_text(t)
        good = r["weekly_resets_at"] is None and r["five_hour_resets_at"] is None
        print(("PASS" if good else "FAIL"), "resets printed above their windows (a reset before any window), or a shared reset under a block, are never borrowed ->", repr(t))
        ok = ok and good
    for t, five in (("5-hour: 12% used\nResets in 46m\nWeekly: 20% used\nResets in 5 hours\nMonthly: 3% used\nResets in 20d\n", "in 46m"), ("5-hour: 12% used\nResets in 46m\nWeekly: 20% used\nResets in 5d\nPlan: Max 5x\nUpdated 12:30 PM\n", "in 46m"), ("5-hour: 12% used\nResets in 46m\nWeekly: 20% used\nResets Fri 5:00 PM\n", "in 46m"), ("5-hour: 12% used\nResets in 46m\nWeekly: 20% used\nResets today at 9pm\n", "in 46m"),
                    ("5-hour: 12% used\nResets in 1h30m\nWeekly: 30% used\nResets in 6d 2h\n", "in 1h30m"), ("5-hour: 12% used\nResets in 45 secs\nWeekly: 30% used\nResets around 9 PM\n", "in 45 secs"), ("5-hour: 12% used\nResets in 2h\nWeekly: 30% used\nResets 11/25\n", "in 2h"),
                    ("5-hour: 12% used\nResets in about 3 hours\nWeekly: 30% used\nResets Monday\n", "in about 3 hours")):
        r = parse_usage_text(t)
        good = r["five_hour_resets_at"] == five
        print(("PASS" if good else "FAIL"), "resets printed under their windows keep the 5-hour reset ->", repr(t), r["five_hour_resets_at"])
        ok = ok and good
    for t in ("Resets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\nResets every Monday at 00:00 UTC\n", "Resets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\nResets in 2d\nMonthly: 3% used\n",
              "Weekly: 34% used\nReset was Dec 5\nResets in 4h\n", "Weekly: 34% used, reset 2h ago\n", "Resets in 3d 4h\nWeekly: 34% used\nResets in 4h 12m\n5-hour: 12% used\nResets shown in 24h time\n"):
        r = parse_usage_text(t)
        good = r["weekly_resets_at"] is None
        print(("PASS" if good else "FAIL"), "a past reset, or a footer that is no time, gives no weekly reset ->", repr(t), r["weekly_resets_at"])
        ok = ok and good
    r = parse_usage_text("Weekly usage: 34% used (last reset Dec 5)\n")
    good = r["weekly_resets_at"] is None and r["weekly_used_percent"] == 34.0
    print(("PASS" if good else "FAIL"), "a past reset is not the next one ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("5-hour: 12% used · resets in 3h, Weekly: 34% used\n")
    good = r["five_hour_resets_at"] == "in 3h"
    print(("PASS" if good else "FAIL"), "a reset tail stops at a comma before the next figure ->", r["five_hour_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly: 34% used · 5 hours resets in 46m\n5-hour: 12% used · resets in 3h · Weekly: 34% used\n")
    good = r["weekly_resets_at"] is None and r["five_hour_resets_at"] == "in 3h"
    print(("PASS" if good else "FAIL"), "a plural window name before the reset; a reset tail stops at the next figure ->", r["weekly_resets_at"], r["five_hour_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly: 34% used, 2d until reset, resets Monday\n")
    good = r["weekly_resets_at"] is None
    print(("PASS" if good else "FAIL"), "two reset words on a line give no reset text ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("Weekly: 34% used, Monday 2 PM until reset\n")
    good = r["weekly_resets_at"] is None and r["weekly_used_percent"] == 34.0
    print(("PASS" if good else "FAIL"), "nothing after the reset word is no reset text, never the whole line ->", r["weekly_resets_at"])
    ok = ok and good
    for raw_, want in (
        ("Tier: Pro\nWindow: 40% used, resets in 46m\nWeekly: 20% used, resets in 1d 23h\n", (40.0, 20.0, 2760, 169200)),  # an assumed shape (not captured from a real `muse usage`)
        ("5-hour limit: 88% remaining\nWeekly limit: 66% left\n", (12.0, 34.0, None, None)),
        ("Weekly usage: 34% used\nResets in 15h 3m\nOverage budget: 80% used\n", (None, 34.0, None, None)),  # a figure line after the window with no reset of its own: the reset may be printed above it, so unknown
        ("Weekly usage: 34% used\nResets in 15h 3m\nOverage budget: 80% used\nResets in 2d\n", (None, 34.0, None, 54180)),  # every figure line has a reset under it: the one under the weekly line is the weekly one
        ("Session ID: abc123\nContext window: 45% used\n", (None, None, None, None)),
        ("Usage this week: 3 sessions\nCache hit rate: 91%\n", (None, None, None, None)),
        ("5-hour plan discount: 50% off\n", (None, None, None, None)),
        ("5-hour usage: 250% used\n", (None, None, None, None)),
        ("Weekly: 20% used, 80% remaining\n", (None, 20.0, None, None)),
        ("Weekly budget: 5% used, resets in 2h\nWeekly: 20% used\n", (None, 20.0, None, None)),
        ("5-hour remaining: 88%\nWeekly remaining: 66%\n", (12.0, 34.0, None, None)),  # the direction word before the %
        ("Window: 88% of limit remaining\n", (12.0, None, None, None)),
        ("Weekly: 20% used\nOverage budget resets in 2h\n", (None, 20.0, None, None)),  # an adjacent reset about something else
        ("Weekly: 20% used\nAccount resets in 2d\n", (None, 20.0, None, None)),
        ("Last 5 hours: 12% used\nLast 7 days: 30% used\n", (12.0, 30.0, None, None)),  # plural labels
        ("5-hour: 12% used\nResets in 46m\nWeekly: 20% used\nResets in 5 hours\n", (12.0, 20.0, 2760, 18000)),  # a duration on a reset line is not a label (and "5 hours" is now a readable duration)
        ("Weekly: 20% used\nResets in 5h 12m\n", (None, 20.0, None, 18720)),
        ("5h: 12% used, resets in 4h 12m\n7d: 30% used, resets in 2d 3h\n", (12.0, 30.0, 15120, 183600)),  # "7d" names the weekly window like "5h" the 5-hour one
        ("5-hour: 12% used, resets in 7d\n", (12.0, None, None, None)),  # a duration after "resets" is not a label: "7d" there names no window (day-only, so no seconds either)
        ("17d: 30% used\n", (None, None, None, None)),  # word-bounded: "7d" inside "17d" is not the weekly key
        ("Weekly: 34% (3 days left)\n", (None, None, None, None)),  # "left" about time: unknown, not 66
        ("5-hour: 12% - 4h 12m remaining\n", (None, None, None, None)),
        ("5-hour: 88% unused\n", (12.0, None, None, None)),  # "unused" is never "used"
        ("5-hour: 88% of your limit remains\n", (12.0, None, None, None)),
        ("Weekly: 66% available\n", (None, 34.0, None, None)),
        ("5-hour: 88%\n", (None, None, None, None)),  # no direction word, no "usage": unknown
        ("Weekly usage: 34%\n", (None, 34.0, None, None)),
        ("5-hour usage\n12% used\n", (12.0, None, None, None)),  # a label-only header borrows the next line when it starts with the figure
        ("5-hour quota\n88% remaining\n", (12.0, None, None, None)),
        ("Last 5 hours\n12% used\n", (12.0, None, None, None)),
        ("Current session\nContext window: 45% used\n", (None, None, None, None)),
        ("Current session\nAlert threshold: 90% used\n", (None, None, None, None)),
        ("Weekly\nOverage budget: 80% used\n", (None, None, None, None)),
        ("\x1b[1m5-hour\x1b[0m: 12% used\n", (12.0, None, None, None)),  # ANSI codes are stripped first
        ("Weekly usage: 34% of the free tier\n", (None, 34.0, None, None)),  # free/available/unused elsewhere on the line are adjectives, not a direction
        ("5-hour usage: 40% (limit available soon)\n", (40.0, None, None, None)),
        ("Weekly usage: 34% - free tier\n", (None, 34.0, None, None)),
        ("Weekly: 66% not used\n", (None, 34.0, None, None)),
        ("Weekly: 66% not yet used\n", (None, 34.0, None, None)),
        ("Weekly usage: 34%, not used: 66%\n", (None, None, None, None)),  # "not used" in the line is ambiguous: never 66 used
        ("Weekly usage: 12,5%\n", (None, 12.5, None, None)),  # a comma decimal
        ("Weekly usage: 12.5% used\n", (None, 12.5, None, None)),
        ("Weekly: 88%\nWeekly extra usage: 5% used\n", (None, None, None, None)),  # the window's own line is unreadable: unknown, not a later line's figure
        ("Weekly usage: 105% used\nWeekly extra usage: 5% used\n", (None, None, None, None)),  # out of range on the window's own line: unknown, not a later line
        ("5-hour: 102% used, resets in 46m\nSession: 3% used\n", (None, None, 2760, None)),
        ("Weekly: -5% remaining\n", (None, None, None, None)),  # a signed figure is unreadable, never 5
        ("Weekly: +5% used\n", (None, None, None, None)),
        ("Window: 40% used, resets in 46m (11:40 PM)\n", (40.0, None, 2760, None)),
        ("Weekly: 20% used, resets in 2 days\n", (None, 20.0, None, None)),  # day-only text is never seconds: whole days drift up to a day between reads
        ("Weekly: 20% used, resets in 1 day, 2 hours\n", (None, 20.0, None, 93600)),
        ("Weekly: 20% used, resets in 2h, 3 weeks\n", (None, 20.0, None, None)),
        ("Weekly: 20% used, resets in 1 hour 5 minutes\n", (None, 20.0, None, 3900)),
        ("Weekly: 20% used, resets in 1d 3 weeks\n", (None, 20.0, None, None)),
        ("Weekly extra usage: 5% used\nWeekly: 20% used\n", (None, 20.0, None, None)),  # an extra/overage/bonus/credit line is about something else
        ("Weekly overage: 80% used\nWeekly: 20% used\n", (None, 20.0, None, None)),
        ("Weekly bonus credits: 90% used\nWeekly: 20% used\n", (None, 20.0, None, None)),
        ("5-hour: 12% used (resets in 3h)\n", (12.0, None, 10800, None)),  # the remark's closing ")" is not part of the reset text
        ("Weekly: 20% used, resets in 99999h\n", (None, 20.0, None, None)),  # over the 8-day cap (a week plus a day of slack)
        ("Weekly: 20% used, resets in 6d 23h\n", (None, 20.0, None, 604800 - 3600)),
        ("5-hour: 12% used (resets in 3h) (approx)\n", (12.0, None, 10800, None)),  # text is cut at the first unmatched ")"
        ("Weekly: 30% used, credit 2 left\n", (None, None, None, None)),  # a line naming extra/overage/bonus/credit anywhere is skipped: unknown, the safe side
        ("Weekly: 30% used (bonus applied)\n", (None, None, None, None)),
        ("Weekly: 5% extra usage\nWeekly usage: 40%\n", (None, 40.0, None, None)),
        ("Weekly: 5% of extra credits used\nWeekly: 40% used\n", (None, 40.0, None, None)),
        ("Weekly: 10% bonus used\nWeekly: 40% used\n", (None, 40.0, None, None)),
        ("Weekly usage\n30% of extra credits used\n", (None, None, None, None)),
        ("Weekly: 20% used, extra usage resets in 3h\n", (None, None, None, None)),  # the whole line is skipped: no figure and no reset
    ):
        r = parse_usage_text(raw_)
        got = (r["five_hour_used_percent"], r["weekly_used_percent"], r["five_hour_resets_in_s"], r["weekly_resets_in_s"])
        print(("PASS" if got == want else "FAIL"), repr(raw_[:30]), "->", got)
        ok = ok and got == want
    for raw_, want in (
        ("Window: 40% used, resetting in 46m\n", (None, None)),  # "resetting" is not "reset"
        ("Weekly: 20% used (preset limit)\n", (None, None)),
        ("Weekly reset credits: 2\nWeekly: 20% used\n", (None, None)),  # a labelled counter is not a reset time
        ("Weekly reset credits: 2\nWeekly: 20% used\nWeekly resets Monday 2 PM\n", (None, "Monday 2 PM")),  # ... and the search goes on to the real reset line
        ("Weekly limit resets in 5h\nWeekly: 20% used, resets in 2d 3h\n", (None, None)),  # two labelled resets for one window disagree: unknown
        ("5-hour: 12% used\nWeekly: 34% used\nResets in 2h 3m\n", (None, None)),  # one reset under a block of window lines belongs to neither
        ("5-hour: 12% used, resets in 2h\nWeekly: 34% used\nResets in 3d 2h\n", ("in 2h", "in 3d 2h")),  # ... unless the window above carries its own reset
        ("Session limit: 12% used\nWeekly limit: 34% used\nResets in 2h 13m\n", (None, None)),  # the line above has a figure, even if its label is not a known window
        ("Weekly: 20% used, resets Monday 2 PM\nWeekly resets Monday 2 PM\n", (None, "Monday 2 PM")),  # ... equal ones agree
        ("Weekly (Opus): 34% used\nResets in 2h\nWeekly: 34% used\nResets in 3d 2h\n", (None, None)),  # two unlabelled resets that differ: unknown
        ("Weekly: 20% used, resets Monday: 2 PM\n", (None, "Monday: 2 PM")),
        ("Weekly: 20% used, resets Mon: 14:00\n", (None, "Mon: 14:00")),
        ("Weekly: 20% used, resets left: 2\n", (None, None)),
        ("Weekly: 20% used, resets today: 2\n", (None, None)),
        ("Window: 40% used, resets in 46m\n", ("in 46m", None)),
        ("Weekly: 20% used, resets Nov 24 at 2:00 PM\n", (None, "Nov 24 at 2:00 PM")),
        ("5-hour: 12% used (resets in 3h)\n", ("in 3h", None)),
        ("5-hour: 12% used (resets in 3h) (approx)\n", ("in 3h", None)),
        ("Weekly: 20% used (resets Monday 2 PM) (approx)\n", (None, "Monday 2 PM")),
        ("Weekly: 20% used (resets Monday (2 PM))\n", (None, "Monday (2 PM)")),  # a matched pair is kept
        ("Weekly: 20% used, extra usage resets in 3h\n", (None, None)),  # a skipped line gives no reset text either
    ):
        r = parse_usage_text(raw_)
        got = (r["five_hour_resets_at"], r["weekly_resets_at"])
        print(("PASS" if got == want else "FAIL"), repr(raw_[:30]), "-> reset text", got)
        ok = ok and got == want
    for text, want in (("in 46m (11:40 PM)", 2760), ("in 2 days", None), ("in 6d", None), ("In 2 days (Monday)", None), ("in 1 day, 2 hours", 93600), ("in 2h and 3m", 7380), ("in 2h, 3 weeks", None), ("in 2h ago", None), ("in 2h and ago", None), ("in 3m later", None), ("in 46m 11:40 PM", 2760), ("in 2h 30", None), ("in 2hx", None), ("in 1 hour 5 minutes", 3900), ("in 1d 23h", 169200), ("in 99999h", None), ("in 6d 23h", 601200), ("in 8d 1h", None), ("in 1h30m", 5400), ("in 46m, 11:40 PM", 2760), ("in 2 weeks", None), ("Monday", None), ("in 0m", None), (None, None)):
        got = _reset_seconds(text)
        print(("PASS" if got == want else "FAIL"), repr(text), "-> seconds", got)
        ok = ok and got == want
    for raw_, want in (("Tier-2 rate limits apply\n", None), ("Plan: Pro\n", "Pro"), ("Plan - Pro\n", "Pro")):
        got = parse_usage_text(raw_)["tier"]
        print(("PASS" if got == want else "FAIL"), repr(raw_[:30]), "-> tier", got)
        ok = ok and got == want
    good = _redact("Muse Code usage for elie@example.com: log in") == "Muse Code usage for <email>: log in" and _redact("Please log in") == "Please log in"
    print(("PASS" if good else "FAIL"), "an email address is redacted from CLI text")
    ok = ok and good
    if os.name != "nt":  # a fake `muse` whose grandchild keeps stdout open after it exits: the run must still finish, with its output; and a hung one must time out
        import tempfile
        d = tempfile.mkdtemp()
        keep = os.environ.get("PATH", "")
        try:
            fake = os.path.join(d, "muse")
            with open(fake, "w") as f:
                f.write('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.4.13"; exit 0; fi\necho "5-hour usage: 12% used"\n(sleep 4 2>/dev/null &)\n')
            os.chmod(fake, 0o755)
            os.environ["PATH"] = d + os.pathsep + keep
            t0 = time.time()
            res = collect_usage(fake, timeout=20)
            good = res[0] == 0 and res[1]["five_hour_used_percent"] == 12 and time.time() - t0 < 8
            print(("PASS" if good else "FAIL"), "a grandchild holding stdout does not turn a finished run into a timeout ->", res, "%.1fs" % (time.time() - t0))
            ok = ok and good
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nexec sleep 30\n")
            t0 = time.time()
            res = collect_usage(fake, timeout=1)
            good = res[0] == 2 and "timed out" in res[1]["error"] and time.time() - t0 < 8
            print(("PASS" if good else "FAIL"), "a hung run is killed and reported as timed out ->", res[1]["error"], "%.1fs" % (time.time() - t0))
            ok = ok and good
            with open(fake, "w") as f:
                f.write('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.4.13"; exit 0; fi\necho "banner on stdout"\necho "" >&2\necho "Please log in as elie@example.com" >&2\nexit 3\n')
            res = collect_usage(fake, timeout=5)
            good = res[0] == 3 and res[1]["error"] == "`muse usage --json` exited with code 3: Please log in as <email>"
            print(("PASS" if good else "FAIL"), "a failed run's error line is stderr's first non-empty line, redacted ->", res[1]["error"])
            ok = ok and good
            os.environ["PATH"] = d  # a `muse` that cannot be started: only the exception class is reported (str(exc) carries the path)
            with open(fake, "w") as f:
                f.write("#!/nonexistent/interpreter\n")
            res = collect_usage(fake, timeout=5)
            good = res[0] == 2 and res[1]["error"] in ("`muse --version` failed (FileNotFoundError)", "`muse --version` failed (PermissionError)")
            print(("PASS" if good else "FAIL"), "a muse that cannot be run reports only the exception class ->", res[1]["error"])
            ok = ok and good
        finally:
            os.environ["PATH"] = keep
            shutil.rmtree(d, ignore_errors=True)
    idle = parse_usage('{"schemaVersion": 1, "allowance": null, "reason": "server_sent_no_usage"}')
    assert idle["ok"] and idle["allowance_reason"] == "server_sent_no_usage" and idle["five_hour_used_percent"] is None and idle["weekly_used_percent"] is None
    assert not parse_usage('{"schemaVersion": 1, "allowance": null, "reason": "not_logged_in"}')["ok"]
    print("PASS idle allowance is a distinct ok result; other null allowances stay errors")
    result = parse_usage('Muse launcher notice\n\ufeff'
                         '{"allowance": {"window": {"usedPercent": 0, "resetsAtMs": 1793961242000}, '
                         '"weekly": {"usedPercent": 101, "resetsAtMs": 999999999999999999999}}}')
    good = (
        result["five_hour_used_percent"] == 0
        and result["five_hour_resets_at_ms"] == 1793961242000
        and result["weekly_used_percent"] is None
        and result["weekly_resets_at_ms"] is None
    )
    print(("PASS" if good else "FAIL"), "JSON keeps zero and valid resets, and leaves invalid values unknown")
    ok = ok and good

    split = parse_usage("5-hour usage\n12% used\nResets in 4h 10m\nWeekly usage\n34% used\nResets in 5 hours")
    good = (split["five_hour_used_percent"], split["five_hour_resets_in_s"],
            split["weekly_used_percent"], split["weekly_resets_in_s"]) == (12, 15000, 34, 18000)
    print(("PASS" if good else "FAIL"), "split-line allowances keep their respective resets")
    ok = ok and good

    def unavailable(argv, **kwargs):
        stdout = "Muse Code 1.4.13" if argv[-1] == "--version" else '{"allowance": null, "reason": "not_logged_in"}'
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    code, result = collect_usage("muse", run=unavailable)
    good = code == 2 and result["ok"] is False and "not_logged_in" in result["error"]
    print(("PASS" if good else "FAIL"), "a structured unavailable result exits non-zero")
    ok = ok and good
    good = write_atomic_fallback_ok()
    print(("PASS" if good else "FAIL"), "write_atomic falls back to a direct write and leaves no temp file when the rename fails")
    ok = ok and good
    print("self-test:", "OK" if ok else "FAILED")
    return 0 if ok else 1


def write_atomic(path, text):
    """Write `text` to `path` through a temp file in the same folder, renamed into place, so a reader never sees a half-written file. When the rename fails (the target is held open)
    the text is written to the target directly: that fallback is NOT atomic."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            os.replace(tmp, path)
        except OSError:                                  # e.g. the target is held open: write it directly
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def write_atomic_fallback_ok():
    """write_atomic with os.replace failing: the target holds the text and no *.tmp is left beside it."""
    import tempfile
    real = os.replace

    def refuse(src, dst):
        raise PermissionError("held open")
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "out.json")
        os.replace = refuse
        try:
            write_atomic(target, '{"a": 1}')
        finally:
            os.replace = real
        with open(target, encoding="utf-8") as f:
            return f.read() == '{"a": 1}' and os.listdir(d) == ["out.json"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read Muse Code allowance for a quota dashboard.")
    parser.add_argument("--out", help="Write JSON to this file instead of stdout")
    parser.add_argument("--timeout", type=int, default=60, help="Seconds to wait for `muse usage` (default 60)")
    parser.add_argument("--self-test", action="store_true", help="Run the parser self-test (also redaction and, off Windows, the subprocess timeout paths with a fake `muse`) and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    exe = (os.name == "nt" and (shutil.which("muse.exe") or shutil.which("muse.cmd"))) or shutil.which("muse")
    code, result = collect_usage(exe, timeout=args.timeout)
    text = json.dumps(result, indent=2)
    if args.out:
        write_atomic(args.out, text)
    else:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
