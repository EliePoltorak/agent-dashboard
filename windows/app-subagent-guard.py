"""PreToolUse hook on the Agent tool: a desktop-app session may not dispatch working subagents.

The owner's rule 3e (~/.claude/CLAUDE.md): agentic work runs in a terminal session started with
`py -3 ~/.claude/scripts/launch-session.py`; only sessions that need him run in the app. This hook
enforces it. In an app session it denies every Agent dispatch except the read-only agent types in
READ_ONLY and a dispatch with model haiku (not for a required reviewer, see REQUIRED_REVIEWERS).

How an app session is told apart (measured 2026-12-02, not guessed): Claude Code sets
CLAUDE_CODE_ENTRYPOINT in the session's environment, which its hooks inherit. It is "claude-desktop" for an
app session and "cli" for a terminal one; every transcript line records the same value as
"entrypoint". launch-session.py and merge_pr_launcher.py strip CLAUDE_CODE_* before spawning,
so a terminal session started from the app gets its own "cli". A merge-pr review window
(MERGE_PR_SESSION=1) is exempt as well. Anything that is not "claude-desktop" is not an app session and is allowed.

Off switch, the owner's only (rule 10c): create C:/Dev/Temp/ALLOW-APP-SUBAGENT (any content). It
is honoured for 30 minutes from its last write, the same contract as ALLOW-HALACHA-EDIT and the
other ALLOW-* markers. An EXPIRED marker fails hard: the deny says that it expired and when, rather
than reading as "no override". A session never creates the marker itself.
Not GUARD-JUSTIFY: that contract exists so a session with no safe alternative is not left frozen.
Here the safe alternative, launch-session.py, is always open to the session alone. A justified
"ask" would just route rule-3e exceptions through one-click prompts in the app.

Every deny appends one JSON line to ~/.claude-shared/state/app-subagent-guard/denies.jsonl.
Fail-closed in an app session: malformed input or an internal error denies. A failed log
write never turns a deny into an allow. Stdlib only; it runs in milliseconds.

Self-check: python app-subagent-guard.py --selftest
"""
import os
import sys
# json and time are imported inside the functions that use them: a terminal session never pays for them.

APP_ENTRYPOINT = "claude-desktop"
# shortcut: trusts the NAME, not the definition a project ships under it (a project agent reusing one of these names passes);
# upgrade by checking the resolved definition's tools if that ever happens. Deliberately absent: migration-reviewer and
# the other hameishiv reviewers. deploy-check dispatches them while authoring, and rule 3e puts authoring in the terminal.
READ_ONLY = frozenset({"Explore", "plan-reviewer", "plan-reviewer-xhigh", "pr-review-loop",
                       "pr-review-readonly", "pr-review-readonly-xhigh", "web-fetch"})
# Required reviews: denied in the app even on haiku, so the haiku exception cannot quietly downgrade one.
# A hand-kept copy of hameishiv's reviewer roster: a NEW required reviewer must be added here. Matched case-insensitively.
REQUIRED_REVIEWERS = frozenset({"migration-reviewer", "security-reviewer", "edge-function-reviewer", "i18n-checker"})
OVERRIDE_FILE = "C:/Dev/Temp/ALLOW-APP-SUBAGENT"
OVERRIDE_TTL = 30 * 60
LOG_FILE = os.path.join(os.path.expanduser("~"), ".claude-shared", "state", "app-subagent-guard", "denies.jsonl")
REMEDY = ("Start this work in a terminal session instead: py -3 ~/.claude/scripts/launch-session.py "
          "(see its --help). Allowed here: read-only agent types (%s) and model haiku (except a required reviewer). A REQUIRED review "
          "(migration-reviewer, for one) is never skipped and never re-dispatched on haiku to get past this guard: "
          "hand it to a terminal session, or stop and tell the owner." % ", ".join(sorted(READ_ONLY)))


def is_app_session(env):
    return env.get("CLAUDE_CODE_ENTRYPOINT") == APP_ENTRYPOINT and env.get("MERGE_PR_SESSION") != "1"


def override_state(now=None):
    """'active', 'expired' (with its expiry time) or 'absent'."""
    import time
    try:
        mtime = os.path.getmtime(OVERRIDE_FILE)
    except OSError:
        return "absent", None
    return ("active", None) if (now or time.time()) - mtime < OVERRIDE_TTL else ("expired", mtime + OVERRIDE_TTL)


