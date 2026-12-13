"""app-seat-mirror.py <from-uuid> <to-uuid> [--root DIR] [--dry-run] | --selftest

On a seat switch, make the seat switched TO show the Claude Code sessions the seat switched FROM was showing in the
desktop app, minus the exclusions below. Each account (seat) has its own bucket of session records under
%APPDATA%\\Claude\\claude-code-sessions\\<account-uuid>\\<workspace-guid>\\local_<id>.json, and the app lists only its own
bucket's. sync-app-history.ps1 carries recent, substantive sessions of one folder; this carries the rest of what was on
screen (sessions with no folder or another folder, older open ones). The destination's records are read as any *.json (as the
history sync reads them), the source's as local_*.json; files, not folders, names compared ignoring case.

For each session (cliSessionId) with an un-archived record in <from> and NO record in <to>, the newest un-archived record
is copied into <to>'s bucket under a new record id, un-archived and un-starred, into the workspace folder <to> already uses for
that cwd (its most-used one, cwd in <to>'s spelling) else the same folder name as on <from>. Parents are copied before
children (by their spawnedFrom / startChain links), so a side session points at the parent's record on <to>. A record with no
cliSessionId (or a non-string one) has no conversation to open and is skipped.
NOT carried: records in the shape sync-app-history.ps1's Write-Record writes for terminal-only sessions (the history sync keeps those out
of the app), unless pinned (isStarred) or an un-archived real record on <from> names one as its parent or chain root (it is then carried, as that record's
parent or chain root; that is narrower than the history sync, which counts any seat's real records, archived ones too, and only a resolved pin); sessions <to> has but archived (not
changed here, counted: see the shortcut below); a session whose damaged record on <to> still names its session id (a damaged
record that names none does not stop a copy); a session whose copy fails or is skipped (printed; its wanted children wait for
it, so the family retries at the next switch from <from> into <to>); every session when a folder of <to> cannot be listed or a
record there cannot be opened (a bucket or workspace folder that does not exist, or a plain file in its place, is not an error) (what <to> already shows is then unknown, so nothing is copied: "Carry skipped", exit 3). Known
limitation: a session deleted on <to> has no record there, so it is copied back at the next switch into <to> from a seat that
still has it (tracked: #90). A <to> record that is locked is retried 3 times (0.5 s apart) before the carry is called blind. Not
a mirror exclusion: the rotator does not run the mirror at all when the Claude app was reopened during the switch, or after
waiting up to 3 min for a running history sync (scheduled, hook or manual) to release its lock.
Run only while the app is closed (the app keeps its records in memory and rewrites them), and holding the history sync's run
lock. Deletes only its own stale *.mirror-tmp files; never edits another file.
shortcut: a session <to> has but archived is not changed here (counted); if the history sync runs next, it un-archives it on every
seat when it was un-archived since its last run, else it stays archived on <to>.
shortcut: a worktree folder's cwd (a repo subfolder) is copied as it is; only a record whose cwd IS a workspace <to> knows is respelled.
"""
import json, os, re, sys, time, uuid
from datetime import datetime, timezone

RETRY_SLEEP = 0.5      # s between the 3 retries of a <to> record that is locked (PermissionError); the selftest sets it to 0


def read_json(p, retries=0):
    """The JSON in file `p` (utf-8, BOM ok). A PermissionError (a transient lock) is retried `retries` times, RETRY_SLEEP apart."""
    for i in range(retries + 1):
        try:
            with open(p, encoding="utf-8-sig") as fh:
                return json.load(fh)
        except PermissionError:
            if i == retries:
                raise
            time.sleep(RETRY_SLEEP)


def named(r, c):
    """A session for a printed line: its title (cut) and its cliSessionId."""
    t = r.get("title")
    return "%s (%s)" % (str(t)[:60], c) if t else str(c)


def ms(v):
    """A timestamp as a number (epoch ms): numbers as they are, an ISO-8601 string parsed, anything else 0 (never str vs int)."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return v if v == v else 0     # NaN
    if isinstance(v, str):
        try:
            s = v.strip()
            d = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp() * 1000
        except (ValueError, OverflowError, OSError):
            return 0
    return 0


def act(r):
    for k in ("lastActivityAt", "lastTurnEdgeAt", "createdAt"):
        n = ms(r.get(k))
        if n:
            return n
    return 0


def key(c):
    """A session's key: its cliSessionId, letter case aside (the history sync compares them that way too)."""
    return c.lower() if isinstance(c, str) else c


FAB_KEYS = {"sessionId", "cliSessionId", "cwd", "originCwd", "lastFocusedAt", "createdAt", "lastActivityAt", "model", "effort",
            "isArchived", "title", "titleSource", "permissionMode", "remoteMcpServersConfig", "chromePermissionMode", "completedTurns",
            "bridgeSessionIds", "alwaysAllowedReasons", "sessionPermissionUpdates", "classifierSummaryEnabled", "spawnSeed"}


def fabricated(r):
    """True for a record in sync-app-history.ps1's Write-Record shape (its Test-Fabricated, kept in step): a session that only
    ever ran in the terminal, which the sync keeps out of the app, so it is never carried either (unless pinned, or a real un-archived record on the seat you
    left names it as its parent or chain root: mirror() then carries it)."""
    if not (r.get("permissionMode") == "default" and type(r.get("completedTurns")) is int and r.get("completedTurns") == 1
            and not r.get("lastAssistantUuid") and r.get("effort") == "xhigh" and r.get("titleSource") == "auto"
            and r.get("chromePermissionMode") == "skip_all_permission_checks"
            and isinstance(r.get("cwd"), str) and r.get("cwd") == r.get("originCwd") and r.get("classifierSummaryEnabled") is True
            and r.get("spawnSeed") == {} and isinstance(r.get("spawnSeed"), dict)
            and all(r.get(k) == [] and isinstance(r.get(k), list)
                    for k in ("alwaysAllowedReasons", "sessionPermissionUpdates", "bridgeSessionIds", "remoteMcpServersConfig"))):
        return False
    return set(r) - {"isStarred", "autoArchiveExempt"} == FAB_KEYS


