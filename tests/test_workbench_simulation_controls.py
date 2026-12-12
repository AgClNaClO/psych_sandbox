"""Web simulation settings, report publication and recovery regressions."""
import asyncio
import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from psychsandbox.artifacts import find_run_dir, write_json
from psychsandbox.domain import CounselorActorOutput, SandboxConfig
from psychsandbox.runtime import CounselingSandbox
from psychsandbox.runtime.storage import SQLiteStore
from psychsandbox.workbench.api import create_app
from psychsandbox.workbench.db import get_connection, init_db
from psychsandbox.workbench.evolution import SkillEvolutionLab
from psychsandbox.workbench.models import SimulationJobPayload
from psychsandbox.workbench.skill_experiment import BranchChoice, ManagementDecision, Quote, SkillDraft
from psychsandbox.workbench.projections import get_run_detail
from psychsandbox.workbench.run_skill_suggestions import SessionTechniques, RunSkillSuggestions, SkillReviewConflict, SkillReviewDecision
from psychsandbox.workbench.worker import WorkbenchWorker
from tests.deterministic_gateway import DeterministicGateway, DISABLED_LOGPROB_SCORING


class DiverseGateway(DeterministicGateway):
    replies = 0

    async def complete_structured(self, **kwargs):
        result = await super().complete_structured(**kwargs)
        if kwargs['output_schema'] is CounselorActorOutput:
            self.replies += 1
            result.response += f' 我们可以慢慢探讨这个片段（{self.replies}）。'
            result.decision.end_session = False
        return result


class ReviewGateway(DiverseGateway):
    def __init__(self, actions, inventories=None):
        self.actions = iter(actions)
        self.inventories = iter(inventories) if inventories is not None else None
        self.sources = []
        self.comparisons = []

    async def complete_structured(self, **kwargs):
        schema, payload = kwargs['output_schema'], kwargs['input_payload']
        if schema is SessionTechniques:
            return SessionTechniques(techniques=next(self.inventories) if self.inventories is not None else ['分步澄清体验'])
        if schema is BranchChoice:
            self.sources.append(payload)
            quote = next(m for m in payload['messages'] if m['role'] == 'client')
            return BranchChoice(meta_skill_id=payload['branches'][0]['meta_skill_id'],
                                reason='所选分支符合来访者公开的目标和证据',
                                evidence=Quote(message_index=quote['message_index'], text=quote['content'][:12]))
        if schema is SkillDraft:
            return SkillDraft(name=payload['target_technique'], description='复述已表达的感受，再邀请来访者选择具体场景分步讨论。',
                              when_to_use='来访者愿意讨论具体困扰时', triggers=['表达困扰'],
                              contraindications=['存在即时风险'], evidence=[payload['branch']['evidence']])
        if schema is ManagementDecision:
            self.comparisons.append(payload)
            action = next(self.actions)
            if action == 'fail':
                raise RuntimeError('Comparison endpoint unavailable')
            draft = SkillDraft.model_validate(payload['draft'])
            reference = next((s['skill'] for s in payload['similar'] if s['skill']['stages'] == [payload['stage']]), None)
            return ManagementDecision(action=action, reason='根据已验证的公开证据对比技能定义',
                                      reference_skill_id=reference['skill_id'] if action == 'merge' else None,
                                      merged_skill=draft if action == 'merge' else None)
        return await super().complete_structured(**kwargs)


@pytest.mark.parametrize('settings', [
    {'max_turns_per_session': 0}, {'max_turns_per_session': 51},
    {'session_turn_limits': [1, 0]}, {'session_turn_limits': [1]},
    {'session_turn_limits': [1, 2.5]}, {'session_turn_limits': [True, 2]},
    {'rft': {'enabled': True, 'candidates': 1}},
])
def test_invalid_simulation_controls(settings):
    with pytest.raises(ValueError):
        SimulationJobPayload(case_id='case', session_count=2, **settings)


