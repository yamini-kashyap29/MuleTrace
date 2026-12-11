from __future__ import annotations

import copy
import json
import random
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.trace_contracts import (  # noqa: E402
    ConflictingEventIDError,
    DuplicateEventOrderError,
)
from mulenet.tracer import trace_funds  # noqa: E402

SCENARIOS_PATH = ROOT / "api" / "mocks" / "scenarios.json"
TRACE_BOUNDARY_EXIT = "SYNTHETIC_TRACE_BOUNDARY_EXIT_NOT_ACTUAL_LEDGER_EXIT"


def _event(
    event_id: str,
    txn_id: str,
    src: str,
    dst: str,
    *,
    ts: int,
    order: int,
    amount: int | None = 1_000,
    event_type: str = "SETTLED",
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
    completeness: str = "COMPLETE",
    amount_mode: str = "EXACT_SYNTHETIC",
    lower: int | None = None,
    upper: int | None = None,
) -> dict:
    payload = {
        "contract_version": "1.0",
        "event_id": event_id,
        "event_order": order,
        "txn_id": txn_id,
        "event_type": event_type,
        "effective_ts": ts,
        "initiated_ts": None,
        "initiated_order": None,
        "src_token": src,
        "dst_token": dst,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "currency": "INR",
        "amount_paise": amount,
        "amount_band_paise": None,
        "amount_lower_bound_paise": None,
        "amount_upper_bound_paise": None,
        "amount_mode": amount_mode,
        "channel": "UPI",
        "token_version": None,
        "reservation_bank": None,
        "hold_expires_ts": None,
        "reservation_evidence": False,
        "sender_reserved_paise": None,
        "destination_credited_paise": amount,
        "synthetic_data_mode": "MOCK",
        "history_source": "synthetic fund trace test",
        "history_completeness": completeness,
        "source_ledger_status": "SETTLED",
        "exit_classification": None,
    }
    if amount_mode == "BANDED_ESTIMATE":
        payload.update(
            {
                "amount_paise": None,
                "amount_band_paise": f"{lower}-{upper}",
                "amount_lower_bound_paise": lower,
                "amount_upper_bound_paise": upper,
                "destination_credited_paise": None,
            }
        )
    if event_type == "ACCEPTED":
        payload.update(
            {
                "source_ledger_status": "VALIDATED_PENDING_PROCESSING",
                "destination_credited_paise": 0,
            }
        )
    elif event_type == "HELD":
        payload.update(
            {
                "source_ledger_status": "HELD",
                "reservation_bank": src_bank,
                "reservation_evidence": True,
                "sender_reserved_paise": amount,
                "destination_credited_paise": 0,
            }
        )
    elif event_type == "RELEASED":
        payload.update(
            {
                "source_ledger_status": "RELEASED",
                "reservation_bank": src_bank,
                "reservation_evidence": True,
                "sender_reserved_paise": 0,
                "destination_credited_paise": 0,
            }
        )
    elif event_type == "SETTLED_AFTER_HOLD":
        payload.update(
            {
                "reservation_bank": src_bank,
                "reservation_evidence": True,
                "sender_reserved_paise": 0,
                "destination_credited_paise": amount,
            }
        )
    elif event_type == "CANCELLED":
        payload.update(
            {
                "source_ledger_status": "CANCELLED",
                "destination_credited_paise": 0,
            }
        )
    elif event_type == "EXPLICIT_EXIT":
        payload.update(
            {
                "dst_bank": "TRACE_BOUNDARY",
                "source_ledger_status": "SETTLED",
                "destination_credited_paise": 0,
                "exit_classification": TRACE_BOUNDARY_EXIT,
            }
        )
    return payload


def _seed(amount: int = 1_000, *, ts: int = 100, order: int = 1) -> dict:
    return _event(
        "seed-event",
        "SEED",
        "tok_hdfc_a",
        "tok_pytm_a",
        ts=ts,
        order=order,
        amount=amount,
        src_bank="HDFC",
        dst_bank="PYTM",
    )


