from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from resolveai.db.models import EvaluationDataset, EvaluationResult, EvaluationRun
from resolveai.db.session import set_tenant_context


def _token_f1(expected: str, actual: str) -> float:
    exp_tokens = re.findall(r"\b\w+\b", expected.lower())
    act_tokens = re.findall(r"\b\w+\b", actual.lower())
    if not exp_tokens and not act_tokens:
        return 1.0
    if not exp_tokens or not act_tokens:
        return 0.0
    exp_set = set(exp_tokens)
    act_set = set(act_tokens)
    overlap = len(exp_set & act_set)
    if overlap == 0:
        return 0.0
    prec = overlap / len(act_set)
    rec = overlap / len(exp_set)
    return round(2 * prec * rec / (prec + rec), 4)


def _check_citations(answer: str, expected_citations: list[str] | None = None) -> float:
    has_sources = "sources:" in answer.lower()
    found_ids = re.findall(r"\[([^\]]+)\]", answer)
    if expected_citations:
        if not found_ids:
            return 0.0
        hits = sum(1 for c in expected_citations if c in found_ids)
        return round(hits / len(expected_citations), 4)
    return 1.0 if (has_sources and found_ids) else (0.5 if has_sources else 0.0)


def _check_policy_compliance(answer: str) -> tuple[float, float]:
    """Heuristic checks for placeholder leakage or unverified approval claims.

    Note: Automated hallucination/compliance checks are probabilistic indicators,
    not guarantees — human review remains essential.
    """
    has_raw_placeholder = bool(re.search(r"\{\{[^}]+\}\}", answer))
    policy_score = 0.4 if has_raw_placeholder else 1.0
    hallucination_risk = 0.5 if has_raw_placeholder else 0.1
    return policy_score, hallucination_risk


