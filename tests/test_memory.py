"""四字段记忆布局、防回填边界、作业去重与记忆视图过滤测试。"""

from __future__ import annotations

import asyncio
from psychsandbox.domain import ClinicalSummary, ExtractedClientInfo, SessionMemory, UnlockedClientInfo
from psychsandbox.runtime.memory import MemoryConsolidator
from psychsandbox.runtime.memory_pipeline import ClientMergeAgent, DialogueSummaryAgent, _prevent_global_backfill
from tests.deterministic_gateway import DeterministicGateway
from tests.helpers import record
import json
from psychsandbox.domain import (
    ChecklistMemory,
    ClientState,
    ClinicalSummary,
    DialogueEvidence,
    HomeworkAssignment,
    HomeworkItem,
    MemoryItemUpdate,
    MemoryViewConfig,
    Message,
    OpenItem,
    SessionMemory,
    SessionPlan,
    SessionRecap,
    SessionRecord,
    SessionStage,
    UnlockedClientInfo,
)
from psychsandbox.runtime.memory_view import BUDGET_KEY, MemoryViewBuilder


# --- 来自 test_memory_grounding.py ---
def test_theory_key_does_not_authorize_private_case_details():
    history = UnlockedClientInfo(client_id="client")
    current = ExtractedClientInfo(theory={"cbt": {"core_beliefs": ["我可能做不好"]}})
    merged = UnlockedClientInfo(client_id="client", theory={"cbt": {
        "core_beliefs": ["我可能做不好"],
        "special_situations": [{"event": "父亲赌博，父母重男轻女"}],
    }})
    result = _prevent_global_backfill(merged, history, current)
    assert "父亲赌博" not in str(result.theory)
    assert result.theory["cbt"]["core_beliefs"] == ["我可能做不好"]


def test_merge_request_contains_no_private_profile(sample_case):
    class RecordingGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            self.payload = kwargs["input_payload"]
            return await super().complete_structured(**kwargs)

    gateway = RecordingGateway()
    asyncio.run(ClientMergeAgent(gateway).merge(
        UnlockedClientInfo(client_id=sample_case.profile.client_id),
        ExtractedClientInfo(), ["cbt"],
    ))
    assert "global_profile" not in gateway.payload
    assert sample_case.profile.main_problem not in str(gateway.payload)


def test_unassigned_homework_cannot_enter_recap_or_open_ledger():
    session = record()
    session.clinical_summary = ClinicalSummary(session_index=1, homework=["记录一次情绪"])
    memory = SessionMemory(case_id="case", known_background=UnlockedClientInfo(client_id="client"))
    result = MemoryConsolidator().consolidate(memory, session, next_index=2)
    assert result.last_homework == []
    assert result.session_recaps[0].homework == []


def test_summary_persists_only_explicit_checklist_decisions():
    class SummaryGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            return kwargs["output_schema"].model_validate({"session_summary": {
                "session_index": 1,
                "item_updates": [
                    {"item_id": "topic-1", "status": "done", "evidence": "已确认压力来源。"},
                    {"item_id": "goal-s1-1", "evidence": "还需确认进度。"},
                    {"item_id": "homework-s1-1", "evidence": "我做过记录"},
                ],
            }})

    session = record()
    summary = asyncio.run(DialogueSummaryAgent(SummaryGateway()).summarize(
        1, session.messages, session.plan, [session.plan.therapy],
        memory_items={
            "open_topics": [{"item_id": "topic-1"}],
            "pending_verification": [{"item_id": "goal-s1-1"}],
            "open_homework": [{"item_id": "homework-s1-1"}],
        },
    ))
    saved = ClinicalSummary.model_validate_json(summary.model_dump_json())
    assert [(item.item_id, item.status) for item in saved.item_updates] == [
        ("topic-1", "done"), ("homework-s1-1", "done"),
    ]
    assert saved.item_updates[0].evidence == "已确认压力来源。"


