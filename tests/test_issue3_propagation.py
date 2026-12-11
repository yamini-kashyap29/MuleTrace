from __future__ import annotations

import copy
import math
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.propagate import (  # noqa: E402
    DIRECT_HIGH_RISK_DEMO_THRESHOLD,
    propagate_risk,
)
from mulenet.trace_contracts import (  # noqa: E402
    DuplicateEventIDError,
)


def _event(
    event_id: str,
    txn_id: str,
    src: str,
    dst: str,
    *,
    ts: int,
    order: int,
    amount_paise: int | None = 1_000_000,
    amount_mode: str = "EXACT_SYNTHETIC",
    event_type: str = "SETTLED",
    src_bank: str = "HDFC",
    dst_bank: str = "PYTM",
) -> dict:
    payload = {
        "contract_version": "1.0",
        "event_id": event_id,
        "event_order": order,
        "txn_id": txn_id,
        "event_type": event_type,
        "effective_ts": ts,
        "initiated_ts": ts,
        "src_token": src,
        "dst_token": dst,
        "src_bank": src_bank,
        "dst_bank": dst_bank,
        "currency": "INR",
        "amount_paise": amount_paise,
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
        "destination_credited_paise": amount_paise,
        "synthetic_data_mode": "MOCK",
        "history_source": "synthetic propagation test",
        "history_completeness": "COMPLETE",
        "source_ledger_status": "SETTLED",
        "exit_classification": None,
    }
    if amount_mode == "BANDED_ESTIMATE":
        payload.update(
            {
                "amount_paise": None,
                "amount_band_paise": "0-2M",
                "amount_lower_bound_paise": 0,
                "amount_upper_bound_paise": 2_000_000,
                "destination_credited_paise": None,
            }
        )
    if event_type == "HELD":
        payload.update(
            {
                "source_ledger_status": "HELD",
                "reservation_bank": src_bank,
                "hold_expires_ts": ts + 60,
                "reservation_evidence": True,
                "sender_reserved_paise": amount_paise,
                "destination_credited_paise": 0,
            }
        )
    elif event_type == "ACCEPTED":
        payload.update(
            {
                "source_ledger_status": "VALIDATED_PENDING_PROCESSING",
                "destination_credited_paise": 0,
            }
        )
    return payload


def _signal(
    token: str,
    score: float,
    *,
    ts: int = 100,
    order: int | None = 1,
    bank: str = "HDFC",
    propagation_included: bool = False,
    reason_codes: list[str] | None = None,
) -> dict:
    return {
        "contract_version": "1.0",
        "account_token": token,
        "bank": bank,
        "observation_ts": ts,
        "observation_order": order,
        "score": score,
        "model_provenance": {
            "model_name": "synthetic-test-model",
            "model_version": "test-1",
            "evidence_source": "synthetic propagation fixture",
        },
        "approved_reason_codes": reason_codes or [],
        "propagation_included": propagation_included,
        "evidence_completeness": "COMPLETE",
        "history_completeness": "COMPLETE",
        "synthetic_data_mode": "MOCK",
    }


def _run(edges, risk_map, **kwargs):
    return propagate_risk(
        edges,
        risk_map,
        as_of_ts=1_000,
        **kwargs,
    )


def test_shorter_transfer_delay_yields_stronger_evidence() -> None:
    events = [
        _event("e1", "t1", "tok_v1_a", "tok_v1_near", ts=110, order=1),
        _event("e2", "t2", "tok_v1_a", "tok_v1_far", ts=120, order=2),
    ]
    result = _run(events, {"tok_v1_a": _signal("tok_v1_a", 0.8)}, tau_sec=100)
    assert result["tok_v1_near"].propagated_risk > result["tok_v1_far"].propagated_risk
    assert result["tok_v1_near"].evidence_path[0].steps[0].decay_factor == pytest.approx(
        math.exp(-10 / 100)
    )