BIG = ("remoteMcpServersConfig", "promptAppendSnapshot")    # ~137 KB records x thousands: the big values are not kept in memory


def load(root, acct, unreadable=None, blind=None):
    """key(cliSessionId) -> [(path, record)] for one account bucket. Records are the files (not folders) named local_*.json when `blind` is
    None (the source seat), and any *.json when it is passed (the destination, as the history sync reads), names compared ignoring
    case. A record here is slim (BIG values over 256 chars -> None), the copy re-reads the full file. An unreadable file is reported and skipped; when it names a cliSessionId it is added to
    `unreadable`, so a session whose record there is damaged is not copied in again. A folder that cannot be listed is reported
    and skipped, and added to `blind` as ("folder", path) (what it holds is then unknown); so is a record that cannot be opened
    (OSError; a record that opens but does not parse is only `unreadable`), as ("record", path). On the destination the bucket and
    its workspace folders are listed directly, not gated on isdir: a plain file there (NotADirectoryError) is skipped, a bucket that does
    not exist (FileNotFoundError) is empty, a workspace folder that does not exist is skipped, and any other OSError is blind. The first such entry ends the scan
    (the carry is skipped anyway), so no other locked record is retried."""
    out = {}
    base = os.path.join(root, acct)
    dst = blind is not None
    if not dst and not os.path.isdir(base):
        return out
    try:
        wss = sorted(os.listdir(base))      # <to>: listed directly, not gated on isdir (a stat that fails must not look like "no folder")
    except OSError as e:
        if dst and isinstance(e, (FileNotFoundError, NotADirectoryError)):      # <to>: no bucket yet (empty, nothing blind), or a plain file where it would be
            return out
        print("  (skipped %s: could not be listed: %s)" % (base, type(e).__name__))
        if blind is not None:
            blind.append(("folder", base))
        return out
    for ws in wss:
        d = os.path.join(base, ws)
        if not dst and not os.path.isdir(d):
            continue
        try:
            names = sorted(os.listdir(d))
        except OSError as e:
            if dst and isinstance(e, (FileNotFoundError, NotADirectoryError)):      # <to>: a plain file among the workspace folders, or a folder that vanished / a dangling link, holds no records
                continue
            print("  (skipped %s: could not be listed: %s)" % (d, type(e).__name__))
            if blind is not None:
                blind.append(("folder", d))
                return out
            continue
        for n in names:
            low = n.lower()      # the sync's -Filter ignores case on Windows
            if not low.endswith(".json") or not (low.startswith("local_") or blind is not None):      # <to>: every *.json, as the history sync reads (a session under another name is still its)
                continue
            p = os.path.join(d, n)
            if os.path.isdir(p):      # files, not folders, as the sync's -File (a folder named x.json is no record); a file whose stat fails is read, and fails there
                continue
            try:
                r = read_json(p, 3 if blind is not None else 0)     # <to>'s: a locked record is retried before the carry is called blind
            except (OSError, ValueError) as e:
                print("  (skipped unreadable %s: %s)" % (p, type(e).__name__))
                if isinstance(e, OSError) and blind is not None:     # <to>'s record exists but cannot be opened: it may be a session it has, so nothing is copied
                    blind.append(("record", p))
                    return out
                if unreadable is not None:
                    try:
                        with open(p, encoding="utf-8", errors="replace") as fh:
                            m = re.search(r'"cliSessionId"\s*:\s*"([^"]+)"', fh.read())
                        if m:
                            unreadable.add(key(m.group(1)))
                    except OSError:
                        pass
                continue
            if not isinstance(r, dict):
                print("  (skipped %s: not a JSON object)" % p)
            else:
                if r.get("cliSessionId") is not None and not isinstance(r.get("cliSessionId"), str):
                    print("  (skipped %s: cliSessionId is not a string)" % p)
                    continue
                if dst and isinstance(r.get("priorCliSessionIds"), list):
                    for old in r["priorCliSessionIds"]:
                        if isinstance(old, str) and old:
                            out.setdefault(key(old), []).append((p, r))
                for k in BIG:
                    if k in r and len(json.dumps(r[k])) > 256:
                        r[k] = None
                out.setdefault(key(r.get("cliSessionId")), []).append((p, r))
    return out


def cli_of(root, sid, cache):
    """cliSessionId of record `sid` on ANY seat (a side session's parent link often names a third seat's record). Records are
    named <sessionId>.json, so this lists folders and reads only the matching file."""
    if sid not in cache:
        cache[sid] = None
        if isinstance(sid, str) and sid.startswith("local_") and os.sep not in sid and "/" not in sid:
            try:
                accts = sorted(os.listdir(root))
            except OSError:
                accts = []
            for acct in accts:
                try:
                    wss = sorted(os.listdir(os.path.join(root, acct))) if os.path.isdir(os.path.join(root, acct)) else ()
                except OSError:
                    wss = ()      # a folder that cannot be listed names no match
                for ws in wss:
                    p = os.path.join(root, acct, ws, sid + ".json")
                    try:
                        with open(p, encoding="utf-8-sig") as fh:
                            c = key(json.load(fh).get("cliSessionId"))
                        if isinstance(c, str) and c:       # a copy of the record that names no session is not the answer: keep looking
                            cache[sid] = c
                            return c
                    except (OSError, ValueError, AttributeError):
                        continue
    return cache[sid]


def link_cli(root, v, sid2cli):
    """cliSessionId of the record a parent link `v` names, or None (a link that is not a string names nothing)."""
    if not isinstance(v, str):
        return None
    if v in sid2cli:       # the cheap lookup first: the disk is read only for an id no loaded record has
        return sid2cli[v]
    return cli_of(root, v, sid2cli)


LINKS = (("spawnedFrom", "sessionId"), ("startChain", "firstSessionId"))


