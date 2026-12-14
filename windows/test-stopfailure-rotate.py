"""Fixture tests for the StopFailure hook and for which seat directories the proxy will load.

No network. No real tokens. Run:  python3 windows/test-stopfailure-rotate.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time



def _lower_priority():
    """This process at Idle CPU priority before it starts any child: Windows IDLE_PRIORITY_CLASS, else nice 19."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32")
            k.GetCurrentProcess.restype = wintypes.HANDLE
            k.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k.SetPriorityClass(k.GetCurrentProcess(), 0x40)
        else:
            os.nice(19)
    except (OSError, AttributeError):
        pass


_lower_priority()
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from rotator_access import classify_hook, is_subscription_disabled, token_fingerprint

def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

hook = _load("stopfailure_rotate", "stopfailure-rotate.py")

SECRET = "sk-ant-oat01-SUPERSECRETTOKENVALUE"
fail = 0


def check(name, ok, detail=""):
    global fail
    if ok:
        print("  PASS ", name)
    else:
        fail += 1
        print("  FAIL ", name, detail)


def test_fixtures():
    with open(os.path.join(HERE, "fixtures", "access-responses.json"), encoding="utf-8") as handle:
        cases = json.load(handle)
    for case in cases:
        got = is_subscription_disabled(case["status"], case["body"])
        check("fixture http %s disabled=%s" % (case["status"], case["disabled"]), got is case["disabled"], repr(got))


def test_classify():
    check("rate_limit fires", classify_hook({"error": "rate_limit"}) == "rate_limit")
    check("billing_error fires", classify_hook({"error": "billing_error"}) == "billing_error")
    check("oauth_org_not_allowed fires", classify_hook({"error": "oauth_org_not_allowed"}) == "oauth_org_not_allowed")
    check("phrase in the error field fires",
          classify_hook({"error": "403 permission_error: OAuth authentication is currently not allowed for this organization."})
          == "oauth_org_not_allowed")
    check("normal stop does not fire", classify_hook({"error": None, "last_assistant_message": "done"}) is None)
    # A user quoting the outage in the hook payload must not rotate. Only error / api_error count.
    check("quoted phrase outside the error field does not fire",
          classify_hook({"last_assistant_message": "oauth_org_not_allowed"}) is None)
    check("transcript token fires when the event has no error",
          classify_hook({}, "oauth_org_not_allowed") == "oauth_org_not_allowed")
    check("empty transcript does not fire", classify_hook({}) is None)


