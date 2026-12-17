"""PreToolUse hook on the Agent tool: a desktop-app session may not dispatch working subagents.

The owner's rule 3e (~/.claude/CLAUDE.md): agentic work runs in a terminal session started with
`py -3 ~/.claude/scripts/launch-session.py`; only sessions that need him run in the app. This hook
enforces it. In an app session it denies every Agent dispatch except the read-only agent types in
READ_ONLY and a dispatch with model haiku (not for the types in NEVER_ON_HAIKU, and not at all while an environment
setting may make Claude Code run a haiku dispatch on another model; see haiku_ignored).

How an app session is told apart (measured 2026-12-02, not guessed): Claude Code sets
CLAUDE_CODE_ENTRYPOINT in the session's environment, which its hooks inherit. It is "claude-desktop" for an
app session and "cli" for a terminal one; every transcript line records the same value as
"entrypoint". Claude Code itself treats "claude-desktop-3p" and "local-agent" (also spelled "local_agent") as
desktop-hosted too, so all of APP_ENTRYPOINTS count. launch-session.py and merge_pr_launcher.py strip CLAUDE_CODE_*, and the rotator's `claude` PowerShell function
removes CLAUDE_CODE_ENTRYPOINT with the other session markers, before spawning, so a
terminal session they start gets its own "cli"; a `claude` started from an app session any other way keeps the
app's value and is treated (fail-closed) as an app session. There is no merge-pr exemption: a review window the
launcher starts already gets "cli", and an exemption variable would be inherited by anything started from such a
window (Start-ClaudeApp gives the app only a user- or machine-scope value, normally none, but other ways of starting
the app need not). Anything else is allowed. The entrypoint is inherited too, so this also depends on the desktop app
itself not being started with a terminal value in its environment; Start-ClaudeApp in claude-app-rotator.ps1 always
drops CLAUDE_CODE_ENTRYPOINT when it relaunches the app, and gives the other Claude session variables only what a
Start-menu launch would (the Squirrel launchers inherit that environment; an MSIX activation is brokered and would not
carry it either way).

Off switch, the owner's only (rule 10c): create C:/Dev/Temp/ALLOW-APP-SUBAGENT (any content). It
is honoured for 30 minutes from its last write, the same TTL as ALLOW-HALACHA-EDIT; it must be a regular file (a
folder there is named in the deny, not honoured); in addition,
a marker dated more than a minute in the future is not live (that is a clock problem, not an override). An
EXPIRED (or future-dated) marker fails hard: the deny says so, and when, rather than reading as "no override". A
session never creates the marker itself. Every dispatch a live marker lets through that would otherwise have been
denied is logged (the trail), unless the state directory cannot be written.
Not GUARD-JUSTIFY: that contract exists so a session with no safe alternative is not left frozen.
Here the safe alternative, launch-session.py, is normally open to the session alone; when it cannot
start one (at its cap, say), the deny tells the session to stop and tell the owner. A justified
"ask" would just route rule-3e exceptions through one-click prompts in the app.

Every deny, and every dispatch only a live owner marker allowed, appends one JSON line to
~/.claude-shared/state/app-subagent-guard/denies.jsonl. Every distinct CLAUDE_CODE_ENTRYPOINT value the
hook sees is recorded once under entrypoints-seen/, so a renamed app value (which would switch the
guard off) leaves a trace. A desktop-marked CLI also leaves a fixed, empty signal file. The dashboard
flags these for review; neither the inventory nor TERM_PROGRAM decides whether to deny.
Fail-closed in an app session: malformed input or an internal error denies, unless a live owner marker
allows it (logged as "allowed by owner override" for malformed input, "allowed by owner override; internal error"
for an internal error). A failed log write never turns a deny
into an allow. A row whose input could not be parsed carries only time, entrypoint and reason. Stdlib only; it runs in milliseconds.

Self-check: python app-subagent-guard.py --selftest, at Idle priority (the README's Test line has the PowerShell recipe).
"""
import os
import sys
# json, re and time are imported inside the functions that use them: a terminal session never pays for them. Outside the
# app the hook only drains stdin (unless it is a console) and checks (once per new value, writes) its entrypoints-seen
# markers (including an empty desktop-CLI signal when applicable); neither can raise.

APP_ENTRYPOINTS = frozenset({"claude-desktop", "claude-desktop-3p", "local-agent", "local_agent"})
# shortcut: trusts the NAME, not the definition a project ships under it (a project agent reusing one of these names passes,
# and so, where no agent has the exact name, does any single agent Claude Code falls back to: one whose name normalises
# to the same string, as norm_kind does, or a plugin agent whose name ends ":<name>");
# upgrade by checking the resolved definition's tools if that ever happens. Deliberately absent: migration-reviewer and
# the other hameishiv reviewers. deploy-check dispatches them while authoring, and rule 3e puts authoring in the terminal.
READ_ONLY = frozenset({"Explore", "plan-reviewer", "plan-reviewer-xhigh", "pr-review-loop",
                       "pr-review-readonly", "pr-review-readonly-xhigh", "web-fetch"})
# Required reviews: denied in the app even on haiku, so the haiku exception cannot quietly downgrade one.
# A hand-kept copy of hameishiv's reviewer roster: a NEW required reviewer must be added here.
REQUIRED_REVIEWERS = frozenset({"migration-reviewer", "security-reviewer", "edge-function-reviewer", "i18n-checker"})
# Denied on haiku too: implementer is the implementation agent itself (rule 3e's core case, whatever model it runs on),
# and a fork ignores a model override (it runs on the parent's model, with its whole context), so "fork on haiku" is
# not a haiku dispatch. For the same reason no dispatch counts as haiku while haiku_ignored() says Claude Code may run it
# on another model. Not covered (the hook reads no settings files or agent definitions): an availableModels setting
# without haiku, a modelOverrides entry or managed deniedModels that redirects haiku, and an agent definition whose
# permissionMode frontmatter puts the subagent in auto mode; see the README.
# Matched by norm_kind the way Claude Code 2.1.335 matches a requested type (NFKC, lower-cased, with whitespace, dashes
# and underscores removed, so "migrationreviewer" matches); any name that is not ASCII is treated as matching, and a
# name with colons is denied if ANY of its colon-separated parts matches. READ_ONLY, by contrast, is matched exactly (a variant spelling is denied).
NEVER_ON_HAIKU = REQUIRED_REVIEWERS | frozenset({"implementer", "fork"})
OVERRIDE_FILE = "C:/Dev/Temp/ALLOW-APP-SUBAGENT"
OVERRIDE_TTL = 30 * 60
LOG_FILE = os.path.join(os.path.expanduser("~"), ".claude-shared", "state", "app-subagent-guard", "denies.jsonl")
SEEN_DIR = os.path.join(os.path.dirname(LOG_FILE), "entrypoints-seen")
REMEDY = ("Start this work in a terminal session instead: py -3 ~/.claude/scripts/launch-session.py "
          "(see its --help), or for a merge review py -3 ~/.claude/skills/merge-pr/scripts/merge_pr_launcher.py "
          "--repo <owner/repo> --pr <N> (see its --help; --repo defaults to Hameishiv); "
          "if it cannot start one, stop and tell the owner. Allowed here: read-only agent types (%s)%s. "
          "A denied dispatch is never re-dispatched on "
          "haiku, or under another agent type, to get past this guard, and a REQUIRED review (migration-reviewer, for one) "
          "is never skipped and never re-dispatched on haiku: hand it to a terminal session, or stop and tell the owner.")
