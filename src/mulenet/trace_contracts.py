"""Versioned contracts for synthetic fund-trace lifecycle and risk evidence."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)

from mulenet.privacy import SUPPORTED_BANKS
from mulenet.xgb_model import APPROVED_REASON_CODES

CONTRACT_VERSION = "1.0"
TRACE_BOUNDARY_BANK = "TRACE_BOUNDARY"

SyntheticDataMode = Literal["MOCK", "LIVE_SYNTHETIC"]
AmountMode = Literal["EXACT_SYNTHETIC", "BANDED_ESTIMATE"]
HistoryCompleteness = Literal["COMPLETE", "PARTIAL", "UNKNOWN"]
LifecycleEventType = Literal[
    "ACCEPTED",
    "SETTLED",
    "HELD",
    "RELEASED",
    "SETTLED_AFTER_HOLD",
    "CANCELLED",
    "EXPLICIT_EXIT",
]
LedgerStatus = Literal[
    "VALIDATED_PENDING_PROCESSING",
    "PENDING_REVIEW_HOLD",
    "HISTORICAL_SEED",
    "HELD",
    "RELEASED",
    "CANCELLED",
    "BLOCKED",
    "SETTLED",
]
BankCode = Literal["HDFC", "ICIC", "PYTM", "SBIN", "TRACE_BOUNDARY"]

_REASON_CODES = frozenset(APPROVED_REASON_CODES.values())


class ContractModel(BaseModel):
    """Strict, additive-safe base for versioned JSON contracts."""

    model_config = ConfigDict(extra="forbid", strict=True)


class LifecycleEvent(ContractModel):
    """One observed or classified transaction lifecycle event.

    ``effective_ts`` is when this lifecycle transition took effect. The
    optional ``initiated_ts``/``initiated_order`` retain the distinct
    transaction-initiation position when the source provides it.
    """

    contract_version: Literal["1.0"] = CONTRACT_VERSION
    event_id: StrictStr = Field(min_length=1)
    event_order: StrictInt = Field(ge=0)
    txn_id: StrictStr = Field(min_length=1)
    event_type: LifecycleEventType
    effective_ts: StrictInt = Field(ge=0)
    initiated_ts: StrictInt | None = Field(default=None, ge=0)
    initiated_order: StrictInt | None = Field(default=None, ge=0)
    src_token: StrictStr = Field(min_length=1)
    dst_token: StrictStr = Field(min_length=1)
    src_bank: StrictStr = Field(min_length=1)
    dst_bank: StrictStr = Field(min_length=1)
    currency: Literal["INR"]
    amount_paise: StrictInt | None = Field(default=None, gt=0)
    amount_band_paise: StrictStr | None = None
    amount_lower_bound_paise: StrictInt | None = Field(default=None, ge=0)
    amount_upper_bound_paise: StrictInt | None = Field(default=None, gt=0)
    amount_mode: AmountMode
    channel: StrictStr = Field(min_length=1)
    token_version: StrictStr | None = None
    reservation_bank: StrictStr | None = None
    hold_expires_ts: StrictInt | None = Field(default=None, ge=0)
    reservation_evidence: StrictBool = False
    sender_reserved_paise: StrictInt | None = Field(default=None, ge=0)
    destination_credited_paise: StrictInt | None = Field(default=None, ge=0)
    synthetic_data_mode: SyntheticDataMode
    history_source: StrictStr = Field(min_length=1)
    history_completeness: HistoryCompleteness
    source_ledger_status: LedgerStatus | None = None
    exit_classification: StrictStr | None = None

    @model_validator(mode="after")
    def validate_event(self) -> "LifecycleEvent":
        for name in (
            "event_id",
            "txn_id",
            "src_token",
            "dst_token",
            "src_bank",
            "dst_bank",
            "channel",
            "history_source",
        ):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be blank")

        if self.src_bank not in SUPPORTED_BANKS:
            raise ValueError(f"unsupported src_bank: {self.src_bank}")
        if self.dst_bank not in SUPPORTED_BANKS and self.dst_bank != TRACE_BOUNDARY_BANK:
            raise ValueError(f"unsupported dst_bank: {self.dst_bank}")

        if self.amount_mode == "EXACT_SYNTHETIC":
            if self.amount_paise is None or self.amount_band_paise is not None:
                raise ValueError("EXACT_SYNTHETIC requires amount_paise only")
            if self.amount_lower_bound_paise is not None or self.amount_upper_bound_paise is not None:
                raise ValueError("exact amounts must not include band uncertainty bounds")
        else:
            if self.amount_paise is not None or not self.amount_band_paise:
                raise ValueError("BANDED_ESTIMATE requires amount_band_paise only")
            if self.amount_lower_bound_paise is None or self.amount_upper_bound_paise is None:
                raise ValueError("banded amounts require lower and upper paise bounds")
            if self.amount_upper_bound_paise < self.amount_lower_bound_paise:
                raise ValueError("amount upper bound must be at least its lower bound")

        if self.initiated_ts is not None and self.initiated_ts > self.effective_ts:
            raise ValueError("transaction initiation cannot follow its lifecycle effective time")
        if (
            self.initiated_ts == self.effective_ts
            and self.initiated_order is not None
            and self.initiated_order > self.event_order
        ):
            raise ValueError("transaction initiation order cannot follow its lifecycle event order")

        if self.reservation_bank is not None and self.reservation_bank not in SUPPORTED_BANKS:
            raise ValueError("reservation_bank must name a supported sender bank")
        if self.sender_reserved_paise is not None and self.amount_paise is not None:
            if self.sender_reserved_paise > self.amount_paise:
                raise ValueError("sender reservation cannot exceed the transaction amount")

        if self.event_type in ("HELD", "RELEASED", "SETTLED_AFTER_HOLD"):
            if not self.reservation_evidence:
                raise ValueError(f"{self.event_type} requires sender reservation evidence")
            if self.reservation_bank != self.src_bank:
                raise ValueError(f"{self.event_type} reservation must remain at the sender bank")

        if self.event_type == "HELD":
            if self.source_ledger_status != "HELD":
                raise ValueError("HELD requires source_ledger_status='HELD'")
            if self.amount_paise is None or self.sender_reserved_paise != self.amount_paise:
                raise ValueError("HELD requires an exact sender reservation for the transaction amount")
            if self.destination_credited_paise != 0:
                raise ValueError("HELD funds must not be credited to the destination")
            if self.hold_expires_ts is not None and self.hold_expires_ts < self.effective_ts:
                raise ValueError("hold expiry cannot precede the reservation time")

        if self.event_type == "SETTLED_AFTER_HOLD":
            if self.source_ledger_status != "SETTLED":
                raise ValueError("SETTLED_AFTER_HOLD requires a settled ledger status")
            if self.sender_reserved_paise != 0:
                raise ValueError("settlement after hold must clear this transaction's reservation")

        if self.event_type == "RELEASED":
            if self.source_ledger_status != "RELEASED":
                raise ValueError("RELEASED requires source_ledger_status='RELEASED'")
            if self.sender_reserved_paise not in (None, 0):
                raise ValueError("released funds are no longer reserved for this transaction")

        if self.event_type == "ACCEPTED":
            if self.source_ledger_status not in (
                None,
                "VALIDATED_PENDING_PROCESSING",
                "PENDING_REVIEW_HOLD",
                "HISTORICAL_SEED",
            ):
                raise ValueError("ACCEPTED is incompatible with the source ledger status")
            if self.destination_credited_paise not in (None, 0):
                raise ValueError("an accepted or pending transaction has no destination credit")

        if self.event_type == "SETTLED":
            if self.source_ledger_status not in (None, "SETTLED"):
                raise ValueError("SETTLED requires a settled ledger status")
            if (
                self.amount_paise is not None
                and self.dst_bank != TRACE_BOUNDARY_BANK
                and self.destination_credited_paise != self.amount_paise
            ):
                raise ValueError("settled transfers require a matching destination credit")

        if self.event_type == "CANCELLED":
            if self.source_ledger_status not in (None, "CANCELLED", "BLOCKED"):
                raise ValueError("CANCELLED requires a cancelled or blocked ledger status")
            if self.destination_credited_paise not in (None, 0):
                raise ValueError("cancelled or blocked transactions do not credit the destination")

        if self.event_type == "EXPLICIT_EXIT":
            if self.dst_bank != TRACE_BOUNDARY_BANK:
                raise ValueError("EXPLICIT_EXIT must target the defined trace boundary")
            if not self.exit_classification or not self.exit_classification.strip():
                raise ValueError("EXPLICIT_EXIT requires an explicit exit classification")
            if self.source_ledger_status != "SETTLED":
                raise ValueError("EXPLICIT_EXIT requires a settled synthetic transfer")
            if self.destination_credited_paise not in (None, 0):
                raise ValueError("trace-boundary exit is not a destination ledger credit")

        return self


class ModelProvenance(ContractModel):
    model_name: StrictStr = Field(min_length=1)
    model_version: StrictStr = Field(min_length=1)
    evidence_source: StrictStr = Field(min_length=1)


class RiskSignal(ContractModel):
    contract_version: Literal["1.0"] = CONTRACT_VERSION
    account_token: StrictStr = Field(min_length=1)
    bank: StrictStr = Field(min_length=1)
    observation_ts: StrictInt = Field(ge=0)
    observation_order: StrictInt | None = Field(default=None, ge=0)
    score: StrictFloat = Field(ge=0.0, le=1.0)
    model_provenance: ModelProvenance
    approved_reason_codes: list[StrictStr]
    propagation_included: StrictBool
    evidence_completeness: HistoryCompleteness
    history_completeness: HistoryCompleteness
    synthetic_data_mode: SyntheticDataMode

    @model_validator(mode="after")
    def validate_signal(self) -> "RiskSignal":
        if self.bank not in SUPPORTED_BANKS:
            raise ValueError(f"unsupported risk-signal bank: {self.bank}")
        if not self.account_token.strip():
            raise ValueError("account_token must not be blank")
        unknown = set(self.approved_reason_codes) - _REASON_CODES
        if unknown:
            raise ValueError(f"reason codes are not approved: {sorted(unknown)}")
        if len(set(self.approved_reason_codes)) != len(self.approved_reason_codes):
            raise ValueError("approved_reason_codes must not contain duplicates")
        return self


class TraceRequest(ContractModel):
    contract_version: Literal["1.0"] = CONTRACT_VERSION
    seed_txn_id: StrictStr = Field(min_length=1)
    start_ts: StrictInt = Field(ge=0)
    start_order: StrictInt = Field(ge=0)
    as_of_ts: StrictInt = Field(ge=0)
    as_of_order: StrictInt | None = Field(default=None, ge=0)
    synthetic_data_mode: SyntheticDataMode
    amount_mode: AmountMode
    history_completeness: HistoryCompleteness
    scenario_id: StrictStr | None = None
    data_context: StrictStr = Field(min_length=1)

    @model_validator(mode="after")
    def validate_window(self) -> "TraceRequest":
        if not self.seed_txn_id.strip() or not self.data_context.strip():
            raise ValueError("seed_txn_id and data_context must not be blank")
        if self.as_of_ts < self.start_ts:
            raise ValueError("as_of_ts cannot precede start_ts")
        if (
            self.as_of_ts == self.start_ts
            and self.as_of_order is not None
            and self.as_of_order < self.start_order
        ):
            raise ValueError("as_of_order cannot precede start_order at the same timestamp")
        if self.scenario_id is not None and not self.scenario_id.strip():
            raise ValueError("scenario_id must be non-empty when supplied")
        return self


class AmountRange(ContractModel):
    lower_bound_paise: StrictInt = Field(ge=0)
    upper_bound_paise: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> "AmountRange":
        if self.upper_bound_paise < self.lower_bound_paise:
            raise ValueError("upper amount bound must be at least the lower bound")
        return self


class TraceHop(ContractModel):
    hop: StrictInt = Field(ge=1)
    event_id: StrictStr = Field(min_length=1)
    event_order: StrictInt = Field(ge=0)
    txn_id: StrictStr = Field(min_length=1)
    ts: StrictInt = Field(ge=0)
    delta_sec: StrictInt | None = Field(default=None, ge=0)
    event_type: LifecycleEventType
    from_token: StrictStr = Field(min_length=1)
    from_bank: StrictStr = Field(min_length=1)
    to_token: StrictStr = Field(min_length=1)
    to_bank: StrictStr = Field(min_length=1)
    txn_amount_paise: StrictInt | None = Field(default=None, gt=0)
    txn_amount_band_paise: StrictStr | None = None
    attributed_flow_paise: StrictInt | None = Field(default=None, ge=0)
    channel: StrictStr = Field(min_length=1)
    status: StrictStr
    reservation_bank: StrictStr | None = None
    sender_reserved_paise: StrictInt | None = Field(default=None, ge=0)
    destination_credited_paise: StrictInt | None = Field(default=None, ge=0)
    exit_classification: StrictStr | None = None
    history_source: StrictStr = Field(min_length=1)
    attributed_flow_range_paise: AmountRange | None = None
    supporting_txn_ids: list[StrictStr] = Field(default_factory=list)
    attribution_action: StrictStr | None = None
    double_counted: StrictBool | None = None
    is_seed: StrictBool = False


class FundLocation(ContractModel):
    account_token: StrictStr | None = None
    bank_id: BankCode | None = None
    location_type: Literal[
        "RETAINED_IN_ACCOUNT",
        "RESERVED_AT_SENDER",
        "EXITED_FROM_TRACE_BOUNDARY",
        "UNKNOWN",
    ]
    amount_paise: StrictInt | None = Field(default=None, ge=0)
    amount_band_paise: StrictStr | None = None
    amount_lower_bound_paise: StrictInt | None = Field(default=None, ge=0)
    amount_upper_bound_paise: StrictInt | None = Field(default=None, ge=0)
    reservation_bank: StrictStr | None = None
    sender_reserved_paise: StrictInt | None = Field(default=None, ge=0)
    destination_token: StrictStr | None = None
    destination_credited_paise: StrictInt | None = Field(default=None, ge=0)
    destination_credited_range_paise: AmountRange | None = None
    txn_id: StrictStr | None = None
    held_event_id: StrictStr | None = None
    supporting_txn_ids: list[StrictStr] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_location(self) -> "FundLocation":
        exact = self.amount_paise is not None
        banded = self.amount_band_paise is not None
        if exact == banded:
            raise ValueError("fund location requires exactly one exact amount or amount band")
        if banded and (
            self.amount_lower_bound_paise is None
            or self.amount_upper_bound_paise is None
            or self.amount_upper_bound_paise < self.amount_lower_bound_paise
        ):
            raise ValueError("banded fund locations require ordered uncertainty bounds")
        if exact and (
            self.amount_lower_bound_paise is not None
            or self.amount_upper_bound_paise is not None
        ):
            raise ValueError("exact fund locations must not include band bounds")
        if self.location_type == "UNKNOWN":
            if (self.account_token is None) != (self.bank_id is None):
                raise ValueError("unknown location token and bank context must be supplied together")
        elif self.location_type == "EXITED_FROM_TRACE_BOUNDARY":
            if self.bank_id != TRACE_BOUNDARY_BANK:
                raise ValueError("exited funds must identify the synthetic trace boundary")
        elif (
            self.account_token is None
            or not self.account_token.strip()
            or self.bank_id is None
        ):
            raise ValueError("retained and reserved locations require a token and bank")
        if self.location_type == "RESERVED_AT_SENDER":
            if self.reservation_bank != self.bank_id:
                raise ValueError("reserved funds must be located at the sender reservation bank")
            if (
                self.amount_paise is not None
                and self.sender_reserved_paise is not None
                and self.sender_reserved_paise < self.amount_paise
            ):
                raise ValueError("sender reservation cannot be less than attributed reserved funds")
            if (
                self.amount_paise is None
                and self.sender_reserved_paise is not None
                and self.amount_upper_bound_paise is not None
                and self.amount_upper_bound_paise > self.sender_reserved_paise
            ):
                raise ValueError("attributed reservation bounds exceed the sender reservation")
            if self.sender_reserved_paise is None:
                raise ValueError("reserved locations require the exact sender reservation amount")
            if self.destination_credited_paise != 0:
                raise ValueError("held funds must show zero destination credit")
            if self.destination_credited_range_paise is not None and (
                self.destination_credited_range_paise.lower_bound_paise != 0
                or self.destination_credited_range_paise.upper_bound_paise != 0
            ):
                raise ValueError("held funds must have zero destination-credit bounds")
        return self


class ConservationCheck(ContractModel):
    seed_amount_paise: StrictInt | None = Field(default=None, ge=0)
    retained_total_paise: StrictInt | None = Field(default=None, ge=0)
    reserved_total_paise: StrictInt | None = Field(default=None, ge=0)
    held_total_paise: StrictInt | None = Field(default=None, ge=0)
    exited_total_paise: StrictInt | None = Field(default=None, ge=0)
    unknown_total_paise: StrictInt | None = Field(default=None, ge=0)
    held_destination_credit_paise: StrictInt | None = Field(default=None, ge=0)
    accounted_total_paise: StrictInt | None = Field(default=None, ge=0)
    discrepancy_paise: StrictInt | None = None
    double_counted: StrictBool
    seed_amount_range_paise: AmountRange | None = None
    retained_total_range_paise: AmountRange | None = None
    reserved_total_range_paise: AmountRange | None = None
    exited_total_range_paise: AmountRange | None = None
    unknown_total_range_paise: AmountRange | None = None
    accounted_total_range_paise: AmountRange | None = None
    discrepancy_range_paise: AmountRange | None = None

    @model_validator(mode="after")
    def validate_totals(self) -> "ConservationCheck":
        exact_values = (
            self.seed_amount_paise,
            self.retained_total_paise,
            self.reserved_total_paise,
            self.held_total_paise,
            self.exited_total_paise,
            self.unknown_total_paise,
            self.held_destination_credit_paise,
            self.accounted_total_paise,
            self.discrepancy_paise,
        )
        range_values = (
            self.seed_amount_range_paise,
            self.retained_total_range_paise,
            self.reserved_total_range_paise,
            self.exited_total_range_paise,
            self.unknown_total_range_paise,
            self.accounted_total_range_paise,
            self.discrepancy_range_paise,
        )
        if any(value is None for value in exact_values):
            if all(value is None for value in exact_values) and all(
                value is None for value in range_values
            ):
                return self
            if any(value is None for value in range_values):
                raise ValueError("banded conservation requires complete amount bounds")
            if self.seed_amount_range_paise != self.accounted_total_range_paise:
                raise ValueError("joint accounted bounds must preserve the seed amount range")
            return self

        if self.held_total_paise != self.reserved_total_paise:
            raise ValueError("held_total_paise is the sender-reserved total")
        expected = (
            self.retained_total_paise
            + self.reserved_total_paise
            + self.exited_total_paise
            + self.unknown_total_paise
        )
        if self.accounted_total_paise != expected:
            raise ValueError("accounted_total_paise must exclude duplicate destination-held credit")
        if self.discrepancy_paise != self.seed_amount_paise - expected:
            raise ValueError("discrepancy_paise does not match the conservation totals")
        return self


class Uncertainty(ContractModel):
    amount_mode: AmountMode
    seed_amount_range: AmountRange | None = None
    notes: list[StrictStr] = Field(default_factory=list)
    location_bounds_are_correlated: StrictBool = False


class TraceResponse(ContractModel):
    contract_version: Literal["1.0"] = CONTRACT_VERSION
    synthetic_data_mode: SyntheticDataMode
    amount_mode: AmountMode
    history_completeness: HistoryCompleteness
    seed_account_token: StrictStr = Field(min_length=1)
    seed_txn_id: StrictStr = Field(min_length=1)
    seed_amount_paise: StrictInt | None = Field(default=None, gt=0)
    seed_amount_band_paise: StrictStr | None = None
    hops: list[TraceHop]
    estimated_fund_locations: list[FundLocation]
    conservation_check: ConservationCheck
    attribution_method: Literal["FIFO", "PROPORTIONAL", "UNSPECIFIED", "SEED_PRIORITY"]
    uncertainty: Uncertainty
    limitations: list[StrictStr]
    seed_amount_range_paise: AmountRange | None = None
    start_ts: StrictInt | None = Field(default=None, ge=0)
    start_order: StrictInt | None = Field(default=None, ge=0)
    as_of_ts: StrictInt | None = Field(default=None, ge=0)
    as_of_order: StrictInt | None = Field(default=None, ge=0)
    reservations: list[FundLocation] = Field(default_factory=list)
    retained_total_paise: StrictInt | None = Field(default=None, ge=0)
    retained_total_range_paise: AmountRange | None = None
    reserved_total_paise: StrictInt | None = Field(default=None, ge=0)
    reserved_total_range_paise: AmountRange | None = None
    exited_total_paise: StrictInt | None = Field(default=None, ge=0)
    exited_total_range_paise: AmountRange | None = None
    unknown_total_paise: StrictInt | None = Field(default=None, ge=0)
    unknown_total_range_paise: AmountRange | None = None
    accounted_total_paise: StrictInt | None = Field(default=None, ge=0)
    accounted_total_range_paise: AmountRange | None = None
    discrepancy_paise: StrictInt | None = None
    discrepancy_range_paise: AmountRange | None = None
    double_counted: StrictBool | None = None
    reason_codes: list[StrictStr] = Field(default_factory=list)
    requested_attribution_method: StrictStr | None = None

    @model_validator(mode="after")
    def validate_response(self) -> "TraceResponse":
        if not self.seed_account_token.strip() or not self.seed_txn_id.strip():
            raise ValueError("seed identifiers must not be blank")
        if self.uncertainty.amount_mode != self.amount_mode:
            raise ValueError("response and uncertainty amount modes must agree")

        if self.amount_mode == "EXACT_SYNTHETIC":
            if self.seed_amount_paise is None or self.seed_amount_band_paise is not None:
                raise ValueError("EXACT_SYNTHETIC responses require seed_amount_paise")
            if self.conservation_check.seed_amount_paise != self.seed_amount_paise:
                raise ValueError("exact response seed amount must match conservation seed amount")
            if self.uncertainty.seed_amount_range is not None:
                raise ValueError("exact synthetic responses must not invent an amount range")
        else:
            if self.seed_amount_paise is None and not self.seed_amount_band_paise:
                raise ValueError("banded seeds require an explicit seed amount band")
            if self.uncertainty.seed_amount_range is None:
                raise ValueError("banded traces require explicit seed amount uncertainty bounds")
            if self.conservation_check.accounted_total_paise is not None:
                raise ValueError("banded estimates must not claim exact conservation totals")
            if (
                self.seed_amount_paise is not None
                and self.seed_amount_range_paise is not None
                and (
                    self.seed_amount_range_paise.lower_bound_paise != self.seed_amount_paise
                    or self.seed_amount_range_paise.upper_bound_paise != self.seed_amount_paise
                )
            ):
                raise ValueError("an exact seed amount must agree with its degenerate range")
        return self


class DuplicateEventIDError(ValueError):
    """Raised when an event stream repeats an event ID."""


class ConflictingEventIDError(ValueError):
    """Raised when an event ID is reused for different lifecycle content."""


class DuplicateEventOrderError(ValueError):
    """Raised when two distinct events claim the same event order."""


def validate_event_stream(events: list[dict] | list[LifecycleEvent]) -> list[LifecycleEvent]:
    """Validate an event stream, reject ID/order collisions, and order by time.

    Same-timestamp events are valid and use ``event_order`` as their tie-breaker.
    Repeated event IDs are rejected, including byte-for-byte duplicate events;
    retries must be deduplicated by the source before they become a trace stream.
    """
    parsed = [LifecycleEvent.model_validate(event) for event in events]
    by_id: dict[str, LifecycleEvent] = {}
    by_order: dict[int, str] = {}
    for event in parsed:
        previous = by_id.get(event.event_id)
        if previous is not None:
            if previous.model_dump() != event.model_dump():
                raise ConflictingEventIDError(
                    f"event_id {event.event_id!r} was reused with different content"
                )
            raise DuplicateEventIDError(f"duplicate event_id {event.event_id!r}")
        other_event = by_order.get(event.event_order)
        if other_event is not None:
            raise DuplicateEventOrderError(
                f"event_order {event.event_order} is shared by {other_event!r} and {event.event_id!r}"
            )
        by_id[event.event_id] = event
        by_order[event.event_order] = event.event_id
    return sorted(parsed, key=lambda event: (event.effective_ts, event.event_order))


def events_in_trace_window(
    events: list[LifecycleEvent],
    request: TraceRequest,
) -> list[LifecycleEvent]:
    """Return events in the inclusive start/as-of window using order at ties."""
    selected = []
    for event in events:
        if event.effective_ts < request.start_ts or event.effective_ts > request.as_of_ts:
            continue
        if event.effective_ts == request.start_ts and event.event_order < request.start_order:
            continue
        if (
            request.as_of_order is not None
            and event.effective_ts == request.as_of_ts
            and event.event_order > request.as_of_order
        ):
            continue
        selected.append(event)
    return selected


def resolve_seed_event(
    events: list[LifecycleEvent],
    request: TraceRequest,
) -> LifecycleEvent:
    """Resolve the unique settled seed transaction at its declared start order."""
    matching = [event for event in events if event.txn_id == request.seed_txn_id]
    if not matching:
        raise ValueError(f"seed transaction {request.seed_txn_id!r} is missing from history")
    transaction_identities = {
        (event.src_token, event.dst_token, event.src_bank, event.dst_bank)
        for event in matching
    }
    if len(transaction_identities) != 1:
        raise ValueError(f"seed transaction {request.seed_txn_id!r} has conflicting identities")
    anchors = [
        event
        for event in matching
        if event.event_type in ("SETTLED", "SETTLED_AFTER_HOLD")
    ]
    if len(anchors) != 1:
        raise ValueError(f"seed transaction {request.seed_txn_id!r} must have one settled anchor")
    seed = anchors[0]
    if (seed.effective_ts, seed.event_order) != (request.start_ts, request.start_order):
        raise ValueError("seed event position must match start_ts and start_order")
    if seed.amount_mode != request.amount_mode:
        raise ValueError("seed transaction and trace request amount modes must agree")
    if request.amount_mode == "EXACT_SYNTHETIC" and seed.amount_paise is None:
        raise ValueError("exact trace requests require an exact seed amount")
    if request.amount_mode == "BANDED_ESTIMATE" and seed.amount_band_paise is None:
        raise ValueError("banded trace requests require a banded seed amount")
    return seed


def event_type_for_ledger_status(
    status: str,
    *,
    reservation_evidence: bool = False,
    prior_status: str | None = None,
    trace_boundary_exit: bool = False,
) -> LifecycleEventType:
    """Map persisted ledger statuses without treating pending state as a credit.

    ``HELD`` is accepted only with independent sender-reservation evidence.
    A plain ``SETTLED`` after a prior ``HELD`` is a separate lifecycle event.
    ``HISTORICAL_SEED`` remains an accepted history record, not a new live
    settlement. ``PENDING_REVIEW_HOLD`` is also only an accepted/pending event.
    """
    if status == "VALIDATED_PENDING_PROCESSING":
        return "ACCEPTED"
    if status == "PENDING_REVIEW_HOLD":
        return "ACCEPTED"
    if status == "HISTORICAL_SEED":
        return "ACCEPTED"
    if status == "HELD":
        if not reservation_evidence:
            raise ValueError("HELD status is not proof of sender reservation")
        return "HELD"
    if status == "RELEASED":
        return "RELEASED"
    if status == "CANCELLED" or status == "BLOCKED":
        return "CANCELLED"
    if status == "SETTLED":
        if trace_boundary_exit:
            return "EXPLICIT_EXIT"
        if prior_status == "HELD":
            return "SETTLED_AFTER_HOLD"
        return "SETTLED"
    raise ValueError(f"unsupported ledger status: {status}")