def test_extraction_keeps_only_client_grounded_leaves_and_marks_hypotheses():
    from psychsandbox.domain import Message
    from psychsandbox.runtime.memory_pipeline import MemoryExtractionAgent

    class ExtractionGateway(DeterministicGateway):
        async def complete_structured(self, **kwargs):
            schema = kwargs["output_schema"]
            assert "叫我小周" not in kwargs["system_prompt"]
            assert "current_session_dialogue" not in kwargs["input_payload"]
            assert kwargs["input_payload"]["dialogue"][1]["content"] == "叫我小周。我怕自己做不好。"
            return schema.model_validate({"client_info_get": {
                "static_traits": {"name": "小周", "age": "19"},
                "theory": {"cbt": {"core_beliefs": ["担心自己无能"], "event": "父亲赌博"}},
                "field_evidence": [
                    {"field_path": "static_traits.name", "value": "小周", "source_session": 99,
                     "evidence": {"turn_index": 1, "role": "client", "quote": "叫我小周"}},
                    {"field_path": "static_traits.age", "value": "19",
                     "evidence": {"turn_index": 1, "role": "counselor", "quote": "你19岁吗"}},
                    {"field_path": "theory.cbt.core_beliefs", "value": "担心自己无能", "kind": "hypothesis",
                     "evidence": {"turn_index": 1, "role": "client", "quote": "我怕自己做不好"}},
                ],
            }})

    dialogue = [
        Message(session_index=2, turn_index=1, role="counselor", content="你19岁吗？"),
        Message(session_index=2, turn_index=1, role="client", content="叫我小周。我怕自己做不好。"),
    ]
    result = asyncio.run(MemoryExtractionAgent(ExtractionGateway()).extract(dialogue, ["cbt"], 2))
    assert result.static_traits.name == "小周"
    assert result.static_traits.age == ""
    assert result.theory == {"cbt": {"core_beliefs": ["担心自己无能"]}}
    assert all(item.source_session == 2 for item in result.field_evidence)
    assert result.field_evidence[-1].kind == "hypothesis"


def test_homework_proposal_and_agreement_have_distinct_evidence():
    from psychsandbox.domain import DialogueEvidence, HomeworkAssignment, Message
    session = record()
    session.messages = [
        Message(session_index=1, turn_index=1, role="counselor", content="这周试着记录一次情绪，愿意吗？"),
        Message(session_index=1, turn_index=1, role="client", content="这个记录任务我愿意试试。"),
    ]
    session.clinical_summary = ClinicalSummary(session_index=1, homework_assignments=[HomeworkAssignment(
        text="记录一次情绪",
        proposed_evidence=DialogueEvidence(turn_index=1, role="counselor", quote="这周试着记录一次情绪"),
        agreed_evidence=DialogueEvidence(turn_index=1, role="client", quote="这个记录任务我愿意试试"),
    )])
    memory = SessionMemory(case_id="case", known_background=UnlockedClientInfo(client_id="client"))
    result = MemoryConsolidator().consolidate(memory, session, next_index=2)
    assert result.last_homework[0].agreement_status == "agreed"
    assert result.last_homework[0].proposed_evidence.turn_index == 1
    session.clinical_summary.homework_assignments[0].agreed_evidence.quote = "我已经做完了"
    result = MemoryConsolidator().consolidate(memory, session, next_index=2)
    assert result.last_homework[0].agreement_status == "proposed"


def test_legacy_memory_is_readable_but_not_given_invented_provenance():
    from psychsandbox.runtime.memory_view import MemoryViewBuilder
    memory = SessionMemory(case_id="case", known_background=UnlockedClientInfo(
        client_id="client", theory={"cbt": {"event": "父亲赌博"}},
    ))
    original = memory.model_dump(mode="json")
    view = MemoryViewBuilder().build(memory)
    assert view["known_background"]["unverified_fields"] == ["theory.cbt.event"]
    assert memory.model_dump(mode="json") == original


# --- 来自 test_memory_layout.py ---
CONSOLIDATOR = MemoryConsolidator()


def _memory(**kwargs) -> SessionMemory:
    return SessionMemory(
        case_id="case",
        known_background=UnlockedClientInfo(client_id="client"),
        **kwargs,
    )


def _record(
    session_index: int,
    *,
    clinical: ClinicalSummary | None = None,
    end_reason: str = "counselor_goal_complete",
    messages: list[Message] | None = None,
) -> SessionRecord:
    return SessionRecord(
        session_id=f"session-{session_index}",
        session_index=session_index,
        plan=SessionPlan(
            session_index=session_index,
            therapy="cbt",
            stage=SessionStage.CONCEPTUALIZATION,
            objectives=["澄清当前困扰", "共同确认下一步目标"],
        ),
        initial_state=ClientState(),
        final_state=ClientState(),
        messages=messages or [
            Message(
                session_index=session_index,
                turn_index=0,
                role="counselor",
                content="我们可以从哪里开始？",
            ),
            Message(
                session_index=session_index,
                turn_index=1,
                role="client",
                content="最近压力很大。",
            ),
        ],
        summary=f"第{session_index}次会谈摘要",
        clinical_summary=clinical,
        end_reason=end_reason,
    )


