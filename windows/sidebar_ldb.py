"""LevelDB reader and a guarded one-batch writer for the Claude desktop app's sidebar pin stores. Stdlib only.

Used by sidebar-sync.py (issue #10). Ported from the proof-of-concept (ldb_read.py, idb_put.py) and made manifest-aware:
the reader follows CURRENT -> MANIFEST (VersionEdits: log number, prev log number, last sequence, new/deleted files), reads the
live tables plus the logs leveldb itself would replay, and verifies every log CRC and every table-block CRC (a flipped bit is an
LdbError, not a wrong value). The writer appends ONE batch to the single recovery log of a STAGING copy and refuses (LdbError, nothing written) in every case it
cannot prove safe.

Never open a live database with this module's writer: the caller works on a copy only.
"""
import contextlib
import hashlib
import io
import os
import re
import struct
import tempfile

BLOCK = 32768
TABLE_MAGIC = bytes.fromhex('57fb808b247547db')


class LdbError(Exception):
    """The database is not in a shape this module can read or safely write."""


# ---- primitives ----------------------------------------------------------------------------------------------------------

def varint(b, i):
    r = s = 0
    while True:
        if i >= len(b):
            raise LdbError('truncated varint')
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if not c & 0x80:
            return r, i
        if s > 70:
            raise LdbError('varint too long')


def uvarint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def lp_slice(b, i):
    n, i = varint(b, i)
    if i + n > len(b):
        raise LdbError('truncated slice')
    return b[i:i + n], i + n


def snappy_decompress(b):
    n, i = varint(b, 0)
    out = bytearray()
    while i < len(b):
        tag = b[i]
        i += 1
        t = tag & 3
        if t == 0:
            ln = tag >> 2
            if ln >= 60:
                nb = ln - 59
                ln = int.from_bytes(b[i:i + nb], 'little')
                i += nb
            ln += 1
            if i + ln > len(b):
                raise LdbError('bad snappy literal')
            out += b[i:i + ln]
            i += ln
            continue
        if t == 1:
            ln = ((tag >> 2) & 7) + 4
            off = ((tag >> 5) << 8) | b[i]
            i += 1
        elif t == 2:
            ln = (tag >> 2) + 1
            off = int.from_bytes(b[i:i + 2], 'little')
            i += 2
        else:
            ln = (tag >> 2) + 1
            off = int.from_bytes(b[i:i + 4], 'little')
            i += 4
        if off == 0 or off > len(out):
            raise LdbError('bad snappy offset')
        for _ in range(ln):  # byte-wise: copies may overlap
            out.append(out[-off])
    if len(out) != n:
        raise LdbError('snappy length mismatch')
    return bytes(out)


_T = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0x82F63B78 if _c & 1 else _c >> 1
    _T.append(_c)


