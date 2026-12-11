from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet import trace_contracts as contracts  # noqa: E402

SCENARIOS_PATH = ROOT / "api" / "mocks" / "scenarios.json"
EDGE_CASES_PATH = ROOT / "tests" / "fixtures" / "issue3" / "edge_cases.json"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def scenarios() -> dict:
    return _read_json(SCENARIOS_PATH)


@pytest.fixture(scope="module")
def edge_cases() -> dict:
    return _read_json(EDGE_CASES_PATH)


def _scenario_map(scenarios: dict) -> dict[str, dict]:
    return {scenario["scenario_id"]: scenario for scenario in scenarios["scenarios"]}


def _edge_event(template: dict, override: dict) -> dict:
    event = copy.deepcopy(template)
    event.update(override)
    return event


def _materialize_edge_case(edge_cases: dict, case: dict) -> list[dict]:
    return [
        _edge_event(edge_cases["event_template"], event)
        for event in case["events"]
    ]


def test_shared_scenarios_are_versioned_and_contract_valid(scenarios: dict) -> None:
    assert scenarios["contract_version"] == contracts.CONTRACT_VERSION
    by_id = _scenario_map(scenarios)
    assert set(by_id) == {f"SCN-{number:02d}" for number in range(1, 7)}

    for scenario in by_id.values():
        events = scenario.get("events", [])
        if events:
            validated = contracts.validate_event_stream(events)
            assert len(validated) == len(events)
        for signal in scenario.get("risk_signals", []):
            contracts.RiskSignal.model_validate(signal)


def test_scn01_is_pending_acceptance_not_a_settled_credit(scenarios: dict) -> None:
    scenario = _scenario_map(scenarios)["SCN-01"]
    event = contracts.LifecycleEvent.model_validate(scenario["events"][0])
    assert event.event_type == "ACCEPTED"
    assert event.source_ledger_status == "VALIDATED_PENDING_PROCESSING"
    assert event.destination_credited_paise == 0
    assert scenario["expected"]["automatic_restriction"] is False


def test_scn04_and_scn05_are_recommendations_only(scenarios: dict) -> None:
    by_id = _scenario_map(scenarios)
    scn04 = by_id["SCN-04"]
    scn05 = by_id["SCN-05"]

    assert scn04["risk_signals"][0]["score"] == pytest.approx(0.89)
    assert scn04["expected"]["recommended_level"] == "RESTRICT"
    assert scn04["expected"]["enforced_level"] == "NONE_PENDING_AUTH"
    assert scn04["expected"]["release_override_decision"] == "RELEASE"
    assert scn04["expected"]["automatic_account_restriction"] is False

    assert scn05["risk_signals"][0]["score"] == pytest.approx(0.974)
    assert scn05["intervention"]["attributed_funds_paise"] == 11_500_000
    assert scn05["intervention"]["recommended_level"] == "RECOMMEND_LIEN"
    assert scn05["intervention"]["workflow_state"] == "PENDING_ANALYST_AUTH"
    assert scn05["intervention"]["enforced_level"] == "NONE_PENDING_AUTH"
    assert scn05["expected"]["account_restriction_status"] == "NOT_RESTRICTED"


def test_scn06_seed_cutoff_hold_and_conservation(scenarios: dict) -> None:
    scenario = _scenario_map(scenarios)["SCN-06"]
    request = contracts.TraceRequest.model_validate(scenario["trace_request"])
    events = contracts.validate_event_stream(scenario["events"])
    seed = contracts.resolve_seed_event(events, request)
    selected = contracts.events_in_trace_window(events, request)
    held = next(event for event in events if event.event_type == "HELD")
    expected = scenario["expected_trace"]
    conservation = contracts.ConservationCheck.model_validate(
        expected["conservation_check"]
    )

    assert seed.txn_id == request.seed_txn_id
    assert (seed.effective_ts, seed.event_order) == (request.start_ts, request.start_order)
    assert [event.txn_id for event in selected] == [event.txn_id for event in events]
    assert [event.effective_ts - scenario["t0"] for event in events] == [
        180,
        300,
        420,
        600,
        900,
    ]
    assert [(event.src_bank, event.dst_bank, event.amount_paise) for event in events] == [
        ("HDFC", "PYTM", 20_000_000),
        ("PYTM", "ICIC", 11_500_000),
        ("PYTM", "SBIN", 7_500_000),
        ("SBIN", "PYTM", 5_000_000),
        ("PYTM", "TRACE_BOUNDARY", 4_000_000),
    ]
    assert sum(event.txn_id == request.seed_txn_id for event in events) == 1
    assert held.reservation_bank == "PYTM"
    assert held.sender_reserved_paise == 11_500_000
    assert held.destination_credited_paise == 0
    assert expected["seed_amount_paise"] == 20_000_000
    assert conservation.retained_total_paise == 4_500_000
    assert conservation.reserved_total_paise == 11_500_000
    assert conservation.held_destination_credit_paise == 0
    assert conservation.unknown_total_paise == 0
    assert conservation.accounted_total_paise == conservation.seed_amount_paise
    assert conservation.discrepancy_paise == 0
    assert conservation.double_counted is False
    expected_locations = {
        (location["bank_id"], location["location_type"]): location["amount_paise"]
        for location in expected["estimated_fund_locations"]
    }
    assert expected_locations == {
        ("PYTM", "RETAINED_IN_ACCOUNT"): 2_000_000,
        ("PYTM", "RESERVED_AT_SENDER"): 11_500_000,
        ("SBIN", "RETAINED_IN_ACCOUNT"): 2_500_000,
        ("TRACE_BOUNDARY", "EXITED_FROM_TRACE_BOUNDARY"): 4_000_000,
    }