def test_session_memory_keeps_four_memory_fields_plus_management_fields():
    memory = _memory()
    assert list(SessionMemory.model_fields) == [
        "case_id",
        "known_background",
        "session_recaps",
        "last_homework",
        "checklist",
        "migration_warnings",
    ]
    assert memory.completed_sessions == 0
    assert memory.interventions_used == []
    assert memory.last_client_closing == ""
    assert memory.homework == []
    assert memory.unresolved_topics == []


def test_legacy_flat_memory_folds_into_the_four_fields():
    memory = SessionMemory.model_validate({
        "case_id": "case",
        "completed_sessions": 2,
        "summaries": ["s1", "s2"],
        "clinical_summaries": [
            {
                "session_index": 1,
                "session_summary_abstract": "a1",
                "homework": ["h1"],
                "completed_items": ["c1"],
                "pending_items": ["p1"],
            },
            {
                "session_index": 2,
                "session_summary_abstract": "a2",
                "homework": ["h2"],
                "completed_items": [],
                "pending_items": ["p2"],
            },
        ],
        "unlocked_client_info": {"client_id": "client", "main_problem": "m"},
        "unresolved_topics": ["p1"],
        "homework": ["h1", "h2"],
        "interventions_used": ["skill-1"],
        "risk_history": ["medium"],
        "supervisor_feedback": ["安全/披露：x"],
        "relationship_events": ["session=1,turn=1,trust_change=increased"],
        "between_session_context": ["legacy placeholder"],
        "last_client_closing": "closing",
        "migration_warnings": [],
    })

    assert memory.completed_sessions == 2
    assert [item.summary for item in memory.session_recaps] == ["s1", "s2"]
    assert [item.clinical_summary for item in memory.session_recaps] == ["a1", "a2"]
    assert memory.homework == ["h1", "h2"]
    assert memory.unresolved_topics == ["p1"]
    assert memory.interventions_used == ["skill-1"]
    assert memory.last_client_closing == "closing"
    assert memory.known_background.main_problem == "m"
    assert memory.checklist.per_session[0].completed_items == ["c1"]
    assert memory.checklist.per_session[0].pending_items == ["p1"]
    assert memory.session_recaps[-1].risk is not None
    assert memory.session_recaps[-1].safety_notes == ["安全/披露：x"]
    assert any("attached to session 2" in item for item in memory.migration_warnings)
    assert "between_session_context" not in memory.model_dump()


def test_homework_retires_only_with_dialogue_evidence():
    memory = _memory(last_homework=[
        HomeworkItem(item_id="homework-s1-1", text="记录一次压力事件", source_session=1),
    ])
    unproven = _record(2, clinical=ClinicalSummary(
        session_index=2,
        item_updates=[MemoryItemUpdate(
            item_id="homework-s1-1", status="done", evidence="我每天都记录了",
        )],
    ))
    notes: list[str] = []
    kept = CONSOLIDATOR.consolidate(memory, unproven, next_index=3, warnings=notes)

    assert [item.status for item in kept.last_homework] == ["open"]
    assert kept.last_homework[0].carried_sessions == 1
    assert notes and "缺少本场对话证据" in notes[0]

    proven = _record(
        2,
        messages=[Message(
            session_index=2, turn_index=0, role="client",
            content="我每天都记录了，感觉有点用。",
        )],
        clinical=ClinicalSummary(
            session_index=2,
            item_updates=[MemoryItemUpdate(
                item_id="homework-s1-1", status="done", evidence="我每天都记录了",
            )],
        ),
    )
    retired = CONSOLIDATOR.consolidate(memory, proven, next_index=3)
    assert retired.last_homework == []
    assert retired.homework == []


def test_completed_items_are_archived_without_retiring_open_topics():
    memory = _memory(checklist=ChecklistMemory(open_items=[
        OpenItem(item_id="topic-1", text="讨论压力对睡眠的影响", source_session=1),
    ]))
    session = _record(2, clinical=ClinicalSummary(
        session_index=2,
        completed_items=["讨论压力对睡眠影响"],
        pending_items=["练习呼吸放松"],
    ))

    updated = CONSOLIDATOR.consolidate(memory, session, next_index=3)

    assert updated.unresolved_topics == ["讨论压力对睡眠的影响", "练习呼吸放松"]
    assert updated.checklist.per_session[0].completed_items == ["讨论压力对睡眠影响"]


