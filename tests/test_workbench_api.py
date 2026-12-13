"""科研 Web 工作台 REST/SSE API 与安全停止脚本测试。"""

from __future__ import annotations

import pytest
from pathlib import Path
from fastapi.testclient import TestClient
from psychsandbox.workbench.api import create_app
from psychsandbox.workbench.job_manager import JobManager
from psychsandbox.runtime.storage import SQLiteStore
import json
import subprocess
from psychsandbox.workbench import stop


# --- 来自 test_workbench_api.py ---
@pytest.fixture
def workbench_client(tmp_path: Path):
    db_path = str(tmp_path / "test_wb.sqlite3")
    sim_db_path = str(tmp_path / "test_sim.sqlite3")

    sim_store = SQLiteStore(sim_db_path)

    # 创建一条实验记录供评测大盘与导出读取
    cur = sim_store.connection.cursor()
    cur.execute(
        """INSERT INTO experiment_runs (run_id, case_id, therapy, provider, seed, status, config_json, created_at)
           VALUES ('run-api-test-01', 'case_depression_01', 'cbt', 'deterministic', 42, 'completed', '{}', datetime('now'))"""
    )
    sim_store.connection.commit()

    # 模拟前端 dist 目录与 index.html
    f_dir = tmp_path / "frontend_dist"
    f_dir.mkdir(parents=True, exist_ok=True)
    (f_dir / "index.html").write_text("<!DOCTYPE html><html><body>PsychSandbox Frontend</body></html>", encoding="utf-8")

    app = create_app(
        db_path=db_path,
        sim_db_path=Path(sim_db_path),
        frontend_dir=f_dir, trace_dir=tmp_path / "traces", export_dir=tmp_path / "exports",
    )

    try:
        with TestClient(app) as client:
            yield client, db_path, sim_store
    finally:
        sim_store.close()


def test_api_therapies_and_cases(workbench_client):
    client, _, _ = workbench_client

    # 1. 查询流派列表
    resp = client.get("/api/therapies")
    assert resp.status_code == 200
    therapies = resp.json()
    assert len(therapies) == 5
    expected = {"behavioral", "cbt", "humanistic_existential", "psychodynamic", "postmodern"}
    assert {t["therapy_id"] for t in therapies} == {t["therapy"] for t in therapies} == expected

    # 2. 查询受控案例投影
    resp = client.get("/api/cases")
    assert resp.status_code == 200
    cases = resp.json()
    assert len(cases) == 341
    assert {therapy: sum(case["therapy"] == therapy for case in cases)
            for therapy in ("bt", "cbt", "het", "pdt", "pmt")} == {
        "bt": 43, "cbt": 148, "het": 50, "pdt": 50, "pmt": 50,
    }
    private = {"private_notes", "unconscious_conflict", "private_profile", "true_risk"}
    for case in cases:
        assert {"case_id", "client_name", "client_gender"} <= case.keys()
        assert private.isdisjoint(case)


def test_api_case_library_retries_failures_and_caches_only_success(workbench_client, monkeypatch):
    client, _, _ = workbench_client
    guidance = "Processed case contains punctuation-only evidence; run explicit data convert."
    responses = iter([RuntimeError(guidance), ValueError("malformed private profile"), [{"case_id": "example"}]])

    def summaries(repo):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("psychsandbox.workbench.api.list_case_summaries", summaries)
    stale = client.get("/api/cases")
    assert stale.status_code == 503 and stale.json() == {"detail": guidance}
    invalid = client.get("/api/cases")
    assert invalid.status_code == 503 and "private" not in invalid.text
    assert client.get("/api/cases").json() == client.get("/api/cases").json() == [{"case_id": "example"}]


def test_api_jobs_lifecycle(workbench_client):
    client, _, _ = workbench_client

    # 提交仿真长任务
    resp = client.post(
        "/api/jobs",
        json={
            "kind": "simulation",
            "lane": "long",
            "payload": {
                "case_id": "case_depression_01",
                "therapy": "cbt",
                "session_count": 2,
                "seed": 42,
            },
        },
    )
    assert resp.status_code == 200
    job = resp.json()
    job_id = job["job_id"]
    assert job["status"] == "queued"
    assert job["lane"] == "long"

    # 查询任务详情
    resp = client.get(f"/api/jobs/{job_id}")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == job_id

    # 请求会谈边界停止
    resp = client.post(f"/api/jobs/{job_id}/stop")
    assert resp.status_code == 200
    assert resp.json()["status"] == "stop_requested"


