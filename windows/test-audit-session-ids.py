"""Synthetic CLI checks for the offline session ID audit. No profiles or real session IDs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

SCRIPT = Path(__file__).with_name('audit-session-ids.py')
A, B, C, D = ('local_' + str(uuid.UUID(int=i)) for i in (10, 11, 12, 13))


class AuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root / 'claude-code-sessions'

    def record(self, acct, name, workspace='org', **fields):
        p = self.index / acct / workspace / (name + '.json')
        p.parent.mkdir(parents=True, exist_ok=True)
        record = dict(sessionId=name, cliSessionId='private-cli', title='private-title')
        record.update(fields)
        p.write_text(json.dumps(record), encoding='utf-8-sig')
        return p

    def run_audit(self, status, *, contains=(), excludes=()):
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.root.rglob('*') if not p.is_symlink()}
        before = snapshot()
        run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--snapshot', str(self.root)],
                             capture_output=True, text=True)
        self.assertEqual(snapshot(), before)
        self.assertEqual(run.stderr, '')
        self.assertEqual(run.returncode, status, run.stdout)
        for secret in (str(self.root), 'private', 'local_', 'account-x'):
            self.assertNotIn(secret, run.stdout.lower())
        for phrase in contains:
            self.assertIn(phrase, run.stdout)
        for phrase in excludes:
            self.assertNotIn(phrase, run.stdout)
        return json.loads(run.stdout.splitlines()[0])

    def test_counts_links_not_seat_pairs_and_never_rekeys(self):
        self.record('account-x', A)
        self.record('account-y', A.upper())
        self.record('account-z', A)
        self.record('account-x', B)
        self.record('account-y', B, cliSessionId='different')
        self.record('account-y', C, spawnedFrom={'sessionId': A}, startChain={'firstSessionId': B})
        notes = self.root / 'side-session-notes' / A
        notes.mkdir(parents=True)
        (notes / 'private.txt').write_bytes(b'not metadata')
        (self.root / 'git-worktrees.json').write_text(json.dumps({A: [A, {'session': B}], 'extra': C}))
        (self.index / 'account-x' / 'org' / (C + '.jsonl')).write_bytes(b'not metadata')
        self.assertEqual(self.run_audit(1), {
            'account_folders': 3, 'accounts_with_records': 3, 'anomalies': 0, 'records_without_cli_id': 0,
            'cross_account_filenames': 2, 'shared_session_ids': 2, 'shared_with_one_cli_id': 1,
            'shared_with_notes_directory': 1, 'shared_mentioned_in_worktrees': 2,
            'spawned_from_references_to_shared': 1, 'start_chain_references_to_shared': 1,
        })

    def test_same_account_and_shared_cli_only_are_not_cross_account_ids(self):
        self.record('account-x', A)
        self.record('account-x', A, workspace='other')
        self.record('account-y', B)
        result = self.run_audit(0)
        self.assertEqual(result['shared_session_ids'], 0)
        self.assertEqual(result['cross_account_filenames'], 0)
        self.assertIsNone(result['shared_with_notes_directory'])
        self.assertIsNone(result['shared_mentioned_in_worktrees'])

    def test_missing_cli_id_does_not_hide_confirmed_sharing(self):
        self.record('account-x', A)
        self.record('account-y', A, cliSessionId=None)
        self.record('account-y', B, cliSessionId='  ')
        # An omitted field is valid too (the fixture helper normally supplies it).
        self.record('account-x', C).write_text(json.dumps({'sessionId': C}))
        result = self.run_audit(1, contains=('Review shared references',), excludes=('Incomplete:',))
        self.assertEqual(result['shared_session_ids'], 1)
        self.assertEqual(result['shared_with_one_cli_id'], 0)
        self.assertEqual(result['records_without_cli_id'], 3)
        self.assertEqual(result['anomalies'], 0)

    def test_missing_cli_id_does_not_make_distinct_sessions_incomplete(self):
        self.record('account-x', A, cliSessionId='')
        self.record('account-y', B)
        result = self.run_audit(0, excludes=('Incomplete:', 'Review shared references'))
        self.assertEqual(result['shared_session_ids'], 0)
        self.assertEqual(result['records_without_cli_id'], 1)
        self.assertEqual(result['anomalies'], 0)

    def test_mismatched_missing_and_corrupt_records_are_not_clean(self):
        self.record('account-x', A)
        self.record('account-y', A).write_bytes(b'{"private":')
        self.record('account-y', B, sessionId=A)
        self.record('account-y', C, sessionId=None)
        self.record('account-y', D, cliSessionId=[])
        (self.root / 'git-worktrees.json').write_bytes(b'not json')
        result = self.run_audit(2, contains=('Review shared references', 'Incomplete:'),
                                excludes=('at least two accounts',))
        self.assertEqual(result['anomalies'], 5)
        self.assertEqual(result['records_without_cli_id'], 0)
        self.assertEqual(result['cross_account_filenames'], 1)
        self.assertEqual(result['shared_session_ids'], 1)
        self.assertIsNone(result['shared_mentioned_in_worktrees'])

    def test_missing_and_single_account_are_incomplete(self):
        self.assertGreater(self.run_audit(2)['anomalies'], 0)
        self.record('account-x', A)
        self.assertEqual(self.run_audit(2, contains=('at least two accounts',))['accounts_with_records'], 1)

    def test_linked_record_is_not_opened(self):
        actual = self.record('account-x', A)
        self.record('account-y', B)
        try:
            (self.index / 'account-y' / 'org' / actual.name).symlink_to(actual)
        except OSError:
            self.skipTest('creating links needs privileges on this Windows host')
        result = self.run_audit(2)
        self.assertEqual(result['shared_session_ids'], 0)
        self.assertEqual(result['anomalies'], 1)


if __name__ == '__main__':
    unittest.main()
