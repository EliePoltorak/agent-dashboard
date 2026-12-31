#!/usr/bin/env python3
"""Tests for dashboard_settings.py: py -3 test-dashboard-settings.py

Everything runs on temp folders with a fake command runner and a fake process list. Nothing here touches the real
seat stores, the real credentials, the live install or the real scheduled tasks.
"""
import base64
import glob
import http.client
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dashboard_settings as ds   # noqa: E402

SECRET = "sk-ant-oat01-SECRETSECRETSECRETSECRETSECRET"
APP = {"X-Quota-App": "1"}


def jwt(email):
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")
    return "%s.%s.sig" % (enc({"alg": "none"}), enc({"email": email}))


def put(path, data=b""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode())


class FakeProc:
    def __init__(self, rc, out, gate=None):
        self.returncode, self.out, self.gate = rc, out, gate
        self.pid = 4242
        self.stdout = io.BytesIO(out)

    def wait(self):
        if self.gate:
            self.gate.wait(5)
        return self.returncode

    def communicate(self, timeout=None):
        if self.gate:
            self.gate.wait(5)
        return self.out, None

    def kill(self):
        pass


class FakePopen:
    """Records every launch; `reply(argv)` -> (rc, bytes); `seen(argv)` runs at launch time (to look at temp files that exist only then)."""

    def __init__(self):
        self.calls, self.reply, self.seen, self.gate = [], lambda argv: (0, b"Done."), None, None

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if self.seen:
            self.seen(list(argv))
        rc, out = self.reply(list(argv))
        return FakeProc(rc, out, self.gate)

    def argvs(self):
        return [c[0] for c in self.calls]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dash-settings-test-")
        self.home = os.path.join(self.tmp, "home")
        self.here = os.path.join(self.tmp, "rot")
        for f in ("claude-cli-account.ps1", "claude-app-rotator.ps1", "codex-app-rotator.ps1", "claude-app-seat-keepalive.ps1", "sync-app-history.ps1"):
            put(os.path.join(self.here, f))
        self.root = os.path.join(self.home, ".claude-cli-accounts")
        self.apps = os.path.join(self.home, ".claude-app-seats")
        self.homes = os.path.join(self.home, ".codex", "homes")
        self.pop = FakePopen()
        self.running = []
        self.logs = []
        self.clock = [1_800_000_000]
        self.store = types.SimpleNamespace(blob={"providers": []})
        self.s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: list(self.running),
                             now=lambda: self.clock[0], store=self.store, which=lambda n: None, log=self.logs.append)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def claude_seat(self, label, email=None, cli=True, app=False):
        if cli:
            put(os.path.join(self.root, label, "token.txt"), SECRET + label)
        if email:
            put(os.path.join(self.root, label, "email.txt"), email + "\n")
        if app:
            put(os.path.join(self.apps, label, "config.json"), "{}")
            put(os.path.join(self.apps, label, "owner-uuid.txt"), "u-" + label)

    def codex_seat(self, label, email):
        put(os.path.join(self.homes, label, "auth.json"), json.dumps({"tokens": {"id_token": jwt(email), "refresh_token": SECRET}}))

    def do(self, **b):
        return self.s.handle("POST", "/api/settings/action", {}, b)

    def wait(self, res):
        code, r = res
        self.assertEqual(code, 202, r)
        end = time.time() + 5
        while time.time() < end:
            j = self.s.get_job(r["job"])
            if j["state"] != "running":
                self.s.enter()()       # the lock is already free when the state flips: a chained next action must not get a 409
                return j
            time.sleep(0.01)
        self.fail("job did not finish")

    def provider(self, pid):
        return next(p for p in self.s.state()["providers"] if p["id"] == pid)


class TestListing(Base):
    def test_claude_and_codex_seats(self):
        self.claude_seat("A", "a@x.example", app=True)
        self.claude_seat("B", None, cli=False, app=True)
        put(os.path.join(self.root, ".active"), "A")
        put(os.path.join(self.root, "usage-app", "x.txt"), "x")                         # not a seat: no token
        put(os.path.join(self.root, ".removed", "C-20260101T000000Z", "token.txt"), "t")
        put(os.path.join(self.here, "rotator.local.json"), json.dumps({"seatWeights": {"claude": {"A": 3}}, "keep": 1}))
        self.codex_seat("A", "cx@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        self.store.blob = {"providers": [{"id": "codex", "accounts": [{"label": "A", "email": "cx@x.example", "plan": "team", "ok": True, "note": "",
                                                                      "windows": [{"id": "w", "used": 0.25, "reset": 1_900_000_000}]}]}]}
        c, cx = self.provider("claude"), self.provider("codex")
        self.assertEqual([s["label"] for s in c["seats"]], ["A", "B"])
        a, b = c["seats"]
        self.assertEqual((a["email"], a["weight"], a["roles"], a["active"]["cli"]), ("a@x.example", 3, {"cli": True, "app": True}, True))
        self.assertEqual((b["weight"], b["roles"]), (1, {"cli": False, "app": True}))
        self.assertEqual([r["id"] for r in c["removed"]], ["C-20260101T000000Z"])
        self.assertEqual([(s["label"], s["email"], s["plan"], s["headroom"], s["active"]["app"]) for s in cx["seats"]], [("A", "cx@x.example", "team", 0.75, True)])
        self.assertEqual(self.provider("muse")["kind"], "unsupported")

    def test_no_secret_in_state(self):
        self.claude_seat("A", "a@x.example")
        self.codex_seat("A", "cx@x.example")
        self.assertNotIn("SECRET", json.dumps(self.s.state()))


