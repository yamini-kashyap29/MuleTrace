"""Chronological seed-priority attribution over normalized lifecycle events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from mulenet.trace_contracts import (
    CONTRACT_VERSION,
    ConflictingEventIDError,
    LifecycleEvent,
    TraceResponse,
    validate_event_stream,
)

_EXACT = "EXACT_SYNTHETIC"
_BANDED = "BANDED_ESTIMATE"
_APPROVED_EXIT = "SYNTHETIC_TRACE_BOUNDARY_EXIT_NOT_ACTUAL_LEDGER_EXIT"
_TERMINAL_STATES = frozenset(("SETTLED", "RELEASED", "CANCELLED"))


@dataclass(frozen=True)
class _Lot:
    allocation_id: int
    lower: int
    upper: int
    path: tuple[str, ...]


@dataclass
class _Reservation:
    sender_token: str
    sender_bank: str
    destination_token: str
    destination_bank: str
    held_event: LifecycleEvent
    lots: list[_Lot]


def _strict_int(value: object, name: str, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _event_range(event: LifecycleEvent) -> tuple[int, int]:
    if event.amount_mode == _EXACT:
        if event.amount_paise is None:
            raise ValueError(f"event {event.event_id!r} has no exact amount")
        return event.amount_paise, event.amount_paise
    if event.amount_lower_bound_paise is None or event.amount_upper_bound_paise is None:
        raise ValueError(f"event {event.event_id!r} has no valid amount bounds")
    return event.amount_lower_bound_paise, event.amount_upper_bound_paise


def _event_identity(event: LifecycleEvent) -> tuple[object, ...]:
    return (
        event.src_token,
        event.dst_token,
        event.src_bank,
        event.dst_bank,
        event.currency,
        event.amount_mode,
        event.amount_paise,
        event.amount_band_paise,
        event.amount_lower_bound_paise,
        event.amount_upper_bound_paise,
        event.channel,
        event.token_version,
        event.initiated_ts,
        event.initiated_order,
        event.synthetic_data_mode,
    )


def _deduplicate_events(
    edges: Iterable[dict | LifecycleEvent],
) -> tuple[list[LifecycleEvent], bool]:
    by_id: dict[str, LifecycleEvent] = {}
    deduplicated = False
    for raw in edges:
        event = LifecycleEvent.model_validate(raw)
        previous = by_id.get(event.event_id)
        if previous is None:
            by_id[event.event_id] = event
            continue
        if previous.model_dump() != event.model_dump():
            raise ConflictingEventIDError(
                f"event_id {event.event_id!r} was reused with different content"
            )
        deduplicated = True

    events = validate_event_stream(list(by_id.values()))
    by_order = sorted(events, key=lambda event: event.event_order)
    if any(
        later.effective_ts < earlier.effective_ts
        for earlier, later in zip(by_order, by_order[1:])
    ):
        raise ValueError("effective timestamps conflict with authoritative event order")
    return events, deduplicated


def _validate_transaction_identities(events: list[LifecycleEvent]) -> set[str]:
    identities: dict[str, tuple[object, ...]] = {}
    banks_by_token: dict[str, str] = {}
    states: dict[str, str] = {}
    limitations: set[str] = set()

    for event in events:
        identity = _event_identity(event)
        previous = identities.get(event.txn_id)
        if previous is not None and previous != identity:
            raise ValueError(f"transaction {event.txn_id!r} has conflicting metadata")
        identities[event.txn_id] = identity

        for token, bank in (
            (event.src_token, event.src_bank),
            (event.dst_token, event.dst_bank),
        ):
            previous_bank = banks_by_token.get(token)
            if previous_bank is not None and previous_bank != bank:
                raise ValueError(f"token {token!r} is associated with conflicting banks")
            banks_by_token[token] = bank

        state = states.get(event.txn_id)
        if event.event_type == "ACCEPTED":
            if state is not None:
                raise ValueError(f"transaction {event.txn_id!r} has an invalid repeated acceptance")
            states[event.txn_id] = "ACCEPTED"
        elif event.event_type == "HELD":
            if state not in (None, "ACCEPTED"):
                raise ValueError(f"transaction {event.txn_id!r} has an impossible hold transition")
            states[event.txn_id] = "HELD"
        elif event.event_type == "RELEASED":
            if state not in (None, "HELD"):
                raise ValueError(f"transaction {event.txn_id!r} has an impossible release transition")
            if state is None:
                limitations.add("A release has no preceding hold event in supplied history.")
            states[event.txn_id] = "RELEASED"
        elif event.event_type == "SETTLED_AFTER_HOLD":
            if state not in (None, "HELD"):
                raise ValueError(f"transaction {event.txn_id!r} has an impossible held-settlement transition")
            if state is None:
                limitations.add("A held settlement has no preceding hold event in supplied history.")
            states[event.txn_id] = "SETTLED"
        elif event.event_type in ("SETTLED", "EXPLICIT_EXIT"):
            if state == "HELD":
                raise ValueError(
                    f"transaction {event.txn_id!r} must use SETTLED_AFTER_HOLD after a hold"
                )
            if state in _TERMINAL_STATES:
                raise ValueError(f"transaction {event.txn_id!r} has repeated terminal lifecycle events")
            states[event.txn_id] = "SETTLED"
        elif event.event_type == "CANCELLED":
            if state in _TERMINAL_STATES:
                raise ValueError(f"transaction {event.txn_id!r} has an impossible cancellation transition")
            states[event.txn_id] = "CANCELLED"

    return limitations


class _State:
    def __init__(self) -> None:
        self.available: dict[str, list[_Lot]] = {}
        self.reservations: dict[str, _Reservation] = {}
        self.exited: list[_Lot] = []
        self.unknown: list[_Lot] = []
        self.seed_roots: list[_Lot] = []
        self._next_id = 1

    def lot(self, lower: int, upper: int, path: tuple[str, ...]) -> _Lot | None:
        if lower == 0 and upper == 0:
            return None
        lot = _Lot(self._next_id, lower, upper, path)
        self._next_id += 1
        return lot

    def account_lots(self, token: str) -> list[_Lot]:
        return self.available.setdefault(token, [])

    def total_range(self, lots: Iterable[_Lot]) -> tuple[int, int]:
        lower = 0
        upper = 0
        for lot in lots:
            lower += lot.lower
            upper += lot.upper
        return lower, upper

    def consume(
        self,
        token: str,
        amount: tuple[int, int],
        txn_id: str,
        *,
        interval_mode: bool,
    ) -> list[_Lot]:
        source = self.account_lots(token)
        if interval_mode:
            available_lower, available_upper = self.total_range(source)
            amount_lower, amount_upper = amount
            moved_lower = min(available_lower, amount_lower)
            moved_upper = min(available_upper, amount_upper)
            remaining_lower = max(available_lower - amount_upper, 0)
            remaining_upper = max(available_upper - amount_lower, 0)
            paths = tuple(dict.fromkeys(txn for lot in source for txn in lot.path))
            moved_path = tuple(dict.fromkeys((*paths, txn_id)))
            self.available[token] = []
            remainder = self.lot(remaining_lower, remaining_upper, paths)
            moved = self.lot(moved_lower, moved_upper, moved_path)
            if remainder is not None:
                self.available[token].append(remainder)
            return [moved] if moved is not None else []

        remaining_amount = amount[0]
        remaining_lots: list[_Lot] = []
        moved_lots: list[_Lot] = []
        for lot in source:
            available = lot.lower
            taken = min(available, remaining_amount)
            if taken:
                moved = self.lot(taken, taken, (*lot.path, txn_id))
                if moved is not None:
                    moved_lots.append(moved)
                remaining_amount -= taken
            remainder_amount = available - taken
            remainder = self.lot(remainder_amount, remainder_amount, lot.path)
            if remainder is not None:
                remaining_lots.append(remainder)
        self.available[token] = remaining_lots
        return moved_lots

    def move_to_unknown(self, token: str) -> None:
        self.unknown.extend(self.available.pop(token, []))

    def move_reservation_to_unknown(self, txn_id: str) -> None:
        reservation = self.reservations.pop(txn_id, None)
        if reservation is not None:
            self.unknown.extend(reservation.lots)

    def live_lots(self) -> list[_Lot]:
        lots = [lot for account_lots in self.available.values() for lot in account_lots]
        for reservation in self.reservations.values():
            lots.extend(reservation.lots)
        lots.extend(self.exited)
        lots.extend(self.unknown)
        return lots


def _range_bounds(amount: tuple[int, int]) -> dict[str, int]:
    return {"lower_bound_paise": amount[0], "upper_bound_paise": amount[1]}


def _location_amount_fields(amount: tuple[int, int]) -> dict[str, object]:
    lower, upper = amount
    if lower == upper:
        return {"amount_paise": lower}
    return {
        "amount_paise": None,
        "amount_band_paise": f"{lower}-{upper}",
        "amount_lower_bound_paise": lower,
        "amount_upper_bound_paise": upper,
    }


def _lots_by_path(lots: Iterable[_Lot]) -> list[str]:
    return list(dict.fromkeys(txn for lot in lots for txn in lot.path))


def _state_totals(state: _State) -> dict[str, tuple[int, int]]:
    retained = state.total_range(
        lot for account_lots in state.available.values() for lot in account_lots
    )
    reserved = state.total_range(
        lot for reservation in state.reservations.values() for lot in reservation.lots
    )
    return {
        "retained": retained,
        "reserved": reserved,
        "exited": state.total_range(state.exited),
        "unknown": state.total_range(state.unknown),
    }


def _check_state(state: _State, seed_range: tuple[int, int], *, interval_mode: bool) -> bool:
    lots = state.live_lots()
    ids = [lot.allocation_id for lot in lots]
    double_counted = len(ids) != len(set(ids))
    if double_counted:
        raise RuntimeError("trace attribution allocated a lot to more than one state")
    if any(lot.lower < 0 or lot.upper < lot.lower for lot in lots):
        raise RuntimeError("trace attribution produced an invalid amount interval")
    if not interval_mode:
        totals = _state_totals(state)
        accounted = sum(value[0] for value in totals.values())
        if accounted != seed_range[0]:
            raise RuntimeError(
                f"trace conservation failed: seed={seed_range[0]}, accounted={accounted}"
            )
    return double_counted


def _find_seed(events: list[LifecycleEvent], seed_txn_id: str) -> LifecycleEvent:
    matching = [event for event in events if event.txn_id == seed_txn_id]
    if not matching:
        raise ValueError(f"seed transaction {seed_txn_id!r} is missing from history")
    anchors = [
        event
        for event in matching
        if event.event_type in ("SETTLED", "SETTLED_AFTER_HOLD")
    ]
    if len(anchors) != 1:
        raise ValueError(f"seed transaction {seed_txn_id!r} must have one unique settled event")
    if len({_event_identity(event) for event in matching}) != 1:
        raise ValueError(f"seed transaction {seed_txn_id!r} has conflicting lifecycle metadata")
    seed = anchors[0]
    if seed.dst_bank == "TRACE_BOUNDARY":
        raise ValueError("the seed settlement must credit an in-network account")
    return seed


def _history_level(events: Iterable[LifecycleEvent]) -> str:
    levels = {event.history_completeness for event in events}
    if "UNKNOWN" in levels:
        return "UNKNOWN"
    if "PARTIAL" in levels:
        return "PARTIAL"
    return "COMPLETE"


def trace_funds(
    seed_txn_id: str,
    start_ts: int,
    as_of_ts: int,
    edges: Iterable[dict | LifecycleEvent],
    *,
    start_order: int | None = None,
    as_of_order: int | None = None,
    attribution_method: str = "FIFO",
    amount_mode: str = _EXACT,
) -> dict[str, object]:
    """Trace one settled synthetic seed through a chronological event sweep.

    The implementation accepts ``FIFO`` for API compatibility, but reports
    ``SEED_PRIORITY`` because no non-seed opening balances are provided.
    """
    if not isinstance(seed_txn_id, str) or not seed_txn_id.strip():
        raise ValueError("seed_txn_id must be a non-empty string")
    start_ts_checked = _strict_int(start_ts, "start_ts")
    as_of_ts_checked = _strict_int(as_of_ts, "as_of_ts")
    assert start_ts_checked is not None and as_of_ts_checked is not None
    start_ts = start_ts_checked
    as_of_ts = as_of_ts_checked
    start_order = _strict_int(start_order, "start_order", optional=True)
    as_of_order = _strict_int(as_of_order, "as_of_order", optional=True)
    if as_of_ts < start_ts:
        raise ValueError("as_of_ts cannot precede start_ts")
    if attribution_method not in ("FIFO", "SEED_PRIORITY"):
        raise ValueError("attribution_method must be FIFO or SEED_PRIORITY")
    if amount_mode not in (_EXACT, _BANDED):
        raise ValueError("amount_mode must be EXACT_SYNTHETIC or BANDED_ESTIMATE")

    events, deduplicated = _deduplicate_events(edges)
    seed = _find_seed(events, seed_txn_id)
    if start_ts != seed.effective_ts:
        raise ValueError("start_ts must match the seed settlement effective timestamp")
    if start_order is not None and start_order != seed.event_order:
        raise ValueError("start_order must match the seed settlement event order")
    start_order = seed.event_order
    if as_of_ts == start_ts and as_of_order is not None and as_of_order < start_order:
        raise ValueError("as_of_order cannot precede the seed event at the same timestamp")
    if seed.amount_mode == _BANDED and amount_mode != _BANDED:
        raise ValueError("BANDED_ESTIMATE is required for a banded seed amount")
    seed_range = _event_range(seed)

    if as_of_ts == start_ts and as_of_order is not None and as_of_order < start_order:
        raise ValueError("as-of cutoff precedes the seed settlement")

    selected = []
    for event in events:
        if (event.effective_ts, event.event_order) < (start_ts, start_order):
            continue
        if event.effective_ts > as_of_ts:
            continue
        if (
            event.effective_ts == as_of_ts
            and as_of_order is not None
            and event.event_order > as_of_order
        ):
            continue
        selected.append(event)
    if seed not in selected:
        raise ValueError("as-of cutoff excludes the seed settlement")

    selected_txns = {event.txn_id for event in selected}
    validation_events = [
        event
        for event in events
        if event.txn_id in selected_txns
        and (
            event.effective_ts < as_of_ts
            or (
                event.effective_ts == as_of_ts
                and (as_of_order is None or event.event_order <= as_of_order)
            )
        )
    ]
    lifecycle_info = _validate_transaction_identities(validation_events)

    interval_mode = amount_mode == _BANDED
    state = _State()
    initial = state.lot(*seed_range, (seed_txn_id,))
    if initial is not None:
        state.seed_roots.append(initial)
        state.account_lots(seed.dst_token).append(initial)
    _check_state(state, seed_range, interval_mode=interval_mode)

    limitations = {
        "Attribution is seed-priority; no opening balances are supplied to verify FIFO over commingled funds.",
        "Only events in the supplied history can be evaluated; an unreported event cannot be detected from this input alone.",
    }
    limitations.update(lifecycle_info)
    reason_codes = {"SEED_ANCHOR"}
    if lifecycle_info:
        reason_codes.add("HISTORY_INCOMPLETE")
    if deduplicated:
        limitations.add("Identical duplicate event IDs were deduplicated before processing.")
    if interval_mode:
        limitations.add(
            "Banded location bounds are conservative marginal intervals and are correlated; do not sum their lower or upper bounds."
        )

    history_events = [seed]
    sequence_incomplete = bool(lifecycle_info)
    hops: list[dict[str, object]] = []
    seed_hop_amount = _range_bounds(seed_range)
    hops.append(
        {
            "hop": 1,
            "event_id": seed.event_id,
            "event_order": seed.event_order,
            "txn_id": seed.txn_id,
            "ts": seed.effective_ts,
            "delta_sec": None,
            "event_type": seed.event_type,
            "from_token": seed.src_token,
            "from_bank": seed.src_bank,
            "to_token": seed.dst_token,
            "to_bank": seed.dst_bank,
            "txn_amount_paise": seed.amount_paise,
            "txn_amount_band_paise": seed.amount_band_paise,
            "attributed_flow_paise": seed.amount_paise,
            "attributed_flow_range_paise": seed_hop_amount,
            "channel": seed.channel,
            "status": seed.source_ledger_status or seed.event_type,
            "reservation_bank": seed.reservation_bank,
            "sender_reserved_paise": seed.sender_reserved_paise,
            "destination_credited_paise": seed.destination_credited_paise,
            "exit_classification": seed.exit_classification,
            "history_source": seed.history_source,
            "supporting_txn_ids": [seed.txn_id],
            "is_seed": True,
        }
    )

    hold_events = {
        event.txn_id: event
        for event in validation_events
        if event.event_type == "HELD"
    }
    processed_settlements: set[str] = set()
    previous_ts = seed.effective_ts

    for event in selected:
        if event.event_id == seed.event_id:
            continue
        if event.txn_id == seed_txn_id and event.event_type in ("SETTLED", "SETTLED_AFTER_HOLD"):
            raise ValueError("seed transaction has an additional settlement event")

        history_events.append(event)
        flow: list[_Lot] = []
        action = "NO_CREDIT"
        source_amount = _event_range(event)
        if event.event_type in ("SETTLED", "HELD", "EXPLICIT_EXIT"):
            available_range = state.total_range(state.account_lots(event.src_token))
            if event.amount_mode == _BANDED and available_range[1] > 0 and not interval_mode:
                raise ValueError(
                    "BANDED_ESTIMATE is required when a banded transfer can affect attributed funds"
                )
            flow = state.consume(
                event.src_token,
                source_amount,
                event.txn_id,
                interval_mode=interval_mode,
            )

        moved_range = state.total_range(flow)
        if event.event_type == "ACCEPTED":
            action = "NO_CREDIT"
        elif event.event_type == "SETTLED":
            if event.txn_id in processed_settlements:
                raise ValueError(f"transaction {event.txn_id!r} has a repeated settlement")
            processed_settlements.add(event.txn_id)
            if event.dst_bank == "TRACE_BOUNDARY":
                state.unknown.extend(flow)
                action = "UNCLASSIFIED_BOUNDARY_TRANSFER"
                reason_codes.add("UNKNOWN_LOCATION")
                limitations.add(
                    f"Settlement {event.event_id} targets the trace boundary without an approved exit classification."
                )
            else:
                state.account_lots(event.dst_token).extend(flow)
                action = "SETTLED_TRANSFER"
            reason_codes.add("SETTLED_ATTRIBUTION")
        elif event.event_type == "HELD":
            if event.txn_id in state.reservations:
                raise ValueError(f"transaction {event.txn_id!r} has more than one active hold")
            state.reservations[event.txn_id] = _Reservation(
                sender_token=event.src_token,
                sender_bank=event.reservation_bank or event.src_bank,
                destination_token=event.dst_token,
                destination_bank=event.dst_bank,
                held_event=event,
                lots=flow,
            )
            action = "SENDER_RESERVATION"
            reason_codes.add("SENDER_RESERVATION")
        elif event.event_type == "RELEASED":
            reservation = state.reservations.pop(event.txn_id, None)
            if reservation is not None:
                state.account_lots(reservation.sender_token).extend(reservation.lots)
                flow = reservation.lots
                moved_range = state.total_range(flow)
                action = "RESERVATION_RELEASED"
            elif event.txn_id not in hold_events:
                limitations.add(
                    f"Release {event.event_id} has no hold event in supplied history; affected funds are unknown."
                )
                state.move_to_unknown(event.src_token)
                state.move_to_unknown(event.dst_token)
                reason_codes.add("UNKNOWN_LOCATION")
                action = "INCOMPLETE_RELEASE"
            else:
                action = "NO_SEED_RESERVATION"
            reason_codes.add("HOLD_RELEASED")
        elif event.event_type == "SETTLED_AFTER_HOLD":
            if event.txn_id in processed_settlements:
                raise ValueError(f"transaction {event.txn_id!r} has a repeated settlement")
            processed_settlements.add(event.txn_id)
            reservation = state.reservations.pop(event.txn_id, None)
            if reservation is not None:
                flow = reservation.lots
                state.account_lots(reservation.destination_token).extend(flow)
                moved_range = state.total_range(flow)
                action = "SETTLED_RESERVED_FUNDS"
            elif event.txn_id not in hold_events:
                limitations.add(
                    f"Settlement {event.event_id} has no hold event in supplied history; affected funds are unknown."
                )
                state.move_to_unknown(event.src_token)
                state.move_to_unknown(event.dst_token)
                reason_codes.add("UNKNOWN_LOCATION")
                action = "INCOMPLETE_HELD_SETTLEMENT"
            else:
                action = "NO_SEED_RESERVATION"
            reason_codes.add("SETTLED_AFTER_HOLD")
        elif event.event_type == "CANCELLED":
            reservation = state.reservations.pop(event.txn_id, None)
            if reservation is not None:
                state.account_lots(reservation.sender_token).extend(reservation.lots)
                flow = reservation.lots
                moved_range = state.total_range(flow)
                action = "RESERVATION_CANCELLED"
        elif event.event_type == "EXPLICIT_EXIT":
            if event.exit_classification == _APPROVED_EXIT:
                state.exited.extend(flow)
                action = "SYNTHETIC_TRACE_BOUNDARY_EXIT"
                reason_codes.add("SYNTHETIC_TRACE_BOUNDARY_EXIT")
                limitations.add(
                    "A classified exit is from the defined synthetic trace boundary, not proof of leaving an actual ledger."
                )
            else:
                state.unknown.extend(flow)
                action = "UNAPPROVED_EXIT_CLASSIFICATION"
                limitations.add(
                    f"Exit {event.event_id} has no approved trace-boundary classification; attribution is unknown."
                )
                reason_codes.add("UNKNOWN_LOCATION")

        if event.history_completeness != "COMPLETE":
            for token in {event.src_token, event.dst_token}:
                state.move_to_unknown(token)
            state.move_reservation_to_unknown(event.txn_id)
            limitations.add(
                f"Event {event.event_id} has {event.history_completeness.lower()} history; affected location is unknown."
            )
            reason_codes.add("HISTORY_INCOMPLETE")
            reason_codes.add("UNKNOWN_LOCATION")

        double_counted = _check_state(state, seed_range, interval_mode=interval_mode)
        hop = {
            "hop": len(hops) + 1,
            "event_id": event.event_id,
            "event_order": event.event_order,
            "txn_id": event.txn_id,
            "ts": event.effective_ts,
            "delta_sec": event.effective_ts - previous_ts,
            "event_type": event.event_type,
            "from_token": event.src_token,
            "from_bank": event.src_bank,
            "to_token": event.dst_token,
            "to_bank": event.dst_bank,
            "txn_amount_paise": event.amount_paise,
            "txn_amount_band_paise": event.amount_band_paise,
            "attributed_flow_paise": moved_range[0] if moved_range[0] == moved_range[1] else None,
            "attributed_flow_range_paise": _range_bounds(moved_range),
            "channel": event.channel,
            "status": event.source_ledger_status or event.event_type,
            "reservation_bank": event.reservation_bank,
            "sender_reserved_paise": event.sender_reserved_paise,
            "destination_credited_paise": (
                0 if event.event_type == "HELD" else event.destination_credited_paise
            ),
            "exit_classification": event.exit_classification,
            "history_source": event.history_source,
            "supporting_txn_ids": _lots_by_path(flow),
            "attribution_action": action,
            "double_counted": double_counted,
        }
        hops.append(hop)
        previous_ts = event.effective_ts

    totals = _state_totals(state)
    retained_total = totals["retained"]
    reserved_total = totals["reserved"]
    exited_total = totals["exited"]
    unknown_total = totals["unknown"]
    exact_mode = not interval_mode
    if exact_mode:
        accounted_range = (
            retained_total[0] + reserved_total[0] + exited_total[0] + unknown_total[0],
            retained_total[1] + reserved_total[1] + exited_total[1] + unknown_total[1],
        )
    else:
        accounted_range = state.total_range(state.seed_roots)
        if accounted_range != seed_range:
            raise RuntimeError("banded trace lost the correlated seed-principal range")
    exact_retained = retained_total[0] if retained_total[0] == retained_total[1] else None
    exact_reserved = reserved_total[0] if reserved_total[0] == reserved_total[1] else None
    exact_exited = exited_total[0] if exited_total[0] == exited_total[1] else None
    exact_unknown = unknown_total[0] if unknown_total[0] == unknown_total[1] else None
    exact_accounted = accounted_range[0] if accounted_range[0] == accounted_range[1] else None
    exact_seed = seed_range[0] if seed_range[0] == seed_range[1] else None
    discrepancy = None
    if exact_mode:
        exact_totals = (exact_seed, exact_retained, exact_reserved, exact_exited, exact_unknown)
        if any(value is None for value in exact_totals):
            raise RuntimeError("exact trace unexpectedly produced a non-exact conservation total")
        assert exact_seed is not None
        assert exact_retained is not None
        assert exact_reserved is not None
        assert exact_exited is not None
        assert exact_unknown is not None
        discrepancy = exact_seed - exact_retained - exact_reserved - exact_exited - exact_unknown
        if discrepancy != 0:
            raise RuntimeError(f"final trace conservation failed by {discrepancy} paise")
    if exact_mode:
        assert discrepancy is not None
        discrepancy_range = (discrepancy, discrepancy)
    else:
        discrepancy_range = (
            seed_range[0] - accounted_range[0],
            seed_range[1] - accounted_range[1],
        )

    locations: list[dict[str, object]] = []
    banks: dict[str, str] = {}
    for event in selected:
        banks[event.src_token] = event.src_bank
        banks[event.dst_token] = event.dst_bank
    for token in sorted(state.available):
        lots = state.available[token]
        amount = state.total_range(lots)
        if amount[1] == 0:
            continue
        locations.append(
            {
                "account_token": token,
                "bank_id": banks[token],
                "location_type": "RETAINED_IN_ACCOUNT",
                **_location_amount_fields(amount),
                "supporting_txn_ids": _lots_by_path(lots),
            }
        )
    reservations: list[dict[str, object]] = []
    for txn_id, reservation in sorted(state.reservations.items()):
        amount = state.total_range(reservation.lots)
        if amount[1] == 0:
            continue
        entry = {
            "account_token": reservation.sender_token,
            "bank_id": reservation.sender_bank,
            "location_type": "RESERVED_AT_SENDER",
            **_location_amount_fields(amount),
            "reservation_bank": reservation.sender_bank,
            "sender_reserved_paise": reservation.held_event.sender_reserved_paise,
            "destination_token": reservation.destination_token,
            "destination_credited_paise": 0,
            "destination_credited_range_paise": {"lower_bound_paise": 0, "upper_bound_paise": 0},
            "txn_id": txn_id,
            "held_event_id": reservation.held_event.event_id,
            "supporting_txn_ids": _lots_by_path(reservation.lots),
        }
        reservations.append(entry)
        locations.append(entry.copy())
    if state.exited:
        amount = state.total_range(state.exited)
        locations.append(
            {
                "account_token": None,
                "bank_id": "TRACE_BOUNDARY",
                "location_type": "EXITED_FROM_TRACE_BOUNDARY",
                **_location_amount_fields(amount),
                "supporting_txn_ids": _lots_by_path(state.exited),
            }
        )
    if state.unknown:
        amount = state.total_range(state.unknown)
        locations.append(
            {
                "account_token": None,
                "bank_id": None,
                "location_type": "UNKNOWN",
                **_location_amount_fields(amount),
                "supporting_txn_ids": _lots_by_path(state.unknown),
            }
        )

    conservation = {
        "seed_amount_paise": exact_seed if exact_mode else None,
        "retained_total_paise": exact_retained if exact_mode else None,
        "reserved_total_paise": exact_reserved if exact_mode else None,
        "held_total_paise": exact_reserved if exact_mode else None,
        "exited_total_paise": exact_exited if exact_mode else None,
        "unknown_total_paise": exact_unknown if exact_mode else None,
        "held_destination_credit_paise": 0 if exact_mode else None,
        "accounted_total_paise": exact_accounted if exact_mode else None,
        "discrepancy_paise": discrepancy if exact_mode else None,
        "double_counted": _check_state(state, seed_range, interval_mode=interval_mode),
        "seed_amount_range_paise": _range_bounds(seed_range),
        "retained_total_range_paise": _range_bounds(retained_total),
        "reserved_total_range_paise": _range_bounds(reserved_total),
        "exited_total_range_paise": _range_bounds(exited_total),
        "unknown_total_range_paise": _range_bounds(unknown_total),
        "accounted_total_range_paise": _range_bounds(accounted_range),
        "discrepancy_range_paise": _range_bounds(discrepancy_range),
    }
    uncertainty_notes = sorted(
        limitation for limitation in limitations if "band" in limitation.lower()
    )
    response = {
        "contract_version": CONTRACT_VERSION,
        "synthetic_data_mode": seed.synthetic_data_mode,
        "amount_mode": amount_mode,
        "history_completeness": (
            "PARTIAL" if sequence_incomplete and _history_level(history_events) == "COMPLETE"
            else _history_level(history_events)
        ),
        "seed_account_token": seed.dst_token,
        "seed_txn_id": seed.txn_id,
        "seed_amount_paise": exact_seed if seed.amount_mode == _EXACT else None,
        "seed_amount_band_paise": seed.amount_band_paise,
        "seed_amount_range_paise": _range_bounds(seed_range),
        "start_ts": start_ts,
        "start_order": start_order,
        "as_of_ts": as_of_ts,
        "as_of_order": as_of_order,
        "hops": hops,
        "estimated_fund_locations": locations,
        "reservations": reservations,
        "retained_total_paise": exact_retained if exact_mode else None,
        "retained_total_range_paise": _range_bounds(retained_total),
        "reserved_total_paise": exact_reserved if exact_mode else None,
        "reserved_total_range_paise": _range_bounds(reserved_total),
        "exited_total_paise": exact_exited if exact_mode else None,
        "exited_total_range_paise": _range_bounds(exited_total),
        "unknown_total_paise": exact_unknown if exact_mode else None,
        "unknown_total_range_paise": _range_bounds(unknown_total),
        "accounted_total_paise": exact_accounted if exact_mode else None,
        "accounted_total_range_paise": _range_bounds(accounted_range),
        "discrepancy_paise": discrepancy if exact_mode else None,
        "discrepancy_range_paise": _range_bounds(discrepancy_range),
        "double_counted": conservation["double_counted"],
        "attribution_method": "SEED_PRIORITY",
        "requested_attribution_method": attribution_method,
        "limitations": sorted(limitations),
        "reason_codes": sorted(reason_codes),
        "conservation_check": conservation,
        "uncertainty": {
            "amount_mode": amount_mode,
            "seed_amount_range": _range_bounds(seed_range) if interval_mode else None,
            "notes": uncertainty_notes,
            "location_bounds_are_correlated": interval_mode,
        },
    }
    TraceResponse.model_validate(response)
    return response