def test_amount_weighting_is_bounded_and_can_be_explicitly_unweighted() -> None:
    events = [
        _event("e1", "t1", "tok_v1_a", "tok_v1_small", ts=110, order=1, amount_paise=500_000),
        _event("e2", "t2", "tok_v1_a", "tok_v1_large", ts=110, order=2, amount_paise=2_000_000),
    ]
    weighted = _run(
        events,
        {"tok_v1_a": _signal("tok_v1_a", 0.8)},
        attenuation=1.0,
        tau_sec=3600,
        amount_reference_paise=1_000_000,
    )
    small_step = weighted["tok_v1_small"].evidence_path[0].steps[0]
    large_step = weighted["tok_v1_large"].evidence_path[0].steps[0]
    assert small_step.amount_weight == 0.5
    assert large_step.amount_weight == 1.0
    assert 0.0 <= small_step.candidate_risk <= 1.0
    assert 0.0 <= large_step.candidate_risk <= 1.0

    unweighted = _run(
        events[:1],
        {"tok_v1_a": _signal("tok_v1_a", 0.8)},
        attenuation=1.0,
    )
    step = unweighted["tok_v1_small"].evidence_path[0].steps[0]
    assert step.amount_weight == 1.0
    assert step.amount_weight_mode == "UNWEIGHTED_NO_APPROVED_REFERENCE"
    assert "unweighted" in " ".join(unweighted["tok_v1_small"].limitations).lower()


def test_banded_amount_uses_unweighted_mode_and_missing_score_is_rejected() -> None:
    banded = _event(
        "e1",
        "t1",
        "tok_v1_a",
        "tok_v1_b",
        ts=110,
        order=1,
        amount_paise=None,
        amount_mode="BANDED_ESTIMATE",
    )
    result = _run(
        [banded],
        {"tok_v1_a": _signal("tok_v1_a", 0.7)},
        amount_reference_paise=1_000_000,
    )
    step = result["tok_v1_b"].evidence_path[0].steps[0]
    assert step.amount_weight == 1.0
    assert step.amount_weight_mode == "UNWEIGHTED_AMOUNT_UNAVAILABLE"

    missing_score = _signal("tok_v1_a", 0.7)
    missing_score.pop("score")
    with pytest.raises(ValidationError):
        _run([banded], {"tok_v1_a": missing_score})


def test_propagation_is_directed_and_keeps_local_and_combined_separate() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    result = _run(
        [event],
        {
            "tok_v1_a": _signal("tok_v1_a", 0.8),
            "tok_v1_b": _signal("tok_v1_b", 0.2, bank="PYTM"),
        },
    )
    assert result["tok_v1_a"].local_risk == 0.8
    assert result["tok_v1_a"].propagated_risk is None
    assert result["tok_v1_b"].local_risk == 0.2
    assert result["tok_v1_b"].propagated_risk > 0.0
    assert result["tok_v1_b"].combined_risk is None
    assert result["tok_v1_a"].supporting_txn_ids == ()
    assert result["tok_v1_b"].supporting_txn_ids == ("t1",)


def test_future_events_and_signals_observed_after_transfer_are_excluded() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    future_event = _event("e2", "t2", "tok_v1_a", "tok_v1_c", ts=300, order=2)
    result = propagate_risk(
        [event, future_event],
        {
            "tok_v1_a": [
                _signal("tok_v1_a", 0.8, ts=120),
                _signal("tok_v1_a", 0.9, ts=300),
            ]
        },
        as_of_ts=200,
    )
    assert result["tok_v1_b"].propagated_risk is None
    assert result["tok_v1_c"].propagated_risk is None
    assert any("Future lifecycle events" in item for item in result["tok_v1_c"].limitations)
    assert any("Future risk signal" in item for item in result["tok_v1_a"].limitations)


def test_same_timestamp_signal_requires_comparable_observation_order() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    without_order = _run([event], {"tok_v1_a": _signal("tok_v1_a", 0.8, ts=110, order=None)})
    assert without_order["tok_v1_b"].propagated_risk is None
    assert any("lacks a comparable" in item for item in without_order["tok_v1_b"].limitations)

    after_order = _run([event], {"tok_v1_a": _signal("tok_v1_a", 0.8, ts=110, order=1)})
    assert after_order["tok_v1_b"].propagated_risk is None
    before_order = _run([event], {"tok_v1_a": _signal("tok_v1_a", 0.8, ts=110, order=0)})
    assert before_order["tok_v1_b"].propagated_risk is not None


def test_duplicate_lifecycle_events_are_rejected_not_amplified() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    with pytest.raises(DuplicateEventIDError):
        _run([event, copy.deepcopy(event)], {"tok_v1_a": _signal("tok_v1_a", 0.8)})

    second_settlement = _event(
        "e2", "t1", "tok_v1_a", "tok_v1_b", ts=111, order=2
    )
    with pytest.raises(ValueError, match="Multiple settled lifecycle"):
        _run(
            [event, second_settlement],
            {"tok_v1_a": _signal("tok_v1_a", 0.8)},
        )


