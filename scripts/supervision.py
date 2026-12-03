#!/usr/bin/env python3
"""Small, local, file-backed review protocol. No model API or background process."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import uuid


class Invalid(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Invalid(message)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    data = encoded(value)
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def local_file(root, value):
    require(isinstance(value, str) and value, 'Expected nonempty workspace-relative file path')
    rel = Path(value)
    require(not rel.is_absolute() and '..' not in rel.parts, 'Absolute/traversal input path rejected')
    candidate = root / rel
    require(candidate.resolve().is_relative_to(root.resolve()), 'Input leaves workspace')
    # No symlinks: record stable, explicit file identities rather than mutable aliases.
    require(not any(p.is_symlink() for p in [candidate, *candidate.parents] if p != root.parent),
            'Symlink input rejected')
    require(candidate.is_file(), f'Missing file: {value}')
    return candidate


@contextmanager
def locked(run):
    require(run.is_dir(), 'Run does not exist')
    with (run / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def config(run):
    value = read_json(run / 'run.json')
    require(isinstance(value, dict) and value.get('schema') == 1, 'Unsupported run schema')
    return value


def rounds(run):
    return sorted(p for p in run.iterdir() if re.fullmatch(r'r\d{3}', p.name) and p.is_dir())


def verify_round(directory, staged_round=None):
    manifest = read_json(directory / 'manifest.json')
    require(isinstance(manifest, dict) and isinstance(manifest.get('files'), list)
            and manifest['files'], 'Invalid snapshot manifest')
    require(type(manifest.get('round')) is int and
            (manifest['round'] == staged_round if staged_round is not None else directory.name == f"r{manifest['round']:03}"),
            'Round directory mismatch')
    body = {k: v for k, v in manifest.items() if k != 'snapshot_id'}
    require(digest(encoded(body)) == manifest['snapshot_id'], 'Manifest integrity mismatch')
    for item in manifest['files']:
        data = local_file(directory, item['snapshot']).read_bytes()
        require(digest(data) == item['sha256'], f"Snapshot changed: {item['snapshot']}")
    return manifest


def freshness(cfg, manifest):
    root = Path(cfg['workspace'])
    changed = []
    for item in manifest['files']:
        try:
            same = digest(local_file(root, item['source']).read_bytes()) == item['sha256']
        except (OSError, Invalid):
            same = False
        if not same:
            changed.append(item['source'])
    return changed


def review_in(directory):
    return read_registered_review(directory / 'review')


def read_registered_review(directory):
    saved = directory / 'record.json'
    if not saved.exists():
        require(not directory.exists(), 'Review directory exists but registration is missing')
        return None
    record = read_json(saved)
    data = (directory / 'review.json').read_bytes()
    require(digest(data) == record['review_sha256'], 'Saved review integrity mismatch')
    checklist = (directory / 'checklist.md').read_bytes()
    require(digest(checklist) == record['checklist_sha256'], 'Saved checklist integrity mismatch')
    review = json.loads(data)
    require(record['snapshot_id'] == review['snapshot_id'], 'Review registration mismatch')
    return review


def progress(run):
    """Reconcile only an explicitly recorded interrupted publication, never lost history."""
    head = read_json(run / 'progress.json')
    require(isinstance(head, dict) and head.get('schema') == 1 and type(head.get('round')) is int,
            'Invalid progress anchor; preserve records and investigate')
    pending = head.get('pending')
    if not pending:
        return head
    require(isinstance(pending, dict) and pending.get('kind') in ('candidate', 'review'), 'Invalid pending publication')
    number = pending['round']
    require(type(number) is int and number == head['round'] + (pending['kind'] == 'candidate'),
            'Pending round mismatch')
    directory = run / f'r{number:03}'
    target = directory if pending['kind'] == 'candidate' else directory / 'review'
    if not target.exists():
        rel = Path(pending['staging'])
        require(not rel.is_absolute() and '..' not in rel.parts, 'Invalid publication staging path')
        staging = run / rel
        expected_parent = run if pending['kind'] == 'candidate' else directory
        require(staging.parent == expected_parent and staging.is_dir() and not staging.is_symlink(),
                'Pending publication and staging data missing; cannot infer previous acceptance')
        staged_manifest = verify_round(staging, number) if pending['kind'] == 'candidate' else verify_round(directory)
        require(staged_manifest['snapshot_id'] == pending['snapshot_id'], 'Staged snapshot mismatch')
        if pending['kind'] == 'review':
            require(read_registered_review(staging) is not None and
                    digest((staging / 'review.json').read_bytes()) == pending['review_sha256'], 'Staged review mismatch')
        staging.rename(target)
    manifest = verify_round(directory)
    require(manifest['snapshot_id'] == pending['snapshot_id'], 'Pending snapshot mismatch')
    if pending['kind'] == 'review':
        require(review_in(directory) is not None and
                digest((target / 'review.json').read_bytes()) == pending['review_sha256'], 'Pending review mismatch')
    head = {**head, 'round': number, 'snapshot_id': pending['snapshot_id'],
            'review_sha256': pending['review_sha256']}
    head['pending'] = None
    write_json(run / 'progress.json', head)
    return head


def publish(run, staging, target, kind, number, snapshot_id, review_sha256=None):
    head = progress(run)
    pending = {'kind': kind, 'round': number, 'snapshot_id': snapshot_id, 'review_sha256': review_sha256,
               'staging': str(staging.relative_to(run))}
    write_json(run / 'progress.json', {**head, 'pending': pending})
    staging.rename(target)
    progress(run)


def checked_history(run, cfg):
    head = progress(run)
    history = rounds(run)
    require(len(history) == head['round'], 'Published round missing or unregistered; preserve history')
    previous_manifest = previous_review = None
    for number, directory in enumerate(history, 1):
        require(directory.name == f'r{number:03}', 'Round history has a gap')
        manifest = verify_round(directory)
        if previous_manifest:
            require(previous_review is not None, 'Previous review is missing')
            expected = {'snapshot_id': previous_manifest['snapshot_id'],
                        'review_sha256': digest((history[number - 2] / 'review' / 'review.json').read_bytes())}
            require(manifest.get('previous') == expected, 'Previous review chain mismatch')
        else:
            require(manifest.get('previous') is None, 'Unexpected predecessor')
        review = review_in(directory)
        if review:
            validate_review(review, manifest, previous_review)
            record = read_json(directory / 'review' / 'record.json')
            require(nonempty(record.get('reviewer_id')) and record['reviewer_id'] != cfg['executor_id']
                    and review.get('reviewer_id') == record['reviewer_id'], 'Invalid reviewer registration')
        previous_manifest, previous_review = manifest, review
    if history:
        require(previous_manifest['snapshot_id'] == head['snapshot_id'], 'Latest snapshot anchor mismatch')
        actual_review = digest((history[-1] / 'review' / 'review.json').read_bytes()) if previous_review else None
        require(actual_review == head['review_sha256'], 'Latest review missing or differs from committed anchor')
    else:
        require(head['snapshot_id'] is None and head['review_sha256'] is None, 'Empty history anchor mismatch')
    return history


def inspect(run):
    cfg = config(run)
    history = checked_history(run, cfg)
    if not history:
        return {'status': 'awaiting_candidate', 'run': str(run), 'round': 0}
    directory = history[-1]
    manifest = verify_round(directory)
    changed = freshness(cfg, manifest)
    review = review_in(directory)
    if changed:
        state = 'stale'
    elif not review:
        state = 'awaiting_review'
    else:
        state = {'pass': 'passed', 'revise': 'needs_revision', 'blocked': 'blocked'}[review['verdict']]
    return {'status': state, 'run': str(run), 'round': manifest['round'],
            'snapshot_id': manifest['snapshot_id'], 'changed_sources': changed,
            'remaining_rounds': cfg['max_rounds'] - len(history),
            'review': str(directory / 'review' / 'review.json') if review else None}


def initialize(args):
    root = Path(args.workspace).resolve()
    require(root.is_dir(), 'Workspace does not exist')
    require(1 <= args.max_rounds <= 10, 'max-rounds must be 1..10')
    require(args.executor_id.strip(), 'executor-id is required')
    anchors = []
    for key in ('goal', 'plan'):
        value = getattr(args, key)
        data = local_file(root, value).read_bytes()
        require(data.strip(), f'{key} is empty')
        anchors.append({'kind': key, 'source': value, 'sha256': digest(data)})
    run_id = args.run_id or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8]
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}', run_id), 'Invalid run-id')
    parent = root / '.supervision'
    require(not parent.is_symlink(), 'Symlink run root rejected')
    parent.mkdir(exist_ok=True)
    run = parent / run_id
    require(not run.exists(), 'Run already exists; do not overwrite')
    staging = Path(tempfile.mkdtemp(prefix='.init-', dir=parent))
    try:
        write_json(staging / 'run.json', {'schema': 1, 'created_at': stamp(), 'workspace': str(root),
                   'executor_id': args.executor_id, 'model_policy': 'inherit_invoking_task',
                   'max_rounds': args.max_rounds, 'anchors': anchors})
        write_json(staging / 'progress.json', {'schema': 1, 'round': 0, 'snapshot_id': None,
                                              'review_sha256': None, 'pending': None})
        # Publish a complete run directory; directory rename never replaces a nonempty run.
        staging.rename(run)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return {'run': str(run), 'status': 'awaiting_candidate', 'model_policy': 'inherit_invoking_task'}


def submit(run, args):
    cfg = config(run)
    root = Path(cfg['workspace'])
    history = checked_history(run, cfg)
    require(len(history) < cfg['max_rounds'], 'Round limit reached; retain unresolved result')
    if history:
        inspect(run)
        require(review_in(history[-1]) is not None, 'Review pending; review the existing snapshot first')
    spec = read_json(args.inputs)
    require(isinstance(spec, dict), 'inputs must be an object')
    require(isinstance(spec.get('artifacts'), list) and spec['artifacts'], 'Declare at least one artifact')
    require(isinstance(spec.get('evidence'), list), 'Declare evidence array, even when empty')
    sources = [(a['kind'] + '.md', a['source'], a['sha256']) for a in cfg['anchors']]
    for kind in ('artifacts', 'evidence'):
        for value in spec[kind]:
            local_file(root, value)
            require(Path(value).parts[0] != '.supervision', 'Do not submit protocol files as candidates')
            sources.append((kind + '/' + value, value, None))
    sources.append(('execution.md', spec.get('notes'), None))
    require(len({str(Path(x[1])) for x in sources}) == len(sources), 'Duplicate input files')
    number = len(history) + 1
    staging = Path(tempfile.mkdtemp(prefix='.candidate-', dir=run))
    publication_started = False
    try:
        items = []
        for target, source, expected in sources:
            data = local_file(root, source).read_bytes()
            sha = digest(data)
            require(expected is None or sha == expected, 'Goal/plan changed; start a new scoped run')
            dest = staging / target
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            items.append({'snapshot': target, 'source': source, 'sha256': sha, 'bytes': len(data)})
        predecessor = None
        if history:
            predecessor = {'snapshot_id': verify_round(history[-1])['snapshot_id'],
                           'review_sha256': digest((history[-1] / 'review' / 'review.json').read_bytes())}
        body = {'schema': 1, 'round': number, 'created_at': stamp(), 'files': items, 'previous': predecessor}
        manifest = {**body, 'snapshot_id': digest(encoded(body))}
        require(not freshness(cfg, manifest), 'Input changed during snapshot; retry after writer settles')
        write_json(staging / 'manifest.json', manifest)
        index = '# Complete snapshot inventory\n\nRead goal and plan first; derive your own checklist.\n\n'
        index += '\n'.join(f"- `{x['snapshot']}` ({x['bytes']} bytes), source: `{x['source']}`" for x in items)
        index += '\n\nAn index entry is not proof of reading. Inspect later corrections before claiming evidence is absent.\n'
        (staging / 'index.md').write_text(index, encoding='utf-8')
        target_dir = run / f'r{number:03}'
        publication_started = True
        publish(run, staging, target_dir, 'candidate', number, manifest['snapshot_id'])
    finally:
        if staging.exists() and not publication_started:
            shutil.rmtree(staging)
    return {'round': number, 'snapshot_id': manifest['snapshot_id'], 'directory': str(target_dir),
            'manifest': str(target_dir / 'manifest.json'), 'status': 'awaiting_review'}


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_review(review, manifest, previous):
    require(isinstance(review, dict), 'Review must be an object')
    require(type(review.get('round')) is int and review['round'] == manifest['round'], 'Wrong round')
    require(review.get('snapshot_id') == manifest['snapshot_id'], 'Wrong snapshot')
    require(review.get('verdict') in ('pass', 'revise', 'blocked'), 'Invalid verdict')
    require(nonempty(review.get('summary')), 'Missing review summary')
    for key in ('checks', 'findings', 'resolutions', 'files_read', 'limitations'):
        require(isinstance(review.get(key), list), f'{key} must be an array')
    require(review['checks'], 'No acceptance checks')
    require(all(nonempty(x) for x in review['limitations']), 'Invalid limitation')
    declared = {x['snapshot'] for x in manifest['files']}
    require(all(nonempty(x) and x in declared for x in review['files_read']), 'Unknown files_read path')
    require({'goal.md', 'plan.md'} <= set(review['files_read']), 'Goal and plan must be reviewed')
    for check in review['checks']:
        require(isinstance(check, dict) and check.get('status') in ('pass', 'fail', 'unknown') and
                nonempty(check.get('requirement')) and nonempty(check.get('evidence')), 'Invalid check')
    ids = []
    for finding in review['findings']:
        require(isinstance(finding, dict), 'Invalid finding')
        require(finding.get('severity') in ('blocking', 'minor'), 'Invalid severity')
        require(all(nonempty(finding.get(k)) for k in ('id', 'location', 'evidence', 'impact', 'fix', 'recheck')),
                'Finding needs id/location/evidence/impact/fix/recheck')
        ids.append(finding['id'])
    require(len(ids) == len(set(ids)), 'Duplicate finding IDs')
    prior = {x['id'] for x in previous['findings'] if x['severity'] == 'blocking'} if previous else set()
    # Carry an unresolved prior issue even if a later reviewer accidentally omits it from findings.
    if previous:
        prior |= {x['id'] for x in previous['resolutions'] if x['status'] == 'open'}
    resolved = {}
    for entry in review['resolutions']:
        require(isinstance(entry, dict) and nonempty(entry.get('id')) and
                entry.get('status') in ('fixed', 'open', 'withdrawn') and nonempty(entry.get('evidence')),
                'Invalid resolution')
        require(entry['id'] not in resolved, 'Duplicate resolution')
        resolved[entry['id']] = entry['status']
    require(set(resolved) == prior, 'Resolve every prior blocking finding, without invented IDs')
    blockers = any(x['severity'] == 'blocking' for x in review['findings'])
    unpassed = any(x['status'] != 'pass' for x in review['checks'])
    open_prior = 'open' in resolved.values()
    if review['verdict'] == 'pass':
        require(not blockers and not unpassed and not open_prior, 'Pass conflicts with unresolved checks/findings')
        require(set(review['files_read']) == declared, 'Pass requires declared reading coverage of every input')
    if review['verdict'] == 'revise':
        require(blockers or unpassed or open_prior, 'Revise requires a substantive unresolved item')


def register_review(run, args):
    cfg = config(run)
    history = checked_history(run, cfg)
    require(history, 'No candidate')
    directory = history[-1]
    manifest = verify_round(directory)
    require(not (directory / 'review').exists(), 'Review already registered; preserve it and create a new round')
    require(nonempty(args.reviewer_id) and args.reviewer_id != cfg['executor_id'], 'Independent reviewer ID required')
    # Preserve a completed review of its frozen version even if live sources changed.
    # inspect() will return stale, never passed, and a new snapshot can then be submitted.
    review = read_json(args.review)
    previous = review_in(history[-2]) if len(history) > 1 else None
    validate_review(review, manifest, previous)
    require('reviewer_id' not in review or review['reviewer_id'] == args.reviewer_id, 'Reviewer ID mismatch')
    checklist = Path(args.checklist).read_bytes()
    require(checklist.strip(), 'Independent checklist is empty')
    review['reviewer_id'] = args.reviewer_id
    data = encoded(review)
    staging = Path(tempfile.mkdtemp(prefix='.review-', dir=directory))
    publication_started = False
    try:
        (staging / 'review.json').write_bytes(data)
        (staging / 'checklist.md').write_bytes(checklist)
        write_json(staging / 'record.json', {'registered_at': stamp(), 'reviewer_id': args.reviewer_id,
                   'snapshot_id': manifest['snapshot_id'], 'review_sha256': digest(data),
                   'checklist_sha256': digest(checklist), 'model_policy': cfg['model_policy']})
        publication_started = True
        publish(run, staging, directory / 'review', 'review', manifest['round'], manifest['snapshot_id'], digest(data))
    finally:
        if staging.exists() and not publication_started:
            shutil.rmtree(staging)
    return inspect(run)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    for key in ('workspace', 'goal', 'plan', 'executor-id'):
        init.add_argument('--' + key, required=True)
    init.add_argument('--run-id')
    init.add_argument('--max-rounds', type=int, default=3)
    for name in ('submit', 'record-review', 'status'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--run', required=True)
        if name == 'submit':
            cmd.add_argument('--inputs', required=True)
        if name == 'record-review':
            for key in ('review', 'checklist', 'reviewer-id'):
                cmd.add_argument('--' + key, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'init':
            result = initialize(args)
        else:
            run = Path(args.run).resolve()
            with locked(run):
                result = {'submit': submit, 'record-review': register_review,
                          'status': lambda r, a: inspect(r)}[args.command](run, args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({'status': 'error', 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
