"""Self-test for sidebar-group-probe.py on a synthetic sandbox (no real profile data). Run: py -3 -I test-sidebar-group-probe.py"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sidebar_ldb as L  # noqa: E402

ACCT, OTHER, ORG = 'aaaaaaaa-0000-0000-0000-000000000001', 'bbbbbbbb-0000-0000-0000-000000000002', 'cccccccc-0000-0000-0000-000000000003'
SCOPE = ACCT + '/' + ORG


def build(root, live=OTHER):
    seat = os.path.join(root, 'seats', 'F')
    os.makedirs(seat)
    open(os.path.join(seat, 'owner-uuid.txt'), 'w').write(ACCT)
    store = {'state': {'customGroupsByScope': {SCOPE: {'groups': [{'id': 'cg-x', 'name': 'Zmanim', 'mode': 'code'}], 'assignments': {}, 'order': {}},
                                               OTHER + '/' + ORG: {'groups': [], 'assignments': {}, 'order': {}}},
                       'lastSidebarScopeKey': SCOPE, 'sidebarWidth': 300}, 'version': 1}
    pins = {'value': ['local_p1'], 'tabId': '', 'timestamp': 1}
    L.create_db(os.path.join(seat, 'Local Storage', 'leveldb'),
                [(L.ls_key('dframe-store'), L.ls_encode(json.dumps(store))), (L.ls_key('LSS-persisted.starred-local-code-sessions'), L.ls_encode(json.dumps(pins)))])
    app = os.path.join(root, 'app')
    os.makedirs(os.path.join(app, 'claude-code-sessions', ACCT, ORG))
    json.dump({'lastKnownAccountUuid': live}, open(os.path.join(app, 'config.json'), 'w'))
    for sid, last, arch in (('local_old', 1, False), ('local_mid', 5, False), ('local_new', 9, False), ('local_arch', 99, True)):
        json.dump({'sessionId': sid, 'cliSessionId': 'c-' + sid, 'lastActivityAt': last, 'isArchived': arch, 'title': sid},
                  open(os.path.join(app, 'claude-code-sessions', ACCT, ORG, sid + '.json'), 'w'))
    # Both single- and multi-session selection must ignore partial or malformed records.
    for sid, text in (('local_corrupt', '{'), ('local_array', '[]'), ('local_remote', '{"sessionId":"remote","lastActivityAt":999}')):
        with open(os.path.join(app, 'claude-code-sessions', ACCT, ORG, sid + '.json'), 'w') as f:
            f.write(text)
    return seat


def run(root, *args):
    p = subprocess.run([sys.executable, '-I', os.path.join(HERE, 'sidebar-group-probe.py'), '--root', root] + list(args), capture_output=True, text=True, encoding='utf-8')
    return p.returncode, p.stdout + p.stderr


def acl(path):
    out = subprocess.run(['icacls', path], capture_output=True, text=True, errors='replace').stdout
    return sorted(x.replace(path, '').strip().replace('(I)', '') for x in out.splitlines() if ':(' in x.replace(path, ''))


def load_probe():
    spec = importlib.util.spec_from_file_location('sidebar_group_probe', os.path.join(HERE, 'sidebar-group-probe.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def call(P, root, *args):
    """The probe's main() in this process: -> (rc or the SystemExit text, printed text)."""
    class Out(io.StringIO):
        def reconfigure(self, **k):
            pass
    out = Out()
    with contextlib.redirect_stdout(out):
        try:
            rc = P.main(['--root', root] + list(args))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue()