def test_duplicate_risk_signals_do_not_amplify_evidence() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    signal = _signal("tok_v1_a", 0.8)
    once = _run([event], {"tok_v1_a": [signal]})
    repeated = _run([event], {"tok_v1_a": [signal, copy.deepcopy(signal)]})
    assert repeated["tok_v1_b"].propagated_risk == once["tok_v1_b"].propagated_risk
    assert len(repeated["tok_v1_b"].evidence_path) == len(
        once["tok_v1_b"].evidence_path
    )


def test_cycles_are_bounded_and_cannot_amplify_the_source_score() -> None:
    events = [
        _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1),
        _event("e2", "t2", "tok_v1_b", "tok_v1_a", ts=120, order=2, src_bank="PYTM", dst_bank="HDFC"),
        _event("e3", "t3", "tok_v1_a", "tok_v1_b", ts=130, order=3),
    ]
    result = _run(
        events,
        {"tok_v1_a": _signal("tok_v1_a", 0.8)},
        attenuation=1.0,
        max_hops=5,
    )
    assert result["tok_v1_a"].local_risk == 0.8
    assert result["tok_v1_a"].propagated_risk is None
    assert result["tok_v1_b"].propagated_risk <= 0.8
    assert all(path.hop_depth <= 5 for item in result.values() for path in item.evidence_path)


def test_maximum_hop_depth_is_respected() -> None:
    events = [
        _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1),
        _event(
            "e2",
            "t2",
            "tok_v1_b",
            "tok_v1_c",
            ts=120,
            order=2,
            src_bank="PYTM",
            dst_bank="SBIN",
        ),
        _event(
            "e3",
            "t3",
            "tok_v1_c",
            "tok_v1_d",
            ts=130,
            order=3,
            src_bank="SBIN",
            dst_bank="ICIC",
        ),
    ]
    result = _run(
        events,
        {"tok_v1_a": _signal("tok_v1_a", 0.8)},
        max_hops=2,
    )
    assert result["tok_v1_c"].hop_depth == 2
    assert result["tok_v1_c"].propagated_risk is not None
    assert result["tok_v1_d"].propagated_risk is None


def test_held_or_pending_transaction_does_not_create_destination_exposure() -> None:
    held = _event(
        "e1",
        "t1",
        "tok_v1_a",
        "tok_v1_b",
        ts=110,
        order=1,
        event_type="HELD",
    )
    accepted = _event(
        "e2",
        "t2",
        "tok_v1_a",
        "tok_v1_c",
        ts=120,
        order=2,
        event_type="ACCEPTED",
    )
    result = _run([held, accepted], {"tok_v1_a": _signal("tok_v1_a", 0.9)})
    assert result["tok_v1_b"].propagated_risk is None
    assert result["tok_v1_c"].propagated_risk is None
    assert result["tok_v1_b"].supporting_txn_ids == ()


def test_disconnected_account_retains_local_evidence_only() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    result = _run(
        [event],
        {
            "tok_v1_a": _signal("tok_v1_a", 0.4),
            "tok_v1_disconnected": _signal("tok_v1_disconnected", 0.7),
        },
    )
    assert result["tok_v1_disconnected"].local_risk == 0.7
    assert result["tok_v1_disconnected"].propagated_risk is None
    assert result["tok_v1_b"].propagated_risk is not None


def test_earlier_signal_remains_available_for_earlier_transfer() -> None:
    events = [
        _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1),
        _event("e2", "t2", "tok_v1_a", "tok_v1_c", ts=130, order=2),
    ]
    result = _run(
        events,
        {
            "tok_v1_a": [
                _signal("tok_v1_a", 0.4, ts=100, order=1),
                _signal("tok_v1_a", 0.9, ts=120, order=2),
            ]
        },
        tau_sec=1000,
        attenuation=1.0,
    )
    assert result["tok_v1_b"].propagated_risk == pytest.approx(
        0.4 * math.exp(-10 / 1000)
    )
    later_sources = {
        path.source_observed_ts
        for path in result["tok_v1_c"].evidence_path
        if path.hop_depth > 0
    }
    assert later_sources == {100, 120}