@pytest.mark.asyncio
@pytest.mark.parametrize('rft', [False, True])
async def test_web_controls_change_real_sessions_and_publish_html(root, tmp_path, monkeypatch, rft):
    config = SandboxConfig(project_root=root, max_turns_per_session=4,
        logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / 'sim.sqlite3', trace_dir=tmp_path / 'traces')
    monkeypatch.setattr('psychsandbox.workbench.worker.default_config', lambda: config)
    wb = str(tmp_path / 'workbench.sqlite3')
    init_db(wb)
    gateway = ReviewGateway(['append', 'append'])
    worker = WorkbenchWorker('long', wb, gateway_factory=lambda: gateway)
    app = create_app(db_path=wb, sim_db_path=config.database_path, trace_dir=config.trace_dir,
                     frontend_dir=tmp_path / 'no-frontend')
    with TestClient(app) as client:
        response = client.post('/api/jobs', json={'kind': 'simulation', 'payload': {
            'case_id': 'psycheval-cbt-001', 'session_count': 2,
            'max_turns_per_session': 3, 'session_turn_limits': [1, 2],
            'rft': {'enabled': rft, 'candidates': 2},
        }})
        assert response.status_code == 200, response.text
        await worker._execute_job(worker.job_manager.claim_job('long', worker.worker_id))
        job = worker.job_manager.get_job(response.json()['job_id'])
        assert job.status == 'succeeded', job.error
        with_store = SQLiteStore(config.database_path)
        try:
            result = with_store.load_run(job.run_id)
            assert [len(session.turn_records) for session in result.sessions] == [1, 2]
            assert all(bool(session.rollout_selection) == rft for session in result.sessions)
            saved = with_store.load_run_metadata(job.run_id)['config']
            assert saved['max_turns_per_session'] == 3
            assert saved['session_turn_limits'] == [1, 2]
            assert saved['rft']['enabled'] == rft
            suggestions = client.get(f'/api/runs/{job.run_id}/skill-suggestions').json()
            assert len(suggestions) == (2 if rft else 0)
            assert len(gateway.sources) == len(gateway.comparisons) == len(suggestions)
            for source, suggestion, session in zip(gateway.sources, suggestions, result.sessions):
                assert [(m['role'], m['content']) for m in source['messages']] == [
                    (m.role, m.content) for m in session.messages if m.role in {'client', 'counselor'}
                ]
                assert source['allowed_memory'] == {}
                assert suggestion['winner_index'] == session.rollout_selection.winner_index
                assert suggestion['status'] == 'pending'
                assert suggestion['session_index'] == session.session_index
        finally:
            with_store.close()
        report = client.get(f'/api/runs/{job.run_id}/report')
        assert report.status_code == 200
        assert '<html' in report.text
        assert any(run['run_id'] == job.run_id and run['has_html_report'] for run in client.get('/api/runs').json())
        endpoint = f'/api/runs/{job.run_id}'
        full = client.get(endpoint).json()
        replay = client.get(endpoint, params={'include_rollouts': False}).json()
        assert full['requested_sessions'] == 2
        assert replay == {**full, 'rft_batches': []}
        assert len(full['rft_batches']) == (2 if rft else 0)
        for batch, session in zip(full['rft_batches'], full['sessions']):
            assert session['winner_index'] == batch['selection']['winner_index']
            for candidate in batch['candidates']:
                assert candidate['status'] == candidate['summary']['status']
                assert candidate['total_reward'] == candidate['summary']['reward']['total']
            assert any(candidate['safety_passed'] for candidate in batch['candidates'])
        if rft:
            # Exercise both empty filters once against a populated run with candidates.
            for kind in ('sft', 'dpo'):
                empty = client.post(f'/api/exports/{kind}', json={'run_ids': []})
                assert empty.status_code == 200 and empty.json()['row_count'] == 0
        # A fresh page can find the completed job and replay persisted progress.
        assert client.get('/api/jobs?lane=long').json()[0]['job_id'] == job.job_id
        events = worker.event_hub.get_events(f'job:{job.job_id}')
        assert job.event_seq == events[-1].seq
        assert any(event.type == 'simulation_progress' for event in events)
        assert events[-1].type == 'job_succeeded'
        snapshot = client.get(f'/api/jobs/{job.job_id}').json()['progress']
        assert snapshot['phase'] == 'report'
        assert (snapshot['sessions_completed'], snapshot['sessions_total']) == (2, 2)
        stages = [event.payload['progress']['phase'] for event in events if event.type == 'simulation_status']
        assert {'planning', 'generating', 'consolidating', 'committed', 'holistic', 'report'} <= set(stages)
        assert ('scoring' in stages) == rft
        assert stages.count('skill_evolution') == (2 if rft else 0)
        if rft:
            lab = SkillEvolutionLab(wb, root / 'assets/skills/sect')
            assert lab.get_active_release('cbt') is None
            first, second = suggestions
            assert first['after']['skill_id'] not in lab.runtime_registry(root).atomic_skills
            endpoint = f'/api/runs/{job.run_id}/skill-suggestions'
            adopted = client.post(f'{endpoint}/1/decision', json={'decision': 'accepted'})
            assert adopted.status_code == 200, adopted.text
            assert adopted.json()['status'] == 'accepted'
            release_id = adopted.json()['release_id']
            assert client.post(f'{endpoint}/1/decision', json={'decision': 'accepted'}).json()['release_id'] == release_id
            assert client.post(f'{endpoint}/1/decision', json={'decision': 'rejected'}).status_code == 409
            assert [item['status'] for item in client.get(endpoint).json()] == ['accepted', 'pending']
            assert client.post(f'{endpoint}/2/decision', json={'decision': 'rejected'}).json()['status'] == 'rejected'
            registry = lab.runtime_registry(root)
            assert registry.atomic_skills[first['after']['skill_id']].contraindications == ['存在即时风险']
            assert second['after']['skill_id'] not in registry.atomic_skills
            assert len(lab.list_releases('cbt')) == 1
        initial = [event.payload['progress'] for event in events if event.type == 'simulation_status'
                   and event.payload['progress']['phase'] == 'generating']
        assert any(candidate['turn_index'] == 0 for tick in initial for candidate in tick['candidates'])

        # Completed retry must recover HTML without another model request.
        async def no_generation(**kwargs):
            raise AssertionError('Completed retry must not generate or score again')

        # Worker still creates a gateway, but no generation is allowed.
        gateway = DiverseGateway()
        monkeypatch.setattr(gateway, 'complete_structured', no_generation)
        worker.gateway_factory = lambda: gateway
        # Later YAML defaults must not change the original RFT experiment.
        config.rft.judge_temperature = 1.1
        report_file = next(config.trace_dir.glob('*/report.html'))
        report_file.unlink()
        conn = get_connection(wb)
        conn.execute("UPDATE jobs SET status = 'queued' WHERE job_id = ?", (job.job_id,))
        conn.close()
        claimed = worker.job_manager.claim_job('long', worker.worker_id)
        assert claimed.attempt == 2
        await worker._execute_job(claimed)
        assert worker.job_manager.get_job(job.job_id).status == 'succeeded'
        assert report_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('rft', [False, True])