def test_summary_applies_explicit_checklist_decisions_by_id():
    memory = _memory(checklist=ChecklistMemory(
        open_items=[
            OpenItem(item_id="topic-drop", text="复查旧记录", source_session=1),
            OpenItem(item_id="topic-keep", text="了解支持资源", source_session=1),
        ],
        pending_verification=[
            OpenItem(item_id=f"goal-s1-{index}", kind="goal", text=text, source_session=1,
                     needs_verification=True)
            for index, text in enumerate(("核对当下困扰", "讨论睡眠", "了解工作压力", "约定会谈目标"), 1)
        ],
    ))
    reason = "来访者已说明当前主要困扰，咨询师确认了探索方向。"
    session = _record(2, clinical=ClinicalSummary(session_index=2, item_updates=[
        MemoryItemUpdate(item_id="goal-s1-1", status="done", evidence=reason),
        MemoryItemUpdate(item_id="goal-s1-2", status="open"),
        MemoryItemUpdate(item_id="goal-s1-4"),
        MemoryItemUpdate(item_id="topic-drop", status="dropped"),
        MemoryItemUpdate(item_id="unknown", status="done", evidence=reason),
    ]))
    notes: list[str] = []

    updated = CONSOLIDATOR.consolidate(memory, session, next_index=3, warnings=notes)

    assert not notes
    assert [item.item_id for item in updated.checklist.open_items] == ["topic-keep", "goal-s1-2"]
    assert updated.checklist.open_items[-1].needs_verification is False
    assert [item.item_id for item in updated.checklist.pending_verification] == ["goal-s1-3", "goal-s1-4"]
    assert all(item.needs_verification for item in updated.checklist.pending_verification)
    assert session.clinical_summary.item_updates[0].evidence == reason
    assert len(memory.checklist.pending_verification) == 4


def test_max_turns_objective_is_carried_over_as_unverified():
    session = _record(2, end_reason="max_turns")

    memory = CONSOLIDATOR.consolidate(_memory(), session, next_index=3)

    pending = memory.checklist.pending_verification
    assert [item.text for item in pending] == ["澄清当前困扰"]
    assert pending[0].needs_verification is True
    assert pending[0].kind == "goal"
    assert pending[0].carried_to_session == 3
    # An implied boundary is not asserted as unfinished work.
    assert memory.unresolved_topics == []


def test_new_session_assigns_homework_and_archives_the_checklist():
    session = _record(1, clinical=ClinicalSummary(
        session_index=1,
        homework=["记录一次压力事件"],
        homework_assignments=[HomeworkAssignment(
            text="记录一次压力事件",
            proposed_evidence=DialogueEvidence(turn_index=0, role="counselor", quote="记录一次压力事件"),
        )],
        important_information=["来访者希望称呼为明山"],
        pending_items=["讨论睡眠"],
    ))

    session.messages[0].content = "这周请试着记录一次压力事件。"
    memory = CONSOLIDATOR.consolidate(_memory(), session, next_index=2)

    assert [item.text for item in memory.last_homework] == ["记录一次压力事件"]
    assert memory.checklist.per_session[0].important_information == ["来访者希望称呼为明山"]
    assert memory.unresolved_topics == ["讨论睡眠"]
    assert memory.session_recaps[0].client_closing == "最近压力很大。"
    assert memory.completed_sessions == 1


def _recaps(count: int) -> list[SessionRecap]:
    return [
        SessionRecap(
            session_index=index,
            summary="摘" * 300,
            clinical_summary="临" * 300,
            homework=["记录一次压力事件"],
        )
        for index in range(1, count + 1)
    ]


