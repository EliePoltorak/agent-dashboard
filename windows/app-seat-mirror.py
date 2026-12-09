"""app-seat-mirror.py <from-uuid> <to-uuid> [--root DIR] [--dry-run] | --selftest

On a seat switch, make the seat switched TO show every Claude Code session the seat switched FROM was showing in the
desktop app. Each account (seat) has its own bucket of session records under
%APPDATA%\\Claude\\claude-code-sessions\\<account-uuid>\\<workspace-guid>\\local_<id>.json, and the app lists only its own
bucket's. sync-app-history.ps1 carries recent, substantive sessions of one folder; this carries the rest of what was on
screen (sessions with no folder or another folder, older open ones).

For each session (cliSessionId) with an un-archived record in <from> and NO record in <to>, the newest un-archived record
is copied into <to>'s bucket, in the same workspace folder (its guid is the same on every account), under a new record id,
un-archived. Parents are copied before children, so a side session's spawnedFrom / startChain is pointed at the parent's
record on <to>. A record with no cliSessionId has no conversation to open and is skipped.
Run only while the app is closed (the app keeps its records in memory and rewrites them). Never deletes or edits a file.
shortcut: a session <to> has but archived is not changed here (counted); the history sync that follows un-archives it on every
seat when it was un-archived since its last run, else it stays archived on <to>.
"""
import json, os, re, sys, uuid


def act(r):
    return r.get("lastActivityAt") or r.get("lastTurnEdgeAt") or r.get("createdAt") or 0


def key(c):
    """A session's key: its cliSessionId, letter case aside (the history sync compares them that way too)."""
    return c.lower() if isinstance(c, str) else c


FAB_KEYS = {"sessionId", "cliSessionId", "cwd", "originCwd", "lastFocusedAt", "createdAt", "lastActivityAt", "model", "effort",
            "isArchived", "title", "titleSource", "permissionMode", "remoteMcpServersConfig", "chromePermissionMode", "completedTurns",
            "bridgeSessionIds", "alwaysAllowedReasons", "sessionPermissionUpdates", "classifierSummaryEnabled", "spawnSeed"}


def fabricated(r):
    """True for a record in sync-app-history.ps1's Write-Record shape (its Test-Fabricated, kept in step): a session that only
    ever ran in the terminal, which the sync keeps out of the app, so it is never carried either."""
    if not (r.get("permissionMode") == "default" and type(r.get("completedTurns")) is int and r.get("completedTurns") == 1
            and not r.get("lastAssistantUuid") and r.get("effort") == "xhigh" and r.get("titleSource") == "auto"
            and r.get("chromePermissionMode") == "skip_all_permission_checks"
            and isinstance(r.get("cwd"), str) and r.get("cwd") == r.get("originCwd") and r.get("classifierSummaryEnabled") is True
            and r.get("spawnSeed") == {} and isinstance(r.get("spawnSeed"), dict)
            and all(r.get(k) == [] and isinstance(r.get(k), list)
                    for k in ("alwaysAllowedReasons", "sessionPermissionUpdates", "bridgeSessionIds", "remoteMcpServersConfig"))):
        return False
    return set(r) - {"isStarred", "autoArchiveExempt"} == FAB_KEYS


def load(root, acct, unreadable=None):
    """key(cliSessionId) -> [(path, record)] for one account bucket. An unreadable file is reported and skipped; when it names
    a cliSessionId it is added to `unreadable`, so a session whose record there is damaged is not copied in again."""
    out = {}
    base = os.path.join(root, acct)
    if not os.path.isdir(base):
        return out
    for ws in os.listdir(base):
        d = os.path.join(base, ws)
        if not os.path.isdir(d):
            continue
        for n in os.listdir(d):
            if not (n.startswith("local_") and n.endswith(".json")):
                continue
            p = os.path.join(d, n)
            try:
                with open(p, encoding="utf-8-sig") as fh:
                    r = json.load(fh)
            except (OSError, ValueError) as e:
                print("  (skipped unreadable %s: %s)" % (p, type(e).__name__))
                if unreadable is not None:
                    try:
                        with open(p, encoding="utf-8", errors="replace") as fh:
                            m = re.search(r'"cliSessionId"\s*:\s*"([^"]+)"', fh.read())
                        if m:
                            unreadable.add(key(m.group(1)))
                    except OSError:
                        pass
                continue
            if isinstance(r, dict):
                out.setdefault(key(r.get("cliSessionId")), []).append((p, r))
    return out