def test_api_interactive_courses_and_messages(workbench_client):
    client, db_path, _ = workbench_client

    # 1. 创建多会谈人工疗程
    resp = client.post(
        "/api/courses",
        json={
            "therapy": "cbt",
            "title": "API测试人工疗程",
            "input_mode": "natural",
        },
    )
    assert resp.status_code == 200
    course = resp.json()
    course_id = course["course_id"]
    assert course["version"] == 1
    assert course["status"] == "active"

    # 2. 查询疗程详情
    resp = client.get(f"/api/courses/{course_id}")
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["course_id"] == course_id

    url = f"/api/courses/{course_id}/sessions/1/messages"
    message = {
        "message_id": "msg-api-01", "operation_id": "op-api-01", "expected_version": 1,
        "content": "您好，我最近总是感到非常压抑和绝望。", "source": "participant_natural",
    }
    sent = client.post(url, json=message)
    assert sent.status_code == 200
    assert sent.json()["message"]["content"] == message["content"]
    assert sent.json()["operation"]["status"] == "pending"

    repeated = client.post(url, json=message)
    assert repeated.status_code == 200
    assert repeated.json()["message"]["message_id"] == message["message_id"]
    assert client.post(url, json={**message, "content": "不同的消息"}).status_code == 409
    stale = {**message, "message_id": "msg-api-02", "operation_id": "op-api-02", "expected_version": 999}
    assert client.post(url, json=stale).status_code == 409
    assert len(JobManager(db_path).list_jobs()) == 1

    # 验证会话详情返回 active_operation 与 reset-lock
    sess_resp = client.get(f"/api/courses/{course_id}/sessions/1")
    assert sess_resp.status_code == 200
    sess_detail = sess_resp.json()
    assert sess_detail["active_operation"] is not None
    assert sess_detail["active_operation"]["operation_id"] == "op-api-01"

    # 重置操作锁
    reset_resp = client.post(f"/api/courses/{course_id}/sessions/1/reset-lock")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["unlocked_operations"] == 1

    # 验证重置后无 active_operation
    sess_resp2 = client.get(f"/api/courses/{course_id}/sessions/1")
    assert sess_resp2.status_code == 200
    assert sess_resp2.json()["active_operation"] is None
    assert sess_resp2.json()["last_operation"]["status"] == "cancelled"