HAIKU_CLAUSE = ", and model haiku for work that was meant for haiku from the start"
HAIKU_OFF_NOTE = ("In THIS session the haiku exception does not apply: an environment setting (CLAUDE_CODE_SUBAGENT_MODEL"
                  "[_FORCE], CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL or the coordinator inherit "
                  "flag), or a permission mode that is auto or that the hook does not recognise (none given, say), may "
                  "make Claude Code run a haiku dispatch on another model. ")
# Permission modes known not to move a subagent off its model. Anything else, auto, a missing value and a mode a later
# Claude Code adds included, counts as possibly auto: an allowlist, so a new mode fails closed.
KNOWN_MODES = frozenset({"default", "acceptedits", "plan", "dontask", "bypasspermissions"})


def remedy(env=None, event=None):
    """The way out. It offers haiku only when the parsed hook input (event) and env show no setting that turns the
    haiku exception off; decide() also leaves it out for a type that is denied on haiku. With no event (unreadable
    input, an internal error) or no env, or if that check fails, the clause is left out, which is the fail-closed side:
    auto mode, for one, is visible only in the event."""
    try:
        clause = HAIKU_CLAUSE if env is not None and isinstance(event, dict) and not haiku_ignored(env, event) else ""
    except Exception:
        clause = ""
    return REMEDY % (", ".join(sorted(READ_ONLY)), clause)


HAIKU_ID = (r"haiku"                                                                           # the alias, bare only
            r"|(?:arn:aws[a-z-]*:bedrock:[a-z0-9-]*:[0-9]*:(?:inference-profile|foundation-model)/)?"   # a Bedrock ARN
            r"(?:(?:us|eu|apac|au|jp|global|us-gov)\.)?(?:anthropic[./])?"                       # a provider prefix
            r"claude-(?:[0-9]+(?:[.-][0-9]+)?-)?haiku"                                           # claude-3-5-haiku, claude-haiku
            r"(?:-[0-9]+(?:\.[0-9]+)?|-latest|-v[0-9]+:[0-9]+)*(?:@[0-9]{8})?(?::beta)?")       # -4-5, -4.5, -date, -v1:0, @date


def is_haiku(name):
    """True for a haiku model id, the whole value matching HAIKU_ID: haiku, claude-haiku-4-5, claude-3-5-haiku-20241022,
    claude-3.5-haiku, claude-haiku-4-5@20251001, claude-3-haiku:beta, us.anthropic.claude-haiku-4-5-20251001-v1:0,
    anthropic/claude-haiku-4.5, and a Bedrock ARN ending in one of those. ASCII only; a prefix needs the claude- stem
    after it, and the tail must be hyphenated version numbers, a date, -latest, -vN:N, @date or :beta: litellm/haiku,
    anthropic/haiku, us.haiku, opus/haiku, haiku:opus, x/haiku-opus, haiku 4.5, haiku-sonnet-4-5, an opaque ARN and
    the like are not haiku. For the model a dispatch asks for that denies it; for an
    environment setting it turns the haiku exception off. Both fail closed."""
    import re
    s = str(name or "")
    return s.isascii() and re.fullmatch(HAIKU_ID, s.strip(" \t").lower()) is not None   # only ASCII blanks trimmed


def env_on(env, name):
    """An environment flag, read wider than Claude Code on purpose (it fails closed): only "0", "false", "no", "off" and
    empty are off, so an unusual value such as "2" or "enabled" counts as on."""
    return str(env.get(name) or "").strip().lower() not in ("", "0", "false", "no", "off")


def haiku_ignored(env, event=None):
    """True when an environment setting, or the session's permission mode in the parsed hook input (event), can make
    Claude Code run a `model: haiku` dispatch on another model. Auto mode can: it runs a subagent whose calls it cannot
    check on the parent's model. A mode outside KNOWN_MODES, or no event at all, counts as possibly auto, so without a
    parsed input this is always True. A plain non-haiku CLAUDE_CODE_SUBAGENT_MODEL (without _FORCE) counts too,
    although Claude Code 2.1.335 lets the dispatch's own model win over it: over-denial on purpose, since the Windows
    build is not pinned. Deliberately wider than Claude Code (the coordinator flag counts even outside coordinator
    mode): it fails closed. The model variables go to is_haiku() raw, so padding or a look-alike is not haiku."""
    def set_model(name):                 # set to anything but a haiku id (inherit included)
        raw = env.get(name)
        return bool(str(raw or "").strip(" \t")) and not is_haiku(raw)
    mode = event.get("permission_mode") if isinstance(event, dict) else None
    return bool(not (isinstance(mode, str) and mode.strip(" \t").lower() in KNOWN_MODES)
                or set_model("CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL")             # drops the param in a workflow run
                or env_on(env, "CLAUDE_CODE_COORDINATOR_FORCE_WORKER_INHERIT_MODEL")   # coordinator mode: the parent's model
                or env_on(env, "CLAUDE_CODE_SUBAGENT_MODEL_FORCE")                  # the model param is dropped
                or set_model("CLAUDE_CODE_SUBAGENT_MODEL")
                or set_model("ANTHROPIC_DEFAULT_HAIKU_MODEL"))                  # remaps the haiku alias itself


def norm_kind(kind):
    r"""As Claude Code 2.1.335 compares agent types (its PM(): NFKC, then lower-case, then [\p{White_Space}\p{Pd}_]
    removed). The result depends on this Python's Unicode tables, which can be older than Claude Code's ICU; that is why
    never_on_haiku treats any non-ASCII name as matching rather than relying on this for one."""
    import unicodedata
    s = unicodedata.normalize("NFKC", str(kind)).lower()
    return "".join(c for c in s if not (c.isspace() or c == "_" or unicodedata.category(c) == "Pd"))