def dst_workspaces(D):
    """lower-cased cwd -> (sub-folder holding most of the seat's records of it, cwd as the first record seen there spells it):
    where the history sync files that seat's records of a workspace (its 'primary' sub, its own spelling)."""
    n, first = {}, {}
    for l in D.values():
        for p, r in l:
            cwd = r.get("cwd")
            if isinstance(cwd, str) and cwd:
                sub = os.path.basename(os.path.dirname(p))
                n.setdefault(cwd.lower(), {}).setdefault(sub, 0)
                n[cwd.lower()][sub] += 1
                first.setdefault((cwd.lower(), sub), cwd)
    out = {}
    for lc, subs in n.items():
        best = None
        for sub in sorted(subs):
            if best is None or subs[sub] > subs[best]:
                best = sub
        out[lc] = (best, first[(lc, best)])
    return out


def mirror(root, src, dst, dry=False, info=None):
    """-> (copied, archived_on_dst) counts. When <to> could not be read in full nothing is copied and info["blind"] names what could not."""
    if not dry:       # a copy killed between its write and its rename leaves a .mirror-tmp; the caller holds the sync's run lock, so none is mid-write
        for dp, _, fs in os.walk(os.path.join(root, dst)):
            for n in fs:
                if n.endswith(".mirror-tmp"):
                    try:
                        os.remove(os.path.join(dp, n))
                    except OSError:
                        pass
    bad, blind = set(), []
    S, D = load(root, src), load(root, dst, bad, blind)
    if blind:      # what <to> already shows is unknown there: copying could duplicate sessions it has
        if info is not None:
            info["blind"] = blind[0]
        return 0, 0
    sid2cli = {r.get("sessionId"): c for c, l in S.items() if c for _, r in l if isinstance(r.get("sessionId"), str)}      # a record with no cliSessionId adds nothing
    sid2cli.update({r.get("sessionId"): c for c, l in D.items() if c for _, r in l if isinstance(r.get("sessionId"), str)})
    dsid = {}
    for c, l in D.items():
        ids = [x for x in l if isinstance(x[1].get("sessionId"), str)]
        if c and ids:
            dsid[c] = max(ids, key=lambda x: act(x[1]))[1]["sessionId"]
    # a terminal-only (fabricated-shape) session stays out, unless it is pinned, or an un-archived real record names it as a parent or chain root: it is then
    # carried (as that record's parent or chain root; the history sync's FAMILIES section counts more: any seat's real records, archived ones too)
    parentish = set()
    for l in S.values():
        for _, r in l:
            if not r.get("isArchived") and not fabricated(r):      # only the records that are themselves shown
                for k, f in LINKS:
                    o = r.get(k)
                    pc = link_cli(root, o.get(f), sid2cli) if isinstance(o, dict) else None
                    if pc:
                        parentish.add(pc)
    shown = {c: [x for x in l if not x[1].get("isArchived") and (c in parentish or x[1].get("isStarred") is True or not fabricated(x[1]))] for c, l in S.items() if c}
    want = [c for c, l in shown.items() if l and c not in D and c not in bad]
    archived = sum(1 for c, l in shown.items() if l and c in D and all(r.get("isArchived") for _, r in D[c]))
    pick = {c: max(shown[c], key=lambda x: act(x[1])) for c in want}
    # parents first: a wanted session is copied after every wanted session its spawnedFrom / startChain names (the same lookup the
    # remap below uses); depth-first with a cycle guard, ties (and a cycle's start) in createdAt order
    base = sorted(want, key=lambda c: (ms(pick[c][1].get("createdAt")), c))
    rank = {c: i for i, c in enumerate(base)}
    parents = {}
    for c in want:
        ps = set()
        for k, f in LINKS:
            o = pick[c][1].get(k)
            pc = link_cli(root, o.get(f), sid2cli) if isinstance(o, dict) else None
            if pc in rank and pc != c:
                ps.add(pc)
        parents[c] = sorted(ps, key=rank.get)
    order, seen = [], set()
    for c0 in base:
        if c0 in seen:
            continue
        seen.add(c0)
        stack = [(c0, iter(parents[c0]))]
        while stack:
            c, it = stack[-1]
            for p in it:
                if p not in seen:
                    seen.add(p)
                    stack.append((p, iter(parents[p])))
                    break
            else:
                stack.pop()
                order.append(c)
    dws = dst_workspaces(D)
    copied, failed = 0, set()      # failed: sessions not copied this run; their wanted children wait, so the family retries together
    for c in order:
        path, slim = pick[c]
        tmp = None
        if any(p in failed for p in parents[c]):
            print("  (%s waits for its parent session, which was not copied)" % named(slim, c))
            failed.add(c)
            continue
        try:
            try:       # the copy is made from the full file: the loaded record dropped its big values
                r = read_json(path)
            except (OSError, ValueError):
                r = None
            if not isinstance(r, dict) or r.get("cliSessionId") != slim.get("cliSessionId"):
                print("  (skipped %s: its record changed or could not be read again)" % named(slim, c))
                failed.add(c)
                continue
            r["sessionId"] = "local_" + str(uuid.uuid4())
            r["isArchived"] = False
            r.pop("isStarred", None)   # a never-seen pinned record reads as a pin change in the history sync and can undo an unpin made on another seat; the next sync's flag pass pins this one from the known pinned records
            for k, f in LINKS:
                o = r.get(k)
                if isinstance(o, dict) and o.get(f) is not None:
                    pc = link_cli(root, o[f], sid2cli)
                    if pc in dsid:
                        o[f] = dsid[pc]
            sub = os.path.basename(os.path.dirname(path))
            cwd = r.get("cwd")
            if isinstance(cwd, str) and cwd.lower() in dws:     # <to> files this workspace in its own folder and spelling (worktree paths are left alone: see the shortcut above)
                sub, spell = dws[cwd.lower()]
                if isinstance(r.get("originCwd"), str) and r["originCwd"].lower() == cwd.lower():
                    r["originCwd"] = spell
                r["cwd"] = spell
            out_dir = os.path.join(root, dst, sub)
            out = os.path.join(out_dir, r["sessionId"] + ".json")
            if not dry:
                tmp = out + ".mirror-tmp"
                os.makedirs(out_dir, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(r, separators=(",", ":")))   # ASCII: a lone surrogate (a title cut mid-emoji) is written escaped
                os.replace(tmp, out)
                tmp = None
            dsid[c] = r["sessionId"]
            copied += 1
        except Exception as e:      # one session's failure is reported and skipped, never the rest of the carry
            print("  (could not copy %s: %s)" % (named(slim, c), type(e).__name__))
            failed.add(c)
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return copied, archived