class TestClaudeActions(Base):
    def test_switch_best_import_argvs(self):
        self.claude_seat("A", "a@x.example")
        r = self.wait(self.do(action="claude.cli.switch", label="A"))
        self.assertEqual(r["state"], "ok")
        cli = os.path.join(self.here, "claude-cli-account.ps1")
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", cli, "--switch", "A", "--no-usage"])
        self.wait(self.do(action="claude.cli.best"))
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", cli, "--switch", "best", "--no-usage"])
        self.assertEqual(self.pop.calls[-1][1]["creationflags"], ds.CHILD_FLAGS)           # no window, idle priority
        self.assertEqual(self.do(action="claude.cli.switch", label="Z")[0], 400)           # a seat without a token

    def test_app_switch_and_capture(self):
        self.claude_seat("A", "a@x.example", app=True)
        app = os.path.join(self.here, "claude-app-rotator.ps1")
        self.wait(self.do(action="claude.app.switch", label="A"))
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", app, "--switch", "A", "--relaunch"])
        self.running = [("claude.exe", r"C:\Users\u\AppData\Local\AnthropicClaude\app-6.1\claude.exe")]
        n = len(self.pop.calls)
        code, r = self.do(action="claude.app.capture", label="N")
        self.assertEqual(code, 409)
        self.assertIn("running", r["text"])
        self.assertEqual(len(self.pop.calls), n, "nothing is launched while the app runs")
        self.running = [("claude.exe", r"C:\Users\u\.local\bin\claude.exe")]            # the CLI shares the image name: not the app
        self.wait(self.do(action="claude.app.capture", label="N"))
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", app, "--capture", "N"])

    def test_app_capture_never_overwrites_an_existing_seat_unless_told_to(self):
        self.claude_seat("A", "a@x.example", app=True)
        app = os.path.join(self.here, "claude-app-rotator.ps1")
        for lab, rep in (("A", {}), ("A", {"replace": "yes"}), ("A", {"replace": False}), ("a", {})):         # `a` is seat `A` on Windows
            code, r = self.do(action="claude.app.capture", label=lab, **rep)
            self.assertEqual(code, 400)
            self.assertIn("Tick Replace", r["text"])
        self.assertEqual(self.pop.calls, [], "nothing is launched without Replace")
        self.assertEqual(open(os.path.join(self.apps, "A", "owner-uuid.txt")).read(), "u-A")
        res = self.do(action="claude.app.capture", label="A", replace=True)
        self.assertIn("moved to Removed seats", res[1]["text"])
        self.wait(res)
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", app, "--capture", "A"])
        self.assertFalse(os.path.exists(os.path.join(self.apps, "A")))                          # the (fake) rotator ran and captured nothing; the old login is aside
        self.assertEqual(len(glob.glob(os.path.join(self.apps, ".removed", "A-*", "owner-uuid.txt"))), 1)

    def test_app_replace_cannot_share_a_restore_id_with_a_cli_backup(self):
        self.claude_seat("A", "a@x.example", app=True)
        rid = "A-" + ds.stamp(self.clock[0])
        os.makedirs(os.path.join(self.root, ".removed", rid))
        code, _ = self.do(action="claude.app.capture", label="A", replace=True)
        self.assertEqual(code, 409)
        self.assertEqual(self.pop.calls, [])
        self.assertTrue(os.path.isfile(os.path.join(self.apps, "A", "owner-uuid.txt")))

    def test_failed_replace_capture_puts_the_old_app_login_back(self):
        self.claude_seat("A", "a@x.example", app=True)
        self.pop.reply = lambda argv: (1, b"capture failed")
        r = self.wait(self.do(action="claude.app.capture", label="A", replace=True))
        self.assertEqual(r["state"], "error")
        self.assertIn("The old login of seat A was put back.", r["text"])
        self.assertEqual(open(os.path.join(self.apps, "A", "owner-uuid.txt")).read(), "u-A")        # back where it was
        self.assertEqual(glob.glob(os.path.join(self.apps, ".removed", "A-*")), [])
        self.claude_seat("A", "a@x.example", app=True)
        self.clock[0] += 60                                                                       # a new stamp: the second move is not into the first one's folder
        real = ds.move_seat

        def locked(src, dst):                                                                     # the old login cannot be moved back (something holds it)
            if os.path.basename(os.path.dirname(src)) == ".removed":
                raise OSError("locked")
            return real(src, dst)
        ds.move_seat = locked
        try:
            r = self.wait(self.do(action="claude.app.capture", label="A", replace=True))
        finally:
            ds.move_seat = real
        self.assertIn("The old login of seat A is in Removed seats; restore it there.", r["text"])
        self.pop.reply = lambda argv: (0, b"Done.")
        self.claude_seat("B", "b@x.example", app=True)
        r = self.wait(self.do(action="claude.app.capture", label="B", replace=True))
        self.assertEqual(r["state"], "ok")
        self.assertNotIn("put back", r["text"])                                                   # a capture that worked puts nothing back

    def test_mixed_case_seat_names_never_split_or_skip_a_guard(self):
        self.claude_seat("X", "x@x.example", cli=True)                                           # CLI seat spelled X ...
        put(os.path.join(self.apps, "x", "config.json"), "{}")                                  # ... app seat spelled x: one seat on Windows
        put(os.path.join(self.apps, "x", "owner-uuid.txt"), "u-x")
        for typed in ("X", "x"):
            code, r = self.do(action="claude.app.capture", label=typed)
            self.assertEqual(code, 400, typed)                                                   # the existing app login is found in any spelling: Replace is required
            self.assertIn("Tick Replace", r["text"])
        self.assertEqual(self.pop.calls, [])
        put(os.path.join(self.apps, ".active"), "x")
        code, r = self.do(action="remove", provider="claude", label="X")
        self.assertEqual(code, 400)                                                              # in use as `x` is in use as `X`
        self.assertTrue(os.path.isdir(os.path.join(self.apps, "x")))
        self.claude_seat("A", app=True, cli=False)                                               # an app-only seat A
        cli = os.path.join(self.here, "claude-cli-account.ps1")
        self.wait(self.do(action="claude.cli.import", label="a", token="sk-ant-oat01-" + "Q" * 60))
        self.assertEqual(self.pop.argvs()[-1][:6], ["pwsh", "-NoProfile", "-File", cli, "--import", "A"])     # the token lands on seat A, not a new seat a
        self.wait(self.do(action="claude.app.switch", label="a"))
        self.assertEqual(self.pop.argvs()[-1][-3:], ["--switch", "A", "--relaunch"])

    def test_app_capture_uses_the_stored_spelling_of_a_seat_name(self):
        self.claude_seat("A", "a@x.example", app=True)
        self.claude_seat("B", "b@x.example", app=False)                                         # a CLI-only seat
        app = os.path.join(self.here, "claude-app-rotator.ps1")
        self.wait(self.do(action="claude.app.capture", label="a", replace=True))                # replacing A, typed as a
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", app, "--capture", "A"])
        self.assertEqual(len(glob.glob(os.path.join(self.apps, ".removed", "A-*"))), 1)
        self.wait(self.do(action="claude.app.capture", label="b"))                              # the app login for CLI seat B, typed as b
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", app, "--capture", "B"])

    def test_import_token_never_leaks_and_temp_file_goes(self):
        seen = {}

        def look(argv):
            if "--import" in argv:
                seen["file"] = argv[-1]
                seen["body"] = open(argv[-1]).read()
                seen["dir"] = os.path.dirname(argv[-1])
        self.pop.seen = look
        self.pop.reply = lambda argv: (0, ("Stored setup-token for 'N' (fingerprint abc) %s\n" % SECRET).encode())
        j = self.wait(self.do(action="claude.cli.import", label="N", token=SECRET))
        self.assertEqual(seen["body"], SECRET)
        self.assertEqual(self.pop.argvs()[-1][3:6], [os.path.join(self.here, "claude-cli-account.ps1"), "--import", "N"])
        self.assertFalse(os.path.exists(seen["dir"]), "temp token file removed")
        self.assertNotIn(SECRET, json.dumps(j))
        self.assertNotIn("--replace", self.pop.argvs()[-1])
        self.wait(self.do(action="claude.cli.import", label="N", token=SECRET, replace=True))
        self.assertEqual(self.pop.argvs()[-1][-1], "--replace")
        for bad in ("", "short", "has space " * 5, "x" * 2000, 5, None):
            self.assertEqual(self.do(action="claude.cli.import", label="N", token=bad)[0], 400)

    def test_failed_job_shows_scrubbed_tail(self):
        self.pop.reply = lambda argv: (1, ("line one for a@b.example\nbearer abcdef\nREFUSED: no way\n").encode())
        j = self.wait(self.do(action="claude.cli.best"))
        self.assertEqual(j["state"], "error")
        self.assertIn("exit 1", j["text"])
        self.assertIn("REFUSED", j["text"])
        self.assertNotIn("a@b.example", json.dumps(j))
        self.assertNotIn("abcdef", json.dumps(j))

    def test_a_job_writes_one_app_log_line_at_its_start_and_one_at_its_end(self):
        self.claude_seat("A", app=True)
        self.pop.reply = lambda argv: (0, ("Switched to me@x.example with %s\nDone.\n" % SECRET).encode())
        self.wait(self.do(action="claude.app.switch", label="A"))
        self.assertEqual(len(self.logs), 2, self.logs)
        self.assertEqual(self.logs[0], "settings: Switch the Claude app to A -> started (pid 4242)")
        self.assertTrue(self.logs[1].startswith("settings: Switch the Claude app to A -> Done"), self.logs[1])
        self.assertNotIn("me@x.example", "".join(self.logs))                                    # nothing Store.switch would not log: no address, no token
        self.assertNotIn(SECRET, "".join(self.logs))
        self.pop.reply = lambda argv: (1, b"REFUSED: no way\n")
        self.wait(self.do(action="claude.app.switch", label="A"))
        self.assertEqual(len(self.logs), 4)
        self.assertIn("Failed (exit 1): REFUSED", self.logs[3])

    def test_cli_add_opens_console_without_page_text_in_the_command(self):
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "x"
        try:
            code, r = self.do(action="claude.cli.add", label="N")
        finally:
            del os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
        self.assertEqual(code, 200)
        argv, kw = self.pop.calls[-1]
        self.assertEqual(argv, ["cmd.exe", "/k", "claude setup-token"])
        self.assertEqual(kw["creationflags"], ds.NEW_CONSOLE)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", kw["env"])
        self.assertEqual(ds.NEW_CONSOLE_BITS, 0x10 | 0x20)                          # a visible window (CREATE_NEW_CONSOLE) at NORMAL_PRIORITY_CLASS: it must not inherit the server's Below Normal / Idle priority
        self.assertTrue(ds.NEW_CONSOLE_BITS & 0x20 and ds.NEW_CONSOLE_BITS & 0x10)
        if os.name == "nt":
            self.assertEqual(ds.NEW_CONSOLE, 0x30)

    def test_labels_are_validated_before_anything_runs(self):
        for bad in ("", "-x", "_x", "a b", "../x", "a" * 33, "a;b", "é", None, 5, ["A"]):
            for act in ("claude.cli.switch", "claude.cli.add", "claude.app.capture", "remove", "set.weight", "set.email"):
                self.assertEqual(self.do(action=act, label=bad, provider="claude", weight=1, email="")[0], 400, (act, bad))
        self.assertEqual(self.pop.calls, [])

    def test_unknown_actions(self):
        for a in ("handle", "__class__", "do_remove", "", None, "x" * 80, "state", "cred.nope"):
            self.assertEqual(self.do(action=a)[0], 404, a)
        self.assertEqual(self.s.handle("POST", "/api/settings/action", {}, ["x"])[0], 400)