def never_on_haiku(kind):
    """True when the name, or any colon-separated part of it ("plugin:name"), is in NEVER_ON_HAIKU, and for any name
    that is not ASCII (fail closed: a character this Python's Unicode data does not know may still fold, in Claude
    Code, onto a blocked name; a fullwidth colon is caught here too). Past that check the name is ASCII."""
    name = str(kind)
    if not name.isascii():
        return True
    banned = {norm_kind(k) for k in NEVER_ON_HAIKU}
    return any(norm_kind(part) in banned for part in [name] + name.split(":"))


def is_app_session(env):
    return env.get("CLAUDE_CODE_ENTRYPOINT") in APP_ENTRYPOINTS


def override_state(now=None):
    """('active', None), ('expired', its expiry time), ('future', its mtime), ('notfile', None) or ('absent', None)."""
    import time
    if not os.path.isabs(OVERRIDE_FILE):   # C:/... is relative off Windows: a file at that path inside a project is no override
        return "absent", None
    import stat
    try:
        st = os.stat(OVERRIDE_FILE)
    except OSError:
        return "absent", None
    if not stat.S_ISREG(st.st_mode):   # a directory's mtime moves whenever a child changes: only a file is the owner's marker
        return "notfile", None         # reported in the deny, never read as "no override" (rule 10c)
    mtime = st.st_mtime
    now = now or time.time()
    if now - mtime < -60:              # more than a minute in the future: never live
        return "future", mtime
    return ("active", None) if now - mtime < OVERRIDE_TTL else ("expired", mtime + OVERRIDE_TTL)


MARKER_NOTED = ("expired", "future", "notfile")   # marker states a deny names, so they never read as "no override"


def fmt_time(t):
    """Local time for a message; the raw epoch when the platform cannot format it (Windows localtime refuses dates far
    in the future or before 1970), so a message about the marker never turns into an internal error."""
    import time
    try:
        return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(t))
    except (OSError, OverflowError, ValueError):
        return "epoch %s" % t


def expired_note(expired_at, why, state="expired"):
    fmt = fmt_time
    if state == "notfile":
        return ("The owner's override %s exists but is not a file (a folder, perhaps), so it is not honoured. Only the owner "
                "can replace it with a file; do not touch it yourself. %s" % (OVERRIDE_FILE, why))
    if state == "future":
        return ("The owner's override %s is dated %s, in the future (a clock problem), so it is not honoured now. Unless "
                "it is removed or rewritten, it WILL count as live from %s to %s. Only the owner can fix it; do not touch "
                "it yourself. %s" % (OVERRIDE_FILE, fmt(expired_at), fmt(expired_at - 60), fmt(expired_at + OVERRIDE_TTL), why))
    return ("The owner's override %s EXPIRED at %s and is no longer honoured. Only the owner can create it again; "
            "do not create it yourself. %s" % (OVERRIDE_FILE, fmt(expired_at), why))


def parse_event(raw):
    """The parsed hook input when it is a JSON object, else None (for the log only, never for the decision)."""
    import json
    try:
        event = json.loads(raw)
    except Exception:                  # ValueError, and RecursionError on absurdly deep input: logging must not fail
        return None
    return event if isinstance(event, dict) else None


def decide(env, raw, now=None, marker=None):
    """(allowed, reason, readable). Pure apart from reading the override marker; marker is an override_state() result
    the caller already holds, so the decision and the caller's log row come from one read."""
    import json
    if not is_app_session(env):
        return True, "not an app session", True
    state, expired_at = override_state(now) if marker is None else marker
    if state == "active":              # the owner's switch works even on a payload change or an unreadable input
        try:
            plain = decide(env, raw, now, marker=("absent", None))
            if plain[0]:
                return plain       # allowed without the switch: not logged as an override, so the trail shows only real uses
        except Exception:
            pass
        return True, "owner override %s is active" % OVERRIDE_FILE, True
    try:
        event = json.loads(raw)
        tool_input = event["tool_input"]
        if not isinstance(tool_input, dict):
            raise TypeError("tool_input is not an object")
        kind = tool_input.get("subagent_type") or "general-purpose"   # the Agent tool's own default
        asked_haiku = is_haiku(tool_input.get("model"))
        haiku = asked_haiku and not haiku_ignored(env, event)
        allowed = kind in READ_ONLY or (haiku and not never_on_haiku(kind))
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        readable, why = False, "the hook input could not be read (%s), so the dispatch is refused. %s" % (exc, remedy(None))
    else:
        if allowed:
            return True, "read-only agent type, or model haiku for an agent allowed on haiku", True
        readable = True
        haiku_was_why = asked_haiku and haiku_ignored(env, event) and not never_on_haiku(kind)   # the note only where it decided
        shown = kind if len(str(kind)) <= 200 else str(kind)[:200] + "..."      # a hostile 100 KB name is not echoed whole
        why = "This desktop-app session may not dispatch a %r subagent (rule 3e: agentic work runs in the terminal). %s%s" % (
            shown, HAIKU_OFF_NOTE if haiku_was_why else "", remedy(None) if never_on_haiku(kind) else remedy(env, event))
    if state in MARKER_NOTED:
        why = expired_note(expired_at, why, state)
    return False, why, readable


def on_internal_error(exc, now=None):
    """(allowed, message) after an uncaught error in an app session: the owner's switch still applies, and an expired one is named."""
    state, expired_at = override_state(now)
    if state == "active":
        return True, None
    why = "internal error (%s: %s); the dispatch is refused. %s" % (type(exc).__name__, exc, remedy(None))
    return False, expired_note(expired_at, why, state) if state in MARKER_NOTED else why


def capped(value, limit=200):
    """A logged field, cut to `limit` characters so a hostile 100 KB value cannot bloat or tear a log row."""
    if value is None or isinstance(value, (bool, float)):
        return value
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def log_deny(event, env, now=None, reason=None):
    import json
    import time
    tool_input = (event or {}).get("tool_input") if isinstance(event, dict) else None
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    line = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now or time.time())),
            "session_id": capped((event or {}).get("session_id")) if isinstance(event, dict) else None,
            "cwd": capped((event or {}).get("cwd")) if isinstance(event, dict) else None,
            "subagent_type": capped(tool_input.get("subagent_type")), "model": capped(tool_input.get("model")),
            "entrypoint": env.get("CLAUDE_CODE_ENTRYPOINT"), "reason": reason}
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except OSError:
        pass


