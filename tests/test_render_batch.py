"""Render batches: one render split over several machines, finished when every machine is done,
failed frames collected into a retry batch.
    uv run python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault('MAZE_CONFIG_DIR', str(Path(_TMP.name) / 'config'))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.pipeline_mirror' / 'pipeline' / 'mazehub'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pipeline_app as pa  # noqa: E402

try:
    import PySide6  # noqa: F401
    HAVE_QT = True
except ImportError:
    HAVE_QT = False

NOW = time.mktime((2026, 11, 15, 12, 0, 0, 0, 0, -1))


def settings(frames=range(1, 11), passes=('/Render/beauty', '/Render/spec'), **kw):
    base = {'context': {'type': 'shot', 'name': 'SH010', 'rel_path': 'sequence/SH010', 'category': None},
            'mode': 'husk', 'usd_file': 'SH010_v001.usda', 'hip_file': None, 'render_name': '',
            'version': 3, 'houdini_version': '22.0', 'engine': 'xpu', 'render_order': 'pass_major',
            'resolution': {'mode': 'usd', 'width': 1920, 'height': 1080, 'percent': 50},
            'skip_sync_confirm': True, 'mplay': False, 'mplay_restart': 25, 'keep_awake': True,
            'keep_screen_on': True, 'save_log': True,
            'jobs': {p: list(frames) for p in passes}, 'rop_jobs': {}}
    base.update(kw)
    return base


class Split(unittest.TestCase):
    def test_machine_share_covers_everything_once(self):
        for count in range(1, 6):
            for frames in (range(1, 11), range(1001, 1012, 3), [5]):
                b = dict(settings(frames), machine_count=count)
                if len(list(frames)) < count:
                    continue
                seen = []
                for n in range(1, count + 1):
                    share = pa.machine_share(b, n)
                    self.assertEqual(share['/Render/beauty'], share['/Render/spec'])
                    seen += share['/Render/beauty']
                self.assertEqual(sorted(seen), list(frames))
                self.assertEqual(len(seen), len(set(seen)))

    def test_interleaved(self):
        b = dict(settings(range(1, 11)), machine_count=3)
        self.assertEqual(pa.machine_share(b, 1)['/Render/beauty'], [1, 4, 7, 10])
        self.assertEqual(pa.machine_share(b, 2)['/Render/beauty'], [2, 5, 8])
        with self.assertRaises(ValueError):
            pa.machine_share(b, 4)

    def test_uneven_retry_jobs(self):
        b = {'machine_count': 2, 'mode': 'husk', 'jobs': {'/a': [3, 9, 20], '/b': [9]}}
        self.assertEqual(pa.machine_share(b, 1), {'/a': [3, 20], '/b': []})
        self.assertEqual(pa.machine_share(b, 2), {'/a': [9], '/b': [9]})

    def test_frame_runs(self):
        self.assertEqual(pa.frame_runs([1, 4, 7, 10]), [(1, 10, 3)])
        self.assertEqual(pa.frame_runs([1, 5, 9, 10, 11, 12, 20]), [(1, 9, 4), (10, 12, 1), (20, 20, 1)])
        self.assertEqual(pa.frame_runs([7]), [(7, 7, 1)])
        self.assertEqual(pa.frame_runs([]), [])


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'proj'

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip(self):
        b = pa.create_render_batch(self.root, settings(), 3, now=NOW)
        self.assertEqual(b['id'], 'SH010_render_v003_20261115-120000')
        self.assertTrue((Path(b['_dir']) / 'logs').is_dir())
        loaded = pa.load_render_batch(b['_dir'])
        self.assertEqual(loaded['machine_count'], 3)
        self.assertEqual(loaded['jobs'], settings()['jobs'])
        self.assertNotIn('_dir', json.loads((Path(b['_dir']) / 'batch.json').read_text()))
        # The same project synced somewhere else resolves the context there.
        other = Path(self.tmp.name) / 'elsewhere'
        self.assertEqual(pa.batch_context_path(other, loaded), other / 'sequence' / 'SH010')
        again = pa.create_render_batch(self.root, settings(), 2, now=NOW)
        self.assertNotEqual(again['id'], b['id'])

    def test_validation(self):
        with self.assertRaises(ValueError):
            pa.create_render_batch(self.root, settings(frames=[]), 2)
        with self.assertRaises(ValueError):
            pa.create_render_batch(self.root, settings(), 0)
        bad = dict(settings(), schema=99, id='x', machine_count=2)
        with self.assertRaisesRegex(ValueError, 'update MazeHub'):
            pa.validate_batch(bad)
        d = self.root / 'mazehub' / 'render_batches' / 'broken'
        d.mkdir(parents=True)
        (d / 'batch.json').write_text('{oops')
        with self.assertRaises(ValueError):
            pa.load_render_batch(d)
        self.assertEqual(pa.list_render_batches(self.root), [])

    def test_slots_and_finishing(self):
        b = pa.create_render_batch(self.root, settings(), 2, now=NOW)
        self.assertEqual([s['state'] for s in pa.batch_slots(b, NOW)], ['free', 'free'])
        self.assertEqual(pa.next_free_machine(b, NOW), 1)
        with mock.patch.object(pa, 'machine_host', return_value='PC-A'):
            pa.write_machine_status(b, 1, now=NOW, state='running', frames_done=0, frames_total=10)
        self.assertEqual(pa.batch_slots(b, NOW + 60)[0]['state'], 'running')
        self.assertEqual(pa.next_free_machine(b, NOW + 60), 2)
        self.assertEqual(pa.batch_slots(b, NOW + 3600)[0]['state'], 'stale')
        self.assertIn('running on PC-A', pa.describe_slot(pa.batch_slots(b, NOW + 120)[0], NOW + 120))
        with mock.patch.object(pa, 'machine_host', return_value='PC-B'):
            pa.write_machine_status(b, 2, now=NOW, state='cancelled', frames_done=2)
        self.assertEqual(pa.batch_slots(b, NOW)[1]['state'], 'free')
        self.assertEqual(pa.batch_state(b, NOW), 'active')
        pa.write_machine_status(b, 1, now=NOW, state='done', frames_done=10,
                                failed=[{'key': '/Render/beauty', 'frame': 3, 'reason': 'GPU out of memory'}])
        pa.write_machine_status(b, 2, now=NOW, state='done', frames_done=10,
                                failed=[{'key': '/Render/spec', 'frame': 4, 'reason': 'exit code 1'},
                                        {'key': '/Render/beauty', 'frame': 4, 'reason': 'exit code 1'}])
        self.assertEqual(pa.batch_state(b, NOW), 'finished')
        self.assertIsNone(pa.next_free_machine(b, NOW))
        failed, details = pa.batch_failed_frames(b)
        self.assertEqual(failed, {'/Render/beauty': [3, 4], '/Render/spec': [4]})
        self.assertEqual(len(details), 3)
        retry = pa.retry_batch_settings(b)
        self.assertEqual(retry['jobs'], {'/Render/beauty': [3, 4], '/Render/spec': [4]})
        self.assertEqual(retry['version'], 3)
        rb = pa.create_render_batch(self.root, retry, 2, retry_of=b['id'], now=NOW)
        self.assertEqual(rb['id'], b['id'] + '_retry1')
        self.assertEqual(rb['retry_of'], b['id'])
        listed = pa.list_render_batches(self.root, now=NOW)
        self.assertEqual({x['id']: x['_state'] for x in listed},
                         {b['id']: 'finished', rb['id']: 'active'})

    def _out(self, b, key, frame, mtime, size=10):
        f = pa.batch_output_file(self.root, b, key, frame)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b'x' * size)
        os.utime(f, (mtime, mtime))
        return f

    def test_resume_share_from_render_folder(self):
        b = pa.create_render_batch(self.root, settings(), 2, now=NOW)
        self.assertEqual(pa.batch_output_file(self.root, b, '/Render/beauty', 3),
                         self.root / 'sequence' / 'SH010' / 'houdini' / 'render' / 'SH010_v003'
                         / 'beauty' / 'SH010_beauty_v003_0003.exr')
        # Nothing rendered yet: the whole share.
        self.assertEqual(pa.resume_share(self.root, b, 1), (pa.machine_share(b, 1), 0, None))
        self._out(b, '/Render/beauty', 1, NOW + 10)
        self._out(b, '/Render/spec', 1, NOW + 20)
        self._out(b, '/Render/beauty', 3, NOW + 30)  # newest: may be cut off, rendered again
        self._out(b, '/Render/spec', 3, NOW + 25, size=0)  # empty: not finished
        self._out(b, '/Render/beauty', 5, NOW - 60)  # older than the batch: an earlier render
        self._out(b, '/Render/beauty', 2, NOW + 40)  # machine 2's frame: ignored
        remaining, skipped, rerender = pa.resume_share(self.root, b, 1)
        self.assertEqual(remaining, {'/Render/beauty': [3, 5, 7, 9], '/Render/spec': [3, 5, 7, 9]})
        self.assertEqual(skipped, 2)
        self.assertEqual(rerender, ('/Render/beauty', 3))
        # Everything there: only the newest file is left.
        for k in ('/Render/beauty', '/Render/spec'):
            for i, f in enumerate((1, 3, 5, 7, 9)):
                self._out(b, k, f, NOW + 100 + i + (50 if k == '/Render/spec' and f == 7 else 0))
        remaining, skipped, rerender = pa.resume_share(self.root, b, 1)
        self.assertEqual(remaining, {'/Render/beauty': [], '/Render/spec': [7]})
        self.assertEqual(skipped, 9)

    def test_resume_share_hrender(self):
        s = settings(jobs={}, mode='hrender', usd_file=None, hip_file='shot.hip', render_name='fx look',
                     rop_jobs={'/out/karma|/Render/beauty': {'rop': '/out/karma', 'pass': '/Render/beauty',
                                                             'type': 'karma', 'frames': list(range(1, 9))},
                               '/out/mantra|': {'rop': '/out/mantra', 'pass': '', 'type': 'ifd',
                                                'frames': list(range(1, 9))}})
        b = pa.create_render_batch(self.root, s, 2, now=NOW)
        f = self._out(b, '/out/mantra|', 2, NOW + 5)
        self.assertEqual(f.parent.name, 'mantra')
        self.assertEqual(f.parent.parent.name, 'SH010_fx_look_v003')
        self._out(b, '/out/karma|/Render/beauty', 2, NOW + 6)
        self._out(b, '/out/karma|/Render/beauty', 4, NOW + 7)
        remaining, skipped, rerender = pa.resume_share(self.root, b, 2)
        self.assertEqual(remaining, {'/out/karma|/Render/beauty': [4, 6, 8], '/out/mantra|': [4, 6, 8]})
        self.assertEqual((skipped, rerender), (2, ('/out/karma|/Render/beauty', 4)))
        self.assertEqual(pa.frame_runs(remaining['/out/mantra|']), [(4, 8, 2)])

    def test_new_run_resets_status(self):
        b = pa.create_render_batch(self.root, settings(), 2, now=NOW)
        pa.write_machine_status(b, 1, now=NOW, state='running', frames_done=3,
                                failed=[{'key': '/Render/beauty', 'frame': 1, 'reason': 'x'}])
        st = pa.write_machine_status(b, 1, now=NOW + 5, new_run=True, state='running', frames_done=3)
        self.assertNotIn('failed', st)
        self.assertEqual(st['frames_done'], 3)

    def test_hrender_retry(self):
        s = settings(jobs={}, mode='hrender', usd_file=None, hip_file='shot.hip',
                     rop_jobs={'/out/karma|/Render/beauty': {'rop': '/out/karma', 'pass': '/Render/beauty',
                                                             'type': 'karma', 'frames': list(range(1, 9))}})
        b = pa.create_render_batch(self.root, s, 2, now=NOW)
        self.assertEqual(pa.machine_share(b, 2), {'/out/karma|/Render/beauty': [2, 4, 6, 8]})
        pa.write_machine_status(b, 2, state='done',
                                failed=[{'key': '/out/karma|/Render/beauty', 'frames': [2, 4], 'reason': 'x'}])
        retry = pa.retry_batch_settings(b)
        self.assertEqual(retry['rop_jobs']['/out/karma|/Render/beauty']['frames'], [2, 4])

    def test_cleanup_and_delete(self):
        b = pa.create_render_batch(self.root, settings(), 1, now=NOW)
        pa.write_machine_status(b, 1, now=NOW, state='done')
        old = time.time() - 20 * 86400
        os.utime(Path(b['_dir']) / 'batch.json', (old, old))
        with mock.patch.object(pa, '_now_ts', side_effect=lambda now=None: NOW + 20 * 86400 if now is None else now):
            listed = pa.list_render_batches(self.root, now=NOW + 20 * 86400)
        self.assertEqual(listed, [])
        root = pa.render_batches_dir(self.root)
        self.assertTrue((root / f'.deleted-{b["id"]}' / 'batch.json').is_file())  # soft delete
        b2 = pa.create_render_batch(self.root, settings(), 2)
        dest = pa.delete_render_batch(b2)
        self.assertTrue(dest.name.startswith('.deleted-'))
        self.assertTrue((dest / 'batch.json').is_file())

    def test_teams_card_batch(self):
        card = pa.build_render_card('SH010', 'a.usd', ['/R/beauty'], 1, 9, 1, 3, 'xpu', 0, '1:00:00',
                                    batch='SH010_render_v003_x · machine 2 of 4', total_frames=5)
        facts = {f['name']: f['value'] for f in card['sections'][0]['facts']}
        self.assertEqual(facts['Batch'], 'SH010_render_v003_x')
        self.assertEqual(facts['Machine'], 'Machine 2 of 4')
        details = {f['name']: f['value'] for f in card['sections'][1]['facts']}
        self.assertEqual(details['Total Frames'], '5')


@unittest.skipUnless(HAVE_QT, 'PySide6 not installed')
class BatchGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        import pipeline_gui
        cls.gui = pipeline_gui
        from test_render_usd import FakeKeepAwake, FakeSync, MAIN_USDA
        cls.FakeKeepAwake, cls.FakeSync, cls.MAIN_USDA = FakeKeepAwake, FakeSync, MAIN_USDA

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'proj'
        self.shot = self.root / 'sequence' / 'SH010'
        (self.shot / 'houdini' / 'USD').mkdir(parents=True)
        (self.shot / 'houdini' / 'render' / 'SH010_v002').mkdir(parents=True)
        (self.shot / 'houdini' / 'USD' / 'SH010_v001.usda').write_text(self.MAIN_USDA)
        self.husk = Path(self.tmp.name) / 'husk'
        self.husk.write_text('')
        os.environ['MAZE_PROJECT_ROOT'] = str(self.root)
        self.FakeKeepAwake.instances = []
        self.FakeSync.cancel = False
        self.FakeSync.created = []
        self.patches = [
            mock.patch('settings.find_husk', return_value=str(self.husk)),
            mock.patch('pipeline_app.KeepAwake', self.FakeKeepAwake),
            mock.patch.object(self.gui, 'SyncProgressDialog', self.FakeSync),

            mock.patch.object(self.gui.RenderPage, '_ask_frame_mismatch',
                              lambda page, msg, fix: self._mismatch(msg, fix)),
        ]
        self.mismatches, self.mismatch_answer = [], 'continue'
        for p in self.patches:
            p.start()
        self.page = self._new_page()
        self.launched = []

    def _mismatch(self, msg, fix):
        self.mismatches.append((msg, fix))
        return self.mismatch_answer

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.environ.pop('MAZE_PROJECT_ROOT', None)
        self.tmp.cleanup()

    def _new_page(self):
        page = self.gui.RenderPage(self.root, self.root / 'pipeline')
        self.addCleanup(page.deleteLater)
        page._ask_scan_references = lambda *a: False
        page._ask_full_scan_fallback = lambda *a: False
        page._batch_error = lambda msg: self.errors.append(msg)
        self.errors = getattr(self, 'errors', [])

        def fake_launch(commands, *a, **k):
            self.launched.append(commands)
            page._render_launched = True
        page._launch_render = fake_launch
        return page

    def _wait(self, cond, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            if cond():
                return True
            time.sleep(0.01)
        return False

    def _setup_render(self, page=None):
        page = page or self.page
        page.ctx_tabs.setCurrentIndex(0)
        page.shot_combo.setCurrentText('SH010')
        page.usd_combo.setCurrentText('SH010_v001.usda')
        self.assertTrue(self._wait(lambda: len(page._listed_passes()) == 2))
        page.frame_source_combo.setCurrentIndex(page.frame_source_combo.findData('custom'))
        page._set_frames(1, 9)
        page.version_combo.setCurrentIndex(page.version_combo.count() - 1)  # v003 (new)
        page.mplay_cb.setChecked(True)
        page.mplay_restart_spin.setValue(10)

    def _finish(self, page, failures=(), cancelled=False):
        page._render_meta = dict(getattr(page, '_render_meta', {}) or {}, cancelled=cancelled)
        page._render_thread = mock.Mock(failures=list(failures), skipped=[], commands=[])
        page._render_dialog = None
        page._on_render_finished(1 if failures else 0)

    def test_create_render_finish_and_retry(self):
        self._setup_render()
        page = self.page
        page._ask_machine_count = lambda settings, **kw: 3
        page._ask_render_first_slot = lambda batch: True
        page._create_batch_clicked()
        batches = pa.list_render_batches(self.root)
        self.assertEqual(len(batches), 1)
        batch = batches[0]
        self.assertEqual(batch['version'], 3)
        self.assertTrue(batch['mplay'])
        self.assertEqual(batch['mplay_restart'], 10)
        # Machine 1 started here: frames 1, 4, 7 for both passes, into the shared version folder.
        cmds = self.launched[-1]
        self.assertEqual(sorted({int(c[c.index('-f') + 1]) for c in cmds}), [1, 4, 7])
        self.assertEqual(len(cmds), 6)
        self.assertIn('--mplay-monitor', cmds[0])
        out = Path(cmds[0][cmds[0].index('-o') + 1])
        self.assertEqual(out.parent.parent.name, 'SH010_v003')
        self.assertIsNotNone(page._batch)
        self.assertFalse(page.batch_banner.isHidden())
        self.assertFalse(page.mplay_cb.isEnabled())
        self.assertFalse(page.keep_awake_cb.isEnabled())
        self.assertFalse(page.usd_combo.isEnabled())
        self.assertEqual(page.render_btn.text(), 'Render Machine 1 of 3')
        logs = list((Path(batch['_dir']) / 'logs').glob('machine_1_*.log'))
        self.assertEqual(len(logs), 1)
        self.assertFalse(list((self.shot / 'houdini' / 'render').rglob('*.log')))
        self.assertEqual(pa.read_machine_status(batch, 1)['state'], 'running')
        page._close_render_log()
        self._finish(page, failures=[{'pass': '/Render/passes/beauty', 'frame': 4, 'code': 139,
                                      'reason': 'GPU out of memory', 'index': 2}])
        self.assertIsNone(page._batch)
        self.assertTrue(page.batch_banner.isHidden())
        self.assertTrue(page.usd_combo.isEnabled())
        self.assertEqual(page.render_btn.text(), 'Render Selected Passes')
        status = pa.read_machine_status(batch, 1)
        self.assertEqual(status['state'], 'done')
        self.assertEqual(status['failed'], [{'key': '/Render/passes/beauty', 'frame': 4,
                                             'reason': 'GPU out of memory'}])
        # A second PC takes the next free machine through the Batches window.
        page2 = self._new_page()
        dlg = self.gui.BatchesDialog(page2)
        self.assertEqual(dlg._current['id'], batch['id'])  # the only active batch is preselected
        with mock.patch.object(pa, 'machine_host', return_value='PC-2'), \
                mock.patch.object(self.gui, 'machine_host', return_value='PC-2'):
            dlg._render_next()
            self.assertEqual(dlg.choice[1], 2)
            page2._render_batch_slot(*dlg.choice)
            self.assertEqual(sorted({int(c[c.index('-f') + 1]) for c in self.launched[-1]}), [2, 5, 8])
            self._finish(page2)
        page3 = self._new_page()
        page3._render_batch_slot(pa.load_render_batch(batch['_dir']), 3)
        self._finish(page3)
        listed = pa.list_render_batches(self.root)
        self.assertEqual(listed[0]['_state'], 'finished')
        # Re-render the failed frames as a new batch.
        page._ask_machine_count = lambda settings, **kw: kw['default']
        retry = page._create_retry_batch(listed[0])
        self.assertEqual(retry['jobs'], {'/Render/passes/beauty': [4]})
        self.assertEqual(retry['machine_count'], 1)

    def test_create_batch_warns_on_mismatch(self):
        self._setup_render()  # renders 1-9; the shot is the default 1001-1240
        page = self.page
        page._ask_machine_count = lambda settings, **kw: 2
        page._ask_render_first_slot = lambda batch: True
        self.mismatch_answer = 'cancel'
        page._create_batch_clicked()
        self.assertEqual(pa.list_render_batches(self.root), [])
        self.assertIn('rendering 1-9', self.mismatches[-1][0])
        self.assertIn('shot is 1001-1240', self.mismatches[-1][0])
        # Use Shot Range: the batch gets the shot's frames; rendering its slot isn't warned again.
        self.mismatch_answer = 'fix'
        count = len(self.mismatches)
        page._create_batch_clicked()
        self.assertEqual(len(self.mismatches), count + 1)
        batch = pa.list_render_batches(self.root)[0]
        frames = sorted({f for fr in batch['jobs'].values() for f in fr})
        self.assertEqual((frames[0], frames[-1]), (1001, 1240))

    def test_running_slot_on_other_pc_asks(self):
        self._setup_render()
        batch = pa.create_render_batch(self.root, self.page._collect_render_settings(), 2)
        with mock.patch.object(pa, 'machine_host', return_value='OTHER-PC'):
            pa.write_machine_status(batch, 1, state='running', frames_done=0)
        asked = []
        self.page._confirm_take_slot = lambda b, n, st: asked.append(st['host']) or False
        self.page._render_batch_slot(batch, 1)
        self.assertEqual(asked, ['OTHER-PC'])
        self.assertEqual(self.launched, [])
        self.assertIsNone(self.page._batch)

    def test_stale_slot_resumes_from_render_folder(self):
        self._setup_render()
        batch = pa.create_render_batch(self.root, self.page._collect_render_settings(), 3)
        with mock.patch.object(pa, 'machine_host', return_value='DEAD-PC'):
            pa.write_machine_status(batch, 1, state='running', frames_done=0)
        status_file = Path(batch['_dir']) / 'status' / 'machine_1.json'
        st = json.loads(status_file.read_text())
        st['updated_ts'] = 0  # silent for ages: stale
        status_file.write_text(json.dumps(st))
        t = time.time() + 5
        for i, (key, frame) in enumerate([('/Render/passes/beauty', 1), ('/Render/passes/utility', 1),
                                          ('/Render/passes/beauty', 4)]):
            f = pa.batch_output_file(self.root, batch, key, frame)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b'exr')
            os.utime(f, (t + i, t + i))
        logged = []
        page = self.page
        orig_log = page._log
        page._log = lambda msg: logged.append(msg) or orig_log(msg)
        page._render_batch_slot(batch, 1)
        cmds = self.launched[-1]
        jobs = sorted((c[c.index('--pass') + 1].split('/')[-1], int(c[c.index('-f') + 1])) for c in cmds)
        # Frame 1 is done; beauty 4 was the last file written, so it is rendered again.
        self.assertEqual(jobs, [('beauty', 4), ('beauty', 7), ('utility', 4), ('utility', 7)])
        self.assertIn('resuming, 2 already rendered', page.batch_banner_label.text())
        self.assertTrue(any('Resuming: 2 frames' in m and 'beauty frame 4 again' in m for m in logged))
        status = pa.read_machine_status(batch, 1)
        self.assertEqual((status['state'], status['frames_done'], status['frames_total']), ('running', 2, 6))
        self.assertEqual(status['host'], pa.machine_host())

    def test_first_take_ignores_render_folder(self):
        self._setup_render()
        batch = pa.create_render_batch(self.root, self.page._collect_render_settings(), 3)
        f = pa.batch_output_file(self.root, batch, '/Render/passes/beauty', 1)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b'exr')
        self.page._render_batch_slot(batch, 1)
        self.assertEqual(len(self.launched[-1]), 6)

    def test_settings_restored_and_not_saved(self):
        self._setup_render()
        page = self.page
        engine_before = page.render_engine_combo.currentData()
        s = page._collect_render_settings()
        s['engine'] = 'cpu'
        s['mplay'] = False
        batch = pa.create_render_batch(self.root, s, 2)
        self.FakeSync.cancel = True  # sync cancelled: slot given back, batch mode left
        page._render_batch_slot(batch, 2)
        self.assertIsNone(page._batch)
        self.assertEqual(pa.read_machine_status(batch, 2)['state'], 'cancelled')
        self.assertEqual(page.render_engine_combo.currentData(), engine_before)
        self.assertTrue(page.mplay_cb.isChecked())
        self.assertEqual(self._new_page().render_engine_combo.currentData(), engine_before)

    def test_missing_usd_refused(self):
        self._setup_render()
        s = self.page._collect_render_settings()
        s['usd_file'] = 'not_synced_yet.usd'
        batch = pa.create_render_batch(self.root, s, 2)
        self.page._render_batch_slot(batch, 1)
        self.assertTrue(any('not_synced_yet.usd' in e for e in self.errors))
        self.assertIsNone(pa.read_machine_status(batch, 1))
        self.assertIsNone(self.page._batch)


if __name__ == '__main__':
    unittest.main()