def test_api_skill_evolution_lifecycle(workbench_client):
    client, _, _ = workbench_client

    # 1. 提交技能修改提案
    prop_resp = client.post(
        "/api/skills/proposals",
        json={
            "therapy": "cbt",
            "title": "API测试新增思维日记技能",
            "parent_meta_id": "285",
            "stage": "intervention",
            "content": {
                "name": "自动思维日记记录法",
                "description": "通过情境、情绪、自动思维、替代认知四栏进行记录与检验",
                "timing": "在来访者识别情绪波动诱因后使用",
                "triggers": ["日记", "表格", "自动思维", "记录"],
            },
            "justification": "补充来访者在会谈间期的客观自我监察工具",
            "author": "Researcher_Alice",
        },
    )
    assert prop_resp.status_code == 200
    prop_data = prop_resp.json()
    proposal_id = prop_data["proposal_id"]
    assert prop_data["status"] == "draft"

    # 2. 专家审核回避测试：作者 Alice 尝试自审，后端必须强制拒绝 (400 Bad Request)
    self_review_resp = client.post(
        f"/api/skills/proposals/{proposal_id}/reviews",
        json={
            "reviewer_id": "Researcher_Alice",
            "reviewer_name": "爱丽丝 (作者自审)",
            "verdict": "approve",
            "rationale": "我自己觉得写得很好",
            "checklist": {"scientific_validity": True, "safety_aligned": True},
        },
    )
    assert self_review_resp.status_code == 400
    assert "回避" in self_review_resp.json()["detail"] or "Author cannot review" in self_review_resp.json()["detail"]

    # 3. 独立专家 Bob 审核批准
    for replay_type in ("fixed_context", "simulation"):
        response = client.post(f"/api/skills/proposals/{proposal_id}/validations", json={
            "replay_type": replay_type, "candidate_outputs": {"response": "candidate"},
            "baseline_outputs": {"response": "baseline"}, "diff_summary": "Offline test comparison"})
        assert response.status_code == 200
    assert client.post("/api/skills/reviewers", json={"reviewer_id": "Supervisor_Bob",
        "reviewer_name": "Supervisor_Bob", "registered_by": "admin"}).status_code == 200
    valid_review_resp = client.post(
        f"/api/skills/proposals/{proposal_id}/reviews",
        json={
            "reviewer_id": "Supervisor_Bob",
            "reviewer_name": "Supervisor_Bob",
            "verdict": "approve",
            "rationale": "符合 CBT 循证规范，适用时机明确，准予批准发布。",
            "checklist": {"clinical_safety": True, "evidence_grounding": True},
        },
    )
    assert valid_review_resp.status_code == 200
    assert valid_review_resp.json()["verdict"] == "approve"
    prop_detail = client.get(f"/api/skills/proposals/{proposal_id}").json()
    assert prop_detail["status"] == "approved"

    # 4. 批准发布为不可变快照
    publish_resp = client.post(
        f"/api/skills/proposals/{proposal_id}/publish?published_by=Director_Charlie&release_name=CBT-Release-v1.1"
    )
    assert publish_resp.status_code == 200
    release = publish_resp.json()
    release_id = release["release_id"]
    assert release["is_active"] is True
    assert release["tree_hash"] is not None

    # 5. 一键安全回滚
    rollback_resp = client.post(f"/api/skills/releases/{release_id}/rollback?therapy=cbt")
    assert rollback_resp.status_code == 200

    # 6. 查询流派原始只读技能树
    tree_resp = client.get("/api/skills/tree/bt")
    assert tree_resp.status_code == 200
    tree_data = tree_resp.json()
    assert tree_data["therapy"] == "behavioral"
    assert tree_data["raw_tree"]["total_meta_count"] > 0

    # 验证大写别名查询
    tree_resp2 = client.get("/api/skills/tree/BEHAVIORAL")
    assert tree_resp2.status_code == 200
    assert tree_resp2.json()["raw_tree"]["total_meta_count"] > 0


def test_api_analytics_and_audited_exports(workbench_client, tmp_path: Path):
    client, _, _ = workbench_client

    # 1. 评测中心横向对比大盘
    comp_resp = client.get("/api/analytics/comparisons")
    assert comp_resp.status_code == 200
    rows = comp_resp.json()
    assert len(rows) >= 1
    first_row = rows[0]
    assert first_row["run_id"] == "run-api-test-01"
    # 核心约束断言：未真实发生的人工评分或成本不能胡乱填 0，必须保持真实的 None
    assert first_row["human_feedback_score"] is None
    assert first_row["cost_estimate_cny"] is None

    # 2. SFT 合规导出
    sft_resp = client.post(
        "/api/exports/sft",
        json={
            "run_ids": ["run-api-test-01"],
            "output_filename": "api_test_sft.jsonl",
            "include_interactive": False,
        },
    )
    assert sft_resp.status_code == 200
    sft_audit = sft_resp.json()
    assert sft_audit["export_type"] == "sft"
    assert "sha256" in sft_audit
    assert "split_info" in sft_audit

    # 3. DPO 偏好对合规导出
    dpo_resp = client.post(
        "/api/exports/dpo",
        json={
            "run_ids": ["run-api-test-01"],
            "output_filename": "api_test_dpo.jsonl",
        },
    )
    assert dpo_resp.status_code == 200
    dpo_audit = dpo_resp.json()
    assert dpo_audit["export_type"] == "dpo"
    assert "sha256" in dpo_audit

    # 4. 查询导出审计记录列表
    audits_resp = client.get("/api/exports/audits")
    assert audits_resp.status_code == 200
    audits_list = audits_resp.json()
    assert {sft_audit["export_id"], dpo_audit["export_id"]} <= {item["export_id"] for item in audits_list}