def note_entrypoint(env):
    """Record each distinct CLAUDE_CODE_ENTRYPOINT once. Never raises: it must not turn an allow into a deny."""
    # An ordinary CLI marker may already exist. Record this combination separately, without storing
    # any environment or session data. A failed signal must not suppress the normal inventory either.
    try:
        if (env.get("CLAUDE_CODE_ENTRYPOINT") in ("cli", "sdk-cli") and env.get("TERM_PROGRAM") == "claude-desktop"
                and os.path.isabs(SEEN_DIR)):
            signal = os.path.join(SEEN_DIR, "desktop-cli.signal")
            if not os.path.exists(signal):
                os.makedirs(SEEN_DIR, exist_ok=True)
                with open(signal, "xb"):
                    pass
    except Exception:
        pass
    try:
        import zlib                        # built in: no import cost worth measuring
        value = env.get("CLAUDE_CODE_ENTRYPOINT") or "(unset)"
        # The readable part is lower-cased and cut short; a checksum of the EXACT value keeps a case-only or
        # punctuation-only rename distinct on a case-insensitive filesystem. The file's content is the exact value.
        name = "".join(c if c.isalnum() or c in "-_" else "_" for c in value.lower())[:40] + "-%08x" % \
            zlib.crc32(value.encode("utf-8", "replace"))
        path = os.path.join(SEEN_DIR, name)
        if os.path.exists(path):
            return
        os.makedirs(SEEN_DIR, exist_ok=True)
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(value + "\n")
    except Exception:
        pass


def deny(msg):
    # Bytes, not print(): under `py -I` the console codec can be cp1255, and a failed encode must not become an allow.
    # A stderr that cannot be written (closed, broken) still denies: exit 2 must not depend on the message reaching anyone.
    try:
        sys.stderr.buffer.write(("[BLOCKED] APP SUBAGENT GUARD: " + msg + "\n").encode("utf-8", "replace"))
        sys.stderr.flush()
    except Exception:
        try:                           # else the unflushed buffer fails again at exit and Python exits 120, not 2
            sys.stderr = open(os.devnull, "w")
        except Exception:
            pass
    return 2


_LAST_RAW = None                       # the input main() read, so run() can log what an internal error let through


def main(env=None, stdin=None):
    global _LAST_RAW
    _LAST_RAW = None
    env = os.environ if env is None else env
    note_entrypoint(env)
    if not is_app_session(env):
        # Not ours to judge, so never parsed; but drained, because Claude Code writes the whole input to the pipe and a
        # hook that exits before a large input (over ~64 KB) is fully written makes the write fail with EPIPE, which
        # onFailure "block" would turn into a blocked dispatch in a terminal session.
        try:
            src = sys.stdin if stdin is None else stdin
            if not (hasattr(src, "isatty") and src.isatty()):     # a hand run at a console: nothing to drain
                (src.buffer if stdin is None else src).read()
        except Exception:
            pass
        return 0
    raw = _LAST_RAW = (sys.stdin.buffer if stdin is None else stdin).read().decode("utf-8", "replace")
    marker = override_state()
    allowed, why, readable = decide(env, raw, marker=marker)
    if allowed:
        if why.startswith("owner override"):
            log_deny(parse_event(raw), env, reason="allowed by owner override")
        return 0
    reason = "denied" if readable else "unreadable input"
    log_deny(parse_event(raw), env,
             reason=reason + ({"expired": "; override expired", "future": "; override future-dated", "notfile": "; override not a file"}.get(marker[0], "")))
    return deny(why)