async def test_failed_web_run_resumes_committed_boundary_with_original_settings(root, tmp_path, monkeypatch, rft):
    config = SandboxConfig(project_root=root, max_turns_per_session=4,
        logprob_scoring=DISABLED_LOGPROB_SCORING,
        database_path=tmp_path / 'sim.sqlite3', trace_dir=tmp_path / 'traces')
    monkeypatch.setattr('psychsandbox.workbench.worker.default_config', lambda: config)
    wb = str(tmp_path / 'workbench.sqlite3')
    init_db(wb)
    gateway = ReviewGateway(['append', 'skip'])
    worker = WorkbenchWorker('long', wb, gateway_factory=lambda: gateway)
    app = create_app(db_path=wb, sim_db_path=config.database_path, trace_dir=config.trace_dir,
                     frontend_dir=tmp_path / 'no-frontend')
    original_run_case = CounselingSandbox.run_case

    async def fail_at_second_session(self, **kwargs):
        callback = kwargs['progress_callback']

        def progress(message):
            callback(message)
            if message == 'Session 2/2 开始':
                with closing(get_connection(wb)) as conn:
                    queued = conn.execute("SELECT status FROM run_skill_suggestions").fetchall()
                    assert [item['status'] for item in queued] == (['pending'] if rft else [])
                raise RuntimeError('Interrupted before second session')

        return await original_run_case(self, **{**kwargs, 'progress_callback': progress})

    with TestClient(app) as client:
        with monkeypatch.context() as patch:
            patch.setattr(CounselingSandbox, 'run_case', fail_at_second_session)
            response = client.post('/api/jobs', json={'kind': 'simulation', 'max_attempts': 1, 'payload': {
                'case_id': 'psycheval-cbt-001', 'session_count': 2, 'seed': 0,
                'max_turns_per_session': 3, 'session_turn_limits': [1, 2],
                'rft': {'enabled': rft, 'candidates': 2},
            }})
            assert response.status_code == 200, response.text
            await worker._execute_job(worker.job_manager.claim_job('long', worker.worker_id))
        failed = worker.job_manager.get_job(response.json()['job_id'])
        assert failed.status == 'failed', failed.error
        detail = client.get(f'/api/runs/{failed.run_id}').json()
        assert detail['status'] == 'failed'
        assert detail['requested_sessions'] == 2
        assert len(detail['sessions']) == 1
        original_session = detail['sessions'][0]
        suggestions_url = f"/api/runs/{failed.run_id}/skill-suggestions"
        assert client.get(suggestions_url).json() == []
        assert client.post(suggestions_url + '/1/decision', json={'decision': 'accepted'}).status_code == 409
        lab = SkillEvolutionLab(wb, root / 'assets/skills/sect')
        lab.create_release('cbt', 'Changed during pause', '', 'operator', set_active=True)
        # Resume must be independent of the new-experiment form and changed YAML defaults.
        config.max_turns_per_session = 5
        config.rft.enabled = not rft
        resumed = client.post('/api/jobs', json={'kind': 'simulation', 'payload': {
            'resume_run_id': detail['run_id'], 'case_id': detail['case_id'],
            'therapy': detail['therapy'], 'seed': detail['seed'],
            'session_count': detail['requested_sessions'],
        }})
        assert resumed.status_code == 200, resumed.text
        await worker._execute_job(worker.job_manager.claim_job('long', worker.worker_id))
        finished = worker.job_manager.get_job(resumed.json()['job_id'])
        assert finished.status == 'succeeded', finished.error
        assert finished.run_id == failed.run_id
        restored = client.get(f'/api/runs/{finished.run_id}').json()
        assert restored['sessions'][0] == original_session
        assert [len(session['turns']) for session in restored['sessions']] == [1, 2]
        assert restored['config']['rft']['enabled'] == rft
        assert restored['config']['max_turns_per_session'] == 3
        assert restored['config']['session_turn_limits'] == [1, 2]
        assert restored['seed'] == 0
        assert len(client.get('/api/runs').json()) == 1
        assert len(gateway.sources) == (2 if rft else 0)
        assert [item['status'] for item in client.get(suggestions_url).json()] == (
            ['pending', 'skipped'] if rft else []
        )
        with closing(get_connection(wb)) as conn:
            pinned = conn.execute("SELECT release_ids_json FROM job_skill_snapshots").fetchall()
            assert [json.loads(row['release_ids_json']) for row in pinned] == [[], []]