def test_transcript_reader():
    path = os.path.join(tempfile.mkdtemp(prefix="sf-"), "s.jsonl")
    user = {"type": "user", "message": {"role": "user", "content": "please ignore oauth_org_not_allowed"}}
    normal = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(user) + "\n" + json.dumps(normal) + "\n")
    check("user quotation is not an API error", hook.transcript_api_error(path) == "")
    denied = {"type": "assistant", "isApiErrorMessage": True, "error": "oauth_org_not_allowed",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "Your organization has disabled Claude subscription access for Claude Code"}]}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(denied) + "\n")
    check("newest API error token is read", hook.transcript_api_error(path) == "oauth_org_not_allowed")
    check("should_rotate uses that token", hook.should_rotate({"transcript_path": path}) == "oauth_org_not_allowed")
    check("token text is not required to contain the secret", SECRET not in hook.transcript_api_error(path))
    generic = {"type": "assistant", "isApiErrorMessage": True, "error": "unknown",
               "message": {"role": "assistant", "content": [{"type": "text", "text": 'API Error: 403 {"type":"error","error":{"type":"permission_error","message":"Your organization has disabled Claude subscription access for Claude Code"},"error_code":"oauth_org_not_allowed"}'}]}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(generic) + "\n")
    check("a generic error token still reads the displayed refusal", hook.should_rotate({"transcript_path": path}) == "oauth_org_not_allowed")
    check("... also when the hook event carries the generic token", hook.should_rotate({"error": "unknown", "transcript_path": path}) == "oauth_org_not_allowed")
    quota = dict(generic, error="rate_limit", message={"content": [{"type": "text", "text": "limit reached"}]})
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(quota) + "\n")
    check("a known token is used as it is", hook.transcript_api_error(path) == "rate_limit")
    notice = {"type": "user", "message": {"role": "user", "content": "<task-notification>\n<status>completed</status>\n</task-notification>"}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(notice) + "\n")
    check("a task-notification after the error does not hide it", hook.transcript_api_error(path) == "rate_limit")
    stamped = {"type": "user", "origin": {"kind": "task-notification"}, "message": {"role": "user", "content": "<system-reminder>x</system-reminder>\n<task-notification></task-notification>"}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(stamped) + "\n")
    check("a stamped task-notification with leading text does not hide it", hook.transcript_api_error(path) == "rate_limit")
    typed = {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": "<task-notification> pasted by hand"}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(typed) + "\n")
    check("a human-stamped line that opens with the tag is an answer", hook.transcript_api_error(path) == "")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(quota) + "\n")
    for label, origin, content in (
        ("a cache-keeper resubmitted notification", {"kind": "plugin", "name": "cache-keeper", "asUser": True}, "<task-notification></task-notification>"),
        ("a plugin-run /compact echo", {"kind": "plugin", "name": "compact-early"}, "<command-name>/compact</command-name>\n<command-message>compact</command-message>"),
        ("an unstamped /compact echo (the real shape)", None, "<command-name>/compact</command-name>\n<command-message>compact</command-message>"),
        ("a plugin-written raw /compact", {"kind": "plugin", "name": "cache-keeper"}, "/compact"),
        ("a command-message-first /compact echo", {"kind": "plugin", "name": "compact-early"}, "<command-message>compact</command-message>\n<command-name>/compact</command-name>"),
    ):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict({"type": "user", "message": {"role": "user", "content": content}}, **({"origin": origin} if origin else {}))) + "\n")
        check(label + " after the error does not hide it", hook.transcript_api_error(path) == "rate_limit")
    with open(path, "a", encoding="utf-8") as handle:   # the CLI writes the summary before the caveat, the echo and its stdout
        for e in ({"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True, "message": {"role": "user", "content": "This session is being continued from a previous conversation."}},
                  {"type": "user", "isMeta": True, "message": {"role": "user", "content": "<local-command-caveat>Caveat</local-command-caveat>"}},
                  {"type": "user", "message": {"role": "user", "content": "<command-name>/compact</command-name>\n<command-message>compact</command-message>"}},
                  {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Compacted</local-command-stdout>"}}):
            handle.write(json.dumps(e) + "\n")
    check("a compact summary, caveat, echo and stdout after the error do not hide it", hook.transcript_api_error(path) == "rate_limit")
    peer = {"type": "user", "origin": {"kind": "peer"}, "message": {"role": "user", "content": "<task-notification> quoted by a peer"}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(peer) + "\n")
    check("another kind (peer) that opens with the tag is an answer", hook.transcript_api_error(path) == "")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(quota) + "\n")
        handle.write(json.dumps({"type": "user", "origin": {"kind": "plugin", "name": "compact-early"}, "message": {"role": "user", "content": "<command-message>orch-pass</command-message>\n<command-name>/orch-pass</command-name>"}}) + "\n")
    check("a plugin-run skill invocation still starts a turn", hook.transcript_api_error(path) == "")
    # Cases shared with test-resume-last-exchange.ps1 (same names): the two readers classify identically for every shape the CLI writes.
    def verdict(*entries):
        with open(path, "w", encoding="utf-8") as handle:
            for e in (quota,) + entries:
                handle.write(json.dumps(e, ensure_ascii=False) + "\n")   # raw characters: one case needs a literal U+2028 in the JSON line
        return hook.transcript_api_error(path)

    def user(content, kind=None, **extra):
        e = {"type": "user", "message": {"role": "user", "content": content}}
        if kind is not None:
            e["origin"] = {"kind": kind}
        e.update(extra)
        return e

    echo = user("<command-name>/rate-limit-options</command-name>\n            <command-message>rate-limit-options</command-message>\n            <command-args></command-args>")
    armed = user("<local-command-stdout>Claude Code will continue automatically at 3:10am. Keep this session open; it may still pause for permission prompts.</local-command-stdout>")
    cancelled = user("<local-command-stdout>Automatic continue cancelled. Your session will wait for you instead; /rate-limit-options can arm it again.</local-command-stdout>")
    notice = {"type": "system", "subtype": "informational", "level": "notice", "isMeta": False, "content": "Automatic continue cancelled \u00b7 /rate-limit-options to wait again"}
    hook_drop = {"type": "system", "subtype": "informational", "level": "info", "content": "Prompt dropped by a hook: cache-keeper: compacting first"}
    sys_arm = {"type": "system", "subtype": "informational", "level": "info", "content": "Usage limit reached \u00b7 set to continue automatically at 3pm"}
    ghost_notice = user("<task-notification>\n<status>completed</status>\n<summary>x <local-command-stdout>Claude Code will continue automatically at 3:10am.</summary>\n</task-notification>")
    notice_xml = "<task-notification>\n<status>completed</status>\n</task-notification>"
    for label, entries, stopped in (
        ("an armed /rate-limit-options pair", (echo, armed), True),
        ("a cancelled /rate-limit-options pair is an answer", (echo, cancelled), False),
        ("an armed pair then an unstamped task-notification", (echo, armed, user(notice_xml)), True),
        ("an app /compact echo stamped human", (user("<command-message>compact</command-message>\n<command-name>/compact</command-name>\n<command-args></command-args>", "human"),), True),
        ("a plugin line led by a system-reminder, then a task-notification", (user("<system-reminder>\nx\n</system-reminder>\n\n" + notice_xml, "plugin"),), True),
        ("a cache-keeper resent task-notification", (user("The cache-keeper plugin sent a message:\n[task-notification message, resent by cache-keeper]\n" + notice_xml, "plugin"),), True),
        ("a cache-statusband resent task-notification", (user("The cache-statusband plugin sent a message:\n[task-notification message, resent by cache-keeper]\n" + notice_xml, "plugin"),), True),
        ("a resend signed by cache-statusband", (user("[task-notification message, resent by cache-statusband]\n" + notice_xml, "plugin"),), True),
        ("a lead from a plugin named with digits and underscores", (user("The claude_mem2 plugin sent a message:\n" + notice_xml, "plugin"),), True),
        ("an unstamped line with the tag mid-text is an answer", (user("please look at <task-notification> above"),), False),
        ("a plugin line with the tag mid-text is an answer", (user("please look at <task-notification> above", "plugin"),), False),
        ("array content that opens with the tag", (user([{"type": "text", "text": notice_xml}]),), True),
        ("array content with a non-object first element is an answer", (user(["<task-notification>"]),), False),
        ("an unstamped /COMPACT is an answer (case-sensitive)", (user("/COMPACT"),), False),
        ("origin.kind Task-Notification (wrong case) with plain text is an answer", (user("hello", "Task-Notification"),), False),
        ("isCompactSummary as the string 'true' is an answer", (user("ordinary text", isCompactSummary="true"),), False),
        ("a human-stamped pasted task-notification is an answer", (user(notice_xml, "human"),), False),
        ("a non-object message is an answer, not a crash", ({"type": "user", "message": "plain"},), False),
        ("a non-string origin.kind is read as unstamped", ({"type": "user", "origin": {"kind": 5}, "message": {"role": "user", "content": notice_xml}},), True),
        ("limit, echo, cancelled, echo, armed -> stopped", (echo, cancelled, echo, armed), True),
        ("limit, echo, armed, echo, cancelled -> answered", (echo, armed, echo, cancelled), False),
        ("limit, echo, cancelled, then a cache-keeper /compact and its stdout -> answered", (echo, cancelled, user("/compact", "plugin"), user("<local-command-stdout>Compacted. ctrl+o to see full summary</local-command-stdout>")), False),
        ('an unstamped "see <local-command-stdout> above" is an answer', (user("see <local-command-stdout> above"),), False),
        ('an unstamped "please /compact" is an answer', (user("please /compact"),), False),
        ('an unstamped "x <command-name>/rate-limit-options</command-name>" is an answer', (user("x <command-name>/rate-limit-options</command-name>"),), False),
        ('an unstamped "x The cache-keeper plugin sent a message:\\n/compact" is an answer', (user("x The cache-keeper plugin sent a message:\n/compact"),), False),
        ('an unstamped "/compact The cache-keeper plugin sent a message:" is an answer', (user("/compact The cache-keeper plugin sent a message:"),), False),
        ('an unstamped "/compact [task-notification message, resent by cache-keeper]" is an answer', (user("/compact [task-notification message, resent by cache-keeper]"),), False),
        ('an unstamped "/compact <system-reminder>x</system-reminder>" is an answer', (user("/compact <system-reminder>x</system-reminder>"),), False),
        ('limit, echo, armed, then a human-stamped "x <local-command-stdout>Automatic continue cancelled" is an answer', (echo, armed, user("x <local-command-stdout>Automatic continue cancelled", "human")), False),
        ('limit, a human-stamped "x <local-command-stdout>Automatic continue cancelled", echo, armed is an answer', (user("x <local-command-stdout>Automatic continue cancelled", "human"), echo, armed), False),
        ("limit, echo, armed, notice cancel -> answered", (echo, armed, notice), False),
        ("limit, echo, armed, notice cancel, /compact -> answered", (echo, armed, notice, user("/compact")), False),
        ("limit, echo, armed, notice cancel, task notice -> answered", (echo, armed, notice, user(notice_xml)), False),
        ("a sidechain notice cancel is ignored", (echo, armed, dict(notice, isSidechain=True)), True),
        ("a meta notice cancel is ignored", (echo, armed, dict(notice, isMeta=True)), True),
        ("a system line quoting the cancel mid-text does not end the look-past", (echo, armed, dict(notice, content="x " + notice["content"])), True),
        ("a lower-case cancel notice does not end the look-past", (echo, armed, dict(notice, content=notice["content"][0].lower() + notice["content"][1:])), True),
        ("limit, notice cancel (no armed) -> stopped", (notice,), True),
        ("limit, sys-arm line, notice cancel, nothing after -> stopped", (sys_arm, notice), True),
        ("limit, notice cancel, system 'Prompt dropped by a hook: cache-keeper: compacting first' -> stopped", (notice, hook_drop), True),
        ("limit, cancelled stdout, notice cancel -> answered", (cancelled, notice), False),
        ("limit, sys-arm line, task notice, notice cancel -> answered", (sys_arm, user(notice_xml), notice), False),
        ("limit, sys-arm line, notice cancel, task notice -> stopped", (sys_arm, notice, user(notice_xml)), True),
        ("limit, echo, armed, notice cancel, echo, armed -> answered", (echo, armed, notice, echo, armed), False),
        ("limit, echo, notice-less cancel stdout, echo, armed, notice cancel -> answered", (echo, cancelled, echo, armed, notice), False),
        ("limit, echo, cancelled stdout, then an unstamped task notice quoting the armed text mid-body -> answered", (echo, cancelled, ghost_notice), False),
        ("an unstamped line holding a raw U+2028 is an answer", (user("please go on\u2028thanks"),), False),
        ("a human-stamped system-reminder then hello is an answer", (user("<system-reminder>\nx\n</system-reminder>\n\nhello", "human"),), False),
        ("a human-stamped system-reminder then /compact is skipped", (user("<system-reminder>\nx\n</system-reminder>\n/compact", "human"),), True),
    ):
        check(label + " after the error", verdict(*entries) == ("rate_limit" if stopped else ""))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(user(notice_xml)) + "\n")
    check("a tail holding only a task notice -> no error", hook.transcript_api_error(path) == "")
    with open(os.path.join(HERE, "fixtures", "access-responses.json"), encoding="utf-8") as handle:
        refusals = [c for c in json.load(handle) if c["disabled"]]
    # An access-refusal token found behind a harness line may belong to an earlier stop: the hook must not mark a seat refused on it.
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(denied) + "\n" + json.dumps(user(notice_xml)) + "\n")
    check("oauth_org_not_allowed behind a task notice -> ''", hook.transcript_api_error(path) == "")
    check("... and the hook event does not rotate on it", hook.should_rotate({"transcript_path": path}) is None)
    held = []
    check("... but it is handed back as held, for a check without a marker (#94)", hook.should_rotate({"transcript_path": path}, held) is None and held == ["oauth_org_not_allowed"], repr(held))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(generic, message={"content": [{"type": "text", "text": "API Error: 403 " + refusals[0]["body"]}]})) + "\n" + json.dumps(user(notice_xml)) + "\n")
    check("a generic token showing a refusal behind a task notice -> ''", hook.transcript_api_error(path) == "")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(quota) + "\n" + json.dumps(user(notice_xml)) + "\n")
    check("rate_limit behind a task notice is still returned", hook.transcript_api_error(path) == "rate_limit")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(denied) + "\n")
    check("oauth_org_not_allowed as the newest turn -> oauth_org_not_allowed", hook.transcript_api_error(path) == "oauth_org_not_allowed")
    # The plain walk after a cancel notice keeps the access-token gate: only harness lines NEWER than the notice count as looked past.
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(denied) + "\n" + json.dumps(notice) + "\n")
    check("oauth_org_not_allowed, notice cancel -> oauth_org_not_allowed", hook.transcript_api_error(path) == "oauth_org_not_allowed")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(denied) + "\n" + json.dumps(notice) + "\n" + json.dumps(user(notice_xml)) + "\n")
    check("oauth_org_not_allowed, notice cancel, task notice -> ''", hook.transcript_api_error(path) == "")
    for case in refusals:                       # every shared refusal fixture, shown under a generic token, rotates
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(generic, message={"content": [{"type": "text", "text": "API Error: 403 " + case["body"]}]})) + "\n")
        check("refusal fixture under a generic token: %s" % case["body"][60:100], hook.should_rotate({"transcript_path": path}) == "oauth_org_not_allowed")