def expired_note(expired_at, why):
    import time
    return ("The owner's override %s EXPIRED at %s and is no longer honoured. Only the owner can create it again; "
            "do not create it yourself. %s" % (OVERRIDE_FILE, time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(expired_at)), why))


def decide(env, raw, now=None):
    """(allowed, reason, event-or-None). Pure apart from reading the override marker."""
    import json
    if not is_app_session(env):
        return True, "not an app session", None
    state, expired_at = override_state(now)
    if state == "active":              # checked before the input is parsed: the owner's switch works even on a payload change
        return True, "owner override %s is active" % OVERRIDE_FILE, None
    try:
        event = json.loads(raw)
        tool_input = event["tool_input"]
        if not isinstance(tool_input, dict):
            raise TypeError("tool_input is not an object")
        kind = tool_input.get("subagent_type") or "general-purpose"   # the Agent tool's own default
        model = str(tool_input.get("model") or "").lower()
        haiku = model == "haiku" or model.startswith("claude-haiku")
        allowed = kind in READ_ONLY or (haiku and str(kind).strip().lower() not in REQUIRED_REVIEWERS)
    except (ValueError, KeyError, TypeError) as exc:
        event, why = None, "the hook input could not be read (%s), so the dispatch is refused. %s" % (exc, REMEDY)
    else:
        if allowed:
            return True, "read-only agent type, or model haiku for a non-required agent", event
        why = "This desktop-app session may not dispatch a %r subagent (rule 3e: agentic work runs in the terminal). %s" % (kind, REMEDY)
    if state == "expired":
        why = expired_note(expired_at, why)
    return False, why, event


def on_internal_error(exc, now=None):
    """(allowed, message) after an uncaught error in an app session: the owner's switch still applies, and an expired one is named."""
    state, expired_at = override_state(now)
    if state == "active":
        return True, None
    why = "internal error (%s: %s); the dispatch is refused. %s" % (type(exc).__name__, exc, REMEDY)
    return False, expired_note(expired_at, why) if state == "expired" else why


def log_deny(event, env, now=None, reason=None):
    import json
    import time
    tool_input = (event or {}).get("tool_input") if isinstance(event, dict) else None
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    line = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now or time.time())),
            "session_id": (event or {}).get("session_id") if isinstance(event, dict) else None,
            "cwd": (event or {}).get("cwd") if isinstance(event, dict) else None,
            "subagent_type": tool_input.get("subagent_type"), "model": tool_input.get("model"),
            "entrypoint": env.get("CLAUDE_CODE_ENTRYPOINT"), "reason": reason}
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except OSError:
        pass


def deny(msg):
    # Bytes, not print(): under `py -I` the console codec can be cp1255, and a failed encode must not become an allow.
    sys.stderr.buffer.write(("[BLOCKED] APP SUBAGENT GUARD: " + msg + "\n").encode("utf-8", "replace"))
    sys.stderr.flush()
    return 2


def main():
    env = os.environ
    if not is_app_session(env):
        return 0                       # never read stdin outside the app: nothing here is ours to judge
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    allowed, why, event = decide(env, raw)
    if allowed:
        return 0
    reason = "unreadable input" if event is None else "denied"
    log_deny(event, env, reason=reason + ("; override expired" if override_state()[0] == "expired" else ""))
    return deny(why)