def selftest():
    import tempfile, shutil
    global RETRY_SLEEP
    RETRY_SLEEP = 0      # the retries of a locked record need not wait here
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
               "classifierSummaryEnabled": True, "spawnSeed": {}}
        assert fabricated(dict(fab, isStarred=True))      # a pin is allowed beside the shape (selftest_fabricated_parent: a pinned one is carried)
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
    selftest_more()
    selftest_links()
    selftest_failures()
    selftest_open_denied()
    selftest_fabricated_parent()
    selftest_output()
    selftest_blind_stops()
    selftest_dst_any_json()
    selftest_stat_fails()
    selftest_dst_not_isdir()
    print("app-seat-mirror selftest: ok")


def selftest_dst_not_isdir():
    """On <to> the bucket and workspace folders are listed directly: a folder whose isdir stat fails is still read (its session is not copied
    again); a plain file among the workspace folders is skipped; a missing bucket is empty and not blind; a plain file as the bucket is
    skipped; a workspace folder that vanished (FileNotFoundError on listing, as a dangling link) holds no records and is not blind, while any
    other listing error (PermissionError) is blind. (Were load() to gate <to> on isdir, the first case would copy the session twice; were it
    to treat FileNotFoundError as blind, the vanished folder would stop the carry.)"""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    real_isdir = os.path.isdir
    try:
        os.makedirs(os.path.join(t, "K", "W"))
        os.makedirs(os.path.join(t, "M", "W"))
        os.makedirs(os.path.join(t, "M", "WX"))
        folder = os.path.join(t, "M", "W")
        for sid, cli in (("local_k1", "dup"), ("local_k2", "oth")):
            with open(os.path.join(t, "K", "W", sid + ".json"), "w", encoding="utf-8") as fh:
                json.dump({"sessionId": sid, "cliSessionId": cli}, fh)
        with open(os.path.join(folder, "local_m.json"), "w", encoding="utf-8") as fh:
            json.dump({"sessionId": "local_m", "cliSessionId": "dup"}, fh)
        with open(os.path.join(t, "M", "plainfile"), "w", encoding="utf-8") as fh:      # a plain file among the workspace folders
            fh.write("x")
        with open(os.path.join(t, "Z"), "w", encoding="utf-8") as fh:      # a plain file where a bucket would be
            fh.write("x")
        b = []
        assert load(t, "Z", blind=b) == {} and b == [] and load(t, "NoBucket", blind=b) == {} and b == []
        os.path.isdir = lambda p: False if p == folder else real_isdir(p)
        try:
            b = []
            assert set(load(t, "M", blind=b)) == {"dup"} and b == []      # read in spite of the failed stat
            info = {}      # a dry run: a real write would trip os.makedirs, which asks isdir itself
            assert mirror(t, "K", "M", dry=True, info=info) == (1, 0) and not info.get("blind"), info      # only "oth": "dup" is already on <to>
        finally:
            os.path.isdir = real_isdir
        assert mirror(t, "K", "M") == (1, 0) and len(load(t, "M")["dup"]) == 1 and set(load(t, "M")) == {"dup", "oth"}
        real_listdir = os.listdir
        def listdir_raising(exc):
            def f(p, *a, **k):
                if p == folder:
                    raise exc
                return real_listdir(p, *a, **k)
            return f
        os.listdir = listdir_raising(FileNotFoundError(2, "No such file or directory"))      # the folder vanished / a dangling link
        try:
            b = []
            assert load(t, "M", blind=b) == {} and b == []
            info = {}      # nothing is read from it, so both sessions are wanted; the others are not stopped
            assert mirror(t, "K", "M", dry=True, info=info) == (2, 0) and not info.get("blind"), info
            os.listdir = listdir_raising(PermissionError(13, "Permission denied"))      # any other error is blind
            b = []
            load(t, "M", blind=b)
            assert b == [("folder", folder)], b
        finally:
            os.listdir = real_listdir
    finally:
        os.path.isdir = real_isdir
        shutil.rmtree(t, ignore_errors=True)


def selftest_stat_fails():
    """Only folders are skipped as records: a <to> entry whose stat fails (neither a folder nor a file to os.path) is read, and when it
    cannot be opened the carry goes blind. (Were load() to skip what is not isfile, this entry would vanish and its session be copied again.)"""
    import builtins, tempfile, shutil
    t = tempfile.mkdtemp()
    real_open, real_isdir, real_isfile = builtins.open, os.path.isdir, os.path.isfile
    try:
        os.makedirs(os.path.join(t, "K", "W"))
        os.makedirs(os.path.join(t, "M", "W"))
        target = os.path.join(t, "M", "W", "local_m.json")
        json.dump({"sessionId": "local_k", "cliSessionId": "dup"}, real_open(os.path.join(t, "K", "W", "local_k.json"), "w", encoding="utf-8"))
        json.dump({"sessionId": "local_m", "cliSessionId": "dup"}, real_open(target, "w", encoding="utf-8"))
        def fake_open(p, *a, **k):
            if p == target:
                raise OSError(5, "I/O error")
            return real_open(p, *a, **k)
        builtins.open = fake_open
        os.path.isdir = lambda p: False if p == target else real_isdir(p)       # its stat fails: it is neither
        os.path.isfile = lambda p: False if p == target else real_isfile(p)
        try:
            info = {}
            assert mirror(t, "K", "M", info=info) == (0, 0) and info.get("blind") == ("record", target), info
        finally:
            builtins.open, os.path.isdir, os.path.isfile = real_open, real_isdir, real_isfile
        assert sorted(os.listdir(os.path.join(t, "M", "W"))) == ["local_m.json"]       # nothing was copied
    finally:
        builtins.open, os.path.isdir, os.path.isfile = real_open, real_isdir, real_isfile
        shutil.rmtree(t, ignore_errors=True)