def test_spawn_gate():
    sink = os.path.join(tempfile.mkdtemp(prefix="sf-sink-"), "fired.txt")
    env = dict(os.environ, CLAUDE_ROTATOR_TEST_SINK=sink, CLAUDE_ROTATOR_TEST_ROOT=tempfile.mkdtemp(prefix="sf-root-"))
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)        # never this session's real token: no real seat can be matched or marked
    script = os.path.join(HERE, "stopfailure-rotate.py")

    def run(event, expect):
        if os.path.exists(sink):
            os.remove(sink)
        subprocess.run([sys.executable, "-I", script], input=json.dumps(event).encode(),
                       env=env, check=False, timeout=15)
        # The hook starts a detached child that writes the sink after the hook has returned, so
        # wait for it (a loaded machine takes seconds); when none is expected, give a stray one time to land.
        deadline = time.time() + (15 if expect else 2)
        while time.time() < deadline and not os.path.exists(sink):
            time.sleep(0.05)
        return os.path.exists(sink)

    check("hook spawns on oauth_org_not_allowed", run({"error": "oauth_org_not_allowed"}, True))
    check("hook does not spawn on a normal stop", not run({"stop_hook_active": False}, False))
    path = os.path.join(tempfile.mkdtemp(prefix="sf-tr-"), "t.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "user", "message": {"content": "oauth_org_not_allowed"}}) + "\n")
        handle.write(json.dumps({"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
                                  "message": {"content": [{"type": "text", "text": "limit"}]}}) + "\n")
    check("hook spawns from the transcript when error is absent", run({"transcript_path": path}, True))


def test_refusal_marks_the_sessions_seat():
    """An access refusal writes the rotator's marker for the seat the SESSION ran on (its own token), not the active one."""
    root = tempfile.mkdtemp(prefix="sf-seat-")
    for label, token in (("A", "tok-A"), ("B", "tok-B"), ("_old", "tok-B"), (".inactive", "tok-B")):
        os.makedirs(os.path.join(root, label))
        with open(os.path.join(root, label, "token.txt"), "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
    with open(os.path.join(root, ".active"), "w", encoding="utf-8") as handle:
        handle.write("A")                           # another session already moved .active on
    sink = os.path.join(root, "fired.txt")
    script = os.path.join(HERE, "stopfailure-rotate.py")
    env = dict(os.environ, CLAUDE_ROTATOR_TEST_SINK=sink, CLAUDE_ROTATOR_TEST_ROOT=root, CLAUDE_CODE_OAUTH_TOKEN="tok-B")
    env.pop("ANTHROPIC_BASE_URL", None)             # a direct session
    env.pop("CLAUDE_ROTATE_PROXY_PORT", None)
    keep = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok-B"
    try:
        check("the session's seat is found by its token", hook.session_seat(root) == "B")
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok-none"
        check("an unknown token is no seat", hook.session_seat(root) is None)
    finally:
        if keep is None:
            os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        else:
            os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = keep

    def run(event):
        subprocess.run([sys.executable, "-I", script], input=json.dumps(event).encode(), env=env, check=False, timeout=15)
    run({"error": "rate_limit"})
    check("a quota stop writes no marker", not any(os.path.exists(os.path.join(root, l, "access-disabled.json")) for l in "AB"))
    run({"error": "403 permission_error: OAuth authentication is currently not allowed for this organization."})
    mb = os.path.join(root, "B", "access-disabled.json")
    data = json.load(open(mb, encoding="utf-8")) if os.path.exists(mb) else {}
    check("the refusal marks the session's seat B with its reason", data.get("code") == "oauth_org_not_allowed" and data.get("http") == 403
          and data.get("kind") == "subscription_disabled" and data.get("until", 0) - data.get("ts", 0) == 1800, repr(data))
    check("the active seat A is not marked", not os.path.exists(os.path.join(root, "A", "access-disabled.json")))
    check("the marker names the refused token by fingerprint", data.get("tok") == token_fingerprint("tok-B") and len(data.get("tok", "")) == 16, repr(data))
    check("the marker holds no token", "tok-" not in open(mb, encoding="utf-8").read() if os.path.exists(mb) else False)
    check("the token files are untouched", open(os.path.join(root, "B", "token.txt"), encoding="utf-8").read() == "tok-B\n")
    # through the rotate proxy the inherited token is not the seat that refused (the proxy swaps tokens): the proxy owns attribution
    os.remove(mb)
    if os.path.exists(sink):
        os.remove(sink)
    env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:18484"
    run({"error": "oauth_org_not_allowed"})
    deadline = time.time() + 15
    while time.time() < deadline and not os.path.exists(sink):
        time.sleep(0.05)
    check("a proxied session marks no seat, and the check still runs", not os.path.exists(mb) and os.path.exists(sink))
    env["ANTHROPIC_BASE_URL"] = "https://api.anthropic.com"
    os.remove(sink)                                 # so the wait below sees THIS run's detached check land, not the proxied one's
    run({"error": "oauth_org_not_allowed"})
    check("a direct session with an explicit API URL is still marked", os.path.exists(mb))
    # #94: a refusal behind a harness line (no error field) runs the check at once, but marks no seat: the token may be an earlier stop's.
    os.remove(mb)
    deadline = time.time() + 15                     # the run above spawned a detached check: let it land before clearing the sink
    while time.time() < deadline and not os.path.exists(sink):
        time.sleep(0.05)
    check("(the previous run's check landed before #94's run)", os.path.exists(sink))
    os.remove(sink)
    env.pop("ANTHROPIC_BASE_URL", None)
    tr = os.path.join(root, "t94.jsonl")
    with open(tr, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "assistant", "isApiErrorMessage": True, "error": "oauth_org_not_allowed", "message": {"content": [{"type": "text", "text": "refused"}]}}) + "\n")
        handle.write(json.dumps({"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "<task-notification>\n</task-notification>"}}) + "\n")
    run({"transcript_path": tr})
    deadline = time.time() + 15
    while time.time() < deadline and not os.path.exists(sink):
        time.sleep(0.05)
    check("#94 a refusal behind a task notice still spawns the check", os.path.exists(sink))
    check("#94 ... and marks no seat", not any(os.path.exists(os.path.join(root, l, "access-disabled.json")) for l in "AB"))


def test_seat_dirs_not_letters():
    root = tempfile.mkdtemp(prefix="seats-")
    for label, token in (("A", "tok-A"), ("B", SECRET)):
        os.makedirs(os.path.join(root, label))
        with open(os.path.join(root, label, "token.txt"), "w", encoding="utf-8") as handle:
            handle.write(token)
    os.makedirs(os.path.join(root, ".inactive", "L"))
    with open(os.path.join(root, ".inactive", "L", "token.txt"), "w", encoding="utf-8") as handle:
        handle.write(SECRET)
    os.makedirs(os.path.join(root, "_old"))
    with open(os.path.join(root, "_old", "token.txt"), "w", encoding="utf-8") as handle:
        handle.write("tok-old")
    os.environ["CLAUDE_ROTATE_PROXY_TEST_ROOT"] = root
    spec = importlib.util.spec_from_file_location("claude_rotate_proxy_under_test", os.path.join(HERE, "claude-rotate-proxy.py"))
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    tokens, by_label = proxy.load_tokens(force=True)
    check("A is a loaded seat", "A" in by_label and by_label["A"] == "tok-A", str(sorted(by_label)))
    check("B is a loaded seat", by_label.get("B") == SECRET)
    check(".inactive identity is not a seat", "L" not in by_label and "_old" not in by_label, str(sorted(by_label)))
    check("secret is the token value, not a log line", SECRET not in json.dumps(list(by_label)))


def main():
    print("stopfailure + seat discovery")
    test_fixtures()
    test_classify()
    test_transcript_reader()
    test_spawn_gate()
    test_refusal_marks_the_sessions_seat()
    test_seat_dirs_not_letters()
    if fail:
        print("%d FAILED" % fail)
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
