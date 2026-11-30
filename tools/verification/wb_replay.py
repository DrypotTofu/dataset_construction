import itertools, json, shutil, time
from pathlib import Path
from application.export.workbench import DatasetWorkbench, camera_key, flag
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex
from fastapi.testclient import TestClient
from domain.state_action import row_action

source = Path('sessions/validation_30hz_20261121_1736').resolve()
root = Path('var/wb-replay').resolve()
root.mkdir(exist_ok=True)
scratch = root / ('replay-' + str(time.time_ns())[-10:])
shutil.copytree(source, scratch, ignore=shutil.ignore_patterns(
    'alignment', 'annotations', 'episodes', 'dataset_export', '*.png', '*.jpg', '*.jpeg'))
app = TestClient(create_app(SessionIndex(scratch.parent)))
base = f'/api/v1/sessions/{scratch.name}'
api = base + '/workbench'
def call(method, path, **kwargs):
    response = app.request(method, path, **kwargs)
    if response.status_code >= 400:
        raise RuntimeError((response.status_code, response.text))
    return response.json()
def wait(job):
    while True:
        answer = call('GET', '/api/pipeline/' + job['id'] + '/status')
        if answer['status'] != 'running':
            log = app.get('/api/pipeline/' + job['id'] + '/log').text
            print(job['kind'], answer['status'], log[-1400:], flush=True)
            assert answer['status'] == 'done'
            return
        time.sleep(1)

print('Scratch:', scratch, flush=True)
assert not call('GET', api + '/alignment')['ready']
wait(call('POST', api + '/alignment/auto'))
status = call('GET', api + '/alignment')
assert status['gate_ok'] and len(status['streams']) == 4 and not status['reviewed'], status
wb = create_dataset_workbench(scratch)
row = len(wb.rows) // 2
grid = call('GET', base + f'/alignment/row/{row}')
wrist = next(s['id'] for s in status['streams'] if 'wrist' in s['id'])
match = grid['frame']['streams'][wrist]
adjust = dict(base_revision=0, workbench_key=status['key'], scope='stream', stream_id=wrist, anchor_sample_id=match['sample_id'],
              target_robot_timestamp_ns=str(int(match['aligned_timestamp_ns']) + 1_000_000))
preview = call('POST', base + '/alignment/adjustments/preview', json=adjust)
assert preview['can_apply'], preview['warnings']
assert app.post(base + '/alignment/adjustments', json=adjust).status_code == 409
assert app.post(base + '/alignment/adjustments', json=dict(adjust, target_robot_timestamp_ns='1', preview_proof=preview['preview_proof'])).status_code == 409
wait(call('POST', base + '/alignment/adjustments?background=true', json=dict(adjust, preview_proof=preview['preview_proof'])))
assert call('GET', api + '/alignment')['revision'] == 1
call('POST', base + '/alignment/undo')
assert call('GET', api + '/alignment')['revision'] == 0
call('POST', base + '/alignment/redo')
assert call('GET', api + '/alignment')['revision'] == 1
call('POST', base + '/alignment/undo')
status = call('GET', api + '/alignment')
review = dict(key=status['key'], reviewer='integration')
assert not call('POST', api + '/alignment', json=dict(review, streams=[wrist]))['reviewed']
status = call('POST', api + '/alignment', json=dict(review, streams=[s['id'] for s in status['streams']]))
assert status['reviewed']
wb = create_dataset_workbench(scratch)
chunk = wb.spec.chunk_steps
groups = [list(items) for valid, items in itertools.groupby(range(len(wb.rows)), lambda i: flag(wb.rows[i]['valid'])) if valid]
print('Valid run lengths:', sorted(map(len, groups), reverse=True)[:12], 'chunk:',chunk, flush=True)
long = [group for group in groups if len(group) >= chunk + 6]
if len(long) < 2:
    group = next(group for group in groups if len(group) >= 2*(chunk+6)+3)
    long = [group[:chunk+6], group[-chunk-6:]]
left, right = long[:2]
left, right = left[:chunk+6], right[:chunk+6]
for stream in wb.cameras:
    for name in {wb.rows[i][camera_key(stream.id) + '.filename'] for i in left + right}:
        shutil.copy2(source / stream.path / name, scratch / stream.path / name)
editor = call('GET', api + '/fragments')
times = editor['boundaries']
def span(a,b): return {'start_ns':times[a], 'end_ns':times[b]}
cut = span(left[-1]+1,right[0])
doc = editor['document']
doc.update(task=dict(task_id='suturing', instruction_id='complete_task', instruction='完成缝合操作。'),
    trim=span(left[0], right[-1]+1), excluded_ranges=[cut],
    exclusion_reasons={cut['start_ns']+':'+cut['end_ns']:'acceptance replay'},
    segments=[dict(span(left[-3],right[3]), subtask_id='tie_knot', instruction_id='default',
                   instruction='完成打结。', segment_id='shared-test')])
old = call('PUT', api + '/fragments', json=dict(key=status['key'],base_revision=0,document=doc))
wait(call('POST', api + '/quality'))
reports = call('GET', api + '/quality')['episodes']
assert len(reports) == 2 and all(not r['is_complete_task'] and r['n_samples']==6 for r in reports), reports
wb = create_dataset_workbench(scratch)
for episode, original_indices in zip(wb.built.episodes, (left,right)):
    assert episode.metadata['segments'][0]['segment_id'] == 'shared-test'
    assert episode.samples[-1].chunk[-1] == row_action(wb.rows[original_indices[-2]], wb.rows[original_indices[-1]])
for report in reports:
    assert not any(check['status']=='fail' for check in report['checks']), report
    decision = dict(key=report['source_key'],episode_id=report['episode_id'],decision='passed',reviewer='integration')
    assert app.post(api + '/quality/decision', json=decision).status_code == 422
    call('POST', api + '/quality/decision', json=dict(decision,acknowledge=True))
plan = call('GET', api + '/export')
wait(call('POST', api + '/export', json=dict(key=plan['source_key'], episodes=[e['episode_id'] for e in plan['episodes']])))
result = call('GET', api + '/export')['last_export']
assert result['roundtrip']['ok'] and result['frames'] == 12 and not result['stale'], result
print('Verified dataset:', result['out'], result['roundtrip'], flush=True)
doc['notes'] = 'invalidate prior version'
call('PUT', api + '/fragments', json=dict(key=status['key'],base_revision=old['base_revision'],document=doc))
assert all(r['status']=='stale' for r in call('GET', api + '/quality')['episodes'])
assert call('GET', api + '/export')['last_export']['stale']
print('Real four-stream workbench acceptance complete', flush=True)
