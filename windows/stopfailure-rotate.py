"""StopFailure hook: a session just stopped on a quota limit or a subscription-disabled
403, so run the rotation check NOW instead of waiting up to 5 minutes for the scheduled
tick (headroom's reactive backstop, 2026-10-30).

The CLI does not always put the failure on the hook's top-level `error` field (that is why
a 403 kept logging "probe failed twice" and never rotated). When the field is absent this
reads only the transcript's newest API-error token, looking past harness-written user lines
(task notices, /compact and /rate-limit-options output); an access-refusal token found only
behind such lines writes no refusal marker, since it may belong to an earlier stop, but still runs the check
at once (#94: the check probes the seat itself, so a genuine refusal is not left for the next tick). A normal stop, and
a user message that merely quotes the error, does not fire.

Fire-and-forget: launches `claude-cli-account.ps1 --check-rotate --now` and returns at
once, so the stopping session never waits on it. The check itself decides whether to rotate.
On an access refusal it first writes the rotator's refusal marker (<seat>/access-disabled.json,
the file and fields claude-rotate-proxy.py writes, `tok` included: the fingerprint of the session's token that was
refused) for the seat THIS session ran on: the one whose token.txt holds the session's CLAUDE_CODE_OAUTH_TOKEN, never whatever .active says now. The check
then takes its refusal path for that seat, including the fallback when probes time out.
A session that goes through the rotate proxy (ANTHROPIC_BASE_URL at its loopback port) is not
marked here: the proxy swaps in the active seat's token on every request, so the inherited token
says nothing about which seat refused, and the proxy records refusals itself.
Always exits 0: a broken backstop must never break a session.
"""
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from rotator_access import HOOK_ERRORS, classify_hook, token_fingerprint
CMD = ["pwsh", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
       os.path.join(HERE, "claude-cli-account.ps1"), "--check-rotate", "--now", "--source", "StopFailure"]
CREATE_NO_WINDOW, BREAKAWAY = 0x08000000, 0x01000000
ROOT = os.environ.get("CLAUDE_ROTATOR_TEST_ROOT") or os.path.join(os.path.expanduser("~"), ".claude-cli-accounts")
ACCESS_COOLDOWN = 1800                                          # the rotator's $AccessCooldownSec
ACCESS_TOKENS = ("oauth_org_not_allowed", "subscription_disabled")


def session_seat(root=None):
    """The seat this session runs on: the label whose token.txt holds the session's CLAUDE_CODE_OAUTH_TOKEN (the hook inherits
    the session's environment), or None. Seat folders as the rotator counts them (not . or _). The token is never logged or returned."""
    tok = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    root = root or ROOT
    if not tok:
        return None
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    for name in names:
        if name[:1] in "._":
            continue
        try:
            with open(os.path.join(root, name, "token.txt"), encoding="utf-8-sig") as handle:
                if handle.read().strip() == tok:
                    return name
        except OSError:
            continue
    return None


def via_proxy():
    """True when this session talks to the local rotate proxy (ANTHROPIC_BASE_URL at its loopback port): the proxy owns refusal attribution."""
    try:
        u = urlsplit((os.environ.get("ANTHROPIC_BASE_URL") or "").strip())
        port = int(os.environ.get("CLAUDE_ROTATE_PROXY_PORT") or 18484)
        return (u.hostname or "") in ("127.0.0.1", "localhost", "::1") and u.port == port
    except ValueError:
        return False


def mark_refused(label, code, root=None, tok=None):
    """Write <label>/access-disabled.json as the rotator reads it. `tok` is the refused token (the session's own); only its fingerprint is
    written, so the marker is ignored once the seat holds a different token. Never touches token.txt."""
    path = os.path.join(root or ROOT, label, "access-disabled.json")
    now = int(time.time())
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        marker = {"ts": now, "until": now + ACCESS_COOLDOWN, "http": 403, "code": code, "kind": "subscription_disabled"}
        if tok:
            marker["tok"] = token_fingerprint(tok)
        json.dump(marker, handle)
    os.replace(tmp, path)