def test_scn06_response_contract_keeps_sender_reservation_fields(scenarios: dict) -> None:
    scenario = _scenario_map(scenarios)["SCN-06"]
    expected = scenario["expected_trace"]
    response = contracts.TraceResponse.model_validate(expected)

    held_hop = next(hop for hop in response.hops if hop.event_type == "HELD")
    reserve_location = next(
        location
        for location in response.estimated_fund_locations
        if location.location_type == "RESERVED_AT_SENDER"
    )
    assert held_hop.destination_credited_paise == 0
    assert reserve_location.reservation_bank == "PYTM"
    assert reserve_location.sender_reserved_paise == 11_500_000
    assert reserve_location.destination_token == "tok_mock_icic_001"
    assert reserve_location.destination_credited_paise == 0


def test_amount_and_event_validation_rejects_invalid_values(scenarios: dict) -> None:
    seed = copy.deepcopy(_scenario_map(scenarios)["SCN-06"]["events"][0])
    invalid_cases = [
        {"amount_paise": -1},
        {"amount_paise": 20000000.0},
        {"currency": "USD"},
        {"effective_ts": -1},
        {"event_order": -1},
        {"amount_mode": "BANDED_ESTIMATE"},
        {"amount_paise": None, "amount_band_paise": "1M-5M"},
    ]
    for override in invalid_cases:
        with pytest.raises(ValidationError):
            contracts.LifecycleEvent.model_validate({**seed, **override})


def test_banded_events_need_bounds_and_cannot_claim_exact_amount(edge_cases: dict) -> None:
    case = next(case for case in edge_cases["cases"] if case["case_id"] == "banded_data")
    payload = _materialize_edge_case(edge_cases, case)[0]
    event = contracts.LifecycleEvent.model_validate(payload)
    assert event.amount_paise is None
    assert (event.amount_lower_bound_paise, event.amount_upper_bound_paise) == (
        1_000_000,
        5_000_000,
    )
    with pytest.raises(ValidationError):
        contracts.LifecycleEvent.model_validate(
            {**payload, "amount_lower_bound_paise": None}
        )
    with pytest.raises(ValidationError):
        contracts.LifecycleEvent.model_validate(
            {**payload, "amount_paise": 2_000_000}
        )


def test_token_version_is_not_inferred(edge_cases: dict) -> None:
    case = next(case for case in edge_cases["cases"] if case["case_id"] == "same_timestamp_ordering")
    event = contracts.LifecycleEvent.model_validate(
        _materialize_edge_case(edge_cases, case)[0]
    )
    assert event.src_token.startswith("tok_mock_")
    assert event.token_version is None