def cli_of(root, sid, cache):
    """cliSessionId of record `sid` on ANY seat (a side session's parent link often names a third seat's record). Records are
    named <sessionId>.json, so this lists folders and reads only the matching file."""
    if sid not in cache:
        cache[sid] = None
        if isinstance(sid, str) and sid.startswith("local_") and os.sep not in sid and "/" not in sid:
            for acct in os.listdir(root):
                for ws in (os.listdir(os.path.join(root, acct)) if os.path.isdir(os.path.join(root, acct)) else ()):
                    p = os.path.join(root, acct, ws, sid + ".json")
                    try:
                        with open(p, encoding="utf-8-sig") as fh:
                            cache[sid] = key(json.load(fh).get("cliSessionId"))
                        return cache[sid]
                    except (OSError, ValueError, AttributeError):
                        continue
    return cache[sid]


def mirror(root, src, dst, dry=False):
    """-> (copied, archived_on_dst) counts."""
    bad = set()
    S, D = load(root, src), load(root, dst, bad)
    sid2cli = {r.get("sessionId"): c for c, l in S.items() for _, r in l}
    sid2cli.update({r.get("sessionId"): c for c, l in D.items() for _, r in l})
    dsid = {c: max(l, key=lambda x: act(x[1]))[1].get("sessionId") for c, l in D.items() if c}
    shown = {c: [x for x in l if not x[1].get("isArchived") and not fabricated(x[1])] for c, l in S.items() if c}   # a terminal-only one stays out
    want = [c for c, l in shown.items() if l and c not in D and c not in bad]
    archived = sum(1 for c, l in shown.items() if l and c in D and all(r.get("isArchived") for _, r in D[c]))
    pick = {c: max(shown[c], key=lambda x: act(x[1])) for c in want}
    copied = 0
    for c in sorted(want, key=lambda c: str(pick[c][1].get("createdAt") or "")):     # parents (older) first
        path, r = pick[c]
        r = json.loads(json.dumps(r))
        r["sessionId"] = "local_" + str(uuid.uuid4())
        r["isArchived"] = False
        for k, f in (("spawnedFrom", "sessionId"), ("startChain", "firstSessionId")):
            o = r.get(k)
            if isinstance(o, dict) and o.get(f) is not None:
                pc = sid2cli[o[f]] if o[f] in sid2cli else cli_of(root, o[f], sid2cli)
                if pc in dsid:
                    o[f] = dsid[pc]
        out_dir = os.path.join(root, dst, os.path.basename(os.path.dirname(path)))
        out = os.path.join(out_dir, r["sessionId"] + ".json")
        if not dry:
            tmp = out + ".mirror-tmp"
            try:
                os.makedirs(out_dir, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(r, separators=(",", ":")))   # ASCII: a lone surrogate (a title cut mid-emoji) is written escaped
                os.replace(tmp, out)
            except (OSError, ValueError) as e:
                print("  (could not copy %s: %s)" % ((r.get("title") or c)[:60], type(e).__name__))
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                continue
        dsid[c] = r["sessionId"]
        copied += 1
    return copied, archived