def _trace(events: list[dict], **kwargs) -> dict:
    seed = next(event for event in events if event["txn_id"] == "SEED")
    return trace_funds(
        "SEED",
        seed["effective_ts"],
        kwargs.pop("as_of_ts", 10_000),
        events,
        **kwargs,
    )


def _scenario_events() -> list[dict]:
    scenarios = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))
    scenario = next(item for item in scenarios["scenarios"] if item["scenario_id"] == "SCN-06")
    return copy.deepcopy(scenario["events"])


def test_scn06_corrected_distribution_and_sender_reservation() -> None:
    result = trace_funds(
        "SCN06_SEED_001",
        1_765_451_180,
        1_765_451_900,
        _scenario_events(),
    )
    locations = {
        (item["bank_id"], item["location_type"]): item["amount_paise"]
        for item in result["estimated_fund_locations"]
    }
    assert locations == {
        ("PYTM", "RETAINED_IN_ACCOUNT"): 2_000_000,
        ("PYTM", "RESERVED_AT_SENDER"): 11_500_000,
        ("SBIN", "RETAINED_IN_ACCOUNT"): 2_500_000,
        ("TRACE_BOUNDARY", "EXITED_FROM_TRACE_BOUNDARY"): 4_000_000,
    }
    assert result["reserved_total_paise"] == 11_500_000
    assert result["unknown_total_paise"] == 0
    assert result["accounted_total_paise"] == 20_000_000
    assert result["discrepancy_paise"] == 0
    assert result["double_counted"] is False
    reservation = result["reservations"][0]
    assert reservation["reservation_bank"] == "PYTM"
    assert reservation["destination_token"] == "tok_mock_icic_001"
    assert reservation["destination_credited_paise"] == 0
    assert all(item["account_token"] != "tok_mock_icic_001" for item in result["estimated_fund_locations"])
    assert result["attribution_method"] == "SEED_PRIORITY"


def test_seed_credit_is_counted_once_and_retained_at_its_destination() -> None:
    result = _trace([_seed()])
    assert result["retained_total_paise"] == 1_000
    assert len(result["hops"]) == 1
    assert result["seed_amount_paise"] == 1_000
    assert result["discrepancy_paise"] == 0