class TestRemoveRestore(Base):
    def test_busy_keepalive_refuses_seat_moves_and_keeps_its_lock(self):
        self.claude_seat("B", "b@x.example", app=True)
        self.codex_seat("B", "b@x.example")
        for pid, lock in (("claude", os.path.join(self.apps, ".seat-write.lock")),
                          ("codex", os.path.join(self.s.codex, ".rotator-locks", "B.lock"))):
            put(lock, "keepalive")
            self.assertEqual(self.do(action="remove", provider=pid, label="B")[0], 409)
            if pid == "claude":
                self.assertEqual(self.do(action="claude.app.capture", label="B", replace=True)[0], 409)
                self.assertEqual(self.pop.calls, [])
            os.unlink(lock)
            code, r = self.do(action="remove", provider=pid, label="B")
            self.assertEqual(code, 200, r)
            self.assertFalse(os.path.exists(lock))
            put(lock, "keepalive")
            self.assertEqual(self.do(action="restore", provider=pid, id=r["id"])[0], 409)
            os.unlink(lock)
            self.assertEqual(self.do(action="restore", provider=pid, id=r["id"])[0], 200)
            self.assertFalse(os.path.exists(lock))

    def test_replace_releases_for_rotator_and_relocks_for_put_back(self):
        self.claude_seat("B", "b@x.example", app=True)
        lock = os.path.join(self.apps, ".seat-write.lock")
        self.pop.seen = lambda argv: self.assertFalse(os.path.exists(lock))
        self.pop.reply = lambda argv: (1, b"failed")
        real, held = ds.move_seat, []

        def move(src, dst):
            held.append(os.path.exists(lock))
            return real(src, dst)

        ds.move_seat = move
        try:
            r = self.wait(self.do(action="claude.app.capture", label="B", replace=True))
        finally:
            ds.move_seat = real
        self.assertIn("was put back", r["text"])
        self.assertEqual(held, [True, True])
        self.assertFalse(os.path.exists(lock))
        self.pop.seen = lambda argv: put(lock, "keepalive")
        r = self.wait(self.do(action="claude.app.capture", label="B", replace=True))
        self.assertIn("restore it there", r["text"])
        self.assertTrue(os.path.exists(lock))
        self.assertFalse(os.path.isdir(os.path.join(self.apps, "B")))

    def test_remove_does_not_nest_a_second_login_under_an_existing_backup(self):
        self.claude_seat("B", "b@x.example", app=True)
        rid = "B-" + ds.stamp(self.clock[0])
        backup = os.path.join(self.root, ".removed", rid)
        put(os.path.join(backup, "token.txt"), "previous")
        self.assertEqual(self.do(action="remove", provider="claude", label="B")[0], 409)
        self.assertEqual(os.listdir(backup), ["token.txt"])
        self.assertEqual(open(os.path.join(backup, "token.txt")).read(), "previous")
        self.assertTrue(os.path.isfile(os.path.join(self.apps, "B", "config.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "B", "token.txt")))

    def test_claude_remove_moves_both_stores_and_restore_brings_them_back(self):
        self.claude_seat("A", "a@x.example", app=True)
        self.claude_seat("B", "b@x.example", app=True)
        put(os.path.join(self.root, ".active"), "A")
        self.assertEqual(self.do(action="remove", provider="claude", label="A")[0], 400)       # in use
        code, r = self.do(action="remove", provider="claude", label="B")
        self.assertEqual(code, 200, r)
        rid = r["id"]
        self.assertEqual(rid, "B-" + ds.stamp(self.clock[0]))
        self.assertFalse(os.path.exists(os.path.join(self.root, "B")))
        self.assertEqual(open(os.path.join(self.root, ".removed", rid, "token.txt")).read(), SECRET + "B")     # moved, not deleted
        self.assertTrue(os.path.isfile(os.path.join(self.apps, ".removed", rid, "config.json")))
        self.assertEqual([x["id"] for x in self.provider("claude")["removed"]], [rid])
        self.claude_seat("B", "other@x.example")                                               # the label was reused meanwhile
        self.assertEqual(self.do(action="restore", provider="claude", id=rid)[0], 409)
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".removed", rid)))
        shutil.move(os.path.join(self.root, "B"), os.path.join(self.tmp, "aside"))
        self.assertEqual(self.do(action="restore", provider="claude", id=rid)[0], 200)
        self.assertEqual(open(os.path.join(self.root, "B", "token.txt")).read(), SECRET + "B")
        self.assertTrue(os.path.isfile(os.path.join(self.apps, "B", "config.json")))
        self.assertEqual(self.provider("claude")["removed"], [])

    def test_remove_guard_trusts_the_live_pointer_files_too(self):
        self.claude_seat("A", "a@x.example")
        self.claude_seat("B", "b@x.example")
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "A"}, "accounts": []}]}      # the last reading says A ...
        put(os.path.join(self.root, ".active"), "B")                                              # ... but a rotator has switched to B since
        self.assertEqual(self.do(action="remove", provider="claude", label="B")[0], 400)
        self.assertEqual(self.do(action="remove", provider="claude", label="A")[0], 400)           # the reading still counts
        self.assertTrue(os.path.isdir(os.path.join(self.root, "B")))
        self.codex_seat("A", "cx@x.example")
        self.store.blob = {"providers": []}
        put(os.path.join(self.home, ".codex", ".active-account"), "a")                            # the pointer's case differs from the folder's
        self.assertEqual(self.do(action="remove", provider="codex", label="A")[0], 400)
        self.assertEqual(self.do(action="codex.switch", label="A")[0], 400)
        self.assertTrue(os.path.isdir(os.path.join(self.homes, "A")))

    def test_a_failed_move_changes_nothing(self):
        self.claude_seat("B", "b@x.example", app=True)
        real, calls = ds.move_seat, []

        def flaky(a, b):
            self.assertTrue(os.path.exists(os.path.join(self.apps, ".seat-write.lock")))
            calls.append(a)
            if len(calls) == 2:
                raise OSError("locked")
            return real(a, b)
        ds.move_seat = flaky
        try:
            code, r = self.do(action="remove", provider="claude", label="B")
        finally:
            ds.move_seat = real
        self.assertEqual(code, 500)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "B", "token.txt")) and os.path.isfile(os.path.join(self.apps, "B", "config.json")))

    def test_codex_in_use_follows_the_live_login_not_only_the_pointer(self):
        self.codex_seat("A", "a@x.example")
        self.codex_seat("B", "b@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "B")                            # the pointer says B ...
        live = os.path.join(self.home, ".codex", "auth.json")
        put(live, json.dumps({"tokens": {"id_token": jwt("A@X.example")}}))                       # ... but the live sign-in is A's account (case aside)
        self.assertEqual(self.do(action="remove", provider="codex", label="A")[0], 400)
        self.assertEqual(self.do(action="codex.switch", label="A")[0], 400)
        self.assertEqual(self.do(action="remove", provider="codex", label="B")[0], 400)           # the pointer still counts
        put(live, "not json")                                                                     # an unreadable live login adds nothing
        self.assertEqual(self.s.in_use("codex"), {"b"})
        os.remove(live)
        self.assertEqual(self.s.in_use("codex"), {"b"})                                           # nor does a missing one

    def test_remove_checks_the_seat_in_use_again_under_the_lock(self):
        self.codex_seat("A", "a@x.example")
        self.codex_seat("B", "b@x.example")
        calls = []
        real = self.s.in_use
        self.s.in_use = lambda pid: (calls.append(pid), set() if len(calls) == 1 else {"b"})[1]     # B becomes the seat in use after the early check, before the lock is taken
        try:
            code, r = self.do(action="remove", provider="codex", label="B")
        finally:
            self.s.in_use = real
        self.assertEqual((code, calls), (400, ["codex", "codex"]), r)
        self.assertTrue(os.path.isdir(os.path.join(self.s.homes, "B")))      # nothing was moved

    def test_codex_seat_list_flags_every_seat_in_use_pointer_reading_and_live_login(self):
        self.codex_seat("A", "a@x.example")
        self.codex_seat("B", "b@x.example")
        flags = lambda: {s["label"]: s["active"]["app"] for s in self.provider("codex")["seats"]}
        put(os.path.join(self.home, ".codex", ".active-account"), "B")
        self.assertEqual(flags(), {"A": False, "B": True})                                          # no live login: the pointer decides
        live = os.path.join(self.home, ".codex", "auth.json")
        put(live, json.dumps({"tokens": {"id_token": jwt("A@X.example")}}))                       # the live sign-in is A's account (case aside): the drawer must not offer Remove/Switch on it
        self.assertEqual(flags(), {"A": True, "B": True})                                            # both are in use as the guards see it (pointer B, live login A): neither may be removed or switched to
        put(live, "not json")
        self.assertEqual(flags(), {"A": False, "B": True})                                          # unreadable: back to the pointer
        self.codex_seat("A1", "a1@x.example")                                                       # a home Settings does not list (not a letters-only name) can hold the live login
        put(live, json.dumps({"tokens": {"id_token": jwt("a1@x.example")}}))
        self.assertEqual(flags(), {"A": False, "B": True})                                          # the pointer's listed seat is still flagged
        put(live, "")
        self.codex_seat("C", "c@x.example")
        self.store.blob = {"providers": [{"id": "codex", "inUse": {"app": "C"}, "accounts": []}]}     # the dashboard's reading says C, the pointer says B: both count
        self.assertEqual(flags(), {"A": False, "B": True, "C": True})

    def test_the_claude_app_pointer_is_only_a_fallback(self):
        self.claude_seat("A", "a@x.example", app=True)
        put(os.path.join(self.apps, ".active"), "A")                                              # the app pointer drifts: it says A
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "C", "app": "B"}, "accounts": []}]}      # the reading knows the app is on B
        self.assertEqual(self.s.in_use("claude"), {"c", "b"})
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "C"}, "accounts": []}]}                  # no app reading: the pointer is all there is
        self.assertEqual(self.s.in_use("claude"), {"c", "a"})
        self.assertEqual(self.do(action="remove", provider="claude", label="A")[0], 400)
        put(os.path.join(self.root, ".active"), "D")                                              # the CLI pointer always counts
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "C", "app": "B"}, "accounts": []}]}
        self.assertEqual(self.s.in_use("claude"), {"c", "b", "d"})

    def test_codex_duplicate_check_sees_homes_with_any_name(self):
        self.codex_seat("A1", "one@x.example")                                                    # not a name Settings creates, but a home all the same
        self.assertEqual(self.do(action="codex.add", label="N")[0], 200)
        put(os.path.join(self.homes, ".pending", "N", "auth.json"), json.dumps({"tokens": {"id_token": jwt("ONE@x.example")}}))
        code, r = self.do(action="codex.check", label="N")
        self.assertEqual(code, 400)
        self.assertIn("seat A1", r["text"])
        self.assertFalse(os.path.exists(os.path.join(self.homes, "N")))
        put(os.path.join(self.homes, ".removed", "M-20260101T000000Z", "auth.json"), json.dumps({"tokens": {"id_token": jwt("one@x.example")}}))
        code, r = self.do(action="restore", provider="codex", id="M-20260101T000000Z")
        self.assertEqual(code, 409)
        self.assertIn("seat A1", r["text"])

    def test_codex_check_waits_for_the_action_lock(self):
        self.codex_seat("A", "one@x.example")
        self.assertEqual(self.do(action="codex.add", label="N")[0], 200)
        pend = os.path.join(self.homes, ".pending", "N")
        put(os.path.join(pend, "auth.json"), json.dumps({"tokens": {"id_token": jwt("two@x.example")}}))
        release = self.s.enter()                                                                  # a Remove, Restore or switch is running
        try:
            self.assertEqual(self.do(action="codex.check", label="N")[0], 409)
        finally:
            release()
        self.assertTrue(os.path.isfile(os.path.join(pend, "auth.json")) and not os.path.exists(os.path.join(self.homes, "N")))      # nothing moved
        self.assertEqual(self.do(action="codex.check", label="N")[0], 200)

    def test_a_rollback_that_fails_says_which_folder_is_where(self):
        self.claude_seat("B", "b@x.example", app=True)
        real, calls = ds.move_seat, []

        def broken(a, b):                                                                         # the first move works, the second fails, and so does the move back
            calls.append(a)
            if len(calls) >= 2:
                raise OSError("locked")
            return real(a, b)
        ds.move_seat = broken
        try:
            code, r = self.do(action="remove", provider="claude", label="B")
        finally:
            ds.move_seat = real
        self.assertEqual(code, 500)
        self.assertIn("Seat B's folder in %s was moved to Removed seats (B-" % self.apps, r["text"])
        self.assertIn("could not be moved back", r["text"])
        self.assertTrue(glob.glob(os.path.join(self.apps, ".removed", "B-*")))
        rid = os.path.basename(glob.glob(os.path.join(self.apps, ".removed", "B-*"))[0])
        put(os.path.join(self.root, ".removed", rid, "token.txt"), SECRET)                       # the same removal in both stores, to restore
        os.rename(os.path.join(self.root, "B"), os.path.join(self.root, "B.keep"))
        calls.clear()
        ds.move_seat = broken
        try:
            code, r = self.do(action="restore", provider="claude", id=rid)
        finally:
            ds.move_seat = real
        self.assertEqual(code, 500)
        self.assertIn("could not be moved back to Removed seats", r["text"])

    def test_a_replace_capture_whose_job_cannot_start_puts_the_old_login_back_and_frees_the_lock(self):
        self.claude_seat("A", "a@x.example", app=True)

        def nope(*a, **k):
            raise RuntimeError("cannot start")
        self.s.job = nope
        code, r = self.do(action="claude.app.capture", label="A", replace=True)
        self.assertEqual(code, 500)
        self.assertEqual(open(os.path.join(self.apps, "A", "owner-uuid.txt")).read(), "u-A")      # back where it was
        self.assertEqual(glob.glob(os.path.join(self.apps, ".removed", "A-*")), [])
        self.s.enter()()                                                                          # and the lock is free

    def test_a_replace_capture_that_cannot_start_says_where_the_old_login_is_and_frees_the_lock(self):
        self.claude_seat("A", "a@x.example", app=True)
        def refuse(*a, **k):
            raise ds.Bad("Another action is queued.", 409)
        real_job = self.s.job
        self.s.job = refuse
        try:
            code, r = self.do(action="claude.app.capture", label="A", replace=True)
        finally:
            self.s.job = real_job
        self.assertEqual(code, 409)                                                               # the original status stays
        self.assertIn("Another action is queued.", r["text"])
        self.assertIn("The old login of seat A was put back.", r["text"])
        self.assertEqual(open(os.path.join(self.apps, "A", "owner-uuid.txt")).read(), "u-A")
        self.s.enter()()                                                                          # the lock is free
        real_back = self.s.put_back_app                                                           # a put-back that fails in an unexpected way still gives the lock back
        self.s.job = refuse
        self.s.put_back_app = lambda l, rid: 1 / 0
        try:
            with self.assertRaises(ZeroDivisionError):
                self.s.do_claude_app_capture({"label": "A", "replace": True})
        finally:
            self.s.job, self.s.put_back_app = real_job, real_back
        self.s.enter()()

    def test_put_back_says_so_when_the_rotator_left_a_partial_folder(self):
        put(os.path.join(self.apps, ".removed", "A-20260101T000000Z", "config.json"), "{}")
        put(os.path.join(self.apps, "A", "partial.txt"), "x")                                     # what a failed capture left behind
        t = self.s.put_back_app("A", "A-20260101T000000Z")
        self.assertIn("partial app login folder", t)
        self.assertIn("restore the old login from Removed seats", t)

    def test_a_job_is_running_until_its_lock_is_free(self):
        gate, inside = threading.Event(), threading.Event()

        def slow_rebuild():
            inside.set()
            gate.wait(5)
        self.s.rebuild = slow_rebuild
        self.pop.reply = lambda argv: (0, b"Done.")
        code, r = self.do(action="keepalive.status")
        self.assertEqual(code, 202)
        self.assertTrue(inside.wait(5))
        try:
            self.assertEqual(self.s.get_job(r["job"])["state"], "running")                        # the command ended, but the lock is still held ...
            with self.assertRaises(ds.Bad):
                self.s.enter()
        finally:
            gate.set()
        end = time.time() + 5
        while self.s.get_job(r["job"])["state"] == "running" and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(self.s.get_job(r["job"])["state"], "ok")                                 # ... and "ok" only once it is free
        self.s.enter()()

    def test_restore_rejects_bad_ids(self):
        for rid in ("../x", "B", "B-1", None, "B-20260101T000000Z"):
            self.assertIn(self.do(action="restore", provider="claude", id=rid)[0], (404,))

    def test_restore_checks_again_under_the_lock(self):
        # a seat of that name (or of that Codex account) appearing after the first check, before the move: refused, nothing nests inside it, nothing is left half moved
        self.claude_seat("B", "b@x.example", app=True)
        code, r = self.do(action="remove", provider="claude", label="B")
        rid = r["id"]
        real = self.s.sync
        self.s.sync = lambda fn: (put(os.path.join(self.root, "B", "token.txt"), "other"), real(fn))[1]      # the CLI store gets a seat B in the gap
        code, r = self.do(action="restore", provider="claude", id=rid)
        self.s.sync = real
        self.assertEqual(code, 409, r)
        self.assertIn("already a seat B", r["text"])
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".removed", rid)) and os.path.isdir(os.path.join(self.apps, ".removed", rid)))      # nothing moved
        self.assertFalse(os.path.exists(os.path.join(self.root, "B", ".removed")) or os.path.exists(os.path.join(self.root, "B", rid)))      # nothing nested
        self.assertFalse(os.path.exists(os.path.join(self.apps, "B")))
        shutil.rmtree(os.path.join(self.root, "B"))
        # a folder appearing in ONE store between the per-store moves: the first move is put back
        orig_move, calls = ds.move_seat, []
        def racing_move(src, dst, *a, **k):
            calls.append(dst)
            if len(calls) == 1:
                os.makedirs(os.path.join(self.apps, "B"))
            return orig_move(src, dst, *a, **k)
        ds.move_seat = racing_move
        try:
            code, r = self.do(action="restore", provider="claude", id=rid)
        finally:
            ds.move_seat = orig_move
        self.assertEqual((code, len(calls)), (409, 2), r)                                           # the second store's dst existed right before its move: refused, the first move undone
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".removed", rid)) and not os.path.exists(os.path.join(self.root, "B")))
        self.assertFalse(os.path.exists(os.path.join(self.apps, "B", rid)) or os.path.exists(os.path.join(self.apps, "B", ".removed")))
        self.codex_seat("A", "one@x.example")                                                       # the Codex duplicate check as well
        self.codex_seat("M", "two@x.example")
        self.assertEqual(self.do(action="remove", provider="codex", label="M")[0], 200)
        mid = self.provider("codex")["removed"][0]["id"]
        self.s.sync = lambda fn: (self.codex_seat("Z", "TWO@x.example"), real(fn))[1]              # the same account joins as another seat in the gap
        code, r = self.do(action="restore", provider="codex", id=mid)
        self.s.sync = real
        self.assertEqual(code, 409, r)
        self.assertIn("seat Z", r["text"])
        self.assertFalse(os.path.exists(os.path.join(self.homes, "M")))
        self.assertTrue(os.path.isdir(os.path.join(self.homes, ".removed", mid)))

    def test_codex_add_check_remove_restore(self):
        self.codex_seat("A", "one@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        self.assertEqual(self.do(action="codex.add", label="A")[0], 400)                        # existing home: never logged over
        code, r = self.do(action="codex.add", label="N")
        self.assertEqual(code, 200)
        argv, kw = self.pop.calls[-1]
        pend = os.path.join(self.homes, ".pending", "N")
        self.assertEqual((argv, kw["env"]["CODEX_HOME"]), (["cmd.exe", "/k", "codex login"], pend))     # signed in under .pending, never in a live seat folder
        self.assertFalse(os.path.exists(os.path.join(self.homes, "N")))
        n = len(self.pop.calls)
        self.assertEqual(self.do(action="codex.add", label="N")[0], 200)                        # an abandoned sign-in (no auth.json yet): the window opens on it again
        argv, kw = self.pop.calls[-1]
        self.assertEqual((len(self.pop.calls), argv, kw["env"]["CODEX_HOME"]), (n + 1, ["cmd.exe", "/k", "codex login"], pend))
        self.assertEqual(self.do(action="codex.check", label="N")[0], 409)                      # not signed in yet
        put(os.path.join(pend, "auth.json"), json.dumps({"tokens": {"id_token": jwt("two@x.example")}}))
        n = len(self.pop.calls)
        code, r = self.do(action="codex.add", label="N")                                        # a finished sign-in is never logged over: no window, says to press Check
        self.assertEqual((code, len(self.pop.calls)), (200, n))
        self.assertIn("Check login", r["text"])
        self.assertTrue(os.path.isfile(os.path.join(pend, "auth.json")))
        self.assertNotIn("N", self.s.codex_labels())                                            # a pending login is no seat until Check moves it in
        self.assertEqual([p["label"] for p in self.s.state()["providers"][1]["seats"]], ["A"])
        self.assertEqual(self.do(action="codex.check", label="N")[0], 200)                      # a fresh account moves in
        self.assertFalse(os.path.exists(pend))
        self.assertTrue(os.path.isfile(os.path.join(self.homes, "N", "auth.json")))
        self.assertEqual(self.do(action="remove", provider="codex", label="N")[0], 200)
        self.assertEqual(self.do(action="restore", provider="codex", id=self.provider("codex")["removed"][0]["id"])[0], 200)
        shutil.rmtree(os.path.join(self.homes, ".removed"))
        self.assertEqual(self.do(action="codex.add", label="M")[0], 200)
        put(os.path.join(self.homes, ".pending", "M", "auth.json"), json.dumps({"tokens": {"id_token": jwt("ONE@x.example")}}))
        code, r = self.do(action="codex.check", label="M")                                      # the same account as A
        self.assertEqual(code, 400)
        self.assertIn("seat A", r["text"])
        self.assertIn("If seat A stops working, remove it, then restore the new copy from Removed seats.", r["text"])
        self.assertFalse(os.path.exists(os.path.join(self.homes, "M")))
        self.assertFalse(os.path.exists(os.path.join(self.homes, ".pending", "M")))
        self.assertEqual(len(self.provider("codex")["removed"]), 1)
        self.assertTrue(glob.glob(os.path.join(self.homes, ".removed", "M-*", "auth.json")))    # the pending copy was moved aside, not deleted
        duplicate = self.provider("codex")["removed"][0]["id"]
        code, r = self.do(action="restore", provider="codex", id=duplicate)
        self.assertEqual(code, 409)                                                              # Restore runs the same account check: a rejected duplicate stays out of the pool
        self.assertIn("seat A", r["text"])
        self.assertFalse(os.path.exists(os.path.join(self.homes, "M")))
        self.assertEqual(self.do(action="remove", provider="codex", label="A")[0], 400)         # in use
        code, r = self.do(action="remove", provider="codex", label="N")
        self.assertEqual(code, 200)
        self.assertTrue(os.path.isfile(os.path.join(self.homes, ".removed", r["id"], "auth.json")))
        self.assertEqual(self.do(action="restore", provider="codex", id=r["id"])[0], 200)
        self.assertTrue(os.path.isfile(os.path.join(self.homes, "N", "auth.json")))
        put(os.path.join(self.home, ".codex", ".active-account"), "N")
        code, original = self.do(action="remove", provider="codex", label="A")
        self.assertEqual(code, 200)
        self.assertEqual(self.do(action="restore", provider="codex", id=duplicate)[0], 200)
        with open(os.path.join(self.homes, "M", "auth.json")) as f:
            self.assertEqual(json.load(f)["tokens"]["id_token"], jwt("ONE@x.example"))
        with open(os.path.join(self.homes, ".removed", original["id"], "auth.json")) as f:
            self.assertEqual(json.load(f)["tokens"]["id_token"], jwt("one@x.example"))

    def test_codex_login_with_an_unreadable_account_is_refused_by_check_and_restore(self):
        self.codex_seat("A", "one@x.example")
        self.assertEqual(self.do(action="codex.add", label="N")[0], 200)
        pend = os.path.join(self.homes, ".pending", "N")
        put(os.path.join(pend, "auth.json"), json.dumps({"tokens": {"id_token": "no.claims.here"}}))
        code, r = self.do(action="codex.check", label="N")
        self.assertEqual(code, 409)
        self.assertIn("which account", r["text"])
        self.assertTrue(os.path.isfile(os.path.join(pend, "auth.json")))                         # nothing moved or deleted
        self.assertFalse(os.path.exists(os.path.join(self.homes, "N")))
        put(os.path.join(self.homes, ".removed", "M-20260101T000000Z", "auth.json"), json.dumps({"tokens": {"id_token": "no.claims.here"}}))
        code, r = self.do(action="restore", provider="codex", id="M-20260101T000000Z")
        self.assertEqual(code, 409)
        self.assertIn("which account", r["text"])
        self.assertTrue(os.path.isdir(os.path.join(self.homes, ".removed", "M-20260101T000000Z")))
        self.assertFalse(os.path.exists(os.path.join(self.homes, "M")))
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")      # a login that carries its email only in the profile claim is readable
        put(os.path.join(pend, "auth.json"), json.dumps({"tokens": {"id_token": "h.%s.s" % enc({"https://api.openai.com/profile": {"email": "two@x.example"}})}}))
        self.assertEqual(self.do(action="codex.check", label="N")[0], 200)

    def test_codex_add_reopens_the_window_on_a_pending_login_whose_account_cannot_be_read(self):
        self.codex_seat("A", "one@x.example")
        pend = os.path.join(self.homes, ".pending", "N")
        put(os.path.join(pend, "auth.json"), json.dumps({"tokens": {"id_token": "no.claims.here"}}))
        n = len(self.pop.calls)
        code, r = self.do(action="codex.add", label="N")
        self.assertEqual((code, len(self.pop.calls)), (200, n + 1))                              # the sign-in window opens on it again
        self.assertNotIn("already finished", r["text"])
        self.assertEqual(self.pop.calls[-1][1]["env"]["CODEX_HOME"], pend)

    def test_codex_switch_argv(self):
        self.codex_seat("B", "b@x.example")
        self.codex_seat("A", "a@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        code, r = self.do(action="codex.switch", label="A")                                     # the seat already in use: nothing runs
        self.assertEqual((code, r["text"]), (400, "Seat A is already in use."))
        self.assertEqual(self.pop.calls, [])
        self.wait(self.do(action="codex.switch", label="B"))
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", os.path.join(self.here, "codex-app-rotator.ps1"), "--switch", "B"])
        self.assertNotIn("--force", [a.lower() for a in self.pop.argvs()[-1]])                  # the dashboard never asks for a forced stop
        self.pop.reply = lambda argv: (3, b"The Codex app (PIDs 7) was still running 15 s after it was asked to close. Nothing was changed.\nClose the Codex app yourself, then retry.\n")
        j = self.wait(self.do(action="codex.switch", label="B"))                                # the app would not close: the owner is told what to do
        self.assertEqual(j["state"], "error")
        self.assertIn("Close the Codex app yourself, then retry.", j["text"])


class TestWeightEmail(Base):
    def test_weight_keeps_other_settings(self):
        cfg = os.path.join(self.here, "rotator.local.json")
        put(cfg, json.dumps({"hostId": "h", "seatWeights": {"codex": {"B": 5}}}))
        self.assertEqual(self.do(action="set.weight", provider="claude", label="A", weight=2.5)[0], 200)
        d = json.load(open(cfg))
        self.assertEqual(d, {"hostId": "h", "seatWeights": {"codex": {"B": 5}, "claude": {"A": 2.5}}})
        self.do(action="set.weight", provider="claude", label="A", weight=None)
        self.assertEqual(json.load(open(cfg))["seatWeights"], {"codex": {"B": 5}, "claude": {}})
        for bad in (-1, 101, "3", True, float("inf"), [1]):
            self.assertEqual(self.do(action="set.weight", provider="claude", label="A", weight=bad)[0], 400, bad)
        self.assertEqual(self.do(action="set.weight", provider="nope", label="A", weight=1)[0], 404)

    def test_weight_when_no_file_yet(self):
        self.assertEqual(self.do(action="set.weight", provider="codex", label="C", weight=5)[0], 200)
        self.assertEqual(json.load(open(os.path.join(self.here, "rotator.local.json"))), {"seatWeights": {"codex": {"C": 5}}})

    def test_a_config_file_with_a_typo_is_never_overwritten(self):
        cfg = os.path.join(self.here, "rotator.local.json")
        for raw in ('{"hostId": "h", "codexRedeemScript": "x",', "[1, 2]", ""):
            put(cfg, raw)
            for b in (dict(action="set.weight", provider="claude", label="A", weight=2), dict(action="update.auto", enabled=True)):
                code, r = self.do(**b)
                self.assertEqual(code, 409, (raw, b))
                self.assertIn("nothing was changed", r["text"])
                self.assertEqual(open(cfg, "rb").read(), raw.encode())                 # not one byte rewritten
        self.assertEqual(self.provider("claude")["seats"], [])                           # reading a broken file still works (no weights, no crash)

    def test_claude_email(self):
        self.claude_seat("A", "old@x.example")
        self.assertEqual(self.do(action="set.email", provider="claude", label="A", email="new@x.example")[0], 200)
        self.assertEqual(open(os.path.join(self.root, "A", "email.txt")).read().strip(), "new@x.example")
        for bad in ("nope", "a@b", "a b@c.de", 5, "x" * 300 + "@y.example"):
            self.assertEqual(self.do(action="set.email", provider="claude", label="A", email=bad)[0], 400, bad)
        self.assertEqual(self.do(action="set.email", provider="claude", label="Q", email="a@b.example")[0], 400)
        self.assertEqual(self.do(action="set.email", provider="claude", label="A", email="")[0], 200)
        self.assertFalse(os.path.exists(os.path.join(self.root, "A", "email.txt")))


class TestAutomation(Base):
    def test_status_and_toggles(self):
        def reply(argv):
            if argv[:2] == ["schtasks", "/Query"]:
                st = {"Claude usage auto-rotate": "Ready", "Claude app-history sync": "Disabled", "Claude rotate proxy": "Running"}.get(argv[3])
                return (0, ('"\\%s","N/A","%s"\r\n' % (argv[3], st)).encode()) if st else (1, b"ERROR: not found")
            return 0, b""
        self.pop.reply = reply
        self.s.proxy_health = lambda: {"up": True, "ok": True}
        a = self.s.automation()
        self.assertEqual({t["id"]: t["state"] for t in a["tasks"]}, {"autorotate": "ready", "historysync": "disabled", "keepalive": "missing", "codexkeepalive": "missing", "proxy": "running"})
        self.assertTrue(a["autoResume"])
        self.assertEqual(self.do(action="task.set", task="autorotate", enabled=False)[0], 200)
        self.assertEqual(self.pop.argvs()[-1], ["schtasks", "/Change", "/TN", "Claude usage auto-rotate", "/DISABLE"])
        self.do(action="task.set", task="historysync", enabled=True)
        self.assertEqual(self.pop.argvs()[-1], ["schtasks", "/Change", "/TN", "Claude app-history sync", "/ENABLE"])
        self.assertEqual(self.do(action="task.set", task="Claude usage dashboard", enabled=False)[0], 404)       # only the listed tasks
        self.assertEqual(self.do(action="task.set", task="proxy", enabled="no")[0], 404)
        self.do(action="proxy.restart", confirmed=True)
        self.assertEqual(self.pop.argvs()[-2:], [["schtasks", "/End", "/TN", "Claude rotate proxy"], ["schtasks", "/Run", "/TN", "Claude rotate proxy"]])

    def test_proxy_rejects_disabled_restart_and_needs_confirmation(self):
        self.assertEqual(self.do(action="task.set", task="proxy", enabled=False)[0], 400)
        self.assertEqual(self.do(action="proxy.restart")[0], 400)
        self.assertEqual(self.pop.calls, [])
        for state in ("Disabled", "Unknown"):
            self.pop.reply = lambda argv: (0, ('"proxy","N/A","%s"' % state).encode())
            self.assertEqual(self.do(action="proxy.restart", confirmed=True)[1]["outcome"], "error")
        self.assertEqual([a[1] for a in self.pop.argvs()], ["/Query", "/Query"])

    def test_proxy_off_stops_only_after_disable_and_reports_partial_failure(self):
        def off():
            return self.do(action="task.set", task="proxy", enabled=False, confirmed=True)[1]["outcome"]
        self.s.proxy_health = lambda: {"up": False}
        self.pop.reply = lambda argv: (1, b"refused")
        self.assertEqual(off(), "error")
        self.assertEqual([a[1] for a in self.pop.argvs()], ["/Change"])
        self.pop.reply = lambda argv: (int(argv[1] == "/End"), b"refused")
        self.assertEqual(off(), "error")
        self.pop.reply = lambda argv: (0, b"")
        self.assertEqual(off(), "ok")
        self.assertEqual(self.pop.argvs()[-2:], [["schtasks", "/Change", "/TN", "Claude rotate proxy", "/DISABLE"],
                                                ["schtasks", "/End", "/TN", "Claude rotate proxy"]])
        self.s.proxy_health = lambda: {"up": True}
        self.assertEqual(off(), "error")

    def test_inherited_stdout_does_not_hold_job_lock(self):
        # A descendant holds the write end while the direct child has already exited.
        read_fd, writer = os.pipe()
        with os.fdopen(writer, "wb", buffering=0) as w:
            proc = FakeProc(0, b"")
            proc.stdout = os.fdopen(read_fd, "rb")
            proc.communicate = lambda: (proc.stdout.read(), None)
            self.s.popen = lambda *a, **kw: proc
            w.write(b"Switched.")
            result = self.wait(self.do(action="claude.cli.best"))
            self.assertEqual(result["text"], "Done: Switched.")

    def test_a_refused_change_says_so(self):
        self.pop.reply = lambda argv: (1, b"ERROR: Access is denied.")
        code, r = self.do(action="task.set", task="autorotate", enabled=True)
        self.assertEqual((r["outcome"], "Access is denied" in r["text"]), ("error", True))

    def test_auto_resume_marker(self):
        marker = os.path.join(self.root, ".auto-resume-off")
        self.assertEqual(self.do(action="auto.resume", enabled=False)[0], 200)
        self.assertTrue(os.path.isfile(marker))
        self.assertFalse(self.s.automation.__self__.automation.__func__ is None)
        self.do(action="auto.resume", enabled=True)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.do(action="auto.resume", enabled="x")[0], 400)

    def test_keepalive_status_argv(self):
        self.wait(self.do(action="keepalive.status"))
        self.assertEqual(self.pop.argvs()[-1], ["pwsh", "-NoProfile", "-File", os.path.join(self.here, "claude-app-seat-keepalive.ps1"), "-Status"])

    def test_one_action_at_a_time(self):
        self.pop.gate = threading.Event()
        code, r = self.do(action="claude.cli.best")
        self.assertEqual(code, 202)
        self.assertEqual(self.do(action="proxy.restart")[0], 409)
        self.assertEqual(self.do(action="remove", provider="claude", label="A")[0], 400)           # refused on its own merits before the lock is even tried
        self.pop.gate.set()
        end = time.time() + 5
        while self.s.get_job(r["job"])["state"] == "running" and time.time() < end:
            time.sleep(0.01)
        time.sleep(0.1)
        self.assertEqual(self.do(action="auto.resume", enabled=True)[0], 200)

    def test_store_lock_is_respected(self):
        self.store.refreshing = threading.Lock()
        self.store.refreshing.acquire()
        self.assertEqual(self.do(action="claude.cli.best")[0], 409)
        self.store.refreshing.release()
        self.wait(self.do(action="claude.cli.best"))
        self.assertTrue(self.store.refreshing.acquire(blocking=False), "released after the job")


class TestHeadroom(Base):
    def test_cli_best_refuses_a_literal_best_seat(self):
        self.claude_seat("BeSt")
        self.assertEqual(self.do(action="claude.cli.best")[0], 400)
        self.assertEqual(self.pop.calls, [])
        self.wait(self.do(action="claude.cli.switch", label="BeSt"))
        self.assertEqual(self.pop.argvs()[-1][-3:], ["--switch", "BeSt", "--no-usage"])

    def test_app_best_obeys_rejection_until_reset_even_without_numeric_usage(self):
        self.claude_seat("A", cli=False, app=True)
        self.claude_seat("B", cli=False, app=True)
        put(os.path.join(self.apps, ".active"), "A")
        rejected = {"used": 0.01, "stat": "rejected", "reset": self.clock[0] + 60}
        normal = {"used": 0.6}
        accounts = [{"label": "A", "windows": [normal]}, {"label": "B", "windows": [rejected]}]
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"app": "A"}, "accounts": accounts}]}
        self.assertIsNone(self.s.pick_best("claude", "app"))
        accounts[0]["windows"], accounts[1]["windows"] = [rejected], [normal]
        self.assertEqual(self.s.pick_best("claude", "app"), ("B", 0.4))
        accounts[1]["statusCaps"] = [{"stat": "rejected", "reset": self.clock[0] + 1}]
        self.assertIsNone(self.s.pick_best("claude", "app"))
        self.clock[0] += 1
        self.assertEqual(self.s.pick_best("claude", "app"), ("B", 0.4))
        rejected.pop("used")
        self.assertTrue(self.s.capped([rejected]))
        self.assertIsNone(self.s.headroom([normal, rejected]))
        rejected["reset"] = self.clock[0]
        self.assertFalse(self.s.capped([rejected]))
        self.assertEqual(self.s.headroom([normal, rejected]), 0.4)

    def test_capped_is_told_apart_from_no_reading(self):
        now = self.clock[0]
        self.assertTrue(self.s.capped([{"used": 0.2, "reset": now + 99}, {"used": 1.0, "reset": now + 99}]))
        self.assertFalse(self.s.capped([{"used": 1.0, "reset": now - 1}]))              # renewed since
        self.assertFalse(self.s.capped([]) or self.s.capped(None) or self.s.capped([{"used": None}]))
        self.store.blob = {"providers": [{"id": "claude", "accounts": [{"label": "A", "windows": [{"used": 1.0, "reset": now + 99}]}]}]}
        self.claude_seat("A")
        a = self.provider("claude")["seats"][0]
        self.assertEqual((a["headroom"], a["capped"]), (None, True))

    def test_headroom_rules(self):
        h = self.s.headroom
        self.assertEqual(h([{"used": 0.3}, {"used": 0.6}]), 0.4)
        self.assertIsNone(h([{"used": 0.3}, {"used": 1.0}]))                      # capped: never offered
        self.assertEqual(h([{"used": 1.0, "reset": 1_700_000_000}]), 1.0)          # renewed since the reading
        self.assertIsNone(h([]))
        self.assertIsNone(h([{"label": "no number"}]))

    def test_pick_best_skips_the_seat_in_use_and_capped_ones(self):
        for l in "ABCD":
            self.codex_seat(l, l.lower() + "@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        acc = lambda l, u: {"label": l, "windows": [{"used": u}]}
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.8), acc("B", 0.9), acc("C", 0.4), acc("D", 1.0)]}]}
        self.assertEqual(self.s.pick_best("codex", "app"), ("C", 0.6))
        self.wait(self.do(action="codex.best"))
        self.assertEqual(self.pop.argvs()[-1][-2:], ["--switch", "C"])
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.8), acc("D", 1.0)]}]}
        self.assertEqual(self.do(action="codex.best")[0], 400)                                 # no other seat is usable

    def test_every_child_gets_the_flags_the_server_gives_at_the_moment_it_starts(self):
        flags = [0x08004000]
        s = ds.Settings(home=self.home, here=self.here, popen=self.pop, now=lambda: self.clock[0], store=self.store, which=lambda n: None, log=self.logs.append, flags=lambda: flags[0])
        self.codex_seat("A", "a@x.example")
        self.codex_seat("B", "b@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        self.store.blob = {"providers": [{"id": "codex", "accounts": [{"label": "A", "windows": [{"used": 0.9}]}, {"label": "B", "windows": [{"used": 0.1}]}]}]}
        for want in (0x08004000, 0x08000040):                     # Below Normal, then Idle: read per call, not captured at construction
            flags[0] = want
            self.pop.calls.clear()
            code, r = s.handle("POST", "/api/settings/action", {}, {"action": "codex.best"})
            self.assertEqual(code, 202, r)
            end = time.time() + 5
            while s.get_job(r["job"])["state"] == "running" and time.time() < end:
                time.sleep(0.01)
            s.enter()()
            self.assertEqual([c[1]["creationflags"] for c in self.pop.calls], [want])                  # a job
            self.assertEqual(s.quick(["schtasks", "/Query"])[0], 0)
            self.assertEqual(self.pop.calls[-1][1]["creationflags"], want)                             # a quick query
        seen, real = [], ds.subprocess.run
        ds.subprocess.run = lambda *a, **k: (seen.append(k["creationflags"]), types.SimpleNamespace(stdout=b"System|\nclaude.exe|C:/x/claude.exe\n", returncode=0))[1]
        try:
            ds.Settings(home=self.home, here=self.here, flags=lambda: 0x1234).procs()            # the process list (the default procs) too
        finally:
            ds.subprocess.run = real
        self.assertEqual(seen, [0x1234])

    def test_process_list_that_failed_or_is_empty_is_refused_not_read_as_nothing_running(self):
        real = ds.subprocess.run
        try:
            good = b"System|\nclaude.exe|C:/x/claude.exe\n"
            ds.subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout=good, returncode=0)
            self.assertEqual(ds.real_procs(), [("system", ""), ("claude.exe", "C:/x/claude.exe")])
            for out, rc in ((good, 1), (b"", 0), (b"\n\n|x\n", 0), (b"", 1)):                  # a non-zero exit (even with output), then no process at all
                ds.subprocess.run = lambda *a, out=out, rc=rc, **k: types.SimpleNamespace(stdout=out, returncode=rc)
                with self.assertRaises(ds.Bad) as c:
                    ds.real_procs()
                self.assertEqual((c.exception.code, c.exception.text), (500, "Could not list the running programs, so nothing was changed."))
            def boom(*a, **k):
                raise OSError("no pwsh")
            ds.subprocess.run = boom
            with self.assertRaises(ds.Bad):                                                        # the existing refusals still hold
                ds.real_procs()
        finally:
            ds.subprocess.run = real

    def test_best_with_several_seats_flagged_in_use_compares_the_live_login_and_never_offers_a_flagged_seat(self):
        for l in "ABC":
            self.codex_seat(l, l.lower() + "@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")                         # the pointer says A ...
        put(os.path.join(self.home, ".codex", "auth.json"), json.dumps({"tokens": {"id_token": jwt("b@x.example")}}))      # ... the live sign-in is B's account
        acc = lambda l, u: {"label": l, "windows": [{"used": u}]}
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.9), acc("B", 0.1), acc("C", 0.5)]}]}      # headroom A 0.1, B 0.9, C 0.5
        code, r = self.do(action="codex.best")
        self.assertEqual(code, 400)                                                              # the best seat is one in use: "already best", never a switch to A or B
        self.assertIn("already has the most room", r["text"])
        self.assertTrue(r.get("info"))
        self.assertEqual(self.pop.calls, [])
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.0), acc("B", 0.9), acc("C", 0.5)]}]}      # A has the most room, but only a stale pointer flags it and do_codex_switch refuses any seat the pointer names, so it is never a target; B, the live login, has 0.1, so the free seat with the most room, C, is better
        self.wait(self.do(action="codex.best"))
        self.assertEqual(self.pop.argvs()[-1][-2:], ["--switch", "C"])                          # never to A
        n_ = len(self.pop.calls)
        code, r = self.do(action="codex.switch", label="A")                                      # why: a seat the pointer names is refused by the switch itself, so offering it would only fail
        self.assertEqual(code, 400)
        self.assertIn("already in use", r["text"])
        self.assertEqual(len(self.pop.calls), n_)
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.9), acc("B", 0.8), acc("C", 0.1)]}]}      # a free seat is better than both flagged ones: C
        self.assertEqual(self.s.pick_best("codex", "app"), ("C", 0.9))

    def test_best_compares_against_the_live_login_not_a_stale_pointer(self):
        for l in "ABC":
            self.codex_seat(l, l.lower() + "@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")                         # a stale pointer: A, with room ...
        put(os.path.join(self.home, ".codex", "auth.json"), json.dumps({"tokens": {"id_token": jwt("b@x.example")}}))      # ... but the live sign-in is B's account, which is used up
        acc = lambda l, u: {"label": l, "windows": [{"used": u}]}
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.2), acc("B", 1.0), acc("C", 0.5)]}]}      # headroom A 0.8, B capped, C 0.5
        self.assertEqual(self.s.pick_best("codex", "app"), ("C", 0.5))                         # B is capped: any usable seat beats it (the old code compared with A's 0.8 and said "already best")
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.2), acc("B", 0.3), acc("C", 0.5)]}]}      # B 0.7 is in use and beats C: the message names B
        with self.assertRaises(ds.Bad) as cm:
            self.s.pick_best("codex", "app")
        self.assertEqual(str(cm.exception), "Seat B, the one in use, already has the most room left. Nothing was changed.")
        self.assertTrue(cm.exception.info)
        os.remove(os.path.join(self.home, ".codex", "auth.json"))                              # the live login unknown: the flagged seat with the most room is the one to beat, as before
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.2), acc("B", 0.7), acc("C", 0.5)]}]}
        with self.assertRaises(ds.Bad) as cm:
            self.s.pick_best("codex", "app")
        self.assertIn("Seat A, the one in use", str(cm.exception))

    def test_best_never_moves_to_a_worse_seat_or_guesses_without_a_reading(self):
        for l in "ABC":
            self.codex_seat(l, l.lower() + "@x.example")
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        acc = lambda l, u: {"label": l, "windows": [{"used": u}]}
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 0.2), acc("B", 0.5), acc("C", 0.2)]}]}
        code, r = self.do(action="codex.best")                                                  # the seat in use is already the best (a tie is not "more")
        self.assertEqual(code, 400)
        self.assertIn("already has the most room", r["text"])
        self.assertTrue(r.get("info"))                                                          # not a failure: the page shows it as a plain message
        self.store.blob = {"providers": [{"id": "codex", "accounts": [{"label": "A"}, acc("B", 0.1)]}]}
        code, r = self.do(action="codex.best")                                                  # no reading for the seat in use: refused, not guessed
        self.assertEqual(code, 400)
        self.assertIn("no usage reading", r["text"])
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("B", 0.1)]}]}
        put(os.path.join(self.home, ".codex", ".active-account"), "")                           # nothing says which seat is in use
        code, r = self.do(action="codex.best")
        self.assertEqual(code, 400)
        self.assertIn("No seat is marked in use", r["text"])                                    # its own message, not the "no usage reading" one
        self.assertNotIn("no usage reading", r["text"])
        self.assertEqual(self.pop.calls, [])                                                    # nothing started: the Codex app was not restarted
        put(os.path.join(self.home, ".codex", ".active-account"), "A")
        self.store.blob = {"providers": [{"id": "codex", "accounts": [acc("A", 1.0), acc("B", 0.9)]}]}
        self.wait(self.do(action="codex.best"))                                                 # the seat in use is used up: any usable seat is better
        self.assertEqual(self.pop.argvs()[-1][-2:], ["--switch", "B"])

    def test_claude_app_best(self):
        self.claude_seat("A", app=True)
        self.claude_seat("B", app=True)
        self.claude_seat("C", app=False)
        put(os.path.join(self.apps, ".active"), "A")
        acc = lambda l, u: {"label": l, "windows": [{"used": u}]}
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "A", "app": "A"}, "accounts": [acc("A", 0.8), acc("B", 0.5), acc("C", 0.1)]}]}
        self.wait(self.do(action="claude.app.best"))
        self.assertEqual(self.pop.argvs()[-1][-3:], ["--switch", "B", "--relaunch"])         # C has no app login
        n = len(self.pop.calls)
        self.store.blob = {"providers": [{"id": "claude", "inUse": {"cli": "A", "app": "A"}, "accounts": [acc("A", 0.1), acc("B", 0.5)]}]}
        self.assertEqual(self.do(action="claude.app.best")[0], 400)                             # already the best: the app is not restarted
        self.assertEqual(len(self.pop.calls), n)