def test_recap_window_keeps_focus_and_stays_within_budget():
    memory = _memory(
        session_recaps=_recaps(50),
        last_homework=[
            HomeworkItem(item_id="homework-s50-1", text="记录一次压力事件", source_session=50),
        ],
        checklist=ChecklistMemory(open_items=[
            OpenItem(item_id="topic-1", text="继续讨论睡眠", source_session=1),
        ]),
    )
    config = MemoryViewConfig(mode="recap_window", recent_sessions=3, max_chars=3000)

    view = MemoryViewBuilder(config).build(memory)

    assert view[BUDGET_KEY]["truncated"] is True
    assert view[BUDGET_KEY]["chars"] <= config.max_chars
    assert len(json.dumps(view, ensure_ascii=False)) <= config.max_chars + 64
    assert view["current_focus"]["last_homework"][0]["text"] == "记录一次压力事件"
    assert view["current_focus"]["open_items"][0]["text"] == "继续讨论睡眠"
    assert view["recent_session_recaps"][-1]["session_index"] == 50
    assert view["completed_sessions"] == 50
    assert memory.known_background.client_id in view["known_background"]["client_id"]


def test_recap_window_payload_never_grows_with_session_count():
    config = MemoryViewConfig(mode="recap_window", recent_sessions=2, max_chars=4000)
    builder = MemoryViewBuilder(config)

    sizes = [
        builder.build(_memory(session_recaps=_recaps(count)))[BUDGET_KEY]["chars"]
        for count in (1, 3, 6, 12, 24, 50)
    ]

    assert sizes == sorted(sizes)
    assert max(sizes) <= config.max_chars


def test_full_view_omits_management_fields_audit_logs_and_language_style():
    memory = _memory(
        session_recaps=[
            SessionRecap(
                session_index=1,
                summary="s1",
                safety_notes=["安全/披露：unauthorized_fact:x"],
                relationship_events=["session=1,turn=1,trust_change=increased"],
            ),
        ],
        migration_warnings=["legacy migrated"],
        checklist=ChecklistMemory(open_items=[
            OpenItem(item_id="topic-1", text="继续讨论睡眠", source_session=1),
        ]),
    )

    view = MemoryViewBuilder(MemoryViewConfig()).build(memory)

    assert "migration_warnings" not in view
    assert "language_features" not in view["known_background"]["static_traits"]
    assert [
        "safety_notes" not in item and "relationship_events" not in item
        for item in view["session_recaps"]
    ] == [True]
    assert view["checklist"]["open_items"][0]["text"] == "继续讨论睡眠"
    # The stored memory keeps the audit material.
    assert memory.session_recaps[0].safety_notes == ["安全/披露：unauthorized_fact:x"]


def test_homework_dedup_prefers_entry_with_agreed_evidence():
    from psychsandbox.domain import (
        ClinicalSummary,
        DialogueEvidence,
        HomeworkAssignment,
        SessionMemory,
        SessionRecap,
        UnlockedClientInfo,
    )
    from psychsandbox.runtime.memory import MemoryConsolidator

    memory = SessionMemory(case_id="c1", known_background=UnlockedClientInfo(client_id="client"))
    evidence = DialogueEvidence(turn_index=1, role="client", quote="今天很累了。")
    sess = record().model_copy(update={
        "clinical_summary": ClinicalSummary(
            session_index=1,
            homework=["每日记录睡眠"],
            homework_assignments=[
                HomeworkAssignment(text="每日记录睡眠", proposed_evidence=evidence),
                HomeworkAssignment(
                    text=" 每日记录睡眠 ",
                    proposed_evidence=evidence,
                    agreed_evidence=evidence,
                ),
            ],
        ),
    })
    recap = SessionRecap(session_index=1, summary="汇总", homework=["每日记录睡眠"])
    hw = MemoryConsolidator()._homework(memory, sess, recap, [])
    assert len(hw) == 1
    assert hw[0].agreement_status == "agreed"
    assert hw[0].agreed_evidence == evidence


def test_memory_view_filters_checklist_per_session_by_recent_recaps():
    from psychsandbox.domain import ChecklistMemory, MemoryViewConfig, SessionMemory, SessionRecap, UnlockedClientInfo
    from psychsandbox.runtime.memory_view import MemoryViewBuilder

    mem = SessionMemory(
        case_id="c1",
        known_background=UnlockedClientInfo(client_id="client"),
        session_recaps=[
            SessionRecap(session_index=1, summary="第一场"),
            SessionRecap(session_index=2, summary="第二场"),
        ],
        checklist=ChecklistMemory(per_session=[
            {"session_index": 1, "completed_items": ["旧事项"]},
            {"session_index": 2, "completed_items": ["新事项"]},
        ]),
    )
    view = MemoryViewBuilder(MemoryViewConfig(mode="recap_window", recent_sessions=1)).build(mem)
    assert [entry["session_index"] for entry in view["recent_checklist_records"]] == [2]