# Twin of Test-NotAnAnswer in claude-resume-sessions.ps1: the two classify identically for every shape the CLI writes. Known limits: PowerShell compares the entry `type` case-insensitively; Python's \s also
# matches U+001C-U+001F, PS JSON keys are case-insensitive, and the readers' tail windows differ (Python 64 KB, PS 2 MB); both split transcript lines only on "\n". Local-command echoes and their
# stdout carry no reliable stamp (unstamped, human or plugin), so they are judged by text whatever the stamp; task notices are judged by stamp, with a text
# fallback only for unstamped/plugin lines. Known gap: other automated sources that MergePrParked.ps1 recognises (kinds peer/auto-continuation/coordinator/
# observer..., <*-event> wrappers, cache-keeper "Resume"/"Try again") are not looked past here; seen after limit stops (cache 'Resume', an auto-continuation resend;
# replay of the Merge Driver box's transcripts, 2026-12-09), but each started a turn, so counting it as an answer is right.
_REMINDERS = re.compile(r"^(?:\s*<system-reminder>.*?</system-reminder>)+\s*", re.S)
_KEEPER_LEAD = re.compile(r"^The \S+ plugin sent a message:\s*")  # any plugin name
_KEEPER_RESENT = re.compile(r"^\[[^\]\n]*message, resent by cache-[a-z-]+\]\s*")
_STDOUT = re.compile(r"^\s*<local-command-stdout>")
_STDOUT_CANCELLED = re.compile(r"^\s*<local-command-stdout>\s*Automatic continue cancelled")
_STDOUT_ARMED = re.compile(r"^\s*<local-command-stdout>\s*Claude Code will continue automatically")
_LOCAL_ECHO = re.compile(r"^\s*(<command-(name|message)>/?compact</command-|/compact\s*$)|^\s*<command-(name|message)>/?rate-limit-options</command-")
_TASK_NOTICE = re.compile(r"^\s*<task-notification>")


def _entry_kind_text(entry):
    """(origin.kind or '', the entry's first text with harness reminder/resend prefixes stripped). The strip applies to every kind on purpose:
    a human-stamped "<system-reminder>..</system-reminder>\n/compact" is still a /compact, and "...\n\nhello" is still a real message."""
    origin = entry.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if not isinstance(kind, str):
        kind = ""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list) and content and isinstance(content[0], dict):
        content = content[0].get("text")
    text = content if isinstance(content, str) else ""
    return kind, _KEEPER_RESENT.sub("", _KEEPER_LEAD.sub("", _REMINDERS.sub("", text)))


def _local_stdout_kind(entry):
    """'cancelled' / 'armed' for the two /rate-limit-options stdouts, else None.

    Only the real armed text counts: any other stdout (a cache-keeper /compact's "Compacted") must not override a cancelled automatic continue.
    """
    text = _entry_kind_text(entry)[1]
    if _STDOUT_CANCELLED.match(text):
        return "cancelled"
    return "armed" if _STDOUT_ARMED.match(text) else None


def _is_not_an_answer(entry):
    """A harness-written user entry: the summary /compact writes, a background-task notice, a /compact or /rate-limit-options echo, or any local-command stdout except "Automatic continue cancelled"."""
    if entry.get("isCompactSummary") is True:
        return True  # the CLI writes the summary before the /compact echo (every version seen, 2.1.273 to 2.1.340), so the walk reaches it first
    kind, text = _entry_kind_text(entry)
    if kind == "task-notification":
        return True
    if _STDOUT.match(text):
        return not _STDOUT_CANCELLED.match(text)  # "continue cancelled" is treated as a choice to wait (source unconfirmed, #94): an answer, unless a newer armed /rate-limit-options stdout overrides it in the walk (transcript_api_error)
    if _LOCAL_ECHO.match(text):
        return True
    return kind in ("", "plugin") and bool(_TASK_NOTICE.match(text))