def crc32c(b):
    c = 0xFFFFFFFF
    for x in b:
        c = _T[(c ^ x) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def mask_crc(c):
    return ((((c >> 15) | (c << 17)) & 0xFFFFFFFF) + 0xA282EAD8) & 0xFFFFFFFF


# ---- tables --------------------------------------------------------------------------------------------------------------

def _read_block(f, off, size):
    f.seek(off)
    raw = f.read(size + 5)
    if len(raw) != size + 5:
        raise LdbError('short block')
    data, ctype = raw[:size], raw[size]
    if mask_crc(crc32c(raw[:size + 1])) != struct.unpack('<I', raw[size + 1:])[0]:       # leveldb's block trailer: masked crc32c of the block bytes + the type byte
        raise LdbError('block checksum mismatch')
    if ctype == 1:
        data = snappy_decompress(data)
    elif ctype != 0:
        raise LdbError('unknown compression %d' % ctype)
    return data


def _block_entries(data):
    if len(data) < 4:
        raise LdbError('short block')
    nrest = struct.unpack('<I', data[-4:])[0]
    end = len(data) - 4 - 4 * nrest
    if end < 0:
        raise LdbError('bad restart array')
    i, key = 0, b''
    while i < end:
        shared, i = varint(data, i)
        unshared, i = varint(data, i)
        vlen, i = varint(data, i)
        if shared > len(key) or i + unshared + vlen > end:
            raise LdbError('bad block entry')
        key = key[:shared] + data[i:i + unshared]
        i += unshared
        yield key, data[i:i + vlen]
        i += vlen


def read_table(path, data=None, source=None):
    """Yield (user_key, seq, type, value) from a table, a small immutable image, or a verified seekable stream."""
    try:
        with (contextlib.nullcontext(source) if source is not None else
              open(path, 'rb') if data is None else io.BytesIO(data)) as f:
            f.seek(-48, 2)
            foot = f.read(48)
            if foot[-8:] != TABLE_MAGIC:
                raise LdbError('bad table magic: %s' % os.path.basename(path))
            _, j = varint(foot, 0)
            _, j = varint(foot, j)
            ioff, j = varint(foot, j)
            isz, j = varint(foot, j)
            for _, h in _block_entries(_read_block(f, ioff, isz)):
                doff, k = varint(h, 0)
                dsz, k = varint(h, k)
                for ikey, val in _block_entries(_read_block(f, doff, dsz)):
                    if len(ikey) < 8:
                        raise LdbError('short internal key')
                    tagnum = struct.unpack('<Q', ikey[-8:])[0]
                    yield ikey[:-8], tagnum >> 8, tagnum & 0xFF, val
    except (OSError, struct.error, IndexError) as e:
        raise LdbError('%s: %s' % (os.path.basename(path), e))


# ---- logs ----------------------------------------------------------------------------------------------------------------

def log_damaged_mid(path):
    """True when the log has damage with a CRC-valid record in a later block (see _scan_log_ex); False for a clean log and for a torn or garbage tail."""
    return _scan_log_ex(path)[3]


def log_records(path):
    """-> (records, clean). Every complete, CRC-valid logical record in a leveldb log file; `clean` is False when anything follows the
    last good record (a torn or corrupt tail, an unfinished fragment). A zero-filled tail (block padding) is clean."""
    recs, clean, _ = _scan_log(path)
    return recs, clean


def _scan_log(path):
    """-> (records, clean, end): log_records plus `end`, the file offset just after the last complete logical record (where THIS reader stops).
    It stops at the FIRST damaged or incomplete record (see _scan_log_ex for whether the damage is mid-file)."""
    recs, clean, end, _ = _scan_log_ex(path)
    return recs, clean, end


def _valid_record_from(data, start):
    """True when a CRC-valid FULL or FIRST-fragment record starts at a position a leveldb reader would reach in a block at or after offset `start` (a multiple of BLOCK):
    each later block is walked record by record from its start; a CRC mismatch or an impossible header ends the walk of that block (leveldb drops the rest of it)."""
    for b in range(start, len(data), BLOCK):
        pos, end_b = b, min(b + BLOCK, len(data))
        while pos + 7 <= end_b:
            crc, ln, typ = struct.unpack('<IHB', data[pos:pos + 7])
            if typ not in (1, 2, 3, 4) or pos + 7 + ln > end_b:
                break
            if mask_crc(crc32c(bytes([typ]) + data[pos + 7:pos + 7 + ln])) != crc:
                break
            if typ in (1, 2):
                return True
            pos += 7 + ln
    return False


def _scan_log_ex(path, guard=None):
    """-> (records, clean, end, damaged_mid): the log's complete logical records, `end` (the file offset just after the last complete logical record, where THIS reader stops),
    and whether the damage is MID-FILE. The scanner stops at the FIRST damaged or incomplete record. leveldb's own recovery skips the rest of that 32 KB block and goes on
    reading, so records written after the damage are seen by leveldb and NOT by this scanner. `clean` False and `damaged_mid` False is a torn or garbage TAIL (nothing valid
    after the damage): the records returned equal leveldb's view. `damaged_mid` True means a CRC-valid record exists in a LATER block: the records returned are only those that
    precede the damage and the snapshot may be stale."""
    with open(path, 'rb') as f:
        data = f.read()
    if guard is not None:
        guard.check(path, hashlib.sha256(data))
    recs, pos, frag, clean, end = [], 0, None, True, 0
    while pos < len(data):
        left = BLOCK - pos % BLOCK
        if left < 7:                                     # block trailer padding
            if any(data[pos:pos + left]):
                clean = False
                break
            pos += left
            continue
        if pos + 7 > len(data):
            clean = not any(data[pos:])
            break
        crc, ln, typ = struct.unpack('<IHB', data[pos:pos + 7])
        if typ == 0 and ln == 0 and crc == 0:            # zero fill
            clean = not any(data[pos:])
            break
        if typ not in (1, 2, 3, 4) or ln > left - 7 or pos + 7 + ln > len(data):
            clean = False
            break
        payload = data[pos + 7:pos + 7 + ln]
        if mask_crc(crc32c(bytes([typ]) + payload)) != crc:
            clean = False
            break
        pos += 7 + ln
        if typ == 1:
            if frag is not None:
                clean = False
                break
            recs.append(payload)
            end = pos
        elif typ == 2:
            if frag is not None:
                clean = False
                break
            frag = payload
        elif typ == 3:
            if frag is None:
                clean = False
                break
            frag += payload
        else:
            if frag is None:
                clean = False
                break
            recs.append(frag + payload)
            frag = None
            end = pos
    if frag is not None:
        clean = False
    damaged_mid = (not clean) and _valid_record_from(data, (pos // BLOCK + 1) * BLOCK)
    return recs, clean, end, damaged_mid


def decode_batch(rec):
    """-> (seq, [(type, key, value|None)])."""
    if len(rec) < 12:
        raise LdbError('short batch')
    seq, cnt = struct.unpack('<QI', rec[:12])
    i, ops = 12, []
    for _ in range(cnt):
        if i >= len(rec):
            raise LdbError('truncated batch')
        t = rec[i]
        i += 1
        k, i = lp_slice(rec, i)
        v = None
        if t == 1:
            v, i = lp_slice(rec, i)
        elif t != 0:
            raise LdbError('bad batch op %d' % t)
        ops.append((t, k, v))
    if i != len(rec):
        raise LdbError('trailing bytes in batch')
    return seq, ops


# ---- manifest ------------------------------------------------------------------------------------------------------------

class Manifest:
    def __init__(self):
        self.clean = True
        self.number = 0
        self.comparator = ''
        self.log_number = 0
        self.prev_log_number = 0
        self.next_file = 0
        self.last_sequence = 0
        self.files = {}        # table number -> level


def read_manifest(d, guard=None):
    try:
        path = os.path.join(d, 'CURRENT')
        with open(path, 'rb') as f:
            data = f.read()
        if guard is not None:
            guard.check(path, hashlib.sha256(data))
        cur = data.decode('ascii').strip()
    except (OSError, UnicodeDecodeError) as e:
        raise LdbError('CURRENT unreadable: %s' % e)
    m = re.fullmatch(r'MANIFEST-(\d+)', cur)
    if not m:
        raise LdbError('CURRENT names no manifest: %r' % cur)
    mf = Manifest()
    mf.number = int(m.group(1))
    try:
        recs, mf.clean, _, damaged_mid = _scan_log_ex(os.path.join(d, cur), guard)
        if damaged_mid:
            raise LdbError('manifest damaged before its end')
    except OSError as e:
        raise LdbError('manifest unreadable: %s' % e)
    if not recs:
        raise LdbError('manifest is empty')
    for rec in recs:                                      # a torn manifest tail is ignored, as leveldb does
        i = 0
        while i < len(rec):
            tag, i = varint(rec, i)
            if tag == 1:
                s, i = lp_slice(rec, i)
                mf.comparator = s.decode('latin-1')
            elif tag == 2:
                mf.log_number, i = varint(rec, i)
            elif tag == 3:
                mf.next_file, i = varint(rec, i)
            elif tag == 4:
                mf.last_sequence, i = varint(rec, i)
            elif tag == 5:
                _, i = varint(rec, i)
                _, i = lp_slice(rec, i)
            elif tag == 6:
                _, i = varint(rec, i)
                n, i = varint(rec, i)
                mf.files.pop(n, None)
            elif tag == 7:
                lvl, i = varint(rec, i)
                n, i = varint(rec, i)
                _, i = varint(rec, i)
                _, i = lp_slice(rec, i)
                _, i = lp_slice(rec, i)
                mf.files[n] = lvl
            elif tag == 9:
                mf.prev_log_number, i = varint(rec, i)
            else:
                raise LdbError('unknown manifest tag %d' % tag)
    return mf


def _file_no(name, ext):
    m = re.fullmatch(r'(\d+)\.' + ext, name)
    return int(m.group(1)) if m else None


def recovery_logs(d, mf):
    """The .log files leveldb replays when it opens this database: number >= the manifest's log number, or == its prev log number."""
    out = []
    for name in os.listdir(d):
        n = _file_no(name, 'log')
        if n is not None and (n >= mf.log_number or n == mf.prev_log_number):
            out.append((n, os.path.join(d, name)))
    return sorted(out)


def table_path(d, n):
    for ext in ('ldb', 'sst'):
        p = os.path.join(d, '%06d.%s' % (n, ext))
        if os.path.exists(p):
            return p
    raise LdbError('live table %06d is missing' % n)


class _VerifiedTableStream:
    """Serve random reads from the very chunks fingerprinted in the full-file pass.
    Keep one chunk in RAM. The temporary index contains hashes only, never table data.
    """
    CHUNK = 1024 * 1024

    def __init__(self, f, sums, size):
        self.f, self.sums, self.size = f, sums, size
        self.pos, self.index, self.chunk = 0, None, b''

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_END:
            offset += self.size
        elif whence != os.SEEK_SET:
            raise ValueError('unsupported seek mode')
        if offset < 0:
            raise LdbError('short table')
        self.pos = offset
        return offset

    def read(self, size):
        end = min(self.size, self.pos + size)
        parts = []
        while self.pos < end:
            idx, offset = divmod(self.pos, self.CHUNK)
            if idx != self.index:
                self.f.seek(idx * self.CHUNK)
                chunk = self.f.read(self.CHUNK)
                self.sums.seek(idx * 32)
                want = min(self.CHUNK, self.size - idx * self.CHUNK)
                if len(chunk) != want or hashlib.sha256(chunk).digest() != self.sums.read(32):
                    raise LdbError('%s changed during staging' % os.path.basename(self.f.name))
                self.index, self.chunk = idx, chunk
            take = min(end - self.pos, len(self.chunk) - offset)
            parts.append(self.chunk[offset:offset + take])
            self.pos += take
        return b''.join(parts)


class StageGuard:
    """One store, one stage, never persisted. Keep the pin rows (including tombstones) and the
    maximum sequence of ALL rows of CRC-checked tables. Reuse only for byte-identical files.
    A fresh manifest and recovery logs are decoded on every pass; the only permitted change is
    the exact batch appended to the staging log. Never trust filenames, timestamps or size alone.
    """
    # Bound the extra memory for reading and hashing the *same* immutable bytes. Oversize
    # tables keep the streaming CRC/decode path on every pass instead of being cached.
    MAX_TABLE = 8 * 1024 * 1024

    def __init__(self, keep):
        self.keep = keep
        self.hashes = {}
        self.tables = {}
        self.logs = None

    def fork(self):
        """A guard with the same proofs for ONE staging copy: what is appended to that copy is not expected of the next one."""
        g = StageGuard(self.keep)
        g.hashes, g.tables, g.logs = {n: h.copy() for n, h in self.hashes.items()}, self.tables, self.logs
        return g

    def check(self, path, digest):
        name = os.path.basename(path)
        if self.logs is None:                    # never overwrite a proof, even on retry after a failed first read
            self.hashes.setdefault(name, digest)
        if name not in self.hashes or self.hashes[name].digest() != digest.digest():
            raise LdbError('%s changed during staging' % name)

    def appended(self, path, out):
        self.hashes[os.path.basename(path)].update(out)

    def table(self, path):
        name = os.path.basename(path)
        with open(path, 'rb') as f:
            # Size only selects the bounded reader; it is never an integrity proof.
            if os.fstat(f.fileno()).st_size > self.MAX_TABLE:
                return 0, self._stream(path)
            data = f.read(self.MAX_TABLE + 1)
            if len(data) > self.MAX_TABLE:        # grew between fstat and read
                return 0, self._stream(path)
        self.check(path, hashlib.sha256(data))
        if name not in self.tables:
            high, rows = 0, []
            for k, seq, t, v in read_table(path, data):
                high = max(high, seq)
                if self.keep(k):
                    rows.append((k, seq, t, v))
            self.tables[name] = high, rows
        return self.tables[name]

    def _stream(self, path):
        # The table reader seeks (footer, index, blocks). Plain before/after hashes
        # miss an in-place change restored between them. Check each chunk *before*
        # decoding it against the same bytes used for the full-file fingerprint.
        chunk_size = _VerifiedTableStream.CHUNK
        # At 32 bytes/MiB, the 1 MiB index budget covers a 32 GiB table before a spill.
        with open(path, 'rb') as f, tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as sums:
            digest, size = hashlib.sha256(), 0
            for chunk in iter(lambda: f.read(chunk_size), b''):
                digest.update(chunk)
                sums.write(hashlib.sha256(chunk).digest())
                size += len(chunk)
            self.check(path, digest)
            yield from read_table(path, None, _VerifiedTableStream(f, sums, size))
        # The path that will be installed must still match, even after a rename
        # or a change to a chunk the decoder already consumed or never reads.
        digest = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(chunk_size), b''):
                digest.update(chunk)
        self.check(path, digest)


class Snapshot:
    """The tables plus the records of the recovery log(s) that PRECEDE the first damaged record: .entries {user_key: (seq, value)} (deletions removed), .max_seq,
    .manifest, .logs [(n, path)], .clean, .damaged_mid. .clean True: this is what leveldb sees on open. .clean False and .damaged_mid False: a torn or garbage TAIL (nothing
    valid after the damage), so the records equal leveldb's view (writers still refuse it). .damaged_mid True: a later block holds a CRC-valid record that this reader does not
    see, so the snapshot may be STALE: a caller must not use it for a decision, only retry, report or refuse."""

    def __init__(self):
        self.entries = {}
        self.max_seq = 0
        self.manifest = None
        self.logs = []
        self.clean = True
        self.damaged_mid = False


def read_snapshot(d, guard=None):
    """-> Snapshot (see its docstring). Check `.damaged_mid` before trusting `.entries` for a decision (and `.clean` before writing): a mid-file damage means later writes may be missing."""
    # With a StageGuard, entries are projected onto its keys; max_seq still covers every key.
    mf = read_manifest(d, guard)
    snap = Snapshot()
    snap.manifest = mf
    snap.clean = mf.clean
    best = {}

    def take(k, seq, t, v):
        if seq > snap.max_seq:
            snap.max_seq = seq
        if guard is not None and not guard.keep(k):
            return
        if k not in best or seq > best[k][0]:
            best[k] = (seq, t, v)

    for n in sorted(mf.files):
        path = table_path(d, n)
        cached = guard.table(path) if guard is not None else None
        if cached is not None:
            high, rows = cached
            snap.max_seq = max(snap.max_seq, high)
        else:
            rows = read_table(path)
        for k, seq, t, v in rows:
            take(k, seq, t, v)
    snap.logs = recovery_logs(d, mf)
    if guard is not None:
        names = [os.path.basename(p) for _, p in snap.logs]
        if guard.logs is not None and guard.logs != names:
            raise LdbError('recovery logs changed during staging')
    for n, p in snap.logs:
        try:
            recs, clean, _, damaged_mid = _scan_log_ex(p, guard)
        except OSError as e:
            raise LdbError('log %06d unreadable: %s' % (n, e))
        if not clean:
            snap.clean = False
            if damaged_mid:
                snap.damaged_mid = True
        for rec in recs:
            seq, ops = decode_batch(rec)
            for j, (t, k, v) in enumerate(ops):
                take(k, seq + j, t, v)
    if guard is not None:
        guard.logs = names
    snap.entries = {k: (s, v) for k, (s, t, v) in best.items() if t == 1}
    return snap


def read_db(d):
    """-> {user_key: value}: the live contents of a leveldb directory."""
    return {k: v for k, (s, v) in read_snapshot(d).entries.items()}


def frame_record(data, pos=0):
    """The log-file bytes of ONE logical record `data` written at file offset `pos` (32 KB block framing, CRCs masked)."""
    first, out = True, bytearray()
    while True:
        left = BLOCK - pos % BLOCK
        if left < 7:
            out += b'\x00' * left
            pos += left
            continue
        cnt = min(len(data), left - 7)
        last = cnt == len(data)
        typ = (1 if last else 2) if first else (4 if last else 3)
        frag = data[:cnt]
        out += struct.pack('<IHB', mask_crc(crc32c(bytes([typ]) + frag)), cnt, typ) + frag
        pos += 7 + cnt
        data = data[cnt:]
        first = False
        if last:
            return bytes(out)


def create_db(d, puts):
    """Create a NEW, minimal leveldb directory `d` holding `puts` [(key, value)] (one log, one batch, no tables): synthetic fixtures for tests, so no real
    profile data is ever copied. Refuses a directory that already has files."""
    os.makedirs(d, exist_ok=True)
    if os.listdir(d):
        raise LdbError('refusing to create a database in a non-empty directory')
    batch = struct.pack('<QI', 1, len(puts))
    for k, v in puts:
        batch += b'\x01' + uvarint(len(k)) + k + uvarint(len(v)) + v
    cmp_name = b'leveldb.BytewiseComparator'
    edit = uvarint(1) + uvarint(len(cmp_name)) + cmp_name + uvarint(2) + uvarint(3) + uvarint(3) + uvarint(4) + uvarint(4) + uvarint(len(puts))
    with open(os.path.join(d, '000003.log'), 'wb') as f:
        f.write(frame_record(batch))
    with open(os.path.join(d, 'MANIFEST-000002'), 'wb') as f:
        f.write(frame_record(edit))
    with open(os.path.join(d, 'CURRENT'), 'wb') as f:
        f.write(b'MANIFEST-000002\n')
    open(os.path.join(d, 'LOCK'), 'wb').close()


# ---- guarded writer (staging copies only) ----------------------------------------------------------------------------------

def append_batch(d, puts, guard=None):
    """Append ONE write batch of `puts` [(key, value)] to the only recovery log of leveldb directory `d` (a staging copy) and return its
    sequence number. Refuses (LdbError, nothing written) unless exactly one recovery log exists (the only log leveldb replays), it has
    no torn tail, and its end is where a reader stops: a zero-filled tail other than valid block-trailer padding would hide the new batch, so it is refused. Sequence = max(manifest last sequence, highest live entry) + 1; one write, fsync, then CRCs and the keys are re-read."""
    if not puts:
        raise LdbError('nothing to write')
    if guard is not None and any(not guard.keep(k) for k, _ in puts):
        raise LdbError('key outside the staged projection')
    snap = read_snapshot(d, guard)
    mf = snap.manifest
    if len(snap.logs) != 1:
        raise LdbError('expected exactly one recovery log, found %d' % len(snap.logs))
    n, path = snap.logs[0]
    # Chromium opens its databases with reuse_logs, so the single log leveldb replays can be NEWER than the manifest's log number (a database that
    # has not rotated its log since it was created has log number 0 and one log). What matters is that it is the only log leveldb replays.
    if mf.prev_log_number not in (0, n):
        raise LdbError('the manifest names a previous log that is not the recovery log')
    if not snap.clean:
        raise LdbError('the recovery log has a torn tail')
    seq = max(mf.last_sequence, snap.max_seq) + 1
    batch = struct.pack('<QI', seq, len(puts))
    for k, v in puts:
        batch += b'\x01' + uvarint(len(k)) + k + uvarint(len(v)) + v
    # The new record goes at the physical end of the file, and a reader stops at the first zero header it meets. So the file's end must also be where a
    # reader stops: the end of the last good record, or valid block-trailer padding after it (fewer than 7 bytes to the block boundary). A zero-filled tail
    # of any other kind would hide the new batch, so refuse BEFORE writing.
    size = os.path.getsize(path)
    _, _, end, _ = _scan_log_ex(path, guard)
    left = BLOCK - end % BLOCK
    if end != size and not (left < 7 and size - end <= left):
        raise LdbError('the recovery log ends in %d bytes of padding that would hide a new batch' % (size - end))
    out = frame_record(batch, size)
    with open(path, 'ab') as f:
        f.write(out)
        f.flush()
        os.fsync(f.fileno())
    if guard is not None:
        guard.appended(path, out)
    after = read_snapshot(d, guard)              # fresh log CRCs and key readback; byte-check the tables again
    if not after.clean or after.max_seq < seq + len(puts) - 1:
        raise LdbError('the log does not re-read cleanly after the write')
    for k, v in puts:
        if after.entries.get(k, (0, None))[1] != v:
            raise LdbError('a written key does not read back')
    return seq


# ---- value codecs ------------------------------------------------------------------------------------------------------------

LS_ORIGIN = b'_https://claude.ai\x00\x01'


def ls_key(name):
    return LS_ORIGIN + name.encode('latin-1')


def ls_decode(b):
    if not b:
        return ''
    if b[0] == 1:
        return b[1:].decode('latin-1')
    if b[0] == 0:
        return b[1:].decode('utf-16-le')
    raise LdbError('unknown local storage value prefix %d' % b[0])


def ls_encode(s):
    try:
        return b'\x01' + s.encode('latin-1')
    except UnicodeEncodeError:
        return b'\x00' + s.encode('utf-16-le')


_IDB_NAME = 'store:pin-state:dframe-starred-code'
_IDB_TAIL = b'\x01' + bytes([len(_IDB_NAME)]) + _IDB_NAME.encode('utf-16-be')


def is_idb_pin_key(k):
    return len(k) == 4 + len(_IDB_TAIL) and k[0] == 0 and k[3] == 1 and k[4:] == _IDB_TAIL


def idb_pin_key(db):
    """The IndexedDB object-store data key of the pin state in `db` ({key: value}), or None unless exactly one key matches."""
    hits = [k for k in db if is_idb_pin_key(k)]
    return hits[0] if len(hits) == 1 else None


V8_VERSIONS = (0x0f, 0x10)       # the wire-format versions seen on real seats (seat A writes 0x0f, B-F 0x10); any other is refused by name


def _v8_tail(value):
    """-> (i, version, j): the V8 one-byte string that is the whole tail of `value` starts after `\\xff <version> "` at i, its text at j. LdbError (naming
    an unsupported version) otherwise."""
    i = value.find(b'\xff')
    while i != -1:
        if i + 2 < len(value) and value[i + 2] == 0x22:
            try:
                ln, j = varint(value, i + 3)
            except LdbError:
                ln = j = None
            if j is not None and j + ln == len(value):
                if value[i + 1] not in V8_VERSIONS:
                    raise LdbError('IndexedDB value uses V8 wire version 0x%02x, which is not supported (0x%s are)' % (value[i + 1], ', 0x'.join('%02x' % v for v in V8_VERSIONS)))
                return i, value[i + 1], j
        i = value.find(b'\xff', i + 1)
    raise LdbError('IndexedDB value is not a one-byte V8 string')


def idb_json(value):
    """The JSON text inside a V8-serialized one-byte string IndexedDB value (after the version varint and the envelope). LdbError if it is not one."""
    i, ver, j = _v8_tail(value)
    return value[j:].decode('latin-1')


def idb_replace(old, new_json):
    """`old` with its V8 one-byte string replaced by new_json (ASCII only); key, version prefix, envelope and the string's own header (including its
    wire version byte) kept. LdbError otherwise."""
    try:
        b = new_json.encode('ascii')
    except UnicodeEncodeError:
        raise LdbError('non-ASCII text in an IndexedDB value: not staged')
    i, ver, j = _v8_tail(old)
    return old[:i + 3] + uvarint(len(b)) + b