def selftest():
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="app-subagent-guard-")
    try:
        return _selftest(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _selftest(tmp):
    import io
    import json
    import time
    global OVERRIDE_FILE, LOG_FILE, SEEN_DIR
    OVERRIDE_FILE, LOG_FILE = os.path.join(tmp, "ALLOW-APP-SUBAGENT"), os.path.join(tmp, "log", "denies.jsonl")
    SEEN_DIR = os.path.join(tmp, "log", "entrypoints-seen")
    app, cli, review = {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, {"CLAUDE_CODE_ENTRYPOINT": "cli"}, \
        {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "MERGE_PR_SESSION": "1"}

    def ev(**ti):
        return json.dumps({"session_id": "S1", "cwd": "C:/x", "tool_name": "Agent", "permission_mode": "bypassPermissions",
                           "tool_input": dict(prompt="p", **ti)})

    fails = []

    def check(name, got, want):
        if got != want:
            fails.append(name)
        # Escaped to ASCII: a Windows pipe or file may use a legacy code page that cannot encode the Unicode fixtures.
        name = name.encode("ascii", "backslashreplace").decode("ascii")
        print("%s  %s%s" % ("ok  " if got == want else "FAIL", name, "" if got == want else " got=%a" % (got,)))

    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        try:
            with open(__file__, "rb") as fh:             # bytes: honours a BOM or coding cookie as Python does
                compile(fh.read(), __file__, "exec")
            compiled = True
        except SyntaxError:
            compiled = False
    check("the script compiles with warnings as errors (a stray escape would print before every deny)", compiled, True)
    check("app + general-purpose -> deny", decide(app, ev(subagent_type="general-purpose"))[0], False)
    check("app + no subagent_type (defaults to general-purpose) -> deny", decide(app, ev())[0], False)
    check("app + implementer -> deny", decide(app, ev(subagent_type="implementer", model="sonnet"))[0], False)
    check("app + fork -> deny", decide(app, ev(subagent_type="fork"))[0], False)
    check("app + Explore -> allow", decide(app, ev(subagent_type="Explore"))[0], True)
    check("app + migration-reviewer (authoring step, terminal) -> deny", decide(app, ev(subagent_type="migration-reviewer"))[0], False)
    check("app + security-reviewer (authoring step, terminal) -> deny", decide(app, ev(subagent_type="security-reviewer"))[0], False)
    check("app + pr-review-readonly-xhigh -> allow", decide(app, ev(subagent_type="pr-review-readonly-xhigh"))[0], True)
    check("app + explore (wrong case) -> deny", decide(app, ev(subagent_type="explore"))[0], False)
    check("app + model haiku -> allow", decide(app, ev(subagent_type="general-purpose", model="haiku"))[0], True)
    check("app + model Haiku (case) -> allow", decide(app, ev(model="Haiku"))[0], True)
    for r in sorted(NEVER_ON_HAIKU) + ["Migration-Reviewer ", "security reviewer", "Edge_Function_Reviewer", "Implementer",
                                       "hameishiv:migration-reviewer", "migration-reviewer:", "implementer:x", "a:b:fork",
                                       "migrationreviewer", "Security\u2014Reviewer", "edge - function_reviewer",
                                       "i18nchecker", "x:securityreviewer", "\uff49mplementer", "\U0001CCDEmplementer",
                                       "migration\U00010D6Ereviewer", "hameishiv\uff1amigration-reviewer", "caf\u00e9"]:
        check("app + %s on haiku -> deny (no downgrade)" % r, decide(app, ev(subagent_type=r, model="haiku"))[0], False)
    check("terminal (cli) -> allow", decide(cli, ev(subagent_type="general-purpose"))[0], True)
    for ep in ("claude-desktop-3p", "local-agent", "local_agent"):
        check("app entrypoint %s + general-purpose -> deny" % ep, decide({"CLAUDE_CODE_ENTRYPOINT": ep}, ev())[0], False)
    inherit = dict(app, CLAUDE_CODE_COORDINATOR_FORCE_WORKER_INHERIT_MODEL="1")
    ok, why, _ = decide(inherit, ev(model="haiku"))
    check("app + haiku while the model param is ignored -> deny, says why", (ok, "does not apply" in why), (False, True))
    check("app + haiku with the inherit flag set to 0 -> allow",
          decide(dict(app, CLAUDE_CODE_COORDINATOR_FORCE_WORKER_INHERIT_MODEL="0"), ev(model="haiku"))[0], True)
    for extra in ({"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1"}, {"CLAUDE_CODE_SUBAGENT_MODEL": "opus"}):
        check("app + haiku with %s -> deny" % sorted(extra), decide(dict(app, **extra), ev(model="haiku"))[0], False)
    check("app + haiku with CLAUDE_CODE_SUBAGENT_MODEL=haiku -> allow",
          decide(dict(app, CLAUDE_CODE_SUBAGENT_MODEL="haiku"), ev(model="haiku"))[0], True)
    for v, on in (("1", True), ("true", True), ("2", True), ("enabled", True), ("0", False), ("false", False),
                  ("No", False), (" off ", False), ("", False)):
        check("env_on(%r)" % v, env_on({"X": v}, "X"), on)
    for extra, ignored in (({"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "0"}, False), ({"CLAUDE_CODE_SUBAGENT_MODEL": "inherit"}, True),
                           ({"CLAUDE_CODE_SUBAGENT_MODEL": " Haiku "}, False),
                           ({"CLAUDE_CODE_SUBAGENT_MODEL": "claude-haiku-4-5"}, False),
                           ({"CLAUDE_CODE_SUBAGENT_MODEL": "claude-3-5-haiku-20241022"}, False),
                           ({"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"}, True), ({"CLAUDE_CODE_SUBAGENT_MODEL": "haikus"}, True),
                           ({"CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1"}, True),
                           ({"ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-opus-4-1"}, True),
                           ({"ANTHROPIC_DEFAULT_HAIKU_MODEL": "us.anthropic.claude-haiku-4-5-20251001-v1:0"}, False),
                           ({"ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-4-5@20251001"}, False),
                           ({"ANTHROPIC_DEFAULT_HAIKU_MODEL": " "}, False),
                           ({"CLAUDE_CODE_COORDINATOR_FORCE_WORKER_INHERIT_MODEL": "yes"}, True)):
        env = dict(app, **extra)
        ok, why, _ = decide(env, ev(model="haiku"))
        check("haiku with %s: denied, note, no haiku clause" % sorted(extra.items()),
              (ok, "does not apply" in why, HAIKU_CLAUSE in why), (not ignored, ignored, False))
    for m in ("claude-3-5-haiku-20241022", "claude-haiku-4-5", "HAIKU", "claude-3-haiku:beta", " haiku ",
              "us.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5@20251001", "claude-3.5-haiku",
              "anthropic/claude-3.5-haiku", "anthropic/claude-haiku-4.5", "claude-haiku-4-5-latest",
              "apac.anthropic.claude-haiku-4-5-20251001-v1:0", "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
              "us-gov.anthropic.claude-haiku-4-5-20251001-v1:0", "global.anthropic.claude-haiku-4-5-20251001-v1:0",
              "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-5-haiku-20241022-v1:0",
              "ARN:AWS:BEDROCK:US-EAST-1:123456789012:INFERENCE-PROFILE/US.ANTHROPIC.CLAUDE-HAIKU-4-5-20251001-V1:0",
              "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"):
        check("app + model %s -> allow" % m, decide(app, ev(model=m))[0], True)
    def ev_mode(mode, **kw):
        e = json.loads(ev(**kw))
        e["permission_mode"] = mode
        return json.dumps(e)
    ok, why, _ = decide(app, ev_mode("auto", model="haiku"))
    check("auto permission mode: haiku denied, note, no haiku clause", (ok, "permission mode that is auto" in why, HAIKU_CLAUSE in why),
          (False, True, False))
    for mode in (None, 1, "", "  ", "newmode"):
        e = json.loads(ev(model="haiku"))
        if mode is None:
            del e["permission_mode"]
        else:
            e["permission_mode"] = mode
        check("permission_mode %r: may be auto -> haiku denied" % mode, decide(app, json.dumps(e))[0], False)
    check("bypassPermissions mode: haiku allowed", decide(app, ev_mode("bypassPermissions", model="haiku"))[0], True)
    for wf, ok_ in (("opus", False), ("inherit", False), ("claude-haiku-4-5", True), ("", True)):
        check("CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL=%r: haiku allowed=%s" % (wf, ok_),
              decide(dict(app, CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL=wf), ev(model="haiku"))[0], ok_)
    for m in ("sonnet-haiku", "opus-4-haiku", "haikus", "claude-haikuish", "sonnet", "claude-sonnet-4-haiku", "my.haiku-x/y",
              "opus/haiku", "litellm/haiku", "claude-opus-4-1/haiku", "x/haiku-opus", "haiku:opus", "haiku:",
              "haiku-sonnet-4-5", "claude-haiku-opus-4", "arn:aws:bedrock:us-east-1:1:application-inference-profile/abc123",
              "anthropic/haiku", "us.haiku", "haiku 5", "haiku.5", "claude haiku", "claude_haiku_4_5", "haiku 4.5",
              "haiku-\u0664", "hai\u212au", "claude-\u0663-haiku", "claude-haiku-\uff14\uff15"):
        check("app + model %s -> deny (not a haiku id)" % m, decide(app, ev(model=m))[0], False)
    forced = dict(app, CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1")
    for sub, model in (("general-purpose", "opus"), ("general-purpose", None), ("implementer", "haiku")):
        ok, why, _ = decide(forced, ev(subagent_type=sub, model=model) if model else ev(subagent_type=sub))
        check("forced: %s on %s -> deny without the haiku note or clause" % (sub, model),
              (ok, "does not apply" in why, HAIKU_CLAUSE in why), (False, False, False))
    ok, why, _ = decide(app, ev(subagent_type="general-purpose"))
    check("no flag: deny names the haiku clause, no note", (ok, "does not apply" in why, HAIKU_CLAUSE in why), (False, False, True))
    check("internal error: never offers haiku (auto mode cannot be seen)", HAIKU_CLAUSE in on_internal_error(ValueError("x"))[1], False)
    ok, why, _ = decide(app, ev(subagent_type="implementer"))
    check("deny for a type denied on haiku: no haiku clause", (ok, HAIKU_CLAUSE in why), (False, False))
    ok, why, _ = decide(app, ev(subagent_type="x" * 100000))
    check("a huge subagent_type is not echoed whole", (ok, len(why) < 5000), (False, True))
    import time as _tt
    t0 = _tt.time()
    is_haiku("claude-haiku" + "-1" * 50000 + "x")
    is_haiku("us.anthropic.claude-" + "1-" * 50000 + "x")
    is_haiku("claude-haiku" + "-latest" * 15000 + ":")
    check("is_haiku is linear on a 100 KB hostile input", _tt.time() - t0 < 5.0, True)
    for m in ("\u00a0haiku", "haiku\u3000", "\x1fhaiku", "haiku\n"):
        check("is_haiku(%r) -> False (only ASCII blanks are trimmed)" % m, is_haiku(m), False)
    check("logged fields are capped", (len(capped("x" * 100000)), capped(None), capped(["a"]), capped(7)), (203, None, "['a']", "7"))
    for mode in ("default", "acceptEdits", "plan", "dontAsk", "bypassPermissions"):
        e = json.loads(ev(model="haiku"))
        e["permission_mode"] = mode
        check("permission_mode %s: haiku allowed" % mode, decide(app, json.dumps(e))[0], True)
    for var in ("CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        for v in ("\u00a0haiku", "haiku\n", "\x1fhaiku", "haiku\u3000", "HAI\u212aU"):
            check("%s=%r: not haiku, exception off" % (var, v), decide(dict(app, **{var: v}), ev(model="haiku"))[0], False)
        check("%s=' haiku ': haiku, exception on" % var, decide(dict(app, **{var: " haiku "}), ev(model="haiku"))[0], True)
    check("fmt_time falls back on an unformattable time", (fmt_time(float("inf")).startswith("epoch"),
                                                           fmt_time(float("nan")).startswith("epoch")), (True, True))
    check("unreadable input in a plain app session: no haiku clause", HAIKU_CLAUSE in decide(app, "{not json")[1], False)
    for extra in ({"ANTHROPIC_DEFAULT_HAIKU_MODEL": "litellm/haiku"}, {"CLAUDE_CODE_SUBAGENT_MODEL": "claude-opus-4-1/haiku"},
                  {"CLAUDE_CODE_SUBAGENT_MODEL": "haiku:opus"}):
        check("haiku with %s -> deny (alias is not a haiku id)" % sorted(extra.items()),
              decide(dict(app, **extra), ev(model="haiku"))[0], False)
    check("decide uses the marker state it is given (one read for decision and log)",
          decide(app, ev(), marker=("active", None))[0], True)
    import time as _t
    real_lt = _t.localtime

    def bad_localtime(t=None):
        raise OSError(22, "Invalid argument")
    _t.localtime = bad_localtime
    try:
        ok, why, _ = decide(app, ev(), marker=("future", 1e15))
    finally:
        _t.localtime = real_lt
    check("an unformattable marker time still names the future-dated marker", (ok, "in the future" in why, "epoch" in why),
          (False, True, True))
    check("decide names an expired marker it is given", "EXPIRED" in decide(app, ev(), marker=("expired", 0.0))[1], True)
    check("unreadable input: never offers haiku", HAIKU_CLAUSE in decide(forced, "{not json")[1], False)
    check("no entrypoint at all -> allow", decide({}, ev(subagent_type="general-purpose"))[0], True)
    check("app + MERGE_PR_SESSION=1 -> deny (no exemption)", decide(review, ev(subagent_type="general-purpose"))[0], False)
    check("app + migrationreviewer (no haiku) -> deny", decide(app, ev(subagent_type="migrationreviewer"))[0], False)
    check("app + malformed JSON -> deny", decide(app, "{not json")[0], False)
    check("app + no tool_input -> deny", decide(app, json.dumps({"tool_name": "Agent"}))[0], False)
    check("app + tool_input not an object -> deny", decide(app, json.dumps({"tool_input": "x"}))[0], False)
    check("terminal + malformed JSON -> allow (not ours)", decide(cli, "{not json")[0], True)
    open(OVERRIDE_FILE, "w").close()
    check("valid override marker -> allow", decide(app, ev(subagent_type="general-purpose"))[0], True)
    check("valid override marker + malformed input -> allow (owner's switch)", decide(app, "{not json")[0], True)
    future = time.time() + 3600
    os.utime(OVERRIDE_FILE, (future, future))
    ok, why, _ = decide(app, ev(subagent_type="general-purpose"))
    check("marker dated an hour in the future -> not live, deny, says when it would go live",
          (ok, "in the future" in why and "WILL count as live" in why), (False, True))
    old = time.time() - OVERRIDE_TTL - 60
    os.utime(OVERRIDE_FILE, (old, old))
    check("expired marker + malformed input -> deny, says EXPIRED", (lambda r: (r[0], "EXPIRED" in r[1]))(decide(app, "x")), (False, True))
    ok, why, _ = decide(app, ev(subagent_type="general-purpose"))
    check("expired marker -> deny", ok, False)
    check("expired marker message says EXPIRED", "EXPIRED" in why and "do not create it yourself" in why, True)
    os.remove(OVERRIDE_FILE)
    check("deny message points at launch-session.py --help", "launch-session.py" in why and "--help" in why, True)
    check("deny message routes a merge review to merge_pr_launcher.py", "merge_pr_launcher.py" in why, True)
    check("deny message forbids a haiku downgrade of a required review", "never re-dispatched on haiku" in why, True)
    check("deny message forbids re-dispatching a denied dispatch on haiku", "never re-dispatched on" in why and "get past this guard" in why, True)
    log_deny(json.loads(ev(subagent_type="general-purpose", model="opus")), app)
    with open(LOG_FILE, encoding="utf-8") as fh:
        rec = json.loads(fh.readline())
    check("deny log line has the fields", (rec["session_id"], rec["cwd"], rec["subagent_type"], rec["model"], bool(rec["time"])),
          ("S1", "C:/x", "general-purpose", "opus", True))
    boom = RuntimeError("boom")
    check("internal error, no marker -> deny", on_internal_error(boom)[0], False)
    open(OVERRIDE_FILE, "w").close()
    check("internal error, active marker -> allow", on_internal_error(boom)[0], True)
    os.utime(OVERRIDE_FILE, (old, old))
    ok, why = on_internal_error(boom)
    check("internal error, expired marker -> deny, says EXPIRED", (ok, "EXPIRED" in why and "internal error" in why), (False, True))
    os.remove(OVERRIDE_FILE)
    log_deny(None, app, reason="internal error")
    with open(LOG_FILE, encoding="utf-8") as fh:
        rec = fh.readlines()[-1]
    check("internal-error deny logs its reason", json.loads(rec)["reason"], "internal error")
    global main
    real_main, codes = main, []

    def boom_main(env=None, stdin=None):
        raise RuntimeError("boom")
    main = boom_main
    for marker in ("none", "active", "expired"):
        if marker != "none":
            open(OVERRIDE_FILE, "w").close()
        if marker == "expired":
            os.utime(OVERRIDE_FILE, (old, old))
        try:
            run()
        except SystemExit as e:
            codes.append(e.code)
        if marker != "none":
            os.remove(OVERRIDE_FILE)
        if marker == "active":
            with open(LOG_FILE, encoding="utf-8") as fh:
                active_reason = json.loads(fh.readlines()[-1])["reason"]
    main = real_main
    check("run(): internal error exits 2 / 0 / 2 for no / active / expired marker", codes, [2, 0, 2])
    check("run(): internal error under a live marker is still logged", active_reason, "allowed by owner override; internal error")
    # The real entry point, end to end: main() through run(), with an injected env and stdin.
    class Drain(object):
        """Stands in for stdin outside the app: records that it was drained; a raising one must still allow."""
        def __init__(self, fail=False):
            self.fail, self.drained = fail, False

        def read(self):
            self.drained = True
            if self.fail:
                raise OSError("broken pipe")
            return b"{not json, and never parsed"

    def via_run(env, payload):
        try:
            run(env, payload if isinstance(payload, Drain) else io.BytesIO(payload.encode("utf-8")))
        except SystemExit as e:
            return e.code
        return None

    def last_log():
        with open(LOG_FILE, encoding="utf-8") as fh:
            return json.loads(fh.readlines()[-1])
    check("main: app + general-purpose -> exit 2", via_run(app, ev(subagent_type="general-purpose")), 2)
    check("main: deny logged with reason denied and the session id", (last_log()["reason"], last_log()["session_id"]), ("denied", "S1"))
    check("main: app + Explore -> exit 0", via_run(app, ev(subagent_type="Explore")), 0)
    check("main: app + implementer on haiku -> exit 2", via_run(app, ev(subagent_type="implementer", model="haiku")), 2)
    d = Drain()
    check("main: cli -> exit 0, stdin drained but not parsed", (via_run(cli, d), d.drained), (0, True))
    check("main: app + MERGE_PR_SESSION=1 -> exit 2", via_run(review, ev(subagent_type="general-purpose")), 2)
    check("main: cli + stdin read fails -> exit 0", via_run(cli, Drain(fail=True)), 0)

    class Console(Drain):
        def isatty(self):
            return True
    c = Console(fail=True)
    check("main: cli at a console -> exit 0, stdin not read", (via_run(cli, c), c.drained), (0, False))
    via_run(app, ev(subagent_type="implementer"))
    via_run(cli, Drain())
    check("main: _LAST_RAW is reset on every call", _LAST_RAW, None)
    check("main: app + malformed JSON -> exit 2", via_run(app, "{not json"), 2)
    check("main: malformed input logged as unreadable input", last_log()["reason"], "unreadable input")
    bad_shape = json.dumps({"session_id": "S2", "cwd": "C:/y", "tool_input": "x"})
    check("main: app + tool_input not an object -> exit 2", via_run(app, bad_shape), 2)
    check("main: bad-shape deny keeps session id and cwd", (last_log()["reason"], last_log()["session_id"], last_log()["cwd"]),
          ("unreadable input", "S2", "C:/y"))
    open(OVERRIDE_FILE, "w").close()
    check("main: live override -> exit 0", via_run(app, ev(subagent_type="implementer")), 0)
    check("main: override allow is logged (the trail)", (last_log()["reason"], last_log()["subagent_type"]),
          ("allowed by owner override", "implementer"))
    deep = '{"tool_input": ' + "[" * 100000 + "]" * 100000 + "}"
    check("main: live override + absurdly deep input -> exit 0, still logged",
          (via_run(app, deep), last_log()["reason"]), (0, "allowed by owner override"))
    with open(LOG_FILE, encoding="utf-8") as fh:
        before = len(fh.readlines())
    code = via_run(app, ev(subagent_type="Explore"))
    with open(LOG_FILE, encoding="utf-8") as fh:
        after = len(fh.readlines())
    check("main: live override + a dispatch allowed anyway -> exit 0, not logged as an override", (code, after - before), (0, 0))
    future = time.time() + 3600
    os.utime(OVERRIDE_FILE, (future, future))
    check("main: future-dated override -> exit 2, logged as future-dated", (via_run(app, ev()), last_log()["reason"]),
          (2, "denied; override future-dated"))
    os.utime(OVERRIDE_FILE, (old, old))
    check("main: expired override + absurdly deep input -> exit 2, unreadable",
          (via_run(app, deep), last_log()["reason"]), (2, "unreadable input; override expired"))
    check("main: expired override -> exit 2, logged as expired", (via_run(app, ev()), last_log()["reason"]), (2, "denied; override expired"))
    os.remove(OVERRIDE_FILE)
    saved_env = dict(os.environ)
    os.environ.clear()
    os.environ.update(app)
    try:
        check("run(None, stdin) uses os.environ and the given stdin -> exit 2", via_run(None, ev(subagent_type="implementer")), 2)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    real_decide = decide

    def boom_decide(env, raw, now=None, marker=None):
        raise RuntimeError("boom")
    globals()["decide"] = boom_decide
    open(OVERRIDE_FILE, "w").close()
    try:
        code = via_run(app, ev(subagent_type="implementer", model="opus"))
    finally:
        globals()["decide"] = real_decide
        os.remove(OVERRIDE_FILE)
    check("internal error under a live marker logs what it let through", (code, last_log()["reason"], last_log()["subagent_type"]),
          (0, "allowed by owner override; internal error", "implementer"))
    globals()["decide"] = boom_decide
    real_err = sys.stderr

    class Err2:
        buffer = io.BytesIO()

        def flush(self):
            pass
    sys.stderr = Err2()
    try:
        boom_code = via_run(app, ev())
    finally:
        globals()["decide"] = real_decide
        sys.stderr = real_err
    check("internal error from decide itself -> deny naming it", (boom_code, "boom" in Err2.buffer.getvalue().decode()), (2, True))

    reads, real_state = [], override_state
    globals()["override_state"] = lambda now=None: reads.append(1) or real_state(now)
    try:
        via_run(app, ev())
    finally:
        globals()["override_state"] = real_state
    check("main reads the override marker once per dispatch", len(reads), 1)

    class Err:
        buffer = io.BytesIO()

        def flush(self):
            pass

    def boom(*a, **k):
        raise RuntimeError("boom")
    real_main, real_oie, real_err = main, on_internal_error, sys.stderr
    globals()["main"], globals()["on_internal_error"], sys.stderr = boom, boom, Err()
    try:
        code = via_run(dict(app, CLAUDE_CODE_SUBAGENT_MODEL_FORCE="1"), ev(model="haiku"))
        out = Err.buffer.getvalue().decode("utf-8")
    finally:
        globals()["main"], globals()["on_internal_error"], sys.stderr = real_main, real_oie, real_err
    check("run last resort in a forced session: deny without the haiku clause", (code, HAIKU_CLAUSE in out, "boom" in out),
          (2, False, True))
    note_entrypoint({"CLAUDE_CODE_ENTRYPOINT": "Claude-Desktop"})
    note_entrypoint(review)
    seen = []
    for f in os.listdir(SEEN_DIR):
        with open(os.path.join(SEEN_DIR, f), encoding="utf-8") as fh:
            seen.append(fh.read().strip())
    check("entrypoint values recorded once each, a case-only rename separately", sorted(seen),
          ["Claude-Desktop", "claude-desktop", "cli"])
    names = [f.lower() for f in os.listdir(SEEN_DIR)]
    check("seen-file names stay distinct on a case-insensitive filesystem", len(set(names)), 3)
    blocker = os.path.join(tmp, "blocker")
    open(blocker, "w").close()
    LOG_FILE = os.path.join(blocker, "nope", "denies.jsonl")             # unwritable: a directory under a regular file
    SEEN_DIR = os.path.join(blocker, "nope", "entrypoints-seen")
    log_deny(None, app)                                                  # must not raise
    note_entrypoint({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})               # must not raise
    check("unwritable log does not raise", True, True)
    check("main: cli with an unwritable state dir -> exit 0", via_run(cli, Drain()), 0)

    class BrokenErr:                                                     # a closed or broken stderr
        class buffer:
            @staticmethod
            def write(_):
                raise OSError("stderr closed")
        @staticmethod
        def flush():
            raise OSError("stderr closed")
    real_err, sys.stderr = sys.stderr, BrokenErr()
    try:
        got = deny("x")
    finally:
        sys.stderr = real_err
    check("deny with an unwritable stderr still returns 2", got, 2)

    # The whole process, with stderr a pipe whose reader has gone: the exit status must still be 2.
    import subprocess
    real_marker = "C:/Dev/Temp/ALLOW-APP-SUBAGENT"
    if os.path.isabs(real_marker) and os.path.exists(real_marker):
        print("skip  process exit with a broken stderr pipe (the real owner marker exists)")
    else:
        r_fd, w_fd = os.pipe()
        os.close(r_fd)
        child_env = dict(os.environ, CLAUDE_CODE_ENTRYPOINT="claude-desktop", HOME=tmp, USERPROFILE=tmp)
        child_env.pop("MERGE_PR_SESSION", None)
        try:
            proc = subprocess.run([sys.executable, "-I", os.path.abspath(__file__)], cwd=tmp, env=child_env, stderr=w_fd,
                                  stdout=subprocess.DEVNULL, timeout=60,
                                  input=json.dumps({"tool_input": {"subagent_type": "general-purpose"}}).encode())
            rc = proc.returncode
        finally:
            os.close(w_fd)
        check("process exit with a broken stderr pipe -> 2", rc, 2)

    saved, cwd = OVERRIDE_FILE, os.getcwd()
    try:
        os.chdir(tmp)
        OVERRIDE_FILE = "rel-ALLOW-APP-SUBAGENT"                          # what C:/... is off Windows
        open(OVERRIDE_FILE, "w").close()
        check("a relative override path is never live", override_state()[0], "absent")
        os.remove(OVERRIDE_FILE)
        OVERRIDE_FILE = os.path.join(tmp, "marker-as-dir")
        os.mkdir(OVERRIDE_FILE)
        check("a directory at the override path is never live, and is reported", override_state()[0], "notfile")
        check("decide names a marker that is not a file", "not a file" in decide(app, ev())[1], True)
        os.rmdir(OVERRIDE_FILE)
    finally:
        OVERRIDE_FILE = saved
        os.chdir(cwd)
    print("%d failed" % len(fails) if fails else "all passed")
    return 1 if fails else 0


def run(env=None, stdin=None):
    try:
        sys.exit(main(env, stdin))
    except Exception as exc:          # fail closed: reached only in an app session (note_entrypoint never raises, is_app_session cannot)
        try:
            allowed, why = on_internal_error(exc)
        except Exception:
            allowed, why = False, "internal error (%s: %s); the dispatch is refused. %s" % (
                type(exc).__name__, exc, remedy(None))
        if allowed:
            try:
                log_deny(parse_event(_LAST_RAW or ""), os.environ if env is None else env,
                         reason="allowed by owner override; internal error")
            except Exception:
                pass
            sys.exit(0)
        try:
            log_deny(parse_event(_LAST_RAW or ""), os.environ if env is None else env, reason="internal error")
        except Exception:
            pass
        sys.exit(deny(why))


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    run()