class TestKimiTab(Base):
    def setUp(self):
        Base.setUp(self)
        self.old = os.environ.get("KIMI_CODE_HOME")
        self.kh = os.path.join(self.tmp, "kimi")
        os.environ["KIMI_CODE_HOME"] = self.kh
        self.s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: self.clock[0], store=self.store, which=lambda n: None)   # reads the folder at start

    def tearDown(self):
        if self.old is None:
            os.environ.pop("KIMI_CODE_HOME", None)
        else:
            os.environ["KIMI_CODE_HOME"] = self.old
        Base.tearDown(self)

    def ids(self):
        return [p["id"] for p in self.s.state()["providers"]]

    def test_not_installed_means_no_sign_in_button_and_no_sign_in_window(self):
        self.assertFalse(self.provider("kimi")["signin"])
        code, r = self.do(action="cred.signin", provider="kimi")
        self.assertEqual((code, r["outcome"]), (404, "error"))
        self.assertEqual(self.pop.calls, [])

    def test_installed_means_a_sign_in_button_that_opens_kimi(self):
        exe = os.path.join(self.kh, "bin", "kimi.exe")
        put(exe)
        p = self.provider("kimi")
        self.assertEqual((p["signin"], p["seats"], "current" in p), (True, [], False))               # a button, no status
        code, r = self.do(action="cred.signin", provider="kimi")
        self.assertEqual((code, r["outcome"]), (200, "ok"))
        argv, kw = self.pop.calls[-1]
        self.assertEqual(argv, ["cmd.exe", "/k", exe])                                                 # a console running kimi, nothing from the page in the command
        self.assertEqual(kw["creationflags"], ds.NEW_CONSOLE)

    def test_kimi_on_the_path_counts_as_installed(self):
        s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: 0, store=self.store, which=lambda n: "C:/x/kimi.exe" if n == "kimi" else None)
        self.assertTrue([p for p in s.state()["providers"] if p["id"] == "kimi"][0]["signin"])

    def test_signin_is_only_for_providers_that_have_one(self):
        self.assertEqual(self.do(action="cred.signin", provider="grok")[0], 404)
        self.assertEqual(self.do(action="cred.signin", provider="gemini")[0], 404)
        self.assertEqual(self.do(action="cred.signin", provider="nope")[0], 404)


