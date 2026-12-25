"""Issue #93: only synthetic seats, session records and LevelDB stores. No app is launched."""
import base64
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import warnings

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location('sidebar_fixtures', HERE / 'test-sidebar-sync.py')
fx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fx)
SS = fx.SS
GEN = '20261215-120000-abcd'
NEXT = '20261215-130000-abcd'
C = ['local_c1', 'local_c2', 'local_c3']
D = ['local_d1', 'local_d2', 'local_d3']
PINS = {'cli1': True, 'cli2': True, 'cli3': True, 'unrelated': True}


def put(path, obj):
    path.write_text(json.dumps(obj, indent=2), encoding='utf-8', newline='')


class UnpinAll(unittest.TestCase):
    def setUp(self):
        # The existing fixture builder passes bare open() handles to json.dump. Limit the filter to that module.
        scope = warnings.catch_warnings()
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        warnings.filterwarnings('ignore', category=ResourceWarning, module='^sidebar_fixtures$')

    def world(self, cur=(), baseline=C, state=PINS, previous=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.seats, self.app = self.root / 'seats', self.root / 'app'
        w = fx.World(tmp.name)
        w.seat('C', 'ac', list(cur))
        w.seat('D', 'ad', D + ['foreign'])
        for n in '123':
            w.rec('ac', 'local_c' + n, 'cli' + n)
            w.rec('ad', 'local_d' + n, 'cli' + n)
        put(self.app / 'config.json', {'lastKnownAccountUuid': 'ac'})
        put(self.app / 'claude_desktop_config.json', {'preferences': {'epitaxyPrefs': {SS.CFG_PIN: list(cur)}}})
        w.state(dict(state), previous)
        w.marker('C', w.baseline('C', baseline), dep=GEN, at=10)
        self.w = w
        return w

    def switch(self):
        g = self.w.stage('C', 'D', GEN)
        self.assertEqual(g.rc, 0)
        self.w.install(g, 'D')
        put(self.app / 'config.json', {'lastKnownAccountUuid': 'ad'})
        return g

    def confirm(self, seat='C', gen=GEN, expect=1):
        before = (self.seats / SS.STATE).read_bytes()
        run = subprocess.run([sys.executable, '-I', '-B', str(HERE / 'sidebar-sync.py'), '--root', str(self.root),
                              '--confirm-unpin-all', seat, '--gen', gen], capture_output=True, text=True)
        self.assertEqual(run.returncode, expect, run.stdout + run.stderr)
        if expect:
            self.assertEqual((self.seats / SS.STATE).read_bytes(), before)
        return run.stdout

    def test_wipe_is_reported_and_pins_return_unless_confirmed(self):
        w = self.world()
        g = self.switch()
        self.assertFalse(g.staged)
        self.assertEqual(w.committed()['pins'], PINS)
        self.assertIn('edits on C not synced', g.out)
        self.assertEqual(g.f(SS.DECISION)['not_synced'], ['C'])
        self.assertIn("--confirm-unpin-all 'C' --gen " + GEN, g.f('report.txt'))
        self.assertEqual(fx.seat_pins(w, 'D'), D + ['foreign'])
        again = w.stage('D', 'C', NEXT)
        self.assertEqual(again.pins(), C)
        self.assertEqual(again.result['not_synced'], [])
        self.assertNotIn('held_unpin', w.committed()['seats']['C'])
        self.confirm()   # the old command cannot undo the newer state

    def test_confirm_once_then_propagate_on_reentry(self):
        w = self.world()
        self.switch()
        self.assertIn('Confirmed 3 unpins', self.confirm(expect=0))
        self.assertEqual(w.committed()['pins'], {'cli1': False, 'cli2': False, 'cli3': False, 'unrelated': True})
        self.assertEqual(fx.seat_pins(w, 'D'), D + ['foreign'])
        self.confirm()  # replay
        w.marker('D', SS.jread(self.seats / 'D' / SS.BASELINE), dep=NEXT, at=20)
        again = w.stage('D', 'C', NEXT)
        self.assertFalse(again.staged)
        w.install(again, 'C')
        w.marker('C', SS.jread(self.seats / 'C' / SS.BASELINE), dep='g3', at=30)
        last = w.stage('C', 'D', 'g3')
        self.assertEqual(last.pins(), ['foreign'])  # both staged databases agree
        config = json.loads(base64.b64decode(last.f('config.json')['b64']))
        self.assertEqual(config['preferences']['epitaxyPrefs'][SS.CFG_PIN], ['foreign'])

    def test_partial_removal_even_of_many_and_last_single_pin_are_ordinary(self):
        for cur, baseline, expected in [([C[2]], C, [D[2], 'foreign']), ([], C[:1], D[1:] + ['foreign'])]:
            w = self.world(cur, baseline)
            g = self.switch()
            self.assertEqual(g.result['not_synced'], [])
            self.assertNotIn('held_unpin', w.committed()['seats']['C'])
            self.assertEqual(g.pins(), expected)
            self.confirm()

    def test_continued_lineage_and_verifier_exclusions(self):
        w = self.world(baseline=C[:1], previous={'C': {'dep': 'prior', 'base': 'b1', 'observed': C}})
        d = self.seats / SS.WORK / 'prior'
        d.mkdir(parents=True)
        put(d / SS.PENDING_DROPPED, {'target': 'C', 'baseline_gen': 'b1',
                                     'created': {'ls': 111, 'idb': 222}, 'dropped': [C[2]]})
        self.switch()
        self.assertEqual(w.committed()['pins'], PINS)
        self.assertIn('Confirmed 2 unpins', self.confirm(expect=0))
        self.assertTrue(w.committed()['pins']['cli3'])

    def test_no_invented_removals_or_resurrection_of_an_explicit_unpin(self):
        w = self.world(state={'cli3': False})
        w.drop_rec('ac', C[1])
        self.switch()
        self.assertEqual(w.committed()['pins'], {'cli1': True, 'cli2': True, 'cli3': False})
        self.confirm(expect=0)
        self.assertEqual(w.committed()['pins'], {'cli1': False, 'cli2': True, 'cli3': False})

    def test_reject_stale_evidence_without_writing_state(self):
        for case in ('lock', 'wrong-seat', 'wrong-gen', 'failed-install', 'no-install', 'owner', 'live-login',
                     'baseline', 'marker', 'refill', 'mapping', 'late-drop', 'manifest', 'forget'):
            with self.subTest(case=case):
                w = self.world()
                g = self.switch()
                src = self.seats / 'C'
                if case == 'lock':
                    (self.seats / '.seat-write.lock').touch()
                elif case == 'failed-install':
                    (self.seats / '.install-failed.json').touch()
                elif case == 'no-install':
                    (Path(g.dir) / SS.INSTALL).unlink()
                elif case == 'owner':
                    (src / 'owner-uuid.txt').write_text('new-owner')
                elif case == 'live-login':
                    put(self.app / 'config.json', {'lastKnownAccountUuid': 'ac'})
                elif case == 'baseline':
                    w.baseline('C', C, gen='different')
                elif case == 'marker':
                    w.marker('C', w.baseline('C', C), dep=NEXT)
                elif case == 'refill':
                    w.set_pins('C', C[:1])
                elif case == 'mapping':
                    w.rec('ac', C[1], 'replacement')
                elif case == 'late-drop':
                    put(Path(g.dir) / SS.PENDING_DROPPED, {'target': 'C', 'baseline_gen': 'b1',
                                                           'created': {'ls': 111, 'idb': 222}, 'dropped': [C[0]]})
                elif case == 'manifest':
                    w.set_pins('C', [], manifest=(2, 3))
                elif case == 'forget':
                    (src / SS.DEPARTURE).unlink()
                self.confirm(seat='D' if case == 'wrong-seat' else 'C', gen=NEXT if case == 'wrong-gen' else GEN)

    def test_past_or_overtaken_marker_never_authorizes_a_late_wipe(self):
        for overtaken in (False, True):
            w = self.world()
            if overtaken:
                w.marker('D', w.baseline('D', []), dep='later', at=20)
            else:
                w.marker('C', w.baseline('C', C), dep='older')
            g = self.switch()
            self.assertNotIn('--confirm-unpin-all', g.f('report.txt'))
            self.assertEqual(w.committed()['pins'], PINS)
            self.confirm()


if __name__ == '__main__':
    unittest.main()