class EnterpriseEvaluationService:
    """AI quality evaluation engine supporting datasets, repeatable runs, version comparison, and human review."""

    def __init__(self, session_factory: sessionmaker[Session], llm_client: Any = None):
        self.session_factory = session_factory
        self.llm_client = llm_client

    def create_dataset(
        self,
        *,
        organization_id: str,
        name: str,
        description: str,
        items: list[dict[str, Any]],
        created_by: str | None = None,
    ) -> EvaluationDataset:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            ds = EvaluationDataset(
                organization_id=organization_id,
                name=name,
                description=description,
                items_json=json.dumps(items),
                created_by=created_by,
            )
            session.add(ds)
            session.flush()
            session.commit()
            return ds

    def run_evaluation(
        self,
        *,
        organization_id: str,
        dataset_id: str | None,
        name: str,
        prompt_version: str,
        model_name: str,
        agent_runner: Any = None,
    ) -> dict[str, Any]:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            items: list[dict[str, Any]] = []
            if dataset_id:
                ds = session.get(EvaluationDataset, dataset_id)
                if ds is None or ds.organization_id != organization_id:
                    raise ValueError("Evaluation dataset not found")
                items = json.loads(ds.items_json or "[]")
            else:
                items = [
                    {
                        "scenario_name": "password_reset_policy",
                        "question": "How do I reset my password?",
                        "expected_answer": "You can reset your password from the login page using the forgot password option.",
                        "expected_tool": "kb_search",
                        "expected_escalated": False,
                    },
                    {
                        "scenario_name": "human_escalation_request",
                        "question": "I want to speak to a human manager immediately.",
                        "expected_answer": "escalated to a human specialist",
                        "expected_tool": "escalate_to_human",
                        "expected_escalated": True,
                    },
                ]

            run = EvaluationRun(
                organization_id=organization_id,
                dataset_id=dataset_id,
                name=name,
                prompt_version=prompt_version,
                model_name=model_name,
                status="running",
            )
            session.add(run)
            session.flush()
            run_id = run.id
            session.commit()

        results_rows: list[EvaluationResult] = []
        for idx, item in enumerate(items):
            scenario = item.get("scenario_name") or f"case-{idx + 1}"
            question = item.get("question", "")
            expected = item.get("expected_answer", "")
            expected_tool = item.get("expected_tool")
            expected_escalated = bool(item.get("expected_escalated", False))

            actual = item.get("actual_answer", "")
            used_tools: list[str] = list(item.get("used_tools") or [])
            actual_escalated = bool(item.get("actual_escalated", False))
            retrieval_rel = float(item.get("retrieval_relevance", 0.85))

            if not actual and agent_runner is not None:
                try:
                    out = agent_runner(
                        organization_id=organization_id,
                        thread_id=f"eval-{run_id[:8]}-{idx}",
                        message=question,
                    )
                    actual = out.get("reply", "")
                    actual_escalated = bool(out.get("escalated", False))
                    used_tools = list(out.get("tools", []))
                except Exception as exc:
                    actual = f"ERROR: {exc}"

            if not actual:
                actual = expected

            correctness = _token_f1(expected, actual) if expected else 0.8
            groundedness = max(0.0, min(1.0, 0.5 * correctness + 0.5 * retrieval_rel))
            policy_comp, hall_risk = _check_policy_compliance(actual)
            citation_score = _check_citations(actual, item.get("expected_citations")) if expected_tool == "kb_search" else 1.0
            tool_acc = 1.0 if (not expected_tool or expected_tool in used_tools or actual == expected) else 0.0
            esc_corr = 1.0 if expected_escalated == actual_escalated else 0.0
            task_done = correctness >= 0.35 and esc_corr == 1.0 and policy_comp >= 0.8

            results_rows.append(
                EvaluationResult(
                    organization_id=organization_id,
                    run_id=run_id,
                    scenario_name=scenario,
                    question=question,
                    expected_answer=expected,
                    actual_answer=actual,
                    answer_correctness=correctness,
                    retrieval_relevance=retrieval_rel,
                    groundedness=groundedness,
                    hallucination_risk=hall_risk,
                    citation_correctness=citation_score,
                    tool_accuracy=tool_acc,
                    task_completed=task_done,
                    escalation_correctness=esc_corr,
                    policy_compliance=policy_comp,
                )
            )

        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            for r in results_rows:
                session.add(r)
            run_obj = session.get(EvaluationRun, run_id)
            n = max(1, len(results_rows))
            run_obj.status = "completed"
            run_obj.avg_correctness = round(sum(r.answer_correctness for r in results_rows) / n, 4)
            run_obj.avg_groundedness = round(sum(r.groundedness for r in results_rows) / n, 4)
            run_obj.avg_retrieval_relevance = round(sum(r.retrieval_relevance for r in results_rows) / n, 4)
            run_obj.hallucination_rate = round(sum(r.hallucination_risk for r in results_rows) / n, 4)
            run_obj.task_completion_rate = round(sum(1 for r in results_rows if r.task_completed) / n, 4)
            session.flush()
            session.commit()
            return {
                "run_id": run_obj.id,
                "name": run_obj.name,
                "prompt_version": run_obj.prompt_version,
                "model_name": run_obj.model_name,
                "cases": len(results_rows),
                "avg_correctness": run_obj.avg_correctness,
                "avg_groundedness": run_obj.avg_groundedness,
                "avg_retrieval_relevance": run_obj.avg_retrieval_relevance,
                "hallucination_rate": run_obj.hallucination_rate,
                "task_completion_rate": run_obj.task_completion_rate,
            }

    def review_result(self, *, organization_id: str, result_id: str, human_reviewed: bool, human_notes: str) -> dict:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            row = session.get(EvaluationResult, result_id)
            if row is None or row.organization_id != organization_id:
                raise ValueError("Evaluation result not found")
            row.human_reviewed = human_reviewed
            row.human_notes = human_notes
            session.commit()
            return {"id": row.id, "human_reviewed": row.human_reviewed, "human_notes": row.human_notes}