class TestLaterProviders(Base):
    """Gemini, Grok and Kimi seat switching is designed, not built (issues #36, #38): refused before dispatch, listed with no seats and no sign-in status."""
    PIDS = ("gemini", "grok", "kimi")
    ACTIONS = ("cred.capture", "cred.switch", "cred.best", "best", "remove", "restore", "set.email", "set.weight")        # incl. the names an old page may still send

    def old_seat_data(self):
        """Seat folders and live logins an earlier build left behind, all with an old mtime so any rewrite shows."""
        paths = [os.path.join(self.home, ".agent-dashboard-seats", pid, "one", "meta.json") for pid in self.PIDS]
        paths += [os.path.join(self.home, ".agent-dashboard-seats", pid, "one", "files", "f0") for pid in self.PIDS]
        paths += [os.path.join(self.home, ".agent-dashboard-seats", "gemini", ".readings.json"), os.path.join(self.home, ".gemini", "oauth_creds.json"),
                  os.path.join(self.home, ".grok", "auth.json"), os.path.join(self.home, ".kimi-code", "credentials", "a.json"),
                  os.path.join(self.home, ".agent-dashboard-seats", "gemini", ".removed", "one-20260101T000000Z", "meta.json")]
        for p in paths:
            put(p, json.dumps({"email": "one@x.example"}))
            os.utime(p, (1_000_000_000, 1_000_000_000))
        return paths

    def snap(self):
        out = {}
        for d, subdirs, files in os.walk(self.tmp):
            for n in subdirs + files:
                st = os.stat(os.path.join(d, n))
                out[os.path.join(d, n)] = (st.st_mtime_ns, st.st_size)
        return out

    def test_every_seat_action_is_refused_before_dispatch_and_changes_no_file(self):
        self.old_seat_data()
        before = self.snap()
        for pid in self.PIDS:
            for a in self.ACTIONS:
                code, r = self.do(action=a, provider=pid, label="one", id="one-20260101T000000Z", email="a@b.example", weight=2, replace=True)
                self.assertEqual(code, 400, (pid, a))
                self.assertIn("isn't available yet", r["text"], (pid, a))
                self.assertIn(ds.LATER[pid], r["text"])
        self.assertEqual(self.do(action="cred.switch", provider="kimi", label="../x")[0], 400)      # refused for what it is, before the label is even looked at
        self.assertEqual(self.pop.calls, [])
        self.assertEqual(self.snap(), before)

    def test_any_other_action_naming_them_is_refused_but_the_sign_in_window_is_not(self):
        self.assertEqual(self.do(action="cred.nope", provider="gemini")[0], 400)
        self.assertEqual(self.do(action="cred.signin", provider="kimi")[0], 404)                    # not installed here: its own answer, not the refusal

    def test_state_lists_no_seats_and_no_sign_in_status(self):
        self.old_seat_data()
        self.store.blob = {"providers": [{"id": "gemini", "accounts": [{"label": "antigravity", "ok": False, "note": "signed out", "windows": [{"used": 0.5}]}]}]}
        for pid in self.PIDS:
            p = self.provider(pid)
            self.assertEqual((p["kind"], p["seats"], p["removed"], p["can"], p["name"]), ("later", [], [], [], ds.LATER[pid]))
            self.assertNotIn("current", p)
        self.assertEqual([self.provider(pid)["signin"] for pid in self.PIDS], [False, False, False])      # Kimi is not installed here
        self.assertNotIn("one@x.example", json.dumps(self.s.state()))

    def test_get_seats_writes_nothing(self):
        paths = self.old_seat_data()
        self.store.blob = {"providers": [{"id": "gemini", "accounts": [{"label": "antigravity", "windows": [{"used": 0.5, "reset": 1_900_000_000}]}]}]}
        before = self.snap()
        code, j = self.s.handle("GET", "/api/settings/seats", {}, None)
        self.assertEqual(code, 200)
        self.assertEqual([p["id"] for p in j["providers"]], ["claude", "codex", "gemini", "grok", "kimi", "muse"])
        self.assertEqual(self.snap(), before)
        for p in paths:
            self.assertEqual(os.stat(p).st_mtime, 1_000_000_000, p)

    def test_the_settings_sync_history_action_is_gone(self):
        put(os.path.join(self.home, ".grok", "bin", "sync-app-history.ps1"))
        code, r = self.do(action="sync.history")
        self.assertEqual((code, r["outcome"]), (404, "error"))
        self.assertEqual(self.pop.calls, [], "the script is not run")