def selftest_dst_any_json():
    """<to>'s records are every *.json file of a workspace folder (a session under another name is still its), <from>'s are local_*.json
    files only; names are compared ignoring case; a folder named like a record is none, and neither is a leftover .json.mirror-tmp."""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    try:
        def put(acct, ws, name, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, name), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        put("K", "W", "local_kx.json", {"sessionId": "local_kx", "cliSessionId": "cx"})
        put("K", "W", "local_ky.json", {"sessionId": "local_ky", "cliSessionId": "cy"})
        put("K", "W", "local_kt.json", {"sessionId": "local_kt", "cliSessionId": "ct"})
        put("K", "W", "other_y.json", {"sessionId": "local_oy", "cliSessionId": "cy2"})                      # <from>: not local_*: not read
        put("M", "W", "other_x.json", {"sessionId": "local_ox", "cliSessionId": "cx"})                      # <to> has cx under another name
        put("M", "W", "local_t.json.mirror-tmp", {"sessionId": "local_t", "cliSessionId": "ct"})            # a leftover temp file is no record
        os.makedirs(os.path.join(t, "M", "W", "x.json"))                                                    # a folder named like a record is none either
        os.makedirs(os.path.join(t, "K", "W", "local_dir.json"))
        put("K", "W", "LOCAL_UP.JSON", {"sessionId": "local_up", "cliSessionId": "cup"})                    # names are compared ignoring case
        put("M", "W", "OTHER_Z.JSON", {"sessionId": "local_oz", "cliSessionId": "cz"})
        put("K", "W", "local_kz.json", {"sessionId": "local_kz", "cliSessionId": "cz"})                      # <to> has cz under an upper-case name
        assert mirror(t, "K", "M", dry=True) == (3, 0)
        assert mirror(t, "K", "M") == (3, 0)
        M = load(t, "M", blind=[])
        assert set(M) == {"cx", "cy", "ct", "cup", "cz"} and "cy2" not in M and len(M["cx"]) == 1 and len(M["cz"]) == 1, set(M)
        assert not os.path.exists(os.path.join(t, "M", "W", "local_t.json.mirror-tmp"))                     # and the real run cleaned it
        assert mirror(t, "K", "M") == (0, 0)
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert main(["x", "K", "M", "--root", t]) == 0 and "Carried 0 session(s)" in buf.getvalue()      # the folder x.json does not stop the carry
    finally:
        shutil.rmtree(t, ignore_errors=True)


def selftest_blind_stops():
    """Several <to> records denied: only the first is opened (1 try + 3 retries); the scan stops, the others are never touched."""
    import builtins, tempfile, shutil
    t = tempfile.mkdtemp()
    real_open, seen = builtins.open, {}
    try:
        os.makedirs(os.path.join(t, "K", "W"))
        os.makedirs(os.path.join(t, "M", "W"))
        paths = []
        for i in (1, 2, 3):
            p = os.path.join(t, "M", "W", "local_m%d.json" % i)
            json.dump({"sessionId": "local_m%d" % i, "cliSessionId": "m%d" % i}, real_open(p, "w", encoding="utf-8"))
            paths.append(p)
        json.dump({"sessionId": "local_k", "cliSessionId": "k"}, real_open(os.path.join(t, "K", "W", "local_k.json"), "w", encoding="utf-8"))
        def fake(p, *a, **k):
            if p in paths:
                seen[p] = seen.get(p, 0) + 1
                raise PermissionError(13, "denied")
            return real_open(p, *a, **k)
        builtins.open = fake
        try:
            info = {}
            assert mirror(t, "K", "M", info=info) == (0, 0) and info["blind"] == ("record", paths[0])
        finally:
            builtins.open = real_open
        assert seen == {paths[0]: 4}, seen
    finally:
        builtins.open = real_open
        shutil.rmtree(t, ignore_errors=True)


def selftest_output():
    """The printed lines: a record that is not a JSON object is named; a failed copy names the session's title and cliSessionId."""
    import contextlib, io, tempfile, shutil
    t = tempfile.mkdtemp()
    real = uuid.uuid4
    try:
        os.makedirs(os.path.join(t, "K", "W"))
        with open(os.path.join(t, "K", "W", "local_arr.json"), "w", encoding="utf-8") as fh:
            fh.write("[1, 2]")
        with open(os.path.join(t, "K", "W", "local_z.json"), "w", encoding="utf-8") as fh:
            json.dump({"sessionId": "local_z", "cliSessionId": "cz", "title": "Zed"}, fh)
        def boom():
            raise RuntimeError("x")
        uuid.uuid4 = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert mirror(t, "K", "M") == (0, 0)
        out = buf.getvalue()
        assert "local_arr.json: not a JSON object)" in out and "(could not copy Zed (cz): RuntimeError)" in out, out
    finally:
        uuid.uuid4 = real
        shutil.rmtree(t, ignore_errors=True)


