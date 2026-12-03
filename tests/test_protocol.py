import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'supervision.py'
spec = importlib.util.spec_from_file_location('protocol', SCRIPT)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        for name, content in {'goal.md': 'Deliver correct result', 'plan.md': 'Execute then verify',
                              'result.md': 'candidate', 'raw.txt': 'raw evidence',
                              'notes.md': 'actual execution', 'checklist.md': 'independent criteria'}.items():
            (self.root / name).write_text(content)
        self.inputs = self.root / 'inputs.json'
        self.inputs.write_text(json.dumps({'artifacts': ['result.md'], 'evidence': ['raw.txt'], 'notes': 'notes.md'}))
        out = p.initialize(NS(workspace=str(self.root), goal='goal.md', plan='plan.md',
                              executor_id='executor-actual', run_id='trial', max_rounds=3))
        self.run = Path(out['run'])

    def tearDown(self):
        self.tmp.cleanup()

    def submit(self):
        with p.locked(self.run):
            return p.submit(self.run, NS(inputs=str(self.inputs)))

    def draft(self, verdict='pass'):
        manifest = p.verify_round(p.rounds(self.run)[-1])
        return {'round': manifest['round'], 'snapshot_id': manifest['snapshot_id'], 'verdict': verdict,
                'summary': 'Independent observation', 'checks': [{'requirement': 'correct result',
                'status': 'pass' if verdict == 'pass' else 'fail', 'evidence': 'raw.txt:1'}],
                'findings': [], 'resolutions': [], 'limitations': [],
                'files_read': [x['snapshot'] for x in manifest['files']]}

    def register(self, review, reviewer='supervisor-actual'):
        path = self.root / 'draft.json'
        path.write_text(json.dumps(review))
        with p.locked(self.run):
            return p.register_review(self.run, NS(review=str(path), checklist=str(self.root / 'checklist.md'),
                                                  reviewer_id=reviewer))

    def test_pass_then_change_evidence_invalidates_acceptance(self):
        self.submit()
        self.assertEqual(self.register(self.draft())['status'], 'passed')
        (self.root / 'raw.txt').write_text('late correction')
        self.assertEqual(p.inspect(self.run)['status'], 'stale')
        self.assertEqual(p.inspect(self.run)['changed_sources'], ['raw.txt'])
        self.submit()
        self.assertEqual(p.inspect(self.run)['status'], 'awaiting_review')

    def test_independent_reviewer_and_required_coverage(self):
        self.submit()
        with self.assertRaises(p.Invalid):
            self.register(self.draft(), 'executor-actual')
        missing = self.draft()
        missing['files_read'].remove('evidence/raw.txt')
        with self.assertRaises(p.Invalid):
            self.register(missing)
        unknown = self.draft()
        unknown['checks'][0]['status'] = 'unknown'
        with self.assertRaises(p.Invalid):
            self.register(unknown)
        wrong = self.draft()
        wrong['snapshot_id'] = 'other version'
        with self.assertRaises(p.Invalid):
            self.register(wrong)

    def test_repair_must_close_prior_blockers(self):
        self.submit()
        fail = self.draft('revise')
        fail['findings'] = [dict(id='F1', severity='blocking', location='result.md:1', evidence='raw.txt:1',
                                impact='wrong outcome', fix='correct result', recheck='compare raw evidence')]
        self.register(fail)
        (self.root / 'result.md').write_text('fixed candidate')
        self.submit()
        passed = self.draft()
        with self.assertRaises(p.Invalid):
            self.register(passed)
        passed['resolutions'] = [dict(id='F1', status='fixed', evidence='result.md now matches raw.txt')]
        self.assertEqual(self.register(passed)['status'], 'passed')
        self.assertEqual(p.review_in(self.run / 'r001')['verdict'], 'revise')

    def test_pending_and_round_limit(self):
        self.submit()
        with self.assertRaises(p.Invalid):
            self.submit()
        for i in range(3):
            self.register(self.draft('revise'))
            if i < 2:
                self.submit()
        with self.assertRaises(p.Invalid):
            self.submit()

    def test_corrupted_snapshots_and_reviews_fail_closed(self):
        self.submit()
        self.register(self.draft())
        saved = self.run / 'r001' / 'review' / 'review.json'
        saved.write_text('{}')
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)
        (self.run / 'r001' / 'artifacts' / 'result.md').write_text('tampered')
        with self.assertRaises(p.Invalid):
            p.verify_round(self.run / 'r001')

    def test_old_review_cannot_approve_new_round(self):
        self.submit()
        self.register(self.draft())
        self.submit()
        shutil.copytree(self.run / 'r001' / 'review', self.run / 'r002' / 'review')
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)
        with self.assertRaises(p.Invalid):
            self.submit()

    def test_missing_previous_registration_cannot_erase_blockers(self):
        self.submit()
        fail = self.draft('revise')
        fail['findings'] = [dict(id='F1', severity='blocking', location='result.md:1', evidence='raw.txt:1',
                                impact='wrong outcome', fix='correct result', recheck='compare evidence')]
        self.register(fail)
        self.submit()
        (self.run / 'r001' / 'review' / 'record.json').unlink()
        with self.assertRaises(p.Invalid):
            self.register(self.draft())
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)

    def test_deleted_prior_review_or_round_is_not_a_fresh_start(self):
        self.submit()
        self.register(self.draft('revise'))
        self.submit()
        shutil.rmtree(self.run / 'r001' / 'review')
        with self.assertRaises(p.Invalid):
            self.register(self.draft())
        shutil.rmtree(self.run / 'r001')
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)

    def test_deleted_latest_review_cannot_be_replaced_by_pass(self):
        self.submit()
        self.register(self.draft('revise'))
        shutil.rmtree(self.run / 'r001' / 'review')
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)
        with self.assertRaises(p.Invalid):
            self.register(self.draft())

    def test_deleted_tail_round_cannot_restore_old_pass(self):
        self.submit()
        self.register(self.draft())
        self.submit()
        self.register(self.draft('revise'))
        shutil.rmtree(self.run / 'r002')
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)
        with self.assertRaises(p.Invalid):
            self.submit()

    def test_missing_progress_anchor_never_reconstructed_from_directories(self):
        self.submit()
        self.register(self.draft())
        (self.run / 'progress.json').unlink()
        with self.assertRaises(FileNotFoundError):
            p.inspect(self.run)

    def test_publication_recovers_after_directory_rename_before_head_commit(self):
        original = p.write_json

        def fail_head_commit(path, value):
            if Path(path).name == 'progress.json' and value.get('round') == 1 and value.get('pending') is None:
                raise OSError('injected disk failure at head commit')
            return original(path, value)

        with patch.object(p, 'write_json', fail_head_commit):
            with self.assertRaises(OSError):
                self.submit()
        self.assertEqual(p.inspect(self.run)['status'], 'awaiting_review')
        draft = self.draft()
        with patch.object(p, 'write_json', fail_head_commit):
            with self.assertRaises(OSError):
                self.register(draft)
        self.assertEqual(p.inspect(self.run)['status'], 'passed')

    def test_lost_pending_publication_does_not_fall_back_to_old_pass(self):
        self.submit()
        self.register(self.draft())
        with patch.object(Path, 'rename', side_effect=OSError('injected rename failure')):
            with self.assertRaises(OSError):
                self.submit()
        head = p.read_json(self.run / 'progress.json')
        shutil.rmtree(self.run / head['pending']['staging'])
        with self.assertRaises(p.Invalid):
            p.inspect(self.run)

    def test_goal_change_cannot_silently_redefine_acceptance(self):
        (self.root / 'goal.md').write_text('new requirements')
        with self.assertRaises(p.Invalid):
            self.submit()
        self.assertEqual(p.rounds(self.run), [])

    def test_path_escape_and_symlink_rejected(self):
        with self.assertRaises(p.Invalid):
            p.local_file(self.root, '../outside')
        (self.root / 'alias').symlink_to(self.root / 'result.md')
        with self.assertRaises(p.Invalid):
            p.local_file(self.root, 'alias')

    def test_stale_pending_review_can_be_recorded_but_never_passed(self):
        self.submit()
        draft = self.draft()
        (self.root / 'result.md').write_text('changed while reviewing')
        self.assertEqual(self.register(draft)['status'], 'stale')
        self.submit()
        self.assertEqual(p.inspect(self.run)['status'], 'awaiting_review')

    def test_concurrent_submissions_publish_one_round(self):
        args = [sys.executable, str(SCRIPT), 'submit', '--run', str(self.run), '--inputs', str(self.inputs)]
        children = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        results = [(child.communicate(timeout=10), child.returncode) for child in children]
        self.assertEqual(sorted(x[1] for x in results), [0, 2])
        self.assertEqual(len(p.rounds(self.run)), 1)
        p.verify_round(self.run / 'r001')

    def test_killed_snapshot_writer_does_not_publish_partial_round(self):
        self.submit()
        self.register(self.draft('revise'))
        marker = self.root / 'before-publish'
        code = '''
import importlib.util, pathlib, sys, time
from types import SimpleNamespace as NS
spec = importlib.util.spec_from_file_location('p', sys.argv[1])
p = importlib.util.module_from_spec(spec); spec.loader.exec_module(p)
original = pathlib.Path.rename
def pause_before_publish(self, target):
    if self.name.startswith('.candidate-'):
        pathlib.Path(sys.argv[4]).write_text('ready')
        time.sleep(30)
    return original(self, target)
pathlib.Path.rename = pause_before_publish
with p.locked(pathlib.Path(sys.argv[2])):
    p.submit(pathlib.Path(sys.argv[2]), NS(inputs=sys.argv[3]))
'''
        child = subprocess.Popen([sys.executable, '-c', code, str(SCRIPT), str(self.run),
                                  str(self.inputs), str(marker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), 'Writer never reached the publication boundary')
            child.kill()
            child.communicate(timeout=5)
            # Recovery completes only the recorded, fully prepared publication.
            # It never reruns the executor's business actions.
            self.assertEqual(p.inspect(self.run)['round'], 2)
            self.assertEqual(p.inspect(self.run)['status'], 'awaiting_review')
            self.assertEqual(p.review_in(self.run / 'r001')['verdict'], 'revise')
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


if __name__ == '__main__':
    unittest.main()