class MuseLogin(Base):
    def test_muse_login_opens_a_console_only_when_muse_is_installed(self):
        s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: 0, store=self.store, which=lambda n: None)
        self.s = s
        self.assertEqual(self.do(action="muse.login")[0], 404)
        self.assertEqual(self.pop.calls, [])
        self.s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: 0, store=self.store, which=lambda n: "C:/x/muse.cmd" if n == "muse" else None)
        muse = [p for p in self.s.state()["providers"] if p["id"] == "muse"][0]
        self.assertTrue(muse["signin"])
        code, r = self.do(action="muse.login")
        self.assertEqual((code, r["outcome"]), (200, "ok"))
        self.assertEqual(self.pop.calls[-1][0], ["cmd.exe", "/k", "C:/x/muse.cmd", "login"])


class FakeUpdateStore:
    """The slice of the dashboard's Store that the Updates section talks to."""
    def __init__(self, checked=100):
        self.blob, self.checked, self.differing, self.forced, self.fetches, self.rebuilds = {"providers": []}, checked, [], [], [], 0
        self.check_failed, self.fetched, self.fetch_failed, self.failed_at = False, None, False, None          # what rotator-sync's drift state says about the last fetch
        self.lock = threading.RLock()

    def update_info(self):
        return {"auto": True, "state": "idle", "text": "", "checkout": False, "installed": "abc1234", "differing": list(self.differing), "checked": self.checked, "done": None,
                "fetched": self.fetched, "checkFailed": self.check_failed, "fetchFailed": self.fetch_failed, "fetchError": "Could not resolve host: github.com" if self.fetch_failed else "", "fetchFailedAt": self.failed_at}

    def drift_check(self, now, force=False, fetch=False):
        self.forced.append(force)
        self.fetches.append(fetch)
        self.checked = int(now)

    def rebuild(self, now):
        self.rebuilds += 1


