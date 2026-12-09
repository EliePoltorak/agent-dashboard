#!/usr/bin/env python3
"""
muse_usage_for_dashboard.py -- Muse Code usage for a quota dashboard (Windows)

Runs plain `muse usage` and parses its TEXT output into JSON.
No network calls, no API endpoint, no credentials read, no --json flag.

Usage (Windows, in PowerShell or cmd):
    python muse_usage_for_dashboard.py
    python muse_usage_for_dashboard.py --out muse_usage.json
    python muse_usage_for_dashboard.py --self-test

Output (stdout, or the --out file) is JSON like:
    {
      "provider": "muse_code",
      "source": "muse usage",
      "ok": true,
      "collected_at": "2026-11-21T18:30:00",
      "tier": "Power Usage",
      "five_hour_used_percent": 12.0,
      "five_hour_resets_at": "2026-11-21 23:00",
      "weekly_used_percent": 34.0,
      "weekly_resets_at": "2026-11-24 14:00",
      "raw": "<full text from `muse usage`>",
      "parse_notes": []
    }

Fields are null when the text does not contain them. `raw` is always
included, so the dashboard can fall back to it, and so a format change
in `muse usage` is visible instead of silently producing wrong numbers.

This parser is deliberately defensive: the exact wording of
`muse usage` is not documented and may change. It looks for the
5-hour and weekly allowances by keyword, not by fixed line numbers.
If it ever returns nulls for values you can see in the raw text,
paste me the raw text (with any account details removed) and I will
adjust the patterns.
"""

import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

# Keywords that identify the two allowances. Keep them broad on purpose: they are matched only in the label of a line (the text before its first % or "reset"), so a reset time cannot name a window.
FIVE_HOUR_KEYS = ("5-hour", "5 hour", "5h", "session", "window:")     # `muse usage` 1.4 prints the 5-hour limit as "Window:"
WEEKLY_KEYS = ("weekly", "week", "7-day", "7 day")


def _first_percent(line):
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
    return float(m.group(1)) if m else None


ALL_KEYS = FIVE_HOUR_KEYS + WEEKLY_KEYS


def _has_key(line, keys):
    """True when the label of `line` (the text before its first % or its first "reset", whichever comes first) names one of `keys`: "resets in 2d 5h" is not a window."""
    label = re.split(r"%|reset", line.lower(), maxsplit=1)[0]
    return any(k in label for k in keys)


def _find_percent(lines, keys):
    """% on the first line naming `keys`; else on the next line only if that line names no window.

    A line naming both windows is ambiguous and is skipped: unknown stays unknown.
    """
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, [k for k in ALL_KEYS if k not in keys]):
            continue
        pct = _first_percent(line)
        if pct is None and i + 1 < len(lines) and not _has_key(lines[i + 1], ALL_KEYS):
            pct = _first_percent(lines[i + 1])
        if pct is not None:
            return pct
    return None


def _find_reset(lines, keys):
    """Text after 'reset' on a line naming `keys`, or on the unlabeled line right after it. Else None."""
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, [k for k in ALL_KEYS if k not in keys]):
            continue
        if "reset" in line.lower():
            return _clean_reset(line)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if "reset" in nxt.lower() and not _has_key(nxt, ALL_KEYS):
            return _clean_reset(nxt)
    return None


def _clean_reset(line):
    # "Resets Nov 24 at 2:00 PM" -> "Nov 24 at 2:00 PM"
    # "Weekly limit resets ..." -> keep the tail after 'reset(s)'.
    m = re.search(r"resets?\s*(?:at\s*)?(.+)$", line, re.IGNORECASE)
    if m:
        return m.group(1).strip(" .:-")
    return line.strip()


def _find_tier(lines):
    # Only an explicit "Plan: X" / "Tier: X" label; a plan name elsewhere in the text is not trusted.
    for line in lines:
        m = re.match(r"(?:current\s+)?(?:plan|tier|subscription)\s*[:\-\u2013\u2014]\s*(.+)$", line, re.IGNORECASE)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def parse_usage_text(raw):
    """Parse `muse usage` text. Returns a dict; unknown fields are None."""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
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
        "provider": "muse_code",
        "source": "muse usage",
        "ok": True,
        "collected_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "tier": _find_tier(lines),
        "five_hour_used_percent": five,
        "five_hour_resets_at": five_reset,
        "weekly_used_percent": weekly,
        "weekly_resets_at": weekly_reset,
        "raw": raw,
        "parse_notes": notes,
    }