def test_hybrid_signal_with_propagation_is_not_propagated_again() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    result = _run(
        [event],
        {
            "tok_v1_a": _signal(
                "tok_v1_a", 0.95, propagation_included=True
            )
        },
    )
    assert result["tok_v1_a"].local_risk is None
    assert result["tok_v1_b"].propagated_risk is None
    assert any("excluded to prevent duplicate" in item for item in result["tok_v1_a"].limitations)
    assert result["tok_v1_b"].combined_risk is None


def test_deterministic_ordering_and_path_provenance() -> None:
    events = [
        _event(
            "e2",
            "t2",
            "tok_v1_b",
            "tok_v1_c",
            ts=120,
            order=2,
            src_bank="PYTM",
            dst_bank="SBIN",
        ),
        _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1),
    ]
    signals = {
        "tok_v1_a": _signal(
            "tok_v1_a", 0.8, reason_codes=["HIGH_TRANSACTION_VELOCITY"]
        )
    }
    first = _run(events, signals)
    second = _run(list(reversed(events)), signals)
    assert {token: asdict(value) for token, value in first.items()} == {
        token: asdict(value) for token, value in second.items()
    }
    path = first["tok_v1_c"].evidence_path[0]
    assert path.txn_ids == ("t1", "t2")
    assert path.token_path == ("tok_v1_a", "tok_v1_b", "tok_v1_c")
    assert path.hop_depth == 2
    assert first["tok_v1_c"].decay_applied is True
    assert "CROSS_BANK_LINK" in first["tok_v1_c"].reason_codes
    assert "MULTI_HOP_EXPOSURE" in first["tok_v1_c"].reason_codes
    assert "TEMPORAL_DECAY_APPLIED" in first["tok_v1_c"].reason_codes


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"tau_sec": 0}, "tau_sec"),
        ({"tau_sec": float("nan")}, "tau_sec"),
        ({"tau_sec": float("inf")}, "tau_sec"),
        ({"attenuation": -0.1}, "attenuation"),
        ({"attenuation": 1.1}, "attenuation"),
        ({"attenuation": float("nan")}, "attenuation"),
        ({"max_hops": -1}, "max_hops"),
        ({"max_hops": True}, "max_hops"),
        ({"amount_reference_paise": 0}, "amount_reference_paise"),
        ({"amount_reference_paise": True}, "amount_reference_paise"),
    ],
)
def test_invalid_parameters_are_rejected(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        propagate_risk([], {}, as_of_ts=1_000, **kwargs)


@pytest.mark.parametrize("as_of_ts", [-1, True])
def test_invalid_as_of_timestamps_are_rejected(as_of_ts: int | bool) -> None:
    with pytest.raises(ValueError, match="as_of_ts"):
        propagate_risk([], {}, as_of_ts=as_of_ts)


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_scores_are_rejected(score: float) -> None:
    signal = _signal("tok_v1_a", score)
    with pytest.raises(ValidationError):
        propagate_risk([], {"tok_v1_a": signal}, as_of_ts=1_000)


def test_invalid_event_amount_and_incompatible_risk_map_are_rejected() -> None:
    event = _event(
        "e1",
        "t1",
        "tok_v1_a",
        "tok_v1_b",
        ts=110,
        order=1,
        amount_paise=-1,
    )
    with pytest.raises(ValidationError):
        _run([event], {"tok_v1_a": _signal("tok_v1_a", 0.8)})

    with pytest.raises(ValueError, match="does not match"):
        _run([], {"tok_v1_other": _signal("tok_v1_a", 0.8)})

    valid_event = _event("e2", "t2", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    with pytest.raises(ValueError, match="bank does not match"):
        _run(
            [valid_event],
            {"tok_v1_a": _signal("tok_v1_a", 0.8, bank="ICIC")},
        )


def test_demo_reason_threshold_is_explicit_and_uncombined() -> None:
    event = _event("e1", "t1", "tok_v1_a", "tok_v1_b", ts=110, order=1)
    result = _run([event], {"tok_v1_a": _signal("tok_v1_a", 0.8)})
    assert DIRECT_HIGH_RISK_DEMO_THRESHOLD == 0.5
    assert "DIRECT_HIGH_RISK_LINK" in result["tok_v1_a"].reason_codes
    assert result["tok_v1_b"].combined_risk is None