def test_accepted_and_cancelled_events_do_not_credit_a_destination() -> None:
    accepted = _event(
        "accepted",
        "PENDING",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=500,
        event_type="ACCEPTED",
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    cancelled = _event(
        "cancelled",
        "PENDING",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=120,
        order=3,
        amount=500,
        event_type="CANCELLED",
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    result = _trace([_seed(), accepted, cancelled])
    assert result["retained_total_paise"] == 1_000
    assert result["reserved_total_paise"] == 0
    assert all(
        item["account_token"] != "tok_sbin_a"
        for item in result["estimated_fund_locations"]
    )


def test_missing_seed_and_conflicting_seed_settlements_fail() -> None:
    with pytest.raises(ValueError, match="missing"):
        trace_funds("absent", 100, 200, [])
    events = [_seed(), _event("seed-copy", "SEED", "tok_hdfc_a", "tok_pytm_a", ts=101, order=2)]
    with pytest.raises(ValueError, match="one unique settled|repeated terminal"):
        trace_funds("SEED", 100, 200, events)


def test_identical_event_ids_are_deduplicated_but_conflicts_are_rejected() -> None:
    seed = _seed()
    result = _trace([seed, copy.deepcopy(seed)])
    assert len(result["hops"]) == 1
    assert any("deduplicated" in item for item in result["limitations"])
    conflict = copy.deepcopy(seed)
    conflict["amount_paise"] = 2_000
    conflict["destination_credited_paise"] = 2_000
    with pytest.raises(ConflictingEventIDError):
        trace_funds("SEED", 100, 200, [seed, conflict])


def test_outgoing_event_before_seed_arrival_is_not_attributed() -> None:
    outgoing = _event(
        "before-arrival",
        "BEFORE",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=99,
        order=1,
        amount=500,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    result = trace_funds("SEED", 100, 200, [outgoing, _seed(order=2)])
    assert result["retained_total_paise"] == 1_000
    assert [hop["event_id"] for hop in result["hops"]] == ["seed-event"]


def test_future_events_and_same_timestamp_events_after_as_of_order_are_excluded() -> None:
    seed = _seed()
    later = _event(
        "later",
        "LATER",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=400,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    same_time = _event(
        "same-time-late",
        "SAME_TIME",
        "tok_pytm_a",
        "tok_icic_a",
        ts=110,
        order=3,
        amount=200,
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    result = trace_funds("SEED", 100, 110, [seed, later, same_time], as_of_order=2)
    assert [hop["event_id"] for hop in result["hops"]] == ["seed-event", "later"]
    assert result["retained_total_paise"] == 1_000
    assert {
        item["account_token"]: item["amount_paise"]
        for item in result["estimated_fund_locations"]
    } == {"tok_pytm_a": 600, "tok_sbin_a": 400}


def test_future_incomplete_lifecycle_does_not_change_past_trace() -> None:
    future_gap = _event(
        "future-held-settlement",
        "FUTURE_GAP",
        "tok_pytm_a",
        "tok_icic_a",
        ts=120,
        order=3,
        amount=500,
        event_type="SETTLED_AFTER_HOLD",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    settled = _event(
        "settled",
        "OUT",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=400,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    result = trace_funds("SEED", 100, 110, [_seed(), settled, future_gap])
    assert result["history_completeness"] == "COMPLETE"
    assert result["retained_total_paise"] == 1_000
    assert [hop["event_id"] for hop in result["hops"]] == ["seed-event", "settled"]


def test_hold_reserves_at_sender_without_destination_credit() -> None:
    held = _event(
        "hold",
        "HOLD",
        "tok_pytm_a",
        "tok_icic_a",
        ts=110,
        order=2,
        amount=700,
        event_type="HELD",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    result = _trace([_seed(), held])
    assert result["retained_total_paise"] == 300
    assert result["reserved_total_paise"] == 700
    assert result["unknown_total_paise"] == 0
    assert not any(
        location["account_token"] == "tok_icic_a"
        for location in result["estimated_fund_locations"]
    )


def test_sender_reservation_amount_is_distinct_from_seed_attributed_amount() -> None:
    held = _event(
        "hold-more-than-seed",
        "HOLD_MORE",
        "tok_pytm_a",
        "tok_icic_a",
        ts=110,
        order=2,
        amount=1_500,
        event_type="HELD",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    result = _trace([_seed(), held])
    reservation = result["reservations"][0]
    assert reservation["amount_paise"] == 1_000
    assert reservation["sender_reserved_paise"] == 1_500
    assert result["reserved_total_paise"] == 1_000
    assert result["unknown_total_paise"] == 0


def test_release_restores_sender_and_does_not_settle_destination() -> None:
    held = _event(
        "hold",
        "HOLD",
        "tok_pytm_a",
        "tok_icic_a",
        ts=110,
        order=2,
        amount=700,
        event_type="HELD",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    released = _event(
        "release",
        "HOLD",
        "tok_pytm_a",
        "tok_icic_a",
        ts=120,
        order=3,
        amount=700,
        event_type="RELEASED",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    result = _trace([_seed(), held, released])
    assert result["retained_total_paise"] == 1_000
    assert result["reserved_total_paise"] == 0
    assert result["exited_total_paise"] == 0
    assert not any(item["account_token"] == "tok_icic_a" for item in result["estimated_fund_locations"])


def test_settlement_after_hold_uses_only_reserved_lots() -> None:
    events = [
        _seed(),
        _event("hold", "HOLD", "tok_pytm_a", "tok_icic_a", ts=110, order=2, amount=500,
               event_type="HELD", src_bank="PYTM", dst_bank="ICIC"),
        _event("to-sbin", "TO_SBIN", "tok_pytm_a", "tok_sbin_a", ts=120, order=3, amount=500,
               src_bank="PYTM", dst_bank="SBIN"),
        _event("back", "BACK", "tok_sbin_a", "tok_pytm_a", ts=130, order=4, amount=500,
               src_bank="SBIN", dst_bank="PYTM"),
        _event("settle-held", "HOLD", "tok_pytm_a", "tok_icic_a", ts=140, order=5, amount=500,
               event_type="SETTLED_AFTER_HOLD", src_bank="PYTM", dst_bank="ICIC"),
    ]
    result = _trace(events)
    retained = {
        item["account_token"]: item["amount_paise"]
        for item in result["estimated_fund_locations"]
        if item["location_type"] == "RETAINED_IN_ACCOUNT"
    }
    assert retained == {"tok_icic_a": 500, "tok_pytm_a": 500}
    assert result["reserved_total_paise"] == 0
    assert result["accounted_total_paise"] == 1_000
    assert not any(item["location_type"] == "UNKNOWN" for item in result["estimated_fund_locations"])


def test_settled_transaction_cannot_be_counted_twice() -> None:
    events = [
        _seed(),
        _event("out-1", "OUT", "tok_pytm_a", "tok_sbin_a", ts=110, order=2, amount=100,
               src_bank="PYTM", dst_bank="SBIN"),
        _event("out-2", "OUT", "tok_pytm_a", "tok_sbin_a", ts=111, order=3, amount=100,
               src_bank="PYTM", dst_bank="SBIN"),
    ]
    with pytest.raises(ValueError, match="terminal lifecycle|repeated settlement"):
        _trace(events)


def test_equal_timestamp_uses_event_order_and_duplicate_orders_fail() -> None:
    seed = _seed(ts=100, order=10)
    transfer = _event(
        "same-time-out",
        "OUT",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=100,
        order=11,
        amount=400,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    result = trace_funds("SEED", 100, 100, [transfer, seed], start_order=10)
    assert result["retained_total_paise"] == 1_000
    assert {
        item["account_token"]: item["amount_paise"]
        for item in result["estimated_fund_locations"]
    } == {"tok_pytm_a": 600, "tok_sbin_a": 400}
    duplicate_order = copy.deepcopy(transfer)
    duplicate_order["event_id"] = "different-id"
    with pytest.raises(DuplicateEventOrderError):
        trace_funds("SEED", 100, 110, [seed, transfer, duplicate_order])


def test_timestamp_regression_against_commit_order_fails() -> None:
    seed = _seed()
    later_order_earlier_time = _event(
        "clock-conflict",
        "CLOCK",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=99,
        order=2,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    with pytest.raises(ValueError, match="timestamps conflict"):
        _trace([seed, later_order_earlier_time])


def test_splits_merges_cycles_and_intra_bank_transfers_conserve_seed() -> None:
    events = [
        _seed(),
        _event("split-1", "SPLIT_1", "tok_pytm_a", "tok_sbin_a", ts=110, order=2, amount=300,
               src_bank="PYTM", dst_bank="SBIN"),
        _event("split-2", "SPLIT_2", "tok_pytm_a", "tok_icic_a", ts=111, order=3, amount=700,
               src_bank="PYTM", dst_bank="ICIC"),
        _event("merge", "MERGE", "tok_sbin_a", "tok_icic_a", ts=120, order=4, amount=200,
               src_bank="SBIN", dst_bank="ICIC"),
        _event("cycle", "CYCLE", "tok_icic_a", "tok_pytm_a", ts=130, order=5, amount=100,
               src_bank="ICIC", dst_bank="PYTM"),
        _event("intra", "INTRA", "tok_pytm_a", "tok_pytm_b", ts=140, order=6, amount=50,
               src_bank="PYTM", dst_bank="PYTM"),
    ]
    result = _trace(events)
    assert result["accounted_total_paise"] == 1_000
    assert result["discrepancy_paise"] == 0
    assert result["double_counted"] is False
    assert result["retained_total_paise"] == 1_000
    assert any(item["account_token"] == "tok_pytm_b" for item in result["estimated_fund_locations"])


def test_unrelated_transfer_does_not_create_seed_attribution() -> None:
    unrelated = _event(
        "unrelated",
        "UNRELATED",
        "tok_unrelated_a",
        "tok_unrelated_b",
        ts=110,
        order=2,
        amount=500,
    )
    result = _trace([_seed(), unrelated])
    assert result["retained_total_paise"] == 1_000
    assert result["estimated_fund_locations"][0]["account_token"] == "tok_pytm_a"


def test_only_allowlisted_trace_boundary_exit_is_exited() -> None:
    merchant = _event(
        "merchant",
        "MERCHANT",
        "tok_pytm_a",
        "tok_merchant",
        ts=110,
        order=2,
        amount=300,
        src_bank="PYTM",
        dst_bank="PYTM",
    )
    exit_event = _event(
        "exit",
        "EXIT",
        "tok_pytm_a",
        "tok_boundary",
        ts=120,
        order=3,
        amount=200,
        event_type="EXPLICIT_EXIT",
        src_bank="PYTM",
        dst_bank="TRACE_BOUNDARY",
    )
    result = _trace([_seed(), merchant, exit_event])
    assert result["exited_total_paise"] == 200
    retained = {
        item["account_token"]: item["amount_paise"]
        for item in result["estimated_fund_locations"]
        if item["location_type"] == "RETAINED_IN_ACCOUNT"
    }
    assert retained == {"tok_merchant": 300, "tok_pytm_a": 500}
    assert any("not proof" in item for item in result["limitations"])


def test_unclassified_boundary_transfer_is_unknown_not_an_exit() -> None:
    event = _event(
        "unclassified-boundary",
        "BOUNDARY",
        "tok_pytm_a",
        "tok_boundary",
        ts=110,
        order=2,
        amount=300,
        src_bank="PYTM",
        dst_bank="TRACE_BOUNDARY",
    )
    result = _trace([_seed(), event])
    assert result["exited_total_paise"] == 0
    assert result["unknown_total_paise"] == 300
    assert result["retained_total_paise"] == 700


def test_incomplete_history_routes_known_lots_to_unknown() -> None:
    partial = _event(
        "partial",
        "PARTIAL",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=400,
        src_bank="PYTM",
        dst_bank="SBIN",
        completeness="PARTIAL",
    )
    result = _trace([_seed(), partial])
    assert result["history_completeness"] == "PARTIAL"
    assert result["unknown_total_paise"] == 1_000
    assert result["accounted_total_paise"] == 1_000
    assert result["retained_total_paise"] == 0
    assert result["discrepancy_paise"] == 0


def test_missing_hold_for_held_settlement_is_unknown_not_a_fabricated_credit() -> None:
    settlement = _event(
        "settle-without-hold",
        "MISSING_HOLD",
        "tok_pytm_a",
        "tok_icic_a",
        ts=110,
        order=2,
        amount=700,
        event_type="SETTLED_AFTER_HOLD",
        src_bank="PYTM",
        dst_bank="ICIC",
    )
    result = _trace([_seed(), settlement])
    assert result["history_completeness"] == "PARTIAL"
    assert result["unknown_total_paise"] == 1_000
    assert result["retained_total_paise"] == 0
    assert not any(item["account_token"] == "tok_icic_a" for item in result["estimated_fund_locations"])


def test_banded_transfer_returns_correlated_bounds_without_midpoints() -> None:
    band = _event(
        "band",
        "BAND",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=None,
        amount_mode="BANDED_ESTIMATE",
        lower=200,
        upper=400,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    result = _trace([_seed(), band], amount_mode="BANDED_ESTIMATE")
    by_token = {
        item["account_token"]: item
        for item in result["estimated_fund_locations"]
    }
    assert by_token["tok_pytm_a"]["amount_paise"] is None
    assert (
        by_token["tok_pytm_a"]["amount_lower_bound_paise"],
        by_token["tok_pytm_a"]["amount_upper_bound_paise"],
    ) == (600, 800)
    assert (
        by_token["tok_sbin_a"]["amount_lower_bound_paise"],
        by_token["tok_sbin_a"]["amount_upper_bound_paise"],
    ) == (200, 400)
    assert result["accounted_total_paise"] is None
    assert result["accounted_total_range_paise"] == {
        "lower_bound_paise": 1_000,
        "upper_bound_paise": 1_000,
    }
    assert result["uncertainty"]["location_bounds_are_correlated"] is True
    assert result["conservation_check"]["double_counted"] is False
    assert any("correlated" in item for item in result["limitations"])


def test_banded_seed_requires_banded_request_and_bounds() -> None:
    banded_seed = _event(
        "seed-event",
        "SEED",
        "tok_hdfc_a",
        "tok_pytm_a",
        ts=100,
        order=1,
        amount=None,
        amount_mode="BANDED_ESTIMATE",
        lower=800,
        upper=1_200,
    )
    with pytest.raises(ValueError, match="BANDED_ESTIMATE"):
        trace_funds("SEED", 100, 200, [banded_seed])
    result = trace_funds(
        "SEED",
        100,
        200,
        [banded_seed],
        amount_mode="BANDED_ESTIMATE",
    )
    assert result["seed_amount_paise"] is None
    assert result["seed_amount_range_paise"] == {
        "lower_bound_paise": 800,
        "upper_bound_paise": 1_200,
    }
    assert result["retained_total_paise"] is None


def test_exact_mode_rejects_an_active_banded_transfer() -> None:
    band = _event(
        "band",
        "BAND",
        "tok_pytm_a",
        "tok_sbin_a",
        ts=110,
        order=2,
        amount=None,
        amount_mode="BANDED_ESTIMATE",
        lower=200,
        upper=400,
        src_bank="PYTM",
        dst_bank="SBIN",
    )
    with pytest.raises(ValueError, match="BANDED_ESTIMATE is required"):
        _trace([_seed(), band])


def test_bad_amounts_and_cutoffs_are_rejected() -> None:
    seed = _seed()
    for bad_amount in (-1, 1000.0, True):
        bad = copy.deepcopy(seed)
        bad["amount_paise"] = bad_amount
        with pytest.raises(ValidationError):
            trace_funds("SEED", 100, 200, [bad])
    with pytest.raises(ValueError, match="start_ts"):
        trace_funds("SEED", 99, 200, [seed])
    with pytest.raises(ValueError, match="as_of_ts"):
        trace_funds("SEED", 100, 99, [seed])
    with pytest.raises(ValueError, match="start_order"):
        trace_funds("SEED", 100, 200, [seed], start_order=2)


def test_input_permutation_produces_identical_response() -> None:
    events = [
        _seed(),
        _event("first", "FIRST", "tok_pytm_a", "tok_sbin_a", ts=110, order=2, amount=300,
               src_bank="PYTM", dst_bank="SBIN"),
        _event("second", "SECOND", "tok_sbin_a", "tok_icic_a", ts=120, order=3, amount=100,
               src_bank="SBIN", dst_bank="ICIC"),
    ]
    assert _trace(events) == _trace(list(reversed(events)))


@pytest.mark.parametrize("seed", range(8))
def test_deterministic_random_transfer_graphs_conserve_each_exact_prefix(seed: int) -> None:
    rng = random.Random(seed)
    events = [_seed(amount=10_000)]
    tokens = [
        ("tok_pytm_a", "PYTM"),
        ("tok_sbin_a", "SBIN"),
        ("tok_icic_a", "ICIC"),
        ("tok_hdfc_b", "HDFC"),
    ]
    for index in range(20):
        source_index = rng.randrange(len(tokens))
        target_index = rng.randrange(len(tokens) - 1)
        if target_index >= source_index:
            target_index += 1
        source, source_bank = tokens[source_index]
        target, target_bank = tokens[target_index]
        events.append(
            _event(
                f"random-{seed}-{index}",
                f"RANDOM_{seed}_{index}",
                source,
                target,
                ts=110 + index,
                order=index + 2,
                amount=rng.randint(1, 2_000),
                src_bank=source_bank,
                dst_bank=target_bank,
            )
        )
    result = _trace(events)
    assert result["accounted_total_paise"] == 10_000
    assert result["discrepancy_paise"] == 0
    assert result["double_counted"] is False
    assert all(
        location.get("amount_paise", 0) >= 0
        for location in result["estimated_fund_locations"]
        if location["amount_paise"] is not None
    )