def run_muse_usage(timeout=60):
    """Run plain `muse usage`. Returns (returncode, stdout_text, error_message)."""
    exe = shutil.which("muse")
    if not exe:
        return None, "", "`muse` was not found on PATH. Install / log in to Muse Code first, then retry."
    try:
        proc = subprocess.run(
            [exe, "usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, "", "`muse usage` timed out after %d seconds." % timeout
    except OSError as exc:
        return None, "", "Could not run `muse usage`: %s" % exc
    raw = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    if proc.returncode != 0:
        if "not logged in" in raw.lower():
            return proc.returncode, raw.strip(), "Muse isn't signed in — open Settings → Muse to sign in."
        return proc.returncode, raw.strip(), "`muse usage` exited with code %d." % proc.returncode
    return 0, raw.strip(), None


def self_test():
    """Check the parser against illustrative samples (not real output)."""
    samples = [
        (
            "Plan: Power Usage\n5-hour usage: 12% used\nResets at 11:00 PM\nWeekly usage: 34% used\nWeekly limit resets Nov 24 at 2:00 PM\n",
            12.0, 34.0, "Power Usage",
        ),
        (
            "Tier: Muse Code High Usage\nWindow: 5% used, resets in 4h 51m\nWeekly: 1% used, resets in 10h 27m\n",     # real 1.4.25 output
            5.0, 1.0, "Muse Code High Usage",
        ),
        (
            "Weekly: 61% used, resets Monday\n5 hour: 8% used\n",
            8.0, 61.0, None,
        ),
        (
            "Usage\n5-hour allowance 45%\nWeekly allowance 70%\n",
            45.0, 70.0, None,
        ),
        # A weekly line whose reset duration ends in "5h" must not count as naming the 5-hour window.
        ("Weekly: 1% used, resets in 15h 27m\n", None, 1.0, None),
        ("Weekly: 40% used, resets in 2d 5h\n", None, 40.0, None),
        ("Weekly: 3% used, resets in 5h 10m\n", None, 3.0, None),
        ("Weekly: 40% used, resets in 15 hours\n", None, 40.0, None),
        ("Weekly: 40% used, resets in 2 days 5 hours\n", None, 40.0, None),
        ("5hr: 40%\n", 40.0, None, None),
        ("5hrs: 40%\n", 40.0, None, None),
        ("5hour limit 40%\n", 40.0, None, None),
        ("5h: 9% used\nWeekly: 40% used, resets in 2d 5h\n", 9.0, 40.0, None),
        # Unknown stays unknown: none of these may be guessed.
        ("CPU 10%\ndisk 20%\n", None, None, None),
        ("powered by the engine\n", None, None, None),
        ("Current session\nWeekly allowance 70%\n", None, 70.0, None),
        # The reset time may come before the percentage, or on its own line: it is never part of a label.
        ("Weekly limit resets in 2d 5h\n40% used\n", None, 40.0, None),
        ("Weekly: 40% used\nResets in 2d 5h\n", None, 40.0, None),
        ("Weekly (resets in 15 hours)\n40% used\n", None, 40.0, None),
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
    r = parse_usage_text("Weekly: 40% used\nResets in 2d 5h\n")
    good = r["weekly_resets_at"] == "in 2d 5h" and r["five_hour_resets_at"] is None
    print(("PASS" if good else "FAIL"), "reset line after the percentage, naming 5h only in its duration ->", r["weekly_resets_at"])
    ok = ok and good
    r = parse_usage_text("5-hour usage: 12% used\nResets at 11:00 PM\n")
    good = r["five_hour_resets_at"] == "11:00 PM" and r["weekly_resets_at"] is None
    print(("PASS" if good else "FAIL"), "reset on the line after the label ->", r["five_hour_resets_at"])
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
    parser = argparse.ArgumentParser(description="Parse `muse usage` text output into JSON for a quota dashboard.")
    parser.add_argument("--out", help="Write JSON to this file instead of stdout")
    parser.add_argument("--timeout", type=int, default=60, help="Seconds to wait for `muse usage` (default 60)")
    parser.add_argument("--self-test", action="store_true", help="Run the parser self-test and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    code, raw, error = run_muse_usage(timeout=args.timeout)
    if error is not None:
        result = {
            "provider": "muse_code",
            "source": "muse usage",
            "ok": False,
            "collected_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "tier": None,
            "five_hour_used_percent": None,
            "five_hour_resets_at": None,
            "weekly_used_percent": None,
            "weekly_resets_at": None,
            "raw": raw,
            "error": error,
            "parse_notes": [],
        }
        text = json.dumps(result, indent=2, ensure_ascii=False)
        if args.out:
            write_atomic(args.out, text)
        else:
            print(text)
        return 2 if code is None else code

    result = parse_usage_text(raw)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        write_atomic(args.out, text)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
