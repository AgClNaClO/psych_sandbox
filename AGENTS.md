# Repository guidance

## Verification

Routine verification has only two test suites. Run the full Python suite with `pytest -q` on Python 3.11+ with `.[dev]` before completing code or resource changes. All tests under `tests/` must pass. For frontend changes or changes to the API it consumes, also run the frontend unit tests with `npm --prefix frontend test` from the repository root.

Keep credentials, virtual environments, generated runs, downloaded data, processed caches and bytecode outside Git according to `.gitignore`.

Keep generated artifacts under `runs/tests` or `runs/runtime`, with one directory per invocation. Use `tmp_path` for test output. Read `docs/RUN_ARTIFACTS.md` when adding output paths, temporary files, CLI commands or artifact migrations; preserve retained runs and the shared runtime database. Use `runs delete --run <id>` for a read-only preview and `--yes` for explicit deletion. Read `docs/RUN_ARTIFACTS.md` before changing cleanup: honor run locks and deletion journals, retain shared cases/skills, and never infer deletion authority merely from a missing directory.

## Runtime invariants

- Production simulation is API-only; deterministic gateways are test doubles under `tests/`.
- Counselor context contains disclosed evidence and allowed memory, not the full private client profile. Read `docs/MEMORY.md` before changing memory fields, the counselor read view or the consolidation order.
- Skill selection preserves the asset tree: therapy/stage filtering, evidence-backed model IDs, exact catalog expansion, then vector narrowing only above the configured threshold. Read `docs/SKILL_SELECTION.md` before changing skill metadata, filtering or query retries; at most one correction query may exclude the previous groups.
- Counselor review plus longitudinal progress builds the next session plan. The clinical supervisor (`PsychEvalSupervisor`) scores exactly once, after the complete trajectory; per-session rule evaluation is audit evidence only. Neither score drives planning.
- A committed `SessionRecord` keeps only the session summary, RFT selection, planning/decision artifacts and counselor self-review. It must not store a per-session `SessionEvaluationReport`; the PsychEval instruments are applied per session only for RFT candidate ranking, while the single clinical score lives in the post-trajectory `holistic_report`.
- Session RFT is optional: isolate candidate state, apply safety/validity gates, rank complete sessions, and commit only the winner. Read `docs/SESSION_RFT.md` before changing rollout, reward, selection or recovery behavior.
- Optional logprob scoring reads a judge's numeric token distribution (paper Eq. 8) instead of parsing a discrete score. It must stay fail loudly: no logprobs payload or probability mass below the floor raises, never falling back to an item average or zero. Read `notes/logprob_scoring_borrowing.md` before changing the scoring path.
- BT, CBT, HET, PDT and PMT keep separate cases, skill trees, therapy profiles and specific metrics.

Read `docs/agents/domain.md` before changing simulation boundaries or domain terms. Read `docs/agents/issue-tracker.md` before GitHub issue operations; its label pointer leads to the current remote-label compatibility mapping.
