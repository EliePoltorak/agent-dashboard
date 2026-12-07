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
shortcut: a session <to> has but archived stays archived there (counted, not changed); un-archive it in the app.
"""
import json, os, sys, uuid


def act(r):
    return r.get("lastActivityAt") or r.get("lastTurnEdgeAt") or r.get("createdAt") or 0


def load(root, acct):
    """cliSessionId -> [(path, record)] for one account bucket; unreadable files are reported and skipped."""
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
                with open(p, encoding="utf-8") as fh:
                    r = json.load(fh)
            except (OSError, ValueError) as e:
                print("  (skipped unreadable %s: %s)" % (p, type(e).__name__))
                continue
            if isinstance(r, dict):
                out.setdefault(r.get("cliSessionId"), []).append((p, r))
    return out


def mirror(root, src, dst, dry=False):
    """-> (copied, archived_on_dst) counts."""
    S, D = load(root, src), load(root, dst)
    sid2cli = {r.get("sessionId"): c for c, l in S.items() for _, r in l}
    dsid = {c: max(l, key=lambda x: act(x[1]))[1].get("sessionId") for c, l in D.items() if c}
    want = [c for c, l in S.items() if c and c not in D and any(not r.get("isArchived") for _, r in l)]
    archived = sum(1 for c, l in S.items() if c and c in D and any(not r.get("isArchived") for _, r in l)
                   and all(r.get("isArchived") for _, r in D[c]))
    pick = {c: max([x for x in S[c] if not x[1].get("isArchived")], key=lambda x: act(x[1])) for c in want}
    copied = 0
    for c in sorted(want, key=lambda c: str(pick[c][1].get("createdAt") or "")):     # parents (older) first
        path, r = pick[c]
        r = json.loads(json.dumps(r))
        r["sessionId"] = "local_" + str(uuid.uuid4())
        r["isArchived"] = False
        for k, f in (("spawnedFrom", "sessionId"), ("startChain", "firstSessionId")):
            o = r.get(k)
            if isinstance(o, dict) and sid2cli.get(o.get(f)) in dsid:
                o[f] = dsid[sid2cli[o[f]]]
        out_dir = os.path.join(root, dst, os.path.basename(os.path.dirname(path)))
        out = os.path.join(out_dir, r["sessionId"] + ".json")
        if not dry:
            try:
                os.makedirs(out_dir, exist_ok=True)
                tmp = out + ".mirror-tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")))
                os.replace(tmp, out)
            except OSError as e:
                print("  (could not copy %s: %s)" % ((r.get("title") or c)[:60], type(e).__name__))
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
        put("M", "W1", {"sessionId": "local_mz", "cliSessionId": "cz", "isArchived": True})
        os.makedirs(os.path.join(t, "K", "W1", "junk"))
        with open(os.path.join(t, "K", "W1", "local_bad.json"), "w") as fh:
            fh.write("{")
        assert mirror(t, "K", "M", dry=True) == (3, 1) and len(load(t, "M")) == 2       # a dry run writes nothing
        assert mirror(t, "K", "M") == (3, 1)
        M = load(t, "M")
        assert set(M) == {"ch", "cz", "cp", "cc", "cn"}, set(M)
        (pp, p), = M["cp"]; (cpth, ch), = M["cc"]; (npth, n), = M["cn"]
        assert ch["spawnedFrom"]["sessionId"] == p["sessionId"] != "local_p"           # the child points at the parent's copy
        assert os.path.basename(os.path.dirname(npth)) == "W2" and not n["isArchived"] and n["cwd"] is None
        assert M["cz"][0][1]["isArchived"] and len(load(t, "K")["cp"]) == 1             # nothing on either seat edited
        assert mirror(t, "K", "M") == (0, 1)                                            # idempotent
        assert mirror(t, "K", "nobody-yet") == (5, 0)                                   # a seat with no bucket yet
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
    copied, archived = mirror(root, a[0], a[1], "--dry-run" in argv)
    print("Carried %d session(s) the seat left was showing onto this seat%s." % (
        copied, "; %d it showed are archived here (un-archive them in the app)" % archived if archived else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