def selftest():
    import tempfile, shutil
    t = tempfile.mkdtemp()
    try:
        def put(acct, ws, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, rec["sessionId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        put("K", "W1", {"sessionId": "local_p", "cliSessionId": "cp", "createdAt": "2026-12-01", "title": "parent"})
        put("K", "W1", {"sessionId": "local_c", "cliSessionId": "cc", "createdAt": "2026-12-02", "spawnedFrom": {"sessionId": "local_p"}})
        put("K", "W2", {"sessionId": "local_n", "cliSessionId": "cn", "createdAt": "2026-11-01", "cwd": None})
        put("K", "W1", {"sessionId": "local_a", "cliSessionId": "ca", "isArchived": True})           # archived on K: not carried
        put("K", "W1", {"sessionId": "local_x", "title": "no transcript"})                          # no cliSessionId: skipped
        put("K", "W1", {"sessionId": "local_h", "cliSessionId": "ch"})                              # M already has it
        put("K", "W1", {"sessionId": "local_z", "cliSessionId": "cz"})                              # M has it archived
        put("M", "W1", {"sessionId": "local_mh", "cliSessionId": "ch"})
        put("Z", "W1", {"sessionId": "local_zh", "cliSessionId": "ch"})                              # a third seat's record of ch
        put("K", "W1", {"sessionId": "local_k3", "cliSessionId": "c3", "createdAt": "2026-12-03", "spawnedFrom": {"sessionId": "local_zh"}})
        put("M", "W1", {"sessionId": "local_mz", "cliSessionId": "cz", "isArchived": True})
        os.makedirs(os.path.join(t, "K", "W1", "junk"))
        with open(os.path.join(t, "K", "W1", "local_bad.json"), "w") as fh:
            fh.write("{")
        fab = {"sessionId": "local_f", "cliSessionId": "cf", "cwd": "C:\\x", "originCwd": "C:\\x", "lastFocusedAt": 1, "createdAt": 1,
               "lastActivityAt": 1, "model": "m", "effort": "xhigh", "isArchived": False, "title": "t", "titleSource": "auto",
               "permissionMode": "default", "remoteMcpServersConfig": [], "chromePermissionMode": "skip_all_permission_checks",
               "completedTurns": 1, "bridgeSessionIds": [], "alwaysAllowedReasons": [], "sessionPermissionUpdates": [],
               "classifierSummaryEnabled": True, "spawnSeed": {}, "isStarred": True}
        assert fabricated(fab) and not fabricated(dict(fab, lastAssistantUuid="u")) and not fabricated(dict(fab, completedTurns=True))
        put("K", "W1", fab)                                                                          # terminal-only: never carried
        put("K", "W1", {"sessionId": "local_s", "cliSessionId": "cs", "createdAt": "2026-12-04", "title": "cut \ud83d"})  # lone surrogate
        put("K", "W1", {"sessionId": "local_u", "cliSessionId": "CU-1"})                             # M has it, other letter case
        put("M", "W1", {"sessionId": "local_mu", "cliSessionId": "cu-1"})
        put("K", "W1", {"sessionId": "local_t", "cliSessionId": "ct"})                               # M's record of it is damaged
        with open(os.path.join(t, "M", "W1", "local_mt.json"), "w", encoding="utf-8") as fh:
            fh.write('{"sessionId":"local_mt","cliSessionId":"ct","tit')
        put("K", "W1", {"sessionId": "local_b", "cliSessionId": "cb"})                               # a BOM-prefixed record on M
        with open(os.path.join(t, "M", "W1", "local_mb.json"), "w", encoding="utf-8-sig") as fh:
            json.dump({"sessionId": "local_mb", "cliSessionId": "cb"}, fh)
        assert mirror(t, "K", "M", dry=True) == (5, 1) and len(load(t, "M")) == 4       # a dry run writes nothing
        assert mirror(t, "K", "M") == (5, 1)
        M = load(t, "M")
        assert set(M) == {"ch", "cz", "cp", "cc", "cn", "c3", "cs", "cu-1", "cb"}, set(M)
        assert len(M["cu-1"]) == 1 and len(M["cb"]) == 1 and "cf" not in M
        assert M["cs"][0][1]["title"] == "cut \ud83d"
        assert M["c3"][0][1]["spawnedFrom"]["sessionId"] == "local_mh"                   # a parent named by a third seat's record id
        (pp, p), = M["cp"]; (cpth, ch), = M["cc"]; (npth, n), = M["cn"]
        assert ch["spawnedFrom"]["sessionId"] == p["sessionId"] != "local_p"           # the child points at the parent's copy
        assert os.path.basename(os.path.dirname(npth)) == "W2" and not n["isArchived"] and n["cwd"] is None
        assert M["cz"][0][1]["isArchived"] and len(load(t, "K")["cp"]) == 1             # nothing on either seat edited
        assert mirror(t, "K", "M") == (0, 1)                                            # idempotent
        assert mirror(t, "K", "nobody-yet") == (10, 0)                                   # a seat with no bucket yet
        assert mirror(t, "missing", "M") == (0, 0)
    finally:
        shutil.rmtree(t, ignore_errors=True)
    print("app-seat-mirror selftest: ok")


def main(argv):
    if argv[1:2] == ["--selftest"]:
        return selftest()
    a = [x for x in argv[1:] if not x.startswith("--")]
    root = argv[argv.index("--root") + 1] if "--root" in argv else os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions")
    if "--root" in argv:
        a.remove(root)
    if len(a) != 2:
        print(__doc__.strip().splitlines()[0])
        return 2
    sys.stdout.reconfigure(errors="replace")      # a title outside the console code page must not stop the copies
    dry = "--dry-run" in argv
    copied, archived = mirror(root, a[0], a[1], dry)
    print("%s %d session(s) the seat left was showing onto this seat%s." % ("Would carry" if dry else "Carried",
        copied, "; %d it showed are archived on this seat" % archived if archived else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