class TestUpdates(Base):
    def setUp(self):
        Base.setUp(self)
        self.us = FakeUpdateStore()
        self.s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: self.clock[0], store=self.us, which=lambda n: None)

    def test_auto_update_writes_one_key_and_keeps_the_others(self):
        put(self.s.local_cfg, json.dumps({"seatWeights": {"codex": {"B": 5}}, "hostId": "x"}))
        self.assertEqual(self.do(action="update.auto", enabled=False)[0], 200)
        cfg = json.load(open(self.s.local_cfg))
        self.assertEqual(cfg, {"seatWeights": {"codex": {"B": 5}}, "hostId": "x", "autoUpdate": False})
        self.do(action="update.auto", enabled=True)
        self.assertIs(json.load(open(self.s.local_cfg))["autoUpdate"], True)
        self.assertEqual(self.do(action="update.auto", enabled="yes")[0], 400)           # only a real on/off
        self.assertEqual(self.do(action="update.auto")[0], 400)

    def test_auto_update_with_no_config_file_yet(self):
        self.assertFalse(os.path.exists(self.s.local_cfg))
        self.do(action="update.auto", enabled=False)
        self.assertEqual(json.load(open(self.s.local_cfg)), {"autoUpdate": False})

    def test_check_now_runs_the_drift_check_forced_and_says_the_result(self):
        self.clock[0] = 1_800_000_500
        code, r = self.do(action="update.check")
        self.assertEqual((code, r["outcome"], r["text"]), (200, "ok", "Up to date with GitHub."))
        self.assertEqual((self.us.forced, self.us.fetches), ([True], [True]))                # Check now forces the check and asks GitHub
        self.assertEqual(self.us.rebuilds, 1)                                              # the page's banner is refreshed at once
        self.us.differing = ["a.py", "b.py"]
        self.clock[0] += 5
        self.assertIn("2 files differ from GitHub", self.do(action="update.check")[1]["text"])

    def test_check_now_with_github_unreachable_is_an_error_not_up_to_date(self):
        self.us.fetch_failed, self.us.fetched, self.us.failed_at = True, 1_800_000_000, 1_800_000_400
        self.clock[0] = 1_800_000_500
        code, r = self.do(action="update.check")
        self.assertEqual((code, r["outcome"]), (200, "error"))
        self.assertRegex(r["text"], r"^The last attempt to reach GitHub \(\w{3} \d\d, \d\d:\d\d\) failed: Could not resolve host: github\.com; compared with the local copy from \w{3} \d\d, \d\d:\d\d\.$")
        self.assertNotIn("Up to date", r["text"])
        self.us.fetched = self.us.failed_at = None                                          # never fetched, no time recorded: nothing to name
        self.clock[0] += 5
        self.assertEqual(self.do(action="update.check")[1]["text"], "The last attempt to reach GitHub failed: Could not resolve host: github.com; compared with the local copy.")
        self.us.check_failed = True                                                         # the check itself failed: its reason, not "could not reach GitHub"
        self.assertEqual(self.do(action="update.check")[1], {"outcome": "error", "text": "The update check failed: Could not resolve host: github.com. It runs again by itself within about 30 minutes."})
        self.us.check_failed = self.us.fetch_failed = False                                 # reachable again: the plain answer returns
        self.clock[0] += 5
        self.assertEqual(self.do(action="update.check")[1], {"outcome": "ok", "text": "Up to date with GitHub."})

    def test_a_check_that_did_not_finish_is_an_error(self):
        self.us.drift_check = lambda now, force=False, fetch=False: None                                   # offline: nothing is recorded
        code, r = self.do(action="update.check")
        self.assertEqual((code, r["outcome"]), (200, "error"))
        self.assertIn("did not finish", r["text"])

    def test_no_store_means_not_available_not_a_crash(self):
        s = ds.Settings(home=self.home, here=self.here, popen=self.pop, procs=lambda: [], now=lambda: 0, store=None, which=lambda n: None)
        self.assertEqual(s.handle("POST", "/api/settings/action", {}, {"action": "update.check"})[0], 404)
        self.assertEqual(s.handle("GET", "/api/settings/update", {}, None), (200, {"update": None}))

    def test_the_section_data_is_served(self):
        code, j = self.s.handle("GET", "/api/settings/update", {}, None)
        self.assertEqual((code, j["update"]["installed"], j["update"]["auto"]), (200, "abc1234", True))
        self.pop.reply = lambda argv: (1, b"")
        self.assertEqual(self.s.automation()["update"]["checked"], 100)


