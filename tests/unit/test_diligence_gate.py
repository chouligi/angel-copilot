from __future__ import annotations

import csv

import pytest

from angelcopilot.contract import CATEGORIES, assessment_response_schema
from angelcopilot.models import AssessmentResult, InvestorProfile
from angelcopilot.reporting import load_assessments_from_json, write_batch_outputs
from angelcopilot.scoring import apply_scoring_rules, assessment_sort_key
from tests.assessment_payloads import as_v4


def deal(*, score=3.75, verdict="WAIT", priority="medium", availability="during_window", fit="compatible",
         resolution="document", issue_status="blocker", evidence_state="reported", source_ids=None, minimum=0, stop_if="Net collections miss the delivery-cost floor."):
    payload = as_v4(dict(deal_id="example", company_name="Example", category_scores={k: score for k in CATEGORIES},
                         category_rationales={k: "Supported synthetic test factor." for k in CATEGORIES}))
    payload["decision"].update({
            "verdict": verdict, "priority": priority, "reason": "Synthetic decision.",
            "fit": fit, "economics": "unknown", "evidence": "incomplete", "minimum_ticket": minimum,
            "diligence": {
                "issue_id": "I1", "question": "Can you share the signed collection schedule?",
                "evidence_owner": "founder", "availability": availability,
                "availability_reason": "The founder confirmed the schedule exists and can be shared before close.",
                "proceed_if": "Net collections clear the delivery-cost floor.",
                "stop_if": stop_if,
                "reopen_when": "A signed schedule and a feasible subscription become available.",
            },
    })
    payload["diligence_issues"] = [{
        "id": "I1", "priority": 1, "title": "Confirm collections", "status": issue_status,
        "resolution_type": resolution, "evidence_needed": "Signed collection schedule.",
        "evidence_state": evidence_state, "finding": "Synthetic finding for the specified evidence state.",
        "decision_impact": "Unprofitable delivery would stop the case.",
        "resolution_horizon": "Before close.", "reconsideration_condition": "Obtain the schedule.", "source_ids": source_ids or [],
    }]
    return AssessmentResult(**payload)


PROFILE = InvestorProfile(currency="EUR", ticket_min=2000, ticket_typical=2000, ticket_max=5000)


def test_luna_priority_or_wait_cannot_veto_an_actionable_case():
    a = apply_scoring_rules(deal(), PROFILE)
    b = apply_scoring_rules(deal(verdict="PURSUE", priority="high"), PROFILE)
    assert a.decision["diligence_result"] == b.decision["diligence_result"]
    assert a.decision["diligence_result"]["action"] == "PURSUE"
    assert a.verdict == "PURSUE" and a.recommended_investment == 0


@pytest.mark.parametrize(("kwargs", "gate"), [
    ({"score": 3.749}, "quality"),
    ({"score": None}, "quality"),
    ({"score": 4.7, "issue_status": "fatal", "evidence_state": "verified", "source_ids": ["D1"]}, "dealbreaker"),
])
def test_each_failed_gate_returns_not_pursue_and_reopening_trigger(kwargs, gate):
    outcome = apply_scoring_rules(deal(**kwargs), PROFILE)
    result = outcome.decision["diligence_result"]
    assert result["action"] == "NOT PURSUE" and result["failed_gate"] == gate
    assert result["score_floor"] == "3.75" and result["reopen_when"]
    assert outcome.recommended_investment == 0


@pytest.mark.parametrize("kwargs", [
    {"minimum": 5001}, {"fit": "unknown"}, {"fit": "incompatible"},
    {"availability": "unknown"}, {"availability": "after_window"},
    {"resolution": "business_milestone"}, {"stop_if": "Net collections clear the delivery-cost floor."},
    {"issue_status": "fatal"}, {"issue_status": "fatal", "evidence_state": "verified"},
])
def test_unverified_issues_and_access_do_not_veto_pursuit(kwargs):
    outcome = apply_scoring_rules(deal(**kwargs), PROFILE)
    assert outcome.decision["diligence_result"]["action"] == "PURSUE"
    assert outcome.recommended_investment == 0