def test_api_frontend_static_serving(workbench_client):
    client, _, _ = workbench_client

    # 验证静态单页应用首页托管
    resp = client.get("/")
    assert resp.status_code == 200
    assert "PsychSandbox Frontend" in resp.text


# --- 来自 test_workbench_stop.py ---
def test_stop_preserves_other_applications_and_other_projects(monkeypatch):
    project_python = str(Path(stop.__file__).resolve().parents[3] / ".venv/Scripts/python.exe")
    processes = [
        {"ProcessId": 101, "ExecutablePath": project_python,
         "CommandLine": f'"{project_python}" -m psychsandbox.workbench.server --port 8001'},
        {"ProcessId": 102, "ExecutablePath": project_python,
         "CommandLine": f'"{project_python}" -m psychsandbox.workbench.worker --lane long'},
        {"ProcessId": 103, "ExecutablePath": project_python,
         "CommandLine": f'"{project_python}" -m psychsandbox.cli --help'},
        {"ProcessId": 104, "ExecutablePath": r"D:\other\.venv\Scripts\python.exe",
         "CommandLine": r'"D:\other\.venv\Scripts\python.exe" -m psychsandbox.workbench.worker --lane short'},
        {"ProcessId": 7872, "ExecutablePath": r"C:\other\Manager.exe",
         "CommandLine": "Manager.exe"},
    ]
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "taskkill":
            pid = command[command.index("/PID") + 1]
            processes[:] = [process for process in processes if str(process["ProcessId"]) != pid]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(processes), stderr="")

    monkeypatch.setattr(stop.subprocess, "run", fake_run)
    monkeypatch.setattr(
        stop.subprocess, "check_output",
        lambda *args, **kwargs: "TCP    0.0.0.0:8000    0.0.0.0:0    LISTENING    7872\n",
    )

    assert stop.main(["--check"]) == 1
    assert [command[0] for command in calls] == ["powershell"]
    assert stop.main([]) == 0

    assert not any("7872" in str(command) for command in calls)
    stopped = [command[command.index("/PID") + 1]
               for command in calls if isinstance(command, list) and command[0] == "taskkill"]
    assert set(stopped) == {"101", "102"}
    assert all("/T" in command for command in calls
               if isinstance(command, list) and command[0] == "taskkill")


@pytest.mark.parametrize("exits_after_retry", [True, False])
def test_stop_rechecks_workbench_processes_after_killing(monkeypatch, exits_after_retry):
    remaining = iter([["101"], ["102"], [] if exits_after_retry else ["102"]])
    stopped = []

    def kill(command, **kwargs):
        assert command[0] == "taskkill"
        stopped.append(command[command.index("/PID") + 1])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(stop, "_workbench_pids", lambda: next(remaining))
    monkeypatch.setattr(stop.subprocess, "run", kill)

    assert stop.main([]) == int(not exits_after_retry)
    assert stopped == ["101", "102"]


@pytest.mark.parametrize("inspection_fails", [False, True])
def test_launch_preflight_requires_successful_process_inspection(monkeypatch, inspection_fails):
    def inspect(command, **kwargs):
        assert command[0] == "powershell"
        if inspection_fails:
            raise subprocess.CalledProcessError(1, command)
        unrelated = {
            "ProcessId": 123, "ExecutablePath": r"D:\other\.venv\Scripts\python.exe",
            "CommandLine": r'"D:\other\.venv\Scripts\python.exe" -m psychsandbox.workbench.server',
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(unrelated))

    monkeypatch.setattr(stop.subprocess, "run", inspect)
    assert stop.main(["--check"]) == int(inspection_fails)


def test_api_skills_invalid_therapy_and_missing_report_and_sse_tail(workbench_client):
    client, db_path, _ = workbench_client

    assert client.get("/api/skills/releases", params={"therapy": "not_a_therapy"}).status_code == 400
    assert client.get("/api/skills/proposals", params={"therapy": "not_a_therapy"}).status_code == 400
    assert client.get("/api/runs/missing-run/report").status_code == 404

    from psychsandbox.workbench.events import get_event_hub
    hub = get_event_hub(db_path)
    latest = hub.latest_seq("jobs")
    assert latest >= 0