class TestHelpers(unittest.TestCase):
    def test_scrub(self):
        t = ds.scrub("tok %s bearer abc.def me@x.example \x1b[31mred\x1b[0m %s" % (SECRET, "A" * 50))
        for bad in (SECRET, "abc.def", "me@x.example", "\x1b", "A" * 50):
            self.assertNotIn(bad, t)

    def test_jwt_email(self):
        self.assertEqual(ds.jwt_email(jwt("a@b.example")), "a@b.example")
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")
        tok = lambda claims: "h.%s.s" % enc(claims)
        prof = "https://api.openai.com/profile"
        self.assertEqual(ds.jwt_email(tok({prof: {"email": "p@b.example"}})), "p@b.example")       # the profile claim, as Decode-Email reads it
        self.assertEqual(ds.jwt_email(tok({"email": "a@b.example", prof: {"email": "p@b.example"}})), "a@b.example")   # `email` first
        self.assertEqual(ds.jwt_email(tok({"email": "", prof: {"email": "p@b.example"}})), "p@b.example")             # an empty claim is no claim
        self.assertEqual(ds.jwt_email(tok({prof: "not an object"})) + ds.jwt_email(tok({"email": 5})) + ds.jwt_email(tok([1])), "")
        self.assertEqual(ds.jwt_email("garbage"), "")
        self.assertEqual(ds.jwt_email(None), "")


class TestHttp(Base):
    """Through the dashboard's real request handler (usage-history.make_handler) on a spare port."""

    def setUp(self):
        Base.setUp(self)
        os.environ["QUOTA_STATE_DIR"] = os.path.join(self.tmp, "state")
        spec = importlib.util.spec_from_file_location("usage_history_under_test", os.path.join(HERE, "usage-history.py"))
        self.uh = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.uh
        spec.loader.exec_module(self.uh)
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            self.port = sk.getsockname()[1]
        from http.server import ThreadingHTTPServer
        ds._default["s"] = self.s
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), self.uh.make_handler(self.store, self.port))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        ds._default.clear()
        os.environ.pop("QUOTA_STATE_DIR", None)
        Base.tearDown(self)

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": host or "127.0.0.1:%d" % self.port}
        h.update(headers or {})
        c.request(method, path, json.dumps(body).encode() if body is not None else None, h)
        r = c.getresponse()
        return r.status, r.read(), r.getheader("Content-Type")

    def test_routes_and_guards(self):
        self.claude_seat("A", "a@x.example")
        code, body, ct = self.req("GET", "/settings.js")
        self.assertEqual((code, ct.split(";")[0]), (200, "text/javascript"))
        self.assertEqual(self.req("GET", "/api/settings/seats")[0], 403)                                       # a GET without X-Quota-App is refused, like a POST
        self.assertEqual(self.req("GET", "/api/settings/automation")[0], 403)
        self.assertEqual(self.pop.calls, [])                                                                 # ... and nothing (schtasks) ran
        code, body, _ = self.req("GET", "/api/settings/seats", headers=APP)
        self.assertEqual(code, 200)
        self.assertEqual([s["label"] for p in json.loads(body)["providers"] if p["id"] == "claude" for s in p["seats"]], ["A"])
        self.assertEqual(self.req("GET", "/api/settings/seats", headers=APP, host="evil.example")[0], 403)    # the existing Host guard still applies
        self.assertEqual(self.req("POST", "/api/settings/action", {"action": "proxy.restart"})[0], 403)        # no X-Quota-App: refused
        self.assertEqual(self.pop.calls, [])
        code, body, _ = self.req("POST", "/api/settings/action", {"action": "set.weight", "provider": "claude", "label": "A", "weight": 4}, {"X-Quota-App": "1"})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.load(open(os.path.join(self.here, "rotator.local.json")))["seatWeights"]["claude"]["A"], 4)
        self.assertEqual(self.req("POST", "/api/settings/action", None, {"X-Quota-App": "1"})[0], 400)         # no body
        code, body, _ = self.req("GET", "/api/settings/job?id=nope", headers=APP)
        self.assertEqual(code, 404)
        self.assertEqual(self.req("GET", "/api/data")[0], 200)                                                 # the page's own routes still work

    def test_seat_names_new_letters_only_existing_keep_their_name(self):
        self.claude_seat("Work1", "w@x.example")                      # made by the CLI rotator, which allows digits
        self.assertIn("Work1", self.s.claude_labels()[1])             # still listed in Settings
        self.assertEqual(self.s.claude_label({"label": "work1"}), "Work1")
        with self.assertRaises(ds.Bad):                # a NEW name with a digit is refused
            self.s.claude_label({"label": "New2"})
        self.assertEqual(self.s.claude_label({"label": "Fresh"}), "Fresh")

    def test_job_over_http_and_no_token_in_any_response(self):
        self.claude_seat("A", "a@x.example")
        self.pop.reply = lambda argv: (0, b"Stored. " + SECRET.encode())
        code, body, _ = self.req("POST", "/api/settings/action", {"action": "claude.cli.import", "label": "N", "token": SECRET}, {"X-Quota-App": "1"})
        self.assertEqual(code, 202, body)
        jid = json.loads(body)["job"]
        end = time.time() + 5
        while time.time() < end:
            code, body2, _ = self.req("GET", "/api/settings/job?id=" + jid, headers=APP)
            if json.loads(body2)["state"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(json.loads(body2)["state"], "ok")
        for b in (body, body2, self.req("GET", "/api/settings/seats", headers=APP)[1]):
            self.assertNotIn(SECRET.encode(), b)


if __name__ == "__main__":
    unittest.main(verbosity=1)
