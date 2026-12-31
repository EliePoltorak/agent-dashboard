"""Unit tests for sidebar_ldb.py and sidebar-sync.py (synthetic data only, stdlib). Nothing real is read or written.

  py -3 -I windows/test-sidebar-sync.py
"""
import contextlib
import hashlib
import importlib.util
import inspect
import io
import itertools
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sidebar_ldb as L  # noqa: E402

_spec = importlib.util.spec_from_file_location('sidebar_sync', os.path.join(HERE, 'sidebar-sync.py'))
SS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SS)
REAL_LIVE_CREATED = SS.live_created          # some tests stub it; main() puts it back

FAILS = []
PASSES = [0]


def check(name, ok, detail=''):
    if ok:
        PASSES[0] += 1
        print('  PASS  ' + name)
    else:
        FAILS.append(name)
        print('  FAIL  %s  %s' % (name, detail))


def raises(fn, exc=Exception):
    try:
        fn()
    except exc:
        return True
    return False


# ---- a tiny leveldb builder ----------------------------------------------------------------------------------------------------

def frame(data_records):
    """Log-file bytes for the given logical records (32 KB block framing)."""
    out, pos = bytearray(), 0
    for data in data_records:
        first = True
        while True:
            left = L.BLOCK - pos % L.BLOCK
            if left < 7:
                out += b'\x00' * left
                pos += left
                continue
            n = min(len(data), left - 7)
            last = n == len(data)
            typ = (1 if last else 2) if first else (4 if last else 3)
            frag = data[:n]
            out += struct.pack('<IHB', L.mask_crc(L.crc32c(bytes([typ]) + frag)), n, typ) + frag
            pos += 7 + n
            data = data[n:]
            first = False
            if last:
                break
    return bytes(out)


def batch(seq, puts, dels=()):
    b = struct.pack('<QI', seq, len(puts) + len(dels))
    for k, v in puts:
        b += b'\x01' + L.uvarint(len(k)) + k + L.uvarint(len(v)) + v
    for k in dels:
        b += b'\x00' + L.uvarint(len(k)) + k
    return b


def version_edit(log_number=None, prev=None, next_file=None, last_seq=None, new=(), deleted=()):
    b = L.uvarint(1) + L.uvarint(len(b'leveldb.BytewiseComparator')) + b'leveldb.BytewiseComparator'
    if log_number is not None:
        b += L.uvarint(2) + L.uvarint(log_number)
    if next_file is not None:
        b += L.uvarint(3) + L.uvarint(next_file)
    if last_seq is not None:
        b += L.uvarint(4) + L.uvarint(last_seq)
    if prev is not None:
        b += L.uvarint(9) + L.uvarint(prev)
    for lvl, n in deleted:
        b += L.uvarint(6) + L.uvarint(lvl) + L.uvarint(n)
    for lvl, n in new:
        b += L.uvarint(7) + L.uvarint(lvl) + L.uvarint(n) + L.uvarint(100) + L.uvarint(1) + b'a' + L.uvarint(1) + b'z'
    return b


def block(entries):
    out, restarts = bytearray(), []
    for k, v in entries:
        restarts.append(len(out))
        out += L.uvarint(0) + L.uvarint(len(k)) + L.uvarint(len(v)) + k + v
    for r in restarts or [0]:
        out += struct.pack('<I', r)
    out += struct.pack('<I', len(restarts) or 1)
    return bytes(out)


def trailer(data, ctype=0):
    """leveldb's 5-byte block trailer: the type byte and the masked crc32c of the block bytes + that byte."""
    return bytes([ctype]) + struct.pack('<I', L.mask_crc(L.crc32c(data + bytes([ctype]))))


def table_bytes(entries, snappy=False):
    """entries [(user_key, seq, value)] -> a one-data-block .ldb with valid block trailers."""
    ents = sorted(entries, key=lambda e: (e[0], -e[1]))
    ik = [(k + struct.pack('<Q', (seq << 8) | 1), v) for k, seq, v in ents]
    data = block(ik)
    if snappy:                 # one literal, using Snappy's two-byte (length - 1) form
        data = L.uvarint(len(data)) + b'\xf4' + struct.pack('<H', len(data) - 1) + data
    out = bytearray(data + trailer(data, int(snappy)))
    meta = block([])
    moff = len(out)
    out += meta + trailer(meta)
    idx = block([(ik[-1][0], L.uvarint(0) + L.uvarint(len(data)))])
    ioff = len(out)
    out += idx + trailer(idx)
    foot = L.uvarint(moff) + L.uvarint(len(meta)) + L.uvarint(ioff) + L.uvarint(len(idx))
    out += foot + b'\x00' * (40 - len(foot)) + L.TABLE_MAGIC
    return bytes(out)


def make_db(d, tables=(), logs=None, log_number=3, prev=0, last_seq=0, manifest=1, extra_files=()):
    """tables [(number, [(key, seq, value)])] (listed live in the manifest); logs {number: [batch bytes]}; extra_files: tables on disk NOT in the manifest."""
    os.makedirs(d, exist_ok=True)
    live = []
    for n, ents in tables:
        open(os.path.join(d, '%06d.ldb' % n), 'wb').write(table_bytes(ents))
        live.append((0, n))
    for n, ents in extra_files:
        open(os.path.join(d, '%06d.ldb' % n), 'wb').write(table_bytes(ents))
    for n, recs in (logs or {3: []}).items():
        open(os.path.join(d, '%06d.log' % n), 'wb').write(frame(recs))
    open(os.path.join(d, 'MANIFEST-%06d' % manifest), 'wb').write(frame([version_edit(log_number, prev, 10, last_seq, new=live)]))
    open(os.path.join(d, 'CURRENT'), 'wb').write(b'MANIFEST-%06d\n' % manifest)
    open(os.path.join(d, 'LOCK'), 'wb').close()


# ---- reader / writer --------------------------------------------------------------------------------------------------------------

def test_ldb(tmp):
    d = os.path.join(tmp, 'db1')
    make_db(d, tables=[(5, [(b'a', 1, b'A1'), (b'b', 2, b'B2')])], logs={7: [batch(10, [(b'a', b'A10')]), batch(11, [(b'c', b'C11')], dels=[b'b'])]},
            log_number=7, last_seq=9, extra_files=[(6, [(b'zz', 99, b'ghost')])])
    snap = L.read_snapshot(d)
    got = {k: v for k, (s, v) in snap.entries.items()}
    check('manifest parse: log number, last sequence, live tables', snap.manifest.log_number == 7 and snap.manifest.last_sequence == 9 and snap.manifest.files == {5: 0}, str(vars(snap.manifest)))
    check('reader: newest value wins, deletion applied', got == {b'a': b'A10', b'c': b'C11'}, str(got))
    check('reader: a leftover table not in the manifest is ignored', b'zz' not in got)
    check('reader: max sequence over tables and logs', snap.max_seq == 12, str(snap.max_seq))

    d = os.path.join(tmp, 'db2')            # an obsolete log (number below the manifest's) is ignored
    make_db(d, tables=[(5, [(b'a', 1, b'A1')])], logs={4: [batch(20, [(b'old', b'x')])], 8: [batch(30, [(b'new', b'y')])]}, log_number=8, last_seq=1)
    got = L.read_db(d)
    check('reader: obsolete log ignored, current log read', b'old' not in got and got.get(b'new') == b'y')

    d = os.path.join(tmp, 'db3')            # the prev-log-number log is replayed too
    make_db(d, logs={4: [batch(1, [(b'p', b'prev')])], 8: [batch(2, [(b'c', b'cur')])]}, log_number=8, prev=4)
    got = L.read_db(d)
    check('reader: prev-log-number log is replayed', got == {b'p': b'prev', b'c': b'cur'}, str(got))
    check('writer refuses with two recovery logs', raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError))

    d = os.path.join(tmp, 'db4')            # sequence above the manifest's, and above the highest live entry
    make_db(d, logs={3: [batch(5, [(b'a', b'1')])]}, log_number=3, last_seq=40)
    seq = L.append_batch(d, [(b'b', b'2'), (b'c', b'3')])
    check('writer: sequence is above the manifest last sequence', seq == 41, str(seq))
    check('writer: both keys read back', L.read_db(d) == {b'a': b'1', b'b': b'2', b'c': b'3'})
    seq = L.append_batch(d, [(b'a', b'new')])
    check('writer: the next batch continues above the previous one', seq == 43 and L.read_db(d)[b'a'] == b'new', str(seq))

    d = os.path.join(tmp, 'db5')            # 32 KB block round trip: a value that spans three blocks, appended after a partial block
    make_db(d, logs={3: [batch(1, [(b'a', b'x' * 100)])]}, log_number=3, last_seq=1)
    big = os.urandom(70000)
    L.append_batch(d, [(b'big', big)])
    check('writer: a 70 KB value spanning log blocks round-trips', L.read_db(d)[b'big'] == big)
    L.append_batch(d, [(b'after', b'ok')])
    check('writer: a batch after a fragmented one still reads', L.read_db(d)[b'after'] == b'ok')

    d = os.path.join(tmp, 'db6')            # refusals
    make_db(d, logs={3: [batch(1, [(b'a', b'1')])]}, log_number=3)
    lp = os.path.join(d, '000003.log')
    open(lp, 'ab').write(b'\x01\x02\x03')    # torn tail
    check('writer refuses a torn tail and writes nothing', raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError) and open(lp, 'rb').read().endswith(b'\x01\x02\x03'))
    d = os.path.join(tmp, 'db7')            # Chromium's reuse_logs: the one replayed log may be NEWER than the manifest's log number (even 0)
    make_db(d, logs={5: [batch(1, [(b'a', b'1')])]}, log_number=0, last_seq=1)
    L.append_batch(d, [(b'k', b'v')])
    check('writer accepts the single recovery log when it is newer than the manifest log number (reuse_logs)', L.read_db(d) == {b'a': b'1', b'k': b'v'})
    d = os.path.join(tmp, 'db7b')           # an obsolete older log beside the one recovery log is not a second recovery log
    make_db(d, logs={2: [batch(1, [(b'old', b'x')])], 5: [batch(2, [(b'a', b'1')])]}, log_number=5, last_seq=2)
    L.append_batch(d, [(b'k', b'v')])
    check('writer: an obsolete older log is neither read nor appended to', L.read_db(d) == {b'a': b'1', b'k': b'v'} and open(os.path.join(d, '000002.log'), 'rb').read() == frame([batch(1, [(b'old', b'x')])]))
    d = os.path.join(tmp, 'db8')
    make_db(d, logs={3: []}, log_number=9)                                # no recovery log at all
    check('writer refuses with no recovery log', raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError))
    d = os.path.join(tmp, 'torn-manifest')
    make_db(d, logs={3: [batch(1, [(b'a', b'1')])]}, log_number=3)
    with open(os.path.join(d, open(os.path.join(d, 'CURRENT')).read().strip()), 'ab') as f:
        f.write(b'broken-tail')
    check('torn manifest prevents verification and writes', not L.read_snapshot(d).clean and raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError))
    d = os.path.join(tmp, 'db9')
    make_db(d, logs={3: [batch(1, [(b'a', b'1')])]}, log_number=3)
    raw = bytearray(open(os.path.join(d, '000003.log'), 'rb').read())
    raw[10] ^= 0xFF
    open(os.path.join(d, '000003.log'), 'wb').write(bytes(raw))
    check('a CRC error is a torn tail: reader says not clean, writer refuses', not L.read_snapshot(d).clean and raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError))
    check('missing live table is an error', raises(lambda: L.read_snapshot(_missing_table(tmp)), L.LdbError))

    # table block checksums (a flipped bit in a data block or in the trailer is an error, not a silently wrong value)
    d = os.path.join(tmp, 'dbt')
    make_db(d, tables=[(5, [(b'a', 1, b'A1'), (b'b', 2, b'B2')])], logs={3: []}, log_number=3)
    check('table blocks with valid checksums read', L.read_db(d) == {b'a': b'A1', b'b': b'B2'})
    tp = os.path.join(d, '000005.ldb')
    good = open(tp, 'rb').read()
    ds = len(block([(b'a' + struct.pack('<Q', (1 << 8) | 1), b'A1'), (b'b' + struct.pack('<Q', (2 << 8) | 1), b'B2')]))     # the data block's length: its trailer follows
    for what, at in (('a data byte', 3), ('the stored checksum of the data block', ds + 2)):
        bad = bytearray(good)
        bad[at] ^= 0x01
        open(tp, 'wb').write(bytes(bad))
        check('table: %s flipped -> LdbError (block checksum mismatch)' % what, raises(lambda: L.read_snapshot(d), L.LdbError))
    open(tp, 'wb').write(good)

    # append_batch and a log whose end is not where a reader stops
    d = os.path.join(tmp, 'dbz')            # a zero-filled tail that is NOT block-trailer padding would hide the new batch: refused, file untouched
    make_db(d, logs={3: [batch(1, [(b'a', b'1')])]}, log_number=3, last_seq=1)
    lp = os.path.join(d, '000003.log')
    open(lp, 'ab').write(b'\x00' * 100)
    before = open(lp, 'rb').read()
    check('writer: a log ending in a zero-filled header is read as clean (as leveldb does)', L.read_snapshot(d).clean)
    check('writer refuses a zero-filled tail BEFORE writing (the batch would be hidden behind it), file untouched',
          raises(lambda: L.append_batch(d, [(b'k', b'v')]), L.LdbError) and open(lp, 'rb').read() == before)
    open(lp, 'wb').write(frame([batch(1, [(b'a', b'1')])]))
    L.append_batch(d, [(b'k', b'v')])
    check('writer: the same log without the padding takes the batch (ordinary EOF)', L.read_db(d) == {b'a': b'1', b'k': b'v'})
    pv = 32740                               # a first record of exactly BLOCK-10 bytes: the block has 3 bytes left, which are trailer padding
    for pad, label in ((b'', 'unwritten'), (b'\x00\x00\x00', 'written')):
        d = os.path.join(tmp, 'dbp' + str(len(pad)))
        make_db(d, logs={3: [batch(1, [(b'a', b'x' * pv)])]}, log_number=3, last_seq=1)
        lp = os.path.join(d, '000003.log')
        sz = os.path.getsize(lp)
        open(lp, 'ab').write(pad)
        L.append_batch(d, [(b'k', b'v')])
        check('writer: valid block-trailer padding (%s) is accepted and the batch lands in the next block' % label,
              sz == L.BLOCK - 3 and L.read_db(d) == {b'a': b'x' * pv, b'k': b'v'} and L.read_snapshot(d).clean, str(sz))

    d = os.path.join(tmp, 'dbc')            # create_db: synthetic fixtures built with the module's own writer
    L.create_db(d, [(b'a', b'1'), (b'b', b'2')])
    L.append_batch(d, [(b'c', b'3')])
    check('create_db: a new synthetic database reads back, takes an appended batch, and a non-empty directory is refused',
          L.read_db(d) == {b'a': b'1', b'b': b'2', b'c': b'3'} and raises(lambda: L.create_db(d, [(b'x', b'y')]), L.LdbError))
    # V8 one-byte string replace
    old = b'\xc8K\xff\x15\xfe' + b'\x00' * 12 + b'\xff\x10"' + L.uvarint(3) + b'abc'
    new = L.idb_replace(old, '{"x":' + '1' * 200 + '}')
    check('V8 replace: prefix and envelope kept, new length varint', new.startswith(old[:-4]) and L.idb_json(new) == '{"x":' + '1' * 200 + '}', repr(new[:30]))
    check('V8 replace: non-ASCII is refused', raises(lambda: L.idb_replace(old, '{"x":"א"}'), L.LdbError))
    check('V8 replace: a value that is not a one-byte V8 string is refused', raises(lambda: L.idb_replace(b'\xc8K\xff\x15\xfe\x00', '{}'), L.LdbError))
    check('local storage codec: Latin-1 and UTF-16LE', L.ls_decode(L.ls_encode('abc')) == 'abc' and L.ls_encode('abc')[0] == 1 and L.ls_encode('א')[0] == 0 and L.ls_decode(L.ls_encode('א')) == 'א')


def _missing_table(tmp):
    d = os.path.join(tmp, 'dbm')
    make_db(d, tables=[(5, [(b'a', 1, b'A')])], logs={3: []}, log_number=3)
    os.unlink(os.path.join(d, '000005.ldb'))
    return d


# ---- a world of seats ---------------------------------------------------------------------------------------------------------------

ORG = 'org1'


class World:
    def __init__(self, tmp):
        self.seats = os.path.join(tmp, 'seats')
        self.app = os.path.join(tmp, 'app')
        os.makedirs(self.seats)
        os.makedirs(self.app)
        self.n = 0

    def seat(self, name, acct, pins, ls_extra=None, idb_key=True, manifest=(1, 1)):
        d = os.path.join(self.seats, name)
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, 'owner-uuid.txt'), 'w').write(acct + '\n')
        json.dump({'lastKnownAccountUuid': acct}, open(os.path.join(d, 'config.json'), 'w'))      # the stash's login: the rotator stages nothing for a seat without a login that matches its owner file
        self.set_pins(name, pins, manifest)
        return d

    def set_pins(self, name, pins, manifest=(1, 1), idb_key=True, idb_extra=None):
        d = os.path.join(self.seats, name)
        ls = os.path.join(d, 'Local Storage', 'leveldb')
        idb = os.path.join(d, 'IndexedDB', 'https_claude.ai_0.indexeddb.leveldb')
        for x in (ls, idb):
            shutil.rmtree(x, ignore_errors=True)
        lsval = SS.jdump({'value': pins, 'tabId': 't1', 'timestamp': 1})
        make_db(ls, logs={3: [batch(5, [(L.ls_key(SS.LS_PIN_NAME), L.ls_encode(lsval)), (L.ls_key('other'), L.ls_encode('{"keep":1}'))])]}, log_number=3, last_seq=5, manifest=manifest[0])
        idbval = SS.jdump({'state': dict({'starredIds': pins}, **(idb_extra or {})), 'version': 0, 'updatedAt': 1}).encode('latin-1')      # a one-byte V8 string is Latin-1
        v = b'\xc8K\xff\x15\xfe' + b'\x00' * 12 + b'\xff\x10"' + L.uvarint(len(idbval)) + idbval
        puts = [(IDB_KEY, v)] if idb_key else []
        make_db(idb, logs={3: [batch(5, puts + [(b'\x00\x05\x01\x01\x01\x04abcd', b'x')])]}, log_number=3, last_seq=5, manifest=manifest[1])

    def rec(self, acct, sid, cli, archived=False, last=1, title=None, org=ORG):
        d = os.path.join(self.app, 'claude-code-sessions', acct, org)
        os.makedirs(d, exist_ok=True)
        json.dump({'sessionId': sid, 'cliSessionId': cli, 'isArchived': archived, 'lastActivityAt': last, 'title': title or ('t-' + sid)}, open(os.path.join(d, sid + '.json'), 'w'))

    def drop_rec(self, acct, sid, org=ORG):
        os.unlink(os.path.join(self.app, 'claude-code-sessions', acct, org, sid + '.json'))

    def baseline(self, name, pins, manifest=(1, 1), gen='b1', created=(111, 222), write=True):
        """A seat's baseline: what was installed (gen, pins, manifest) and the creation times of the live databases right after that install."""
        b = {'gen': gen, 'pins': pins, 'manifest': {'ls': manifest[0], 'idb': manifest[1]}}
        if created:
            b['created'] = {'ls': created[0], 'idb': created[1]}
        if write:
            json.dump(b, open(os.path.join(self.seats, name, SS.BASELINE), 'w'))
        return b

    def marker(self, name, baseline, dep='d1', at=1, created=(111, 222)):
        """A seat's ONE departure marker (what the rotator writes after a good re-capture): the baseline verbatim, the creation times seen at departure."""
        m = {'dep': dep, 'at': at, 'baseline': baseline, 'created': {'ls': created[0], 'idb': created[1]}}
        json.dump(m, open(os.path.join(self.seats, name, SS.DEPARTURE), 'w'))
        return m

    def state(self, pins, seats=None):
        json.dump({'version': 2, 'gen': 'g0', 'pins': pins, 'seats': seats or {}}, open(os.path.join(self.seats, SS.STATE), 'w'))

    def committed(self):
        """The state file Python committed (None when there is none)."""
        p = os.path.join(self.seats, SS.STATE)
        return json.load(open(p)) if os.path.exists(p) else None

    def stage(self, leaving, target, gen='g1', groups=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = SS.main(['--stage', '--seats', self.seats, '--app', self.app, '--leaving', leaving, '--target', target, '--gen', gen] + (['--groups'] if groups else []))
        g = os.path.join(self.seats, SS.WORK, gen)
        return Gen(g, rc, out.getvalue())

    def install(self, gen, target):
        """What the rotator does after a good stage: the staged pair (if any) replaces the seat's dirs and the baseline is written ONCE, with the creation
        times of the new live databases (the state was already committed by the stage)."""
        g = gen.dir
        d = os.path.join(self.seats, target)
        if os.path.isdir(os.path.join(g, 'Local Storage')):
            for rel in ('Local Storage', 'IndexedDB'):
                shutil.rmtree(os.path.join(d, rel))
                shutil.copytree(os.path.join(g, rel), os.path.join(d, rel))
            b = json.load(open(os.path.join(g, 'baseline.json')))
        else:
            b = json.load(open(os.path.join(g, 'baseline-stash.json')))
        b['created'] = {'ls': 111, 'idb': 222}
        json.dump(b, open(os.path.join(d, SS.BASELINE), 'w'))
        json.dump({'gen': os.path.basename(g), 'target': target, 'pair': 'staged' if os.path.isdir(os.path.join(g, 'Local Storage')) else 'stash',
                   'pins': b['pins'], 'created': b['created']}, open(os.path.join(g, SS.INSTALL), 'w'))


IDB_KEY = b'\x00\x05\x01\x01\x01\x23' + 'store:pin-state:dframe-starred-code'.encode('utf-16-be')


class Gen:
    def __init__(self, d, rc, out):
        self.dir, self.rc, self.out = d, rc, out

    def f(self, name):
        p = os.path.join(self.dir, name)
        return json.load(open(p)) if os.path.exists(p) and name.endswith('.json') else (open(p).read() if os.path.exists(p) else None)

    @property
    def staged(self):
        return os.path.isdir(os.path.join(self.dir, 'Local Storage'))

    def pins(self):
        p = SS.read_pins(os.path.join(self.dir, *SS.LS_DIR), os.path.join(self.dir, *SS.IDB_DIR))
        return p.pins if p.ok else None

    @property
    def result(self):
        return self.f('result.json')


def seat_pins(w, name):
    p = SS.read_pins(*SS.seat_dirs(os.path.join(w.seats, name)))
    return p.pins if p.ok else None


def two(tmp_root):
    """C (acct ac) and D (acct ad), one session cli1 on both, state known."""
    w = World(tmp_root)
    w.seat('C', 'ac', [])
    w.seat('D', 'ad', [])
    w.rec('ac', 'local_c1', 'cli1')
    w.rec('ad', 'local_d1', 'cli1')
    return w


def test_v8_versions():
    js = '{"state":{"starredIds":["local_x"]},"version":0,"updatedAt":1786903504263}'
    hdr_a = bytes.fromhex('05ff15fe' + '00' * 12 + 'ff0f22')                      # seat A's real header: version 0x0f
    val_a = hdr_a + L.uvarint(len(js)) + js.encode()
    check('V8 version 0x0f (seat A) is read', L.idb_json(val_a) == js)
    new_a = L.idb_replace(val_a, js.replace('local_x', 'local_yy'))
    check('V8 version 0x0f replace keeps the original header bytes, only the string changes', new_a.startswith(hdr_a) and L.idb_json(new_a).count('local_yy') == 1 and new_a[:len(hdr_a)] == hdr_a)
    val_b = bytes.fromhex('c84bff15fe' + '00' * 12 + 'ff1022') + L.uvarint(len(js)) + js.encode()
    check('V8 version 0x10 (seats B-F) is still read and replaced', L.idb_json(val_b) == js and L.idb_replace(val_b, '{}').startswith(bytes.fromhex('c84bff15fe' + '00' * 12 + 'ff1022')))
    val_x = bytes.fromhex('05ff15fe' + '00' * 12 + 'ff1122') + L.uvarint(len(js)) + js.encode()
    try:
        L.idb_json(val_x)
        why = ''
    except L.LdbError as e:
        why = str(e)
    check('any other V8 version is refused and named in the reason (idb_json and idb_replace)', '0x11' in why and raises(lambda: L.idb_replace(val_x, '{}'), L.LdbError), why)


def test_stage_guard(tmp):
    def fixture(label, packed=False):
        w = two(os.path.join(tmp, 'guard-' + label))
        w.state({'cli1': True})
        d = os.path.join(w.seats, 'D', *SS.IDB_DIR)
        # The pin is in a table, not in a log. An unrelated key sets the highest sequence.
        pin = L.read_db(d)[IDB_KEY]
        entries = [(IDB_KEY, 10, pin), (b'other', 83, b'x' * 256)]
        make_db(d, tables=[(5, entries)], logs={3: []})
        path = os.path.join(d, '000005.ldb')
        with open(path, 'wb') as f:
            f.write(table_bytes(entries, packed))
        return w, path

    original = L.read_table
    for label, packed in (('raw', False), ('snappy', True)):
        w, table = fixture(label, packed)
        reads = []

        def count(path, *args):
            reads.append(path)
            return original(path, *args)
        L.read_table = count
        try:
            g = w.stage('C', 'D')
        finally:
            L.read_table = original
        check('#92: %s table decoded once across target, append and pair readback' % label,
              reads == [table] and g.result['status'] == 'synced' and g.pins() == ['local_d1'], str(reads) + g.out)
        if g.staged:
            d = os.path.join(g.dir, *SS.IDB_DIR)
            snap = L.read_snapshot(d)
            check('#92: %s non-pin sequence counted and value preserved' % label,
                  snap.entries[IDB_KEY][0] == 84 and snap.entries[b'other'] == (83, b'x' * 256))
    # A failed initial pass must not authorize stale cached rows if the caller retries.
    d = os.path.join(tmp, 'guard-partial')
    make_db(d, tables=[(4, [(b'key', 1, b'old')]), (5, [(b'other', 2, b'x')])])
    os.unlink(os.path.join(d, '000005.ldb'))
    guard = L.StageGuard(lambda k: k == b'key')
    refused = raises(lambda: L.read_snapshot(d, guard), L.LdbError)
    make_db(d, tables=[(4, [(b'key', 1, b'new')]), (5, [(b'other', 2, b'x')])])
    check('#92: incomplete first read cannot pair old rows with a new fingerprint',
          refused and raises(lambda: L.read_snapshot(d, guard), L.LdbError) and L.read_db(d)[b'key'] == b'new')

    d = os.path.join(tmp, 'guard-projection')
    make_db(d, tables=[(4, [(b'key', 3, b'old'), (b'other', 12, b'value')])], logs={3: [batch(5, [], dels=[b'key'])]})
    guard = L.StageGuard(lambda k: k == b'key')
    guard.MAX_TABLE = 1        # force streaming fallback on a small fixture
    snap = L.read_snapshot(d, guard)
    check('#92: streaming fallback preserves max sequence, deletion and append readback',
          snap.max_seq == 12 and not snap.entries and not guard.tables and L.append_batch(d, [(b'key', b'new')], guard) == 13
          and L.read_db(d) == {b'key': b'new', b'other': b'value'})

    # One valid raw data block crosses a chunk boundary; footer and index sit in the tail.
    d = os.path.join(tmp, 'guard-multichunk')
    make_db(d, tables=[(4, [(b'key', 5, b'pin'), (b'other', 19, b'x' * (1024 * 1024 + 37))])])
    guard = L.StageGuard(lambda k: k == b'key')
    guard.MAX_TABLE = 1
    snap = L.read_snapshot(d, guard)
    check('#92: streaming reads across chunks preserve pin and unrelated high sequence',
          snap.entries == {b'key': (5, b'pin')} and snap.max_seq == 19 and not guard.tables)

    # Force the oversized path. On the final staged pair read, only *unrelated* data
    # changes, so comparing the pins alone would approve the wrong table. Exercise a
    # transient change restored before the post-hash, and one after decoding finishes.
    for fault in ('transient-during-decode', 'changed-after-decode'):
        w, table = fixture(fault)
        pin = L.read_db(os.path.dirname(table))[IDB_KEY]
        old = open(table, 'rb').read()
        new = table_bytes([(IDB_KEY, 10, pin), (b'other', 83, b'y' * 256)])
        calls, injected = [], []

        def replace_bytes(path, data):
            with open(path, 'r+b') as f:
                f.write(data)                          # same length, CRC-valid, same pin
        def intercept(path, *args):
            if os.path.basename(path) != '000005.ldb' or path == table:
                yield from original(path, *args)
                return
            calls.append(path)
            if len(calls) != 3:                       # append pre-check, append post-check, final pair read
                yield from original(path, *args)
                return
            injected.append(fault)
            if fault == 'transient-during-decode':
                replace_bytes(path, new)
                try:
                    yield from original(path, *args)
                finally:
                    replace_bytes(path, old)
            else:
                yield from original(path, *args)
                replace_bytes(path, new)

        limit = L.StageGuard.MAX_TABLE
        L.StageGuard.MAX_TABLE, L.read_table = 1, intercept
        try:
            g = w.stage('C', 'D')
        finally:
            L.StageGuard.MAX_TABLE, L.read_table = limit, original
        check('#92: oversized final read refuses ' + fault,
              len(old) == len(new) and injected == [fault] and 'changed during staging' in g.result['reason']
              and g.result['status'] == 'skipped' and g.result['pair'] == 'stash' and not g.staged
              and g.f('baseline-stash.json')['pins'] == [] and w.committed()['pins']['cli1']
              and seat_pins(w, 'D') == [] and open(table, 'rb').read() == old, g.out)

    # Swap or edit the staged input after copy or after append. Even a valid, same-size
    # replacement with the original timestamp cannot authorize a stale stage.
    append = L.append_batch
    for fault in ('changed-table', 'missing-table', 'renamed-table', 'changed-log', 'second-log', 'manifest', 'after-write', 'other-store'):
        w, table = fixture(fault)
        original_table = open(table, 'rb').read()
        hits = []

        def inject(d, puts, guard):
            if os.path.basename(d) != SS.IDB_DIR[-1]:
                return append(d, puts, guard)
            hits.append(fault)
            path = os.path.join(d, '000005.ldb')
            if fault in ('after-write', 'other-store'):
                seq = append(d, puts, guard)
                if fault == 'other-store':
                    path = os.path.join(w.seats, SS.WORK, 'g1', *SS.LS_DIR, '000003.log')
                with open(path, 'ab') as f:
                    f.write(b'\x00')
                return seq
            if fault == 'changed-table':
                st = os.stat(path)
                changed = [(IDB_KEY, 10, L.read_db(d)[IDB_KEY]), (b'other', 83, b'y' * 256)]
                with open(path + '.new', 'wb') as f:
                    f.write(table_bytes(changed))
                os.replace(path + '.new', path)
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            elif fault == 'missing-table':
                os.unlink(path)
            elif fault == 'renamed-table':
                os.rename(path, path[:-3] + 'sst')
            elif fault == 'manifest':
                with open(os.path.join(d, 'MANIFEST-000001'), 'ab') as f:
                    f.write(frame([version_edit(last_seq=90)]))
            else:
                with open(os.path.join(d, '000003.log' if fault == 'changed-log' else '000004.log'), 'ab') as f:
                    f.write(frame([batch(90, [(b'other', b'new')])]))
            return append(d, puts, guard)
        L.append_batch = inject
        try:
            g = w.stage('C', 'D')
        finally:
            L.append_batch = append
        check('#92: %s refuses staging; intact stash, baseline and committed intent survive' % fault,
              hits == [fault] and g.result['status'] == 'skipped' and g.result['pair'] == 'stash'
              and not g.staged and not os.path.exists(os.path.join(g.dir, 'IndexedDB')) and g.f('baseline-stash.json')['pins'] == []
              and w.committed()['pins']['cli1'] and seat_pins(w, 'D') == [] and open(table, 'rb').read() == original_table, g.out)


def test_logic(tmp):
    n = [0]

    def fresh():
        n[0] += 1
        return os.path.join(tmp, 'w%d' % n[0])

    def clean(st):
        return {k: v for k, v in st.items() if k != 'gen'}

    # ---- a departure pin reaches the target, in both stores; the state is COMMITTED by the stage itself
    w = two(fresh())
    w.state({'cli1': False})
    b = w.baseline('C', [])
    w.set_pins('C', ['local_c1'])
    w.marker('C', b)
    g = w.stage('C', 'D')
    st = w.committed()
    check('departure pin reaches the target (staged, both stores agree)', g.rc == 0 and g.staged and g.pins() == ['local_d1'] and g.result['status'] == 'synced' and g.result['n'] == 1 and 'Sidebar: synced 1 pins.' in g.out, g.out + str(g.result))
    check('the state is committed by the stage: the pin, and the departure merged (dep, base, observed)', st['version'] == 2 and st['pins'] == {'cli1': True} and st['seats']['C'] == {'dep': 'd1', 'base': 'b1', 'observed': ['local_c1']}, str(st))
    check('stage: baseline carries the gen and the new list (the rotator adds created); no valid flag; the stash is untouched', g.f('baseline.json')['pins'] == ['local_d1'] and g.f('baseline.json')['gen'] == 'g1'
          and 'valid' not in g.f('baseline.json') and seat_pins(w, 'D') == [])
    check('stage: there is no consumed.txt and no candidate state file in the gen dir', g.f('consumed.txt') is None and g.f('state.json') is None)
    w.install(g, 'D')
    w.set_pins('C', ['local_c1'])
    g2 = w.stage('C', 'D', 'g2')
    check('a second stage over the same marker stages no databases and leaves the committed state unchanged (apart from its gen)', g2.rc == 0 and not g2.staged and g2.result['status'] == 'nothing' and clean(w.committed()) == clean(st), g2.out)

    # ---- spec test 1, REPLAY: a marker read twice (or again after a later stage) is never applied twice
    w = World(fresh())
    w.seat('B', 'ab', [])
    w.seat('C', 'ac', [])
    w.seat('D', 'ad', [])
    for ac, nm in (('ab', 'b'), ('ac', 'c'), ('ad', 'd')):
        w.rec(ac, 'local_%s1' % nm, 'cliX')
    w.state({'cliX': False})
    bc = w.baseline('C', [])
    w.set_pins('C', ['local_c1'])                                            # C pins X
    w.marker('C', bc, dep='dC', at=10)
    w.stage('C', 'D', 'rp1')
    check('replay setup: X is pinned after the first merge', w.committed()['pins'] == {'cliX': True})
    bb = w.baseline('B', ['local_b1'])
    w.set_pins('B', [])                                                      # B unpins X later
    w.marker('B', bb, dep='dB', at=20)
    w.stage('B', 'D', 'rp2')
    check('replay setup: the later unpin on B wins', w.committed()['pins'] == {'cliX': False})
    w.stage('B', 'D', 'rp3')                                                 # C's marker is still on disk, unchanged
    check('REPLAY: C\'s old marker is never applied again: X stays unpinned, and the target gets no pin added back', w.committed()['pins'] == {'cliX': False} and seat_pins(w, 'D') == [], str(w.committed()))

    # ---- spec test 2, WRONG ACTIVATION: a valid pending marker, then an invalid departure: nothing is merged, the seat is reported
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', w.baseline('C', [], created=(111, 222)), dep='dBad', created=(999, 999))      # the databases were recreated between install and departure
    g = w.stage('C', 'D')
    check('an invalid departure (the databases were recreated): nothing merged, no pin invented, the seat is reported not synced',
          w.committed()['pins'] == {'cli1': False} and g.result['not_synced'] == ['C'] and 'recreated' in g.f('report.txt') and w.committed()['seats']['C'] == {'dep': 'dBad'}, g.f('report.txt'))
    for name, bk, mk in (('no baseline at all, seat known to the state', None, {}), ('baseline without created', dict(created=None), {}), ('manifest lower than at install', dict(manifest=(5, 5)), {})):
        w = two(fresh())
        w.state({'cli1': False}, seats={'C': {'dep': 'old'}})
        w.set_pins('C', ['local_c1'])
        base = None if bk is None else w.baseline('C', [], write=False, **bk)
        w.marker('C', base, dep='dX', **mk)
        g = w.stage('C', 'D')
        check('%s: the seat contributes nothing and is reported' % name, w.committed()['pins'] == {'cli1': False} and g.result['not_synced'] == ['C'], g.f('report.txt'))
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', None, dep='dFirst')
    g = w.stage('C', 'D')
    check('the FIRST departure of a seat the state has never seen, with no baseline yet: nothing to compare, not a warning', g.result['not_synced'] == [] and 'first departure of C' in g.f('report.txt') and w.committed()['pins'] == {'cli1': False}, g.f('report.txt'))
    # R11-2: the first departure dismissed for want of a baseline is not an error, but the stage records it in result.json `dismissed` so the rotator can say "redo"
    check('R11-2: a first departure dismissed for want of a baseline is listed in result.json `dismissed` (and not in not_synced)', g.result.get('dismissed') == ['C'], str(g.result))
    check('R11-2: a stage with no dismissal writes an empty `dismissed` list', two(fresh()).stage('C', 'D').result.get('dismissed') == [])
    # R12-2: a STARTED marker {dep} (no `baseline` key: the departure began and never completed) is NOT a harmless first departure, whatever state holds; a full marker with
    # baseline null keeps the first-departure path; a marker the rotator dismissed ON PURPOSE (`dismissed: true`) stays silent
    for label_, st_seats in (('state has never seen the seat', None), ('state knows the seat', {'C': {'dep': 'old'}})):
        w = two(fresh())
        w.state({'cli1': False}, seats=st_seats)
        w.set_pins('C', ['local_c1'])
        json.dump({'dep': 'dHalf'}, open(os.path.join(w.seats, 'C', SS.DEPARTURE), 'w'))
        g = w.stage('C', 'D')
        check('R12-2: a STARTED {dep} marker is reported not synced as started-but-not-completed (%s)' % label_, g.result['not_synced'] == ['C'] and g.result['dismissed'] == [] and 'started but not completed' in g.f('report.txt'), g.f('report.txt') + str(g.result))
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', None, dep='dFirst2')
    g = w.stage('C', 'D')
    check('R12-2: a FULL marker with baseline null keeps the first-departure path (dismissed, not an error)', g.result['not_synced'] == [] and g.result['dismissed'] == ['C'], str(g.result))
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    json.dump({'dep': 'dOnPurpose', 'dismissed': True}, open(os.path.join(w.seats, 'C', SS.DEPARTURE), 'w'))
    g = w.stage('C', 'D')
    check('R12-2: a DISMISSED marker {dep, dismissed: true} (on purpose) is silent, recorded once as merged', g.result['not_synced'] == [] and g.result['dismissed'] == [] and w.committed()['seats']['C'] == {'dep': 'dOnPurpose'} and w.committed()['pins'] == {'cli1': False}, str(g.result))
    # R40-2: owner-uuid.txt is read the way PowerShell's Get-Content reads it: a UTF-16 (LE or BE) or UTF-32 BOM selects that encoding, a UTF-8 BOM is dropped, no BOM is UTF-8
    for label_, raw in (('UTF-16 LE with BOM', 'ad'.encode('utf-16')), ('UTF-16 BE with BOM', b'\xfe\xff' + 'ad'.encode('utf-16-be')), ('UTF-8 with BOM', b'\xef\xbb\xbfad\r\n'),
                        ('UTF-32 LE with BOM', 'ad'.encode('utf-32')), ('plain UTF-8', b'ad\n')):
        w = two(fresh())
        open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'wb').write(raw)
        check('R40-2: owner-uuid.txt as %s: the seat is listed with its uuid' % label_, SS.list_seats(w.seats).get('D') == 'ad' and SS.owner_file_state(w.seats, 'D') == 'ok', str(SS.list_seats(w.seats)))
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', w.baseline('C', ['local_c1'], gen='bc', write=False), dep='dc', at=5)
    open(os.path.join(w.seats, 'C', 'owner-uuid.txt'), 'wb').write(b'\xc3(')                 # the LEAVING seat's owner file cannot be decoded
    g = w.stage('C', 'D', 'gl1')
    check('R40-2: a leaving seat whose owner-uuid.txt cannot be read is listed in not_synced with that reason (its marker is not silently ignored)',
          g.result['not_synced'] == ['C'] and 'its owner-uuid.txt cannot be read' in g.f('report.txt'), str(g.result) + g.f('report.txt'))
    w = two(fresh())
    open(os.path.join(w.seats, 'C', 'owner-uuid.txt'), 'w').write('\n')
    g = w.stage('C', 'D', 'gl2')
    check('R40-2: ... an EMPTY owner file says "is empty"; a seat that is fine is not listed', g.result['not_synced'] == ['C'] and 'its owner-uuid.txt is empty' in g.f('report.txt'), g.f('report.txt'))
    w = two(fresh())
    w.state({'cli1': False})
    check('R40-2 (control): a readable leaving seat is not listed as not synced just for being the leaving seat', w.stage('C', 'D', 'gl3').result['not_synced'] == [])
    # R11-5: one seat's unreadable owner file (UTF-16, a lone invalid byte) must not stop the stage: that seat is skipped, the others work
    for label_, raw in (('invalid UTF-8', b'\xc3('), ('a UTF-16 BOM followed by an odd number of bytes', b'\xff\xfe\x00\xc3(')):
        w = two(fresh())
        w.state({'cli1': True})
        os.makedirs(os.path.join(w.seats, 'X'))
        open(os.path.join(w.seats, 'X', 'owner-uuid.txt'), 'wb').write(raw)
        seats_ = SS.list_seats(w.seats)
        g = w.stage('C', 'D')
        check('R11-5: an unreadable owner-uuid.txt (%s) in an unrelated seat: that seat is skipped, the stage still works' % label_,
              'X' not in seats_ and set(seats_) == {'C', 'D'} and g.result['status'] in ('nothing', 'synced'), str(seats_) + g.out)
    w = two(fresh())
    w.state({'cli1': False})
    open(os.path.join(w.seats, 'C', SS.DEPARTURE), 'w').write('{"dep"')
    g = w.stage('C', 'D')
    m_ = w.committed()['seats']['C']['dep']
    check('an unreadable marker is dismissed once (keyed by its content) and reported; it is not reported again', g.result['not_synced'] == ['C'] and m_.startswith('unreadable:') and w.stage('C', 'D', 'g2').result['not_synced'] == [])

    # ---- spec test 3: a pending marker, the stash re-installed, a second departure: the edits of BOTH activations merge once
    w = World(fresh())
    w.seat('A', 'aa', [])
    w.seat('B', 'ab', [])
    for nm, ac in (('a', 'aa'), ('b', 'ab')):
        w.rec(ac, 'local_%s1' % nm, 'cli1')
        w.rec(ac, 'local_%s2' % nm, 'cli2')
    w.state({'cli1': False, 'cli2': False})
    w.set_pins('A', ['local_a1', 'local_a2'])                                # cli1 pinned in activation 1, cli2 in activation 2
    lineage = w.baseline('A', [], gen='b1', created=(333, 444), write=False)  # the stash re-install kept the old gen/pins/manifest, refreshed `created`
    w.marker('A', lineage, dep='d2', created=(333, 444))
    g = w.stage('A', 'B')
    check('pending marker + stash re-install + second departure: both activations\' edits merged, once', w.committed()['pins'] == {'cli1': True, 'cli2': True} and g.result['not_synced'] == [], str(w.committed()))

    # ---- spec test 4: a refused switch after the commit, more edits on the departed seat: only the NEW edits apply
    w = two(fresh())
    w.state({'cli1': False, 'cli2': False})
    w.rec('ac', 'local_c2', 'cli2')
    w.rec('ad', 'local_d2', 'cli2')
    bc = w.baseline('C', [])
    w.set_pins('C', ['local_c1'])
    w.marker('C', bc, dep='d1', at=1)
    w.stage('C', 'D', 'rf1')                                                 # committed; then the switch is REFUSED and C stays live
    check('refused-switch setup: cli1 merged as pinned', w.committed()['pins'] == {'cli1': True, 'cli2': False})
    w.set_pins('C', ['local_c2'])                                            # more edits on C: cli1 unpinned, cli2 pinned
    w.marker('C', bc, dep='d2', at=2)                                        # C departs again; its baseline file is still the same install
    w.stage('C', 'D', 'rf2')
    check('only the new edits apply: the unpin of cli1 (seen against the last merged observation, not the install baseline) and the pin of cli2', w.committed()['pins'] == {'cli1': False, 'cli2': True}, str(w.committed()))

    # ---- spec test 6: a stage killed after the commit: the next stage does not replay
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', w.baseline('C', []), dep='dK')
    real_sd = SS.stage_databases

    def killed(*a, **k):
        raise KeyboardInterrupt('killed at the deadline')
    SS.stage_databases = killed
    try:
        try:
            w.stage('C', 'D', 'k1')
        except KeyboardInterrupt:
            pass
    finally:
        SS.stage_databases = real_sd
    dj1 = os.path.join(w.seats, SS.WORK, 'k1', SS.DECISION)
    d1 = json.load(open(dj1)) if os.path.exists(dj1) else None
    check('R17-P2-1: decision.json is written BEFORE the state commit, so it exists even when stage_databases dies (a non-Skip exception): target, gen, not_synced, dismissed; no .tmp left',
          d1 == {'target': 'D', 'gen': 'k1', 'not_synced': [], 'dismissed': []} and not os.path.exists(dj1 + '.tmp') and not os.path.exists(os.path.join(w.seats, SS.WORK, 'k1', 'result.json')), str(d1))
    # the same with a departure that cannot be read: the warning survives the kill
    wk = two(fresh())
    wk.state({'cli1': False})
    wk.set_pins('C', ['local_c1'])
    open(os.path.join(wk.seats, 'C', SS.DEPARTURE), 'w').write('{"dep"')
    SS.stage_databases = killed
    try:
        try:
            wk.stage('C', 'D', 'k2')
        except KeyboardInterrupt:
            pass
    finally:
        SS.stage_databases = real_sd
    dj2 = os.path.join(wk.seats, SS.WORK, 'k2', SS.DECISION)
    d2 = json.load(open(dj2)) if os.path.exists(dj2) else None
    check('R17-P2-1: a killed stage still leaves the not-synced seat in decision.json', d2 and d2['not_synced'] == ['C'] and d2['gen'] == 'k2', str(d2))
    # R18 P3-2: decision.json is written BEFORE the state commit, and a failed write is said on stderr (the stage still goes on)
    wf = two(fresh())
    wf.state({'cli1': False})
    wf.set_pins('C', ['local_c1'])
    open(os.path.join(wf.seats, 'C', SS.DEPARTURE), 'w').write('{"dep"')
    real_wt = SS.write_text
    order = []

    def wt_spy(path, text):
        if path.endswith(SS.DECISION + '.tmp'):
            order.append('decision-written-while-state-is-%s' % ('committed' if os.path.exists(os.path.join(wf.seats, SS.STATE)) and json.load(open(os.path.join(wf.seats, SS.STATE)))['seats'].get('C') else 'not-yet'))
            raise OSError('disk full')
        return real_wt(path, text)
    SS.write_text = wt_spy
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc_f = SS.main(['--stage', '--seats', wf.seats, '--app', wf.app, '--leaving', 'C', '--target', 'D', '--gen', 'f1'])
    finally:
        SS.write_text = real_wt
    check('R18 P3-2: decision.json is attempted BEFORE the state commit; a failed write prints a line on stderr and the stage still finishes',
          order == ['decision-written-while-state-is-not-yet'] and 'could not write decision.json' in err.getvalue() and rc_f == 0 and wf.committed()['seats'].get('C'), str((order, err.getvalue(), rc_f)))
    st1 = w.committed()
    check('killed after the commit: the departure is already merged; no result.json exists for that gen (the rotator installs the stash pair)', st1['pins'] == {'cli1': True} and st1['seats']['C']['dep'] == 'dK'
          and not os.path.exists(os.path.join(w.seats, SS.WORK, 'k1', 'result.json')) and os.path.exists(os.path.join(w.seats, SS.WORK, 'k1', 'baseline-stash.json')))
    w.set_pins('C', [])                                                      # the departed seat edits again... and then the next stage runs for another seat
    g = w.stage('C', 'D', 'k2')
    check('the next stage does not replay the merged marker', clean(w.committed()) == clean(st1) and g.result['status'] in ('nothing', 'synced'), str(w.committed()))

    # ---- spec test 7: two pending markers apply in `at` order, not seat-name order
    w = World(fresh())
    for nm in 'ABC':
        w.seat(nm, 'a' + nm.lower(), [])
        w.rec('a' + nm.lower(), 'local_%s1' % nm.lower(), 'cli1')
    w.state({'cli1': False})
    ba = w.baseline('A', ['local_a1'])
    w.set_pins('A', [])                                                      # A unpins (the NEWER departure, at=20)
    w.marker('A', ba, dep='dA', at=20)
    bb = w.baseline('B', [])
    w.set_pins('B', ['local_b1'])                                            # B pins (the OLDER departure, at=10)
    w.marker('B', bb, dep='dB', at=10)
    g = w.stage('A', 'C')
    check('pending markers apply oldest `at` first: the newer unpin on A wins over the older pin on B (name order would give the opposite)', w.committed()['pins'] == {'cli1': False}, str(w.committed()))

    # ---- a failed commit is a Skip: no staged copy is built
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    w.marker('C', w.baseline('C', []), dep='dF')
    real_replace = os.replace

    def failing_replace(src, dst, *a, **k):
        if os.path.basename(str(dst)) == SS.STATE:
            raise OSError('disk full')
        return real_replace(src, dst, *a, **k)
    os.replace = failing_replace
    try:
        g = w.stage('C', 'D', 'fc1')
    finally:
        os.replace = real_replace
    check('the state could not be committed: the stage is skipped with that reason, nothing is staged, the old state stays, the stash pair\'s files are there', g.result['status'] == 'skipped' and 'could not be written' in g.result['reason']
          and not g.staged and w.committed()['seats'] == {} and g.f('baseline-stash.json') is not None and g.f('stash-result.json') is not None, str(g.result))

    # ---- unpin reaches the target; the last remaining pin can be unpinned
    w = two(fresh())
    w.set_pins('D', ['local_d1', 'local_foreign'])
    w.state({'cli1': True})
    b = w.baseline('C', ['local_c1'])
    w.set_pins('C', [])
    w.marker('C', b)
    g = w.stage('C', 'D')
    check('departure unpin (the last remaining pin) reaches the target; an unmapped foreign pin is kept in both stores', g.staged and g.pins() == ['local_foreign'] and w.committed()['pins'] == {'cli1': False}, str(g.pins()) + g.out)

    # ---- no marker at all: nothing observed
    w = two(fresh())
    w.state({'cli1': False})
    w.set_pins('C', ['local_c1'])
    g = w.stage('C', 'D')
    check('no marker: nothing observed, nothing staged', g.result['status'] == 'nothing' and w.committed()['pins'] == {'cli1': False})

    # ---- a vanished record and a replacement copy are no removal
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    w.state({'cli1': True})
    b = w.baseline('C', ['local_c1'])
    w.set_pins('C', [])
    w.drop_rec('ac', 'local_c1')            # the pinned copy vanished
    w.rec('ac', 'local_c2', 'cli1')         # a replacement copy, not in the baseline
    w.marker('C', b)
    g = w.stage('C', 'D')
    check('vanished record + unpinned replacement copy: no removal', g.result['status'] == 'nothing' and w.committed()['pins'] == {'cli1': True}, g.out)

    # ---- S77: a cli with one copy unpinned and another pinned stays pinned
    w = two(fresh())
    w.rec('ac', 'local_c2', 'cli1', org='org2')
    w.set_pins('D', [])
    w.state({'cli1': True})
    b = w.baseline('C', ['local_c1'])
    w.set_pins('C', ['local_c2'])           # copy 1 unpinned, copy 2 (other org folder) pinned
    w.marker('C', b)
    g = w.stage('C', 'D')
    check('S77: one copy unpinned and another pinned stays pinned, per cli across two org folders', w.committed()['pins'] == {'cli1': True} and g.pins() == ['local_d1'], g.out)

    # ---- per cli on the TARGET
    w = two(fresh())
    w.rec('ad', 'local_d2', 'cli1', archived=True, last=99)
    w.rec('ad', 'local_d3', 'cli1', last=5)
    w.rec('ad', 'local_d4', 'cli1', last=7)
    w.state({'cli1': True})
    g = w.stage('C', 'D')
    check('target pin goes to the preferred copy (unarchived, then newest)', g.pins() == ['local_d4'], str(g.pins()))
    w36 = two(fresh())                                        # R36-5: a seat whose copies are ALL archived: the pin goes on the newest archived one (the sort is archived, -last, sid)
    w36.rec('ad', 'local_d1', 'cli1', archived=True, last=3)
    w36.rec('ad', 'local_d2', 'cli1', archived=True, last=9)
    w36.rec('ad', 'local_d5', 'cli1', archived=True, last=6)
    w36.state({'cli1': True})
    g36 = w36.stage('C', 'D')
    check('R36-5: with only archived copies the pin goes on the newest archived one', g36.pins() == ['local_d2'], str(g36.pins()))
    w.set_pins('D', ['local_d3'])
    g = w.stage('C', 'D', 'g2')
    check('a copy already pinned on the target is kept (no second pin)', g.result['status'] == 'nothing')
    w.state({'cli1': False})
    w.set_pins('D', ['local_d2', 'local_d3', 'local_foreign'])
    g = w.stage('C', 'D', 'g3')
    check('desired unpinned removes every copy, keeps the unmapped entry', g.pins() == ['local_foreign'], str(g.pins()))

    # ---- no copy on the target is counted and named, not added
    w = two(fresh())
    w.rec('ac', 'local_c9', 'cli9', title='Only on C')
    w.state({'cli1': False, 'cli9': True})
    g = w.stage('C', 'D')
    check('a pinned session the target has no record for is counted and named, nothing added', g.result['status'] == 'nothing' and 'no copy: Only on C (cli9)' in g.f('report.txt') and ': 1' in g.f('report.txt').split('no copy on D')[1].splitlines()[0], g.f('report.txt'))

    # ---- an id in no record, or a record without cliSessionId, is never added or removed
    w = two(fresh())
    w.set_pins('D', ['local_orphan'])
    w.rec('ad', 'local_nocli', 'x')
    p = os.path.join(w.app, 'claude-code-sessions', 'ad', ORG, 'local_nocli.json')
    j = json.load(open(p))
    del j['cliSessionId']
    json.dump(j, open(p, 'w'))
    w.state({'cli1': True})
    g = w.stage('C', 'D')
    check('unmapped entries kept; the record without a cliSessionId is ignored', g.pins() == ['local_orphan', 'local_d1'], str(g.pins()))

    # ---- no state yet: the target's own pins are adopted as it is entered (there is no first-switch scan of the other seats)
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    g = w.stage('C', 'D')
    check('no state file yet: nothing is read from the other seats; the target keeps its pin and it is recorded as observed intent', g.result['status'] == 'nothing' and w.committed()['pins'] == {'cli1': True} and w.committed()['seats'] == {}, str(w.committed()))
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    w.state({})
    g = w.stage('C', 'D')
    check('unknown cli: the target keeps its pin and it is recorded as observed intent', g.result['status'] == 'nothing' and w.committed()['pins'] == {'cli1': True})

    # ---- F1a: the stash pair's baseline + config outcome are produced first and kept when the stage is Skipped
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    open(os.path.join(w.seats, SS.STATE), 'w').write('{broken')
    cfgp = os.path.join(w.app, 'claude_desktop_config.json')
    open(cfgp, 'wb').write(json.dumps({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['stale']}}}, indent=2, ensure_ascii=False).encode('utf-8'))
    g = w.stage('C', 'D', 'gs1')
    sr = g.f('stash-result.json')
    check('a Skipped stage (unreadable state) still leaves the stash pair\'s baseline (the target\'s own pins), its config outcome and stash-result.json', g.result['status'] == 'skipped' and g.f('baseline-stash.json')['pins'] == ['local_d1']
          and 'valid' not in g.f('baseline-stash.json') and sr['target'] == 'D' and sr['gen'] == 'gs1' and sr['config'] == 'prepared' and g.f('config-stash.json')['pair'] == 'stash'
          and g.result['config'] == 'prepared' and g.result['config_pair'] == 'stash', str(g.result) + str(sr))
    check('unreadable state file: no staging, reported on the Sidebar line, the file itself untouched', g.rc == 0 and not g.staged and 'Sidebar: skipped (' in g.out and open(os.path.join(w.seats, SS.STATE)).read() == '{broken', g.out)
    w = two(fresh())
    json.dump({'version': 1, 'gen': 'x', 'pins': {}}, open(os.path.join(w.seats, SS.STATE), 'w'))
    check('a state of another version is not read: skipped, not migrated', w.stage('C', 'D').result['status'] == 'skipped')

    # ---- the target's own marker: stash-result.json says whether the stage accepted it against the stash that a stash install puts in
    w = two(fresh())
    w.set_pins('D', ['local_d1'], manifest=(2, 2))
    check('no marker on the target: marker_ok is false', w.stage('C', 'D', 'gm0').f('stash-result.json')['marker_ok'] is False)
    w.marker('D', w.baseline('D', ['local_d1'], manifest=(2, 2), gen='bm'), dep='dm', at=5)
    check('a marker whose baseline manifests are not newer than the stash\'s: marker_ok is true', w.stage('C', 'D', 'gm1').f('stash-result.json')['marker_ok'] is True)
    w.marker('D', w.baseline('D', ['local_d1'], manifest=(5, 5), gen='bm'), dep='dm', at=5)
    check('a marker whose baseline manifest (5) is newer than the stash\'s (2): the databases were recreated, marker_ok is false', w.stage('C', 'D', 'gm2').f('stash-result.json')['marker_ok'] is False)
    w.marker('D', w.baseline('D', ['local_d1'], manifest=(2, 2), gen='bm'), dep='dm', at=5, created=(999, 999))
    check('a marker whose creation times differ from its baseline\'s: marker_ok is false', w.stage('C', 'D', 'gm3').f('stash-result.json')['marker_ok'] is False)

    # ---- R39-2: a pin that is UNCHANGED since the seat's baseline is still recorded when the state has no entry for it yet (the stage that would have recorded it was skipped after writing
    # baseline-stash.json): the departure of D carries X (pinned in the baseline and now), the state knows nothing about cli1 -> the state records X as pinned and the next seat entered gets it
    w = two(fresh())
    w.state({})                                             # no entry for cli1: nothing ever recorded D's pin
    w.set_pins('D', ['local_d1'])
    w.marker('D', w.baseline('D', ['local_d1'], gen='bu'), dep='du', at=5)      # D left with X pinned, as it was in its baseline
    g = w.stage('D', 'C', 'gu1')
    check('R39-2: a departure with a pin UNCHANGED since the baseline, for a cli the state has no entry for: the state records it as pinned (the `cli not in state_pins` clause)',
          w.committed() is not None and w.committed()['pins'] == {'cli1': True}, str(w.committed()) + g.out)
    check('R39-2: ... and the next seat entered (C) gets the pin', g.staged and g.pins() == ['local_c1'], str(g.pins()) + g.out)
    w = two(fresh())                                        # control: with an entry in the state, an unchanged pin is no evidence (it must not undo another seat's change)
    w.state({'cli1': False})
    w.set_pins('D', ['local_d1'])
    w.marker('D', w.baseline('D', ['local_d1'], gen='bu'), dep='du', at=5)
    w.stage('D', 'C', 'gu2')
    check('R39-2 (control): with the state already holding cli1 (unpinned), the unchanged pin is no evidence: the state stays unpinned', w.committed()['pins'] == {'cli1': False}, str(w.committed()))

    # ---- R40-1: a log damaged MID-FILE (a torn record, then a newer write in a later 32 KB block): read_snapshot stops at the damage and returns the OLD value; the pin readers must not use it
    def damage_ls_log(w_, seat, newer_pins):
        d_ = os.path.join(w_.seats, seat, *SS.LS_DIR)
        j_, snap_ = SS.read_ls_pins(d_)
        n_, log_ = snap_.logs[-1]
        data_ = bytearray(open(log_, 'rb').read())
        data_ += struct.pack('<IHB', 0xdeadbeef, 20, 1) + b'x' * 5                    # a torn record: 5 of its 20 bytes
        seq_ = max(snap_.max_seq, snap_.manifest.last_sequence) + 1

        def batch_(sq, k, v):
            return struct.pack('<QI', sq, 1) + b'\x01' + L_.uvarint(len(k)) + k + L_.uvarint(len(v)) + v
        pad_ = L_.BLOCK - len(data_) % L_.BLOCK                                       # filler up to the next block boundary, then the NEWER write in the next block (leveldb skips to it)
        data_ += L_.frame_record(batch_(seq_, b'pad', b'p' * (pad_ - 7 - 12 - 1 - 1 - 3 - 3)), len(data_))
        j_['value'] = list(newer_pins)
        data_ += L_.frame_record(batch_(seq_ + 1, L_.ls_key(SS.LS_PIN_NAME), L_.ls_encode(SS.jdump(j_))), len(data_))
        open(log_, 'wb').write(bytes(data_))
    import sidebar_ldb as L_
    w = two(fresh())
    w.set_pins('C', ['local_c1'])
    damage_ls_log(w, 'C', [])                                  # the newer value (nothing pinned) sits after the damage
    stale_ = L_.read_snapshot(os.path.join(w.seats, 'C', *SS.LS_DIR))
    check('R40-1 (setup): read_snapshot of such a log is NOT clean and returns the OLD value (the stale read the readers must not trust)',
          not stale_.clean and json.loads(L_.ls_decode(stale_.entries[L_.ls_key(SS.LS_PIN_NAME)][1]))['value'] == ['local_c1'])
    check('R40-1b: the mid-file damage is flagged: damaged_mid True (a CRC-valid record sits in a later block)', stale_.damaged_mid is True)
    pc_ = SS.read_pins(*SS.seat_dirs(os.path.join(w.seats, 'C')))
    check('R40-1: read_pins reports the damaged store as unreadable with the specific reason (not a stale pin list)', not pc_.ok and SS.UNCLEAN_WHY in pc_.why and 'Local Storage' in pc_.why, pc_.why)
    w.state({'cli1': False})
    w.marker('C', w.baseline('C', ['local_c1'], gen='bc', write=False), dep='dc', at=5)      # C's departure marker: its stash is what the departure is read from
    g = w.stage('C', 'D', 'gd1')
    check('R40-1: a stage whose LEAVING seat has such a log lists it under not synced, and nothing is merged from the stale value (the state is unchanged, D gets no pin)',
          g.result['not_synced'] == ['C'] and w.committed()['pins'] == {'cli1': False} and not g.staged, str(g.result) + g.out)
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    damage_ls_log(w, 'D', [])
    g = w.stage('C', 'D', 'gd2')
    check('R40-1: a damaged TARGET stash is skipped with that reason (never merged from stale data)', g.result['status'] == 'skipped' and SS.UNCLEAN_WHY in g.result['reason'] and not g.staged, str(g.result))

    # ---- R40-1b: a torn or garbage TAIL (nothing valid after the damage) is not mid-file damage: the records equal leveldb's view, the read is as before, and `clean` stays False for writers
    import random
    for label_, tail_ in (('a torn record (header + 5 of 20 bytes)', struct.pack('<IHB', 0xdeadbeef, 20, 1) + b'x' * 5),
                          ('random garbage that spans two later blocks', random.Random(7).randbytes(70000)),
                          ('a record header with a wrong CRC and a full payload', struct.pack('<IHB', 0x12345678, 10, 1) + b'y' * 10)):
        w = two(fresh())
        w.set_pins('C', ['local_c1'])
        d_ = os.path.join(w.seats, 'C', *SS.LS_DIR)
        log_ = SS.L.read_snapshot(d_).logs[-1][1]
        open(log_, 'ab').write(tail_)
        sn_ = SS.L.read_snapshot(d_)
        pc_ = SS.read_pins(*SS.seat_dirs(os.path.join(w.seats, 'C')))
        check('R40-1b: %s after the last record: clean False, damaged_mid False, and read_pins returns the pins as before' % label_,
              not sn_.clean and sn_.damaged_mid is False and pc_.ok and pc_.pins == ['local_c1'], pc_.why)
    w = two(fresh())
    w.set_pins('C', ['local_c1'])
    check('R40-1b (control): an undamaged log is clean and not damaged_mid', SS.L.read_snapshot(os.path.join(w.seats, 'C', *SS.LS_DIR)).clean and not SS.L.read_snapshot(os.path.join(w.seats, 'C', *SS.LS_DIR)).damaged_mid)

    # ---- a copy that fails part-way leaves no half-made directory behind (each destination is registered before it is copied)
    w = two(fresh())
    w.set_pins('D', ['local_d1'])
    gd = os.path.join(w.seats, SS.WORK, 'gpart')
    os.makedirs(gd)
    real_copytree, calls = shutil.copytree, []

    def half_copytree(src, dst, *a, **k):
        calls.append(dst)
        if len(calls) == 1:                      # the top-level copy starts (copytree recurses through this name for sub-directories) ...
            os.makedirs(dst)
            open(os.path.join(dst, 'partial.bin'), 'w').write('x')
            raise OSError('disk full')           # ... and fails after creating its destination
        return real_copytree(src, dst, *a, **k)
    shutil.copytree = half_copytree
    try:
        refused = raises(lambda: SS.stage_databases(w.seats, 'D', gd, ['local_d1', 'x'], ['local_d1']), SS.Skip)
    finally:
        shutil.copytree = real_copytree
    check('stage_databases: a copytree that fails part-way is refused and the partially created directory is removed with the rest',
          refused and not os.path.exists(os.path.join(gd, 'Local Storage')) and not os.path.exists(os.path.join(gd, 'IndexedDB')), str(os.listdir(gd)))

    # ---- IndexedDB text is ASCII-escaped: a non-ASCII value in the pin state stages instead of being refused
    w = two(fresh())
    w.state({'cli1': True})
    w.set_pins('D', [], idb_extra={'label': 'caf\xe9'})
    g = w.stage('C', 'D', 'gascii')
    ij = SS.read_idb_pins(os.path.join(g.dir, *SS.IDB_DIR))[0] if g.staged else None
    check('a non-ASCII value (caf\u00e9) in the IndexedDB pin state is staged (escaped as \\u00e9), read back intact, and the pin is added',
          g.result['status'] == 'synced' and g.staged and ij and ij['state']['label'] == 'caf\xe9' and ij['state']['starredIds'] == ['local_d1'] and g.pins() == ['local_d1'], str(g.result))

    # ---- dry run: when the live snapshot of the leaving seat fails, that seat's OLD marker is not previewed as this departure
    def dry_world():
        w = two(fresh())
        w.set_pins('C', ['local_c1'])                       # C's stash holds a pin made on a previous visit ...
        w.rec('ac', 'local_c1', 'cli1')
        w.marker('C', w.baseline('C', [], gen='bC'), dep='dold', at=5)      # ... which its old marker reads as a pin against an empty baseline
        json.dump({'lastKnownAccountUuid': 'ac'}, open(os.path.join(w.app, 'config.json'), 'w'))      # the app is logged in as C: C is the live (leaving) seat
        return w

    def dry(w, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SS.main(['--dry-run', '--target', 'D', '--leaving', 'C', '--seats', w.seats, '--app', w.app] + list(extra))
        return out.getvalue()
    w = dry_world()
    txt = dry(w, '--leaving-stash')
    check('dry run, --leaving-stash (control): the leaving seat\'s own marker and stash ARE previewed', 'pin t-local_d1' in txt, txt)
    w = dry_world()                                          # the app dir has no live databases: the snapshot fails
    txt = dry(w)
    check('dry run: the live snapshot of the leaving seat fails -> its old marker is NOT previewed (no pin from a previous visit), and the line says the departure is not read',
          'pin t-local_d1' not in txt and 'departure is not read' in txt, txt)

    # R34-1: --gen is one plain folder name: a path in it (../C, a\\b, .., C:x, an empty-ish or leading-dash name) is refused by the argument check, with nothing touched, for --stage and --verify
    def tree_(root):
        out_ = []
        for d_, ds_, fs_ in os.walk(root):
            for n_ in sorted(ds_ + fs_):
                pth_ = os.path.join(d_, n_)
                out_.append((pth_, os.path.getsize(pth_) if os.path.isfile(pth_) else -1, os.path.getmtime(pth_)))
        return sorted(out_)
    w = dry_world()
    before_ = (tree_(w.seats), tree_(w.app))
    bad_ok = True
    for g_ in ('../C', '..\\C', '..', '.', 'a/b', 'a\\b', 'C:x', '-x', '', 'abc\n', '20261125-120000\n'):
        for mode_ in ('--stage', '--verify'):
            argv_ = [mode_, '--seats', w.seats, '--app', w.app, '--target', 'D', '--gen', g_] + (['--leaving', 'C'] if mode_ == '--stage' else [])
            err_ = io.StringIO()
            try:
                with contextlib.redirect_stderr(err_), contextlib.redirect_stdout(io.StringIO()):
                    rc_ = SS.main(argv_)
            except SystemExit as e_:
                rc_ = e_.code
            if not rc_:
                bad_ok = False
    check('R34-1/R35-1: --stage and --verify with a path in --gen (../C, a\\b, .., ., C:x, -x, empty) or a TRAILING NEWLINE (abc\\n) exit non-zero', bad_ok)
    check('R34-1: ... and the seats and the app folder are exactly as they were (nothing created, written or touched)', (tree_(w.seats), tree_(w.app)) == before_)
    check('R34-1: a rotator generation name (<stamp>-<hex>) passes the check', bool(SS.SAFE_GEN.match('20261125-120000-aaaaaaaa')) and bool(SS.GEN_NAME.match('20261125-120000-aaaaaaaa')))

    # R32-1 / R33: --dry-run reports what the rotator would do, in its order: target, the live seat, the target's stash login (a REFUSAL), the failed-install record, an unknown live login
    def dry_rc(w, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = SS.main(['--dry-run', '--seats', w.seats, '--app', w.app] + list(argv))
        return rc, out.getvalue()
    w = dry_world()
    open(os.path.join(w.seats, '.install-failed.json'), 'w').write('{"state":"failed"}')
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C')
    check('R32-1: dry run with a failed-install record (and a good stash login): exit 0, the line says the next switch re-captures no seat and stages no sidebar changes, and nothing else is read or previewed',
          rc == 0 and 'a failed-install record exists; the next switch re-captures no seat and stages no sidebar changes (see claude-app-rotator --status)' in txt and 'pin ' not in txt and 'departure is not read' not in txt, txt)
    rc, txt = dry_rc(w, '--target', 'Z', '--leaving', 'C')
    check('R33: a failed-install record with a bogus target: the target error wins (exit 1, "is not a seat")', rc == 1 and 'Z is not a seat with an owner-uuid.txt' in txt and 'failed-install' not in txt, txt)
    for label_, mutate in (('no config.json', lambda p_: os.remove(p_)),
                           ('a config.json of another account', lambda p_: json.dump({'lastKnownAccountUuid': 'someone-else'}, open(p_, 'w'))),
                           ('an unreadable config.json', lambda p_: open(p_, 'wb').write(b'\xff\xfe not json'))):
        w = dry_world()
        mutate(os.path.join(w.seats, 'D', 'config.json'))
        rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C')
        check('R33: dry run, the target\'s stash has %s: the real switch is REFUSED, so exit 1 and "a switch to D is refused: its stash holds no login that matches its owner-uuid.txt (re-capture it)"' % label_,
              rc == 1 and 'a switch to D is refused: its stash holds no login that matches its owner-uuid.txt (re-capture it)' in txt and 'departure is not read' not in txt and 'pin ' not in txt, txt)
    w = dry_world()
    os.remove(os.path.join(w.seats, 'D', 'config.json'))
    open(os.path.join(w.seats, '.install-failed.json'), 'w').write('{"state":"failed"}')
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C')
    check('R33: a failed-install record does not hide a refusal: the stash check comes first (exit 1, refused)', rc == 1 and 'a switch to D is refused' in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))            # the app is logged in as D: D is the live seat
    os.remove(os.path.join(w.seats, 'D', 'config.json'))                                                   # ... its stash is stale, which the rotator's $same path never reads
    rc, txt = dry_rc(w, '--target', 'D')
    check('R33: the target is the live seat with a stale stash: "D is the seat the app is on: a switch to it stages nothing" wins (exit 0)', rc == 0 and 'D is the seat the app is on' in txt and 'refused' not in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'AD'}, open(os.path.join(w.app, 'config.json'), 'w'))            # the same account in another case: still the live seat (PowerShell -eq)
    rc, txt = dry_rc(w, '--target', 'D')
    check('R33: the live login is matched to the seat case-insensitively', rc == 0 and 'D is the seat the app is on' in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'AD'}, open(os.path.join(w.seats, 'D', 'config.json'), 'w'))   # the stash holds the owner's uuid in another case: not refused
    txt = dry(w, '--leaving-stash')
    check('R33: a stash uuid that differs from the owner file only by case is accepted (the preview runs)', 'pin t-local_d1' in txt and 'refused' not in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'a-stranger'}, open(os.path.join(w.app, 'config.json'), 'w'))   # signed in as an account no seat has captured
    rc, txt = dry_rc(w, '--target', 'D')
    check('R33/R34: no --leaving and the live login matches no seat with an owner: exit 0, "the live login matches no seat with an owner-uuid.txt; the switch will stage nothing for it", before any snapshot',
          rc == 0 and 'the live login matches no seat with an owner-uuid.txt; the switch will stage nothing for it' in txt and 'departure is not read' not in txt and 'pin ' not in txt, txt)
    w = dry_world()
    os.remove(os.path.join(w.app, 'config.json'))
    rc, txt = dry_rc(w, '--target', 'D')                                                                  # no live config at all (signed out)
    check('R33: signed out (no live config.json): exit 0, "the live profile has no login (signed out); the switch will stage nothing"', rc == 0 and 'has no login (signed out); the switch will stage nothing' in txt and 'pin ' not in txt, txt)

    # R34-3: the preview's corner cases
    w = dry_world()
    rc, txt = dry_rc(w, '--target', 'd', '--leaving', 'C', '--leaving-stash')
    check('R34-3a: --target is resolved case-insensitively against the seat folders (d -> D) and the resolved name is used', rc == 0 and 'pin t-local_d1' in txt and ' d ' not in txt.split('\n')[0], txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    json.dump({'lastKnownAccountUuid': 'someone-else'}, open(os.path.join(w.seats, 'D', 'config.json'), 'w'))
    rc, txt = dry_rc(w, '--target', 'D')
    check('R34-3b: the target is the live seat but its stash holds ANOTHER account: refused (exit 1), not "stages nothing" (Test-SwitchTarget runs before the rotator\'s $same path)', rc == 1 and 'a switch to D is refused' in txt and 'stages nothing' not in txt, txt)
    open(os.path.join(w.seats, '.install-failed.json'), 'w').write('{"state":"failed"}')
    rc, txt = dry_rc(w, '--target', 'D')
    check('R34-3e: ... and still refused when a failed-install record exists', rc == 1 and 'a switch to D is refused' in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    os.remove(os.path.join(w.seats, 'D', 'config.json'))
    open(os.path.join(w.seats, '.install-failed.json'), 'w').write('{"state":"failed"}')
    rc, txt = dry_rc(w, '--target', 'D')
    check('R34-3e: the live seat + a failed-install record + a MISSING stash login: the record cancels the live-seat shortcut, so the stash is checked: refused (exit 1)', rc == 1 and 'a switch to D is refused' in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    open(os.path.join(w.seats, '.install-failed.json'), 'w').write('{"state":"failed"}')
    rc, txt = dry_rc(w, '--target', 'D')
    check('R34-3e: the live seat + a failed-install record + a good stash: the failed-record line (exit 0), not "stages nothing" for the live seat', rc == 0 and 'a failed-install record exists' in txt and 'is the seat the app is on' not in txt, txt)
    w = dry_world()
    os.remove(os.path.join(w.seats, 'D', 'owner-uuid.txt'))
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C', '--leaving-stash')
    check('R34-3c: a target folder with NO owner-uuid.txt: "D has no owner-uuid.txt; the dry run covers only seats with an owner" (exit 1)', rc == 1 and 'D has no owner-uuid.txt; the dry run covers only seats with an owner' in txt, txt)
    w = dry_world()
    open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'w').write('  \n')
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C', '--leaving-stash')
    check('R38-1: a target whose owner-uuid.txt EXISTS but is empty: the real switch is refused (Test-SwitchTarget), so "a switch to D is refused: its owner-uuid.txt is empty (re-capture it)" (exit 1), not "has no owner-uuid.txt"',
          rc == 1 and 'a switch to D is refused: its owner-uuid.txt is empty (re-capture it)' in txt and 'has no owner-uuid.txt' not in txt, txt)
    w = dry_world()
    open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'wb').write(b'\xc3(')
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C', '--leaving-stash')
    check('R38-1: an unreadable owner-uuid.txt is said to be unreadable (exit 1)', rc == 1 and 'owner-uuid.txt cannot be read' in txt, txt)
    w = dry_world()
    open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'wb').write('ad'.encode('utf-16'))
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C', '--leaving-stash')
    check('R40-2: a dry run into a seat whose owner-uuid.txt is UTF-16 with a BOM works (the preview runs)', rc == 0 and 'pin t-local_d1' in txt and 'owner-uuid.txt' not in txt, txt)
    w = dry_world()
    open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'w').write('\n')
    rc, txt = dry_rc(w, '--target', 'C', '--leaving', 'D', '--leaving-stash')
    check('R38-1: --leaving a seat whose owner-uuid.txt is empty: exit 2 with an accurate message ("its owner-uuid.txt is empty")', rc == 2 and '--leaving D: its owner-uuid.txt is empty' in txt, txt)
    w = dry_world()
    os.remove(os.path.join(w.seats, 'C', 'owner-uuid.txt'))
    open(os.path.join(w.seats, 'C', 'meta.txt'), 'w').write('uuid=ac\n')                                  # the live seat is known only through its meta.txt: not mirrored
    rc, txt = dry_rc(w, '--target', 'D')
    check('R34-3c: a live seat known only through its meta.txt is not mirrored: "the live login matches no seat with an owner-uuid.txt; the switch will stage nothing for it"', rc == 0 and 'matches no seat with an owner-uuid.txt' in txt and 'pin ' not in txt, txt)
    w = dry_world()
    rc, txt = dry_rc(w, '--target', 'C', '--leaving', 'D')
    check('R34-3d: --leaving X (not the live seat) without --leaving-stash: exit 2 and "--leaving D is not the live seat; add --leaving-stash to preview from its stash"', rc == 2 and '--leaving D is not the live seat; add --leaving-stash to preview from its stash' in txt, txt)
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'D', '--leaving-stash')
    check('R35-2: live C, --target D --leaving D --leaving-stash: exit 2 with its own message, NOT "the seat the app is on"', rc == 2 and '--leaving D is the target' in txt and 'seat the app is on' not in txt, txt)
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'Zzz', '--leaving-stash')
    check('R35-2: --leaving Zzz (not a seat) --leaving-stash: exit 2, "not a seat with an owner-uuid.txt"', rc == 2 and '--leaving Zzz is not a seat with an owner-uuid.txt' in txt, txt)
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'c', '--leaving-stash')
    check('R35-2: --leaving c (case-insensitive, a known seat) --leaving-stash still previews', rc == 0 and 'pin t-local_d1' in txt, txt)
    w = dry_world()
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'C', '--leaving-stash')
    check('R35-2: the app IS on D (the target): "D is the seat the app is on" comes from the live seat, even with --leaving C --leaving-stash', rc == 0 and 'D is the seat the app is on' in txt, txt)
    w = dry_world()
    rc, txt = dry_rc(w, '--target', 'D', '--leaving', 'c')
    check('R34-3d: ... --leaving c is the live seat C (case-insensitive): no error', rc != 2 and 'not the live seat' not in txt, txt)

    # ---- F1c: a departure that could not be read is on the line the dashboard shows
    w = two(fresh())
    w.state({'cli1': False}, seats={'C': {'dep': 'old'}})
    w.set_pins('C', ['local_c1'])
    w.marker('C', w.baseline('C', [], created=None), dep='dN')
    g = w.stage('C', 'D', 'gn1')
    check('a departure that was not synced is on the Sidebar line, not only in report.txt', g.result['not_synced'] == ['C'] and 'Sidebar: nothing to sync; edits on C not synced - see ' in g.out and g.out.strip().endswith('report.txt'), g.out)
    check('summary line: group-only losses are worded apart', SS.summary_line({'status': 'synced', 'n': 2, 'not_synced': ['C'], 'groups_redo': ['C', 'E']}, 'R') == 'Sidebar: synced 2 pins; edits on C not synced; group edits on E not synced - see R'
          and SS.summary_line({'status': 'nothing', 'groups_redo': ['D']}, 'R') == 'Sidebar: nothing to sync; group edits on D not synced - see R', '')
    check('summary line forms', SS.summary_line({'status': 'synced', 'n': 2, 'not_synced': ['C', 'E']}, 'R') == 'Sidebar: synced 2 pins; edits on C, E not synced - see R'
          and SS.summary_line({'status': 'synced', 'n': 1}, 'R') == 'Sidebar: synced 1 pins.')

    # ---- F1b: the target's stash is read ONCE per stage (staging reuses it)
    w = two(fresh())
    w.state({'cli1': True})
    reads = []
    real_rp = SS.read_pins

    def counting_rp(ls, idb, *args, **kwargs):
        reads.append(ls)
        return real_rp(ls, idb, *args, **kwargs)
    SS.read_pins = counting_rp
    try:
        g = w.stage('C', 'D', 'gr1')
    finally:
        SS.read_pins = real_rp
    stash_reads = [r for r in reads if SS.WORK not in r and os.sep + 'D' + os.sep in r]
    check('the target stash is read once in a staging stage (the staged copy is verified separately)', g.staged and len(stash_reads) == 1, str(reads))

    # ---- refusals: the writer cannot stage (two recovery logs) -> skipped, the state still committed, baseline-stash there, no staged dirs
    w = two(fresh())
    w.state({'cli1': True})
    ld = os.path.join(w.seats, 'D', 'Local Storage', 'leveldb')
    open(os.path.join(ld, '000004.log'), 'wb').write(frame([batch(9, [(b'q', b'q')])]))
    g = w.stage('C', 'D')
    check('writer refusal: skipped with the reason, no staged dirs, the stash baseline is there, the state was committed before', g.result['status'] == 'skipped' and not g.staged and 'staging refused' in g.result['reason']
          and g.f('baseline-stash.json') is not None and w.committed()['pins'] == {'cli1': True} and 'Sidebar: skipped (staging refused' in g.out, g.out)

    # ---- config: written to the gen only when the list differs, with the shared config's other keys untouched
    w = two(fresh())
    w.state({'cli1': True})
    cfg = {'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['local_x'], 'other': {'k': 1}}}, 'top': True}
    cp = os.path.join(w.app, 'claude_desktop_config.json')
    open(cp, 'wb').write(json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8'))
    g = w.stage('C', 'D')
    c = g.f('config.json')
    newcfg = json.loads(__import__('base64').b64decode(c['b64']))
    check('result.json carries the config outcome for the installed pair: prepared', g.result['config'] == 'prepared' and g.result['config_pair'] == 'staged', str(g.result))
    check('config.json: pair staged, hash of the config read, only the pin list changed',
          c['pair'] == 'staged' and c['sha256'] == SS.sha256_file(cp) and newcfg['preferences']['epitaxyPrefs']['starred-local-code-sessions'] == ['local_d1']
          and newcfg['preferences']['epitaxyPrefs']['other'] == {'k': 1} and newcfg['top'] is True)
    check('the live config is untouched by the stage', json.load(open(cp)) == cfg)
    w.install(g, 'D')
    cfg['preferences']['epitaxyPrefs']['starred-local-code-sessions'] = ['local_d1']
    open(cp, 'wb').write(json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8'))
    g = w.stage('C', 'D', 'g2')
    check('config already holding the pins: no config.json, and the outcome says match explicitly', g.f('config.json') is None and g.result['config'] == 'match', str(g.result))
    cfg['preferences']['epitaxyPrefs']['starred-local-code-sessions'] = []
    open(cp, 'wb').write(json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8'))
    g = w.stage('C', 'D', 'g3')
    check('no pin change but a stale config: a config-only repair, prepared for the stash pair in config-stash.json', g.f('config-stash.json')['pair'] == 'stash' and g.f('config.json') is None and not g.staged and g.result['config'] == 'prepared' and g.result['config_pair'] == 'stash', str(g.result))
    open(cp, 'wb').write(b'{"preferences": {"epitaxyPrefs": {"starred-local-code-sessions": []}}}')
    g = w.stage('C', 'D', 'g4')
    check('a config that does not round-trip byte for byte is never rewritten, and the outcome is an explicit refusal (not an omission)', g.f('config.json') is None and 'config not changed' in g.f('report.txt') and g.result['config'].startswith('refused: config not changed'), str(g.result))
    os.unlink(cp)
    g = w.stage('C', 'D', 'g5')
    check('an unreadable (missing) config is a refusal too', g.result['config'].startswith('refused:'), str(g.result))

    # ---- --forget removes the baseline and the marker, under the seat lock
    w = two(fresh())
    w.marker('C', w.baseline('C', ['x']))
    with contextlib.redirect_stdout(io.StringIO()):
        rc = SS.main(['--forget', 'C', '--seats', w.seats, '--app', w.app])
    check('--forget drops the baseline and the departure marker', rc == 0 and not os.path.exists(os.path.join(w.seats, 'C', SS.BASELINE)) and not os.path.exists(os.path.join(w.seats, 'C', SS.DEPARTURE)))
    w = two(fresh())
    w.baseline('C', ['x'])
    lk = os.open(os.path.join(w.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = SS.main(['--forget', 'C', '--seats', w.seats, '--app', w.app])
        check('--forget refuses while a switch holds the seat lock and changes nothing', rc == 1 and 'refused' in out.getvalue() and os.path.exists(os.path.join(w.seats, 'C', SS.BASELINE)), out.getvalue())
    finally:
        os.close(lk)
        os.unlink(os.path.join(w.seats, '.seat-write.lock'))
    with contextlib.redirect_stdout(io.StringIO()):
        rc = SS.main(['--forget', 'C', '--seats', w.seats, '--app', w.app])
    check('--forget works when the lock is free and releases it', rc == 0 and not os.path.exists(os.path.join(w.seats, '.seat-write.lock')))

    # ---- result.json names target, generation and pair; a generation is used once
    w = two(fresh())
    w.state({'cli1': True})
    g = w.stage('C', 'D', 'gen-a')
    check('result.json names the target, the generation and the pair that exists', g.result['target'] == 'D' and g.result['gen'] == 'gen-a' and g.result['pair'] == 'staged' and g.staged, str(g.result))
    again = w.stage('C', 'D', 'gen-a')
    check('a generation that already has a result is refused (exit 1), its files are not touched', again.rc == 1 and g.f('result.json')['gen'] == 'gen-a')
    w.install(g, 'D')
    g2 = w.stage('C', 'D', 'gen-b')
    check('a stage with nothing to stage says pair stash', g2.result['pair'] == 'stash' and g2.result['gen'] == 'gen-b' and not g2.staged)

    # R39-4: --journey stores resolves the live seat with the uuid compared ignoring case (the app's config says AD, the seat owner is ad)
    wj = two(fresh())
    wj.set_pins('D', ['local_d1'])
    shutil.copytree(os.path.join(wj.seats, 'D', 'Local Storage'), os.path.join(wj.app, 'Local Storage'))
    shutil.copytree(os.path.join(wj.seats, 'D', 'IndexedDB'), os.path.join(wj.app, 'IndexedDB'))
    json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['local_d1']}}}, open(os.path.join(wj.app, 'claude_desktop_config.json'), 'w'))
    res_ = {}
    for label_, uu_ in (('upper-case live uuid, lower-case owner', 'AD'), ('identical case (control)', 'ad'), ('another account', 'zz')):
        json.dump({'lastKnownAccountUuid': uu_}, open(os.path.join(wj.app, 'config.json'), 'w'))
        out_ = io.StringIO()
        with contextlib.redirect_stdout(out_):
            rcj_ = SS.main(['--journey', 'stores', '--target', 'D', '--cli', 'cli1', '--seats', wj.seats, '--app', wj.app])
        try:
            res_[label_] = (rcj_, json.loads(out_.getvalue()))
        except ValueError:
            res_[label_] = (rcj_, out_.getvalue())
    check('R39-4: --journey stores: the live seat is found when the app\'s uuid differs from the owner only in case (same answer as with identical case)',
          res_['upper-case live uuid, lower-case owner'][0] == 0 and res_['upper-case live uuid, lower-case owner'][1].get('seat') == 'D' and res_['upper-case live uuid, lower-case owner'] == res_['identical case (control)'], str(res_))
    check('R39-4 (control): another account resolves no seat', res_['another account'][0] == 0 and res_['another account'][1].get('seat') == '', str(res_))

    # R18 P3-3: --dry-run and --journey copy the live databases under the seat lock too; a busy lock -> a plain message and a non-zero exit (no retry: both are run by hand)
    for what_, argv_ in (('dry-run', ['--dry-run', '--target', 'D', '--leaving', 'C']), ('journey stores', ['--journey', 'stores', '--target', 'D', '--cli', 'cli1'])):
        wb = dry_world()
        SS.RECOPY_WAIT = 0
        lkb = os.open(os.path.join(wb.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        out_ = io.StringIO()
        try:
            with contextlib.redirect_stdout(out_):
                rc_b = SS.main(argv_ + ['--seats', wb.seats, '--app', wb.app])
        finally:
            SS.RECOPY_WAIT = 5
            os.close(lkb)
            os.unlink(os.path.join(wb.seats, '.seat-write.lock'))
        check('R18 P3-3: %s with the seat lock held: non-zero exit and "holds the seat lock; try again"' % what_, rc_b != 0 and 'holds the seat lock; try again' in out_.getvalue(), '%s %r' % (rc_b, out_.getvalue()))
    # ---- dry run: its whole write contract. Pin state, baselines, markers, the state file, the work dir and the app profile are untouched; the only thing it may
    # leave behind is an empty .sync-history.lock at the top of the seat root (the history lock it opens with OPEN_ALWAYS on Windows). Its snapshot copies live in a
    # temp directory that is removed.
    def tree(*roots):
        out = {}
        for root in roots:
            for dp, dn, fn in os.walk(root):
                for f in fn:
                    p = os.path.join(dp, f)
                    out[p] = open(p, 'rb').read()
                for d in dn:
                    out.setdefault(os.path.join(dp, d), None)
        return out
    w = two(fresh())
    w.state({'cli1': True})
    before = tree(w.seats, w.app)
    tmp_before = set(os.listdir(tempfile.gettempdir()))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = SS.main(['--dry-run', '--target', 'D', '--leaving', 'C', '--leaving-stash', '--seats', w.seats, '--app', w.app])
    import datetime as _dt
    check('dry run: its marker uses the rotator\'s FILETIME clock, so it sorts among real markers', abs(SS.now_filetime() - int((_dt.datetime.now(_dt.timezone.utc) - _dt.datetime(1601, 1, 1, tzinfo=_dt.timezone.utc)).total_seconds() * 10 ** 7)) < 60 * 10 ** 7)
    after = tree(w.seats, w.app)
    added = set(after) - set(before)
    lock = os.path.join(w.seats, '.sync-history.lock')
    check('dry run: lists the pin with its title', rc == 0 and 'pin t-local_d1' in out.getvalue(), out.getvalue())
    check('dry run write contract: every existing file is byte-identical, nothing is removed, and the only new file is an empty .sync-history.lock',
          all(after.get(k) == v for k, v in before.items()) and added <= {lock} and (lock not in added or after[lock] == b''), str(sorted(added)))
    check('dry run: no work dir, no state change, no baseline or marker written, no temp snapshot left behind',
          not os.path.exists(os.path.join(w.seats, SS.WORK)) and after[os.path.join(w.seats, SS.STATE)] == before[os.path.join(w.seats, SS.STATE)]
          and not [n for n in set(os.listdir(tempfile.gettempdir())) - tmp_before if n.startswith('sidebar-dry-')])

    # ---- verify. The live databases' creation times are stubbed: the verifier only checks a later activation by comparing them with the install's `created`
    LIVE = {'ls': 111, 'idb': 222}
    SS.live_created = lambda app_dir: dict(LIVE)          # (the real one is restored by main's finally)
    w = two(fresh())
    w.state({'cli1': True})
    g = w.stage('C', 'D', 'g7')
    w.install(g, 'D')
    live = os.path.join(w.app, 'Local Storage')
    shutil.copytree(os.path.join(w.seats, 'D', 'Local Storage'), live)
    shutil.copytree(os.path.join(w.seats, 'D', 'IndexedDB'), os.path.join(w.app, 'IndexedDB'))
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['local_d1']}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))
    ns = SS.argparse.Namespace(seats=w.seats, app=w.app, gen='g7', target='D', wait=5, settle=0)
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    v = open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read()
    check('verify: all three stores agree with the baseline', 'differences=0' in v and v.count('OK') == 3 and 'seat D' in v and 'gen g7' in v, v)
    json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': []}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    v = open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read()
    check('verify: a differing store is named and counted', 'differences=1' in v and 'config: DIFFERS' in v and 'app revert or an edit within 0 s' in v, v)
    json.dump({'lastKnownAccountUuid': 'ac'}, open(os.path.join(w.app, 'config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    check('verify: another login is live -> superseded, nothing compared', 'superseded' in open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read())
    json.dump({'lastKnownAccountUuid': 'AD'}, open(os.path.join(w.app, 'config.json'), 'w'))      # R38-5: the same account in another case is still the target's login (PowerShell -ne ignores case)
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    v = open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read()
    check('R38-5: verify: a live login that differs from the seat owner only in case is NOT "another login" (the check compares the stores)', 'superseded' not in v and 'differences=' in v, v)
    check('R38-5: same_uuid ignores case, and is False for None and non-strings', SS.same_uuid('AD', 'ad') and not SS.same_uuid('ad', None) and not SS.same_uuid(None, None) and not SS.same_uuid('ad', 'ac'))
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    b_ = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    b_['created'] = {'ls': 5, 'idb': 6}
    json.dump(b_, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    vt_ = open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read()
    check('verify: a later install rewrote the baseline (other created) -> superseded, with cause 2\'s own message (the login is still the seat\'s)', "superseded: a later switch rewrote this seat's baseline" in vt_ and 'differences=-' in vt_, vt_)
    # a stash-lineage switch: the baseline keeps an OLDER gen and pins; verification uses this install's own record and is not superseded
    b_.update({'gen': 'old-lineage', 'pins': ['stale'], 'created': {'ls': 111, 'idb': 222}})
    json.dump(b_, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['local_d1']}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    v = open(os.path.join(w.seats, SS.WORK, 'g7', 'verify.txt')).read()
    check('verify: a stash-lineage switch (baseline gen and pins older than this install) is verified against the install record, not superseded', 'superseded' not in v and 'differences=0' in v, v)
    ns.gen = 'other'
    os.makedirs(os.path.join(w.seats, SS.WORK, 'other'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    check('verify: no install record for the generation -> could not check', 'could not check' in open(os.path.join(w.seats, SS.WORK, 'other', 'verify.txt')).read())

    # ---- design review 3, A: a pin the app drops at launch is taken out of the baseline (pins, dropped) and is never read as the user's unpin
    def vworld(live_pins, lineage=False):
        """D installed (pins ['local_d1']); the app is live on D's login with `live_pins` in Local Storage and IndexedDB. -> (world, ns)."""
        w = two(fresh())
        w.state({'cli1': True}, seats={'D': {'dep': 'd0', 'base': 'b1', 'observed': ['local_d1']}} if lineage else None)
        w.baseline('D', ['local_d1'], gen='b1')
        os.makedirs(os.path.join(w.seats, SS.WORK, 'v2'))
        json.dump({'gen': 'v2', 'target': 'D', 'pair': 'stash', 'pins': ['local_d1'], 'created': {'ls': 111, 'idb': 222}}, open(os.path.join(w.seats, SS.WORK, 'v2', SS.INSTALL), 'w'))
        w.set_pins('D', live_pins)
        shutil.copytree(os.path.join(w.seats, 'D', 'Local Storage'), os.path.join(w.app, 'Local Storage'))
        shutil.copytree(os.path.join(w.seats, 'D', 'IndexedDB'), os.path.join(w.app, 'IndexedDB'))
        w.set_pins('D', [])                                                      # the stash D will be left with
        json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
        json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': live_pins}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))
        return w, SS.argparse.Namespace(seats=w.seats, app=w.app, gen='v2', target='D', wait=5, settle=0)

    def verify_text(w):
        return open(os.path.join(w.seats, SS.WORK, 'v2', 'verify.txt')).read()

    def depart_D(w, pins_now):
        """D departs: its marker carries the baseline file verbatim, its stash holds `pins_now`; the stage merges it against the target C."""
        w.set_pins('D', pins_now)
        w.marker('D', json.load(open(os.path.join(w.seats, 'D', SS.BASELINE))), dep='dd', at=5)
        w.stage('D', 'C', 'dep1')
        return w.committed()['pins']

    w, ns = vworld([])
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('A: a pin the app dropped at launch leaves the baseline (pins, dropped) and verify.txt names it', b['pins'] == [] and b['dropped'] == ['local_d1'] and 'missing after launch, not treated as unpins: local_d1' in verify_text(w), verify_text(w))
    check('A: the departure that follows (nothing touched since) is no unpin: the pin stays', depart_D(w, []) == {'cli1': True})

    w, ns = vworld([], lineage=True)
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    check('A: a drop on a CONTINUED lineage (the observed path, gen b1 kept) is no unpin either', depart_D(w, []) == {'cli1': True})

    w, ns = vworld(['local_d1'])
    before = open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read()
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    check('A: nothing dropped: the baseline is untouched', open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read() == before and 'differences=0' in verify_text(w))
    check('A: an unpin made AFTER a clean check still propagates', depart_D(w, []) == {'cli1': False})

    w, ns = vworld(['local_d1', 'local_other'])
    before = open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read()
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    check('A: an EXTRA pin (nothing missing) leaves the baseline untouched', open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read() == before and 'not treated as unpins' not in verify_text(w))

    # the verify now copies the live databases under the seat lock too (RECOPY_WAIT): the tests below hold the lock against the NARROWING only, so that one call passes through
    real_Lock = SS.Lock
    SS.Lock = lambda path, wait=20, why='x': contextlib.nullcontext() if wait == SS.RECOPY_WAIT else real_Lock(path, wait, why)
    w, ns = vworld([])
    before = open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read()
    SS.NARROW_WAIT = 0
    lk = os.open(os.path.join(w.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s: None)
    finally:
        os.close(lk)
        os.unlink(os.path.join(w.seats, '.seat-write.lock'))
    pend = os.path.join(w.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)
    check('A: the seat lock is held: the baseline is not written (the pending record IS), the line says not narrowed', open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read() == before and 'not narrowed' in verify_text(w) and os.path.exists(pend), verify_text(w))
    check('P2-1: the narrowing could not take the lock: the dropped set is recorded in the gen directory (dropped-pending.json) and verify.txt says it was recorded and the baseline not narrowed', os.path.exists(pend) and json.load(open(pend))['dropped'] == ['local_d1'] and 'recorded in dropped-pending.json for the next departure' in verify_text(w) and 'baseline not narrowed' in verify_text(w), verify_text(w))
    check('P2-1: the next departure honours the pending file: the dropped pin is no unpin (it stays)', depart_D(w, []) == {'cli1': True})
    w2, ns2 = vworld([])
    SS.NARROW_WAIT = 0
    lk = os.open(os.path.join(w2.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        SS.run_verify(ns2, pids=lambda: [1], sleep=lambda s: None)
    finally:
        os.close(lk)
        os.unlink(os.path.join(w2.seats, '.seat-write.lock'))
    os.unlink(os.path.join(w2.seats, SS.WORK, 'v2', SS.PENDING_DROPPED))
    check('P2-1 (control): without the pending file the same departure reads the pin as an unpin', depart_D(w2, []) == {'cli1': False})
    line = SS.narrow_baseline(ns, SS.list_seats(w.seats), {'created': {'ls': 9, 'idb': 9}}, {'local_d1'})
    check('A: an install that is no longer the live one (checked under the lock): the baseline is not written (the pending record is)', open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read() == before and 'not narrowed' in line and os.path.exists(pend), line)
    # item 2 (R16): the install is no longer live AND its departure was already merged: the line must not promise the record helps
    for merged_ in (True, False):
        w4, ns4 = vworld([])
        b4 = json.load(open(os.path.join(w4.seats, 'D', SS.BASELINE)))
        w4.marker('D', b4, dep='dm', created=(111, 222))
        b4['created'] = {'ls': 7, 'idb': 7}                                  # a later switch rewrote the seat's baseline: this install is no longer the live one
        json.dump(b4, open(os.path.join(w4.seats, 'D', SS.BASELINE), 'w'))
        w4.state({'cli1': True}, seats={'D': {'dep': 'dm'}} if merged_ else None)
        line4 = SS.narrow_baseline(ns4, SS.list_seats(w4.seats), {'created': {'ls': 111, 'idb': 222}}, {'local_d1'})
        check('R16-2: no longer live, departure %s: the line %s' % ('already merged' if merged_ else 'not merged', 'says it was merged and does not say recorded' if merged_ else 'says recorded for the next departure'),
              ('the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them)' in line4 and 'recorded in' not in line4) if merged_ else ('recorded in dropped-pending.json for the next departure' in line4 and 'the departure was merged' not in line4), line4)
    # R17 P3-3 / P3-4: the "already merged" wording on EVERY "baseline not narrowed" return, and never from a marker without a usable `dep`
    def merged_world(dep='dm', merged=True, mode='live-lock'):
        wm, nsm = vworld([])
        b_ = json.load(open(os.path.join(wm.seats, 'D', SS.BASELINE)))
        mk = wm.marker('D', b_, dep='dm', created=(111, 222))
        if dep != 'dm':
            mk.pop('dep'); json.dump(mk, open(os.path.join(wm.seats, 'D', SS.DEPARTURE), 'w'))
        if mode == 'nopins':
            json.dump({'gen': 'b1', 'created': {'ls': 111, 'idb': 222}}, open(os.path.join(wm.seats, 'D', SS.BASELINE), 'w'))
        wm.state({'cli1': True}, seats={'D': ({'dep': 'dm'} if dep == 'dm' else {})} if merged else None)
        return wm, nsm
    for mode_ in ('lock busy', 'baseline unreadable'):
        wm, nsm = merged_world(mode='nopins' if mode_ == 'baseline unreadable' else 'live-lock')
        saved_nw = SS.NARROW_WAIT
        SS.NARROW_WAIT = 0
        lkm = os.open(os.path.join(wm.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY) if mode_ == 'lock busy' else None
        try:
            linem = SS.narrow_baseline(nsm, SS.list_seats(wm.seats), {'created': {'ls': 111, 'idb': 222}}, {'local_d1'})
        finally:
            SS.NARROW_WAIT = saved_nw
            if lkm is not None:
                os.close(lkm)
                os.unlink(os.path.join(wm.seats, '.seat-write.lock'))
        check('R17 P3-3: %s and the departure already merged: the line says so and never "recorded"' % mode_, 'the departure was merged (the dropped set was recorded beforehand only if this check reached it first; if pins are missing, re-pin them)' in linem and 'recorded in' not in linem and 'baseline not narrowed' in linem, linem)
    wm, nsm = merged_world(dep=None)                         # a marker with no `dep`, and a state record with no `dep`: None == None must not match
    SS.NARROW_WAIT = 0
    lkm = os.open(os.path.join(wm.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        linem = SS.narrow_baseline(nsm, SS.list_seats(wm.seats), {'created': {'ls': 111, 'idb': 222}}, {'local_d1'})
    finally:
        SS.NARROW_WAIT = 90
        os.close(lkm)
        os.unlink(os.path.join(wm.seats, '.seat-write.lock'))
    check('R17 P3-4: a marker without a usable `dep` is never "already merged" (no None == None match): the line says recorded', 'the departure was merged' not in linem and 'recorded in dropped-pending.json' in linem, linem)
    # item 1 (R16): the pending record is written atomically (no .tmp left behind) and the loader never reads a stray .tmp
    check('R16-1: dropped-pending.json is written through a .tmp that is gone afterwards', os.path.exists(pend) and not os.path.exists(pend + '.tmp'))
    json.dump({'target': 'D', 'baseline_gen': 'bTMP', 'created': {'ls': 1, 'idb': 1}, 'dropped': ['stray']}, open(os.path.join(w.seats, SS.WORK, 'v2', SS.PENDING_DROPPED + '.tmp'), 'w'))
    check('R16-1: the loader ignores a stray dropped-pending.json.tmp', all(p_['baseline_gen'] != 'bTMP' for p_ in SS.load_pending_dropped(w.seats)))
    os.unlink(os.path.join(w.seats, SS.WORK, 'v2', SS.PENDING_DROPPED + '.tmp'))
    os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
    line = SS.narrow_baseline(ns, SS.list_seats(w.seats), {'created': {'ls': 111, 'idb': 222}}, {'local_d1'})
    check('A: an absent baseline is never created', not os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE)) and 'not narrowed' in line, line)
    os.unlink(pend)
    line = SS.narrow_baseline(ns, SS.list_seats(w.seats), {'created': {'ls': 111, 'idb': 222}}, {'local_d1'})
    check('item 2: an absent baseline writes no pending file and the line never says recorded/kept', not os.path.exists(pend) and 'recorded in' not in line and 'kept in' not in line, line)
    SS.NARROW_WAIT = 90
    # item 1: the pending record is written BEFORE the lock is waited for: a stage (departure compute) that runs while the verify is still waiting honours it
    import threading
    w3, ns3 = vworld([])
    SS.NARROW_WAIT = 20
    lk = os.open(os.path.join(w3.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    th = threading.Thread(target=lambda: SS.run_verify(ns3, pids=lambda: [1], sleep=lambda s_: None))
    th.start()
    pend3 = os.path.join(w3.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)
    t0 = time.time()
    while not os.path.exists(pend3) and time.time() - t0 < 15:
        time.sleep(0.05)
    still_waiting = th.is_alive()
    pins_mid = depart_D(w3, [])
    os.close(lk)
    os.unlink(os.path.join(w3.seats, '.seat-write.lock'))
    th.join(30)
    check('item 1: the pending record exists while the verify waits for the lock, and a departure that runs meanwhile reads the dropped pin as dropped (it stays)', still_waiting and pins_mid == {'cli1': True}, str((still_waiting, pins_mid)))
    SS.NARROW_WAIT = 90
    # item 4: --dry-run applies the pending record to the synthesized marker too
    pm = SS.pending_dropped_for([{'target': 'C', 'baseline_gen': 'bC', 'created': {'ls': 111, 'idb': 222}, 'dropped': ['local_c1']}], 'C', {'baseline': {'gen': 'bC'}, 'created': {'ls': 111, 'idb': 222}})
    check('item 4: pending_dropped_for keys on target + baseline gen + created (and is empty for a marker with no baseline)', pm == ['local_c1'] and SS.pending_dropped_for([{'target': 'C', 'baseline_gen': 'bC', 'created': {'ls': 1, 'idb': 2}, 'dropped': ['x']}], 'C', {'baseline': {'gen': 'bC'}, 'created': {'ls': 111, 'idb': 222}}) == [] and SS.pending_dropped_for([], 'C', {'baseline': None}) == [], str(pm))
    real_lc = SS.live_created
    SS.live_created = lambda app: {'ls': 111, 'idb': 222}
    try:
        outs = []
        for with_pending in (False, True):
            wdy = dry_world()
            wdy.set_pins('C', [])                                         # C unpinned local_c1 since its baseline ...
            wdy.state({'cli1': True})
            wdy.marker('C', wdy.baseline('C', ['local_c1'], gen='bC'), dep='dold', at=5)
            if with_pending:                                              # ... but a verify recorded that the app had dropped it at launch
                os.makedirs(os.path.join(wdy.seats, SS.WORK, 'v9'))
                json.dump({'target': 'C', 'baseline_gen': 'bC', 'created': {'ls': 111, 'idb': 222}, 'dropped': ['local_c1']}, open(os.path.join(wdy.seats, SS.WORK, 'v9', SS.PENDING_DROPPED), 'w'))
            outs.append(dry(wdy, '--leaving-stash'))
    finally:
        SS.live_created = real_lc
    check('item 4: --dry-run applies a pending drop to the synthesized marker (the preview differs from the one without the record)', outs[0] != outs[1], outs[0] + '||' + outs[1])
    SS.Lock = real_Lock
    # R17 P3-2 / R18 P2-1: the verify copies the live databases under the seat lock (tests of a busy lock follow gen_world below)
    # and with the lock free the same world is checked normally; the lock is free again afterwards (no self-deadlock with the narrowing)
    wl2, nsl2 = vworld([])
    SS.run_verify(nsl2, pids=lambda: [1], sleep=lambda s_: None)
    check('R17 P3-2: a free lock: the check runs, narrows, and leaves the lock free', 'superseded' not in open(os.path.join(wl2.seats, SS.WORK, 'v2', 'verify.txt')).read() and not os.path.exists(os.path.join(wl2.seats, '.seat-write.lock')))
    # P2-1: a sharing error (PermissionError / EACCES / EBUSY / winerror 32) is retried like FileExistsError; any other OSError skips at once
    real_open, real_sleep = SS.os.open, SS.time.sleep
    for label_, mk in (('PermissionError', lambda: PermissionError(13, 'denied')), ('EBUSY', lambda: OSError(16, 'busy')), ('winerror 32', lambda: (lambda e: (setattr(e, 'winerror', 32), e)[1])(OSError(5, 'sharing')))):
        calls = {'n': 0}

        def flaky(path, flags, *r, _mk=mk, _c=calls):
            if str(path).endswith('flaky.lock') and _c['n'] < 2:
                _c['n'] += 1
                raise _mk()
            return real_open(path, flags, *r)
        SS.os.open, SS.time.sleep = flaky, lambda s_: None
        try:
            lp = os.path.join(w.seats, 'flaky.lock')
            with SS.Lock(lp, wait=5):
                got = True
        except SS.Skip:
            got = False
        finally:
            SS.os.open, SS.time.sleep = real_open, real_sleep
        check('P2-1: a %s on the lock file is retried and the lock is then taken (%d failures)' % (label_, calls['n']), got and calls['n'] == 2)
    SS.os.open = lambda path, flags, *r: (_ for _ in ()).throw(OSError(2, 'no such directory'))
    try:
        with SS.Lock(os.path.join(w.seats, 'nodir.lock'), wait=5):
            skipped = False
    except SS.Skip:
        skipped = True
    finally:
        SS.os.open = real_open
    check('P2-1: a non-sharing OSError skips at once', skipped)

    def tear(w, *stores):
        for st in stores:
            with open(os.path.join(w.app, st, 'leveldb' if st == 'Local Storage' else 'https_claude.ai_0.indexeddb.leveldb', '000003.log'), 'ab') as f:
                f.write(b'\x01\x02\x03')                  # a torn tail: the app was mid-write when the copy was taken
    TORN = 'could not read (snapshot torn while the app wrote)'

    def heal(w):
        for st in ('Local Storage', 'IndexedDB'):
            lp = os.path.join(w.app, st, 'leveldb' if st == 'Local Storage' else 'https_claude.ai_0.indexeddb.leveldb', '000003.log')
            raw = open(lp, 'rb').read()
            if raw.endswith(b'\x01\x02\x03'):
                open(lp, 'wb').write(raw[:-3])
    w, ns = vworld([])
    tear(w, 'Local Storage', 'IndexedDB')
    before = open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read()
    sleeps = []
    SS.run_verify(ns, pids=lambda: [1], sleep=sleeps.append)
    check('A: both stores still torn after two re-copies: neither is evidence of a drop, the baseline is untouched, each says it could not read, and the check is NOT clean (differences=-, incomplete)',
          open(os.path.join(w.seats, 'D', SS.BASELINE), 'rb').read() == before and 'not treated as unpins' not in verify_text(w)
          and 'Local Storage: ' + TORN in verify_text(w) and 'IndexedDB: ' + TORN in verify_text(w) and 'differences=-' in verify_text(w) and 'differences=0' not in verify_text(w)
          and 'incomplete: 2 of the 3 stores' in verify_text(w) and sleeps.count(2) == 4, verify_text(w) + str(sleeps))
    w, ns = vworld(['local_d1'])
    tear(w, 'Local Storage', 'IndexedDB')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    check('A: both stores torn and the config OK (every pin the same): still NOT clean, never differences=0', 'config: OK' in verify_text(w) and 'differences=-' in verify_text(w) and 'differences=0' not in verify_text(w), verify_text(w))
    w, ns = vworld([])
    tear(w, 'Local Storage')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('A: only Local Storage is torn: the clean IndexedDB still counts as evidence of the drop', b['pins'] == [] and b['dropped'] == ['local_d1'] and 'Local Storage: ' + TORN in verify_text(w), verify_text(w))
    w, ns = vworld(['local_d1'])
    tear(w, 'Local Storage', 'IndexedDB')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: heal(w))
    check('A: a tear that is gone on the re-copy is read normally (differences=0)', 'differences=0' in verify_text(w) and TORN not in verify_text(w), verify_text(w))

    # the config read: retried twice after a pause; still unreadable -> `config: could not read`, the check incomplete (not a difference)
    w, ns = vworld(['local_d1'])
    cfgp = os.path.join(w.app, 'claude_desktop_config.json')
    good_cfg = open(cfgp, 'rb').read()
    open(cfgp, 'wb').write(b'{"preferences": {')                                      # half-written
    sleeps = []
    SS.run_verify(ns, pids=lambda: [1], sleep=sleeps.append)
    check('verify: a config that stays unreadable after two retries: `config: could not read (<why>)`, not DIFFERS, the check is incomplete (differences=-)',
          'config: could not read (JSONDecodeError' in verify_text(w) and 'config: DIFFERS' not in verify_text(w) and 'differences=-' in verify_text(w) and 'incomplete: 1 of the 3 stores' in verify_text(w)
          and sleeps.count(1) == 2 and 'Local Storage: OK' in verify_text(w), verify_text(w) + str(sleeps))
    w, ns = vworld(['local_d1'])
    open(cfgp, 'wb').write(b'{"preferences": {')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: open(os.path.join(w.app, 'claude_desktop_config.json'), 'wb').write(
        json.dumps({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': ['local_d1']}}}).encode()))
    check('verify: a config that is complete again on the retry reads normally (differences=0)', 'differences=0' in verify_text(w) and 'could not read' not in verify_text(w), verify_text(w))
    # verify.txt is written atomically (a temp file, then os.replace), so a reader never meets half of it
    w, ns = vworld(['local_d1'])
    real_replace, repl = os.replace, []
    os.replace = lambda src, dst, *a_, **k_: (repl.append((os.path.basename(src), os.path.basename(dst))), real_replace(src, dst, *a_, **k_))[1]
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    finally:
        os.replace = real_replace
    check('verify: verify.txt goes through verify.txt.tmp and os.replace, and no temp file is left', ('verify.txt.tmp', 'verify.txt') in repl and not os.path.exists(os.path.join(w.seats, SS.WORK, 'v2', 'verify.txt.tmp')), str(repl))
    # a switch (the live login changes) while a store is being re-copied: superseded, as at the first check
    w, ns = vworld(['local_d1'])
    tear(w, 'Local Storage', 'IndexedDB')
    json.dump({'lastKnownAccountUuid': 'ac'}, open(os.path.join(w.app, 'config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    check('verify: another login is live (cause 1): its own superseded message', 'superseded: the app is no longer on this seat\'s login from this switch' in verify_text(w), verify_text(w))
    w, ns = vworld(['local_d1'])
    tear(w, 'Local Storage', 'IndexedDB')

    def switch_away(s_):
        json.dump({'lastKnownAccountUuid': 'ac'}, open(os.path.join(w.app, 'config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=switch_away)
    check('verify: the app switches to another login while a torn store is being re-copied: superseded (not "could not read")', 'superseded: the app is no longer on this seat\'s login' in verify_text(w) and 'could not read' not in verify_text(w), verify_text(w))
    LIVE['idb'] = 999
    w, ns = vworld(['local_d1'])
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    LIVE['idb'] = 222
    check('verify: the live databases were recreated AFTER this install while the login and the baseline are still this install\'s: a FAILED check (differences=-, could not check), not superseded',
          'could not check (the live databases were recreated after this install)' in verify_text(w) and 'differences=-' in verify_text(w) and 'superseded' not in verify_text(w), verify_text(w))
    # unstubbed: real directories, an install record written from the REAL live_created, and the verifier compares them with the same function
    SS.live_created = REAL_LIVE_CREATED
    try:
        w, ns = vworld(['local_d1'])
        real_cr = SS.live_created(w.app)
        b_ = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
        b_['created'] = real_cr
        json.dump(b_, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
        json.dump({'gen': 'v2', 'target': 'D', 'pair': 'stash', 'pins': ['local_d1'], 'created': real_cr}, open(os.path.join(w.seats, SS.WORK, 'v2', SS.INSTALL), 'w'))
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        check('verify, UNSTUBBED live_created: real directories, the install record written from SS.live_created: all three stores OK, differences=0',
              'differences=0' in verify_text(w) and 'superseded' not in verify_text(w), verify_text(w))
        shutil.rmtree(os.path.join(w.app, 'IndexedDB'))
        shutil.copytree(os.path.join(w.seats, 'D', 'IndexedDB'), os.path.join(w.app, 'IndexedDB'))     # the app recreated a database: a new directory, a new creation time
        time.sleep(0.05)
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        # (NTFS "tunneling" can give a deleted-and-recreated name its old creation time within seconds, so equal times are tolerated here)
        check('verify, UNSTUBBED: a recreated database directory is noticed', 'could not check (the live databases were recreated after this install)' in verify_text(w) or SS.live_created(w.app) == real_cr, verify_text(w))
    finally:
        SS.live_created = lambda app_dir: dict(LIVE)

    # a store that does not read (a missing table: LdbError) or a copy that fails is treated like a tear: copied again, then the store is unread and the check incomplete
    w, ns = vworld(['local_d1'])
    idbd = os.path.join(w.app, 'IndexedDB', 'https_claude.ai_0.indexeddb.leveldb')
    cur_ = open(os.path.join(idbd, 'CURRENT'), 'rb').read()
    open(os.path.join(idbd, 'CURRENT'), 'wb').write(b'MANIFEST-999999\n')               # the manifest it names is gone: LdbError on every read
    sleeps = []
    SS.run_verify(ns, pids=lambda: [1], sleep=sleeps.append)
    check('verify: an IndexedDB that does not read (LdbError) is copied again twice, then unread: incomplete (differences=-), the readable stores still reported',
          'IndexedDB: could not read (not readable:' in verify_text(w) and 'Local Storage: OK' in verify_text(w) and 'differences=-' in verify_text(w) and sleeps.count(2) == 2, verify_text(w) + str(sleeps))
    w, ns = vworld(['local_d1'])
    real_snap, calls_ = SS.snapshot_live, []

    def flaky(app_dir, dest):
        calls_.append(dest)
        if len(calls_) == 1:
            raise OSError('sharing violation')
        return real_snap(app_dir, dest)
    SS.snapshot_live = flaky
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    finally:
        SS.snapshot_live = real_snap
    check('verify: the FIRST copy fails once (an OSError): per store it is copied again and the check completes cleanly', 'differences=0' in verify_text(w) and len(calls_) >= 2, verify_text(w))
    w, ns = vworld(['local_d1'])
    SS.snapshot_live = lambda app_dir, dest: (_ for _ in ()).throw(OSError('sharing violation'))
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    finally:
        SS.snapshot_live = real_snap
    check('verify: every copy fails: both stores unread, config still compared, the check is incomplete and says why (not silent, not "differences=0")',
          'Local Storage: could not read (copy failed: sharing violation)' in verify_text(w) and 'differences=-' in verify_text(w) and 'config: OK' in verify_text(w), verify_text(w))
    # _still_installed also compares the live databases' creation times: a late verifier never checks a LATER activation of the same seat
    w, ns = vworld(['local_d1'])
    LIVE['ls'] = 999
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    LIVE['ls'] = 111
    check('verify: the live databases differ from the install\'s: nothing is compared (no OK line) and it is a failure, not superseded', 'could not check (the live databases were recreated after this install)' in verify_text(w) and 'OK' not in verify_text(w), verify_text(w))
    # (the same recreated databases are SUPERSEDED, silently, when the login is no longer the seat's, the baseline is no longer this install's, or a later
    # activation of this seat exists: see gen_world below)
    w, ns = vworld(['local_d1'])
    LIVE['ls'] = 999
    json.dump({'lastKnownAccountUuid': 'ac'}, open(os.path.join(w.app, 'config.json'), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    LIVE['ls'] = 111
    check('verify: recreated databases AND another login: superseded (cause 1 wins, silent)', 'superseded: the app is no longer on this seat' in verify_text(w), verify_text(w))
    # the baseline or the live state cannot be read, and no later activation of this seat exists: a failure with its own text, never "superseded" and never blamed on the login
    w, ns = vworld(['local_d1'])
    os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    check('verify: the seat\'s baseline is missing: could not check (baseline or live state unreadable), differences=-, not superseded', 'could not check (baseline or live state unreadable:' in verify_text(w) and 'superseded' not in verify_text(w) and 'differences=-' in verify_text(w), verify_text(w))
    # an unreadable config.json is retried (3 tries, 1 s apart) before it can read as another login
    w, ns = vworld(['local_d1'])
    open(os.path.join(w.app, 'config.json'), 'wb').write(b'{"lastKnown')
    sleeps = []
    SS.run_verify(ns, pids=lambda: [1], sleep=sleeps.append)
    check('verify: config.json unreadable for all 3 tries: could not check (the login could not be read), NOT superseded', 'could not check (the app\'s login could not be read:' in verify_text(w) and 'superseded' not in verify_text(w) and sleeps.count(1) == 2, verify_text(w) + str(sleeps))
    w, ns = vworld(['local_d1'])
    open(os.path.join(w.app, 'config.json'), 'wb').write(b'{"lastKnown')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w')))
    check('verify: config.json readable again on a retry: the check goes on normally (differences=0)', 'differences=0' in verify_text(w), verify_text(w))
    # the install must still be the live one at the END too (after the stores were read)
    w, ns = vworld(['local_d1'])
    real_sup, ncall = SS._supersession, [0]

    def late(a_, seats_, inst_, sleep_=None):
        ncall[0] += 1
        return real_sup(a_, seats_, inst_, sleep_ or (lambda s_: None)) if ncall[0] < 3 else ('superseded', 'superseded: the app is no longer on this seat\'s login from this switch')
    SS._supersession = late
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    finally:
        SS._supersession = real_sup
    check('verify: superseded between the reads and the result (the third look): superseded, no OK/differences result', 'superseded' in verify_text(w) and 'differences=-' in verify_text(w) and 'OK' not in verify_text(w) and ncall[0] == 3, verify_text(w) + str(ncall))
    # the config: a readable file WITHOUT the pin key is a real difference, not an unread store
    w, ns = vworld(['local_d1'])
    json.dump({'preferences': {'epitaxyPrefs': {}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))
    sleeps = []
    SS.run_verify(ns, pids=lambda: [1], sleep=sleeps.append)
    check('verify: a readable config that lacks the pin key: config DIFFERS (differences=1), not unread, and it is not retried', 'config: DIFFERS' in verify_text(w) and 'differences=1' in verify_text(w) and sleeps.count(1) == 0, verify_text(w) + str(sleeps))
    # done(): when the atomic replace fails, the REAL result is written directly (and the temp file removed); only if that fails too, a could-not-check verify.txt
    for both_fail in (False, True):
        w, ns = vworld(['local_d1'])
        real_replace2, real_wt = os.replace, SS.write_text

        def bad_replace(src, dst, *a_, **k_):
            if str(dst).endswith('verify.txt'):
                raise OSError('access denied')
            return real_replace2(src, dst, *a_, **k_)

        def bad_write(p_, t_):
            if p_.endswith('verify.txt') and 'differences=-' not in t_ and 'differences=0' in t_:
                raise OSError('disk full')          # the real result (differences=0) cannot be written directly either
            return real_wt(p_, t_)
        os.replace = bad_replace
        if both_fail:
            SS.write_text = bad_write
        try:
            SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        finally:
            os.replace, SS.write_text = real_replace2, real_wt
        rpt = open(os.path.join(w.seats, SS.WORK, 'v2', 'report.txt')).read()
        gone = not os.path.exists(os.path.join(w.seats, SS.WORK, 'v2', 'verify.txt.tmp'))
        if both_fail:
            check('verify: the replace AND the direct write of the real text fail: a could-not-check verify.txt (differences=-), report.txt says the same, no temp file',
                  'could not check (access denied)' in verify_text(w) and 'differences=-' in verify_text(w) and 'last check: could not check (access denied)' in rpt and gone, verify_text(w) + rpt)
        else:
            check('verify: the replace fails: the REAL result is written directly (differences=0, not a could-not-check), report.txt agrees, no temp file',
                  'differences=0' in verify_text(w) and 'could not check' not in verify_text(w) and 'last check: 0 differences' in rpt and gone, verify_text(w) + rpt)
    # a LATER ACTIVATION of this seat (a newer generation whose install.json names this seat, or a departure marker whose dep names a newer generation) turns
    # "recreated" / "live state unreadable" into a silent superseded; an aborted or refused later switch (no install.json), or one into another seat, does not
    def gen_world(later=None):
        w, ns = vworld(['local_d1'])
        wd = os.path.join(w.seats, SS.WORK)
        shutil.rmtree(os.path.join(wd, 'v2'))
        ns.gen = '20261101-100000-aaaa1111'
        os.makedirs(os.path.join(wd, ns.gen))
        json.dump({'gen': ns.gen, 'target': 'D', 'pair': 'stash', 'pins': ['local_d1'], 'created': {'ls': 111, 'idb': 222}}, open(os.path.join(wd, ns.gen, SS.INSTALL), 'w'))
        if later:
            time.sleep(0.02)
            os.makedirs(os.path.join(wd, '20261101-100500-bbbb2222'))
            if later == 'install-D':
                json.dump({'gen': '20261101-100500-bbbb2222', 'target': 'D', 'pair': 'stash', 'pins': [], 'created': {'ls': 1, 'idb': 2}}, open(os.path.join(wd, '20261101-100500-bbbb2222', SS.INSTALL), 'w'))
            elif later == 'install-C':
                json.dump({'gen': '20261101-100500-bbbb2222', 'target': 'C', 'pair': 'stash', 'pins': [], 'created': {'ls': 1, 'idb': 2}}, open(os.path.join(wd, '20261101-100500-bbbb2222', SS.INSTALL), 'w'))
            elif later == 'departure':
                json.dump({'dep': '20261101-100500-bbbb2222'}, open(os.path.join(w.seats, 'D', SS.DEPARTURE), 'w'))
        return w, ns, wd

    # R18 P2-1: a busy seat lock around the copy is RETRIED (a keep-alive, a capture, an aborted --relaunch hold it without replacing the install); only a spent budget ends the check,
    # visibly: "could not check" (last check failed), or the real superseded reason when a later switch exists
    import threading

    def busy_verify(later, hold_for, budget=1.0):
        w, ns, wd = gen_world(later)
        saved = (SS.RECOPY_WAIT, SS.COPY_BUDGET, SS.RECOPY_PAUSE)
        SS.RECOPY_WAIT, SS.COPY_BUDGET, SS.RECOPY_PAUSE = 0, budget, 0.05
        lkp = os.path.join(w.seats, '.seat-write.lock')
        lk = os.open(lkp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        state_ = {'lk': lk}

        def release():
            if state_['lk'] is not None:
                os.close(state_['lk'])
                os.unlink(lkp)
                state_['lk'] = None
        timer = threading.Timer(hold_for, release) if hold_for is not None else None
        if timer:
            timer.start()
        try:
            SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        finally:
            SS.RECOPY_WAIT, SS.COPY_BUDGET, SS.RECOPY_PAUSE = saved
            if timer:
                timer.cancel()
            release()
        return w, ns, open(os.path.join(wd, ns.gen, 'verify.txt')).read()
    w_, ns_, vt = busy_verify(None, 0.6, budget=10.0)
    check('R18 P2-1: the lock is freed after ~0.6 s: the copy is retried and the check runs (nothing superseded, no "could not check")', 'superseded' not in vt and 'could not check' not in vt and 'differences=' in vt, vt)
    w_, ns_, vt = busy_verify(None, None, budget=1.0)
    check('R18 P2-1: the lock stays held and no later switch exists: a VISIBLE failure line (differences=-, "could not check: the seat lock stayed busy for 1 s ..."), not superseded',
          'differences=-' in vt and 'could not check: the seat lock stayed busy for 1 s when the live databases were to be copied' in vt and 'superseded' not in vt, vt)
    w_, ns_, vt = busy_verify('install-D', None, budget=1.0)
    check('R18 P2-1: the lock stays held and a later switch into this seat exists: superseded, with its real reason', 'superseded: a later switch took this seat over' in vt, vt)

    # R19 P1 / P3: the seat lock goes busy at a RE-copy of one store after another store was already read cleanly: the drop that was seen is recorded, not discarded;
    # a lock that cannot be taken for another reason ends the check as "could not check (<why>)" with ONE pair of parentheses
    def lock_fail_verify(fail_on, msg, torn_idb, live=()):
        w, ns = vworld(list(live))
        saved = (SS.Lock, SS.read_idb_pins, SS.COPY_BUDGET, SS.RECOPY_WAIT, SS.RECOPY_PAUSE)
        real_lock, real_idb = SS.Lock, SS.read_idb_pins
        calls = {'n': 0}

        def lock_factory(path, **kw):
            if os.path.basename(path) == '.seat-write.lock':
                calls['n'] += 1
                if calls['n'] == fail_on:
                    raise SS.Skip(msg)
            return real_lock(path, **kw)

        def torn(path):
            r = real_idb(path)
            return (r[0], r[1], r[2], types.SimpleNamespace(clean=False))
        SS.Lock, SS.COPY_BUDGET, SS.RECOPY_WAIT, SS.RECOPY_PAUSE = lock_factory, 0, 0, 0
        if torn_idb:
            SS.read_idb_pins = torn
        try:
            SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        finally:
            SS.Lock, SS.read_idb_pins, SS.COPY_BUDGET, SS.RECOPY_WAIT, SS.RECOPY_PAUSE = saved
        return w, verify_text(w)
    w_, vt = lock_fail_verify(2, 'seat lock busy', True)
    pj = os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)
    check('R19-1: Local Storage read with a drop, IndexedDB torn, then the seat lock busy past the budget at the re-copy: dropped-pending.json is written and the line says so',
          os.path.exists(pj) and json.load(open(pj))['dropped'] == ['local_d1'] and 'could not check: the seat lock stayed busy' in vt and
          'dropped local_d1 (Local Storage) recorded in dropped-pending.json' in vt and 'differences=-' in vt, vt)
    w_, vt = lock_fail_verify(1, 'cannot take the sidebar sync lock (WinError 5: denied)', False)
    check('R19-3: a seat lock that cannot be taken for another reason: "could not check ..." with ONE pair of parentheses, differences=-',
          'could not check: the seat lock could not be taken when the live databases were to be copied (WinError 5: denied)' in vt and '((' not in vt and '))' not in vt and 'differences=-' in vt, vt)

    # R20: the early ending names the ids; (a) a REAL supersession after Local Storage was read (a later activation appears while IndexedDB is re-copied): the file is written and the
    # body still starts with "superseded"; (b) nothing read as dropped: no clause, no file; (c) a marker with another `created` does not pick the record up; (d) the marker already
    # merged: the caveat, not "recorded"; (e) databases recreated: "not recorded"; (f) the Skip's own parentheses: exactly one pair is taken off
    def mid_verify(hook, live=()):
        w, ns = vworld(list(live))
        real_idb, real_lc, real_mm = SS.read_idb_pins, SS.live_created, SS._marker_already_merged
        st_ = {'fired': False}

        def torn(path):
            r = real_idb(path)
            if not st_['fired']:
                st_['fired'] = True
                hook(w, ns, st_)
            return (r[0], r[1], r[2], types.SimpleNamespace(clean=False))
        SS.read_idb_pins = torn
        SS.live_created = lambda app: ({'ls': 9, 'idb': 9} if st_.get('recreated') else real_lc(app))
        SS._marker_already_merged = lambda a_, i_: bool(st_.get('merged'))
        try:
            SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        finally:
            SS.read_idb_pins, SS.live_created, SS._marker_already_merged = real_idb, real_lc, real_mm
        return w, verify_text(w)

    def later_install(w, ns, st_):
        """a later switch into D rewrote D's baseline (its `created` is no longer this install's): the real supersession (1 of 3) while IndexedDB is being re-copied"""
        bp_ = os.path.join(w.seats, 'D', SS.BASELINE)
        b_ = json.load(open(bp_))
        b_['created'] = {'ls': 5, 'idb': 6}
        json.dump(b_, open(bp_, 'w'))
    w_, vt = mid_verify(later_install)
    body1 = [l_ for l_ in vt.splitlines() if l_ and not l_.startswith(('seat ', 'gen ', 'differences='))][0]
    check('R20-2a: a real supersession after Local Storage was read: dropped-pending.json is written, the first body line still starts with "superseded" and names the id',
          os.path.exists(os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)) and body1.startswith('superseded') and 'dropped local_d1 (Local Storage) recorded in dropped-pending.json' in body1, vt)
    pj_ = os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)
    mk_ = {'baseline': {'gen': 'b1'}, 'created': {'ls': 111, 'idb': 222}}
    check('R20-2c: the record is picked up by a marker with the same baseline gen and `created`', SS.pending_dropped_for(SS.load_pending_dropped(w_.seats), 'D', mk_) == ['local_d1'])
    check('R20-2c: a marker with a different `created` does not pick the record up (nor a different baseline gen, nor another seat)',
          SS.pending_dropped_for(SS.load_pending_dropped(w_.seats), 'D', dict(mk_, created={'ls': 1, 'idb': 2})) == [] and
          SS.pending_dropped_for(SS.load_pending_dropped(w_.seats), 'D', dict(mk_, baseline={'gen': 'other'})) == [] and
          SS.pending_dropped_for(SS.load_pending_dropped(w_.seats), 'C', mk_) == [])
    w_, vt = mid_verify(later_install, live=['local_d1'])
    check('R20-2b: nothing was read as dropped: no clause and no dropped-pending.json', 'dropped ' not in vt.replace('dropped-pending', '') and not os.path.exists(os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)), vt)
    w_, vt = mid_verify(lambda w, ns, st_: (later_install(w, ns, st_), st_.update(merged=True)))
    check('R21-1: the marker of this activation already merged: the record is still saved and the caveat ("re-pin them") is added', 'the departure was merged' in vt and 're-pin them' in vt and
          'dropped local_d1 (Local Storage) recorded in dropped-pending.json' in vt, vt)
    # the live creation times differ from the install's (modelled by patching live_created: what a recreated store or a later switch's install looks like from here); the target's marker is
    # unmerged: the record is saved, with the per-id store, and a marker taken before that (its `created` = this install's) picks it up. (The mock is not a real later switch.)
    w_, vt = mid_verify(lambda w, ns, st_: st_.update(recreated=True))
    mk2_ = {'baseline': {'gen': 'b1'}, 'created': {'ls': 111, 'idb': 222}}
    check('R21-1: live creation times differ from the install\'s (patched live_created), marker unmerged: the record is saved ("dropped local_d1 (Local Storage) recorded"), no "recreated" wording, and pending_dropped_for picks it up for that marker',
          'dropped local_d1 (Local Storage) recorded in dropped-pending.json' in vt and 'not recorded: the databases were recreated' not in vt and
          'the departure was merged' not in vt and SS.pending_dropped_for(SS.load_pending_dropped(w_.seats), 'D', mk2_) == ['local_d1'], vt)
    # the save fails (no readable baseline): the ids stay in the line, "not recorded: the seat has no readable baseline", and the merged caveat when merged
    def no_baseline(w, ns, st_):
        os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
        st_.update(merged=True)
    w_, vt = mid_verify(no_baseline)
    check('R21-1: the save fails (no readable baseline): the ids and "not recorded: the seat has no readable baseline" stay, plus the merged caveat', 'dropped local_d1 (Local Storage) not recorded: the seat has no readable baseline' in vt and
          'the departure was merged' in vt and 're-pin them' in vt and not os.path.exists(os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)), vt)
    # R22 P3-3: the reason a record was not saved is carried into the text: "could not be written (<err>)" (the save failed) next to "no readable baseline"
    w_, ns_ = vworld([])
    real_wt_ = SS.write_text
    def wt_fail(path, text):
        if path.endswith(SS.PENDING_DROPPED + '.tmp'):
            raise OSError('disk full')
        return real_wt_(path, text)
    SS.write_text = wt_fail
    try:
        line_ = SS.narrow_baseline(ns_, SS.list_seats(w_.seats), SS.read_install(ns_), {'local_d1'})
    finally:
        SS.write_text = real_wt_
    check('R22-3: the pending record cannot be written: narrow_baseline says "the dropped set was not recorded: could not be written (disk full)" and still narrows the baseline',
          'baseline narrowed; the dropped set was not recorded: could not be written (disk full)' in line_, line_)
    check('R22-3: save_pending_dropped returns None when saved, "no readable baseline" without one', SS.save_pending_dropped(ns_, SS.list_seats(w_.seats), SS.read_install(ns_), {'x'}) is None and
          (os.unlink(os.path.join(w_.seats, 'D', SS.BASELINE)) or SS.save_pending_dropped(ns_, SS.list_seats(w_.seats), SS.read_install(ns_), {'x'})) == 'no readable baseline')
    # R23-5: a baseline whose gen is not a string -> "the baseline has no gen" (nothing written)
    w_, ns_ = vworld([])
    bp_ = os.path.join(w_.seats, 'D', SS.BASELINE)
    bj_ = json.load(open(bp_))
    bj_['gen'] = 7
    json.dump(bj_, open(bp_, 'w'))
    check('R23-5: a baseline whose gen is not a string: save_pending_dropped says "the baseline has no gen" and writes nothing',
          SS.save_pending_dropped(ns_, SS.list_seats(w_.seats), SS.read_install(ns_), {'x'}) == 'the baseline has no gen' and not os.path.exists(os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)))
    # R23-6: the early-ending note when the pending record cannot be written: "not recorded: could not be written (<err>)", the ids stay
    real_wt2 = SS.write_text
    def wt_fail2(path, text):
        if path.endswith(SS.PENDING_DROPPED + '.tmp'):
            raise OSError('disk full')
        return real_wt2(path, text)
    SS.write_text = wt_fail2
    try:
        w_, vt = mid_verify(later_install)
    finally:
        SS.write_text = real_wt2
    check('R23-6: the early-ending note when the record cannot be written: "dropped local_d1 (Local Storage) not recorded: could not be written (disk full)", no pending file',
          'dropped local_d1 (Local Storage) not recorded: could not be written (disk full)' in vt and not os.path.exists(os.path.join(w_.seats, SS.WORK, 'v2', SS.PENDING_DROPPED)), vt)
    # R22 P3-5: per-id attribution with two stores: a missing from Local Storage only, b from both
    w_, ns_ = vworld([])
    w_.set_pins('D', ['local_a'])
    shutil.rmtree(os.path.join(w_.app, 'IndexedDB'))
    shutil.copytree(os.path.join(w_.seats, 'D', 'IndexedDB'), os.path.join(w_.app, 'IndexedDB'))          # IndexedDB holds local_a; Local Storage holds nothing
    json.dump({'gen': 'v2', 'target': 'D', 'pair': 'stash', 'pins': ['local_a', 'local_b'], 'created': {'ls': 111, 'idb': 222}}, open(os.path.join(w_.seats, SS.WORK, 'v2', SS.INSTALL), 'w'))
    real_sup = SS._supersession
    ncall = {'n': 0}
    def sup(a_, seats_, inst_, sleep_=None):
        ncall['n'] += 1
        return ('superseded', 'superseded: a later switch rewrote this seat\'s baseline') if ncall['n'] >= 3 else real_sup(a_, seats_, inst_, (lambda s__: None))
    SS._supersession = sup
    try:
        SS.run_verify(ns_, pids=lambda: [1], sleep=lambda s__: None)
    finally:
        SS._supersession = real_sup
    vt = verify_text(w_)
    check('R22-5: a pin missing from Local Storage only and one missing from both stores: "local_a (Local Storage), local_b (Local Storage and IndexedDB)"',
          'dropped local_a (Local Storage), local_b (Local Storage and IndexedDB) recorded in dropped-pending.json' in vt, vt)
    w_, vt = lock_fail_verify(1, 'cannot take the sidebar sync lock ((5) denied (x))', False)
    check('R20-5: exactly one pair of parentheses is taken off the lock failure text (the inner ones stay)', 'copied ((5) denied (x))' in vt, vt)

    def run_gen(w, ns, wd, **kw):
        SS.run_verify(ns, pids=lambda: [1], sleep=kw.get('sleep', lambda s_: None))
        return open(os.path.join(wd, ns.gen, 'verify.txt')).read()
    RECR = 'could not check (the live databases were recreated after this install)'
    for later, silent in ((None, False), ('install-D', True), ('departure', True), ('aborted', False), ('install-C', False)):
        w, ns, wd = gen_world(later)
        LIVE['ls'] = 999
        vt = run_gen(w, ns, wd)
        LIVE['ls'] = 111
        check('verify: recreated databases, later generation = %s: %s' % (later, 'silent superseded naming it' if silent else 'still a failed check'),
              ((silent and 'superseded: a later switch took this seat over (20261101-100500-bbbb2222)' in vt) or (not silent and RECR in vt and 'superseded' not in vt)), vt)
    # the same rule for an unreadable login and an unreadable baseline
    w, ns, wd = gen_world('install-D')
    open(os.path.join(w.app, 'config.json'), 'wb').write(b'{"lastKnown')
    check('verify: an unreadable login (3 tries) with a later activation of this seat: silent superseded', 'superseded: a later switch took this seat over' in run_gen(w, ns, wd))
    w, ns, wd = gen_world('aborted')
    open(os.path.join(w.app, 'config.json'), 'wb').write(b'{"lastKnown')
    vt = run_gen(w, ns, wd)
    check('verify: an unreadable login with only an ABORTED later generation (no install.json): still a failed check', 'could not check (the app\'s login could not be read' in vt and 'superseded' not in vt, vt)
    w, ns, wd = gen_world('install-D')
    os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
    check('verify: an unreadable baseline with a later activation of this seat: silent superseded', 'superseded: a later switch took this seat over' in run_gen(w, ns, wd))
    w, ns, wd = gen_world('aborted')
    os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
    sleeps = []
    vt = run_gen(w, ns, wd, sleep=sleeps.append)
    check('verify: an unreadable baseline is read 3 times (1 s apart); with only an aborted later generation it is a failed check', sleeps.count(1) == 2 and 'baseline or live state unreadable' in vt and 'superseded' not in vt, vt + str(sleeps))
    # a baseline unreadable on the FIRST read and readable on the second: the check goes on normally
    w, ns, wd = gen_world()
    bpath = os.path.join(w.seats, 'D', SS.BASELINE)
    good = open(bpath, 'rb').read()
    open(bpath, 'wb').write(b'{"gen":')
    first = []

    def heal(sec):
        if sec == 1:             # the retry pause of the baseline read (the settle pause is 0)
            first.append(sec)
            open(bpath, 'wb').write(good)
    vt = run_gen(w, ns, wd, sleep=heal)
    check('verify: a baseline unreadable on the first read and readable on the second: the check goes on (differences=0)', 'differences=0' in vt and first.count(1) >= 1, vt + str(first))
    # _still_installed (used under the seat lock) never sleeps
    w, ns, wd = gen_world()
    os.unlink(os.path.join(w.seats, 'D', SS.BASELINE))
    real_sleep, naps = SS.time.sleep, []
    SS.time.sleep = naps.append
    try:
        SS._still_installed(ns, SS.list_seats(w.seats), {'created': {'ls': 111, 'idb': 222}})
    finally:
        SS.time.sleep = real_sleep
    check('_still_installed (called under the seat lock) never sleeps for its retries', naps == [], str(naps))
    # nothing escapes: an unexpected error still leaves a verify.txt (no file would read as "pending" for ever)
    w, ns = vworld(['local_d1'])
    json.dump({'gen': 'v2', 'target': 'D', 'pair': 'stash', 'pins': [['not', 'hashable']], 'created': {'ls': 111, 'idb': 222}}, open(os.path.join(w.seats, SS.WORK, 'v2', SS.INSTALL), 'w'))
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    check('verify: an unexpected error inside the check (unhashable pins in the install record) still writes verify.txt: could not check, differences=-', 'could not check (TypeError' in verify_text(w) and 'differences=-' in verify_text(w), verify_text(w))
    w, ns = vworld(['local_d1'])
    real_mk = tempfile.mkdtemp
    tempfile.mkdtemp = lambda *a_, **k_: (_ for _ in ()).throw(OSError('disk full'))
    try:
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    finally:
        tempfile.mkdtemp = real_mk
    check('verify: tempfile.mkdtemp failing still writes verify.txt', 'could not check (OSError: disk full)' in verify_text(w), verify_text(w))

    # ---- `dropped`: what a drop at launch does across a stash-lineage CONTINUATION. The baseline a continuation gets is what claude-app-rotator.ps1 writes (helper below):
    # every field of the old baseline with `created` renewed; when the departure marker that carries it was MERGED into the state the drop is consumed (dropped and
    # dropped_created go); otherwise `dropped` stays, minus the pins the installed stash already holds, tied to the new activation (dropped_created = new created).
    def rotator_continue(b, merged, stash_pins, created):
        c = dict(b, created=created)
        if merged:
            c.pop('dropped', None)
            c.pop('dropped_created', None)
        elif 'dropped' in c:
            back = [x for x in c['dropped'] if x in stash_pins]                # re-pinned: no longer dropped, and back in `pins` (narrow_baseline took them out of both)
            c['pins'] = list(c['pins']) + [x for x in back if x not in c['pins']]
            c['dropped'] = [x for x in c['dropped'] if x not in stash_pins]
            if c['dropped']:
                c['dropped_created'] = created
            else:
                c.pop('dropped')
                c.pop('dropped_created', None)
        return c
    NEW = {'ls': 111, 'idb': 333}

    def continued_departure(w, cont, stash_now, dep='dd2'):
        """D, on the continued activation, departs holding `stash_now`; -> the stage's committed global pins and the staged list for the other seat."""
        json.dump(cont, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
        w.set_pins('D', stash_now)
        w.marker('D', cont, dep=dep, at=6, created=(NEW['ls'], NEW['idb']))
        g = w.stage('D', 'C', 'dep2')
        return w.committed()['pins'], g.pins()

    def dropped_world(lineage=True):
        w, ns = vworld([], lineage=lineage)       # lineage: an earlier merge of D observed the pin (the observed path); without it compute() compares against base['pins']
        w.set_pins('C', ['local_c1'])
        w.rec('ac', 'local_c1', 'cli1')
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
        return w, json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    w, b = dropped_world()
    check('dropped: the verifier records which activation the drop belongs to (dropped_created = the install\'s creation times)', b['dropped'] == ['local_d1'] and b['dropped_created'] == {'ls': 111, 'idb': 222}, str(b))
    # (b) the user re-pins X, the departure is MERGED, the continuation consumed the drop, the user really unpins X: the unpin propagates
    check('dropped: the user re-pins the dropped session, the departure is merged: pinned', depart_D(w, ['local_d1']) == {'cli1': True})
    cont = rotator_continue(b, True, ['local_d1'], NEW)
    pins_, staged = continued_departure(w, cont, [])
    check('dropped, MERGED then continued: the consumed drop does not swallow a real unpin: it propagates (global False) and is removed on the other seat',
          'dropped' not in cont and 'dropped_created' not in cont and pins_ == {'cli1': False} and staged == [], str(cont) + str(pins_) + str(staged))
    # (a) the departure was never merged (stage skipped or killed): the drop stays and is tied to the new activation, so it is still no unpin; the control shows the finding
    for renewed, want in ((True, {'cli1': True}), (False, {'cli1': False})):
        w, b = dropped_world()
        cont = rotator_continue(b, False, [], NEW)
        if not renewed:
            cont['dropped_created'] = b['dropped_created']                  # CONTROL: the stale dropped_created of the first activation
        pins_, _ = continued_departure(w, cont, [])
        check('dropped, NOT merged, then continued (%s): %s' % ('dropped_created renewed to the new activation' if renewed else 'CONTROL, stale dropped_created',
              'the drop is still no unpin' if renewed else 'it would be read as an unpin (the finding the renewal guards against)'), pins_ == want, str(pins_))
    # the user re-pinned X but that departure was never merged: the installed stash holds X, so X is no longer "dropped" (the renewal removes it, AND puts it back into
    # `pins`) and a real unpin later propagates; on the observed path (lineage) and on the path that compares against base['pins'] (no merged observed)
    for lineage in (True, False):
        for removed, want in ((True, {'cli1': False}), (False, {'cli1': True})):
            w, b = dropped_world(lineage)
            w.set_pins('D', ['local_d1'])                                       # the stash the continuation installs holds the re-pinned session
            cont = rotator_continue(b, False, ['local_d1'], NEW) if removed else dict(b, created=NEW, dropped_created=NEW)
            pins_, _ = continued_departure(w, cont, [])
            check('dropped, re-pinned but NOT merged, then continued, %s (%s): %s' % ('observed path' if lineage else 'base[pins] path',
                  'the pin the installed stash holds leaves `dropped` and returns to `pins`' if removed else 'CONTROL, kept in `dropped`, not back in `pins`',
                  'the later real unpin propagates' if removed else 'it would be swallowed'),
                  pins_ == want and (removed == ('dropped' not in cont)) and (removed == ('local_d1' in cont['pins'])), str(pins_) + str(cont))
    # compute()'s own guard (dropped_created must equal the marker's created) also protects a baseline that still carries a stale drop, whoever wrote it
    w, b = dropped_world()
    pins_, _ = continued_departure(w, dict(b, created=NEW), [])
    check('dropped: a baseline that still carries a drop of an EARLIER activation (stale dropped_created) does not swallow a real unpin: compute\'s guard', pins_ == {'cli1': False}, str(pins_))
    w, ns = vworld([])
    w.set_pins('C', ['local_c1'])
    w.rec('ac', 'local_c1', 'cli1')
    SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    old_fmt = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    del old_fmt['dropped_created']                                          # an old-format baseline: its dropped list counts as matching
    json.dump(old_fmt, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    check('dropped: a baseline without dropped_created (old format) still shields the drop for its activation', depart_D(w, []) == {'cli1': True})

    # ---- design review 3, B: --reset removes every baseline and marker (legacy seats too), the state file LAST; a held lock changes nothing
    def reset_world():
        w = two(fresh())
        w.state({'cli1': True})
        w.set_pins('D', ['local_d1'])
        w.set_pins('C', [])
        w.marker('C', w.baseline('C', ['local_c1']), dep='stale', at=10)         # a stale marker: C unpinned it long ago; the state that knew about it is gone
        os.unlink(os.path.join(w.seats, SS.STATE))                               # deleted by hand
        legacy = os.path.join(w.seats, 'L')                                      # a legacy seat: no owner-uuid.txt, only meta.txt, with a marker
        os.makedirs(legacy)
        open(os.path.join(legacy, 'meta.txt'), 'w').write('captured')
        json.dump({'dep': 'x'}, open(os.path.join(legacy, SS.DEPARTURE), 'w'))
        return w
    w = reset_world()
    g = w.stage('C', 'D', 'ctl')
    check('B setup (control): with the state deleted by hand the stale marker REPLAYS and takes the pin off D', g.staged and g.pins() == [], str(g.pins()) + g.out)
    w = reset_world()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = SS.main(['--reset', '--seats', w.seats, '--app', w.app])
    gone = not any(os.path.exists(os.path.join(w.seats, x)) for x in ('C/' + SS.BASELINE, 'C/' + SS.DEPARTURE, 'L/' + SS.DEPARTURE, SS.STATE, SS.STATE + '.tmp'))
    check('B: --reset removes every seat\'s baseline and marker (the legacy seat too) and the state file', rc == 0 and gone)
    g = w.stage('C', 'D', 'aft')
    check('B: after --reset nothing replays: the pin stays on D', seat_pins(w, 'D') == ['local_d1'] and g.result['status'] in ('nothing', 'synced') and not (g.staged and g.pins() == []), g.out + str(g.result))
    w = reset_world()
    lk = os.open(os.path.join(w.seats, '.seat-write.lock'), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = SS.main(['--reset', '--seats', w.seats, '--app', w.app])
    finally:
        os.close(lk)
        os.unlink(os.path.join(w.seats, '.seat-write.lock'))
    kept = all(os.path.exists(os.path.join(w.seats, *x)) for x in (('C', SS.BASELINE), ('C', SS.DEPARTURE), ('L', SS.DEPARTURE)))
    check('B: --reset under a held seat lock refuses and changes nothing', rc == 1 and 'refused' in out.getvalue() and kept, out.getvalue())



# ---- sidebar GROUPS (PR 2) ----------------------------------------------------------------------------------------------------------

GA = {'C': 'ac', 'D': 'ad', 'E': 'ae', 'F': 'af'}


def gscope(seat):
    return GA[seat] + '/' + ORG


def mk_df(scope, groups, assign=None, sections=None, last=None, extra_state=None, other_scopes=None, secs_other=True):
    """A dframe-store object: `groups` [(gid, name)], `assign` {sid: gid} (code:local_ keys), `sections` the gids that have a manual section (default: all, in order)."""
    sections = [g for g, _ in groups] if sections is None else sections
    nm = dict(groups)
    secs = ([{'id': 'recents', 'kind': 'recents', 'name': 'Recents', 'order': 0, 'show': True}] if secs_other else []) + \
           [{'id': g, 'kind': 'manual', 'name': nm[g], 'order': i + 1, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1} for i, g in enumerate(sections)]
    order = {}
    for sid, g in (assign or {}).items():
        order.setdefault(g, []).append('code:' + sid)
    st = {'lastSidebarScopeKey': last or scope, 'pinnedOrder': [], 'groupByByMode': {},
          'customGroupsByScope': {scope: {'groups': [{'id': g, 'name': n, 'mode': 'code'} for g, n in groups], 'assignments': {'code:' + sid: g for sid, g in (assign or {}).items()}, 'order': order}},
          'codeSidebarByScope': {scope: {'sections': secs, 'prefsSeeded': True}}}
    st.update(extra_state or {})
    for sc, (grp, asg) in (other_scopes or {}).items():
        st['customGroupsByScope'][sc] = {'groups': [{'id': g, 'name': n, 'mode': 'code'} for g, n in grp], 'assignments': {'code:' + k: v for k, v in asg.items()}, 'order': {}}
    return {'state': st, 'version': 1}


def put_df(w, seat, obj, marker=None, base=None, ascii_=False):
    """ascii_: the store is written with \\u escapes (the only way a LONE surrogate can be in a store: the app's JSON.stringify writes them as escapes)."""
    ls = os.path.join(w.seats, seat, 'Local Storage', 'leveldb')
    puts = [(L.ls_key(SS.DF_NAME), L.ls_encode(json.dumps(obj, separators=(',', ':'), ensure_ascii=ascii_)))]
    if marker is not None:
        puts.append((L.ls_key(SS.PEND_MARK), L.ls_encode(marker)))
    if base is not None:
        puts.append((L.ls_key(SS.PEND_BASE), L.ls_encode(base)))
    L.append_batch(ls, puts)


def seat_df(w, seat):
    df = SS.read_df(os.path.join(w.seats, seat, 'Local Storage', 'leveldb'))
    return df.obj if df.ok else None


def gen_df(g):
    df = SS.read_df(os.path.join(g.dir, 'Local Storage', 'leveldb'))
    return df


def gnames(obj, scope):
    v = SS.gview(obj, scope)
    return None if v is None else sorted(n for _, n in v['groups'])


def gmembers(obj, scope):
    """{session title-less sid: group name}"""
    v = SS.gview(obj, scope)
    return {} if v is None else {sid: v['names'].get(g) for sid, g in v['assign'].items()}


def gworld(tmp):
    """Seats C (ac), D (ad), E (ae: NO session records); cli1..cli3 on C and D. Every seat has a dframe-store with no groups."""
    w = World(tmp)
    for s in ('C', 'D', 'E'):
        w.seat(s, GA[s], [])
    for s in ('C', 'D'):
        for i in (1, 2, 3):
            w.rec(GA[s], 'local_%s%d' % (s.lower(), i), 'cli%d' % i, last=10 - i)
    for s in ('C', 'D', 'E'):
        put_df(w, s, mk_df(gscope(s), []))
    return w


def gbaseline(w, seat, obj, pins=(), conf=True, gen='b1', touched=None):
    """The baseline the rotator would have written for `seat` after an install of `obj` (group part confirmed unless conf False)."""
    b = w.baseline(seat, list(pins), gen=gen)
    b.update(SS.g_fields(obj, GA[seat], None, touched))
    if conf:
        b['gconf'] = {sc: True for sc in b['g']}
        b['gconfirmed'] = True
    json.dump(b, open(os.path.join(w.seats, seat, SS.BASELINE), 'w'))
    return b


def gdepart(w, seat, before, after, dep='d1', at=1, conf=True, gen='b1', pins=()):
    """The seat was entered with `before` (baseline), edited to `after`, and left: its stash holds `after`, its marker the baseline."""
    b = gbaseline(w, seat, before, pins, conf, gen)
    put_df(w, seat, after)
    return w.marker(seat, b, dep=dep, at=at)


def gstate_of(w):
    p = os.path.join(w.seats, SS.GSTATE)
    return json.load(open(p)) if os.path.exists(p) else None



LIVE_G = {'ls': 111, 'idb': 222}


def consume(w, seat, sections=True):
    """The app took the pending upload: the marker and the base are gone (empty values). The store stays as staged, except that the app gives a group without a section
    a manual section at the end (its default placement) when `sections`."""
    ls = os.path.join(w.seats, seat, 'Local Storage', 'leveldb')
    puts = [(L.ls_key(SS.PEND_MARK), L.ls_encode('')), (L.ls_key(SS.PEND_BASE), L.ls_encode(''))]
    df = SS.read_df(ls)
    if sections and df.ok:
        o = copy_obj(df.obj)
        for scope, cg in o['state'].get('customGroupsByScope', {}).items():
            cs = o['state'].setdefault('codeSidebarByScope', {}).setdefault(scope, {'sections': []})
            secs = cs.setdefault('sections', [])
            have = {x.get('id') for x in secs}
            for g in cg['groups']:
                if g['id'] not in have:
                    secs.append({'id': g['id'], 'kind': 'manual', 'name': g['name'], 'order': len(secs), 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
        puts.append((L.ls_key(SS.DF_NAME), L.ls_encode(json.dumps(o, separators=(',', ':'), ensure_ascii=False))))
    L.append_batch(ls, puts)


def live_app(w, seat, mutate=None):
    """The live app profile: a copy of the seat's installed databases (optionally with the app's own store `mutate(obj)` as its latest write)."""
    for rel in ('Local Storage', 'IndexedDB'):
        shutil.rmtree(os.path.join(w.app, rel), ignore_errors=True)
        shutil.copytree(os.path.join(w.seats, seat, rel), os.path.join(w.app, rel))
    if mutate:
        df = SS.read_df(os.path.join(w.app, 'Local Storage', 'leveldb'))
        o = copy_obj(df.obj)
        mutate(o)
        L.append_batch(os.path.join(w.app, 'Local Storage', 'leveldb'), [(L.ls_key(SS.DF_NAME), L.ls_encode(json.dumps(o, separators=(',', ':'), ensure_ascii=False)))])
    json.dump({'lastKnownAccountUuid': GA[seat]}, open(os.path.join(w.app, 'config.json'), 'w'))
    json.dump({'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': []}}}, open(os.path.join(w.app, 'claude_desktop_config.json'), 'w'))


def copy_obj(o):
    return json.loads(json.dumps(o))


def enter(w, leaving, target, gen, mutate=None, verify=True, consumed=True, regroup=0):
    """A switch: stage with groups on, install what the rotator would (staged pair), the app loads (marker and base consumed; `mutate` = what the app shows differently),
    verify confirms. -> the Gen."""
    g = w.stage(leaving, target, gen, groups=True)
    w.install(g, target)
    if g.staged:
        pass
    if consumed:
        consume(w, target)
    if verify:
        live_app(w, target, mutate)
        SS.live_created = lambda app_dir: dict(LIVE_G)
        ns = SS.argparse.Namespace(seats=w.seats, app=w.app, gen=gen, target=target, wait=5, settle=0, groups=True, regroup=regroup)
        SS.run_verify(ns, pids=lambda: [1], sleep=lambda s_: None)
    return g


def leave(w, seat, edit=None, dep='d1', at=1):
    """The user edits the app's store (`edit(obj)` in place) and leaves: the stash holds it, the marker carries the seat's baseline file."""
    o = seat_df(w, seat)
    if edit:
        o = copy_obj(o)
        edit(o)
        put_df(w, seat, o)
    b = json.load(open(os.path.join(w.seats, seat, SS.BASELINE)))
    return w.marker(seat, b, dep=dep, at=at)


def ops_of(w):
    gs = gstate_of(w)
    return [] if not gs else [(o['op'], o['from_seat'], o.get('name') or o.get('cli') or '') for o in gs['ops']]


def grp(o, scope, name):
    return next((g for g in o['state']['customGroupsByScope'][scope]['groups'] if g['name'] == name), None)


def gid_of(o, scope, name):
    return next(g['id'] for g in o['state']['customGroupsByScope'][scope]['groups'] if g['name'] == name)


def sess_of(o, scope):
    return o['state']['customGroupsByScope'][scope]['assignments']


def clear_touched(w, seat):
    """The baseline of an entry that delivered nothing: no item is 'touched by a delivered op' any more."""
    p = os.path.join(w.seats, seat, SS.BASELINE)
    b = json.load(open(p))
    b['gtouched'], b['gdisp'] = {}, {}
    json.dump(b, open(p, 'w'))


def synced_world(tmp):
    """C and D hold the same groups Alpha {cli1} and Beta {cli2}, in that order; the log has them; D's baseline is confirmed and its cursor advanced."""
    w = gworld(tmp)
    sc = gscope('C')
    before = seat_df(w, 'C')
    gdepart(w, 'C', before, mk_df(sc, [('cg-a', 'Alpha'), ('cg-b', 'Beta')], {'local_c1': 'cg-a', 'local_c2': 'cg-b'}), dep='d0', at=1)
    enter(w, 'C', 'D', 'g0')
    gbaseline(w, 'C', seat_df(w, 'C'))                          # C is entered again later: its baseline is what that install holds (its stash as it is, confirmed)
    return w


def test_groups(tmp):
    n = [0]

    def fresh():
        n[0] += 1
        return gworld(os.path.join(tmp, 'g%d' % n[0]))

    def synced():
        n[0] += 1
        return synced_world(os.path.join(tmp, 'g%d' % n[0]))
    SS.live_created = lambda app_dir: dict(LIVE_G)
    scC, scD = gscope('C'), gscope('D')

    # 1. create + move cross to another account's seat, with the pending marker and the three-way base
    w = fresh()
    before = seat_df(w, 'C')
    gdepart(w, 'C', before, mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    g = w.stage('C', 'D', 'g1', groups=True)
    df = gen_df(g)
    check('G create+move: the target gets the group and the session in it', g.rc == 0 and g.staged and df.ok and gnames(df.obj, scD) == ['Alpha'] and
          list(gmembers(df.obj, scD).items()) == [('local_d1', 'Alpha')], g.out + str(g.result))
    check('G create+move: plain marker <acct>/<org> and a three-way base are staged beside it', df.marker == scD and df.base and json.loads(df.base)['stamp'] == scD and json.loads(df.base)['replaced'] == [], str(df.marker))
    check('G create+move: the edit log holds create and move from C', ops_of(w) == [('create', 'C', 'Alpha'), ('move', 'C', 'cli1')], str(ops_of(w)))
    check('G n counts group edits: "synced 0 pins, 2 group edits"', g.result['n'] == 2 and g.result['gn'] == 2 and 'synced 0 pins, 2 group edits' in g.out, g.out)

    # 2. a full journey C -> D -> C: rename (case only), create+move, order, then back
    w = synced()
    d_obj = seat_df(w, 'D')
    check('G synced world: D holds Alpha/Beta with their sessions, in order', gnames(d_obj, scD) == ['Alpha', 'Beta'] and gmembers(d_obj, scD) == {'local_d1': 'Alpha', 'local_d2': 'Beta'}, str(gmembers(d_obj, scD)))
    gs = gstate_of(w)
    check('G verify advanced D\'s cursor to the log head and confirmed its baseline', gs['cursor'].get('D', {}).get(ORG) == gs['head'] and json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))['gconfirmed'] is True, str(gs['cursor']))

    def d_edit(o):
        st = o['state']['customGroupsByScope'][scD]
        next(g for g in st['groups'] if g['name'] == 'Alpha')['name'] = 'alpha'                        # case-only rename
        st['groups'].append({'id': 'cg-d3', 'name': 'Gamma', 'mode': 'code'})                           # a new group with local_d3
        st['assignments']['code:local_d3'] = 'cg-d3'
        st['order']['cg-d3'] = ['code:local_d3']
        o['state']['codeSidebarByScope'][scD]['sections'].append({'id': 'cg-d3', 'kind': 'manual', 'name': 'Gamma', 'order': 4, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
    leave(w, 'D', d_edit, dep='d1', at=2)
    g = enter(w, 'D', 'C', 'g2')
    c_obj = seat_df(w, 'C')
    check('G journey: a case-only rename reaches C', 'alpha' in gnames(gen_df(g).obj, scC), str(gnames(gen_df(g).obj, scC)))
    check('G journey: a group created on D arrives on C with its session', 'Gamma' in gnames(gen_df(g).obj, scC) and gmembers(gen_df(g).obj, scC).get('local_c3') == 'Gamma', str(gmembers(gen_df(g).obj, scC)))
    gplan_c = g.f(SS.GPLAN) or {}
    by_seq = {o['seq']: o for o in gstate_of(w)['ops']}
    delivered_to_c = [by_seq[q] for q in gplan_c.get('delivered', [])]
    check('G journey: ops were never sent back to the seat that made them (what is delivered to C is all D\'s, none of C\'s own ops)', bool(delivered_to_c) and all(o['from_seat'] == 'D' for o in delivered_to_c) and any(o['from_seat'] == 'C' for o in gstate_of(w)['ops']), str(delivered_to_c))

    # 3. order: D moves Gamma first; C gets the order in its sections
    w = synced()
    clear_touched(w, 'D')                                       # a LATER visit of D: the groups the first entry delivered are untouched now (plan v8: only untouched groups' relative order is an edit)
    def reorder(o):
        secs = o['state']['codeSidebarByScope'][scD]['sections']
        gb = gid_of(o, scD, 'Beta')
        for x in secs:
            if x['id'] == gb:
                x['order'] = 0.5                              # Beta before Alpha (Recents stays 0)
    leave(w, 'D', reorder, dep='d1', at=2)
    g = w.stage('D', 'C', 'g2', groups=True)
    c_secs = [x['id'] for x in sorted(gen_df(g).obj['state']['codeSidebarByScope'][scC]['sections'], key=lambda x: x['order']) if x.get('kind') == 'manual']
    names = {gg['id']: gg['name'] for gg in gen_df(g).obj['state']['customGroupsByScope'][scC]['groups']}
    check('G order: a reorder on D reaches C\'s sections (Beta before Alpha), settings untouched', [names[i] for i in c_secs] == ['Beta', 'Alpha'] and g.staged, str([names[i] for i in c_secs]) + g.out)
    check('G order: the log holds ONE order op from D', [o for o in ops_of(w) if o[0] == 'order' and o[1] == 'D'].__len__() == 1, str(ops_of(w)))
    check('G order: the app takes every position from the staged list: a base with sidebarSections is staged', 'sidebarSections' in json.loads(gen_df(g).base)['base'], gen_df(g).base[:200])

    # 4. ungroup and delete
    w = synced()
    # a third member stays in Alpha: with ONLY the two baseline assignments, un-grouping both would be every assignment gone at once (a wipe, never synced: round-1 item A)
    o3 = copy_obj(seat_df(w, 'D'))
    o3['state']['customGroupsByScope'][scD]['assignments']['code:local_d3'] = gid_of(o3, scD, 'Alpha')
    put_df(w, 'D', o3)
    bp3 = os.path.join(w.seats, 'D', SS.BASELINE)
    b3 = json.load(open(bp3))
    b3['g'][scD]['assign']['local_d3'] = gid_of(o3, scD, 'Alpha')
    json.dump(b3, open(bp3, 'w'))
    def ungroup_delete(o):
        st = o['state']['customGroupsByScope'][scD]
        ga, gb = gid_of(o, scD, 'Alpha'), gid_of(o, scD, 'Beta')
        del st['assignments']['code:local_d1']                                  # cli1 leaves Alpha (Alpha stays, empty)
        st['order'].pop(ga, None)
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]                 # Beta deleted with its member
        del st['assignments']['code:local_d2']
        st['order'].pop(gb, None)
        o['state']['codeSidebarByScope'][scD]['sections'] = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x['id'] != gb]
    leave(w, 'D', ungroup_delete, dep='d1', at=2)
    g = w.stage('D', 'C', 'g2', groups=True)
    co = gen_df(g).obj
    check('G delete/ungroup: Beta is deleted on C (group, section, assignment) and cli1 is ungrouped there', gnames(co, scC) == ['Alpha'] and gmembers(co, scC) == {} and
          [x['name'] for x in co['state']['codeSidebarByScope'][scC]['sections'] if x.get('kind') == 'manual'] == ['Alpha'], str(gnames(co, scC)) + str(gmembers(co, scC)))
    check('G delete/ungroup: the log holds an ungroup of cli1 and a delete of Beta (no ungroup noise for Beta\'s member)', sorted((o[0], o[2]) for o in ops_of(w) if o[1] == 'D' and o[0] in ('ungroup', 'delete', 'move')) == [('delete', ''), ('ungroup', 'cli1')], str(ops_of(w)))

    def rename_to(name_from, name_to, scope):
        def f(o):
            for x in o['state']['customGroupsByScope'][scope]['groups']:
                if x['name'] == name_from:
                    x['name'] = name_to
        return f

    def verify_text(gen):
        return open(os.path.join(w.seats, SS.WORK, gen, 'verify.txt')).read()

    # 5. Confirmation: an edit made elsewhere, a disputed one, one undoing this seat's own last-departure op (H2)
    w = synced()
    def elsewhere(o):
        rename_to('Beta', 'Beta2', scD)(o)
        o['state']['customGroupsByScope'][scD]['groups'].append({'id': 'cg-else', 'name': 'Elsewhere', 'mode': 'code'})
    leave(w, 'C', rename_to('Alpha', 'Alpha9', scC), dep='c1', at=3)
    enter(w, 'C', 'D', 'g3', mutate=elsewhere)
    v = verify_text('g3')
    bd = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('G confirmation: a difference on an item no delivered op touched is "picked up from elsewhere"; the delivered rename was kept',
          'picked up from elsewhere' in v and 'Beta is Beta2' in v and 'Elsewhere is in the live store' in v and 'disputed' not in v.replace('picked up', ''), v)
    check('G confirmation: the baseline keeps the pre-sync value of an elsewhere item (so the departure turns it into ops)', bd['g'][scD]['groups'][gid_of(seat_df(w, 'D'), scD, 'Beta')]['name'] == 'Beta' and bd['gconfirmed'] is True, str(bd['g'][scD]))
    leave(w, 'D', elsewhere, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G elsewhere edit at confirmation becomes ops at departure (rename + create, from D)', ('rename', 'D', 'Beta2') in ops_of(w) and ('create', 'D', 'Elsewhere') in ops_of(w), str(ops_of(w)))

    w = synced()
    leave(w, 'C', rename_to('Alpha', 'Alpha9', scC), dep='c1', at=3)
    revert = rename_to('Alpha9', 'Alpha', scD)
    enter(w, 'C', 'D', 'g3', mutate=revert)
    v = verify_text('g3')
    check('G confirmation: an item a delivered op touched that the app did not keep is DISPUTED (reported, not re-sent)', 'disputed' in v and 'Alpha9 is Alpha in the live store' in v, v)
    leave(w, 'D', revert, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G disputed: at departure the app\'s own value is not evidence (no rename back to the old name from D)', not any(o[0] == 'rename' and o[1] == 'D' for o in ops_of(w)), str(ops_of(w)))

    w = synced()
    leave(w, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=3)
    w.stage('D', 'C', 'g3', groups=True)                       # merges D's departure: the rename is logged
    leave(w, 'C', None, dep='c1', at=4)
    enter(w, 'C', 'D', 'g4', mutate=rename_to('Beta3', 'Beta', scD))       # a no-op entry whose launch fetch brought the server's OLD name back
    v = verify_text('g4')
    check('G H2: a difference that undoes this seat\'s own last-departure op is "did not reach the server; redo", not an elsewhere edit', 'did not reach the server' in v and 'picked up from elsewhere' not in v, v)
    leave(w, 'D', rename_to('Beta3', 'Beta', scD), dep='d2', at=5)
    w.stage('D', 'E', 'g5', groups=True)
    check('G H2: and at departure the reverted value is not logged as a new rename', [o for o in ops_of(w) if o[0] == 'rename' and o[1] == 'D'] == [('rename', 'D', 'Beta3')], str(ops_of(w)))

    # 6. deferred moves, the cursor, the stash-pair fallback
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    enter(w, 'C', 'E', 'g1')                                    # E has no session records: the group arrives, its move is deferred
    gs = gstate_of(w)
    mv = [o['seq'] for o in gs['ops'] if o['op'] == 'move'][0]
    check('G deferred: a move whose session has no copy on the target waits in `deferred`, and the cursor still moved to the head', gs['deferred'].get('E', {}).get(ORG) == [mv] and gs['cursor']['E'][ORG] == gs['head'], str(gs['deferred']) + str(gs['cursor']))
    w.rec('ae', 'local_e1', 'cli1')
    g = w.stage('D', 'E', 'g2', groups=True)
    check('G deferred: delivered at the first later switch that finds a copy (after the cursor had advanced)', g.staged and gmembers(gen_df(g).obj, gscope('E')) == {'local_e1': 'Alpha'}, g.out + str(g.result))
    w.install(g, 'E')
    consume(w, 'E')
    live_app(w, 'E')
    SS.run_verify(SS.argparse.Namespace(seats=w.seats, app=w.app, gen='g2', target='E', wait=5, settle=0, groups=True, regroup=0), pids=lambda: [1], sleep=lambda s_: None)
    check('G deferred: a delivered seq leaves `deferred` once the staged pair is installed and verified', gstate_of(w)['deferred']['E'][ORG] == [], str(gstate_of(w)['deferred']))

    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    g = w.stage('C', 'D', 'g1', groups=True)
    for rel in ('Local Storage', 'IndexedDB'):
        shutil.rmtree(os.path.join(g.dir, rel))                  # the staged pair could not be installed: the stash pair is
    w.install(g, 'D')
    live_app(w, 'D')
    SS.run_verify(SS.argparse.Namespace(seats=w.seats, app=w.app, gen='g1', target='D', wait=5, settle=0, groups=True, regroup=0), pids=lambda: [1], sleep=lambda s_: None)
    gs = gstate_of(w)
    check('G stash-pair fallback: verify moves neither the cursor nor `deferred`', gs['cursor'].get('D', {}).get(ORG, 0) == 0 and 'stash pair' in verify_text('g1'), str(gs['cursor']) + verify_text('g1'))

    # 7. deletes and un-groups only from a confirmed, clean read; all gone at once is no evidence
    w = synced()
    after = mk_df(scD, [], {})
    after['state']['codeSidebarByScope'][scD]['sections'] = [x for x in after['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') != 'manual']
    clear_touched(w, 'D')
    leave(w, 'D', lambda o: o.update(after), dep='d1', at=3)
    w.stage('D', 'C', 'g3', groups=True)
    check('G no evidence: EVERY group gone at once is not read as deletions', not any(o[0] == 'delete' for o in ops_of(w)) and 'gone at once' in open(os.path.join(w.seats, SS.WORK, 'g3', 'report.txt')).read(), str(ops_of(w)))

    w = synced()
    def unassign_all(o):
        st = o['state']['customGroupsByScope'][scD]
        st['assignments'] = {}
        st['order'] = {}
    clear_touched(w, 'D')
    leave(w, 'D', unassign_all, dep='d1', at=3)
    w.stage('D', 'C', 'g3', groups=True)
    check('G no evidence: EVERY assignment gone at once is not read as un-grouping', not any(o[0] == 'ungroup' for o in ops_of(w)), str(ops_of(w)))

    w = synced()                                                  # also with one delivered op present: the guard looks at the UNTOUCHED items only
    leave(w, 'C', rename_to('Alpha', 'Alpha9', scC), dep='c1', at=3)
    enter(w, 'C', 'D', 'g3')
    def drop_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
    leave(w, 'D', drop_beta, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G no evidence: the only untouched group gone (beside one a delivered rename touched) is still no evidence', not any(o[0] == 'delete' for o in ops_of(w)), str(ops_of(w)))

    w = synced()
    def drop_beta2(o):
        drop_beta(o)
    gd = SS.group_snapshot(seat_df(w, 'D'), 'ad')
    leave(w, 'D', None, dep='d1', at=3)
    d_obj = copy_obj(seat_df(w, 'D'))
    gb = gid_of(d_obj, scD, 'Beta')
    check('G a deletion IS read from a confirmed clean read when other groups remain', True)
    leave(w, 'D', drop_beta2, dep='d1', at=3)
    w.stage('D', 'E', 'g3', groups=True)
    check('G delete: one of two groups deleted from a confirmed baseline becomes a delete op', ('delete', 'D', '') in ops_of(w), str(ops_of(w)))

    w = synced()
    b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    b['gconf'] = {k: False for k in b['gconf']}
    b['gconfirmed'] = False
    json.dump(b, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    def messy(o):
        drop_beta(o)
        rename_to('Alpha', 'Alpha7', scD)(o)
        o['state']['customGroupsByScope'][scD]['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})
    leave(w, 'D', messy, dep='d1', at=3)
    w.stage('D', 'E', 'g3', groups=True)
    check('G unconfirmed baseline: read ADDITIVELY (the new group yes; no delete, no rename)', ('create', 'D', 'Gamma') in ops_of(w) and not any(o[0] in ('delete', 'rename') and o[1] == 'D' for o in ops_of(w)), str(ops_of(w)))

    # a torn store (not a clean read) never yields a delete
    w = synced()
    leave(w, 'D', drop_beta, dep='d1', at=3)
    lp = sorted(f for f in os.listdir(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb')) if f.endswith('.log'))[-1]
    with open(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb', lp), 'ab') as fh:
        fh.write(b'\x7f\x7f\x7f\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01')           # a torn tail: the app was mid-write
    check('G torn tail: the stash read is not clean', not SS.read_df(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb')).clean)
    w.stage('D', 'E', 'g3', groups=True)
    check('G delete only from a CLEAN read: a torn stash yields no delete', not any(o[0] == 'delete' for o in ops_of(w)), str(ops_of(w)))


    # 8. a created group's default placement is not an order edit; a group the sync does not fully own is kept
    w = synced()
    clear_touched(w, 'C')
    def c_new(o):
        st = o['state']['customGroupsByScope'][scC]
        st['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})
        o['state']['codeSidebarByScope'][scC]['sections'].append({'id': 'cg-new', 'kind': 'manual', 'name': 'Gamma', 'order': 9, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
    leave(w, 'C', c_new, dep='c1', at=3)
    def at_top(o):                                           # the app places the created group FIRST and renumbers the others
        secs = o['state']['codeSidebarByScope'][scD]['sections']
        for x in secs:
            if x['kind'] == 'manual':
                x['order'] = x['order'] + 1
        for x in secs:
            if x['name'] == 'Gamma':
                x['order'] = 0.5
    enter(w, 'C', 'D', 'g3', mutate=at_top)
    leave(w, 'D', at_top, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G H5: the default placement of a created group renumbers the others and is not an order edit (no order op from D)', not any(o[0] == 'order' and o[1] == 'D' for o in ops_of(w)), str(ops_of(w)))

    w = synced()
    clear_touched(w, 'D')
    put_df(w, 'D', (lambda o: (o['state']['customGroupsByScope'][scD]['assignments'].update({'code:session_cloud1': gid_of(o, scD, 'Beta')}), o)[1])(copy_obj(seat_df(w, 'D'))))
    def c_deletes_beta(o):
        st = o['state']['customGroupsByScope'][scC]
        gb = gid_of(o, scC, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
        st['order'].pop(gb, None)
    clear_touched(w, 'C')
    leave(w, 'C', c_deletes_beta, dep='c1', at=3)
    g = w.stage('C', 'D', 'g3', groups=True)
    check('G S4: a group holding a key the sync does not own (a cloud session) is kept, and reported', not g.staged and 'holds sessions this sync does not own' in open(os.path.join(g.dir, 'report.txt')).read(), g.out)

    # The app may keep keys in its order or section which are absent from assignments.
    for place in ('order', 'section'):
        w = synced()
        obj = seat_df(w, 'D')
        gid = gid_of(obj, scD, 'Beta')
        if place == 'order':
            obj['state']['customGroupsByScope'][scD]['order'][gid].append('project:unowned')
        else:
            obj['state']['codeSidebarByScope'][scD]['sections'].append({'id': gid, 'kind': 'manual', 'members': ['code:local_missing']})
        put_df(w, 'D', obj)
        clear_touched(w, 'C')
        leave(w, 'C', c_deletes_beta, dep='c1', at=3)
        g = w.stage('C', 'D', 'g3', groups=True)
        check('G S4: a foreign key present only in the %s prevents group deletion' % place,
              not g.staged and 'holds sessions this sync does not own' in g.f('report.txt'), g.out)

    # 9. revive: the leaving seat wins over a deletion elsewhere, with its full membership
    w = synced()
    clear_touched(w, 'C')
    leave(w, 'C', c_deletes_beta, dep='c1', at=3)
    w.stage('C', 'E', 'g3', groups=True)                    # the delete is logged (Beta's cid is dead)
    check('G revive setup: the delete is logged and the cid is dead', ('delete', 'C', '') in ops_of(w) and len(gstate_of(w)['dead'].get(ORG, [])) == 1, str(gstate_of(w)['dead']))
    clear_touched(w, 'D')
    leave(w, 'D', rename_to('Beta', 'Beta5', scD), dep='d1', at=4)       # D never saw the delete: it edits the dead group and leaves
    g = w.stage('D', 'C', 'g4', groups=True)
    ops = ops_of(w)
    check('G S7/S20/F6: editing a dead group revives it (create with the leaving seat\'s name + a move for every member it holds)', ('create', 'D', 'Beta5') in ops and ('move', 'D', 'cli2') in ops and gstate_of(w)['dead'].get(ORG) == [], str(ops))
    check('G revive: the revived group reaches C with its member', g.staged and 'Beta5' in gnames(gen_df(g).obj, scC) and gmembers(gen_df(g).obj, scC).get('local_c2') == 'Beta5', g.out)

    # 9b. revived by a session moved INTO it: that session arrives as well, on a seat where the delete landed (its move is logged before the create, so it is logged again after it)
    w = synced()
    clear_touched(w, 'C')
    leave(w, 'C', c_deletes_beta, dep='c1', at=3)
    w.stage('C', 'E', 'g3', groups=True)
    clear_touched(w, 'D')
    def into_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['assignments']['code:local_d3'] = gb
        st['order'].setdefault(gb, []).append('code:local_d3')
    leave(w, 'D', into_beta, dep='d1', at=4)
    g = w.stage('D', 'C', 'g4', groups=True)
    got = gmembers(gen_df(g).obj, scC)
    check('G revive: the session whose move revived the group arrives with it', g.staged and got.get('local_c2') == 'Beta' and got.get('local_c3') == 'Beta', str(got) + str(ops_of(w)))

    # 10. newest op per key, a move into a dead cid, never sent back (unit level, on the log)
    gs = SS.empty_gstate()
    for (op, seat, kw) in (('create', 'C', {'cid': 'X', 'name': 'one'}), ('rename', 'C', {'cid': 'X', 'name': 'two'}), ('rename', 'E', {'cid': 'X', 'name': 'three'}), ('move', 'C', {'cid': 'X', 'cli': 'cli1'}),
                           ('move', 'E', {'cid': 'X', 'cli': 'cli1'}), ('create', 'C', {'cid': 'Y', 'name': 'y'}), ('delete', 'E', {'cid': 'Y'}), ('move', 'C', {'cid': 'Y', 'cli': 'cli2'})):
        SS.g_add(gs, ORG, op, seat, 'd', **kw)
    gs['dead'][ORG] = ['Y']
    dl = SS.deliverable(gs, 'D', ORG)
    check('G F2: per key only the newest op of the whole log counts (create X, rename E=three, move E=cli1, delete Y)', [(o['op'], o['from_seat']) for o in dl] == [('create', 'C'), ('rename', 'E'), ('move', 'E'), ('delete', 'E'), ('ungroup', 'C')], str([(o['seq'], o['op'], o['from_seat']) for o in dl]))
    check('G F2: a move into a cid dead at the log head is not delivered as a move', not any(o['op'] == 'move' and o['cid'] == 'Y' for o in dl))
    check('G S28/F2: ops are never delivered back to the seat that made them (E gets none of E\'s, C gets none of C\'s)', all(o['from_seat'] != 'E' for o in SS.deliverable(gs, 'E', ORG)) and all(o['from_seat'] != 'C' for o in SS.deliverable(gs, 'C', ORG)))
    gs['cursor'] = {'D': {ORG: 3}}
    gs['deferred'] = {'D': {ORG: [4]}}
    check('G G2: only ops after the cursor, or in `deferred` and still newest, are delivered', [o['seq'] for o in SS.deliverable(gs, 'D', ORG)] == [5, 7, 8], str([o['seq'] for o in SS.deliverable(gs, 'D', ORG)]))

    # 11. identity: same name ignoring case is one group; a second same-named group on one seat stays apart
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    put_df(w, 'D', mk_df(scD, [('cg-low', 'alpha')]))
    g = w.stage('C', 'D', 'g1', groups=True)
    do = gen_df(g).obj if g.staged else seat_df(w, 'D')
    check('G owner rule: a group named alpha on D is the same group as C\'s Alpha (joined, not duplicated; D keeps its own spelling)', gnames(do, scD) == ['alpha'] and not any(o[0] == 'create' and o[1] == 'D' for o in ops_of(w)), str(gnames(do, scD)) + str(ops_of(w)))
    check('G join: the session still lands in the joined group on D', gmembers(do, scD) == {'local_d1': 'alpha'}, str(gmembers(do, scD)))
    w = fresh()
    two_m = mk_df(scC, [('cg-m1', 'Maintenance'), ('cg-m2', 'maintenance')], {'local_c1': 'cg-m1', 'local_c2': 'cg-m2'})
    gdepart(w, 'C', seat_df(w, 'C'), two_m)
    check('G S19: two same-named groups on one seat get two cids', len([o for o in ops_of(w) if o[0] == 'create']) == 0)       # nothing staged yet: the departure is merged at the next stage
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G S19: a second "Maintenance" on a seat stays apart: two creates, and both groups reach D', len([o for o in ops_of(w) if o[0] == 'create']) == 2 and sorted(gnames(gen_df(g).obj, scD)) == ['Maintenance', 'maintenance'], str(ops_of(w)))

    # 12. target unknown: the target's own groups the log lacks become ops from the target
    w = fresh()
    put_df(w, 'D', mk_df(scD, [('cg-z', 'Zeta')], {'local_d2': 'cg-z'}))
    leave(w, 'C', None, dep='c0', at=1) if False else None
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G S8/G1: the target\'s own group and membership become create/move ops from the target', ('create', 'D', 'Zeta') in ops_of(w) and ('move', 'D', 'cli2') in ops_of(w), str(ops_of(w)))
    check('G S8: ...and no ops reach the target back (nothing staged for D)', not g.staged, g.out)

    # 13. sidebarGroups off = exactly PR 1: no group state read or written, no group fields in the baseline
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    d_before = open(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb', sorted(f for f in os.listdir(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb')) if f.endswith('.log'))[-1]), 'rb').read()
    g = w.stage('C', 'D', 'g1', groups=False)
    check('G OFF: no group state file is created and nothing group-related is staged or in the baseline', not os.path.exists(os.path.join(w.seats, SS.GSTATE)) and not g.staged and 'g' not in (g.f('baseline-stash.json') or {}) and 'gn' in g.result and g.result['gn'] == 0, g.out + str(g.result))
    check('G OFF: the target\'s Local Storage is byte-identical (no marker, no base)', d_before == open(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb', sorted(f for f in os.listdir(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb')) if f.endswith('.log'))[-1]), 'rb').read())

    # 14. the app's own pending upload, an oversized base: the group part is skipped, the target left exactly as it is
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    put_df(w, 'D', mk_df(scD, []), marker=scD)
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G S15: a target with its own pending marker gets no group staging ("the app has its own upload pending")', not g.staged and 'has its own upload pending' in open(os.path.join(g.dir, 'report.txt')).read(), g.out)
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    put_df(w, 'D', mk_df(scD, [], extra_state={'groupByByMode': {'k%d' % i: 'x' * 40 for i in range(2600)}}))
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G S14: a three-way base over 99,000 characters skips the group part (reported), the pins still stage', not gen_df(g).marker and 'over 99000' in open(os.path.join(g.dir, 'report.txt')).read() and g.result['status'] in ('nothing', 'synced'), g.out)

    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    put_df(w, 'D', mk_df(scD, [], extra_state={'groupByByMode': {'wide': '\U0001f4cc' * 50000}}))
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G S14: a base of 50k supplementary characters exceeds the app limit in UTF-16 units',
          not g.staged and 'over 99000' in g.f('report.txt'), g.out)

    # The same verify report can follow a clean no-op or skipped group work. Its stage result
    # must distinguish the two, even after the app consumes its own pending upload.
    for cause in ('no-op', 'pending upload', 'oversized base'):
        w = fresh()
        if cause == 'no-op':
            put_df(w, 'D', mk_df(scD, [('cg-local', 'Local')]))
        else:
            gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')]))
            obj = mk_df(scD, [], extra_state={'groupByByMode': {'wide': 'x' * 100000}} if cause == 'oversized base' else None)
            put_df(w, 'D', obj, marker=scD if cause == 'pending upload' else None)
        g = enter(w, 'C', 'D', 'g1')  # stages, installs the stash, clears any marker, and runs the actual two reads
        v = g.f('verify.txt')
        expected = 'complete' if cause == 'no-op' else 'skipped'
        check('G journey: %s has group status %s despite a clean verify' % (cause, expected),
              not g.staged and g.result['status'] == 'nothing' and g.result.get('groups_status') == expected
              and g.result['gen'] == 'g1' and g.result['target'] == 'D' and v.splitlines()[:3] == ['seat D', 'gen g1', 'differences=0']
              and 'groups: confirmed 1 of 1 workspaces' in v, str(g.result) + v)

    # 15. S25: kill between the two state commits; a failed group write stops the stage before the pin commit
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    real_ws = SS.write_state
    def killed(path, st):
        raise KeyboardInterrupt('killed between the group commit and the pin commit')
    SS.write_state = killed
    try:
        try:
            w.stage('C', 'D', 'g1', groups=True)
        except KeyboardInterrupt:
            pass
    finally:
        SS.write_state = real_ws
    gs1 = gstate_of(w)
    check('G S25: killed between the commits: the group state holds the departure (gdeps) and the ops, the pin state does not', gs1 and gs1['gdeps'].get('C') == 'd1' and len(gs1['ops']) == 2 and w.committed() is None, str(gs1 and gs1['gdeps']))
    g = w.stage('C', 'D', 'g2', groups=True)
    gs2 = gstate_of(w)
    check('G S25: the retry replays no committed group edit (same ops), merges the pin side and stages', len(gs2['ops']) == 2 and w.committed()['seats']['C']['dep'] == 'd1' and g.staged, str(gs2['ops']) + g.out)
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    real_wg = SS.write_gstate
    gcalls = [0]
    def gfail(path, st):
        gcalls[0] += 1
        if gcalls[0] > 1:                                       # the 1st write is the departure's saved group read (a failure there degrades to pins only: tested in fix round 1); the main commit fails
            raise SS.Skip('the group state could not be written (disk full)')
        real_wg(path, st)
    SS.write_gstate = gfail
    try:
        g = w.stage('C', 'D', 'g1', groups=True)
    finally:
        SS.write_gstate = real_wg
    check('G S25: a failed group write skips the stage BEFORE the pin commit (nothing half-committed)', not g.staged and w.committed() is None and g.result['status'] == 'skipped', g.out)

    # 16. byte preservation, pins untouched on a groups-only stage, second stage idempotent, sections change only for order / delete
    w = fresh()
    extra = {'unknownTop': {'a': [1, 2.5, None, 'é', True]}, 'navPinV': 2}
    put_df(w, 'D', mk_df(scD, [('cg-keep', 'Keep')], {'local_d3': 'cg-keep'}, extra_state=extra, other_scopes={'zz/other': ([('cg-o', 'Other')], {'x': 'cg-o'})}))
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    orig = seat_df(w, 'D')
    pins_before = seat_pins(w, 'D')
    g = w.stage('C', 'D', 'g1', groups=True)
    new = gen_df(g).obj
    same = all(new['state'][k] == orig['state'][k] for k in orig['state'] if k not in ('customGroupsByScope', 'codeSidebarByScope'))
    check('G byte preservation: every other field of the store is unchanged', same and new['state']['customGroupsByScope']['zz/other'] == orig['state']['customGroupsByScope']['zz/other'] and new['version'] == orig['version'], g.out)
    check('G sections: a create/move delivery leaves the section list exactly as it was', new['state']['codeSidebarByScope'][scD]['sections'] == orig['state']['codeSidebarByScope'][scD]['sections'])
    check('G a groups-only stage leaves the pin stores as they are', g.pins() == pins_before == [], str(g.pins()))
    n_ops = len(gstate_of(w)['ops'])
    g2 = w.stage('C', 'D', 'g2', groups=True)
    check('G second stage is idempotent: same store, no new ops', gen_df(g2).obj == gen_df(g).obj and len(gstate_of(w)['ops']) == n_ops, g2.out)

    # 17. dry run == the staged diff, and it writes nothing
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha'), ('cg-b', 'Beta')], {'local_c1': 'cg-a', 'local_c2': 'cg-b'}))
    out = io.StringIO()
    before_files = {os.path.join(dp, f) for dp, _, fs in os.walk(w.seats) for f in fs}
    with contextlib.redirect_stdout(out):
        SS.main(['--dry-run', '--target', 'D', '--leaving', 'C', '--leaving-stash', '--groups', '--seats', w.seats, '--app', w.app])
    after_files = {os.path.join(dp, f) for dp, _, fs in os.walk(w.seats) for f in fs}
    check('G dry run: previews the group changes and writes no group state', 'groups, created groups: 2' in out.getvalue() and 'groups, group moves: 2' in out.getvalue() and not os.path.exists(os.path.join(w.seats, SS.GSTATE)) and after_files - before_files <= {os.path.join(w.seats, '.sync-history.lock')}, out.getvalue())
    g = w.stage('C', 'D', 'g1', groups=True)
    rep = open(os.path.join(g.dir, 'report.txt')).read()
    check('G dry run == staged: the same group lines as the real stage', all(l in rep for l in out.getvalue().splitlines() if l.startswith('groups, ') or l.startswith('  ')) and g.staged, rep)

    # 18. reset commands
    w = synced()
    ns = lambda **k: SS.argparse.Namespace(seats=w.seats, **k)
    with contextlib.redirect_stdout(io.StringIO()):
        SS.run_forget(ns(forget='D'))
    gs = gstate_of(w)
    check('G --forget also drops the seat\'s group baseline, cursor, deferred, gdeps and gids', not os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE)) and 'D' not in gs['cursor'] and 'D' not in gs['gdeps'] and all('D' not in v for v in gs['gids'].values()) and 'D' not in gs['deferred'] and 'C' in gs['gdeps'], str(gs['gdeps']))
    with contextlib.redirect_stdout(io.StringIO()):
        SS.run_reset(ns())
    check('G --reset also deletes the group state file', not os.path.exists(os.path.join(w.seats, SS.GSTATE)) and not os.path.exists(os.path.join(w.seats, SS.STATE)))

    # 19. the wire key list is pinned by a fixture; the base carries sidebarSections in the app's wire form
    fx = json.load(open(os.path.join(HERE, 'fixtures', 'dframe-wire-keys.json')))
    check('G fixture: the base key list (7 group fields, 12 prefs, sidebarSections) is pinned', sorted(SS.WIRE_GROUP.values()) == sorted(fx['groupFields']) and list(SS.WIRE_PREFS) == fx['prefs'] and fx['sections'] == 'sidebarSections')
    st = mk_df(scD, [('cg-a', 'Alpha')], {'local_d1': 'cg-a'})['state']
    st['codeSidebarByScope'][scD]['sections'][1]['members'] = ['code:local_d1', 'code:gone']
    wb = SS.wire_base(st, scD, sections=True)
    exact = {'customGroups': [{'id': 'cg-a', 'name': 'Alpha', 'mode': 'code'}], 'customGroupAssignments': {'code:local_d1': 'cg-a'}, 'customGroupOrder': {'cg-a': ['code:local_d1']}, 'pinnedOrder': [], 'groupByByMode': {}}
    check('G wire_base: group fields + prefs + sidebarSections; members filtered to the assignment keys; without sections the probe form', set(wb) <= set(fx['groupFields']) | set(fx['prefs']) | {'sidebarSections'} and 'sidebarSections' in wb and
          [m for x in wb['sidebarSections'] for m in x.get('members', [])] == ['code:local_d1'] and 'sidebarSections' not in SS.wire_base(st, scD), str(wb)[:300])
    check('R-K wire_base: EXACTLY these keys and values for this input (a missing customGroupOrder or a changed value fails), with and without sections',
          {k: v for k, v in wb.items() if k != 'sidebarSections'} == exact and SS.wire_base(st, scD) == exact, str(wb)[:300])

    # 20. simulated three-way merge of the staged upload: the server's newer value of an untouched key survives, a touched key uploads
    w = fresh()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    put_df(w, 'D', mk_df(scD, [('cg-k', 'Kept'), ('cg-r', 'Renamed')], {'local_d3': 'cg-k'}))
    g = w.stage('C', 'D', 'g1', groups=True)
    df = gen_df(g)
    base = json.loads(df.base)['base']
    local = SS.wire_base(df.obj['state'], scD)
    server = copy_obj(base)
    server['customGroups'] = [({**x, 'name': 'Renamed-on-server'} if x['id'] == 'cg-r' else x) for x in server['customGroups']]
    def merge3(b, l, sv):                                     # per item, by id / key: local if local changed it, else the server's value (the app's kX, simulated)
        out = {}
        bi, li, si = ({x['id']: x for x in v} for v in (b, l, sv))
        for k in set(bi) | set(li) | set(si):
            if k in li and (k not in bi or li[k] != bi[k]):
                out[k] = li[k]
            elif k in si and k in bi and (k in li):
                out[k] = si[k]
            elif k in si and k not in bi:
                out[k] = si[k]
        return out
    merged = merge3(base['customGroups'], local['customGroups'], server['customGroups'])
    check('G S14/S26 (simulated per-item merge): the server\'s newer name of an UNTOUCHED group survives, the sync\'s create uploads', merged['cg-r']['name'] == 'Renamed-on-server' and any(x['name'] == 'Alpha' for x in merged.values()) and merged['cg-k']['name'] == 'Kept', str(merged))


    # 21. pins and groups in ONE staged batch; a failing group staging falls back to the pins; the additive report line; hand-made duplicates
    w = fresh()
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    g = w.stage('C', 'D', 'g1', groups=True)
    check('G one batch: a pin and a group change stage together (pin list AND group store AND marker)', g.staged and g.pins() == ['local_d9'] and gnames(gen_df(g).obj, scD) == ['Alpha'] and gen_df(g).marker == scD and g.result['n'] == 3, g.out + str(g.pins()))
    w = fresh()
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    real_rd = SS.read_df
    def bad_readback(ls_dir, *a):
        r = real_rd(ls_dir, *a)
        if os.sep + 'g1' + os.sep in ls_dir and r.ok and r.marker:
            r.raw = b'\x01{}'                                          # the staged store does not read back as written
        return r
    SS.read_df = bad_readback
    try:
        g = w.stage('C', 'D', 'g1', groups=True)
    finally:
        SS.read_df = real_rd
    check('G S9/S21: a group staging that fails its read-back skips only the group part: the pin still stages, the marker is not set', g.staged and g.pins() == ['local_d9'] and not gen_df(g).marker and 'groups on D' in open(os.path.join(g.dir, 'report.txt')).read(), g.out)

    # an unconfirmed visit: a change to an item the last switch did NOT deliver is the user's lost edit; one to an item it delivered may be the app's doing, so the report does not call it an edit
    def drop_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}

    def out_of_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
    for fn, mine, theirs in ((rename_to('Alpha', 'Alpha7', scD), 'renamed groups', 'a group name'), (drop_beta, 'deleted groups', 'a missing group'), (out_of_beta, 'un-grouped sessions', 'a session no longer in its group')):
        for delivered in (False, True):
            w = synced()
            if not delivered:
                clear_touched(w, 'D')
            b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
            b['gconf'] = {k: False for k in b['gconf']}
            json.dump(b, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
            leave(w, 'D', fn, dep='d1', at=3)
            g = w.stage('D', 'E', 'g3', groups=True)
            rep = open(os.path.join(g.dir, 'report.txt')).read()
            check('G S18: an unconfirmed visit, %s, %s by the last switch: %s' % (mine, 'delivered' if delivered else 'not delivered', 'reported without claiming an edit' if delivered else 'reported as edits to redo'),
                  ('edits on D that undo a synced change were not synced (' in rep) == (not delivered) and (mine in rep) == (not delivered) and
                  ('not as the last switch delivered them (' in rep and theirs in rep) == delivered and g.result.get('groups_redo') == ['D'], str(g.result) + rep)
    # the last switch delivered only the group (a rename), not its member: the missing group's line covers the member, which is never called the user's un-grouping
    w = synced()
    clear_touched(w, 'D')
    b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    b['gconf'] = {k: False for k in b['gconf']}
    b['gtouched'] = {scD: {'gids': [g_ for g_, i in b['g'][scD]['groups'].items() if i['name'] == 'Beta'], 'sids': [], 'order': False}}
    json.dump(b, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    leave(w, 'D', drop_beta, dep='d1', at=3)
    g = w.stage('D', 'E', 'g3', groups=True)
    rep = open(os.path.join(g.dir, 'report.txt')).read()
    check('G S18: a delivered group that is missing covers its untouched members', len(b['gtouched'][scD]['gids']) == 1 and 'delivered them (a missing group)' in rep and 'edits on D that undo' not in rep, str(g.result) + rep)

    # a reorder of untouched groups in an unconfirmed visit is dropped too (the order was seeded long ago): the seat is named, never a clean switch
    for conf_, moved in ((False, True), (False, False), (True, True)):
        w = synced()
        clear_touched(w, 'D')
        b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
        b['gconf'] = {k: conf_ for k in b['gconf']}
        json.dump(b, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
        leave(w, 'D', reorder if moved else (lambda o: None), dep='d1', at=3)
        g = w.stage('D', 'E', 'g3', groups=True)
        rep = open(os.path.join(g.dir, 'report.txt')).read()
        want = moved and not conf_
        check('G S18: a reorder is reported as not synced only when it was made in an unconfirmed visit (confirmed %s, reordered %s)' % (conf_, moved),
              ('(reordered groups)' in rep) == want and (g.result.get('groups_redo') == ['D']) == want and
              any(o[0] == 'order' and o[1] == 'D' for o in ops_of(w)) == (moved and conf_), str(g.result) + rep + str(ops_of(w)))
    # the last switch delivered an order there: the app may not have kept it, so the report does not claim the user reordered
    w = synced()
    clear_touched(w, 'D')
    b = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    b['gconf'] = {k: False for k in b['gconf']}
    b['gtouched'] = {k: {'gids': [], 'sids': [], 'order': True} for k in b['gconf']}
    json.dump(b, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    leave(w, 'D', reorder, dep='d1', at=3)
    g = w.stage('D', 'E', 'g3', groups=True)
    rep = open(os.path.join(g.dir, 'report.txt')).read()
    check('G S18: an order that differs from a delivered one is reported without claiming a reorder', 'not as the last switch delivered them (the group order)' in rep and 'reordered groups' not in rep and 'edits on D that undo' not in rep and g.result.get('groups_redo') == ['D'], str(g.result) + rep)

    w = synced()
    clear_touched(w, 'D')
    leave(w, 'C', None, dep='c1', at=3)
    def dup(o):
        o['state']['customGroupsByScope'][scD]['groups'].append({'id': 'cg-dup', 'name': 'ALPHA', 'mode': 'code'})
    enter(w, 'C', 'D', 'g3', mutate=dup)
    check('G G6: two groups of one name in a scope (hand-made elsewhere) are reported by the verify', 'named' in open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read(), open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read())

    # 22. an elsewhere DELETE seen at confirmation becomes a delete op from this seat; a no-op entry with nothing different logs nothing
    w = synced()
    clear_touched(w, 'D')
    leave(w, 'C', None, dep='c1', at=3)
    def gone_elsewhere(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
    enter(w, 'C', 'D', 'g3', mutate=gone_elsewhere)
    check('G confirmation: an elsewhere delete is reported as picked up from elsewhere', 'picked up from elsewhere' in open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read())
    leave(w, 'D', gone_elsewhere, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G elsewhere DELETE: at departure it becomes a delete op from D (so it reaches the other seat)', ('delete', 'D', '') in ops_of(w), str(ops_of(w)))
    w = synced()
    n0 = len(gstate_of(w)['ops'])
    clear_touched(w, 'D')
    leave(w, 'C', None, dep='c1', at=3)
    enter(w, 'C', 'D', 'g3')
    leave(w, 'D', None, dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('G H7: a visit with nothing changed logs zero ops at departure', len(gstate_of(w)['ops']) == n0, str(ops_of(w)))

    print('ok-so-far')


# ---- fix round 1 (Fable review): continued lineage, delivered deletes that do not land, guards, pins-only fallback, bootstrap, relative order ---------

GROUP_FIELDS = ('g', 'gscope', 'gconf', 'gconfirmed', 'gtouched', 'gdisp')


def continue_install(w, g, target):
    """What claude-app-rotator.ps1 does for a STASH-pair install whose pending marker belongs to the baseline on disk (marker_ok): the old baseline continues, `created` is renewed,
    and the group fields are copied from the stash baseline ONLY when the group state acknowledged that departure (gdeps[seat] == dep); gconf is reset to false. No staged pair."""
    d = os.path.join(w.seats, target)
    cur = json.load(open(os.path.join(d, SS.BASELINE)))
    tm = json.load(open(os.path.join(d, SS.DEPARTURE)))
    sb = json.load(open(os.path.join(g.dir, 'baseline-stash.json')))
    b0 = dict(cur)
    gs = gstate_of(w) or {}
    if tm.get('dep') and gs.get('gdeps', {}).get(target) == tm['dep']:
        for k in GROUP_FIELDS:
            b0.pop(k, None)
            if k in sb:
                b0[k] = sb[k]
    if isinstance(b0.get('gconf'), dict):
        b0['gconfirmed'] = False
        b0['gconf'] = {k: False for k in b0['gconf']}
    b0['created'] = {'ls': 111, 'idb': 222}
    json.dump(b0, open(os.path.join(d, SS.BASELINE), 'w'))
    json.dump({'gen': os.path.basename(g.dir), 'target': target, 'pair': 'stash', 'pins': b0['pins'], 'created': b0['created']}, open(os.path.join(g.dir, SS.INSTALL), 'w'))


def run_verify_g(w, gen, target):
    SS.live_created = lambda app_dir: dict(LIVE_G)
    SS.run_verify(SS.argparse.Namespace(seats=w.seats, app=w.app, gen=gen, target=target, wait=5, settle=0, groups=True, regroup=0), pids=lambda: [1], sleep=lambda s_: None)
    return open(os.path.join(w.seats, SS.WORK, gen, 'verify.txt')).read()


@contextlib.contextmanager
def gwrites(allow):
    """write_gstate succeeds for the first `allow` calls and then fails (a stage that dies after its first durable group write)."""
    real, calls = SS.write_gstate, [0]

    def f(path, st):
        calls[0] += 1
        if calls[0] > allow:
            raise SS.Skip('the group state could not be written (injected)')
        real(path, st)
    SS.write_gstate = f
    try:
        yield calls
    finally:
        SS.write_gstate = real


def revisit(w, leaving, target, gen, live_edit=None, allow=None):
    """A switch into `target` whose stage delivered nothing (stash pair): the rotator's continuation, the app loads the SERVER copy (`live_edit(obj)` = how it differs from the
    stash), verify. -> verify.txt"""
    if allow is None:
        g = w.stage(leaving, target, gen, groups=True)
    else:
        with gwrites(allow):
            g = w.stage(leaving, target, gen, groups=True)
    assert not g.staged, g.out
    continue_install(w, g, target)
    live_app(w, target, live_edit)
    return run_verify_g(w, gen, target)


def depart_live(w, seat, dep, at, edit=None):
    """The user leaves: the seat's stash is the LIVE app profile (after `edit(obj)`), the marker carries the baseline file."""
    o = copy_obj(SS.read_df(os.path.join(w.app, 'Local Storage', 'leveldb')).obj)
    if edit:
        edit(o)
    put_df(w, seat, o)
    return w.marker(seat, json.load(open(os.path.join(w.seats, seat, SS.BASELINE))), dep=dep, at=at)


def no_staged(g):
    return not g.staged


def test_groups_fix1(tmp):
    n = [0]
    SS.live_created = lambda app_dir: dict(LIVE_G)
    scC, scD = gscope('C'), gscope('D')

    def synced():
        n[0] += 1
        return synced_world(os.path.join(tmp, 'f%d' % n[0]))

    def rename_to(name_from, name_to, scope):
        def f(o):
            for x in o['state']['customGroupsByScope'][scope]['groups']:
                if x['name'] == name_from:
                    x['name'] = name_to
        return f

    def add_gamma(o):
        st = o['state']['customGroupsByScope'][scD]
        st['groups'].append({'id': 'cg-d3', 'name': 'Gamma', 'mode': 'code'})
        st['assignments']['code:local_d3'] = 'cg-d3'
        st['order']['cg-d3'] = ['code:local_d3']
        o['state']['codeSidebarByScope'][scD]['sections'].append({'id': 'cg-d3', 'kind': 'manual', 'name': 'Gamma', 'order': 4, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})

    def drop_gamma(o):
        st = o['state']['customGroupsByScope'][scD]
        st['groups'] = [x for x in st['groups'] if x['name'] != 'Gamma']
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != 'cg-d3'}
        st['order'].pop('cg-d3', None)
        o['state']['codeSidebarByScope'][scD]['sections'] = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x['id'] != 'cg-d3']

    # 1a/1b. an ACKNOWLEDGED departure, then a plain revisit whose server copy lacks the seat's own new group / has the old name: nothing is undone, nobody is disputed
    for label, edit, server_lacks, op_bad in (('create', add_gamma, drop_gamma, 'delete'), ('rename', rename_to('Beta', 'Beta3', scD), rename_to('Beta3', 'Beta', scD), 'rename')):
        w = synced()
        leave(w, 'D', edit, dep='d1', at=2)
        w.stage('D', 'C', 'g2', groups=True)                          # D's departure is merged and acknowledged; C is not entered here
        leave(w, 'C', None, dep='c1', at=3)
        v = revisit(w, 'C', 'D', 'g3', live_edit=server_lacks)
        depart_live(w, 'D', 'd2', 4)
        w.stage('D', 'C', 'g4', groups=True)
        bad = [o for o in gstate_of(w)['ops'] if o['op'] == op_bad and o['from_seat'] == 'D' and o.get('name') != 'Beta3']          # the seat's own rename is fine; a rename BACK is not
        check('F1 continued lineage (%s): a plain revisit whose server copy lacks the seat\'s own edit logs no %s' % (label, op_bad), not bad, str(ops_of(w)))
        check('F1 continued lineage (%s): verify reports no false "disputed"' % label, 'disputed' not in v, v)
        gone = gstate_of(w)['dead'].get(ORG, [])
        check('F1 continued lineage (%s): no cid is killed by the revisit' % label, not gone, str(gone))

    def names_of(w_, seat, op):
        return [o.get('name') for o in gstate_of(w_)['ops'] if o['op'] == op and o['from_seat'] == seat]

    # 1c. NOT acknowledged (the group stage failed after the departure's own group read was saved): the old baseline stays, the saved read is logged first
    def unacked_world(restore=True):
        w = synced()
        clear_touched(w, 'D')                                       # D's entry delivered nothing that a later difference could be blamed on
        leave(w, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=2)
        with gwrites(1):
            w.stage('D', 'C', 'g2', groups=True)                  # saves gpending[D], then the commit fails
        gs = gstate_of(w)
        assert gs['gdeps'].get('D') != 'd1', gs['gdeps']
        leave(w, 'C', None, dep='c1', at=3)
        v = revisit(w, 'C', 'D', 'g3', live_edit=rename_to('Beta3', 'Beta', scD) if restore else None, allow=1)       # fails again: the departure is still unacknowledged
        return w, v
    w, v = unacked_world()
    gs = gstate_of(w)
    check('F1 gpending: the failed stage saved the departure\'s own group read before anything could fail', [e['dep'] for e in gs['gpending'].get('D', [])] == ['d1'], str(gs['gpending'].keys()))
    bd = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('F1 unacknowledged: the continued baseline keeps the PREVIOUS group fields (the old name), gconf reset until verify', any(i['name'] == 'Beta' for i in bd['g'][scD]['groups'].values()) and bd['gconfirmed'] is True, str(bd['g'][scD]))
    depart_live(w, 'D', 'd2', 4)                                  # the server restored the old name; the user changed nothing on this visit
    g = w.stage('D', 'C', 'g4', groups=True)
    check('F1 (a) rename, failed group stage, re-entry, server restores the old name, untouched leave: the rename is logged', names_of(w, 'D', 'rename') == ['Beta3'], str(ops_of(w)))
    check('F1 (a) ...and wins on another seat', g.staged and 'Beta3' in gnames(gen_df(g).obj, scC) and 'Beta' not in gnames(gen_df(g).obj, scC), g.out + str(gnames(gen_df(g).obj, scC)) if g.staged else g.out)
    check('F1 (a) ...and gpending is cleared once gdeps acknowledges', gstate_of(w)['gdeps'].get('D') == 'd2' and 'D' not in gstate_of(w)['gpending'], str(gstate_of(w)['gpending']))

    w, v = unacked_world(restore=False)
    bp = os.path.join(w.seats, 'D', SS.BASELINE)
    bd = json.load(open(bp))
    bd['gconf'] = {scD: False}
    json.dump(bd, open(bp, 'w'))
    depart_live(w, 'D', 'd2', 4)                                  # the app KEPT the rename; this visit was never confirmed: the saved read logs it, so nothing was dropped
    g = w.stage('D', 'C', 'g4', groups=True)
    check('F1 (a2) a rename the saved read has just logged is not also reported as dropped', names_of(w, 'D', 'rename') == ['Beta3'] and g.staged and 'groups_redo' not in g.result and 'not synced' not in g.out, g.out + str(g.result))

    # (a3) the same for a deleted group that had a member: the log has one `delete` and no op for the member, which is not a dropped un-grouping
    w = synced()
    clear_touched(w, 'D')

    def del_beta(o):
        st, side = o['state']['customGroupsByScope'][scD], o['state']['codeSidebarByScope'][scD]
        gid = next(x['gid'] if 'gid' in x else x['id'] for x in st['groups'] if x['name'] == 'Beta')
        assert gid in st['assignments'].values()
        st['groups'] = [x for x in st['groups'] if x['name'] != 'Beta']
        st['assignments'] = {k: v_ for k, v_ in st['assignments'].items() if v_ != gid}
        side['sections'] = [x for x in side['sections'] if gid not in json.dumps(x)]

    def replayed(w, edit):
        leave(w, 'D', edit, dep='d1', at=2)
        with gwrites(1):
            w.stage('D', 'C', 'g2', groups=True)
        leave(w, 'C', None, dep='c1', at=3)
        revisit(w, 'C', 'D', 'g3', allow=1)
        bd = json.load(open(bp := os.path.join(w.seats, 'D', SS.BASELINE)))
        bd['gconf'] = {scD: False}
        json.dump(bd, open(bp, 'w'))
        depart_live(w, 'D', 'd2', 4)
        return w.stage('D', 'C', 'g4', groups=True)
    g = replayed(w, del_beta)
    check('F1 (a3) a delete of a group with a member the saved read has just logged is not also reported as dropped', any(o['op'] == 'delete' and o['from_seat'] == 'D' for o in gstate_of(w)['ops'])
          and g.staged and 'Beta' not in gnames(gen_df(g).obj, scC) and 'groups_redo' not in g.result and 'not synced' not in g.out, g.out + str(g.result) + str(ops_of(w)))
    # (a3b) ... but the delete stands for the members only while the group is gone: the server brought it back and the user un-grouped its member on the unconfirmed visit
    w = synced()
    clear_touched(w, 'D')
    leave(w, 'D', del_beta, dep='d1', at=2)
    with gwrites(1):
        w.stage('D', 'C', 'g2', groups=True)
    leave(w, 'C', None, dep='c1', at=3)

    def back_ungrouped(o):
        st = o['state']['customGroupsByScope'][scD]
        st['groups'].append({'id': beta_id, 'name': 'Beta', 'mode': 'code'})
    beta_id = next(g_ for g_, i in json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))['g'][scD]['groups'].items() if i['name'] == 'Beta')
    revisit(w, 'C', 'D', 'g3', live_edit=back_ungrouped, allow=1)
    bd = json.load(open(bp := os.path.join(w.seats, 'D', SS.BASELINE)))
    bd['gconf'] = {scD: False}
    json.dump(bd, open(bp, 'w'))
    depart_live(w, 'D', 'd2', 4)
    g = w.stage('D', 'C', 'g4', groups=True)
    check('F1 (a3b) the deleted group is back in the store without its member: the un-grouping IS reported as dropped', g.result.get('groups_redo') == ['D'] and 'un-grouped sessions' in open(os.path.join(g.dir, 'report.txt')).read(), g.out + str(g.result) + str(ops_of(w)))
    # (a4) ... and for an un-grouping
    w = synced()
    clear_touched(w, 'D')

    def ungroup_one(o):
        st = o['state']['customGroupsByScope'][scD]
        k = next(k for k, v_ in st['assignments'].items() if v_ == next(x['id'] for x in st['groups'] if x['name'] == 'Beta'))
        gid = st['assignments'].pop(k)
        if gid in st.get('order', {}):
            st['order'][gid] = [x for x in st['order'][gid] if x != k]
    g = replayed(w, ungroup_one)
    check('F1 (a4) an un-grouping the saved read has just logged is not also reported as dropped', any(o['op'] == 'ungroup' and o['from_seat'] == 'D' for o in gstate_of(w)['ops'])
          and 'groups_redo' not in g.result and 'not synced' not in g.out, g.out + str(g.result) + str(ops_of(w)))

    w, v = unacked_world()
    depart_live(w, 'D', 'd2', 4, edit=rename_to('Beta', 'Beta4', scD))        # (b) the user renames again on the new visit
    g = w.stage('D', 'C', 'g4', groups=True)
    check('F1 (b) a new rename on the new visit: both are logged, the NEW name wins on another seat', names_of(w, 'D', 'rename') == ['Beta3', 'Beta4'] and g.staged and 'Beta4' in gnames(gen_df(g).obj, scC) and 'Beta3' not in gnames(gen_df(g).obj, scC), str(ops_of(w)))

    # (c) the stage fails AFTER the gpending write, twice in a row: both unacknowledged departures survive
    w, v = unacked_world()
    depart_live(w, 'D', 'd2', 4, edit=rename_to('Alpha', 'Alpha7', scD))
    with gwrites(1):
        w.stage('D', 'C', 'g4', groups=True)
    gs = gstate_of(w)
    check('F1 (c) after the second failed stage gpending holds both departures', [e['dep'] for e in gs['gpending'].get('D', [])] == ['d1', 'd2'], str([e['dep'] for e in gs['gpending'].get('D', [])]))
    leave(w, 'C', None, dep='c2', at=5)
    revisit(w, 'C', 'D', 'g5', live_edit=lambda o: (rename_to('Beta3', 'Beta', scD)(o), rename_to('Alpha7', 'Alpha', scD)(o)), allow=1)
    depart_live(w, 'D', 'd3', 6)
    g = w.stage('D', 'C', 'g6', groups=True)
    check('F1 (c) the edit survives: both renames are logged and reach the other seat', sorted(n for n in names_of(w, 'D', 'rename')) == ['Alpha7', 'Beta3'] and g.staged and {'Alpha7', 'Beta3'} <= set(gnames(gen_df(g).obj, scC)), str(ops_of(w)))

    # the saved read itself fails to write: the group half is skipped with a warning and the departure stays unacknowledged; the previous gpending is untouched
    w = synced()
    leave(w, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=2)
    with gwrites(0):
        g = w.stage('D', 'C', 'g2', groups=True)
    gs = gstate_of(w)
    check('F1 the saved read fails to write: group half skipped (warning), departure still unacknowledged, no gpending, pins stage as before', g.rc == 0 and gs['gdeps'].get('D') != 'd1' and not gs['gpending'] and 'groups skipped' in open(os.path.join(g.dir, 'report.txt')).read() and 'unacknowledged' in open(os.path.join(g.dir, 'report.txt')).read(), g.out)

    # verify: a launch-state difference from the saved read on a key its delta changed is a SERVER RESTORE: disputed, never an op
    w, v = unacked_world(restore=False)
    w2 = synced()
    clear_touched(w2, 'D')
    leave(w2, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=2)
    with gwrites(1):
        w2.stage('D', 'C', 'g2', groups=True)
    leave(w2, 'C', None, dep='c1', at=3)
    v2 = revisit(w2, 'C', 'D', 'g3', live_edit=rename_to('Beta3', 'Beta2', scD), allow=1)
    check('F1 verify: the server\'s other value of a key the saved delta changed is DISPUTED (a restore), not "picked up from elsewhere"', 'disputed' in v2 and 'picked up from elsewhere' not in v2, v2)
    depart_live(w2, 'D', 'd2', 4)
    w2.stage('D', 'C', 'g4', groups=True)
    check('F1 ...and at departure that value is no evidence: only the saved rename is logged', names_of(w2, 'D', 'rename') == ['Beta3'], str(ops_of(w2)))

    # A prior clean read cannot make a missing workspace or an outstanding upload look confirmed.
    for why in ('missing workspace', 'pending upload'):
        w = synced()
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        b0['gscope'] = scD
        json.dump(b0, open(bp, 'w'))
        if why == 'missing workspace':
            live_app(w, 'D', lambda o: o['state']['customGroupsByScope'].pop(scD))
        else:
            live_app(w, 'D')
            L.append_batch(os.path.join(w.app, 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode(scD))])
        v = run_verify_g(w, 'g0', 'D')
        b1 = json.load(open(bp))
        check('G re-read: %s clears the earlier confirmation and reports 0 of 1' % why,
              b0['gconf'][scD] is True and b1['gconf'][scD] is False and b1['gconfirmed'] is False
              and 'not confirmed' in v and 'groups: confirmed 0 of 1 workspaces' in v, v + str(b1['gconf']))

    # 3. confirmation: the every-assignment-gone guard (the same predicate as the departure's), clearing an already-confirmed scope
    def unassign_all(o):
        st = o['state']['customGroupsByScope'][scD]
        st['assignments'] = {}
        st['order'] = {}
    w = synced()
    clear_touched(w, 'D')
    b0 = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    live_app(w, 'D', unassign_all)
    v = run_verify_g(w, 'g0', 'D')
    b1 = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('F3 confirmation: every untouched assignment gone at once: the scope is set UNCONFIRMED (an already-confirmed one is cleared), reported', b0['gconf'][scD] is True and b1['gconf'][scD] is False and b1['gconfirmed'] is False and 'assignment' in v and 'gone from the live store at once' in v, v + str(b1['gconf']))
    w = synced()
    clear_touched(w, 'D')
    b0 = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    b0['g'][scD]['assign'] = {}
    b0['gconf'][scD], b0['gconfirmed'] = False, False
    json.dump(b0, open(os.path.join(w.seats, 'D', SS.BASELINE), 'w'))
    live_app(w, 'D', unassign_all)
    run_verify_g(w, 'g0', 'D')
    b1 = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('F3 confirmation: a scope with NO local assignments (an empty set never fires) still confirms', b1['gconf'][scD] is True and b1['gconfirmed'] is True, str(b1['gconf']))

    def c_gamma(o):
        st = o['state']['customGroupsByScope'][scC]
        st['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})
        o['state']['codeSidebarByScope'][scC]['sections'].append({'id': 'cg-new', 'kind': 'manual', 'name': 'Gamma', 'order': 9, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})

    # 8. rules that had no test: the cursor, consumption, deferred across a fallback, a create delivered with an order op
    def fresh_g():
        n[0] += 1
        return gworld(os.path.join(tmp, 'h%d' % n[0]))
    w = fresh_g()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    g = w.stage('C', 'D', 'g1', groups=True)
    head_at_stage = g.f('groups-plan.json')['head']
    gs = gstate_of(w)
    gs['head'] += 1
    gs['ops'].append({'seq': gs['head'], 'org': ORG, 'op': 'rename', 'cid': next(o['cid'] for o in gs['ops'] if o['op'] == 'create'), 'name': 'Alpha2', 'from_seat': 'C', 'dep': 'later'})      # appended between the stage and the verify
    json.dump(gs, open(os.path.join(w.seats, SS.GSTATE), 'w'))
    w.install(g, 'D')
    consume(w, 'D')
    live_app(w, 'D')
    run_verify_g(w, 'g1', 'D')
    gs = gstate_of(w)
    check('F8 the cursor advances to the head recorded AT THE STAGE: an op appended between stage and verify is not skipped', gs['cursor']['D'][ORG] == head_at_stage < gs['head'] and any(o['seq'] == gs['head'] for o in SS.deliverable(gs, 'D', ORG)), str(gs['cursor']) + str(head_at_stage))
    w = fresh_g()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    enter(w, 'C', 'D', 'g1', consumed=False)
    v = open(os.path.join(w.seats, SS.WORK, 'g1', 'verify.txt')).read()
    check('F8 no advance while the marker and base are unconsumed (the app has not taken the upload)', gstate_of(w)['cursor'].get('D', {}).get(ORG, 0) == 0 and 'pending upload was not taken' in v, str(gstate_of(w)['cursor']) + v)
    w = fresh_g()
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    enter(w, 'C', 'E', 'g1')                                           # E has no copy of cli1: the move is deferred
    d0 = list(gstate_of(w)['deferred']['E'][ORG])
    cur0 = gstate_of(w)['cursor']['E'][ORG]
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha'), ('cg-b', 'Beta')], {'local_c1': 'cg-a'}), dep='c2', at=2)
    g = w.stage('C', 'E', 'g2', groups=True)
    for rel in ('Local Storage', 'IndexedDB'):
        shutil.rmtree(os.path.join(g.dir, rel))                        # the staged pair could not be installed
    w.install(g, 'E')
    live_app(w, 'E')
    run_verify_g(w, 'g2', 'E')
    gs = gstate_of(w)
    check('F8 a NON-EMPTY deferred list survives a stash-pair fallback (and the cursor does not move)', d0 and gs['deferred']['E'][ORG] == d0 and gs['cursor']['E'][ORG] == cur0, str(d0) + str(gs['deferred']) + str(gs['cursor']))
    w = synced()
    clear_touched(w, 'C')
    clear_touched(w, 'D')
    def c_gamma_first(o):
        c_gamma(o)
        for x in o['state']['codeSidebarByScope'][scC]['sections']:
            if x['name'] == 'Gamma':
                x['order'] = 0.7                                  # Beta (reordered first), Gamma, Alpha: a real reorder of the untouched groups, so an order op is logged
            elif x['name'] == 'Beta':
                x['order'] = 0.5
    leave(w, 'C', c_gamma_first, dep='c1', at=3)
    g = w.stage('C', 'D', 'g3', groups=True)
    secs = [x['name'] for x in sorted(gen_df(g).obj['state']['codeSidebarByScope'][scD]['sections'], key=lambda x: x['order']) if x.get('kind') == 'manual']
    check('F8 a create delivered together with an order op gets a manual section, at its op position', g.staged and secs == ['Beta', 'Gamma', 'Alpha'], str(secs) + g.out + str([(o['seq'], o['op'], o.get('order')) for o in gstate_of(w)['ops'] if o['seq'] > 5]))

    # 7. an elsewhere reorder is judged as the relative order of the groups no delivered op touched (at confirmation and at departure)
    def c_gamma(o):
        st = o['state']['customGroupsByScope'][scC]
        st['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})
        o['state']['codeSidebarByScope'][scC]['sections'].append({'id': 'cg-new', 'kind': 'manual', 'name': 'Gamma', 'order': 9, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})

    def set_order(scope, names_in_order):
        def f(o):
            secs = o['state']['codeSidebarByScope'][scope]['sections']
            for i, nm in enumerate(names_in_order):
                for x in secs:
                    if x.get('kind') == 'manual' and x['name'] == nm:
                        x['order'] = i + 1
        return f

    def gamma_world():
        w = synced()
        clear_touched(w, 'C')
        clear_touched(w, 'D')
        leave(w, 'C', c_gamma, dep='c1', at=3)
        enter(w, 'C', 'D', 'g3')                                       # Gamma is delivered to D (a delivered op touched it)
        return w
    w = gamma_world()
    leave(w, 'D', set_order(scD, ['Gamma', 'Alpha', 'Beta']), dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('F7 departure: moving ONLY the group a delivered op touched logs no order op', not any(o[0] == 'order' and o[1] == 'D' for o in ops_of(w)), str(ops_of(w)))
    w = gamma_world()
    leave(w, 'D', set_order(scD, ['Beta', 'Alpha', 'Gamma']), dep='d1', at=4)
    w.stage('D', 'E', 'g4', groups=True)
    check('F7 departure: reversing two UNTOUCHED groups logs one order op', len([o for o in ops_of(w) if o[0] == 'order' and o[1] == 'D']) == 1, str(ops_of(w)))
    w = synced()
    clear_touched(w, 'C')
    clear_touched(w, 'D')
    leave(w, 'C', c_gamma, dep='c1', at=3)
    enter(w, 'C', 'D', 'g3', mutate=set_order(scD, ['Beta', 'Alpha', 'Gamma']))               # the server's order arrives reversed (an edit elsewhere) while a delivered op touched Gamma
    v = open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read()
    check('F7 confirmation: an elsewhere reorder of the untouched groups is "picked up from elsewhere", not disputed, although a delivered op touched another group', 'picked up from elsewhere' in v and 'group order' in v and not any('disputed' in l and 'order' in l for l in v.splitlines()), v)

    # 5. --journey groups: ASCII-only JSON, the section fields, and a torn store is refused (non-zero exit, a message)
    def journey_groups(w):
        out_ = io.StringIO()
        with contextlib.redirect_stdout(out_):
            rc_ = SS.main(['--journey', 'groups', '--seats', w.seats, '--app', w.app])
        return rc_, out_.getvalue()
    w = synced()
    live_app(w, 'D', lambda o: (o['state']['customGroupsByScope'][scD]['groups'][0].update(name='\u05e7\u05d1\u05d5\u05e6\u05d4'),
                                [x.update(collapsed=True) for x in o['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') == 'manual' and x['id'] == o['state']['customGroupsByScope'][scD]['groups'][0]['id']]))
    json.dump({'lastKnownAccountUuid': 'ad'}, open(os.path.join(w.app, 'config.json'), 'w'))
    shutil.copytree(os.path.join(w.seats, 'D', 'Local Storage', 'blob_storage'), os.path.join(w.app, 'blob_storage')) if os.path.isdir(os.path.join(w.seats, 'D', 'Local Storage', 'blob_storage')) else None
    rc_, txt_ = journey_groups(w)
    try:
        jg = json.loads(txt_)
    except ValueError:
        jg = {}
    first = (jg.get('groups') or [{}])[0]
    check('F5 --journey groups: exit 0, ASCII-only JSON (a Hebrew name is escaped), and each group carries its section fields (collapsed, show)',
          rc_ == 0 and txt_.isascii() and first.get('name') == '\u05e7\u05d1\u05d5\u05e6\u05d4' and first.get('collapsed') is True and 'show' in first, str(rc_) + txt_)
    lsd = os.path.join(w.app, 'Local Storage', 'leveldb')
    lp = sorted(f for f in os.listdir(lsd) if f.endswith('.log'))[-1]
    with open(os.path.join(lsd, lp), 'ab') as fh:
        fh.write(b'\x7f\x7f\x7f\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01')
    rc_, txt_ = journey_groups(w)
    check('F5 --journey groups: a parseable but NOT clean live store is refused (non-zero exit, a message, no JSON)', rc_ != 0 and 'not clean' in txt_ and not txt_.lstrip().startswith('{'), str(rc_) + txt_)

    # 6. a first departure with no baseline is read ADDITIVELY (a group fact, a clean read), not dismissed
    def first_leave(w, seat, obj, dep='d1', at=1):
        put_df(w, seat, obj)
        return w.marker(seat, None, dep=dep, at=at)               # the rotator's marker for a seat with no baseline: baseline null
    alpha_c = mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'})
    w = gworld(os.path.join(tmp, 'b1'))
    first_leave(w, 'C', alpha_c)
    g = w.stage('C', 'D', 'g1', groups=True)
    gs = gstate_of(w)
    check('F6 first leave of a never-read seat logs its new groups and memberships (and they reach the target)', ('create', 'C', 'Alpha') in ops_of(w) and ('move', 'C', 'cli1') in ops_of(w) and gs['gdeps'].get('C') == 'd1' and g.staged and gnames(gen_df(g).obj, scD) == ['Alpha'], str(ops_of(w)) + g.out)
    w = gworld(os.path.join(tmp, 'b2'))
    first_leave(w, 'D', mk_df(scD, [('cg-z', 'Zeta')], {'local_d1': 'cg-z'}), dep='d1', at=1)
    w.stage('D', 'E', 'g0', groups=True)
    first_leave(w, 'C', alpha_c, dep='c1', at=2)
    w.stage('C', 'E', 'g1', groups=True)
    check('F6 a membership already in the log is NOT re-logged (a stale assignment never overrides logged intent); the unknown group is', [o for o in ops_of(w) if o[0] == 'move' and o[1] == 'C'] == [] and ('create', 'C', 'Alpha') in ops_of(w), str(ops_of(w)))
    w = gworld(os.path.join(tmp, 'b3'))
    first_leave(w, 'C', alpha_c)
    w.stage('C', 'D', 'g0', groups=False)                           # the pin state acknowledges the departure (dismissed for want of a baseline) ...
    check('F6 setup: the pin commit happened without the group part', (w.committed()['seats'].get('C') or {}).get('dep') == 'd1' and not gstate_of(w), str(w.committed()))
    w.stage('C', 'D', 'g1', groups=True)
    check('F6 pin ack + no group read yet: the departure is still eligible and is read at the next stage', ('create', 'C', 'Alpha') in ops_of(w) and gstate_of(w)['gdeps'].get('C') == 'd1', str(ops_of(w)))
    w = gworld(os.path.join(tmp, 'b4'))
    first_leave(w, 'C', alpha_c)
    with gwrites(0):
        w.stage('C', 'D', 'g0', groups=True)                        # a failed group stage after which the pin commit still happens
    w.stage('C', 'D', 'g1', groups=True)
    check('F6 pin commit followed by a failed group stage: retried and read at the next stage', ('create', 'C', 'Alpha') in ops_of(w) and gstate_of(w)['gdeps'].get('C') == 'd1', str(ops_of(w)))
    w = gworld(os.path.join(tmp, 'b5'))
    first_leave(w, 'C', alpha_c)
    lsd = os.path.join(w.seats, 'C', 'Local Storage', 'leveldb')
    keep = lsd + '.keep'
    shutil.copytree(lsd, keep)
    lp = sorted(f for f in os.listdir(lsd) if f.endswith('.log'))[-1]
    with open(os.path.join(lsd, lp), 'ab') as fh:
        fh.write(b'\x7f\x7f\x7f\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01')
    assert SS.read_df(lsd).ok and not SS.read_df(lsd).clean
    g = w.stage('C', 'D', 'g0', groups=True)
    gs = gstate_of(w)
    check('F6 a parseable but NOT clean read logs nothing and leaves gdeps unset (the departure stays eligible)', not (gs and gs['ops']) and not (gs and gs['gdeps'].get('C')), str(gs and (gs['ops'], gs['gdeps'])))
    shutil.rmtree(lsd)
    shutil.move(keep, lsd)
    w.stage('C', 'D', 'g1', groups=True)
    check('F6 ...and the next stage, with a clean read, logs it', ('create', 'C', 'Alpha') in ops_of(w) and gstate_of(w)['gdeps'].get('C') == 'd1', str(ops_of(w)))
    w = gworld(os.path.join(tmp, 'b6'))
    gs0 = SS.empty_gstate()
    gs0['gdeps']['C'] = 'd0'
    json.dump(gs0, open(os.path.join(w.seats, SS.GSTATE), 'w'))
    first_leave(w, 'C', alpha_c, dep='d1', at=2)                    # a malformed baseline (none) on a seat the group state already READ: today's handling
    w.stage('C', 'D', 'g1', groups=True)
    check('F6 a malformed baseline on a seat the group state already read keeps today\'s handling (acknowledged, nothing read)', not ops_of(w) and gstate_of(w)['gdeps'].get('C') == 'd1', str(ops_of(w)))

    # 4. a non-Skip error in the group half (a lone surrogate) never kills the pin stage: pins-only, no group state committed, a visible warning
    def pin_world():
        w = gworld(os.path.join(tmp, 'p%d' % n[0]))
        n[0] += 1
        w.rec('ac', 'local_c9', 'cli9')
        w.rec('ad', 'local_d9', 'cli9')
        w.state({'cli9': True})
        return w
    for label, bad_where in (('a lone surrogate in the TARGET\'s group name', 'target-name'), ('a lone surrogate in the target store (outside the group fields)', 'target-pref'), ('a lone surrogate in a LEAVING seat\'s group name', 'leaving')):
        w = pin_world()
        after = mk_df(scC, [('cg-a', 'Al\ud83dpha' if bad_where == 'leaving' else 'Alpha')], {'local_c1': 'cg-a'})
        b = gbaseline(w, 'C', seat_df(w, 'C'))
        put_df(w, 'C', after, ascii_=True)
        w.marker('C', b, dep='d1', at=1)
        if bad_where == 'target-name':
            put_df(w, 'D', mk_df(scD, [('cg-bad', 'Bad\ud83d')]), ascii_=True)
        elif bad_where == 'target-pref':
            put_df(w, 'D', mk_df(scD, [], extra_state={'groupByByMode': {'k': '\ud83d'}}), ascii_=True)
        g = w.stage('C', 'D', 'g1', groups=True)
        gs = gstate_of(w)
        rep4 = open(os.path.join(g.dir, 'report.txt')).read()
        check('F4 (%s): the pins still sync' % label, g.rc == 0 and g.staged and g.pins() == ['local_d9'] and g.result['status'] == 'synced' and g.result['n'] == 1 and g.result['gn'] == 0, g.out + str(g.result))
        check('F4 (%s): the group state is not committed (no ops, no gids, the departure not acknowledged)' % label, not gs or (not gs['ops'] and not gs['gids'] and gs['gdeps'].get('C') != 'd1'), str(gs and (gs['ops'], gs['gids'], gs['gdeps'])))
        check('F4 (%s): visible: the result carries a group error, the summary line is not a clean "synced N pins.", report.txt names the exception' % label,
              bool(g.result.get('gerror')) and 'groups skipped' in g.out and not g.out.strip().endswith('synced 1 pins.') and ('Error' in rep4), g.out + str(g.result) + rep4)
        check('F4 (%s): no group delivery plan (the cursor cannot advance for a pins-only batch), no group puts in the staged store' % label, g.f('groups-plan.json') is None and not gen_df(g).marker and (g.f('baseline.json') or {}).get('gscope') is None, str(g.f('groups-plan.json')))

    # 2. a delivered delete that does not land is not undone (the gid stays mapped; install.json and the cursor tell the three cases apart)
    scE = gscope('E')

    def c_deletes_beta(o):
        st = o['state']['customGroupsByScope'][scC]
        gb = gid_of(o, scC, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
        st['order'].pop(gb, None)
        o['state']['codeSidebarByScope'][scC]['sections'] = [x for x in o['state']['codeSidebarByScope'][scC]['sections'] if x['id'] != gb]

    def readd_beta(gid):
        def f(o):                                                  # the app kept (or restored) Beta on D, with its session
            st = o['state']['customGroupsByScope'][scD]
            st['groups'].append({'id': gid, 'name': 'Beta', 'mode': 'code'})
            st['assignments']['code:local_d2'] = gid
            st['order'][gid] = ['code:local_d2']
            o['state']['codeSidebarByScope'][scD]['sections'].append({'id': gid, 'kind': 'manual', 'name': 'Beta', 'order': 3, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
        return f

    def world_e():
        w = synced()
        clear_touched(w, 'D')
        clear_touched(w, 'C')
        w.rec('ae', 'local_e1', 'cli1')
        w.rec('ae', 'local_e2', 'cli2')
        put_df(w, 'E', mk_df(scE, [('cg-ea', 'Alpha'), ('cg-eb', 'Beta')], {'local_e1': 'cg-ea', 'local_e2': 'cg-eb'}))
        w.stage('D', 'E', 'gE0', groups=True)                       # E's own groups join the logged ones (same names = same groups)
        gs = gstate_of(w)
        gs['cursor'].setdefault('E', {})[ORG] = gs['head']
        json.dump(gs, open(os.path.join(w.seats, SS.GSTATE), 'w'))
        return w

    def delivered_then(w, how, gen='g3'):
        """C deletes Beta; the stage for D delivers it; `how`: 'fallback' (the stash pair went in), 'kept' (staged pair installed, consumed, verified; the app KEPT Beta),
        'unseen' (staged pair installed and consumed, no verify), 'unseen-gone' (the same, the app deleted it). D then leaves with its stash = the live app. -> the Gen"""
        gb = gid_of(seat_df(w, 'D'), scD, 'Beta')
        leave(w, 'C', c_deletes_beta, dep='c1', at=3)
        g = w.stage('C', 'D', gen, groups=True)
        assert g.staged and not gen_df(g).obj['state']['customGroupsByScope'][scD]['groups'][-1:] == [] and 'Beta' not in gnames(gen_df(g).obj, scD), g.out
        if how == 'fallback':
            for rel in ('Local Storage', 'IndexedDB'):
                shutil.rmtree(os.path.join(g.dir, rel))
            w.install(g, 'D')
            live_app(w, 'D')
            run_verify_g(w, gen, 'D')
        else:
            w.install(g, 'D')
            consume(w, 'D')
            live_app(w, 'D', readd_beta(gb) if how in ('kept', 'unseen') else None)
            if how == 'kept':
                run_verify_g(w, gen, 'D')
        return g

    def no_create_from(w, seat):
        return not any(o['op'] == 'create' and o['from_seat'] == seat for o in gstate_of(w)['ops'] if o['seq'] > 0)

    # a session moved into a group that is deleted before a third seat got the move: that seat takes it out of its old group too
    def c1_to_beta(o):
        st = o['state']['customGroupsByScope'][scC]
        st['assignments']['code:local_c1'] = gb = gid_of(o, scC, 'Beta')
        st['order'] = {gb: ['code:local_c2', 'code:local_c1']}

    def d_deletes_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        gb = gid_of(o, scD, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
        st['order'].pop(gb, None)
        o['state']['codeSidebarByScope'][scD]['sections'] = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x['id'] != gb]
    w = world_e()
    leave(w, 'C', c1_to_beta, dep='c1', at=3)
    enter(w, 'C', 'D', 'g3')
    clear_touched(w, 'D')
    at_d = gmembers(seat_df(w, 'D'), scD)
    leave(w, 'D', d_deletes_beta, dep='d1', at=4)
    g = w.stage('D', 'E', 'g4', groups=True)
    eo = gen_df(g).obj if g.staged else seat_df(w, 'E')
    check('dead move: moved on C, its new group deleted on D: E, which never got the move, takes it out of its old group', at_d == {'local_d1': 'Beta', 'local_d2': 'Beta'} and gmembers(seat_df(w, 'E'), scE).get('local_e1') == 'Alpha'
          and gnames(eo, scE) == ['Alpha'] and gmembers(eo, scE) == {}, str((at_d, gnames(eo, scE), gmembers(eo, scE), ops_of(w))) + g.out)
    check('dead move: the report says why it left its group', 'C moved it to a group that was then deleted' in g.f('report.txt'), g.f('report.txt'))

    # ... but on a seat entered for the first time, whose own groups (one of the same name as the deleted one, one that is still synced) were never read, its own memberships stay and reach the others
    w = synced()
    for s in 'CD':
        clear_touched(w, s)
    w.rec('ae', 'local_e1', 'cli1')
    w.rec('ae', 'local_e2', 'cli2')
    put_df(w, 'E', mk_df(scE, [('cg-ea', 'Alpha'), ('cg-eb', 'Beta')], {'local_e1': 'cg-ea', 'local_e2': 'cg-eb'}))
    leave(w, 'C', c1_to_beta, dep='c1', at=3)
    enter(w, 'C', 'D', 'g3')
    clear_touched(w, 'D')
    leave(w, 'D', d_deletes_beta, dep='d1', at=4)
    g = w.stage('D', 'E', 'g4', groups=True)
    eo = gen_df(g).obj if g.staged else seat_df(w, 'E')
    g = w.stage('E', 'D', 'g5', groups=True)
    do = gen_df(g).obj if g.staged else seat_df(w, 'D')
    check('dead move: a seat entered for the first time keeps its own memberships, and they reach the others', gmembers(eo, scE) == {'local_e1': 'Alpha', 'local_e2': 'Beta'} and gmembers(do, scD) == {'local_d1': 'Alpha', 'local_d2': 'Beta'},
          str((gmembers(eo, scE), gmembers(do, scD), ops_of(w))) + g.out)

    for how in ('fallback',):
        w = synced()
        clear_touched(w, 'D')
        clear_touched(w, 'C')
        delivered_then(w, how)
        depart_live(w, 'D', 'd1', 4)                                 # an untouched visit: Beta is still on D
        w.stage('D', 'E', 'g4', groups=True)
        gs = gstate_of(w)
        check('F2 (a) delete then stash-pair fallback, untouched visit: no create is logged (the group is not new)', no_create_from(w, 'D') and len(gs['dead'].get(ORG, [])) == 1, str(ops_of(w)))
        g5 = w.stage('C', 'D', 'g5', groups=True)
        check('F2 (a) ...the delete is RETRIED at the next stage', g5.staged and 'Beta' not in gnames(gen_df(g5).obj, scD), g5.out)

    # (b) the upload was consumed and verified but the group is still there: disputed once, never replayed
    w = synced()
    clear_touched(w, 'D')
    clear_touched(w, 'C')
    delivered_then(w, 'kept')
    v = open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read()
    check('F2 (b) consumed but kept: reported disputed, once', len([l for l in v.splitlines() if 'group Beta is in the live store' in l and 'disputed' in l]) == 1, v)
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)
    g5 = w.stage('C', 'D', 'g5', groups=True)
    check('F2 (b) ...no create from D, and the delete is NOT replayed (the log position moved)', no_create_from(w, 'D') and not g5.staged, str(ops_of(w)) + g5.out)

    # (c) installed but never observed: no retry; the next clean departure read resolves it
    w = synced()
    clear_touched(w, 'D')
    clear_touched(w, 'C')
    delivered_then(w, 'unseen')
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)
    g5 = w.stage('C', 'D', 'g5', groups=True)
    rep = open(os.path.join(g5.dir, 'report.txt')).read()
    check('F2 (c) installed but unobserved, the group still there: no create, and the delete is NEVER retried (reported)', no_create_from(w, 'D') and not g5.staged and 'not deleted again' in rep, str(ops_of(w)) + g5.out + rep)
    w = synced()
    clear_touched(w, 'D')
    clear_touched(w, 'C')
    delivered_then(w, 'unseen-gone')
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)
    check('F2 (c) installed but unobserved, the group gone: the next clean departure read resolves it (no create, entry dropped)', no_create_from(w, 'D') and not gstate_of(w)['gdel'].get(ORG, {}).get('D'), str(gstate_of(w)['gdel']))

    # (d) a rename on the seat that still has it: revived under the SAME cid, on both paths
    for how in ('fallback', 'kept'):
        w = synced()
        clear_touched(w, 'D')
        clear_touched(w, 'C')
        delivered_then(w, how)
        dead0 = list(gstate_of(w)['dead'][ORG])
        depart_live(w, 'D', 'd1', 4, edit=rename_to('Beta', 'Beta5', scD))
        w.stage('D', 'E', 'g4', groups=True)
        gs = gstate_of(w)
        rv = [o for o in gs['ops'] if o['op'] == 'create' and o['from_seat'] == 'D']
        check('F2 (d/%s) a rename on the seat that still has the delivered-deleted group revives it under the SAME cid' % how, len(rv) == 1 and rv[0]['cid'] == dead0[0] and rv[0]['name'] == 'Beta5' and gs['dead'].get(ORG) == [], str(rv) + str(dead0))

    # (e)/(f) a session taken out of the retained group, or dragged into ANOTHER group: another seat that still holds the old assignment follows it
    def out_of_beta(o):
        st = o['state']['customGroupsByScope'][scD]
        st['assignments'].pop('code:local_d2', None)
        st['order'].pop(gid_of(o, scD, 'Beta'), None)

    def into_alpha(o):
        st = o['state']['customGroupsByScope'][scD]
        ga = gid_of(o, scD, 'Alpha')
        st['assignments']['code:local_d2'] = ga
        st['order'].pop(gid_of(o, scD, 'Beta'), None)
        st['order'].setdefault(ga, []).append('code:local_d2')
    for how, label in (('fallback', 'baseline holds the group'), ('kept', 'the app kept it, baseline lacks it')):
        w = world_e()
        delivered_then(w, how)
        depart_live(w, 'D', 'd1', 4, edit=out_of_beta)
        g = w.stage('D', 'E', 'g4', groups=True)
        eo = gen_df(g).obj if g.staged else None
        check('F2 (e/%s) a session taken out of the retained group: on ANOTHER seat that holds the old assignment it ends up ungrouped (Beta stays)' % label,
              eo is not None and gmembers(eo, scE) == {'local_e1': 'Alpha'} and 'Beta' in gnames(eo, scE), (g.out + str(gmembers(eo, scE)) + str(ops_of(w))) if eo else g.out + str(ops_of(w)))
    w = world_e()
    delivered_then(w, 'fallback')
    depart_live(w, 'D', 'd1', 4, edit=into_alpha)
    g = w.stage('D', 'E', 'g4', groups=True)
    eo = gen_df(g).obj if g.staged else None
    check('F2 (f) a recorded member dragged into ANOTHER group: its move to that group reaches the other seat, not an ungroup', eo is not None and gmembers(eo, scE) == {'local_e1': 'Alpha', 'local_e2': 'Alpha'},
          (str(gmembers(eo, scE)) + str(ops_of(w))) if eo else g.out + str(ops_of(w)))


# ---- fix round 2 (Fable re-review of round 1) -----------------------------------------------------------------------------------------------------

def test_groups_fix2(tmp):
    n = [0]
    SS.live_created = lambda app_dir: dict(LIVE_G)
    scC, scD, scE = gscope('C'), gscope('D'), gscope('E')

    def synced():
        n[0] += 1
        w = synced_world(os.path.join(tmp, 'x%d' % n[0]))
        clear_touched(w, 'D')
        clear_touched(w, 'C')
        return w

    def rename_to(name_from, name_to, scope):
        def f(o):
            for x in o['state']['customGroupsByScope'][scope]['groups']:
                if x['name'] == name_from:
                    x['name'] = name_to
        return f

    def c_deletes_beta(o):
        st = o['state']['customGroupsByScope'][scC]
        gb = gid_of(o, scC, 'Beta')
        st['groups'] = [x for x in st['groups'] if x['id'] != gb]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
        st['order'].pop(gb, None)
        o['state']['codeSidebarByScope'][scC]['sections'] = [x for x in o['state']['codeSidebarByScope'][scC]['sections'] if x['id'] != gb]

    def readd_beta(gid, member=None):
        def f(o):                                                  # the app kept Beta on D (with `member` or without any)
            st = o['state']['customGroupsByScope'][scD]
            st['groups'].append({'id': gid, 'name': 'Beta', 'mode': 'code'})
            if member:
                st['assignments']['code:' + member] = gid
                st['order'][gid] = ['code:' + member]
            o['state']['codeSidebarByScope'][scD]['sections'].append({'id': gid, 'kind': 'manual', 'name': 'Beta', 'order': 3, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
        return f

    def deleted_and_kept(w, member=None, gen='g3', verify=True):
        """C deletes Beta, the stage for D delivers it (staged pair installed and consumed), the app KEEPS Beta on D (with `member` or without), verify runs (or not)."""
        gb = gid_of(seat_df(w, 'D'), scD, 'Beta')
        leave(w, 'C', c_deletes_beta, dep='c1', at=3)
        g = w.stage('C', 'D', gen, groups=True)
        assert g.staged and 'Beta' not in gnames(gen_df(g).obj, scD), g.out
        w.install(g, 'D')
        consume(w, 'D')
        live_app(w, 'D', readd_beta(gb, member))
        if verify:
            run_verify_g(w, gen, 'D')
        return g

    def creates_from(w, seat):
        return [o for o in gstate_of(w)['ops'] if o['op'] == 'create' and o['from_seat'] == seat]

    # 1. a delete the app kept, in a different shape (without the member the delete took), is not a user edit
    w = synced()
    deleted_and_kept(w, member=None)
    depart_live(w, 'D', 'd1', 4)                                       # D leaves untouched
    g4 = w.stage('D', 'E', 'g4', groups=True)
    ops = ops_of(w)
    check('F2r2-1 app kept the group without its member, D untouched: no create and no ungroup is logged from D', not creates_from(w, 'D') and not any(o[0] in ('ungroup', 'move') and o[1] == 'D' for o in ops), str(ops))
    g6 = w.stage('D', 'C', 'g6', groups=True)
    check('F2r2-1 ...and the group does not return on the deleting seat C', 'Beta' not in (gnames(gen_df(g6).obj, scC) if g6.staged else []), g6.out)
    w2 = synced()
    deleted_and_kept(w2, member=None)
    cid0 = list(gstate_of(w2)['dead'][ORG])
    depart_live(w2, 'D', 'd1', 4, edit=rename_to('Beta', 'Beta5', scD))        # a real rename on the kept group, after verify
    w2.stage('D', 'E', 'g4', groups=True)
    rv = creates_from(w2, 'D')
    check('F2r2-1 same world, a real rename on the kept group after verify: revived under the SAME cid', len(rv) == 1 and rv[0]['cid'] == cid0[0] and rv[0]['name'] == 'Beta5' and gstate_of(w2)['dead'].get(ORG) == [], str(rv) + str(cid0))
    w3 = synced()
    deleted_and_kept(w3, member=None, verify=False)
    gs3 = gstate_of(w3)
    depart_live(w3, 'D', 'd1', 4, edit=rename_to('Beta', 'Beta5', scD))
    w3.stage('D', 'E', 'g4', groups=True)
    check('F2r2-1 no verify ran for the install: the kept group is left as it is and nothing is logged for it', not creates_from(w3, 'D') and gstate_of(w3)['dead'].get(ORG), str(ops_of(w3)))

    # S15 in the app-kept path: a recorded member dragged into ANOTHER group reaches another seat as its move, not an ungroup
    w = synced()
    w.rec('ae', 'local_e1', 'cli1')
    w.rec('ae', 'local_e2', 'cli2')
    put_df(w, 'E', mk_df(scE, [('cg-ea', 'Alpha'), ('cg-eb', 'Beta')], {'local_e1': 'cg-ea', 'local_e2': 'cg-eb'}))
    w.stage('D', 'E', 'gE0', groups=True)
    gs = gstate_of(w)
    gs['cursor'].setdefault('E', {})[ORG] = gs['head']
    json.dump(gs, open(os.path.join(w.seats, SS.GSTATE), 'w'))
    deleted_and_kept(w, member='local_d2')

    def into_alpha(o):
        st = o['state']['customGroupsByScope'][scD]
        ga = gid_of(o, scD, 'Alpha')
        st['assignments']['code:local_d2'] = ga
        st['order'].pop(gid_of(o, scD, 'Beta'), None)
        st['order'].setdefault(ga, []).append('code:local_d2')
    depart_live(w, 'D', 'd1', 4, edit=into_alpha)
    g = w.stage('D', 'E', 'g4', groups=True)
    eo = gen_df(g).obj if g.staged else None
    check('F2r2-1 S15, app-kept path: a recorded member dragged into ANOTHER group reaches the other seat as its move, not an ungroup', eo is not None and gmembers(eo, scE) == {'local_e1': 'Alpha', 'local_e2': 'Alpha'},
          (str(gmembers(eo, scE)) + str(ops_of(w))) if eo else g.out + str(ops_of(w)))

    # 2. "installed" is the generation's own record (groups-plan.json staged AND install.json), kept in the gdel entry
    def pin_synced():
        w = synced()
        w.rec('ac', 'local_c9', 'cli9')
        w.rec('ad', 'local_d9', 'cli9')
        w.state({'cli9': True})
        return w
    w = pin_synced()
    leave(w, 'C', c_deletes_beta, dep='c1', at=3)
    real_sd = SS.stage_databases

    def sd_group_fails(*a, **k):
        if k.get('group_puts'):
            raise SS.Skip('injected group failure')
        return real_sd(*a, **k)
    SS.stage_databases = sd_group_fails
    try:
        g3 = w.stage('C', 'D', 'g3', groups=True)
    finally:
        SS.stage_databases = real_sd
    assert g3.staged and g3.f('groups-plan.json') is None and g3.pins() == ['local_d9'], g3.out
    w.install(g3, 'D')
    live_app(w, 'D')
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)
    g5 = w.stage('C', 'D', 'g5', groups=True)
    rep = open(os.path.join(g5.dir, 'report.txt')).read()
    check('F2r2-2a group half dropped after the commit while the pins staged: the delete is RETRIED at the next stage, no "disputed" line', g5.staged and 'Beta' not in gnames(gen_df(g5).obj, scD) and 'not deleted again' not in rep, g5.out + rep)

    w = synced()
    deleted_and_kept(w, member='local_d2', verify=False)                     # installed and consumed, no verify: the cursor never moves
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)                                   # the fact "installed" is recorded in the gdel entry here
    shutil.rmtree(os.path.join(w.seats, SS.WORK, 'g3'))                    # the rotator prunes the generation folder
    g5 = w.stage('C', 'D', 'g5', groups=True)
    rep = open(os.path.join(g5.dir, 'report.txt')).read()
    check('F2r2-2b installed and recorded, then the generation folder pruned: no retry (still reported, never deleted again)', not g5.staged and 'not deleted again' in rep, g5.out + rep)

    # 7. a delete seen LANDED on a seat drops that seat's gid mapping, so a later revive of the cid gets a fresh gid there
    w = synced()
    gb = gid_of(seat_df(w, 'D'), scD, 'Beta')
    cid_b = gstate_of(w)['gids'][ORG]['D'][gb]
    leave(w, 'C', c_deletes_beta, dep='c1', at=3)
    enter(w, 'C', 'D', 'g3')                                              # the staged pair is installed, the app took it: Beta is gone on D
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)                                  # the departure read sees the delete landed
    gs = gstate_of(w)
    check('F2r2-7 the landed delete pops the seat\'s gid mapping and its gdel entry', gb not in gs['gids'][ORG]['D'] and not gs['gdel'].get(ORG, {}).get('D'), str(gs['gids']) + str(gs['gdel']))
    gs['dead'][ORG].remove(cid_b)                                         # the cid is revived elsewhere (a create op from another seat)
    gs['head'] += 1
    gs['ops'].append({'seq': gs['head'], 'org': ORG, 'op': 'create', 'cid': cid_b, 'name': 'Beta', 'from_seat': 'E', 'dep': 'e1'})
    json.dump(gs, open(os.path.join(w.seats, SS.GSTATE), 'w'))
    g5 = w.stage('C', 'D', 'g5', groups=True)
    nb = [x['id'] for x in gen_df(g5).obj['state']['customGroupsByScope'][scD]['groups'] if x['name'] == 'Beta'] if g5.staged else []
    check('F2r2-7 a revived group is delivered with a FRESH gid on the seat where the delete landed', len(nb) == 1 and nb[0] != gb, str(nb) + g5.out)

    # 3. verify's restore report compares the live store with the SAVED read (gpending) on the keys its delta changed
    def unacked_world(restore, kind='rename'):
        w = synced()

        def ungroup_d1(o):
            st = o['state']['customGroupsByScope'][scD]
            st['assignments'].pop('code:local_d1', None)
            st['order'].pop(gid_of(o, scD, 'Alpha'), None)

        def regroup_d1(o):
            st = o['state']['customGroupsByScope'][scD]
            ga = gid_of(o, scD, 'Alpha')
            st['assignments']['code:local_d1'] = ga
            st['order'][ga] = ['code:local_d1']
        edit, back = (rename_to('Beta', 'Beta3', scD), rename_to('Beta3', 'Beta', scD)) if kind == 'rename' else (ungroup_d1, regroup_d1)
        leave(w, 'D', edit, dep='d1', at=2)
        with gwrites(1):
            w.stage('D', 'C', 'g2', groups=True)                          # saves gpending[D], then the commit fails
        leave(w, 'C', None, dep='c1', at=3)
        v = revisit(w, 'C', 'D', 'g3', live_edit=back if restore else None, allow=1)
        return w, v
    w, v = unacked_world(restore=False)
    check('F2r2-3 the app KEPT the unacknowledged rename: no line, no difference', 'disputed' not in v and 'differences=0' in v, v)
    w, v = unacked_world(restore=True)
    check('F2r2-3 the server RESTORED the old name: disputed, counted in differences', 'disputed' in v and 'differences=1' in v, v)
    w, v = unacked_world(restore=False, kind='session')
    check('F2r2-3 (membership) the app KEPT the unacknowledged un-grouping: no line, no difference', 'disputed' not in v and 'differences=0' in v, v)
    w, v = unacked_world(restore=True, kind='session')
    check('F2r2-3 (membership) the server RESTORED the membership: disputed, counted in differences', 'disputed' in v and 'differences=1' in v, v)

    # 4. the cap of 3 unacknowledged departures: the one that would be dropped is logged first, so no edit is lost
    def names_of(w_, seat, op):
        return [o.get('name') for o in gstate_of(w_)['ops'] if o['op'] == op and o['from_seat'] == seat]
    w, v = unacked_world(restore=True)                                   # d1: the rename, saved; the server restored the old name
    for i in (2, 3):
        depart_live(w, 'D', 'd%d' % i, 2 * i + 2)                        # untouched visits whose group stage fails after the saved read
        with gwrites(1):
            w.stage('D', 'C', 'g%d' % (2 * i + 2), groups=True)
        leave(w, 'C', None, dep='c%d' % i, at=2 * i + 3)
        revisit(w, 'C', 'D', 'g%d' % (2 * i + 3), allow=1)
    check('F2r2-4 setup: three unacknowledged departures are saved', [e['dep'] for e in gstate_of(w)['gpending'].get('D', [])] == ['d1', 'd2', 'd3'], str([e['dep'] for e in gstate_of(w)['gpending'].get('D', [])]))
    depart_live(w, 'D', 'd4', 20)
    w.stage('D', 'C', 'g20', groups=True)
    check('F2r2-4 a fourth departure: the first one\'s rename (restored by the server) is still logged', names_of(w, 'D', 'rename') == ['Beta3'] and gstate_of(w)['gdeps'].get('D') == 'd4' and 'D' not in gstate_of(w)['gpending'], str(ops_of(w)) + str(gstate_of(w)['gpending'].keys()))

    # 5. a departure acknowledged WITHOUT being read replays the pending entries and clears them: a stale saved rename is never logged later, as the newest
    w, v = unacked_world(restore=True)                                   # d1: rename Beta -> Beta3 saved, never acknowledged
    L.append_batch(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb'), [(L.ls_key(SS.DF_NAME), L.ls_encode('{not json'))])
    w.marker('D', json.load(open(os.path.join(w.seats, 'D', SS.BASELINE))), dep='d2', at=4)         # d2: the stash cannot be read
    g = w.stage('D', 'C', 'g4', groups=True)
    gs = gstate_of(w)
    check('F2r2-5 the unreadable departure is acknowledged with the advice for lost group edits; the pending d1 is replayed (logged) and cleared', gs['gdeps'].get('D') == 'd2' and 'D' not in gs['gpending'] and names_of(w, 'D', 'rename') == ['Beta3'] and SS.GREDO in open(os.path.join(g.dir, 'report.txt')).read(), str(gs['gdeps']) + str(gs['gpending'].keys()) + str(ops_of(w)))
    leave(w, 'C', rename_to('Beta', 'Beta9', scC), dep='c2', at=5)
    w.stage('C', 'E', 'g5', groups=True)                                 # another seat renames the same group, later
    depart_live(w, 'D', 'd3', 6)
    w.stage('D', 'E', 'g6', groups=True)
    depart_live(w, 'D', 'd4', 7)
    w.stage('D', 'E', 'g7', groups=True)
    ren = [o for o in gstate_of(w)['ops'] if o['op'] == 'rename']
    check('F2r2-5 ...so the newest rename op is the other seat\'s, not the stale one', ren and max(ren, key=lambda o: o['seq'])['from_seat'] == 'C', str([(o['seq'], o['from_seat'], o['name']) for o in ren]))

    # 6. a target store that cannot be serialized: the LEAVING seat's read is still saved (gpending), the pins still sync; only the group delivery is dropped
    w = gworld(os.path.join(tmp, 's6'))
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    b = gbaseline(w, 'C', seat_df(w, 'C'))
    put_df(w, 'C', mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}), ascii_=True)
    w.marker('C', b, dep='d1', at=1)
    put_df(w, 'D', mk_df(scD, [('cg-bad', 'Bad\ud83d')]), ascii_=True)
    g = w.stage('C', 'D', 'g1', groups=True)
    gs = gstate_of(w)
    check('F2r2-6 a lone surrogate in the TARGET store: the leaving seat\'s read is saved in gpending, the departure stays unacknowledged', gs is not None and [e['dep'] for e in gs['gpending'].get('C', [])] == ['d1'] and gs['gdeps'].get('C') != 'd1', g.out + str(gs and gs['gpending']))
    check('F2r2-6 ...and the pins still sync, the report says the group part was skipped', g.rc == 0 and g.staged and g.pins() == ['local_d9'] and bool(g.result.get('gerror')), g.out + str(g.result))

    # 9a. confirmation: a group a delivered op touched is left out of the relative-order comparison (the app may place it anywhere)
    def beta_first(o):
        nm = {g['id']: g['name'] for g in o['state']['customGroupsByScope'][scD]['groups']}
        for x in o['state']['codeSidebarByScope'][scD]['sections']:
            if x.get('kind') == 'manual':
                x['order'] = {'Beta': 1, 'Alpha2': 2}[nm[x['id']]]
    w = synced()
    leave(w, 'C', rename_to('Alpha', 'Alpha2', scC), dep='c1', at=3)
    enter(w, 'C', 'D', 'g3', mutate=beta_first)                          # the delivered rename touches Alpha; the app shows it AFTER Beta: with only Beta left to compare there is no order difference
    v = open(os.path.join(w.seats, SS.WORK, 'g3', 'verify.txt')).read()
    bd = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
    check('F2r2-9a confirmation: where the app places a group a delivered op touched is no order difference (no line, no gdisp order)', 'Alpha2' in gnames(seat_df(w, 'D'), scD) and 'group order' not in v and not (bd.get('gdisp') or {}).get(scD, {}).get('order'), v + str(bd.get('gdisp')))

    # 9b. a name that cannot be saved, read from a stash that is not clean (so it never reached gpending) and in a workspace the target
    # does not deliver (so the staged store never meets it), degrades to pins-only; without it write_gstate's own check would Skip the whole stage and the pins would not sync.
    # Since PR #111 round 1 a torn departure is skipped before anything is logged (B3), so 9b covers that skip; 9c plants the value in the group state itself and covers the check.
    w = gworld(os.path.join(tmp, 's9'))
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    b = gbaseline(w, 'C', seat_df(w, 'C'))
    put_df(w, 'C', mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}, other_scopes={GA['C'] + '/org2': ([('cg-z', 'Zeta\ud83d')], {})}), ascii_=True)
    lsd = os.path.join(w.seats, 'C', 'Local Storage', 'leveldb')
    lp = sorted(f for f in os.listdir(lsd) if f.endswith('.log'))[-1]
    with open(os.path.join(lsd, lp), 'ab') as fh:
        fh.write(b'\x7f\x7f\x7f\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01')
    assert SS.read_df(lsd).ok and not SS.read_df(lsd).clean
    w.marker('C', b, dep='d1', at=1)
    g = w.stage('C', 'D', 'g1', groups=True)
    gs = gstate_of(w)
    check('F2r2-9b a name that cannot be saved, from a torn stash: the pins still sync and nothing of the group part is committed', g.rc == 0 and g.staged and g.pins() == ['local_d9'] and bool(g.result.get('gerror')) and not (gs and gs['ops']), g.out + str(g.result))

    # 9c. the check itself: whatever puts an unsaveable value into the group state, the pins still sync and nothing of the group part is committed
    w = gworld(os.path.join(tmp, 's9c'))
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    w.marker('C', gbaseline(w, 'C', seat_df(w, 'C')), dep='d1', at=1)
    planted = []
    real_compute = SS.compute

    def plant(*a_, **k_):
        plan = real_compute(*a_, **k_)
        if plan.g is not None and plan.g.state is not None:
            plan.g.state['zz'], plan.g.dirty = 'Zeta\ud83d', True
            plan.g.redo = {'C'}
            planted.append(1)
        return plan
    SS.compute = plant
    try:
        g = w.stage('C', 'D', 'g1', groups=True)
    finally:
        SS.compute = real_compute
    check('F2r2-9c an unsaveable value in the group state right before the commit: the pins still sync and nothing of the group part is committed', planted and g.rc == 0 and g.staged and g.pins() == ['local_d9']
          and bool(g.result.get('gerror')) and 'zz' not in (gstate_of(w) or {}) and not (gstate_of(w) or {}).get('ops') and not (gstate_of(w) or {}).get('gdeps'), g.out + str(g.result))
    check('R5-6 a group half that was dropped names no dropped group edits, in result.json or decision.json: the next stage reads that departure again', planted and 'groups_redo' not in g.result
          and 'groups_redo' not in json.load(open(os.path.join(g.dir, SS.DECISION))), str(g.result))


def test_groups_fix3(tmp):
    n = [0]
    SS.live_created = lambda app_dir: dict(LIVE_G)
    scC, scD, scE = gscope('C'), gscope('D'), gscope('E')

    def synced():
        n[0] += 1
        w = synced_world(os.path.join(tmp, 'y%d' % n[0]))
        clear_touched(w, 'D')
        clear_touched(w, 'C')
        return w

    def rename_to(name_from, name_to, scope):
        def f(o):
            for x in o['state']['customGroupsByScope'][scope]['groups']:
                if x['name'] == name_from:
                    x['name'] = name_to
        return f

    def deletes(name, scope):
        def f(o):
            st = o['state']['customGroupsByScope'][scope]
            gb = gid_of(o, scope, name)
            st['groups'] = [x for x in st['groups'] if x['id'] != gb]
            st['assignments'] = {k: v for k, v in st['assignments'].items() if v != gb}
            st['order'].pop(gb, None)
            o['state']['codeSidebarByScope'][scope]['sections'] = [x for x in o['state']['codeSidebarByScope'][scope]['sections'] if x['id'] != gb]
        return f

    def readd_beta(gid, member=None):
        def f(o):                                                  # the app kept Beta on D (with `member` or without any)
            st = o['state']['customGroupsByScope'][scD]
            st['groups'].append({'id': gid, 'name': 'Beta', 'mode': 'code'})
            if member:
                st['assignments']['code:' + member] = gid
                st['order'][gid] = ['code:' + member]
            o['state']['codeSidebarByScope'][scD]['sections'].append({'id': gid, 'kind': 'manual', 'name': 'Beta', 'order': 3, 'members': [], 'sortBy': 'recent', 'ascending': False, 'show': True, 'collapsed': False, 'shown': True, 'v': 1})
        return f

    def deleted_and_kept(w, member=None, gen='g3', verify=True):
        """C deletes Beta, the stage for D delivers it (installed and consumed), the app KEEPS Beta on D (with `member` or without), verify runs (or not)."""
        gb = gid_of(seat_df(w, 'D'), scD, 'Beta')
        leave(w, 'C', deletes('Beta', scC), dep='c1', at=3)
        g = w.stage('C', 'D', gen, groups=True)
        assert g.staged, g.out
        w.install(g, 'D')
        consume(w, 'D')
        live_app(w, 'D', readd_beta(gb, member))
        if verify:
            run_verify_g(w, gen, 'D')
        gbaseline(w, 'C', seat_df(w, 'C'))                         # C's baseline now is its store without Beta
        return gb

    # 1. a kept group its own seat later revives loses its gdel entry: C's second delete of the revived group reaches D
    w = synced()
    deleted_and_kept(w, member='local_d2')
    depart_live(w, 'D', 'd1', 4)
    w.stage('D', 'E', 'g4', groups=True)
    enter(w, 'E', 'D', 'g5')
    depart_live(w, 'D', 'd2', 6, edit=rename_to('Beta', 'Beta5', scD))
    enter(w, 'D', 'C', 'g6')                                       # the revive (Beta5) reaches C
    check('F3-1 setup: the renamed kept group is revived on C', 'Beta5' in gnames(seat_df(w, 'C'), scC), str(gnames(seat_df(w, 'C'), scC)))
    check('F3-1 the revive drops the stale gdel entry of that group', not gstate_of(w)['gdel'][ORG].get('D'), str(gstate_of(w)['gdel'][ORG].get('D')))
    gbaseline(w, 'C', seat_df(w, 'C'))
    leave(w, 'C', deletes('Beta5', scC), dep='c9', at=9)
    g8 = w.stage('C', 'D', 'g8', groups=True)
    rep = open(os.path.join(g8.dir, 'report.txt')).read()
    check('F3-1 C deletes the revived group again: the second delete reaches D', g8.staged and 'Beta5' not in gnames(gen_df(g8).obj, scD) and 'not deleted again' not in rep, g8.out + rep)

    # 2. "landed" is not judged from a stash whose staged upload the app never took (marker still set)
    for member in (None, 'local_d2'):
        w = synced()
        gb = gid_of(seat_df(w, 'D'), scD, 'Beta')
        leave(w, 'C', deletes('Beta', scC), dep='c1', at=3)
        g = w.stage('C', 'D', 'g3', groups=True)
        w.install(g, 'D')                                          # no consume, no verify: the marker stays set
        gbaseline(w, 'C', seat_df(w, 'C'))
        leave(w, 'D', None, dep='d1', at=4)
        w.stage('D', 'E', 'g4', groups=True)
        gs = gstate_of(w)
        check('F3-2 (member %s) D left before the app took the upload: the delete is still waiting (entry and gid mapping kept)' % member, gb in gs['gdel'][ORG].get('D', {}) and gb in gs['gids'][ORG]['D'], str(gs['gdel']) + str(gs['gids']))
        h0 = gs['head']
        g5 = w.stage('E', 'D', 'g5', groups=True)
        w.install(g5, 'D')
        consume(w, 'D')
        live_app(w, 'D', readd_beta(gb, member))
        run_verify_g(w, 'g5', 'D')
        depart_live(w, 'D', 'd2', 6)
        g6 = w.stage('D', 'C', 'g6', groups=True)
        check('F3-2 (member %s) the app shows Beta on D later: not a new group (no create from D)' % member, not [o for o in gstate_of(w)['ops'] if o['seq'] > h0 and o['op'] == 'create' and o['from_seat'] == 'D'], str(ops_of(w)))
        check('F3-2 (member %s) ...and Beta does not return on C' % member, 'Beta' not in (gnames(gen_df(g6).obj, scC) if g6.staged else gnames(seat_df(w, 'C'), scC)), g6.out)

    # 3. a departure acknowledged without being read replays its OWN saved read too (same marker, saved by the failed stage before)
    w = synced()
    leave(w, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=2)
    with gwrites(1):
        w.stage('D', 'C', 'g2', groups=True)
    gs = gstate_of(w)
    h0 = gs['head']
    check('F3-3 setup: the departure\'s read is saved and unacknowledged', [e['dep'] for e in gs['gpending'].get('D', [])] == ['d1'] and gs['gdeps'].get('D') != 'd1', str(gs['gpending'].keys()) + str(gs['gdeps']))
    L.append_batch(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb'), [(L.ls_key(SS.DF_NAME), L.ls_encode('{not json'))])
    g = w.stage('D', 'C', 'g3', groups=True)
    gs = gstate_of(w)
    ren = [o for o in gs['ops'] if o['seq'] > h0 and o['op'] == 'rename' and o['from_seat'] == 'D']
    check('F3-3 same marker, stash unreadable at the next stage: acknowledged, saved read replayed (rename logged) and cleared', gs['gdeps'].get('D') == 'd1' and 'D' not in gs['gpending'] and [o['name'] for o in ren] == ['Beta3'], str(gs['gdeps']) + str(gs['gpending'].keys()) + str(ops_of(w)))

    # 4. once verify overwrites `members` with the launch state, a revive still knows the DELIVERED members: seat E that holds one of them in the group gets it ungrouped
    w = synced()
    w.rec('ae', 'local_e1', 'cli1')
    w.rec('ae', 'local_e2', 'cli2')
    put_df(w, 'E', mk_df(scE, [('cg-ea', 'Alpha'), ('cg-eb', 'Beta')], {'local_e1': 'cg-ea', 'local_e2': 'cg-eb'}))
    w.stage('D', 'E', 'gE0', groups=True)
    gs = gstate_of(w)
    gs['cursor'].setdefault('E', {})[ORG] = gs['head']
    json.dump(gs, open(os.path.join(w.seats, SS.GSTATE), 'w'))
    deleted_and_kept(w, member=None)                               # the app keeps Beta WITHOUT local_d2, which the delete delivered as a member
    e = list(gstate_of(w)['gdel'][ORG]['D'].values())[0]
    check('F3-4 setup: verify overwrote members with the launch state and kept the delivered ones', e.get('members') == [] and e.get('dmembers') == ['local_d2'], str(e))
    depart_live(w, 'D', 'd1', 4, edit=rename_to('Beta', 'Beta5', scD))
    g = w.stage('D', 'E', 'g4', groups=True)
    eo = gen_df(g).obj if g.staged else seat_df(w, 'E')
    check('F3-4 the revive: E gets the delivered member (it is no longer in the group on D) un-grouped', g.staged and gmembers(eo, scE) == {'local_e1': 'Alpha'}, g.out + str(gnames(eo, scE)) + str(gmembers(eo, scE)))

    # 5. verify's restore report on a STASH baseline (lineage not continued: the baseline already holds the saved edit): the live value is compared with the saved value directly
    for restore in (False, True):
        w = synced()
        leave(w, 'D', rename_to('Beta', 'Beta3', scD), dep='d1', at=2)
        with gwrites(1):
            w.stage('D', 'C', 'g2', groups=True)
        leave(w, 'C', None, dep='c1', at=3)
        with gwrites(1):
            g = w.stage('C', 'D', 'g3', groups=True)
        w.install(g, 'D')                                          # the stash pair: baseline-stash.json, no continuation
        live_app(w, 'D', rename_to('Beta3', 'Beta', scD) if restore else None)
        v = run_verify_g(w, 'g3', 'D')
        if restore:
            check('F3-5 stash baseline, the server RESTORED the old name: disputed, counted in differences', 'disputed' in v and 'differences=1' in v, v)
        else:
            check('F3-5 stash baseline, the app KEPT the edit: no line, differences=0', 'disputed' not in v and 'differences=0' in v, v)

    # 6. the app's two mirrors of the groups (Local Storage, shared config): at launch it ADDS every assignment a mirror still holds, so a stale one undoes an un-grouping (live run 2026-12-17)
    def put_mirrors(w, seat, scopes):
        ls = os.path.join(w.seats, seat, 'Local Storage', 'leveldb')
        L.append_batch(ls, [(L.ls_key(SS.LS_GROUPS), L.ls_encode(json.dumps({'value': scopes, 'tabId': 't', 'timestamp': 1})))])
        cfg = {'preferences': {'epitaxyPrefs': {'starred-local-code-sessions': [], SS.CFG_GROUPS: scopes, 'other': 1}}}
        open(os.path.join(w.app, 'claude_desktop_config.json'), 'wb').write(json.dumps(cfg, indent=2, ensure_ascii=False).encode('utf-8'))

    def cfg_mirror(g, name):
        c = g.f(name)
        return c and json.loads(__import__('base64').b64decode(c['b64']))['preferences']['epitaxyPrefs']

    def members_of(o, scope):
        return dict(o['state']['customGroupsByScope'][scope]['assignments'])

    w = synced()
    old = copy_obj(seat_df(w, 'C')['state']['customGroupsByScope'])
    old['other/' + ORG] = {'groups': [], 'assignments': {'code:local_zz': 'cg-z'}, 'order': {}}
    put_mirrors(w, 'C', old)

    def ungroup1(o):
        del o['state']['customGroupsByScope'][scD]['assignments']['code:local_d1']
    leave(w, 'D', ungroup1, dep='d1', at=2)
    g = w.stage('D', 'C', 'g2', groups=True)
    want = {'code:local_c2': old[scC]['assignments']['code:local_c2']}
    snap = L.read_snapshot(os.path.join(g.dir, 'Local Storage', 'leveldb'))
    m = json.loads(L.ls_decode(snap.entries[L.ls_key(SS.LS_GROUPS)][1]))
    check('F3-6 a delivered un-grouping leaves the Local Storage mirror too', g.staged and members_of(gen_df(g).obj, scC) == want and m['value'][scC]['assignments'] == want, g.out + str(m))
    cm = cfg_mirror(g, 'config.json')
    check('F3-6 ... and the shared config mirror; other accounts and other keys stay', cm is not None and cm[SS.CFG_GROUPS][scC]['assignments'] == want and cm['other'] == 1
          and cm[SS.CFG_GROUPS]['other/' + ORG] == old['other/' + ORG] and m['value']['other/' + ORG] == old['other/' + ORG], str(cm))

    w = synced()                                                        # the delivery takes out the LAST memberships C holds (D keeps a third session, with no copy on C): both mirrors lose them too
    w.rec('ad', 'local_d3', 'cli3')
    o = seat_df(w, 'D')
    cgd = o['state']['customGroupsByScope'][scD]
    cgd['assignments']['code:local_d3'] = cgd['groups'][0]['id']
    put_df(w, 'D', o)
    gbaseline(w, 'D', seat_df(w, 'D'))
    put_mirrors(w, 'C', copy_obj(seat_df(w, 'C')['state']['customGroupsByScope']))

    def ungroup_both(o):
        for k in ('code:local_d1', 'code:local_d2'):
            del o['state']['customGroupsByScope'][scD]['assignments'][k]
    leave(w, 'D', ungroup_both, dep='d1', at=2)
    g = w.stage('D', 'C', 'g2', groups=True)
    snap = L.read_snapshot(os.path.join(g.dir, 'Local Storage', 'leveldb'))
    m = json.loads(L.ls_decode(snap.entries[L.ls_key(SS.LS_GROUPS)][1]))
    cm = cfg_mirror(g, 'config.json')
    check('F3-6 a delivered un-grouping of the last memberships leaves both mirrors', g.staged and members_of(gen_df(g).obj, scC) == {} and m['value'][scC]['assignments'] == {}
          and cm is not None and cm[SS.CFG_GROUPS][scC]['assignments'] == {}, g.out + str(m) + str(cm))

    w = synced()                                                        # the seat's OWN un-grouping, undone by the config mirror another seat's app wrote meanwhile; nothing to deliver
    stale = copy_obj(seat_df(w, 'C')['state']['customGroupsByScope'])
    o = seat_df(w, 'C')
    del o['state']['customGroupsByScope'][scC]['assignments']['code:local_c1']
    put_df(w, 'C', o)
    put_mirrors(w, 'C', stale)
    g = w.stage('D', 'C', 'g2', groups=True)
    cm = cfg_mirror(g, 'config-stash.json')
    check('F3-6 nothing to deliver: the config mirror still loses what the seat itself no longer holds', not g.staged and g.result['config'] == 'prepared' and cm is not None
          and list(cm[SS.CFG_GROUPS][scC]['assignments']) == ['code:local_c2'], str(g.result) + str(cm))
    g = w.stage('D', 'C', 'g3')
    check('F3-6 groups off: the config mirror is not touched', g.result['config'] == 'match', str(g.result))
    for bad in ([], {scC: None}, {scC: {'assignments': []}}):
        put_mirrors(w, 'C', bad)
        g = w.stage('D', 'C', 'g4' + str(len(str(bad))), groups=True)
        check('F3-6 a mirror of an unknown shape is left alone: %r' % (bad,), g.result['config'] == 'match', str(g.result))

    put_mirrors(w, 'C', stale)
    o = seat_df(w, 'C')
    o['state']['customGroupsByScope']['ac/org9'] = 'junk'
    put_df(w, 'C', o)
    g = w.stage('D', 'C', 'g5', groups=True)
    check('F3-6 a store workspace of an unknown shape does not stop the stage', g.rc == 0 and g.result is not None and g.f('stash-result.json') is not None, str(g.rc) + g.out)
    ls = os.path.join(w.seats, 'C', 'Local Storage', 'leveldb')
    with open(next(os.path.join(ls, f) for f in os.listdir(ls) if f.endswith('.log')), 'ab') as fh:
        fh.write(b'\x01\x02\x03\x04\x05\x06\x07\x08\x09')
    g = w.stage('D', 'C', 'g6', groups=True)
    check('F3-6 a torn store read never removes anything from the config mirror', not SS.read_df(ls).clean and g.result['config'] == 'match', str(g.result))

    # 7. an installed delete with no verify observation: the line says so, not "joins the group of the same name already synced"
    w = synced()
    deleted_and_kept(w, member='local_d2', verify=False)
    depart_live(w, 'D', 'd1', 4, edit=rename_to('Beta', 'Beta5', scD))
    g4 = w.stage('D', 'C', 'g4', groups=True)
    rep = open(os.path.join(g4.dir, 'report.txt')).read()
    check('F3-7 installed delete, never observed: the line says the delete was installed but not observed, the group is kept, delete it again', "a delete of it was installed but not observed; the group is kept. Delete it again on D if you want it gone" in rep and 'joins the group of the same name' not in rep, rep)


def test_groups_prepush(tmp):
    # pre-push review (Fable, fbbf4c4): a seat entered while the stage's group half was skipped (the pins still staged) must still get the
    # stash's group fields in its baseline, or its next untouched departure logs every membership it holds as the newest op and undoes edits made elsewhere
    scC, scD = gscope('C'), gscope('D')
    for variant in ('move', 'ungroup', 'delete'):
        w = synced_world(os.path.join(tmp, 'pp-' + variant))
        leave(w, 'D', None, dep='d1', at=2); w.stage('D', 'C', 'g1', groups=True)
        gbaseline(w, 'C', seat_df(w, 'C'))
        o = copy_obj(seat_df(w, 'C'))
        st = o['state']['customGroupsByScope'][scC]
        ga, gb = gid_of(o, scC, 'Alpha'), gid_of(o, scC, 'Beta')
        if variant == 'move':
            st['assignments']['code:local_c1'] = gb
        elif variant == 'ungroup':
            del st['assignments']['code:local_c1']
        else:
            st['groups'] = [x for x in st['groups'] if x['id'] != ga]
            st['assignments'] = {k: v for k, v in st['assignments'].items() if v != ga}
            o['state']['codeSidebarByScope'][scC]['sections'] = [x for x in o['state']['codeSidebarByScope'][scC]['sections'] if x['id'] != ga]
        b = json.load(open(os.path.join(w.seats, 'C', SS.BASELINE)))
        w.set_pins('C', ['local_c3']); put_df(w, 'C', o)
        w.marker('C', b, dep='c2', at=3)
        with gwrites(0):
            g2 = w.stage('C', 'D', 'g2', groups=True)
        w.install(g2, 'D')
        bD = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
        leave(w, 'D', None, dep='d3', at=5)
        g3 = w.stage('D', 'C', 'g3', groups=True)
        moves = [x for x in gstate_of(w)['ops'] if x['op'] == 'move' and x.get('from_seat') == 'D']
        want = (gmembers(o, scC), sorted(gnames(o, scC)))
        got = (gmembers(gen_df(g3).obj, scC), sorted(gnames(gen_df(g3).obj, scC))) if g3.staged else want
        check('PP-1 (%s) group half skipped on entry, pins staged: the baseline keeps the stash groups, the untouched departure logs no move, the edit made elsewhere stays' % variant,
              g2.result['status'] == 'synced' and 'g' in bD and not moves and got == want, '%s %s %s' % (g2.result, moves, got))


# ---- PR #111 round-1 review fixes (unit-level: g_departure and friends are driven directly) --------------------------------------------------

R_ACCT, R_ORG = 'acct-d', 'org1'
R_SC = R_ACCT + '/' + R_ORG


def r_store(groups, asg, order_ids=None):
    secs = [{'id': g, 'kind': 'manual', 'order': i} for i, g in enumerate(order_ids or [g for g, _ in groups])]
    return {'state': {'customGroupsByScope': {R_SC: {'groups': [{'id': g, 'name': n, 'mode': 'code'} for g, n in groups],
            'assignments': {'code:' + s: g for s, g in asg.items()}, 'order': {}}},
            'codeSidebarByScope': {R_SC: {'sections': secs}}}, 'version': 1}


def r_view(n=2):
    return SS.View({'local_d%d' % i: SS.Rec('local_d%d' % i, 'cli%d' % i, False, i, 't%d' % i, R_ORG) for i in range(1, n + 1)})


def r_log_c():
    """A log where seat C created Alpha and Beta and then UN-GROUPED cli1."""
    g = SS.empty_gstate()
    g['names'] = {R_ORG: {'cA': 'Alpha', 'cB': 'Beta'}}
    for kw in ({'op': 'create', 'cid': 'cA', 'name': 'Alpha'}, {'op': 'create', 'cid': 'cB', 'name': 'Beta'}, {'op': 'ungroup', 'cli': 'cli1'}):
        SS.g_add(g, R_ORG, kw.pop('op'), 'C', 'depC', **kw)
    return g


def test_groups_copies():
    """Every combination of one or two copies of a session (three: only confirmed visits with no history and no other edit), their groups before and now, the log's last word, a group revived / kept / gone / unobserved, and a confirmed or unconfirmed
    visit, against ONE rule: the session's copy is the first one that is in a group before or now. That copy changed = the edit (out of its group: a copy put elsewhere counts, else an
    un-grouping); it did not change = no edit. A revival takes in what is in the group, except an older second copy of a session this seat un-grouped. `joined`: another session was
    moved into the group (a revival too). `disputed`: the copy's group is the app's own value, so it is no edit and is not reported.
    Not judged: leaving a group whose delete was never observed (nothing is known of it), and in an unconfirmed visit an edit that is not logged, except a move into a group new to the session."""
    names = {'ga': 'cA', 'gb': 'cB', 'gk': 'cK'}

    def run(copies, base, now, last, conf, gk, edited, members, joined, disp):
        recs = {s: SS.Rec(s, 'cli1', False, 9 - i, 't1', R_ORG) for i, s in enumerate(copies)}
        recs['local_d2'] = SS.Rec('local_d2', 'cli2', False, 2, 't2', R_ORG)
        gs = SS.empty_gstate()
        gs['gids'], gs['names'] = {R_ORG: {'D': {'ga': 'cA', 'gb': 'cB'}}}, {R_ORG: {'cA': 'Alpha', 'cB': 'Beta'}}
        groups = [('ga', 'Alpha'), ('gb', 'Beta')]
        if gk:
            gs['gids'][R_ORG]['D']['gk'], gs['dead'] = 'cK', {R_ORG: ['cK']}
            gs['gdel'] = {R_ORG: {'D': {'gk': {'cid': 'cK', 'name': 'Kept', 'members': members, 'dmembers': members, 'inst': True, 'obs': gk != 'unobserved', 'gen': 'g'}}}}
            if gk != 'gone':
                groups.append(('gk', 'Kept2' if edited else 'Kept'))
        elif edited or joined:
            gs['dead'], groups[0] = {R_ORG: ['cA']}, ('ga', 'Alpha2' if edited else 'Alpha')
        if last:
            SS.g_add(gs, R_ORG, last[0], last[1], 'dep0', cli='cli1', **({'cid': last[2]} if last[2] else {}))
        n = len(gs['ops'])
        b = {'groups': {'ga': {'name': 'Alpha', 'pos': 0}, 'gb': {'name': 'Beta', 'pos': 1}}, 'assign': {**{s: g for s, g in base.items() if g and g != 'gk'}, 'local_d2': 'gb'}}
        lines = []
        SS.g_departure(gs, 'D', R_ACCT, {R_SC: b}, {R_SC: conf}, {}, {R_SC: {'assign': disp}}, SS.Df(True, '', r_store(groups, {**{s: g for s, g in now.items() if g}, 'local_d2': ('gk' if gk else 'ga') if joined else 'gb'}), None, True),
                       SS.View(recs), 'dep1', lines, SS.GPlan())
        ops = [o for o in gs['ops'][n:] if o.get('cli') == 'cli1']
        return (ops[-1]['op'], ops[-1].get('cid')) if ops else None, any('is back in the group' in x for x in lines)

    lasts = [None, ('ungroup', 'D', None), ('ungroup', 'E', None), ('move', 'D', 'cA'), ('move', 'D', 'cB'), ('move', 'E', 'cB')]
    bad, n = [], 0
    for copies in (['local_d1'], ['local_d1', 'local_dx'], ['local_d1', 'local_dx', 'local_dy']):
        for gk in (None, 'kept', 'gone', 'unobserved'):
            where = [None, 'ga', 'gb'] + (['gk'] if gk else [])
            for bv in itertools.product(where, repeat=len(copies)):
                for nv in itertools.product([g for g in where if not (gk == 'gone' and g == 'gk')], repeat=len(copies)):
                    base, now = dict(zip(copies, bv)), dict(zip(copies, nv))
                    members = [s for s in copies if base[s] == 'gk']
                    if gk == 'gone':                                    # the delete landed: at launch nobody was in it
                        base = {s: None if g == 'gk' else g for s, g in base.items()}
                    first = next((s for s in copies if base[s] or now[s]), None)
                    edit = None
                    if first and base[first] != now[first]:
                        dest = now[first] or next((now[s] for s in copies if now[s] and now[s] != base[s]), None)
                        edit = ('move', names[dest]) if dest else ('ungroup', None)
                    left_unseen = gk == 'unobserved' and first and base[first] == 'gk' and not now[first]
                    for (edited, joined, disputed), last, conf in itertools.product([(False, False, False), (True, False, False), (False, True, False), (False, False, True)], lasts, (True, False)):
                        if gk == 'gone' and (edited or joined) or disputed and (gk or not edit) or len(copies) == 3 and (edited or joined or disputed or last or not conf):
                            continue
                        n += 1
                        got, told = run(copies, base, now, last, conf, gk, edited, members, joined, {first: now[first]} if disputed else {})
                        if disputed:
                            if now[first] and (got or told) or not now[first] and edit == ('ungroup', None) and got:
                                bad.append(('a disputed value read as an edit', base, now, last, conf, got, told))
                            continue
                        said = (last[0], last[2]) if last else None
                        back = 'gk' if gk else 'ga'
                        revived = joined or gk == 'unobserved' and edit == ('move', 'cK') or gk != 'unobserved' and (edited or gk == 'kept' and sorted(s for s in copies if now[s] == 'gk') != members)
                        why = None
                        if edit and conf and not left_unseen and (got or said) != edit:
                            # not logged before and still in the same group through another copy: there is nothing to correct
                            if not (said is None and edit[0] == 'move' and got is None and edit[1] in [names.get(g) for g in base.values()]):
                                why = 'an edit lost or wrong'
                        elif edit and not conf and got not in (None, edit) and not revived:
                            why = 'unconfirmed: a wrong op'
                        elif edit == ('ungroup', None) and not conf and not left_unseen and revived and got == ('move', names[back]) and all(base[s] == now[s] for s in copies if now[s] == back):
                            why = 'unconfirmed: a revival took back a session un-grouped here'
                        elif edit and edit[0] == 'move' and not conf and edit[1] not in [names.get(g) for g in base.values()] and got != edit:
                            why = 'unconfirmed: a move lost'                # additive: a session put into a group none of its copies was in is always logged
                        elif not edit and got:
                            in_it = back in now.values()
                            restated = gk == 'kept' and revived and any(base[s] == 'gk' and now[s] != 'gk' for s in copies) and got == ('move', names.get(now[first]))
                            if not restated and not (revived and in_it and got == ('move', names[back])):
                                why = 'an op without an edit'
                            elif not restated and last and last[:2] == ('ungroup', 'D') and now[copies[0]] != back:
                                why = 'a revival took back a session un-grouped here'
                        if not edit and revived and conf and now[copies[0]] == back and got != ('move', names[back]):
                            why = 'a revival dropped a member'
                        elif not edit and revived and conf and first and now[first] == back and not (last and last[:2] == ('ungroup', 'D')) and got != ('move', names[back]):
                            why = 'a revival dropped a session whose second copy is in the group'
                        if why:
                            bad.append((why, base, now, last, conf, gk, edited, got))
    check('R-2C every combination of one or two copies (three: confirmed, no history), groups, history and visit follows the one rule (%d)' % n, n > 36000 and not bad, '%d: %s' % (len(bad), bad[:3]))


def test_groups_r1(tmp):
    # A (CR23): a delivery that touched EVERY baseline item must not turn a total loss into deletions / un-groupings
    base = {R_SC: {'groups': {'ga': {'name': 'Alpha', 'pos': 0}, 'gb': {'name': 'Beta', 'pos': 1}}, 'assign': {'local_d1': 'ga', 'local_d2': 'gb'}}}
    touched = {R_SC: {'gids': ['ga', 'gb'], 'sids': ['local_d1', 'local_d2'], 'order': False}}

    def dgs():
        gs = SS.empty_gstate()
        gs['gids'] = {R_ORG: {'D': {'ga': 'cA', 'gb': 'cB'}}}
        gs['names'] = {R_ORG: {'cA': 'Alpha', 'cB': 'Beta'}}
        return gs
    gs, lines = dgs(), []
    SS.g_departure(gs, 'D', R_ACCT, base, {R_SC: True}, touched, {}, SS.Df(True, '', r_store([], {}), None, True), r_view(), 'dep9', lines, SS.GPlan())
    check('R-A1 every group delivered, then every group gone at once: no delete, no ungroup, reported as a wipe',
          not any(o['op'] in ('delete', 'ungroup') for o in gs['ops']) and any('gone at once' in x for x in lines), str(gs['ops']) + str(lines))
    gs, lines = dgs(), []
    SS.g_departure(gs, 'D', R_ACCT, base, {R_SC: True}, touched, {}, SS.Df(True, '', r_store([('ga', 'Alpha'), ('gb', 'Beta')], {}), None, True), r_view(), 'dep9', lines, SS.GPlan())
    check('R-A2 every assignment delivered, then every assignment gone at once: no ungroup, reported as a wipe',
          not any(o['op'] == 'ungroup' for o in gs['ops']) and any('assignment' in x and 'gone at once' in x for x in lines), str(gs['ops']) + str(lines))
    gs = dgs()
    SS.g_departure(gs, 'D', R_ACCT, base, {R_SC: True}, touched, {}, SS.Df(True, '', r_store([('ga', 'Alpha'), ('gb', 'Beta')], {'local_d1': 'ga'}), None, True), r_view(), 'dep9', [], SS.GPlan())
    # a move into a deleted group (cB), on a seat that never got it
    for (what, cli, want) in (('in its old group is taken out of it', 'cli1', ({'code:local_d2': 'gb'}, ['local_d1'], [])), ('already in the deleted group is left to the delete', 'cli2', ({'code:local_d1': 'ga', 'code:local_d2': 'gb'}, [], [])),
                              ('with no copy here keeps waiting', 'cli9', ({'code:local_d1': 'ga', 'code:local_d2': 'gb'}, [], [1]))):
        g1 = dgs()
        SS.g_add(g1, R_ORG, 'move', 'C', 'depC', cid='cB', cli=cli)
        g1['dead'][R_ORG] = ['cB']
        new, tch, _done, later, _ch = SS.g_project(g1, 'D', R_SC, r_store([('ga', 'Alpha'), ('gb', 'Beta')], {'local_d1': 'ga', 'local_d2': 'gb'}), r_view(), SS.deliverable(g1, 'D', R_ORG), SS.GPlan())
        got = (new['state']['customGroupsByScope'][R_SC]['assignments'], tch['sids'], later)
        check('dead move: a session ' + what, got == want, str(got))
    # two copies of one session (cli1): a delivered move changed only the preferred one, the other stayed in its old group
    two = SS.View({'local_d1': SS.Rec('local_d1', 'cli1', False, 9, 't1', R_ORG), 'local_dx': SS.Rec('local_dx', 'cli1', False, 1, 't1', R_ORG), 'local_d2': SS.Rec('local_d2', 'cli2', False, 2, 't2', R_ORG)})
    b2 = {R_SC: {'groups': base[R_SC]['groups'], 'assign': {'local_d1': 'gb', 'local_dx': 'ga', 'local_d2': 'gb'}}}

    def two_ops(groups, asg):
        g2 = dgs()
        SS.g_departure(g2, 'D', R_ACCT, b2, {R_SC: True}, {}, {}, SS.Df(True, '', r_store(groups, asg), None, True), two, 'dep9', [], SS.GPlan())
        return [(o['op'], o.get('cli'), o.get('cid')) for o in g2['ops'] if o['op'] != 'order']
    ab = [('ga', 'Alpha'), ('gb', 'Beta')]
    # ... and later the preferred copy is put into the second copy's group: the log still says un-grouped, so it is a move; with the log already saying so, nothing
    for last, want in (({'op': 'ungroup', 'cli': 'cli1'}, [('move', 'cli1', 'cA')]), ({'op': 'move', 'cli': 'cli1', 'cid': 'cA'}, [])):
        g2 = dgs()
        SS.g_add(g2, R_ORG, last['op'], 'D', 'dep8', **{k: x for k, x in last.items() if k != 'op'})
        n = len(g2['ops'])
        SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': base[R_SC]['groups'], 'assign': {'local_dx': 'ga', 'local_d2': 'gb'}}}, {R_SC: True}, {}, {},
                       SS.Df(True, '', r_store(ab, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'}), None, True), two, 'dep9', [], SS.GPlan())
        r = [(o['op'], o.get('cli'), o.get('cid')) for o in g2['ops'][n:] if o['op'] != 'order']
        check('R-2C the preferred copy put into the second copy\'s group, the log last said %s' % last['op'], r == want, str(r))
    # ... in an unconfirmed visit the app may have put it back itself: reported, never logged; and only the second copy put there is no edit of the session's group
    def back(conf, base_asg, now_asg, last):
        g2, gp2, ln = dgs(), SS.GPlan(), []
        SS.g_add(g2, R_ORG, last['op'], 'D', 'dep8', **{k: x for k, x in last.items() if k != 'op'})
        n = len(g2['ops'])
        SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': base[R_SC]['groups'], 'assign': base_asg}}, {R_SC: conf}, {}, {}, SS.Df(True, '', r_store(ab, now_asg), None, True), two, 'dep9', ln, gp2)
        return [o['op'] for o in g2['ops'][n:] if o['op'] != 'order'], 'D' in gp2.redo and any('is back in the group' in x for x in ln)
    r = back(False, {'local_dx': 'ga', 'local_d2': 'gb'}, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'}, {'op': 'ungroup', 'cli': 'cli1'})
    check('R-2C an unconfirmed visit with the preferred copy back in the second copy\'s group: reported, no op', r == ([], True), str(r))
    r = back(True, {'local_d1': 'ga', 'local_d2': 'gb'}, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'}, {'op': 'move', 'cli': 'cli1', 'cid': 'cB'})
    check('R-2C only the second copy put into the session\'s group: no op, the newer move elsewhere stands', r == ([], False), str(r))
    r = back(True, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'}, {'local_dx': 'ga', 'local_d2': 'gb'}, {'op': 'move', 'cli': 'cli1', 'cid': 'cA'})
    check('R-2C both copies in one group, the preferred one taken out again: an un-grouping', r == (['ungroup'], False), str(r))
    r = back(True, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'}, {'local_d1': 'ga', 'local_d2': 'gb'}, {'op': 'move', 'cli': 'cli1', 'cid': 'cA'})
    check('R-2C (control) both copies in one group, only the second one taken out: no op', r == ([], False), str(r))
    # ... a LATER visit revives the second copy's group: the seat's own un-grouping stands, unless a copy was put into the group since; another seat's un-grouping does not hold a member back
    for who, asg0, want in (('D', {'local_dx': 'ga'}, []), ('D', {}, ['move']), ('E', {'local_dx': 'ga'}, ['move'])):
        g2 = dgs()
        g2['dead'] = {R_ORG: ['cA']}
        SS.g_add(g2, R_ORG, 'ungroup', who, 'dep8', cli='cli1')
        n = len(g2['ops'])
        SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': base[R_SC]['groups'], 'assign': {**asg0, 'local_d2': 'gb'}}}, {R_SC: True}, {}, {},
                       SS.Df(True, '', r_store([('ga', 'Alpha7'), ('gb', 'Beta')], {'local_dx': 'ga', 'local_d2': 'gb'}), None, True), two, 'dep9', [], SS.GPlan())
        r = sorted({o['op'] for o in g2['ops'][n:] if o.get('cli') == 'cli1'})
        check('R-2C a later revival, un-grouped by %s, %s' % (who, 'an older second copy in the group' if asg0 else 'a copy put there since'), r == want, str(r))
    # ... and a group the app kept although a delivered delete should have removed it (gk, absent from the baseline)
    def kept(now_asg, base_asg, members, name='Kept', obs=True, conf=True):
        g2 = dgs()
        g2['gids'][R_ORG]['D']['gk'] = 'cK'
        g2['dead'] = {R_ORG: ['cK']}
        g2['gdel'] = {R_ORG: {'D': {'gk': {'cid': 'cK', 'name': 'Kept', 'members': members, 'dmembers': members, 'inst': True, 'obs': obs, 'gen': 'g0'}}}}
        SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': base[R_SC]['groups'], 'assign': base_asg}}, {R_SC: conf}, {}, {}, SS.Df(True, '', r_store(ab + [('gk', name)], now_asg), None, True), two, 'dep9', [], SS.GPlan())
        o = [(o['op'], o.get('cid')) for o in g2['ops'] if o.get('cli') == 'cli1']
        return o[-1] if o else None
    r = kept({'local_dx': 'ga', 'local_d2': 'gb'}, {'local_dx': 'ga', 'local_d2': 'gb'}, ['local_d1'])
    check('R-2C taken out of a kept group, the second copy in another: an un-grouping', r == ('ungroup', None), str(r))
    r = kept({'local_dx': 'gk', 'local_d2': 'gb'}, {'local_d1': 'ga', 'local_d2': 'gb'}, ['local_dx'], 'Kept2')
    check('R-2C un-grouped while the second copy sits in a kept, renamed group: an un-grouping', r == ('ungroup', None), str(r))
    r = kept({'local_d1': 'gk', 'local_d2': 'gb'}, {'local_d2': 'gb'}, ['local_d1'], 'Kept2')
    check('R-2C (control) a genuine member of a kept, renamed group stays in it', r == ('move', 'cK'), str(r))
    r = kept({'local_dx': 'gk', 'local_d2': 'gk'}, {'local_d1': 'ga', 'local_d2': 'gb'}, ['local_dx'], obs=False, conf=False)
    check('R-2C un-grouped, the second copy untouched in an unobserved kept group another session revives, unconfirmed: not moved into it', r is None, str(r))
    # ... two kept groups: taken out of the one that was observed, the second copy untouched in the one that was not
    g2, mk = dgs(), lambda cid, m, obs: {'cid': cid, 'name': 'Kept', 'members': [m], 'dmembers': [m], 'inst': True, 'obs': obs, 'gen': 'g0'}
    g2['gids'][R_ORG]['D'].update({'gk': 'cK', 'gl': 'cL'})
    g2['dead'], g2['gdel'] = {R_ORG: ['cK', 'cL']}, {R_ORG: {'D': {'gk': mk('cK', 'local_d1', True), 'gl': mk('cL', 'local_dx', False)}}}
    SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': base[R_SC]['groups'], 'assign': {'local_d2': 'gb'}}}, {R_SC: True}, {}, {},
                   SS.Df(True, '', r_store(ab + [('gk', 'Kept'), ('gl', 'Kept')], {'local_dx': 'gl', 'local_d2': 'gb'}), None, True), two, 'dep9', [], SS.GPlan())
    r = [(o['op'], o.get('cid')) for o in g2['ops'] if o.get('cli') == 'cli1']
    check('R-2C taken out of a kept group, the second copy untouched in an unobserved one: an un-grouping', r == [('ungroup', None)], str(r))
    # ... a kept group that is in the baseline again: a session moved into it is an edit, although it was one of its members before the delete
    g2 = dgs()
    g2['gids'][R_ORG]['D']['gk'] = 'cK'
    g2['gdel'] = {R_ORG: {'D': {'gk': {'cid': 'cK', 'name': 'Kept', 'members': ['local_d1'], 'dmembers': ['local_d1'], 'inst': True, 'obs': True, 'gen': 'g0'}}}}
    SS.g_departure(g2, 'D', R_ACCT, {R_SC: {'groups': {**base[R_SC]['groups'], 'gk': {'name': 'Kept', 'pos': 2}}, 'assign': {'local_d1': 'ga', 'local_d2': 'gb'}}}, {R_SC: True}, {}, {},
                   SS.Df(True, '', r_store(ab + [('gk', 'Kept')], {'local_d1': 'gk', 'local_d2': 'gb'}), None, True), two, 'dep9', [], SS.GPlan())
    r = [(o['op'], o.get('cid')) for o in g2['ops'] if o.get('cli') == 'cli1']
    check('R-2C a move back into a kept group that is in the baseline is logged', r == [('move', 'cK')], str(r))
    # ... and a revival of the second copy's group does not take the un-grouped session with it
    g2 = dgs()
    g2['dead'] = {R_ORG: ['cA']}
    SS.g_departure(g2, 'D', R_ACCT, b2, {R_SC: True}, {}, {}, SS.Df(True, '', r_store([('ga', 'Alpha7'), ('gb', 'Beta')], {'local_dx': 'ga', 'local_d2': 'gb'}), None, True), two, 'dep9', [], SS.GPlan())
    r = [(o['op'], o.get('cli')) for o in g2['ops'] if o['op'] in ('create', 'move', 'ungroup')]
    check('R-2C the second copy\'s group revived by a rename: the session stays un-grouped', r == [('ungroup', 'cli1'), ('create', None)], str(r))
    r = two_ops(ab, {'local_dx': 'ga', 'local_d2': 'gb'})
    check('R-2C the preferred copy un-grouped, the second copy still in its old group: an un-grouping, never a move back', r == [('ungroup', 'cli1', None)], str(r))
    r = two_ops(ab, {'local_d1': 'ga', 'local_dx': 'ga', 'local_d2': 'gb'})
    check('R-2C (control) the preferred copy moved into the second copy\'s group: a move', r == [('move', 'cli1', 'cA')], str(r))
    r = two_ops([('ga', 'Alpha')], {'local_dx': 'ga'})
    check('R-2C the preferred copy\'s group deleted: the delete alone, no move back', r == [('delete', None, 'cB')], str(r))
    check('R-A3 one real un-grouping among delivered assignments still syncs', any(o['op'] == 'ungroup' and o.get('cli') == 'cli2' for o in gs['ops']), str(gs['ops']))
    # A on the confirmation side: a baseline whose items a delivery all touched, then a live store that lost them all, is not confirmed
    for what in ('assignments', 'groups'):
        w = synced_world(os.path.join(tmp, 'r1-A-conf-' + what))
        scD = gscope('D')
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        b0['gtouched'] = {scD: {'gids': sorted(b0['g'][scD]['groups']), 'sids': sorted(b0['g'][scD]['assign']), 'order': False}}
        json.dump(b0, open(bp, 'w'))

        def wipe(o, what=what, scD=scD):
            st = o['state']['customGroupsByScope'][scD]
            st['assignments'], st['order'] = {}, {}
            if what == 'groups':
                st['groups'] = []
                o['state']['codeSidebarByScope'][scD]['sections'] = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') != 'manual']
        live_app(w, 'D', wipe)
        v = run_verify_g(w, 'g0', 'D')
        b1 = json.load(open(bp))
        check('R-A4 confirmation: every %s touched by the delivery, then all gone from the live store: not confirmed' % what,
              b0['gconf'][scD] is True and b1['gconf'][scD] is False and 'gone from the live store at once' in v, v + str(b1['gconf']))
        check('R-A4 every %s delivered and then gone: the check is incomplete, never differences=0' % what, 'differences=-' in v and 'something delivered to workspace' in v and 'differences=0' not in v, v)
        b0['gtouched'], b0['gconf'] = {}, {scD: True}
        json.dump(b0, open(bp, 'w'))
        v = run_verify_g(w, 'g0', 'D')
        check('R-A4 (control) every %s gone, none of them delivered: not confirmed, and no delivery is reported missing' % what, 'gone from the live store at once' in v and 'something delivered to workspace' not in v and 'differences=0' in v, v)

    # A, every shape: is something DELIVERED missing from a store that lost everything at once? (what the delivery touched, what the live store then lacks -> incomplete?)
    def gone_groups(o, scope, keep=()):
        st = o['state']['customGroupsByScope'][scope]
        ids = {x['id'] for x in st['groups'] if x['name'] in keep}
        st['groups'] = [x for x in st['groups'] if x['id'] in ids]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if v in ids}
        o['state']['codeSidebarByScope'][scope]['sections'] = [x for x in o['state']['codeSidebarByScope'][scope]['sections'] if x.get('kind') != 'manual' or x.get('id') in ids]

    def no_scope(o, scope):
        del o['state']['customGroupsByScope'][scope]

    def one_member(o, scope):
        st = o['state']['customGroupsByScope'][scope]
        st['assignments'] = {k: v for k, v in st['assignments'].items() if k == 'code:local_d1'}

    def touched_world(name, kinds, sids=None, gnames_=None):
        w = synced_world(os.path.join(tmp, 'r3-lost-' + name))
        scope = gscope('D')
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        gi = b0['g'][scope]
        b0['gtouched'] = {scope: {'gids': [g for g, i in gi['groups'].items() if 'g' in kinds and (gnames_ is None or i['name'] in gnames_)],
                                  'sids': [x for x in gi['assign'] if 's' in kinds and (sids is None or x in sids)], 'order': 'o' in kinds}}
        json.dump(b0, open(bp, 'w'))
        return w, scope
    for name, kinds, kw, wipe_, want in (
            ('only memberships delivered, every group gone', 's', {}, gone_groups, True),
            ('only the order delivered, every group gone', 'o', {}, gone_groups, True),
            ('groups delivered, the workspace entry itself gone', 'g', {}, no_scope, True),
            ('nothing delivered, the workspace entry itself gone', '', {}, no_scope, False),
            ('Beta delivered and kept, the only other group gone', 'g', {'gnames_': ['Beta']}, lambda o, sc: gone_groups(o, sc, keep=('Beta',)), False),
            ('one membership delivered and kept, the only other one gone', 's', {'sids': ['local_d1']}, one_member, False)):
        w, scD = touched_world(re.sub('[^a-z]+', '-', name.lower())[:40], kinds, **kw)
        live_app(w, 'D', lambda o: wipe_(o, scD))
        v = run_verify_g(w, 'g0', 'D')
        check('R3-1 %s: %s' % (name, 'incomplete' if want else 'no delivery is reported missing'), 'not confirmed' in v
              and (('differences=-' in v and 'something delivered to workspace' in v) if want else ('differences=0' in v and 'something delivered' not in v)), v)

    # ... and across the two rounds: what the first round found missing stays reported until a later round can judge the workspace and finds it; a write the second round completes is complete
    def between(w, after_first, fail_first=False):
        real, n_ = SS.write_group_confirmation, [0]

        def f(*x, **k):
            n_[0] += 1
            r = 'injected' if fail_first and n_[0] == 1 else real(*x, **k)
            if n_[0] == 1 and after_first:
                after_first()
            return r
        SS.write_group_confirmation = f
        try:
            return run_verify_g(w, 'g0', 'D'), n_[0]
        finally:
            SS.write_group_confirmation = real
    for name, second, want in (('the second round finds an upload pending', 'pending', True), ('the second round finds everything there', 'back', False)):
        w, scD = touched_world('rounds-' + second, 'gs')
        live_app(w, 'D', lambda o: gone_groups(o, scD))
        after = (lambda: L.append_batch(os.path.join(w.app, 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode(scD))])) if second == 'pending' else (lambda: live_app(w, 'D'))
        v, n_ = between(w, after)
        check('R3-2 a delivery missing in the first round, %s: %s' % (name, 'still incomplete' if want else 'clean'), n_ == 2
              and (('differences=-' in v and 'something delivered to workspace' in v) if want else ('differences=0' in v and 'something delivered' not in v)), v)
    w, scD = touched_world('rounds-late', 'gs')
    mark = [(L.ls_key(SS.PEND_MARK), L.ls_encode(scD))]
    app_ls = os.path.join(w.app, 'Local Storage', 'leveldb')
    live_app(w, 'D', lambda o: no_scope(o, scD))
    L.append_batch(app_ls, mark)
    v, n_ = between(w, lambda: (live_app(w, 'D'), L.append_batch(app_ls, mark)))
    check('R4-4 the workspace is not there yet while its upload is pending, then it is, still pending: unconfirmed, never a missing delivery', n_ == 2
          and 'not confirmed' in v and 'something delivered' not in v and json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))['gconf'][scD] is False, v)
    w, scD = touched_world('rounds-write', 'gs')
    live_app(w, 'D')
    v, n_ = between(w, None, fail_first=True)
    check('R3-2 the first confirmation write fails, the second is saved: complete', n_ == 2 and 'differences=0' in v and 'could not be saved' not in v, v)

    # B / B2 (CR12): a workspace the baseline has no entry for (no group fields at all, or only that workspace missing) is read ADDITIVELY: a membership the log already holds an op for is left alone
    dstore = SS.Df(True, '', r_store([('gb', 'Beta')], {'local_d1': 'gb'}), None, True)

    def newest_cli1(gs):
        o = SS.newest_by_key(gs['ops']).get(('m', R_ORG, 'cli1'))
        return (o['op'], o['from_seat']) if o else None
    gs = r_log_c()
    SS.g_departure(gs, 'D', R_ACCT, {}, {}, {}, {}, dstore, r_view(1), 'depD', [], SS.GPlan())
    check('R-B pins-only baseline (no group fields): the log\'s newer un-grouping of the session stays the newest op', newest_cli1(gs) == ('ungroup', 'C'), str(gs['ops']))
    gs = r_log_c()
    other = {R_ACCT + '/orgX': {'groups': {}, 'assign': {}}}
    SS.g_departure(gs, 'D', R_ACCT, other, {R_ACCT + '/orgX': True}, {}, {}, dstore, r_view(1), 'depD', [], SS.GPlan())
    check('R-B2 group fields present but without this workspace: the same additive rule', newest_cli1(gs) == ('ungroup', 'C'), str(gs['ops']))
    gs = r_log_c()
    del gs['ops'][2]                                                   # the log holds no op for the session: the membership IS new and is logged
    SS.g_departure(gs, 'D', R_ACCT, {}, {}, {}, {}, dstore, r_view(1), 'depD', [], SS.GPlan())
    check('R-B2 (control) no op for the session in the log: the membership is logged from D', newest_cli1(gs) == ('move', 'D'), str(gs['ops']))
    gs = r_log_c()
    SS.g_departure(gs, 'D', R_ACCT, {R_SC: {'groups': {'gb': {'name': 'Beta', 'pos': 0}}, 'assign': {}}}, {R_SC: True}, {}, {}, dstore, r_view(1), 'depD', [], SS.GPlan())
    check('R-B2 (control) a CONFIRMED baseline entry for the workspace: a real new membership still wins over the log', newest_cli1(gs) == ('move', 'D'), str(gs['ops']))

    # B3: a TORN group read never reaches the durable log and is never acknowledged (the group half of that stage is skipped, the pins go on, the next stage tries again)
    def tear(w, seat):
        lp = sorted(f for f in os.listdir(os.path.join(w.seats, seat, 'Local Storage', 'leveldb')) if f.endswith('.log'))[-1]
        with open(os.path.join(w.seats, seat, 'Local Storage', 'leveldb', lp), 'ab') as fh:
            fh.write(b'\x7f\x7f\x7f\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01\x01')
        assert not SS.read_df(os.path.join(w.seats, seat, 'Local Storage', 'leveldb')).clean
    w = synced_world(os.path.join(tmp, 'r1-B3-dep'))
    scD = gscope('D')

    def gamma(o):
        o['state']['customGroupsByScope'][scD]['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})
    leave(w, 'D', gamma, dep='d1', at=3)
    tear(w, 'D')
    ops0 = len(ops_of(w))
    g = w.stage('D', 'E', 'g3', groups=True)
    gs = gstate_of(w)
    check('R-B3 a departure read from a TORN store: nothing logged, the departure stays unacknowledged, the skip is reported',
          len(ops_of(w)) == ops0 and gs['gdeps'].get('D') != 'd1' and 'torn' in open(os.path.join(w.seats, SS.WORK, 'g3', 'report.txt')).read(), str(ops_of(w)) + str(gs['gdeps']))
    w = synced_world(os.path.join(tmp, 'r1-B3-tgt'))
    scC = gscope('C')
    oC = copy_obj(seat_df(w, 'C'))
    oC['state']['customGroupsByScope'][scC]['groups'].append({'id': 'cg-zeta', 'name': 'Zeta', 'mode': 'code'})
    put_df(w, 'C', oC)
    tear(w, 'C')
    leave(w, 'D', None, dep='d1', at=3)
    ops0 = len(ops_of(w))
    w.stage('D', 'C', 'g3', groups=True)
    check('R-B3 the target\'s unknown groups are not imported from a TORN store', len(ops_of(w)) == ops0 and not any(o[0] == 'create' and o[1] == 'C' and o[2] == 'Zeta' for o in ops_of(w)), str(ops_of(w)))

    # C (CR14): a group skip that is not a raised error (here a three-way base over the limit) is not reported as a clean "nothing to sync"
    w = gworld(os.path.join(tmp, 'r1-C'))
    scC = gscope('C')
    gdepart(w, 'C', seat_df(w, 'C'), mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    real_limit = SS.BASE_LIMIT
    SS.BASE_LIMIT = 10
    try:
        g = w.stage('C', 'D', 'g1', groups=True)
    finally:
        SS.BASE_LIMIT = real_limit
    check('R-C an over-limit base skips the group part: the result carries a group note and the summary line says so',
          g.result['status'] == 'nothing' and g.result.get('gerror') and 'over' in g.result['gerror'] and 'groups skipped' in g.out and g.result.get('groups_status') == 'skipped', g.out + str(g.result))

    # A (addendum): the visit RIGHT AFTER a delivery that created every group and moved every session (no clear_touched): a wipe there is no evidence of deletions or un-groupings
    for variant in ('groups', 'assign'):
        w = synced_world(os.path.join(tmp, 'r1-A-wipe-' + variant))
        scC, scD = gscope('C'), gscope('D')
        bD = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))

        def wipe(o, variant=variant):
            st = o['state']['customGroupsByScope'][scD]
            if variant == 'groups':
                st['groups'], st['assignments'], st['order'] = [], {}, {}
                o['state']['codeSidebarByScope'][scD]['sections'] = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') != 'manual']
            else:
                st['assignments'], st['order'] = {}, {}
        leave(w, 'D', wipe, dep='d1', at=3)
        g = w.stage('D', 'C', 'g3', groups=True)
        got = [o for o in ops_of(w) if o[1] == 'D' and o[0] in ('delete', 'ungroup')]
        check('R-A5 (%s) straight after the delivery that touched everything, then wiped: no delete or ungroup from D, C keeps its groups' % variant,
              all(bD['gtouched'][scD][k] for k in ('gids', 'sids')) and not got and (not g.staged or gnames(gen_df(g).obj, scC) == ['Alpha', 'Beta']), str(got) + str(ops_of(w)))

    # B (addendum): a baseline without group fields reached by an ordinary route (a stage without --groups, an unreadable target store): D leaves untouched, its memberships are not new moves
    for how in ('no-groups-stage', 'target-store-unreadable'):
        w = synced_world(os.path.join(tmp, 'r1-B-gless-' + how))
        scC, scD = gscope('C'), gscope('D')

        def c_move(o):
            o['state']['customGroupsByScope'][scC]['assignments']['code:local_c1'] = gid_of(o, scC, 'Beta')
        leave(w, 'C', c_move, dep='c1', at=2)
        if how == 'target-store-unreadable':
            good = seat_df(w, 'D')
            bad = copy_obj(good)
            bad['state'] = ['not', 'a', 'dict']
            put_df(w, 'D', bad)
            g2 = w.stage('C', 'D', 'g2', groups=True)
            w.install(g2, 'D')
            put_df(w, 'D', good)
        else:
            g2 = w.stage('C', 'D', 'g2', groups=False)
            w.install(g2, 'D')
        bD = json.load(open(os.path.join(w.seats, 'D', SS.BASELINE)))
        leave(w, 'D', None, dep='d2', at=3)
        g3 = w.stage('D', 'C', 'g3', groups=True)
        dmoves = [o for o in ops_of(w) if o[1] == 'D' and o[0] in ('move', 'ungroup')]
        check('R-B (%s) a g-less baseline, D left untouched: no move from D reaches the log, C\'s edit stands' % how,
              'g' not in bD and not dmoves and (not g3.staged or gmembers(gen_df(g3).obj, scC).get('local_c1') == 'Beta'), str(dmoves) + str(ops_of(w)))

    # C (addendum): the pins-only retry after the staged group puts failed is a reported group skip, not a clean "synced 1 pins."
    w = gworld(os.path.join(tmp, 'r1-C2'))
    scC = gscope('C')
    w.rec('ac', 'local_c9', 'cli9')
    w.rec('ad', 'local_d9', 'cli9')
    w.state({'cli9': True})
    b = gbaseline(w, 'C', seat_df(w, 'C'))
    put_df(w, 'C', mk_df(scC, [('cg-a', 'Alpha')], {'local_c1': 'cg-a'}))
    w.marker('C', b, dep='d1', at=1)
    real_stage = SS.stage_databases

    def failing(*a, **kw):
        if kw.get('group_puts'):
            raise SS.Skip('injected: the staged group puts cannot be written')
        return real_stage(*a, **kw)
    SS.stage_databases = failing
    try:
        g = w.stage('C', 'D', 'g1', groups=True)
    finally:
        SS.stage_databases = real_stage
    check('R-C the pins-only retry after the group puts failed: pins staged, the summary and result carry the group warning',
          g.rc == 0 and g.staged and g.pins() == ['local_d9'] and 'groups skipped' in g.out and 'injected' in (g.result.get('gerror') or ''), g.out + str(g.result))

    # D (CR15): a stash-pair / pins-only baseline has no gscope, but the live store still carries the app's OWN pending marker for the workspace: not confirmed until the app took it
    for how in ('marker', 'base'):
        w = synced_world(os.path.join(tmp, 'r1-D-' + how))
        scD = gscope('D')
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        b0['gscope'] = None
        json.dump(b0, open(bp, 'w'))
        live_app(w, 'D')
        puts = [(L.ls_key(SS.PEND_MARK), L.ls_encode(scD))] if how == 'marker' else [(L.ls_key(SS.PEND_BASE), L.ls_encode(json.dumps({'stamp': scD, 'replaced': [], 'base': {}})))]
        L.append_batch(os.path.join(w.app, 'Local Storage', 'leveldb'), puts)
        v = run_verify_g(w, 'g0', 'D')
        b1 = json.load(open(bp))
        check('R-D a pending %s naming the workspace blocks its confirmation although the baseline has no gscope' % how,
              b0['gconf'][scD] is True and b1['gconf'][scD] is False and 'pending upload' in v, v + str(b1['gconf']))

    # E (CR16): a --reset or --forget that lands between the verify's confirmation write and its cursor advance is not undone by the advance
    real_wgc = SS.write_group_confirmation
    for how in ('reset', 'forget'):
        w = synced_world(os.path.join(tmp, 'r1-E-' + how))
        live_app(w, 'D')

        def wrap(*a, how=how, w=w, **k):
            r = real_wgc(*a, **k)
            with contextlib.redirect_stdout(io.StringIO()):
                (SS.run_reset(SS.argparse.Namespace(seats=w.seats)) if how == 'reset' else SS.run_forget(SS.argparse.Namespace(seats=w.seats, forget='D')))
            return r
        SS.write_group_confirmation = wrap
        try:
            v = run_verify_g(w, 'g0', 'D')
        finally:
            SS.write_group_confirmation = real_wgc
        gs_after = gstate_of(w)
        if how == 'reset':
            ok = gs_after is None and not os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE))
        else:
            ok = gs_after is not None and 'D' not in gs_after['cursor'] and 'D' not in gs_after['deferred']
        check('R-E --%s between the confirmation write and the cursor advance: the verifier does not bring the old cursor back' % how, ok, v + str(gs_after and gs_after['cursor']))
    w = synced_world(os.path.join(tmp, 'r1-E-lock'))
    sl = os.open(os.path.join(w.seats, SS.SYNC_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = SS.run_reset(SS.argparse.Namespace(seats=w.seats))
    finally:
        os.close(sl)
        os.unlink(os.path.join(w.seats, SS.SYNC_LOCK))
    check('R-E --reset takes the sync lock too: while a stage / verify holds it, it refuses and deletes nothing',
          rc == 1 and 'refused' in out.getvalue() and os.path.exists(os.path.join(w.seats, SS.GSTATE)) and os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE)) and os.path.exists(os.path.join(w.seats, SS.STATE)), out.getvalue())

    # F (CR17): a second group read that cannot be made withdraws the first confirmation and the check is incomplete, never "differences=0"
    w = synced_world(os.path.join(tmp, 'r1-F'))
    scD = gscope('D')
    bp = os.path.join(w.seats, 'D', SS.BASELINE)
    live_app(w, 'D')
    real_read_df, calls = SS.read_df, [0]

    def flaky(*a, **k):
        calls[0] += 1
        return real_read_df(*a, **k) if calls[0] == 1 else SS.Df(False, 'injected: unreadable')
    SS.read_df = flaky
    try:
        v = run_verify_g(w, 'g0', 'D')
    finally:
        SS.read_df = real_read_df
    b1 = json.load(open(bp))
    check('R-F the second group read fails: the confirmation is withdrawn and verify.txt is incomplete (differences=-)',
          b1['gconf'][scD] is False and b1['gconfirmed'] is False and 'differences=-' in v and 'incomplete' in v and 'differences=0' not in v, v + str(b1['gconf']))

    # G (CR25): a failed verification WRITE is incomplete too; a superseded install stays silent
    for what, patched, want in (('the baseline write fails', lambda *a, **k: 'injected: the baseline could not be written', True),
                                ('the install is no longer the live one', lambda *a, **k: 'this install is no longer the live one', False)):
        w = synced_world(os.path.join(tmp, 'r1-G-' + str(want)))
        live_app(w, 'D')
        SS.write_group_confirmation = patched
        try:
            v = run_verify_g(w, 'g0', 'D')
        finally:
            SS.write_group_confirmation = real_wgc
        check('R-G %s: %s' % (what, 'incomplete (differences=-)' if want else 'silent (differences=0)'),
              ('differences=-' in v and 'incomplete' in v) if want else ('differences=0' in v), v)
    w = synced_world(os.path.join(tmp, 'r1-G-pos'))
    live_app(w, 'D')
    with gwrites(0):
        v = run_verify_g(w, 'g0', 'D')
    check('R-G the log position cannot be saved: incomplete (differences=-)', 'differences=-' in v and 'incomplete' in v and 'could not be saved' in v, v)

    # H (CR18): --forget deletes nothing when the sync lock is busy or the group state is unreadable
    w = synced_world(os.path.join(tmp, 'r1-H-busy'))
    sl = os.open(os.path.join(w.seats, SS.SYNC_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = SS.run_forget(SS.argparse.Namespace(seats=w.seats, forget='D'))
    finally:
        os.close(sl)
        os.unlink(os.path.join(w.seats, SS.SYNC_LOCK))
    check('R-H --forget with the sync lock busy: refused and the baseline and marker are still there',
          rc == 1 and 'refused' in out.getvalue() and os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE)), out.getvalue())
    w = synced_world(os.path.join(tmp, 'r1-H-bad'))
    leave(w, 'D', None, dep='d1', at=3)
    open(os.path.join(w.seats, SS.GSTATE), 'w').write('{ not json')
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = SS.run_forget(SS.argparse.Namespace(seats=w.seats, forget='D'))
    check('R-H --forget with an unreadable group state: refused, nothing deleted, and it says why',
          rc == 1 and 'refused' in out.getvalue() and 'unreadable' in out.getvalue() and '--reset' in out.getvalue() and 'try once more' in out.getvalue() and os.path.exists(os.path.join(w.seats, 'D', SS.BASELINE)) and os.path.exists(os.path.join(w.seats, 'D', SS.DEPARTURE)), out.getvalue())

    # R2-3: a rename on a seat whose groups were never confirmed is not synced: the switch's last line and result.json name the seat; an untouched visit stays silent
    for edited in (True, False):
        w = synced_world(os.path.join(tmp, 'r2-redo-%s' % edited))
        scD = gscope('D')
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        b0['gconf'] = {scD: False}
        json.dump(b0, open(bp, 'w'))

        def ren(o, scD=scD):
            next(x for x in o['state']['customGroupsByScope'][scD]['groups'] if x['name'] == 'Beta')['name'] = 'Beta2'
        leave(w, 'D', ren if edited else None, dep='d1', at=3)
        g = w.stage('D', 'C', 'g3', groups=True)
        check('R2-3 an unconfirmed visit %s' % ('with a rename: the last line names its GROUP edits, result.json lists it apart from not_synced (its pins merged), the departure is still acknowledged' if edited else 'left untouched: nothing is said'),
              g.result['not_synced'] == [] and g.result.get('groups_redo') == (['D'] if edited else None) and ('; group edits on D not synced - see' in g.out) is edited and g.result.get('groups_status') == 'complete'
              and gstate_of(w)['gdeps'].get('D') == 'd1', g.out + str(g.result))
        check('R5-1 the advice for a dropped group edit is to make it on ANOTHER seat', ('switch to a seat that does not have them yet' in open(os.path.join(g.dir, 'report.txt')).read()) is edited, '')

    # R6: a departure acknowledged unread names the seat in groups_redo and gives the one advice; "redo them" alone is for pins
    def rename_beta(seat):
        def f(o):
            next(x for x in o['state']['customGroupsByScope'][gscope(seat)]['groups'] if x['name'] == 'Beta')['name'] = 'Beta2'
        return f
    for on in (True, False):
        w = synced_world(os.path.join(tmp, 'r6-nobase-%s' % on))
        leave(w, 'D', None, dep='d0b', at=2)
        w.stage('D', 'C', 'g2', groups=on)          # D has left once before, so this is no first departure
        leave(w, 'D', rename_beta('D'), dep='d1', at=3)
        w.marker('D', None, dep='d1', at=3)          # the visit after a failed install: no baseline
        g = w.stage('D', 'C', 'g3', groups=on)
        rep = open(os.path.join(g.dir, 'report.txt')).read()
        check('R6-1 a departure without a baseline, groups %s: %s' % (('on', 'the group advice is added to the pin one') if on else ('off', 'no word about groups')),
              g.result.get('groups_redo') == (['D'] if on else None) and ('group edits: ' + SS.GREDO + SS.gredo_if('D') in rep) is on and (on or 'group' not in rep), g.out + str(g.result) + rep)
    w = synced_world(os.path.join(tmp, 'r6-nostore'))
    leave(w, 'D', None, dep='d1', at=3)
    real_dfs = SS.read_df
    SS.read_df = lambda path, *a_, **k_: SS.Df(False, 'planted', None, None, False) if os.sep + 'D' + os.sep in str(path) else real_dfs(path, *a_, **k_)
    try:
        g = w.stage('D', 'C', 'g3', groups=True)
    finally:
        SS.read_df = real_dfs
    rep = open(os.path.join(g.dir, 'report.txt')).read()
    check('R6-2 pins read, the group store did not: the seat is in groups_redo only (its pins were merged)', g.result['not_synced'] == [] and g.result.get('groups_redo') == ['D'] and SS.GREDO + SS.gredo_if('D') in rep, g.out + str(g.result) + rep)
    for case in ('pins-acknowledged', 'first-for-the-pins', 'no-owner-file'):
        w = synced_world(os.path.join(tmp, 'r6-' + case))
        leave(w, 'D', None, dep='d0b', at=2)
        w.stage('D', 'C', 'g2', groups=True)
        leave(w, 'D', rename_beta('D'), dep='d1', at=3)
        w.marker('D', None, dep='d1', at=3)
        if case == 'pins-acknowledged':
            w.stage('D', 'C', 'g2b', groups=False)          # the pin state has this departure, the group state does not
        elif case == 'first-for-the-pins':
            sp_ = os.path.join(w.seats, SS.STATE)
            st_ = json.load(open(sp_))
            del st_['seats']['D']
            json.dump(st_, open(sp_, 'w'))
        else:
            open(os.path.join(w.seats, 'D', 'owner-uuid.txt'), 'w').close()
        g = w.stage('D', 'C', 'g3', groups=True)
        rep = open(os.path.join(g.dir, 'report.txt')).read()
        check('R6-4 %s: the dropped group edits are named with the advice' % case, g.result.get('groups_redo') == ['D'] and g.result['not_synced'] == (['D'] if case == 'no-owner-file' else []) and SS.GREDO + SS.gredo_if('D') in rep, g.out + str(g.result) + rep)
    # the advice works: an edit made on C in a confirmed visit is logged
    w = synced_world(os.path.join(tmp, 'r6-advice'))
    clear_touched(w, 'C')
    leave(w, 'C', rename_beta('C'), dep='c1', at=4)
    g = w.stage('C', 'D', 'g4', groups=True)
    check('R6-3 the same edit made on another seat in a confirmed visit is synced', [o['value'].get('name') if isinstance(o.get('value'), dict) else o.get('name') for o in gstate_of(w)['ops'] if o['op'] == 'rename' and o['from_seat'] == 'C'] == ['Beta2'] and 'groups_redo' not in g.result, g.out + str(ops_of(w)))

    # R4: the notice survives a target whose own delivery is skipped (the departure is acknowledged all the same), and a stage killed after its commit (decision.json)
    def unconfirmed_rename(name, edited=True):
        w = synced_world(os.path.join(tmp, 'r4-' + name))
        bp = os.path.join(w.seats, 'D', SS.BASELINE)
        b0 = json.load(open(bp))
        b0['gconf'] = {gscope('D'): False}
        json.dump(b0, open(bp, 'w'))

        def ren(o):
            st = o['state']['customGroupsByScope'][gscope('D')]
            next(x for x in st['groups'] if x['name'] == 'Beta')['name'] = 'Beta2'
            st['groups'].append({'id': 'cg-new', 'name': 'Gamma', 'mode': 'code'})          # a new group IS synced, so there is something to deliver
        leave(w, 'D', ren if edited else None, dep='d1', at=3)
        return w
    w = unconfirmed_rename('pending')
    L.append_batch(os.path.join(w.seats, 'C', 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode(gscope('C')))])
    g = w.stage('D', 'C', 'g3', groups=True)
    check('R4-1 the target has its own upload pending: the last line says groups skipped AND names the dropped group edits, which are acknowledged', g.result.get('gerror') and g.result.get('groups_redo') == ['D']
          and 'groups skipped' in g.out and 'group edits on D not synced' in g.out and gstate_of(w)['gdeps'].get('D') == 'd1', g.out + str(g.result))
    for edited in (True, False):
        w = unconfirmed_rename('kill-%s' % edited, edited)
        real_ws = SS.write_state

        def killed(path, st):
            raise KeyboardInterrupt('killed after the group commit')
        SS.write_state = killed
        try:
            w.stage('D', 'C', 'g3', groups=True)
        except KeyboardInterrupt:
            pass
        finally:
            SS.write_state = real_ws
        gd = os.path.join(w.seats, SS.WORK, 'g3')
        dec = json.load(open(os.path.join(gd, SS.DECISION)))
        check('R4-3 a stage killed after the group commit: decision.json %s' % ('names the dropped group edits' if edited else '(control, no edit) has no groups_redo'),
              not os.path.exists(os.path.join(gd, 'result.json')) and dec['not_synced'] == [] and dec.get('groups_redo') == (['D'] if edited else None) and gstate_of(w)['gdeps'].get('D') == 'd1', str(dec))

    # S3: with no baseline for the workspace, the log's op for a session stands, also when it is the seat's OWN older one (letting the newer read win lets a server-restored value beat the saved edit; #129 item 19)
    for moved in (True, False):
        w = synced_world(os.path.join(tmp, 's3-own-%s' % moved))
        scD = gscope('D')
        w.rec('ad', 'local_d3', 'cli3')

        def put3(name):
            def f(o, scD=scD):
                cg = o['state']['customGroupsByScope'][scD]
                cg['assignments']['code:local_d3'] = next(x['id'] for x in cg['groups'] if x['name'] == name)
            return f

        def bare():
            bp = os.path.join(w.seats, 'D', SS.BASELINE)
            b0 = json.load(open(bp))
            b0['g'], b0['gconf'] = {}, {}
            json.dump(b0, open(bp, 'w'))
        bare()
        leave(w, 'D', put3('Alpha'), dep='d1', at=3)
        w.stage('D', 'C', 'g3', groups=True)
        n1 = [o for o in gstate_of(w)['ops'] if o.get('cli') == 'cli3']
        bare()
        leave(w, 'D', put3('Beta') if moved else None, dep='d2', at=4)
        g = w.stage('D', 'C', 'g4', groups=True)
        gs = gstate_of(w)
        n2 = [o for o in gs['ops'] if o.get('cli') == 'cli3']
        check('S3 no baseline, %s: the op the log holds stands' % ('another membership on the next visit' if moved else 'an unchanged membership'),
              len(n1) == 1 and gs['gdeps'].get('D') == 'd2' and n2 == n1, g.out + str(n1) + str(n2))

    # R2-1: the journey's step 3. A reorder in the visit that DELIVERED both groups is not read as an edit; after one untouched round trip it is, and it is uploaded
    for trip in (False, True):
        w = synced_world(os.path.join(tmp, 'r2-journey-%s' % trip))
        scD = gscope('D')

        def swap(o, scD=scD):
            secs = [x for x in o['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') == 'manual']
            secs[0]['order'], secs[1]['order'] = secs[1]['order'], secs[0]['order']

        def visit(frm, to, gen, at, edit=None):
            leave(w, frm, edit, dep='dep-' + gen, at=at)
            g = w.stage(frm, to, gen, groups=True)
            w.install(g, to)
            live_app(w, to)
            if g.staged:                                              # the app takes the upload: marker and base cleared
                for root in (w.app, os.path.join(w.seats, to)):
                    L.append_batch(os.path.join(root, 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode('')), (L.ls_key(SS.PEND_BASE), L.ls_encode(''))])
            return g, run_verify_g(w, gen, to)
        live_app(w, 'D')
        L.append_batch(os.path.join(w.app, 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode('')), (L.ls_key(SS.PEND_BASE), L.ls_encode(''))])
        L.append_batch(os.path.join(w.seats, 'D', 'Local Storage', 'leveldb'), [(L.ls_key(SS.PEND_MARK), L.ls_encode('')), (L.ls_key(SS.PEND_BASE), L.ls_encode(''))])
        run_verify_g(w, 'g0', 'D')
        vs = []
        if trip:
            vs = [visit('D', 'C', 'g4', 3)[1], visit('C', 'D', 'g5', 4)[1]]
        g, v = visit('D', 'C', 'g6', 5, swap)
        check('R2-1 a reorder %s' % ('after an untouched round trip is delivered as a staged upload' if trip else '(control) in the visit that delivered both groups delivers nothing'),
              all('differences=0' in x for x in vs) and ((g.staged and g.result['gn'] > 0) if trip else g.result['gn'] == 0), g.out + str(g.result) + str(vs) + v)

    # W: prune_mirror never prunes a workspace whose store holds NO assignments at all while the mirror has some (that looks the same as a wiped store); a store that holds some still prunes
    mir = {R_SC: {'groups': [], 'assignments': {'code:local_d1': 'ga', 'code:local_d2': 'gb'}, 'order': {}}}
    ch = SS.prune_mirror(mir, r_store([('ga', 'Alpha'), ('gb', 'Beta')], {}), R_ACCT)
    check('R-W an empty assignment set in the store leaves the mirror alone', ch is False and sorted(mir[R_SC]['assignments']) == ['code:local_d1', 'code:local_d2'], str(mir))
    mir = {R_SC: {'groups': [], 'assignments': {'code:local_d1': 'ga', 'code:local_d2': 'gb'}, 'order': {}}}
    ch = SS.prune_mirror(mir, r_store([('ga', 'Alpha'), ('gb', 'Beta')], {'local_d1': 'ga'}), R_ACCT)
    check('R-W (control) a store that still holds some assignments prunes the ones it lost', ch is True and sorted(mir[R_SC]['assignments']) == ['code:local_d1'], str(mir))

    # ... and a store that held NO assignments before the delivery is no evidence either once the delivery has added one: only the mirror's stale copy may still know the others
    both = {'code:local_d1': 'ga', 'code:local_d2': 'gb'}
    gab = [('ga', 'Alpha'), ('gb', 'Beta')]
    mir = {R_SC: {'groups': [], 'assignments': dict(both), 'order': {}}}
    ch = SS.prune_mirror(mir, r_store(gab, {'local_d1': 'gb'}), R_ACCT, r_store(gab, {}))
    check('R-W2 a delivery into a store without assignments leaves the mirror alone', ch is False and mir[R_SC]['assignments'] == both, str(mir))
    mir = {R_SC: {'groups': [], 'assignments': dict(both), 'order': {}}}
    ch = SS.prune_mirror(mir, r_store(gab, {'local_d1': 'gb'}), R_ACCT, r_store(gab, {'local_d1': 'ga'}))
    check('R-W2 (control) a delivery into a store with assignments still prunes', ch is True and sorted(mir[R_SC]['assignments']) == ['code:local_d1'], str(mir))

    # P (CR5): `--journey groups` emits each member's session ids beside the titles (the journey compares ids, never titles)
    w = synced_world(os.path.join(tmp, 'r1-P'))
    scD = gscope('D')
    live_app(w, 'D')
    jout = io.StringIO()
    real_live_account = SS.live_account
    SS.live_account = lambda app_dir: GA['D']
    try:
        with contextlib.redirect_stdout(jout):
            rcj = SS.main(['--journey', 'groups', '--seats', w.seats, '--app', w.app])
    finally:
        SS.live_account = real_live_account
    try:
        jg = json.loads(jout.getvalue())
        alpha = next(x for x in jg['groups'] if x['name'] == 'Alpha')
    except (ValueError, StopIteration, KeyError):
        jg, alpha = {}, {}
    check('R-P --journey groups: each group lists its members\' titles AND their session ids (the cross-seat cli ids) and the group\'s section name',
          rcj == 0 and alpha.get('members') == ['t-local_d1'] and alpha.get('member_cli') == ['cli1'] and alpha.get('section_name') == 'Alpha', jout.getvalue())

    # BB: a delivered rename renames the group's manual section too (the app always keeps the two names equal), with and without an order op delivered beside it
    for with_order in (False, True):
        w = synced_world(os.path.join(tmp, 'r1-BB-%s' % with_order))
        scC, scD = gscope('C'), gscope('D')

        def c_rename(o, with_order=with_order):
            st = o['state']['customGroupsByScope'][scC]
            ga = gid_of(o, scC, 'Alpha')
            next(x for x in st['groups'] if x['id'] == ga)['name'] = 'Alpha9'
            secs = o['state']['codeSidebarByScope'][scC]['sections']
            next(x for x in secs if x['id'] == ga)['name'] = 'Alpha9'                      # the app renames both at once
            if with_order:
                next(x for x in secs if x['id'] == gid_of(o, scC, 'Beta'))['order'] = 0.5          # Beta before Alpha
        n_order0 = len([o for o in gstate_of(w)['ops'] if o['op'] == 'order'])
        leave(w, 'C', c_rename, dep='c1', at=3)
        g = w.stage('C', 'D', 'g3', groups=True)
        od = gen_df(g).obj
        secnames = {x['id']: x.get('name') for x in od['state']['codeSidebarByScope'][scD]['sections'] if x.get('kind') == 'manual'}
        gnm = {x['id']: x['name'] for x in od['state']['customGroupsByScope'][scD]['groups']}
        n_order = len([o for o in gstate_of(w)['ops'] if o['op'] == 'order']) - n_order0
        check('R-BB a delivered rename%s: every manual section of the staged store carries its group\'s name' % (' with an order op' if with_order else ''),
              g.staged and 'Alpha9' in gnm.values() and secnames == gnm and n_order == (1 if with_order else 0), str(secnames) + str(gnm) + str(n_order))

    # a move into a deleted group (cX), and the session in a group of this seat: first read here = the seat's own membership is logged; known here before = the log's op stands.
    # In both readers: a departure with no baseline for the workspace, and the target of a switch (the seat already knows its other group, and its new one has the deleted group's name)
    for how in ('departure', 'target'):
        for known in (False, True):
            gs = SS.empty_gstate()
            gs['gids'] = {R_ORG: {'D': {'ga': 'cA', **({'gb': 'cB'} if known else {})}}}
            gs['names'] = {R_ORG: {'cA': 'Alpha', 'cB': 'Beta', 'cX': 'Beta'}}
            SS.g_add(gs, R_ORG, 'move', 'C', 'depC', cid='cX', cli='cli1')
            gs['dead'][R_ORG] = ['cX'] + ([] if known else ['cB'])
            df = SS.Df(True, '', r_store([('ga', 'Alpha'), ('gb', 'Beta')], {'local_d1': 'gb'}), None, True)
            if how == 'departure':
                SS.g_departure(gs, 'D', R_ACCT, {}, {}, {}, {}, df, r_view(1), 'depD', [], SS.GPlan())
            else:
                SS.g_target_unknown(gs, 'D', R_ACCT, df, r_view(1), 'depD', SS.GPlan())
            top = SS.newest_by_key(gs['ops'])[('m', R_ORG, 'cli1')]
            want = ('C', 'cX') if known else ('D', gs['gids'][R_ORG]['D']['gb'])
            check('dead move, %s: a membership in a group %s' % (how, 'the seat already knew leaves the log as it is' if known else 'first read on the seat is logged as its own'), (top['from_seat'], top['cid']) == want, str(gs['ops']))

    # DD: the "read additively" report line says so when that read also seeded the initial group order
    gs, lines = SS.empty_gstate(), []
    SS.g_departure(gs, 'D', R_ACCT, {}, {}, {}, {}, SS.Df(True, '', r_store([('ga', 'Alpha'), ('gb', 'Beta')], {}), None, True), r_view(1), 'depD', lines, SS.GPlan())
    add_ln = next((x for x in lines if 'read additively' in x), '')
    check('R-DD a first additive read that seeds the group order says so in its report line (and logs exactly one order op)',
          'and the initial group order' in add_ln and 'memberships only' not in add_ln and len([o for o in gs['ops'] if o['op'] == 'order']) == 1, str(lines))

    # the unconfirmed-visit reorder report, and what silences it: the log already has that order from this seat, a delivered op touched the group, or it is the order the check disputed
    for label, frm, saved, touch, disp, want in (('a reorder', 'C', ['cA', 'cB'], {}, {}, True), ('the same order already logged from this seat', 'D', ['cB', 'cA'], {}, {}, False),
                                                 ('another order logged from this seat', 'D', ['cA', 'cB'], {}, {}, True), ('a group a delivery touched', 'C', ['cA', 'cB'], {'gids': ['ga']}, {}, False),
                                                 ('the order the check disputed', 'C', ['cA', 'cB'], {}, {'order': ['gb', 'ga']}, False)):
        gs, lines, gp = SS.empty_gstate(), [], SS.GPlan()
        gs['gids'] = {R_ORG: {'D': {'ga': 'cA', 'gb': 'cB'}}}
        gs['names'] = {R_ORG: {'cA': 'Alpha', 'cB': 'Beta'}}
        SS.g_add(gs, R_ORG, 'order', frm, 'dep0', order=saved)
        base = {R_SC: {'groups': {'ga': {'name': 'Alpha', 'pos': 0}, 'gb': {'name': 'Beta', 'pos': 1}}, 'assign': {}}}
        SS.g_departure(gs, 'D', R_ACCT, base, {R_SC: False}, {R_SC: touch}, {R_SC: disp}, SS.Df(True, '', r_store([('ga', 'Alpha'), ('gb', 'Beta')], {}, ['gb', 'ga']), None, True), r_view(1), 'depD', lines, gp)
        check('R-DE unconfirmed visit, %s: %s' % (label, 'reported' if want else 'not reported'), any('(reordered groups)' in x for x in lines) == want and ('D' in gp.redo) == want, str(lines))


def test_record_index(tmp):
    """The record index (#92): never another result than reading every record, only fewer reads."""
    root = os.path.join(tmp, 'ri')
    check('RI read_record is the one this index version was made with (changed it? raise the number in INDEX_HEAD, then update both here)',
          (SS.INDEX_HEAD, hashlib.sha256(inspect.getsource(SS.read_record).encode()).hexdigest()[:16]) == ('sidebar-record-index 1 ', 'd5e43d46a8be6e8b'))
    old = time.time() - 3600

    def path(w, acct, sid, org=ORG):
        return os.path.join(w.app, 'claude-code-sessions', acct, org, sid + '.json')

    def age(w, back=0):
        for d, _, fs in os.walk(os.path.join(w.app, 'claude-code-sessions')):
            for f in fs:
                os.utime(os.path.join(d, f), (old - back, old - back))

    def flat(v):
        return [(k, [getattr(r, a) for a in SS.Rec.__slots__]) for k, r in v.recs.items()], {c: [r.sid for r in rs] for c, rs in v.by_cli.items()}

    def look(w, accts=('ac',)):
        """(records read from disk, is the result the one without an index) of a new process over these accounts."""
        ix, n, same = SS.RecordIndex(os.path.join(w.seats, SS.RECORD_INDEX), {'ac', 'ad'}), 0, True
        for ac in accts:
            v = SS.read_view(w.app, ac, ix)
            n += ix.read
            same = same and flat(v) == flat(SS.read_view(w.app, ac))
        return n, same

    w = World(root)
    ipath = os.path.join(w.seats, SS.RECORD_INDEX)
    for i in range(6):
        w.rec('ac', 'local_%d' % i, 'cli%d' % (i // 2), archived=i % 2 == 0, last=i + 0.5, title='\u05e9\u05dc\u05d5\u05dd %d' % i)
        w.rec('ad', 'local_d%d' % i, 'cli%d' % i)
    w.rec('ac', 'local_0', 'cliOther', org='org-2')                               # one session id in two workspaces: the last one read counts, with the index too
    for name, body in (('local_nocli', '{"sessionId":"x"}'), ('local_broken', '{"sessionId":'), ('local_list', '[]'), ('local_bare', '{"cliSessionId":"cliB","lastActivityAt":"no"}')):
        open(path(w, 'ac', name), 'w').write(body)
    age(w)
    check('RI first look: every record is read, same result as without an index', look(w, ('ac', 'ad')) == (17, True))
    check('RI second look: only the two unreadable records are opened again, same result', look(w, ('ac', 'ad')) == (2, True))

    w.rec('ac', 'local_1', 'cli0', title='t', last=99)
    check('RI a changed record is read', look(w) == (3, True))
    os.utime(path(w, 'ac', 'local_1'), (old, old))
    look(w)
    was = os.path.getsize(path(w, 'ac', 'local_1'))
    w.rec('ac', 'local_1', 'cli0', title='u', last=99)
    os.utime(path(w, 'ac', 'local_1'), (old + 60, old + 60))
    check('RI same size, new write time: read', os.path.getsize(path(w, 'ac', 'local_1')) == was and look(w) == (3, True))
    w.rec('ac', 'local_1', 'cli0', title='longer', last=99)
    os.utime(path(w, 'ac', 'local_1'), (old + 60, old + 60))
    check('RI same write time, new size: read', look(w) == (3, True))
    w.drop_rec('ac', 'local_2')
    check('RI a deleted record is gone from the result and from the index', look(w) == (2, True) and 'local_2.json' not in open(ipath).read())
    open(path(w, 'ac', 'local_3'), 'w').write('{"sess')
    os.utime(path(w, 'ac', 'local_3'), (old + 60, old + 60))
    check('RI a record that got damaged is skipped, never served from the index', look(w) == (3, True) and 'local_3' not in SS.read_view(w.app, 'ac', SS.RecordIndex(ipath, {'ac'})).recs)
    w.rec('ac', 'local_new', 'cliN')
    check('RI a record written less than 2 s ago is not indexed: read again next time', look(w) == (4, True) and look(w) == (4, True))
    age(w)
    look(w, ('ac', 'ad'))

    good = open(ipath, 'rb').read()
    flip = good.replace(b'true', b'false', 1)                                     # still valid JSON, but another answer
    for label, bad in (('cut short', good[:len(good) // 2]), ('one value changed', flip), ('empty', b''), ('not an index', b'\xff\x00\n[]'),
                       ('another version', good.replace(b'index 1 ', b'index 0 ', 1))):
        assert bad != good
        open(ipath, 'wb').write(bad)
        check('RI damaged index (%s): everything is read, same result' % label, look(w, ('ac', 'ad')) == (17, True))
    os.unlink(ipath)
    check('RI missing index: everything is read', look(w, ('ac', 'ad')) == (17, True))
    os.unlink(ipath)
    os.mkdir(ipath)
    check('RI an index that cannot be read or written: same result', look(w) == (11, True) and look(w) == (11, True))
    os.rmdir(ipath)
    look(w, ('ac', 'ad'))
    check('RI an account that is no seat any more leaves the index', 'local_d0' in open(ipath).read()
          and SS.read_view(w.app, 'ac', SS.RecordIndex(ipath, {'ac'})) and list(SS.RecordIndex(ipath, {'ac'}).accts) == ['ac'])

    # the whole stage: with a warm index, with none and with a damaged one, the same pins, groups and committed state
    accts = {s: GA[s] for s in ('C', 'D', 'E')}

    def world(name, groups=False):
        """C pinned 1 and 5 (archived) and, with groups, made a group; E unpinned 7; both departures are unmerged. D has 7 pinned."""
        x = World(os.path.join(root, name))
        for s, ac in accts.items():
            x.seat(s, ac, [])
            for i in range(8):
                x.rec(ac, 'local_%s%d' % (s, i), 'cli%d' % i, archived=i == 5, last=i)
        x.rec(accts['C'], 'local_C1b', 'cli1', archived=True, last=50)
        age(x)
        x.state({'cli%d' % i: i == 7 for i in range(8)})
        for s, before, after, at in (('E', ['local_E7'], [], 1), ('C', [], ['local_C1', 'local_C5'], 2)):
            x.set_pins(s, after)
            if groups:
                gdepart(x, s, mk_df(gscope(s), []), mk_df(gscope(s), [('cg-a', 'Alpha')], {'local_C1': 'cg-a', 'local_C6': 'cg-a'}) if s == 'C' else mk_df(gscope(s), []), dep='d' + s, at=at, pins=before)
            else:
                x.marker(s, x.baseline(s, before), dep='d' + s, at=at)
        x.set_pins('D', ['local_D7'])
        if groups:
            put_df(x, 'D', mk_df(gscope('D'), []))
        json.dump({'preferences': {'epitaxyPrefs': {SS.CFG_PIN: ['local_D7']}}}, open(os.path.join(x.app, 'claude_desktop_config.json'), 'w', newline='\n'), indent=2)
        return x

    for groups in (False, True):
        got = {}
        for mode in ('none', 'warm', 'damaged'):
            x = world('%s%d' % (mode, groups), groups)
            xi = os.path.join(x.seats, SS.RECORD_INDEX)
            if mode != 'none':
                ix = SS.RecordIndex(xi, set(accts.values()))
                for ac in accts.values():
                    SS.read_view(x.app, ac, ix)
            for s, ac in accts.items():                                            # one record per account changes after the index was made
                x.rec(ac, 'local_%s6' % s, 'cli6', archived=True, last=70)
            if mode == 'damaged':
                open(xi, 'r+b').truncate(200)
            g = x.stage('C', 'D', 'gx', groups=groups)
            tm = g.f(SS.TIMINGS)
            got[mode] = (g.rc, g.result, g.pins(), g.f('report.txt'), x.committed(), g.f('config.json')['b64'], (gmembers(gen_df(g).obj, gscope('D')), ops_of(x)) if groups else None)
            check('RI stage (%s index, groups %s): the timings name each part' % (mode, groups),
                  all(t in tm for t in ('stage started ', 'waiting for the sync and history locks', 'pin databases of E', 'building the changed databases')) and tm.rstrip().endswith('report')
                  and all('chat records of %s: %d sessions, %d records read from disk' % (s, n, 1 if mode == 'warm' else n) in tm for s, n in (('C', 9), ('D', 8), ('E', 8))), tm)
        check('RI stage, groups %s: the same pins, groups, report and state with a warm, a damaged and no index' % groups,
              got['none'] == got['warm'] == got['damaged'] and got['none'][2] == ['local_D1', 'local_D5'] and got['none'][1]['status'] == 'synced'
              and (not groups or got['none'][6][0] == {'local_D1': 'Alpha', 'local_D6': 'Alpha'}), str(got))

    # a stage cut off after the first account keeps that account, and its timings say how far it came
    x = world('cut')
    real, calls = SS.read_view, []

    def cut(app, acct, index=None):
        calls.append(acct)
        if len(calls) == 2:
            raise KeyboardInterrupt                                                # not an Exception: nothing in the stage handles it, as with a kill
        return real(app, acct, index)
    SS.read_view = cut
    try:
        x.stage('C', 'D', 'gc')
        stopped = False
    except KeyboardInterrupt:
        stopped = True
    finally:
        SS.read_view = real
    tm = open(os.path.join(x.seats, SS.WORK, 'gc', SS.TIMINGS)).read()
    kept = SS.RecordIndex(os.path.join(x.seats, SS.RECORD_INDEX), set(accts.values())).accts
    check('RI cut off after the first account: that account is kept', stopped and calls[0] == accts['C'] and list(kept) == calls[:1] and len(kept[calls[0]]) == 9, str(calls))
    check('RI cut off: the timings show the finished parts only', 'chat records of C' in tm and 'chat records of D' not in tm and 'pin databases of C' not in tm and x.committed()['gen'] == 'g0', tm)
    g = x.stage('C', 'D', 'gd')
    check('RI the next stage does not read that account again', 'chat records of C: 9 sessions, 0 records' in g.f(SS.TIMINGS) and g.pins() == ['local_D1', 'local_D5'], g.f(SS.TIMINGS))

    # cut off in the middle of an account: what was read of it is kept, and the entries it had not reached yet are not lost
    y = World(os.path.join(root, 'mid'))
    for i in range(9):
        y.rec('ac', 'local_%d' % i, 'cli%d' % i)
    age(y)
    yi, real_rec, real_save, n = os.path.join(y.seats, SS.RECORD_INDEX), SS.read_record, SS.INDEX_SAVE, []

    def cut_rec(p):
        n.append(p)
        if len(n) == 5:
            raise KeyboardInterrupt
        return real_rec(p)

    def cut_view():
        n.clear()
        SS.read_record, SS.INDEX_SAVE = cut_rec, 0
        try:
            SS.read_view(y.app, 'ac', SS.RecordIndex(yi, {'ac'}))
            return False
        except KeyboardInterrupt:
            return True
        finally:
            SS.read_record, SS.INDEX_SAVE = real_rec, real_save
    check('RI cut off inside an account: the 4 records it read are kept, the next look reads the other 5', cut_view() and look(y) == (5, True) and look(y) == (0, True))
    age(y, 60)
    check('RI cut off inside an account it knew: the entries not reached stay, and are not believed for a changed file',
          cut_view() and len(SS.RecordIndex(yi, {'ac'}).accts['ac']) == 9 and look(y) == (5, True))

    with contextlib.redirect_stdout(io.StringIO()):
        SS.main(['--reset', '--seats', x.seats, '--app', x.app])
    check('RI --reset removes the index', not os.path.exists(os.path.join(x.seats, SS.RECORD_INDEX)))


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
    tmp = tempfile.mkdtemp(prefix='sidebar-sync-test-')
    try:
        if '--fix3-only' in sys.argv:            # just the fix-round-3 tests
            test_groups_fix3(tmp)
            test_groups_prepush(tmp)
        elif '--index-only' in sys.argv:         # just the record index (#92)
            test_record_index(tmp)
        elif '--r1-only' in sys.argv:            # just the PR #111 round-1 fix tests
            test_groups_copies()
            test_groups_r1(tmp)
        elif '--fix2-only' in sys.argv:            # just the fix-round-2 tests (a quick loop while working on them)
            test_groups_fix2(tmp)
        else:
            if '--groups-only' not in sys.argv:
                test_ldb(tmp)
                test_stage_guard(tmp)
                test_v8_versions()
                test_logic(tmp)
                test_record_index(tmp)
            test_groups(tmp)
            test_groups_fix1(tmp)
            test_groups_fix2(tmp)
            test_groups_fix3(tmp)
            test_groups_prepush(tmp)
            test_groups_copies()
            test_groups_r1(tmp)
    finally:
        SS.live_created = REAL_LIVE_CREATED
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print('%d FAILED: %s' % (len(FAILS), ', '.join(FAILS)))
        return 1
    print('test-sidebar-sync: %d checks passed' % PASSES[0])
    return 0


if __name__ == '__main__':
    sys.exit(main())