def in_process(root0):
    """PR #111 round-1 review fixes (items S, T, U, V, Z1, Z2), driven in this process so a rename / lock can be intercepted."""
    P = load_probe()
    real_rename, real_locks, real_live_is, real_snapshot = os.rename, P.locks, P.live_is, P.S.snapshot_live

    def fresh(name, live=OTHER):
        root = os.path.join(root0, name)
        os.mkdir(root)
        seat = build(root, live)
        return root, seat, os.path.join(seat, 'Local Storage', 'leveldb')

    def store_edit(ls, fn):
        st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))
        fn(st)
        L.append_batch(ls, [(L.ls_key('dframe-store'), L.ls_encode(json.dumps(st)))])

    # Z1: the probe group takes the newest UNGROUPED unarchived session; none ungrouped -> refused, nothing written
    root, seat, ls = fresh('z1')
    store_edit(ls, lambda st: st['state']['customGroupsByScope'][SCOPE].update(assignments={'code:local_new': 'cg-x'}))
    rc, out = call(P, root, '--prepare', '--seat', 'F')
    st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))['state']['customGroupsByScope'][SCOPE]
    assert rc == 0 and st['assignments'].get('code:local_new') == 'cg-x' and [v for k, v in st['assignments'].items() if k == 'code:local_mid'] == [st['groups'][-1]['id']], (rc, out, st)
    root, seat, ls = fresh('z1b')
    store_edit(ls, lambda st: st['state']['customGroupsByScope'][SCOPE].update(assignments={'code:local_new': 'cg-x', 'code:local_mid': 'cg-x', 'code:local_old': 'cg-x'}))
    before = L.read_db(ls)
    rc, out = call(P, root, '--prepare', '--seat', 'F')
    assert rc not in (0, None) and 'ungrouped session' in str(rc) and L.read_db(ls) == before and not os.path.exists(os.path.join(root, 'seats', '.sidebar-group-probe.json')), (rc, out)

    # Z2: refused while the app has an upload queued (the pending marker or the base is set)
    for key, val in (('ccd-sync-pending:ccd/dframe-store', SCOPE), ('ccd-sync-pending-base:ccd/dframe-store', '{"stamp":"x"}')):
        root, seat, ls = fresh('z2-' + key.split(':')[0][-6:])
        L.append_batch(ls, [(L.ls_key(key), L.ls_encode(val))])
        before = L.read_db(ls)
        rc, out = call(P, root, '--prepare', '--seat', 'F')
        assert rc not in (0, None) and 'upload' in str(rc) and L.read_db(ls) == before and not os.path.exists(os.path.join(root, 'seats', '.sidebar-group-probe.json')), (key, rc, out)

    # Z2 for --remove: a launched probe whose seat has an upload queued again is refused, nothing written, the record kept
    for key, val in (('ccd-sync-pending:ccd/dframe-store', SCOPE), ('ccd-sync-pending-base:ccd/dframe-store', '{"stamp":"x"}')):
        root, seat, ls = fresh('z2r-' + key.split(':')[0][-6:])
        rc, out = call(P, root, '--prepare', '--seat', 'F')
        assert rc == 0, (rc, out)
        pf = os.path.join(root, 'seats', '.sidebar-group-probe.json')
        L.append_batch(ls, [(L.ls_key('ccd-sync-pending:ccd/dframe-store'), L.ls_encode(''))])      # the app's launch
        L.append_batch(ls, [(L.ls_key(key), L.ls_encode(val))])
        before, rec = L.read_db(ls), open(pf).read()
        rc, out = call(P, root, '--remove')
        assert rc not in (0, None) and 'has not taken' in str(rc) and L.read_db(ls) == before and open(pf).read() == rec, (key, rc, out)

    # T: a record that appears after the first look but before the locks are taken is still refused, and is left alone
    root, seat, ls = fresh('t')
    pf = os.path.join(root, 'seats', '.sidebar-group-probe.json')

    def locks_then_record(seats):
        open(pf, 'w').write('{"other": "probe"}')
        return real_locks(seats)
    P.locks = locks_then_record
    try:
        before = L.read_db(ls)
        rc, out = call(P, root, '--prepare', '--seat', 'F')
    finally:
        P.locks = real_locks
    assert rc not in (0, None) and 'already prepared' in str(rc) and open(pf).read() == '{"other": "probe"}' and L.read_db(ls) == before, (rc, out)

    # S: a failed re-stage (--remove) keeps the earlier record; a failed first --prepare leaves none
    root, seat, ls = fresh('s')
    pf = os.path.join(root, 'seats', '.sidebar-group-probe.json')
    seat_ls = os.path.join(seat, 'Local Storage')

    def failing_rename(src, dst, *a, **k):
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(seat_ls)) and '.sidebar-sync-backups' in dst:
            raise OSError('injected: the seat folder is held open')
        return real_rename(src, dst, *a, **k)
    os.rename = failing_rename
    try:
        try:
            call(P, root, '--prepare', '--seat', 'F')
            raised = False
        except OSError:
            raised = True
    finally:
        os.rename = real_rename
    assert raised and not os.path.exists(pf), 'a failed first --prepare leaves no record'
    rc, out = call(P, root, '--prepare', '--seat', 'F')
    assert rc == 0, (rc, out)
    first_record = open(pf).read()
    st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))
    gid = st['state']['customGroupsByScope'][SCOPE]['groups'][-1]['id']
    st['state']['codeSidebarByScope'] = {SCOPE: {'sections': [{'id': gid, 'kind': 'manual', 'members': []}]}}
    L.append_batch(ls, [(L.ls_key('dframe-store'), L.ls_encode(json.dumps(st))), (L.ls_key('ccd-sync-pending:ccd/dframe-store'), L.ls_encode(''))])      # the app's launch
    os.rename = failing_rename
    try:
        try:
            call(P, root, '--remove')
        except OSError:
            pass
    finally:
        os.rename = real_rename
    check_ok = os.path.exists(pf) and open(pf).read() == first_record
    assert check_ok, 'a failed --remove must keep the earlier probe record'

    # V: --restore whose second rename fails puts the seat's Local Storage back (no seat without one), and the record stays for a retry
    root, seat, ls = fresh('v')
    pf = os.path.join(root, 'seats', '.sidebar-group-probe.json')
    seat_ls = os.path.join(seat, 'Local Storage')
    rc, out = call(P, root, '--prepare', '--seat', 'F')
    assert rc == 0, (rc, out)
    staged_tree = P.tree_sha(seat_ls)

    def failing_second(src, dst, *a, **k):
        if os.path.abspath(dst) == os.path.abspath(seat_ls) and '.sidebar-sync-backups' in src:
            raise OSError('injected: the backup folder is held open')
        return real_rename(src, dst, *a, **k)
    os.rename = failing_second
    try:
        try:
            call(P, root, '--restore')
            raised = False
        except OSError:
            raised = True
    finally:
        os.rename = real_rename
    assert raised and os.path.isdir(seat_ls) and P.tree_sha(seat_ls) == staged_tree and not os.path.exists(seat_ls + '.probe-undone') and os.path.exists(pf), 'the staged copy must be back in place'
    rc, out = call(P, root, '--restore')
    assert rc == 0 or rc is None, (rc, out)
    assert not os.path.exists(pf)

    # W: a probe interrupted between its two renames leaves the seat without its Local Storage: --restore puts the original back from the recorded backup
    root, seat, ls = fresh('w')
    pf = os.path.join(root, 'seats', '.sidebar-group-probe.json')
    seat_ls = os.path.join(seat, 'Local Storage')
    original = P.tree_sha(seat_ls)
    rc, out = call(P, root, '--prepare', '--seat', 'F')
    assert rc == 0, (rc, out)
    shutil.rmtree(seat_ls)
    rc, out = call(P, root, '--restore')
    assert (rc == 0 or rc is None) and P.tree_sha(seat_ls) == original and not os.path.exists(pf), (rc, out)
    assert 'the original again' in out, out
    for cut in (True, False):                     # both ways out of --restore print the text for the record's own phase
        rc, out = call(P, root, '--prepare', '--seat', 'F')
        assert rc == 0, (rc, out)
        rec = json.load(open(pf, encoding='utf-8'))
        json.dump({**rec, 'phase': 'setup3'}, open(pf, 'w', encoding='utf-8'))
        if cut:
            shutil.rmtree(seat_ls)
        rc, out = call(P, root, '--restore')
        assert (rc == 0 or rc is None) and 'still queued' in out and 'the original' not in out, (cut, rc, out)
    assert 'the original again' in P.undone_text({'phase': 'add'}) and 'still there' in P.undone_text({'phase': 'remove'}) and 'still queued' in P.undone_text({'phase': 'setup3'})

    # U: --check picks its source, and copies or reads it, under ONE hold of the seat lock
    for live, label in ((ACCT, 'live'), (OTHER, 'stash')):
        root, seat, ls = fresh('u-' + label, live=OTHER)
        rc, out = call(P, root, '--prepare', '--seat', 'F')
        assert rc == 0, (rc, out)
        json.dump({'lastKnownAccountUuid': live}, open(os.path.join(root, 'app', 'config.json'), 'w'))          # the app is on seat F (live) or not (stash)
        lock_path = os.path.join(root, 'seats', '.seat-write.lock')
        held = {}

        def spy_live(app_dir, acct, held=held, lock_path=lock_path):
            held['live_is'] = os.path.exists(lock_path)
            return real_live_is(app_dir, acct)

        def spy_snap(app_dir, dest, held=held, lock_path=lock_path, ls=ls):
            held['snapshot'] = os.path.exists(lock_path)
            return ls, None
        real_read_state = P.read_state

        def spy_read(d, scope, held=held, lock_path=lock_path):
            held['read'] = os.path.exists(lock_path)
            return real_read_state(d, scope)
        P.live_is, P.S.snapshot_live, P.read_state = spy_live, spy_snap, spy_read
        try:
            rc, out = call(P, root, '--check')
        finally:
            P.live_is, P.S.snapshot_live, P.read_state = real_live_is, real_snapshot, real_read_state
        assert rc == 0 and held.get('live_is') and held.get('read') and (label == 'stash' or held.get('snapshot')), (label, rc, out, held)
        assert not os.path.exists(lock_path)