def test_access_and_timing_notes_preserve_commitment_limits():
    profile = InvestorProfile(currency="EUR", ticket_min=2000, ticket_typical=2000, ticket_max=5000, remaining_angel_budget=0)
    candidate = deal(minimum=10000, fit="unknown", availability="unknown")
    candidate.decision["diligence"].update(question="", evidence_owner="unknown", proceed_if="", stop_if="")
    outcome = apply_scoring_rules(candidate, profile)
    notes = outcome.decision["diligence_result"]["access_note"]
    assert "listed minimum" in notes and "available budget" in notes and "eligibility" in notes and "timing" in notes
    assert outcome.verdict == "PURSUE" and outcome.recommended_investment == 0
    assert outcome.next_action.startswith("Review the main investment uncertainty")


def test_new_report_has_one_diligence_label_no_priority_and_archives_roundtrip(tmp_path):
    a = apply_scoring_rules(deal(), PROFILE)
    higher = apply_scoring_rules(deal(score=4.8, availability="unknown", issue_status="fatal", evidence_state="verified", source_ids=["D1"]), PROFILE)
    assert assessment_sort_key(a) < assessment_sort_key(higher)
    re_export = write_batch_outputs([higher, a], tmp_path, "binary")
    for p in (re_export.markdown_path, re_export.html_path):
        text = p.read_text()
        assert "NOT PURSUE" in text and "1 PURSUE" in text
        assert "Priority follow-up" not in text and "Recommendation / Priority" not in text
        assert "Continue if:" in text and "Reopen when:" in text
        assert "3.75 / 5" in text and "Access and timing:" in text
    with re_export.csv_path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["recommendation"] for r in rows] == ["PURSUE", "NOT PURSUE"]
    assert "priority" not in rows[0] and rows[1]["failed_gate"] == "dealbreaker"
    assert load_assessments_from_json(re_export.json_path)[1].decision["diligence_result"]["failed_gate"] == "dealbreaker"
    historical = deal(score=3.6)
    historical.decision["diligence_result"] = {"action": "NOT PURSUE", "failed_gate": "actionability",
                                               "reason": "Historical actionability gate.", "reopen_when": "Historical trigger."}
    saved = write_batch_outputs([historical], tmp_path, "historical")
    reload = load_assessments_from_json(saved.json_path)
    again = write_batch_outputs(reload, tmp_path, "historical-reexport")
    assert "Historical actionability gate" in again.markdown_path.read_text()
    assert "3.5 / 5 score is a minimum gate" in again.markdown_path.read_text()
    old = deal()
    del old.decision["diligence"]
    archived = write_batch_outputs([old], tmp_path, "legacy")
    assert "Priority follow-up" in archived.markdown_path.read_text()


def test_model_response_requires_structured_diligence_inputs():
    schema = assessment_response_schema()["properties"]["decision"]
    assert "diligence" in schema["required"]
    assert "proceed_if" in schema["properties"]["diligence"]["required"]


def test_assessment_model_comes_from_runner_and_is_shown_per_memo(tmp_path):
    from dataclasses import replace
    from angelcopilot.pipeline import _build_scored_assessment

    payload = deal().to_json_dict()
    payload["assessment_model"] = "untrusted model claim"
    current = _build_scored_assessment("example", payload, PROFILE, [], [], assessment_model="gpt-6-luna")
    legacy = replace(current, deal_id="older", company_name="Historical example", assessment_model="")
    result = write_batch_outputs([current, legacy], tmp_path, "provenance")
    assert current.assessment_model == "gpt-6-luna"
    for artifact in (result.markdown_path, result.html_path):
        text = artifact.read_text()
        assert "Assessment models: gpt-6-luna, Not recorded" in text
        assert "Assessment model: gpt-6-luna" in text
        assert "Assessment model: Not recorded" in text
        assert "untrusted model claim" not in text
    with result.csv_path.open(newline="") as f:
        assert {r["assessment_model"] for r in csv.DictReader(f)} == {"gpt-6-luna", "Not recorded"}