@pytest.mark.asyncio
async def test_failed_skill_comparison_is_recorded_without_stopping_simulation(root, tmp_path, monkeypatch):
    config = SandboxConfig(project_root=root, max_turns_per_session=1, logprob_scoring=DISABLED_LOGPROB_SCORING,
                           database_path=tmp_path / 'sim.sqlite3', trace_dir=tmp_path / 'traces')
    monkeypatch.setattr('psychsandbox.workbench.worker.default_config', lambda: config)
    wb = str(tmp_path / 'workbench.sqlite3')
    init_db(wb)
    techniques = ['澄清困扰', '分步提问', '设定目标', '回顾进展']
    gateway = ReviewGateway(['fail', 'append', 'append', 'append'], inventories=[techniques, []])
    from psychsandbox.workbench import run_skill_suggestions
    propose = run_skill_suggestions.propose_skill_change
    first_three = asyncio.Event()
    fourth_started = asyncio.Event()
    active = peak = 0

    async def observed_proposal(*args, technique, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if active == 3:
                first_three.set()
            await asyncio.wait_for(first_three.wait(), 3)
            if technique == techniques[3]:
                fourth_started.set()
            if technique in techniques[1:3]:
                await asyncio.wait_for(fourth_started.wait(), 3)
            return await propose(*args, technique=technique, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(run_skill_suggestions, 'propose_skill_change', observed_proposal)
    worker = WorkbenchWorker('long', wb, gateway_factory=lambda: gateway)
    job = worker.job_manager.enqueue_job('simulation', 'long', {
        'case_id': 'psycheval-cbt-001', 'session_count': 2, 'rft': {'enabled': True, 'candidates': 2},
    })
    await worker._execute_job(worker.job_manager.claim_job('long', worker.worker_id))
    finished = worker.job_manager.get_job(job.job_id)
    assert finished.status == 'succeeded', finished.error
    lab = SkillEvolutionLab(wb, root / 'assets/skills/sect')
    app = create_app(db_path=wb, sim_db_path=config.database_path, trace_dir=config.trace_dir)
    endpoint = f'/api/runs/{finished.run_id}/skill-suggestions'
    with TestClient(app) as client:
        rows = client.get(endpoint).json()
        assert [(r['session_index'], r['suggestion_index'], r['status']) for r in rows] == [
            (1, 1, 'failed'), (1, 2, 'pending'), (1, 3, 'pending'), (1, 4, 'pending'), (2, 1, 'skipped'),
        ]
        assert [r['after']['name'] for r in rows if r['after']] == techniques[1:]
        assert client.post(endpoint + '/1/decision', json={'decision': 'accepted'}).status_code == 409
        for i, decision in [(3, 'accepted'), (2, 'rejected')]:
            assert client.post(endpoint + f'/1/decision?suggestion_index={i}',
                               json={'decision': decision}).status_code == 200
    assert peak == 3 and active == 0
    failed, rejected, accepted, fourth, empty = RunSkillSuggestions(lab, root).list(finished.run_id)
    assert failed.status == 'failed' and failed.after is None and 'RuntimeError' in failed.reason
    assert rejected.status == 'rejected' and accepted.status == 'accepted'
    assert fourth.status == 'pending' and empty.status == 'skipped'
    assert set(lab.get_active_release('cbt').overlay_skills) == {accepted.after.skill_id}


def test_approval_preserves_other_changes_and_rejects_stale_merges(root, tmp_path):
    wb = str(tmp_path / 'workbench.sqlite3')
    init_db(wb)
    lab = SkillEvolutionLab(wb, root / 'assets/skills/sect')
    skills = RunSkillSuggestions(lab, root)
    old = next(s for s in lab.runtime_registry(root).approved_atomic() if s.therapy == 'cbt' and len(s.stages) == 1)
    appended = old.model_copy(update={'skill_id': 'overlay:cbt:skill:test', 'name': '另一个候选技能',
                                     'contraindications': ['合并时保留的禁忌']})
    changed = old.model_copy(update={'name': '修改后的技能', 'version': old.version + 1})
    run_id = 'review-run'
    with closing(get_connection(wb)) as db:
        db.executemany(
            """INSERT INTO run_skill_suggestions (run_id, session_index, winner_index, batch_id, therapy,
               base_tree_hash, suggestion_json, status) VALUES (?, ?, 1, 'batch', 'cbt', ?, ?, 'pending')""",
            [(run_id, index, lab.compute_tree_hash('cbt'), json.dumps({
                'action': action, 'reason': '人工审核用对照',
                'before': old.model_dump(mode='json') if action == 'merge' else None,
                'after': skill.model_dump(mode='json'),
            })) for index, (action, skill) in enumerate([
                ('append', appended), ('merge', changed), ('merge', changed),
            ], start=1)],
        )
    accept = SkillReviewDecision(decision='accepted')
    first = skills.decide(run_id, 1, accept)
    second = skills.decide(run_id, 2, accept)
    active = lab.get_active_release('cbt')
    assert active.release_id == second.release_id
    assert active.parent_release_id == first.release_id
    registry = lab.runtime_registry(root)
    assert registry.atomic_skills[appended.skill_id].contraindications == appended.contraindications
    assert registry.atomic_skills[old.skill_id].name == changed.name
    assert registry.atomic_skills[old.skill_id].version == changed.version
    with pytest.raises(SkillReviewConflict, match='目标技能已变化'):
        skills.decide(run_id, 3, accept)
    assert len(lab.list_releases('cbt')) == 2
    assert skills.list(run_id)[2].status == 'pending'


@pytest.mark.parametrize('total', [None, True, 0, 101, '7'])
def test_run_detail_without_valid_recovery_metadata_stays_readable(tmp_path, total):
    store = SQLiteStore(tmp_path / 'sim.sqlite3')
    store.start_run('run-metadata', 'case', 'cbt', 'api', 42, {})
    directory = tmp_path / 'traces' / 'saved__run-metadata'
    directory.mkdir(parents=True)
    write_json(directory / 'run.json', {'run_id': 'run-metadata', 'requested_sessions': total})
    try:
        assert get_run_detail(store, tmp_path / 'traces', 'run-metadata').requested_sessions is None
        find_run_dir(tmp_path / 'traces', 'run-metadata').joinpath('run.json').unlink()
        assert get_run_detail(store, tmp_path / 'traces', 'run-metadata').requested_sessions is None
    finally:
        store.close()