def transcript_api_error(path, held=None):
    """The newest assistant API-error token in a transcript, or ''.

    Only isApiErrorMessage entries count. User text is never returned, and the raw line
    is not logged. The armed-seen rule below (a newer armed /rate-limit-options choice overrides an older cancel)
    is mirrored in the twin walk, Get-LastExchange in claude-resume-sessions.ps1. A notice-form cancel (system line "Automatic continue cancelled ...")
    decides nothing itself: the CLI writes it on a keystroke, on input that follows, and sometimes in several sessions at once with no input. It ends the
    look-past: entries older than it are read as the old walk read them (the first user or assistant entry is the answer).
    An access-refusal token (ACCESS_TOKENS) is returned only when it is the newest real turn; found behind harness lines it gives "" (see below),
    and is appended to `held` (a list, when given): main() then runs the check without marking a seat (#94).
    """
    if not path or not os.path.isfile(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(max(0, size - 65536))
            blob = handle.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = blob.split("\n")  # not splitlines(): that also splits on U+2028/U+2029/U+0085, which the PowerShell walk does not; the per-line strip handles \r
    if size > 65536 and lines:
        lines = lines[1:]  # a tail read can start mid-line
    armed_seen = False  # a newer armed /rate-limit-options choice overrides an older cancel
    looked_past = False  # the walk has skipped a user entry
    plain_walk = False  # a notice-form cancel was met: older entries are read plainly (no look-past)
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if entry.get("type") == "system" and isinstance(content, str) and content.startswith("Automatic continue cancelled"):
            # A notice decides nothing itself: it ends the look-past. Entries older than it are read plainly, as the old walk read them (the first user or assistant entry is the answer).
            if not entry.get("isMeta") and not entry.get("isSidechain"):
                plain_walk = True
            continue
        if entry.get("type") not in ("user", "assistant") or entry.get("isMeta") or entry.get("isSidechain"):
            continue
        if entry.get("type") == "user" and not plain_walk:
            stdout_kind = _local_stdout_kind(entry)
            if stdout_kind == "cancelled" and armed_seen:
                looked_past = True
                continue  # an older cancel, overridden by the armed choice made after it
            if _is_not_an_answer(entry):
                if stdout_kind == "armed":
                    armed_seen = True
                looked_past = True
                continue  # look past it to the real last turn
        if entry.get("type") == "assistant" and entry.get("isApiErrorMessage"):
            err = entry.get("error")
            err = err.strip() if isinstance(err, str) else ""
            try:
                text = entry["message"]["content"][0]["text"]
            except (KeyError, IndexError, TypeError):
                text = ""
            text = text.strip() if isinstance(text, str) else ""
            # A known token says it all. Otherwise (none, or a generic one such as "unknown") the displayed text of the
            # API-error turn is where a refusal shows, so it is read too.
            found = err[:500] if (err in HOOK_ERRORS or not text) else ((err + " " + text) if err else text)[:500]
            # A token found behind a harness line may belong to an earlier stop, and a refusal marker takes a healthy seat out of use for 30 minutes
            # (main -> mark_refused), so an access-refusal token (also one read from the displayed refusal text) is returned only when it is the newest real turn.
            # Rate-limit tokens are still returned after looking past.
            if looked_past and classify_hook({}, found) in ACCESS_TOKENS:
                if held is not None:
                    held.append(classify_hook({}, found))
                return ""
            return found
        return ""
    return ""  # a walk that runs off the tail fails safe; the PS twin returns the newest looked-past entry (reason "no turn in the tail") or $null/unknown if it looked past nothing


def should_rotate(event, held=None):
    path = event.get("transcript_path") if isinstance(event, dict) else None
    return classify_hook(event, transcript_api_error(path, held))


def spawn(cmd):
    io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if sys.platform != "win32":  # LINUX-PORT: creationflags is Windows-only; a new session outlives the hook
        subprocess.Popen(cmd, start_new_session=True, **io)
        return
    try:  # leave the session's job object so the check outlives the hook
        subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW | BREAKAWAY, **io)
    except OSError:
        subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW, **io)


def rotator_cmd():
    sink = os.environ.get("CLAUDE_ROTATOR_TEST_SINK")
    if sink:
        # Test harness only. Records that the hook fired, without starting the rotator.
        return [sys.executable, "-I", "-c",
                "import os; open(os.environ['CLAUDE_ROTATOR_TEST_SINK'],'a',encoding='utf-8').write('fired\\n')"]
    return CMD


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        return
    held = []
    why = should_rotate(event, held)
    if not why:
        if held:      # a refusal behind a harness line (#94): check now, but mark no seat on a token that may be an earlier stop's
            try:
                spawn(rotator_cmd())
            except Exception:
                pass
        return
    # A test run (the sink) never marks a real seat: only with its own sandbox root.
    if why in ACCESS_TOKENS and not via_proxy() and (os.environ.get("CLAUDE_ROTATOR_TEST_ROOT") or not os.environ.get("CLAUDE_ROTATOR_TEST_SINK")):
        try:
            seat = session_seat()
            if seat:
                mark_refused(seat, why, tok=(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip())      # session_seat matched this very token
        except Exception:
            pass
    try:
        spawn(rotator_cmd())
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
