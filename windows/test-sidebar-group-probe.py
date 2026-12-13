"""Self-test for sidebar-group-probe.py on a synthetic sandbox (no real profile data). Run: py -3 -I test-sidebar-group-probe.py"""
import contextlib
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
    for sid, last, arch in (('local_old', 1, False), ('local_new', 9, False), ('local_arch', 99, True)):
        json.dump({'sessionId': sid, 'cliSessionId': 'c-' + sid, 'lastActivityAt': last, 'isArchived': arch, 'title': sid},
                  open(os.path.join(app, 'claude-code-sessions', ACCT, ORG, sid + '.json'), 'w'))
    return seat


def run(root, *args):
    p = subprocess.run([sys.executable, '-I', os.path.join(HERE, 'sidebar-group-probe.py'), '--root', root] + list(args), capture_output=True, text=True, encoding='utf-8')
    return p.returncode, p.stdout + p.stderr


def main():
    root = tempfile.mkdtemp(prefix='probe-test-')
    try:
        seat = build(root)
        ls = os.path.join(seat, 'Local Storage', 'leveldb')
        orig = L.read_db(ls)
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc == 0, out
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
        shutil.rmtree(root)
        build(root, live=ACCT)                                                                          # the app is on seat F: refused, nothing written
        before = L.read_db(os.path.join(root, 'seats', 'F', 'Local Storage', 'leveldb'))
        rc, out = run(root, '--prepare', '--seat', 'F')
        assert rc != 0 and 'switch away' in out, out
        assert L.read_db(os.path.join(root, 'seats', 'F', 'Local Storage', 'leveldb')) == before
        print('probe self-test: ok')
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