def selftest_open_denied():
    """A <to> record that cannot be opened blinds the carry on any platform (the open is made to fail, no chmod); a transient lock is retried."""
    import builtins, tempfile, shutil
    t = tempfile.mkdtemp()
    real_open, seen = builtins.open, []
    try:
        def put(acct, ws, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, rec["sessionId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        put("K", "W", {"sessionId": "local_k", "cliSessionId": "dup"})
        put("K", "W", {"sessionId": "local_k2", "cliSessionId": "other"})
        put("M", "W", {"sessionId": "local_m", "cliSessionId": "dup"})
        target = os.path.join(t, "M", "W", "local_m.json")
        deny = [99]       # how many opens of the target fail
        def fake(p, *a, **k):
            if p == target:
                seen.append(1)
                if deny[0] > 0:
                    deny[0] -= 1
                    raise PermissionError(13, "denied")
            return real_open(p, *a, **k)
        builtins.open = fake
        try:
            info = {}
            assert mirror(t, "K", "M", info=info) == (0, 0) and info.get("blind") == ("record", target) and len(seen) == 4      # 1 try + 3 retries, then blind
            assert sorted(os.listdir(os.path.join(t, "M", "W"))) == ["local_m.json"]                               # nothing copied: no duplicate of "dup"
            seen.clear()
            deny[0], info = 2, {}                                                                                  # a lock that lets go on the 3rd try
            assert mirror(t, "K", "M", info=info) == (1, 0) and not info and len(seen) == 3 and "other" in load(t, "M")
        finally:
            builtins.open = real_open
    finally:
        builtins.open = real_open
        shutil.rmtree(t, ignore_errors=True)


def selftest_fabricated_parent():
    """A terminal-only (fabricated-shape) session a real un-archived record names as its parent or chain root is carried too, ahead of that record."""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    try:
        def put(acct, ws, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, rec["sessionId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        def fab(sid, cli, **extra):
            return dict({"sessionId": sid, "cliSessionId": cli, "cwd": "C:\\x", "originCwd": "C:\\x", "lastFocusedAt": 1, "createdAt": 1,
                         "lastActivityAt": 1, "model": "m", "effort": "xhigh", "isArchived": False, "title": "t", "titleSource": "auto",
                         "permissionMode": "default", "remoteMcpServersConfig": [], "chromePermissionMode": "skip_all_permission_checks",
                         "completedTurns": 1, "bridgeSessionIds": [], "alwaysAllowedReasons": [], "sessionPermissionUpdates": [],
                         "classifierSummaryEnabled": True, "spawnSeed": {}}, **extra)
        assert fabricated(fab("local_x", "x"))
        put("K", "W", fab("local_fp", "fp"))                                                                    # fabricated-shape parent
        put("K", "W", {"sessionId": "local_rc", "cliSessionId": "rc", "createdAt": 2, "spawnedFrom": {"sessionId": "local_fp"}})
        put("K", "W", fab("local_fp2", "fp2"))                                                                  # named only by an ARCHIVED real record: not exempt
        put("K", "W", {"sessionId": "local_ac", "cliSessionId": "ac", "isArchived": True, "spawnedFrom": {"sessionId": "local_fp2"}})
        put("K", "W", fab("local_lone", "lone"))                                                                # fabricated and named by no real record: stays out
        put("K", "W", fab("local_pin", "pin", isStarred=True))                                                  # pinned: carried like a real one
        put("K", "W", fab("local_pin2", "pin2", isStarred=False))                                               # not pinned: stays out
        put("K", "W", fab("local_fr", "fr"))                                                                    # fabricated-shape chain root, named only by startChain
        put("K", "W", {"sessionId": "local_rr", "cliSessionId": "rr", "createdAt": 3, "startChain": {"firstSessionId": "local_fr"}})
        assert mirror(t, "K", "M") == (5, 0)
        M = load(t, "M")
        assert set(M) == {"fp", "rc", "pin", "fr", "rr"} and "isStarred" not in M["pin"][0][1]
        M = {k: v for k, v in M.items() if k != "pin"}
        assert set(M) == {"fp", "rc", "fr", "rr"} and M["rc"][0][1]["spawnedFrom"]["sessionId"] == M["fp"][0][1]["sessionId"] != "local_fp"
        assert M["rr"][0][1]["startChain"]["firstSessionId"] == M["fr"][0][1]["sessionId"] != "local_fr"      # the chain root's link reaches its copy
    finally:
        shutil.rmtree(t, ignore_errors=True)


def selftest_failures():
    """A failed copy holds back its wanted children (the family retries together); an unlistable folder is skipped, not fatal."""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    locked = []
    try:
        def put(acct, ws, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, rec["sessionId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        # P: parent -> child -> grandchild; the parent's copy fails, so neither descendant is copied; an unrelated session is
        put("K", "W1", {"sessionId": "local_fp", "cliSessionId": "fp", "createdAt": "2026-12-01", "title": "parent"})
        put("K", "W1", {"sessionId": "local_fc", "cliSessionId": "fc", "createdAt": "2026-12-02", "title": "child", "spawnedFrom": {"sessionId": "local_fp"}})
        put("K", "W1", {"sessionId": "local_fg", "cliSessionId": "fg", "createdAt": "2026-12-03", "title": "grandchild", "startChain": {"firstSessionId": "local_fc"}})
        put("K", "W1", {"sessionId": "local_fu", "cliSessionId": "fu", "createdAt": "2026-12-04"})
        real = uuid.uuid4
        calls = []
        def boom():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("x")      # the first copy made is the parent's
            return real()
        uuid.uuid4 = boom
        try:
            assert mirror(t, "K", "M") == (1, 0)
        finally:
            uuid.uuid4 = real
        M = load(t, "M")
        assert set(M) == {"fu"}, set(M)
        assert mirror(t, "K", "M") == (3, 0)                                    # the next switch carries the family together
        M = load(t, "M")
        assert M["fc"][0][1]["spawnedFrom"]["sessionId"] == M["fp"][0][1]["sessionId"] and M["fg"][0][1]["startChain"]["firstSessionId"] == M["fc"][0][1]["sessionId"]
        # Q: a folder that cannot be listed (not on Windows, nor as root, where chmod does not stop it)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            put("K", "W2", {"sessionId": "local_q1", "cliSessionId": "q1"})
            put("K", "WQ", {"sessionId": "local_q2", "cliSessionId": "q2"})
            put("Z", "WQ", {"sessionId": "local_qfar", "cliSessionId": "qfar"})
            for d in (os.path.join(t, "K", "WQ"), os.path.join(t, "Z")):      # a folder, and a whole other seat's bucket
                os.chmod(d, 0)
                locked.append(d)
            try:
                os.listdir(locked[0])
                skip = False
            except OSError:
                skip = True
            if skip:
                assert mirror(t, "K", "M") == (1, 0) and "q1" in load(t, "M") and "q2" not in load(t, "M")     # the source's folder is skipped, the rest carried
                cache = {}
                assert cli_of(t, "local_qfar", cache) is None                                                  # no crash; no match in the folder it cannot list
                os.chmod(locked[1], 0o700)
                os.chmod(locked[0], 0o700)
                locked.clear()
                put("M", "WQ", {"sessionId": "local_qm", "cliSessionId": "qm"})
                os.chmod(os.path.join(t, "M", "WQ"), 0)
                locked.append(os.path.join(t, "M", "WQ"))
                assert mirror(t, "K", "M") == (0, 0) and "q2" not in load(t, "M")                              # <to>'s unlistable folder: nothing copied that it might have
                os.chmod(locked.pop(), 0o700)
                # Y1: <to>'s record of a session exists but cannot be opened: no duplicate, the carry is skipped; the same on the source is only skipped
                put("K", "W3", {"sessionId": "local_y1", "cliSessionId": "y1"})
                put("M", "W3", {"sessionId": "local_my1", "cliSessionId": "y1"})
                rec = os.path.join(t, "M", "W3", "local_my1.json")
                os.chmod(rec, 0)
                locked.append(rec)
                before, info = sorted(os.listdir(os.path.join(t, "M", "W3"))) + sorted(os.listdir(os.path.join(t, "M", "WQ"))), {}
                assert mirror(t, "K", "M", info=info) == (0, 0) and info.get("blind") == ("record", rec)
                assert sorted(os.listdir(os.path.join(t, "M", "W3"))) + sorted(os.listdir(os.path.join(t, "M", "WQ"))) == before       # nothing was written
                os.chmod(locked.pop(), 0o600)
                put("K", "W3", {"sessionId": "local_y2", "cliSessionId": "y2"})
                recy = os.path.join(t, "K", "W3", "local_y2.json")
                os.chmod(recy, 0)
                locked.append(recy)
                info = {}
                assert mirror(t, "K", "M", info=info) == (1, 0) and not info and "q2" in load(t, "M") and "y2" not in load(t, "M")    # the source's one is skipped, the rest carried
    finally:
        for d in locked:
            os.chmod(d, 0o700)
        shutil.rmtree(t, ignore_errors=True)


def selftest_links():
    """A parent link must resolve through a same-id file that names no session (on <to> or on a third seat) to the one that does."""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    try:
        def put(acct, ws, rec):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, rec["sessionId"] + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        # (1) the parent is on K and wanted; M holds a record with the SAME sessionId but no cliSessionId, which must not blank K's mapping
        put("K", "W1", {"sessionId": "local_pl", "cliSessionId": "cpl", "createdAt": "2026-12-01"})
        put("M", "W1", {"sessionId": "local_pl", "title": "no session named"})
        put("K", "W1", {"sessionId": "local_k1", "cliSessionId": "ck1", "createdAt": "2026-12-02", "spawnedFrom": {"sessionId": "local_pl"}})
        # (2) the parent is on a third seat only: Z/A0 (listed first) names no session, Z/A1 does, and M already has that session
        put("Z", "A0", {"sessionId": "local_far", "title": "no session named"})
        put("Z", "A1", {"sessionId": "local_far", "cliSessionId": "cfar"})
        put("M", "W1", {"sessionId": "local_mfar", "cliSessionId": "cfar"})
        put("K", "W1", {"sessionId": "local_k2", "cliSessionId": "ck2", "spawnedFrom": {"sessionId": "local_far"}})
        # (3) a link nothing names a session for is left alone
        put("Z", "A0", {"sessionId": "local_none", "title": "no session named"})
        put("K", "W1", {"sessionId": "local_k3", "cliSessionId": "ck3", "spawnedFrom": {"sessionId": "local_none"}})
        assert mirror(t, "K", "M") == (4, 0)
        M = load(t, "M")
        assert M["ck1"][0][1]["spawnedFrom"]["sessionId"] == M["cpl"][0][1]["sessionId"] != "local_pl"
        assert M["ck2"][0][1]["spawnedFrom"]["sessionId"] == "local_mfar"
        assert M["ck3"][0][1]["spawnedFrom"]["sessionId"] == "local_none"
        cache = {}
        assert cli_of(t, "local_far", cache) == "cfar" and cli_of(t, "local_none", cache) is None and cache["local_none"] is None
    finally:
        shutil.rmtree(t, ignore_errors=True)


def selftest_more():
    """Robustness, parent order, no star, stale tmp, slim records, destination workspace folder (a root of its own)."""
    import tempfile, shutil
    t = tempfile.mkdtemp()
    try:
        def put(acct, ws, rec, name=None):
            os.makedirs(os.path.join(t, acct, ws), exist_ok=True)
            with open(os.path.join(t, acct, ws, (name or rec["sessionId"]) + ".json"), "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        assert ms("2026-12-01T00:00:00Z") == ms("2026-12-01T00:00:00+00:00") == ms("2026-12-01") > 1e12 and ms("junk") == ms(None) == ms(True) == 0 and ms(5) == 5
        # E: one session whose two shown records have a string and a missing timestamp; a non-string cliSessionId; unhashable ids
        put("K", "W1", {"sessionId": "local_e1", "cliSessionId": "ce", "title": "e-newer", "lastActivityAt": "2026-12-05T10:00:00Z"})
        put("K", "W1", {"sessionId": "local_e2", "cliSessionId": "ce", "title": "e-none"})
        put("K", "W1", {"sessionId": "local_e3", "cliSessionId": "ce", "title": "e-num", "lastActivityAt": 5})
        put("K", "W1", {"sessionId": "local_nsid", "cliSessionId": 123})                              # not carried, no crash
        put("K", "W1", {"sessionId": ["x"], "cliSessionId": "cx", "spawnedFrom": {"sessionId": ["y"]}, "startChain": {"firstSessionId": {"a": 1}}}, "local_unhash")
        # F: the parent's newest record is created LATER than its child; the child links to the parent's OLDER record
        put("K", "W1", {"sessionId": "local_pp_old", "cliSessionId": "pp", "createdAt": "2026-12-01", "lastActivityAt": 10})
        put("K", "W1", {"sessionId": "local_pp_new", "cliSessionId": "pp", "createdAt": "2026-12-10", "lastActivityAt": 20, "isStarred": True})
        put("K", "W1", {"sessionId": "local_kid", "cliSessionId": "ck", "createdAt": "2026-12-02", "spawnedFrom": {"sessionId": "local_pp_old"},
                        "startChain": {"firstSessionId": "local_pp_old"}})
        put("K", "W1", {"sessionId": "local_cy1", "cliSessionId": "cy1", "spawnedFrom": {"sessionId": "local_cy2"}})   # a cycle terminates
        put("K", "W1", {"sessionId": "local_cy2", "cliSessionId": "cy2", "spawnedFrom": {"sessionId": "local_cy1"}})
        # I: a big value survives into the copy, a small one is kept in the slim record
        big = [{"name": "srv%d" % i, "url": "https://example.invalid/%d" % i} for i in range(20)]
        put("K", "W1", {"sessionId": "local_big", "cliSessionId": "cbig", "remoteMcpServersConfig": big, "promptAppendSnapshot": "x" * 500})
        put("K", "W1", {"sessionId": "local_small", "cliSessionId": "csm", "remoteMcpServersConfig": []})
        # J: M files this workspace under WX (most records), spelled "C:\\Repo"; K had it under WS as "c:\\repo"
        put("M", "WY", {"sessionId": "local_m0", "cliSessionId": "m0", "cwd": "C:\\REPO"})
        put("M", "WX", {"sessionId": "local_m1", "cliSessionId": "m1", "cwd": "C:\\Repo"})
        put("M", "WX", {"sessionId": "local_m2", "cliSessionId": "m2", "cwd": "c:\\repo"})
        put("K", "WS", {"sessionId": "local_j1", "cliSessionId": "cj1", "cwd": "c:\\repo", "originCwd": "c:\\repo"})
        put("K", "WS", {"sessionId": "local_j2", "cliSessionId": "cj2", "cwd": "c:\\repo", "originCwd": "C:\\Other"})   # originCwd differs: kept
        put("K", "WS", {"sessionId": "local_j3", "cliSessionId": "cj3", "cwd": "c:\\repo\\.wt\\a", "originCwd": "c:\\repo"})      # a worktree: left alone
        put("K", "WS", {"sessionId": "local_j4", "cliSessionId": "cj4", "cwd": "D:\\elsewhere"})                              # unknown on M: same folder name
        # H: stale tmp files on the destination
        os.makedirs(os.path.join(t, "M", "WX"), exist_ok=True)
        stale = [os.path.join(t, "M", "WX", "local_old.json.mirror-tmp"), os.path.join(t, "M", "WY", "local_old2.json.mirror-tmp")]
        for s in stale:
            open(s, "w").close()
        n = 12       # ce, cx, pp, ck, cy1, cy2, cbig, csm, cj1..cj4
        assert mirror(t, "K", "M", dry=True) == (n, 0) and all(os.path.exists(s) for s in stale)      # a dry run removes nothing
        real = uuid.uuid4
        calls = []
        def boom():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("x")
            return real()
        uuid.uuid4 = boom
        try:
            assert mirror(t, "K", "M") == (n - 1, 0)       # one session's unexpected failure is reported; the others are still copied
        finally:
            uuid.uuid4 = real
        assert not any(os.path.exists(s) for s in stale)
        assert mirror(t, "K", "M") == (1, 0)               # and the one that failed is carried next time
        M = load(t, "M")
        assert "123" not in M and len(M["ce"]) == 1 and M["ce"][0][1]["title"] == "e-newer" and len(M["cx"]) == 1
        (_, pp), = M["pp"]; (_, kid), = M["ck"]
        assert "isStarred" not in pp and kid["spawnedFrom"]["sessionId"] == pp["sessionId"] != "local_pp_old" and kid["startChain"]["firstSessionId"] == pp["sessionId"]
        assert "cy1" in M and "cy2" in M
        (bp, b), = M["cbig"]
        assert b["remoteMcpServersConfig"] is None and b["promptAppendSnapshot"] is None and M["csm"][0][1]["remoteMcpServersConfig"] == []   # slim in memory
        with open(bp, encoding="utf-8") as fh:
            full = json.load(fh)
        assert full["remoteMcpServersConfig"] == big and full["promptAppendSnapshot"] == "x" * 500                                         # whole on disk
        sub = lambda c: os.path.basename(os.path.dirname(M[c][0][0]))
        j1, j2, j3, j4 = (M[c][0][1] for c in ("cj1", "cj2", "cj3", "cj4"))
        assert sub("cj1") == sub("cj2") == "WX", (sub("cj1"), sub("cj2"))
        assert j1["cwd"] == j1["originCwd"] == "C:\\Repo" and j2["cwd"] == "C:\\Repo" and j2["originCwd"] == "C:\\Other"
        assert j3["cwd"] == "c:\\repo\\.wt\\a" and sub("cj3") == "WS" and sub("cj4") == "WS" and j4["cwd"] == "D:\\elsewhere"
        assert len(load(t, "K")["pp"]) == 2 and any(r.get("isStarred") for _, r in load(t, "K")["pp"])     # the source keeps its star
    finally:
        shutil.rmtree(t, ignore_errors=True)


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
    for stream in (sys.stdout, sys.stderr):      # UTF-8 (the rotator reads it so), and a title outside it must not stop the copies; a stream that is None or cannot be reconfigured is left alone
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    dry = "--dry-run" in argv
    info = {}
    copied, archived = mirror(root, a[0], a[1], dry, info)
    if info.get("blind"):
        kind, path = info["blind"]
        print("Carry skipped: the new seat's %s %s could not be %s, so what it already shows is unknown." % (kind, path, "listed" if kind == "folder" else "opened"))
        return 3
    print("%s %d session(s) the seat left was showing onto this seat%s." % ("Would carry" if dry else "Carried",
        copied, "; %d it showed are archived on this seat" % archived if archived else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