def selftest():
    import json
    import tempfile
    import time
    global OVERRIDE_FILE, LOG_FILE
    tmp = tempfile.mkdtemp(prefix="app-subagent-guard-")
    OVERRIDE_FILE, LOG_FILE = os.path.join(tmp, "ALLOW-APP-SUBAGENT"), os.path.join(tmp, "log", "denies.jsonl")
    app, cli, review = {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, {"CLAUDE_CODE_ENTRYPOINT": "cli"}, \
        {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "MERGE_PR_SESSION": "1"}

    def ev(**ti):
        return json.dumps({"session_id": "S1", "cwd": "C:/x", "tool_name": "Agent", "tool_input": dict(prompt="p", **ti)})

    fails = []

    def check(name, got, want):
        if got != want:
            fails.append(name)
        print("%s  %s" % ("ok  " if got == want else "FAIL", name))

    check("app + general-purpose -> deny", decide(app, ev(subagent_type="general-purpose"))[0], False)
    check("app + no subagent_type (defaults to general-purpose) -> deny", decide(app, ev())[0], False)
    check("app + implementer -> deny", decide(app, ev(subagent_type="implementer", model="sonnet"))[0], False)
    check("app + fork -> deny", decide(app, ev(subagent_type="fork"))[0], False)
    check("app + Explore -> allow", decide(app, ev(subagent_type="Explore"))[0], True)
    check("app + migration-reviewer (authoring step, terminal) -> deny", decide(app, ev(subagent_type="migration-reviewer"))[0], False)
    check("app + security-reviewer (has Bash) -> deny", decide(app, ev(subagent_type="security-reviewer"))[0], False)
    check("app + pr-review-readonly-xhigh -> allow", decide(app, ev(subagent_type="pr-review-readonly-xhigh"))[0], True)
    check("app + explore (wrong case) -> deny", decide(app, ev(subagent_type="explore"))[0], False)
    check("app + model haiku -> allow", decide(app, ev(subagent_type="general-purpose", model="haiku"))[0], True)
    check("app + model Haiku (case) -> allow", decide(app, ev(model="Haiku"))[0], True)
    for r in sorted(REQUIRED_REVIEWERS) + ["Migration-Reviewer "]:
        check("app + %s on haiku -> deny (no review downgrade)" % r, decide(app, ev(subagent_type=r, model="haiku"))[0], False)
    check("terminal (cli) -> allow", decide(cli, ev(subagent_type="general-purpose"))[0], True)
    check("no entrypoint at all -> allow", decide({}, ev(subagent_type="general-purpose"))[0], True)
    check("merge-pr window -> allow", decide(review, ev(subagent_type="general-purpose"))[0], True)
    check("app + malformed JSON -> deny", decide(app, "{not json")[0], False)
    check("app + no tool_input -> deny", decide(app, json.dumps({"tool_name": "Agent"}))[0], False)
    check("app + tool_input not an object -> deny", decide(app, json.dumps({"tool_input": "x"}))[0], False)
    check("terminal + malformed JSON -> allow (not ours)", decide(cli, "{not json")[0], True)
    open(OVERRIDE_FILE, "w").close()
    check("valid override marker -> allow", decide(app, ev(subagent_type="general-purpose"))[0], True)
    check("valid override marker + malformed input -> allow (owner's switch)", decide(app, "{not json")[0], True)
    old = time.time() - OVERRIDE_TTL - 60
    os.utime(OVERRIDE_FILE, (old, old))
    check("expired marker + malformed input -> deny, says EXPIRED", (lambda r: (r[0], "EXPIRED" in r[1]))(decide(app, "x")), (False, True))
    ok, why, _ = decide(app, ev(subagent_type="general-purpose"))
    check("expired marker -> deny", ok, False)
    check("expired marker message says EXPIRED", "EXPIRED" in why and "do not create it yourself" in why, True)
    os.remove(OVERRIDE_FILE)
    check("deny message points at launch-session.py --help", "launch-session.py" in why and "--help" in why, True)
    check("deny message forbids a haiku downgrade of a required review", "never re-dispatched on haiku" in why, True)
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

    def boom_main():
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
    main = real_main
    check("run(): internal error exits 2 / 0 / 2 for no / active / expired marker", codes, [2, 0, 2])
    blocker = os.path.join(tmp, "blocker")
    open(blocker, "w").close()
    LOG_FILE = os.path.join(blocker, "nope", "denies.jsonl")             # unwritable: a directory under a regular file
    log_deny(None, app)                                                  # must not raise
    check("unwritable log does not raise", True, True)
    print("%d failed" % len(fails) if fails else "all passed")
    return 1 if fails else 0


def run():
    try:
        sys.exit(main())
    except Exception as exc:          # fail closed: reached only in an app session, after is_app_session
        try:
            allowed, why = on_internal_error(exc)
        except Exception:
            allowed, why = False, "internal error (%s: %s); the dispatch is refused. %s" % (type(exc).__name__, exc, REMEDY)
        if allowed:
            sys.exit(0)
        try:
            log_deny(None, os.environ, reason="internal error")
        except Exception:
            pass
        sys.exit(deny(why))


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    run()