def test_held_status_requires_actual_sender_reservation_evidence(scenarios: dict) -> None:
    assert contracts.event_type_for_ledger_status("VALIDATED_PENDING_PROCESSING") == "ACCEPTED"
    assert contracts.event_type_for_ledger_status("PENDING_REVIEW_HOLD") == "ACCEPTED"
    assert contracts.event_type_for_ledger_status("HISTORICAL_SEED") == "ACCEPTED"
    assert contracts.event_type_for_ledger_status("BLOCKED") == "CANCELLED"
    assert contracts.event_type_for_ledger_status("SETTLED", prior_status="HELD") == "SETTLED_AFTER_HOLD"
    with pytest.raises(ValueError, match="not proof"):
        contracts.event_type_for_ledger_status("HELD")
    assert (
        contracts.event_type_for_ledger_status("HELD", reservation_evidence=True)
        == "HELD"
    )

    held = copy.deepcopy(_scenario_map(scenarios)["SCN-06"]["events"][1])
    with pytest.raises(ValidationError, match="sender reservation evidence"):
        contracts.LifecycleEvent.model_validate(
            {**held, "reservation_evidence": False}
        )
    with pytest.raises(ValidationError, match="not be credited"):
        contracts.LifecycleEvent.model_validate(
            {**held, "destination_credited_paise": 1}
        )


def test_history_completeness_is_independent_from_amount_mode(edge_cases: dict) -> None:
    case = next(case for case in edge_cases["cases"] if case["case_id"] == "missing_history")
    event = contracts.LifecycleEvent.model_validate(
        _materialize_edge_case(edge_cases, case)[0]
    )
    assert event.amount_mode == "EXACT_SYNTHETIC"
    assert event.history_completeness == "PARTIAL"
    assert case["expected"]["unknown_total_paise"] is None


def test_risk_signal_requires_approved_reason_codes_and_provenance(scenarios: dict) -> None:
    signal = _scenario_map(scenarios)["SCN-05"]["risk_signals"][0]
    parsed = contracts.RiskSignal.model_validate(signal)
    assert parsed.score == pytest.approx(0.974)
    assert parsed.model_provenance.model_version == "fixture-1"
    assert parsed.propagation_included is True
    assert parsed.evidence_completeness == "COMPLETE"
    with pytest.raises(ValidationError, match="not approved"):
        contracts.RiskSignal.model_validate(
            {**signal, "approved_reason_codes": ["UNAPPROVED_CODE"]}
        )
    with pytest.raises(ValidationError):
        contracts.RiskSignal.model_validate({**signal, "score": 1.01})


def test_trace_request_requires_seed_position_and_as_of_cutoff(scenarios: dict) -> None:
    request = copy.deepcopy(_scenario_map(scenarios)["SCN-06"]["trace_request"])
    parsed = contracts.TraceRequest.model_validate(request)
    assert parsed.seed_txn_id == "SCN06_SEED_001"
    assert parsed.start_order == 1
    assert parsed.as_of_order == 5
    assert parsed.data_context.endswith("#SCN-06")

    with pytest.raises(ValidationError):
        contracts.TraceRequest.model_validate({**request, "start_ts": -1})
    with pytest.raises(ValidationError, match="cannot precede"):
        contracts.TraceRequest.model_validate(
            {**request, "as_of_ts": request["start_ts"] - 1}
        )
    with pytest.raises(ValidationError):
        contracts.TraceRequest.model_validate({**request, "data_context": ""})


def test_trace_seed_must_be_unique_and_match_requested_position(scenarios: dict) -> None:
    scenario = _scenario_map(scenarios)["SCN-06"]
    events = contracts.validate_event_stream(scenario["events"])
    request = contracts.TraceRequest.model_validate(scenario["trace_request"])
    assert contracts.resolve_seed_event(events, request).event_id == "scn06-event-001"

    conflicting = copy.deepcopy(scenario["events"])
    duplicate_seed = copy.deepcopy(conflicting[0])
    duplicate_seed.update(
        {
            "event_id": "scn06-conflicting-seed",
            "event_order": 6,
            "src_token": "tok_mock_other_seed_001",
        }
    )
    conflicting.append(duplicate_seed)
    with pytest.raises(ValueError, match="conflicting identities"):
        contracts.resolve_seed_event(
            contracts.validate_event_stream(conflicting), request
        )


def test_seed_resolution_enforces_request_amount_mode(scenarios: dict) -> None:
    scenario = _scenario_map(scenarios)["SCN-06"]
    request_payload = copy.deepcopy(scenario["trace_request"])
    request_payload["amount_mode"] = "BANDED_ESTIMATE"
    request = contracts.TraceRequest.model_validate(request_payload)
    events = contracts.validate_event_stream(scenario["events"])
    with pytest.raises(ValueError, match="amount modes must agree"):
        contracts.resolve_seed_event(events, request)

    banded_seed = copy.deepcopy(scenario["events"][0])
    banded_seed.update(
        {
            "amount_paise": None,
            "amount_band_paise": "15M-25M",
            "amount_lower_bound_paise": 15_000_000,
            "amount_upper_bound_paise": 25_000_000,
            "amount_mode": "BANDED_ESTIMATE",
            "destination_credited_paise": None,
        }
    )
    resolved = contracts.resolve_seed_event(
        contracts.validate_event_stream([banded_seed]), request
    )
    assert resolved.amount_paise is None
    assert resolved.amount_band_paise == "15M-25M"


