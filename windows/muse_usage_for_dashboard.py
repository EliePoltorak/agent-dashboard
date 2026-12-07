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
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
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
WEEKLY_KEYS = ("weekly", "week", "7-day", "7 day")
BARE_KEYS = ("session", "window")  # too common in other labels ("Context window", "Session ID"): count only as the whole label, optionally after "current"


SKIP_LINE = r"\boff\b|discount|threshold|budget"  # a line about something else that happens to name a window


def _first_percent(line):
    """The first percentage, as USED: its own direction word ("88% remaining") binds to it, not to a later number on the line."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*%(?:\s*(used|left|remaining))?", line, re.I)
    if not m:
        return None
    pct = float(m.group(1))
    return 100 - pct if (m.group(2) or "").lower() in ("left", "remaining") else pct


ALL_KEYS = FIVE_HOUR_KEYS + WEEKLY_KEYS


def _label(line):
    # Window names count only in the label: "Weekly usage: 34% used across all sessions" is weekly, not 5-hour.
    return re.split(r":|\d+(?:\.\d+)?\s*%", line, maxsplit=1)[0]


def _has_key(line, keys):
    low = _label(line).lower().strip()
    for k in keys:
        if k in BARE_KEYS:
            if re.fullmatch(r"(?:current\s+)?" + k, low):
                return True
        elif re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", low):
            return True
    return False


def _find_percent(lines, keys):
    """% on the first line naming `keys`; else on the next line only if that line names no window.

    A line naming both windows is ambiguous and is skipped: unknown stays unknown.
    """
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, [k for k in ALL_KEYS if k not in keys]) or re.search(SKIP_LINE, line, re.I):
            continue
        src = line
        if not re.search(r"\d", line) and i + 1 < len(lines) and not _has_key(lines[i + 1], ALL_KEYS) and re.search(r"used|left|remaining", lines[i + 1], re.I):
            src = lines[i + 1]  # a label-only header: its figure is on the next line
        pct = _first_percent(src)
        if pct is not None and 0 <= pct <= 100:
            return pct
    return None


def _reset_seconds(text):
    """'in 1d 23h' / 'in 46m' -> seconds; None for anything else (absolute times stay text)."""
    m = re.fullmatch(r"in\s+((?:\d+\s*[dhms]\s*)+)", (text or "").strip(), re.I)
    if not m:
        return None
    mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * mult[u.lower()] for n, u in re.findall(r"(\d+)\s*([dhms])", m.group(1))) or None


def _find_reset(lines, keys):
    """Text after 'reset' on a line naming `keys`, or on the unlabeled line right after it. Else None."""
    others = [k for k in ALL_KEYS if k not in keys]
    for line in lines:  # an explicitly labeled reset wins over an adjacent unlabeled one
        if _has_key(line, keys) and not _has_key(line, others) and "reset" in line.lower() and not re.search(SKIP_LINE, line, re.I):
            return _clean_reset(line)
    for i, line in enumerate(lines):
        if not _has_key(line, keys) or _has_key(line, others) or re.search(SKIP_LINE, line, re.I):
            continue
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
        "weekly_used_percent": None,
        "weekly_resets_at": None,
      "weekly_resets_at_ms": None,
        "raw": raw,
        "parse_notes": [],
    }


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
                details.append(detail[:limit])
        if details or ("allowance" in data and allowance is None):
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


def _run_muse(argv, **kwargs):
    # The standalone helper must not drain pipes a launcher grandchild still
    # holds open after subprocess.run() has timed out.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        run = subprocess.run(argv, stdout=stdout, stderr=stderr, **kwargs)
        stdout.seek(0)
        stderr.seek(0)
        run.stdout = stdout.read().decode("utf-8", "replace")
        run.stderr = stderr.read().decode("utf-8", "replace")
        return run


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
                reading = parse_usage(proc.stdout.strip())
                return (0 if reading["ok"] else 2), reading
            code = proc.returncode
            raw = "\n".join(out.strip() for out in (proc.stdout, proc.stderr) if out and out.strip())
            error = "`%s` exited with code %d." % (command, code)
    except subprocess.TimeoutExpired:
        error = "`%s` timed out." % command
    except OSError as exc:
        error = "Could not run `%s`: %s" % (command, exc)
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
            45.0, 70.0, None,
        ),
        # Unknown stays unknown: none of these may be guessed.
        ("CPU 10%\ndisk 20%\n", None, None, None),
        ("powered by the engine\n", None, None, None),
        ("Current session\nWeekly allowance 70%\n", None, 70.0, None),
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
    for raw_, want in (
        ("Tier: Pro\nWindow: 40% used, resets in 46m\nWeekly: 20% used, resets in 1d 23h\n", (40.0, 20.0, 2760, 169200)),  # the live CLI's shape
        ("5-hour limit: 88% remaining\nWeekly limit: 66% left\n", (12.0, 34.0, None, None)),
        ("Weekly usage: 34% used\nResets in 15h 3m\nOverage budget: 80% used\n", (None, 34.0, None, 54180)),  # the unlabeled reset right under the weekly line is the weekly one
        ("Session ID: abc123\nContext window: 45% used\n", (None, None, None, None)),
        ("Usage this week: 3 sessions\nCache hit rate: 91%\n", (None, None, None, None)),
        ("5-hour plan discount: 50% off\n", (None, None, None, None)),
        ("5-hour usage: 250% used\n", (None, None, None, None)),
        ("Weekly: 20% used, 80% remaining\n", (None, 20.0, None, None)),
        ("Weekly budget: 5% used, resets in 2h\nWeekly: 20% used\n", (None, 20.0, None, None)),
    ):
        r = parse_usage_text(raw_)
        got = (r["five_hour_used_percent"], r["weekly_used_percent"], r["five_hour_resets_in_s"], r["weekly_resets_in_s"])
        print(("PASS" if got == want else "FAIL"), repr(raw_[:30]), "->", got)
        ok = ok and got == want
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

    def unavailable(argv, **kwargs):
        stdout = "Muse Code 1.4.13" if argv[-1] == "--version" else '{"allowance": null, "reason": "not_logged_in"}'
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    code, result = collect_usage("muse", run=unavailable)
    good = code == 2 and result["ok"] is False and "not_logged_in" in result["error"]
    print(("PASS" if good else "FAIL"), "a structured unavailable result exits non-zero")
    ok = ok and good
    print("self-test:", "OK" if ok else "FAILED")
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read Muse Code allowance for a quota dashboard.")
    parser.add_argument("--out", help="Write JSON to this file instead of stdout")
    parser.add_argument("--timeout", type=int, default=60, help="Seconds to wait for `muse usage` (default 60)")
    parser.add_argument("--self-test", action="store_true", help="Run the parser self-test and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    code, result = collect_usage(shutil.which("muse"), timeout=args.timeout)
    text = json.dumps(result, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