def idle_priority():
    """Owner rule 10e: the test and every child it starts run at IDLE priority."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL('kernel32')
        k.GetCurrentProcess.restype = wintypes.HANDLE               # the pseudo handle is -1: as a plain int it can arrive cut to 32 bits
        k.GetPriorityClass.argtypes = (wintypes.HANDLE,)
        k.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.SetPriorityClass(k.GetCurrentProcess(), 0x40)
        assert k.GetPriorityClass(k.GetCurrentProcess()) == 0x40, 'not at idle priority'


def main():
    idle_priority()
    root = os.path.join(tempfile.gettempdir(), 'probe-test-%d' % os.getpid())      # not mkdtemp: its own owner-only ACL would hide the check on the seat folder's permissions
    os.mkdir(root)
    try:
        seat = build(root)
        ls = os.path.join(seat, 'Local Storage', 'leveldb')
        orig = L.read_db(ls)
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc == 0, out
        assert acl(os.path.join(seat, 'Local Storage')) == acl(seat)                                    # the swapped-in folder keeps the seat's own permissions
        db = L.read_db(ls)
        st = json.loads(L.ls_decode(db[L.ls_key('dframe-store')]))
        sc = st['state']['customGroupsByScope'][SCOPE]
        gid = sc['groups'][-1]['id']
        assert [g['name'] for g in sc['groups']] == ['Zmanim', 'zz probe (delete me)'], sc
        assert sc['assignments'] == {'code:local_new': gid} and sc['order'] == {gid: ['code:local_new']}, sc   # newest UNARCHIVED record
        assert st['state']['sidebarWidth'] == 300 and st['version'] == 1                               # unrelated fields kept
        assert st['state']['customGroupsByScope'][OTHER + '/' + ORG]['groups'] == []                   # other scopes untouched
        assert L.ls_decode(db[L.ls_key('ccd-sync-pending:ccd/dframe-store')]) == SCOPE + '|migrate'
        assert db[L.ls_key('LSS-persisted.starred-local-code-sessions')] == orig[L.ls_key('LSS-persisted.starred-local-code-sessions')]
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc != 0 and 'already prepared' in out, out                                               # one probe at a time
        rc, out = run(root, '--check')
        j = json.loads(out)
        assert rc == 0 and j['read_from'] == 'stash' and j['group_present'] and j['member_assigned'] and j['pins_lost'] == [], out
        rc, out = run(root, '--remove')
        assert rc != 0 and 'never launched' in out, out                                                 # removal needs a launched seat
        rc, out = run(root, '--restore')
        assert rc == 0, out
        assert L.read_db(ls) == orig                                                                   # the original, byte for byte in content
        assert not os.path.exists(os.path.join(root, 'seats', '.sidebar-group-probe.json'))
        # removal probe: prepare, then simulate the app's launch (marker consumed, a manual section added for the group), then --remove
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc == 0, out
        st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))
        gid = st['state']['customGroupsByScope'][SCOPE]['groups'][-1]['id']
        st['state']['codeSidebarByScope'] = {SCOPE: {'sections': [{'id': 'pinned', 'kind': 'pinned'}, {'id': gid, 'kind': 'manual', 'members': ['code:local_new']}]}}
        L.append_batch(ls, [(L.ls_key('dframe-store'), L.ls_encode(json.dumps(st))), (L.ls_key('ccd-sync-pending:ccd/dframe-store'), L.ls_encode(''))])   # stands in for the app consuming the marker (the writer has no delete)
        rc, out = run(root, '--remove')
        assert rc == 0, out
        st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))['state']
        assert [g['name'] for g in st['customGroupsByScope'][SCOPE]['groups']] == ['Zmanim'], st
        assert st['customGroupsByScope'][SCOPE]['assignments'] == {} and st['customGroupsByScope'][SCOPE]['order'] == {}, st
        assert [x['id'] for x in st['codeSidebarByScope'][SCOPE]['sections']] == ['pinned'], st
        assert st['sidebarWidth'] == 300
        assert L.ls_decode(L.read_db(ls)[L.ls_key('ccd-sync-pending:ccd/dframe-store')]) == SCOPE       # the PLAIN marker
        rc, out = run(root, '--check')
        j = json.loads(out)
        assert j['phase'] == 'remove' and not j['group_present'] and j['pins_lost'] == [], out
        rc, out = run(root, '--remove')
        assert rc != 0 and 'phase' in out, out
        # probe 3: setup rides on the unlaunched probe 2; a launch (marker consumed + the owner's server edits) then stage3
        rc, out = run(root, '--setup3')
        assert rc == 0, out
        st = json.loads(L.ls_decode(L.read_db(ls)[L.ls_key('dframe-store')]))['state']
        sc = st['customGroupsByScope'][SCOPE]
        ids = {g['name']: g['id'] for g in sc['groups']}
        assert sorted(ids) == ['Zmanim', 'zz3 A', 'zz3 B', 'zz3 C', 'zz3 D'], ids
        assert sc['assignments'] == {'code:local_new': ids['zz3 A'], 'code:local_mid': ids['zz3 A'], 'code:local_old': ids['zz3 B']}, sc
        assert L.ls_decode(L.read_db(ls)[L.ls_key('ccd-sync-pending:ccd/dframe-store')]) == SCOPE
        rc, out = run(root, '--stage3')
        assert rc != 0 and 'not launched' in out, out
        st['customGroupsByScope'][SCOPE] = {**sc, 'groups': [g for g in sc['groups'] if g['name'] != 'zz3 B'] + [{'id': 'cg-n', 'name': 'zz3 N', 'mode': 'code'}],
                                            'assignments': {k: v for k, v in sc['assignments'].items() if v != ids['zz3 B']}}
        st['codeSidebarByScope'] = {SCOPE: {'sections': [{'id': 'pinned', 'kind': 'pinned'}, {'id': ids['zz3 D'], 'kind': 'manual', 'members': []}]}}
        L.append_batch(ls, [(L.ls_key('dframe-store'), L.ls_encode(json.dumps({'state': st, 'version': 1}))), (L.ls_key('ccd-sync-pending:ccd/dframe-store'), L.ls_encode(''))])
        base_key = L.ls_key('ccd-sync-pending-base:ccd/dframe-store')
        L.append_batch(ls, [(base_key, L.ls_encode('{"stamp":"x"}'))])                                 # the marker is clear but the app's base is not: still a queued upload
        held = L.read_db(ls)
        rc, out = run(root, '--stage3')
        assert rc != 0 and 'pending upload' in out and L.read_db(ls) == held, out
        L.append_batch(ls, [(base_key, L.ls_encode(''))])
        rc, out = run(root, '--stage3')
        assert rc == 0, out
        db = L.read_db(ls)
        st3 = json.loads(L.ls_decode(db[L.ls_key('dframe-store')]))['state']
        sc3 = st3['customGroupsByScope'][SCOPE]
        n3 = {g['id']: g['name'] for g in sc3['groups']}
        assert sorted(n3.values()) == ['Zmanim', 'zz3 A2', 'zz3 B', 'zz3 C', 'zz3 T'], n3                 # OLD + the tool's edits (the server's are not in local)
        assert n3[sc3['assignments']['code:local_mid']] == 'zz3 T' and n3[sc3['assignments']['code:local_new']] == 'zz3 A2', sc3
        assert [x['id'] for x in st3['codeSidebarByScope'][SCOPE]['sections']] == ['pinned']            # D's section gone
        assert L.ls_decode(db[L.ls_key('ccd-sync-pending:ccd/dframe-store')]) == SCOPE                 # plain marker
        b = json.loads(L.ls_decode(db[L.ls_key('ccd-sync-pending-base:ccd/dframe-store')]))
        assert b['stamp'] == SCOPE and b['replaced'] == [] and 'loadTime' not in b, b
        assert sorted(g['name'] for g in b['base']['customGroups']) == ['Zmanim', 'zz3 A', 'zz3 B', 'zz3 C', 'zz3 D'], b   # the base is OLD
        assert 'sidebarSections' not in b['base']
        rc, out = run(root, '--check')
        j = json.loads(out)
        assert j['phase'] == 'stage3' and j['zz3']['members']['code:local_mid'] == 'zz3 T' and j['zz3']['base_key_present'], out
        shutil.rmtree(root)
        build(root, live=ACCT)                                                                          # the app is on seat F: refused, nothing written
        before = L.read_db(os.path.join(root, 'seats', 'F', 'Local Storage', 'leveldb'))
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc != 0 and 'switch away' in out, out
        assert L.read_db(os.path.join(root, 'seats', 'F', 'Local Storage', 'leveldb')) == before
        shutil.rmtree(root, ignore_errors=True)
        os.mkdir(root)
        in_process(root)
        print('probe self-test: ok')
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