def test_event_id_collisions_and_same_timestamp_ordering(edge_cases: dict) -> None:
    expected_errors = {
        "duplicate_event_ids": contracts.DuplicateEventIDError,
        "conflicting_event_ids": contracts.ConflictingEventIDError,
    }
    for case_id, error_type in expected_errors.items():
        case = next(case for case in edge_cases["cases"] if case["case_id"] == case_id)
        with pytest.raises(error_type):
            contracts.validate_event_stream(_materialize_edge_case(edge_cases, case))

    same_time = next(
        case for case in edge_cases["cases"] if case["case_id"] == "same_timestamp_ordering"
    )
    ordered = contracts.validate_event_stream(
        _materialize_edge_case(edge_cases, same_time)
    )
    assert [event.event_id for event in ordered] == same_time["expected_order"]


def test_edge_case_fixtures_cover_lifecycle_and_data_gaps(edge_cases: dict) -> None:
    expected_cases = {
        "duplicate_event_ids",
        "conflicting_event_ids",
        "same_timestamp_ordering",
        "split_and_merge",
        "cycle",
        "held_transfer",
        "hold_release",
        "settlement_after_hold",
        "missing_history",
        "outgoing_before_arrival",
        "future_events",
        "unrelated_funds",
        "banded_data",
        "intra_bank_transfer",
    }
    cases = {case["case_id"]: case for case in edge_cases["cases"]}
    assert set(cases) == expected_cases
    for case_id in expected_cases - {"duplicate_event_ids", "conflicting_event_ids"}:
        events = contracts.validate_event_stream(_materialize_edge_case(edge_cases, cases[case_id]))
        assert events


def test_as_of_cutoff_excludes_later_events(edge_cases: dict) -> None:
    case = next(case for case in edge_cases["cases"] if case["case_id"] == "future_events")
    events = contracts.validate_event_stream(_materialize_edge_case(edge_cases, case))
    request = contracts.TraceRequest.model_validate(case["request"])
    selected = contracts.events_in_trace_window(events, request)
    assert [event.event_id for event in selected] == case["expected_included_event_ids"]


def test_banded_response_requires_bounds_and_does_not_claim_exact_conservation() -> None:
    response = contracts.TraceResponse.model_validate(
        {
            "synthetic_data_mode": "MOCK",
            "amount_mode": "BANDED_ESTIMATE",
            "history_completeness": "PARTIAL",
            "seed_account_token": "tok_mock_seed_001",
            "seed_txn_id": "BANDED_SEED",
            "seed_amount_paise": None,
            "seed_amount_band_paise": "1M-5M",
            "hops": [],
            "estimated_fund_locations": [
                {
                    "account_token": "tok_mock_dest_001",
                    "bank_id": "PYTM",
                    "location_type": "UNKNOWN",
                    "amount_paise": None,
                    "amount_band_paise": "0-5M",
                    "amount_lower_bound_paise": 0,
                    "amount_upper_bound_paise": 5_000_000,
                }
            ],
            "conservation_check": {"double_counted": False},
            "attribution_method": "UNSPECIFIED",
            "uncertainty": {
                "amount_mode": "BANDED_ESTIMATE",
                "seed_amount_range": {
                    "lower_bound_paise": 1_000_000,
                    "upper_bound_paise": 5_000_000,
                },
                "notes": ["Only an amount band is known."],
            },
            "limitations": ["Incomplete synthetic history."],
        }
    )
    assert response.seed_amount_paise is None
    assert response.conservation_check.unknown_total_paise is None
    with pytest.raises(ValidationError, match="uncertainty bounds"):
        contracts.TraceResponse.model_validate(
            {
                **response.model_dump(),
                "uncertainty": {"amount_mode": "BANDED_ESTIMATE"},
            }
        )


def test_personal_fixture_balance_is_documented_not_modified(scenarios: dict) -> None:
    scn06 = _scenario_map(scenarios)["SCN-06"]
    opening = scn06["dedicated_opening_balance_paise"][0]
    assert opening["amount_paise"] == 20_000_000
    assert "5,000,000 paise" in opening["reason"]
