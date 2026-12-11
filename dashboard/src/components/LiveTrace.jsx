import React, { useCallback, useEffect, useRef, useState } from "react";
import cytoscape from "cytoscape";
import { api } from "../api.js";

const SCN06_START = 1765451180;
const SCN06_END = 1765451900;
const SCN06_SEED = "SCN06_SEED_001";
const SCN06_ACCOUNT = "tok_mock_hdfc_seed_001";
const MAX_REPLAY_EVENTS = 50;
const SCENARIO_SEEDS = {
  "SCN-04": "SCN04_TXN_001",
  "SCN-05": "SCN05_TXN_001",
  "SCN-06": "SCN06_TXN_001",
};

// Keep only the fund-trace fixture here; the shared JSON also contains bank-local appeal examples.
const MOCK_HOPS = [
  {
    hop: 1, event_id: "scn06-event-001", event_order: 1, txn_id: SCN06_SEED,
    ts: SCN06_START, event_type: "SETTLED", from_token: SCN06_ACCOUNT,
    from_bank: "HDFC", to_token: "tok_mock_pytm_001", to_bank: "PYTM",
    txn_amount_paise: 20000000, attributed_flow_paise: 20000000, attribution_action: "SEED",
  },
  {
    hop: 2, event_id: "scn06-event-002", event_order: 2, txn_id: "SCN06_TXN_002",
    ts: 1765451300, event_type: "HELD", from_token: "tok_mock_pytm_001",
    from_bank: "PYTM", to_token: "tok_mock_icic_001", to_bank: "ICIC",
    txn_amount_paise: 11500000, attributed_flow_paise: 11500000,
    attribution_action: "RESERVE", reservation_bank: "PYTM", sender_reserved_paise: 11500000,
    destination_credited_paise: 0, hold_expires_ts: 1765537700,
  },
  {
    hop: 3, event_id: "scn06-event-003", event_order: 3, txn_id: "SCN06_TXN_003",
    ts: 1765451420, event_type: "SETTLED", from_token: "tok_mock_pytm_001",
    from_bank: "PYTM", to_token: "tok_mock_sbin_001", to_bank: "SBIN",
    txn_amount_paise: 7500000, attributed_flow_paise: 7500000,
    attribution_action: "TRANSFER",
  },
  {
    hop: 4, event_id: "scn06-event-004", event_order: 4, txn_id: "SCN06_TXN_004",
    ts: 1765451600, event_type: "SETTLED", from_token: "tok_mock_sbin_001",
    from_bank: "SBIN", to_token: "tok_mock_pytm_001", to_bank: "PYTM",
    txn_amount_paise: 5000000, attributed_flow_paise: 5000000,
    attribution_action: "TRANSFER",
  },
  {
    hop: 5, event_id: "scn06-event-005", event_order: 5, txn_id: "SCN06_TXN_005",
    ts: SCN06_END, event_type: "EXPLICIT_EXIT", from_token: "tok_mock_pytm_001",
    from_bank: "PYTM", to_token: "tok_mock_trace_boundary_001",
    to_bank: "TRACE_BOUNDARY", txn_amount_paise: 4000000,
    attributed_flow_paise: 4000000, attribution_action: "EXIT",
  },
];

const MOCK_TRACE = {
  contract_version: "1.0",
  synthetic_data_mode: "MOCK",
  amount_mode: "EXACT_SYNTHETIC",
  history_completeness: "COMPLETE",
  attribution_method: "SEED_PRIORITY",
  seed_txn_id: SCN06_SEED,
  seed_account_token: SCN06_ACCOUNT,
  seed_amount_paise: 20000000,
  start_ts: SCN06_START,
  start_order: 1,
  as_of_ts: SCN06_END,
  as_of_order: 5,
  hops: MOCK_HOPS,
  estimated_fund_locations: [
    { account_token: "tok_mock_pytm_001", bank_id: "PYTM", location_type: "RETAINED_IN_ACCOUNT", amount_paise: 2000000 },
    {
      account_token: "tok_mock_pytm_001", bank_id: "PYTM", location_type: "RESERVED_AT_SENDER",
      amount_paise: 11500000, reservation_bank: "PYTM", destination_token: "tok_mock_icic_001",
      destination_credited_paise: 0, txn_id: "SCN06_TXN_002",
    },
    { account_token: "tok_mock_sbin_001", bank_id: "SBIN", location_type: "RETAINED_IN_ACCOUNT", amount_paise: 2500000 },
    { account_token: "tok_mock_trace_boundary_001", bank_id: "TRACE_BOUNDARY", location_type: "EXITED_FROM_TRACE_BOUNDARY", amount_paise: 4000000 },
  ],
  reservations: [{
    txn_id: "SCN06_TXN_002",
    reservation_bank: "PYTM",
    sender_reserved_paise: 11500000,
    destination_token: "tok_mock_icic_001",
    destination_credited_paise: 0,
    hold_expires_ts: 1765537700,
    status: "HELD",
  }],
  retained_total_paise: 4500000,
  reserved_total_paise: 11500000,
  exited_total_paise: 4000000,
  unknown_total_paise: 0,
  accounted_total_paise: 20000000,
  discrepancy_paise: 0,
  double_counted: false,
  reason_codes: [],
  limitations: [
    "Synthetic fixture evidence is illustrative and not proof of fraud.",
    "Seed-priority attribution is not verified FIFO over all commingled funds.",
    "The explicit exit is a synthetic trace-boundary classification, not a real ledger exit.",
  ],
  conservation_check: {
    seed_amount_paise: 20000000,
    retained_total_paise: 4500000,
    reserved_total_paise: 11500000,
    exited_total_paise: 4000000,
    unknown_total_paise: 0,
    held_destination_credit_paise: 0,
    accounted_total_paise: 20000000,
    discrepancy_paise: 0,
    double_counted: false,
  },
};

function safeInteger(value) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function formatPaise(value) {
  if (!safeInteger(value)) return "Unavailable";
  const amount = BigInt(value);
  const rupees = amount / 100n;
  const paise = (amount % 100n).toString().padStart(2, "0");
  return `₹${rupees.toLocaleString("en-IN")}.${paise}`;
}

function formatAmount(value, bounds) {
  if (safeInteger(value)) return formatPaise(value);
  if (bounds && safeInteger(bounds.lower_bound_paise) && safeInteger(bounds.upper_bound_paise)) {
    return `${formatPaise(bounds.lower_bound_paise)}–${formatPaise(bounds.upper_bound_paise)} (range)`;
  }
  return "Unavailable";
}

function formatTransactionAmount(hop) {
  const lower = hop.txn_amount_lower_bound_paise ?? hop.amount_lower_bound_paise;
  const upper = hop.txn_amount_upper_bound_paise ?? hop.amount_upper_bound_paise;
  if (safeInteger(hop.txn_amount_paise)) return formatPaise(hop.txn_amount_paise);
  if (safeInteger(lower) && safeInteger(upper)) {
    return `${formatPaise(lower)}–${formatPaise(upper)} (range)`;
  }
  return hop.txn_amount_band_paise
    ? "Banded estimate · numeric bounds unavailable"
    : "Unavailable";
}

function formatTimestamp(value) {
  if (!safeInteger(value) || value > 8640000000000) return "Unavailable";
  return new Date(value * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

function findReservation(trace, hop) {
  return (trace.reservations || []).find((item) => item.txn_id === hop.txn_id);
}

function holdStatus(hop, hops) {
  const later = hops.find((item) =>
    item.txn_id === hop.txn_id
    && (item.event_type === "RELEASED" || item.event_type === "SETTLED_AFTER_HOLD" || item.event_type === "CANCELLED")
    && (item.event_order ?? item.hop ?? 0) > (hop.event_order ?? hop.hop ?? 0)
  );
  if (later?.event_type === "RELEASED") return `released at ${formatTimestamp(later.ts)}`;
  if (later?.event_type === "SETTLED_AFTER_HOLD") return `settled after hold at ${formatTimestamp(later.ts)}`;
  if (later?.event_type === "CANCELLED") return `cancelled at ${formatTimestamp(later.ts)}`;
  return "not released as of this trace cutoff";
}

function statusClass(eventType) {
  if (eventType === "HELD") return "trace-held";
  if (eventType === "RELEASED") return "trace-released";
  if (eventType === "EXPLICIT_EXIT") return "trace-exit";
  return "trace-settled";
}

function TraceGraph({ hops }) {
  const box = useRef(null);
  const graph = useRef(null);

  useEffect(() => {
    if (!box.current) return undefined;
    const nodes = new Map();
    const edges = [];
    const addNode = (token, bank) => {
      if (!token || nodes.has(token)) return;
      const index = nodes.size;
      nodes.set(token, {
        data: { id: `node-${index}`, token, bank: bank || "Unknown" },
        position: { x: 110 + (index % 5) * 190, y: 75 + Math.floor(index / 5) * 145 },
      });
    };
    const ordered = [...hops].sort((a, b) => (a.event_order ?? a.hop ?? 0) - (b.event_order ?? b.hop ?? 0));
    ordered.forEach((hop, index) => {
      addNode(hop.from_token, hop.from_bank);
      addNode(hop.to_token, hop.to_bank);
      if (!hop.from_token || !hop.to_token) return;
      const source = nodes.get(hop.from_token);
      const target = nodes.get(hop.to_token);
      edges.push({
        data: {
          id: `edge-${index}`,
          source: source.data.id,
          target: target.data.id,
          eventType: hop.event_type || "UNKNOWN",
          label: `${hop.event_order ?? hop.hop ?? index + 1} · ${hop.event_type || "UNKNOWN"}`,
        },
      });
    });

    graph.current?.destroy();
    graph.current = cytoscape({
      container: box.current,
      elements: [...nodes.values(), ...edges],
      style: [
        {
          selector: "node",
          style: {
            "background-color": "#5aa9e6",
            label: "data(bank)",
            color: "#dfe5ec",
            "font-size": 10,
            "text-valign": "center",
            "text-halign": "center",
            width: 112,
            height: 38,
            shape: "round-rectangle",
            "text-wrap": "ellipsis",
          },
        },
        {
          selector: "edge",
          style: {
            width: 2,
            "line-color": "#4fa87a",
            "target-arrow-color": "#4fa87a",
            "target-arrow-shape": "triangle",
            "curve-style": "bezier",
            label: "data(label)",
            "font-size": 8,
            color: "#aeb9c6",
            "text-background-color": "#0f1216",
            "text-background-opacity": 1,
            "text-background-padding": 2,
          },
        },
        {
          selector: 'edge[eventType = "HELD"]',
          style: { "line-color": "#e08c3a", "target-arrow-color": "#e08c3a", "line-style": "dashed" },
        },
        {
          selector: 'edge[eventType = "RELEASED"]',
          style: { "line-color": "#5aa9e6", "target-arrow-color": "#5aa9e6" },
        },
        {
          selector: 'edge[eventType = "EXPLICIT_EXIT"]',
          style: { "line-color": "#e5534b", "target-arrow-color": "#e5534b", "line-style": "dotted" },
        },
      ],
      layout: { name: "preset", fit: true, padding: 28 },
      minZoom: 0.3,
      maxZoom: 2,
    });
    return () => graph.current?.destroy();
  }, [hops]);

  return <div className="trace-graph" ref={box} aria-label="Chronological trace network" />;
}

function SummaryValue({ label, value, bounds }) {
  return (
    <div className="trace-summary-item">
      <span className="muted">{label}</span>
      <strong>{formatAmount(value, bounds)}</strong>
    </div>
  );
}

export default function LiveTrace({ authorization, onDataContextChange }) {
  const [mode, setMode] = useState("MOCK");
  const [scenario, setScenario] = useState("SCN-06");
  const [seedChoice, setSeedChoice] = useState("SCN06");
  const [dataContext, setDataContext] = useState("ISOLATED_REPLAY");
  const [accountToken, setAccountToken] = useState(SCN06_ACCOUNT);
  const [seedTxnId, setSeedTxnId] = useState(SCN06_SEED);
  const [startTs, setStartTs] = useState(String(SCN06_START));
  const [startOrder, setStartOrder] = useState("1");
  const [asOfTs, setAsOfTs] = useState(String(SCN06_END));
  const [asOfOrder, setAsOfOrder] = useState("5");
  const [trace, setTrace] = useState(null);
  const [lastTraceRequest, setLastTraceRequest] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [evaluation, setEvaluation] = useState(null);
  const [evaluationError, setEvaluationError] = useState("");
  const [evaluationLoading, setEvaluationLoading] = useState(false);
  const [replaySize, setReplaySize] = useState("5");
  const [cursor, setCursor] = useState(0);
  const [replayTotal, setReplayTotal] = useState(MOCK_HOPS.length);
  const [replayEvents, setReplayEvents] = useState([]);
  const [scenarioGeneration, setScenarioGeneration] = useState(null);
  const [scenarioRiskProvenance, setScenarioRiskProvenance] = useState("");
  const [scenarioStatusLoading, setScenarioStatusLoading] = useState(false);
  const [scenarioStatusError, setScenarioStatusError] = useState("");
  const [replayBusy, setReplayBusy] = useState(false);
  const [role, setRole] = useState("");
  const [roleError, setRoleError] = useState("");
  const pendingReplayOperation = useRef(null);
  const pendingResetOperation = useRef(null);

  useEffect(() => {
    const activeContext = mode === "MOCK" ? "MOCK_FIXTURES" : dataContext;
    onDataContextChange(
      activeContext,
      ["MOCK_FIXTURES", "SCENARIO_REPLAY"].includes(activeContext) ? scenario : "",
    );
  }, [mode, dataContext, scenario, onDataContextChange]);

  useEffect(() => {
    let active = true;
    setRole("");
    setRoleError("");
    if (!authorization) return () => { active = false; };
    api.audit({ verify_chain: false, limit: 1 }, authorization)
      .then((result) => {
        if (active) setRole(result.authenticated_as?.role || "");
      })
      .catch((requestError) => {
        if (active) setRoleError(String(requestError));
      });
    return () => { active = false; };
  }, [authorization, mode]);

  const applyScenarioStatus = useCallback((status) => {
    const processed = status.events_processed || [];
    setScenarioGeneration(status.generation);
    setScenarioRiskProvenance(status.risk_provenance || "");
    setCursor(status.current_step);
    setReplayTotal(status.total_events);
    setReplayEvents(processed);
    setSeedChoice("SCENARIO");
    setSeedTxnId(status.seed_txn_id);
    if (!processed.length) {
      setAccountToken("");
      setStartTs("");
      setStartOrder("");
      setAsOfTs("");
      setAsOfOrder("");
      return;
    }
    const seedEvent = processed.find((item) => item.txn_id === status.seed_txn_id);
    const latestEvent = processed[processed.length - 1];
    if (seedEvent?.dst_account_token) setAccountToken(seedEvent.dst_account_token);
    if (seedEvent?.effective_ts != null) setStartTs(String(seedEvent.effective_ts));
    if (seedEvent?.ledger_event_order != null) setStartOrder(String(seedEvent.ledger_event_order));
    const latestOrder = latestEvent.ledger_event_order ?? latestEvent.accepted_event_order;
    if (latestEvent.effective_ts != null) setAsOfTs(String(latestEvent.effective_ts));
    if (latestOrder != null) setAsOfOrder(String(latestOrder));
  }, []);

  useEffect(() => {
    let active = true;
    setScenarioStatusError("");
    if (mode !== "LIVE_SYNTHETIC" || dataContext !== "SCENARIO_REPLAY" || !authorization) {
      setScenarioGeneration(null);
      setScenarioRiskProvenance("");
      setScenarioStatusLoading(false);
      return () => { active = false; };
    }
    setScenarioStatusLoading(true);
    api.scenarioReplayStatus(scenario, authorization)
      .then((status) => {
        if (active) applyScenarioStatus(status);
      })
      .catch((requestError) => {
        if (active) setScenarioStatusError(String(requestError));
      })
      .finally(() => {
        if (active) setScenarioStatusLoading(false);
      });
    return () => { active = false; };
  }, [applyScenarioStatus, authorization, dataContext, mode, scenario]);

  function changeMode(nextMode) {
    setMode(nextMode);
    setTrace(null);
    setLastTraceRequest(null);
    setEvaluation(null);
    setEvaluationError("");
    setError("");
    setReplayEvents([]);
    setCursor(0);
    setScenarioGeneration(null);
    setScenarioRiskProvenance("");
    setScenarioStatusError("");
    pendingReplayOperation.current = null;
    pendingResetOperation.current = null;
    if (nextMode === "MOCK") {
      setDataContext("ISOLATED_REPLAY");
      setSeedChoice("SCN06");
      setAccountToken(SCN06_ACCOUNT);
      setSeedTxnId(SCN06_SEED);
      setStartTs(String(SCN06_START));
      setStartOrder("1");
      setAsOfTs(String(SCN06_END));
      setAsOfOrder("5");
      setReplayTotal(MOCK_HOPS.length);
    } else {
      setDataContext("SCENARIO_REPLAY");
      setSeedChoice("SCENARIO");
      setAccountToken("");
      setSeedTxnId(SCENARIO_SEEDS[scenario]);
      setStartTs("");
      setStartOrder("");
      setAsOfTs("");
      setAsOfOrder("");
      setReplayTotal(0);
    }
  }

  function numericField(value, label, optional = false) {
    if (optional && value === "") return undefined;
    if (!/^\d+$/.test(value)) throw new Error(`${label} must be a non-negative integer.`);
    const number = Number(value);
    if (!Number.isSafeInteger(number)) throw new Error(`${label} is outside the safe integer range.`);
    return number;
  }

  async function runTrace(event) {
    event.preventDefault();
    setError("");
    setTrace(null);
    setLastTraceRequest(null);
    setEvaluation(null);
    setEvaluationError("");
    if (mode === "MOCK") {
      if (scenario !== "SCN-06") {
        setError("Only SCN-06 currently includes the approved settled seed and fund-trace fixture.");
        return;
      }
      if (seedTxnId.trim() !== SCN06_SEED) {
        setError("The SCN-06 mock trace requires its fixture seed transaction.");
        return;
      }
      setTrace(MOCK_TRACE);
      setLastTraceRequest({
        accountToken: SCN06_ACCOUNT,
        seed_txn_id: SCN06_SEED,
        start_ts: SCN06_START,
        start_order: 1,
        as_of_ts: SCN06_END,
        as_of_order: 5,
        data_context: "MOCK_FIXTURES",
        scenario_id: "SCN-06",
      });
      return;
    }
    if (!authorization) {
      setError("Enter a server-verified Bearer credential before requesting a live trace.");
      return;
    }
    setLoading(true);
    try {
      const params = {
        seed_txn_id: seedTxnId.trim(),
        start_ts: numericField(startTs, "Start timestamp"),
        start_order: numericField(startOrder, "Start order", true),
        as_of_ts: numericField(asOfTs, "As-of timestamp"),
        as_of_order: numericField(asOfOrder, "As-of order", true),
        data_context: dataContext,
      };
      if (dataContext === "SCENARIO_REPLAY") params.scenario_id = scenario;
      if (!accountToken.trim() || !params.seed_txn_id) {
        throw new Error("Account token and seed transaction are required.");
      }
      const result = await api.trace({ accountToken: accountToken.trim(), ...params }, authorization);
      setTrace(result.trace);
      setLastTraceRequest({ accountToken: accountToken.trim(), ...params });
    } catch (requestError) {
      setError(String(requestError));
    } finally {
      setLoading(false);
    }
  }

  async function evaluateIntervention() {
    if (!lastTraceRequest || !authorization) {
      setEvaluationError("A completed trace and server-verified analyst credential are required.");
      return;
    }
    if (!window.confirm("Evaluate this trace and persist the resulting intervention case? This does not itself enforce an action.")) return;
    setEvaluation(null);
    setEvaluationError("");
    setEvaluationLoading(true);
    try {
      const body = {
        seed_txn_id: lastTraceRequest.seed_txn_id,
        start_ts: lastTraceRequest.start_ts,
        start_order: lastTraceRequest.start_order,
        as_of_ts: lastTraceRequest.as_of_ts,
        as_of_order: lastTraceRequest.as_of_order,
        data_context: lastTraceRequest.data_context,
        operation_id: crypto.randomUUID(),
        legitimate_activity_indicators: [],
      };
      if (lastTraceRequest.scenario_id) body.scenario_id = lastTraceRequest.scenario_id;
      const result = await api.evaluateIntervention(lastTraceRequest.accountToken, body, authorization);
      setEvaluation(result);
    } catch (requestError) {
      setEvaluationError(String(requestError));
    } finally {
      setEvaluationLoading(false);
    }
  }

  function stepMock(count) {
    setCursor((current) => Math.min(MOCK_HOPS.length, current + count));
    setReplayEvents((current) => {
      const next = MOCK_HOPS.slice(0, Math.min(MOCK_HOPS.length, cursor + count));
      return next;
    });
  }

  async function advanceReplay(replayMode) {
    setError("");
    if (mode === "MOCK") {
      const count = replayMode === "step" ? 1 : Math.min(MAX_REPLAY_EVENTS, Number(replaySize) || 1);
      stepMock(count);
      return;
    }
    if (dataContext === "SCENARIO_REPLAY") {
      if (!authorization || role !== "ANALYST") {
        setError("Scenario replay requires a server-verified analyst credential.");
        return;
      }
      if (!Number.isSafeInteger(scenarioGeneration)) {
        setError("Scenario status is not loaded; refresh it before advancing replay.");
        return;
      }
      setReplayBusy(true);
      const maxEvents = replayMode === "step"
        ? 1
        : Math.max(1, Math.min(5, Number(replaySize) || 1));
      const signature = `${scenario}:${scenarioGeneration}:${cursor}:${replayMode}:${maxEvents}`;
      if (pendingReplayOperation.current?.signature !== signature) {
        pendingReplayOperation.current = { signature, id: crypto.randomUUID() };
      }
      try {
        const result = await api.scenarioReplayStart(scenario, {
          mode: replayMode,
          max_events: maxEvents,
          operation_id: pendingReplayOperation.current.id,
          expected_generation: scenarioGeneration,
          expected_step: cursor,
        }, authorization);
        pendingReplayOperation.current = null;
        const previous = replayEvents;
        const all = [...previous, ...(result.events_processed || [])];
        const events = all.filter((item, index) =>
          all.findIndex((other) => other.txn_id === item.txn_id) === index
        );
        applyScenarioStatus({ ...result, events_processed: events });
        setTrace(null);
        setLastTraceRequest(null);
        setEvaluation(null);
        setEvaluationError("");
      } catch (requestError) {
        setError(String(requestError));
        if (String(requestError).startsWith("Error: 409")) {
          pendingReplayOperation.current = null;
          try {
            const status = await api.scenarioReplayStatus(scenario, authorization);
            applyScenarioStatus(status);
          } catch (statusError) {
            setScenarioStatusError(String(statusError));
          }
        }
      } finally {
        setReplayBusy(false);
      }
      return;
    }
    if (dataContext !== "ISOLATED_REPLAY") {
      setError("Replay controls only operate on the server-configured isolated replay context.");
      return;
    }
    if (!authorization || role !== "ANALYST") {
      setError("Replay requires a server-verified analyst credential.");
      return;
    }
    setReplayBusy(true);
    try {
      const maxEvents = replayMode === "step" ? 1 : Math.max(1, Math.min(MAX_REPLAY_EVENTS, Number(replaySize) || 1));
      const result = await api.replayStart(
        { mode: replayMode, max_events: maxEvents, session_id: "track_c_live_trace" },
        authorization,
      );
      setCursor(result.current_step);
      setReplayTotal(result.total_events);
      setReplayEvents((current) => {
        const all = [...current, ...(result.events_processed || [])];
        return all.filter((item, index) => all.findIndex((other) => other.txn_id === item.txn_id) === index);
      });
    } catch (requestError) {
      setError(String(requestError));
    } finally {
      setReplayBusy(false);
    }
  }

  async function resetReplay() {
    const resetMessage = dataContext === "SCENARIO_REPLAY"
      ? "Start a new isolated generation for this scenario? Existing generation data is preserved, not deleted."
      : "Reset this replay cursor? Live reset reinitializes only the isolated synthetic replay directory.";
    if (!window.confirm(resetMessage)) return;
    setError("");
    if (mode === "MOCK") {
      setCursor(0);
      setReplayEvents([]);
      setTrace(null);
      setLastTraceRequest(null);
      setEvaluation(null);
      return;
    }
    if (dataContext === "SCENARIO_REPLAY") {
      if (!authorization || role !== "ANALYST" || !Number.isSafeInteger(scenarioGeneration)) {
        setError("Scenario reset requires a loaded scenario generation and server-verified analyst credential.");
        return;
      }
      setReplayBusy(true);
      const signature = `${scenario}:${scenarioGeneration}`;
      if (pendingResetOperation.current?.signature !== signature) {
        pendingResetOperation.current = { signature, id: crypto.randomUUID() };
      }
      try {
        const result = await api.scenarioReplayReset(scenario, {
          operation_id: pendingResetOperation.current.id,
          expected_generation: scenarioGeneration,
        }, authorization);
        if (result.reset !== true) throw new Error("Scenario generation reset was not confirmed by the server.");
        pendingResetOperation.current = null;
        applyScenarioStatus({ ...result, events_processed: [] });
        setTrace(null);
        setLastTraceRequest(null);
        setEvaluation(null);
        setEvaluationError("");
      } catch (requestError) {
        setError(String(requestError));
      } finally {
        setReplayBusy(false);
      }
      return;
    }
    if (dataContext !== "ISOLATED_REPLAY" || !authorization || role !== "ANALYST") {
      setError("Reset requires the isolated replay context and a server-verified analyst credential.");
      return;
    }
    setReplayBusy(true);
    try {
      const result = await api.replayReset({ session_id: "track_c_live_trace" }, authorization);
      if (result.reset !== true) throw new Error("Replay reset was not confirmed by the server.");
      setCursor(0);
      setReplayTotal(5);
      setReplayEvents([]);
      setTrace(null);
      setLastTraceRequest(null);
      setEvaluation(null);
    } catch (requestError) {
      setError(String(requestError));
    } finally {
      setReplayBusy(false);
    }
  }

  const canLiveReplay = mode === "MOCK" || (
    (dataContext === "ISOLATED_REPLAY" || dataContext === "SCENARIO_REPLAY")
    && Boolean(authorization)
    && role === "ANALYST"
    && (dataContext !== "SCENARIO_REPLAY" || Number.isSafeInteger(scenarioGeneration))
  );
  const hops = [...(trace?.hops || [])].sort((left, right) =>
    (left.event_order ?? left.hop ?? Number.MAX_SAFE_INTEGER)
    - (right.event_order ?? right.hop ?? Number.MAX_SAFE_INTEGER)
    || (left.ts ?? 0) - (right.ts ?? 0)
  );
  const conservation = trace?.conservation_check || {};

  function changeScenario(nextScenario) {
    setScenario(nextScenario);
    setTrace(null);
    setLastTraceRequest(null);
    setEvaluation(null);
    setEvaluationError("");
    setError("");
    setCursor(0);
    setReplayEvents([]);
    setScenarioGeneration(null);
    setScenarioRiskProvenance("");
    setSeedTxnId(mode === "MOCK" ? SCN06_SEED : SCENARIO_SEEDS[nextScenario]);
    setSeedChoice(mode === "MOCK" ? "SCN06" : "SCENARIO");
    if (mode === "LIVE_SYNTHETIC") {
      setAccountToken("");
      setStartTs("");
      setStartOrder("");
      setAsOfTs("");
      setAsOfOrder("");
    }
    pendingReplayOperation.current = null;
    pendingResetOperation.current = null;
  }

  function changeDataContext(nextContext) {
    setDataContext(nextContext);
    setTrace(null);
    setLastTraceRequest(null);
    setEvaluation(null);
    setEvaluationError("");
    setCursor(0);
    setReplayEvents([]);
    setScenarioGeneration(null);
    setScenarioRiskProvenance("");
    pendingReplayOperation.current = null;
    pendingResetOperation.current = null;
    if (nextContext === "SCENARIO_REPLAY") {
      setSeedChoice("SCENARIO");
      setSeedTxnId(SCENARIO_SEEDS[scenario]);
      setAccountToken("");
      setStartTs("");
      setStartOrder("");
      setAsOfTs("");
      setAsOfOrder("");
    } else {
      setSeedChoice("CUSTOM");
      setSeedTxnId("");
    }
  }

  return (
    <section className="trace-page">
      <div className="card">
        <div className="trace-heading">
          <div>
            <h2>Live Trace</h2>
            <p className="muted">Chronological synthetic fund attribution. Risk linkage is investigative evidence, not proof of fraud.</p>
          </div>
          <span className={`mode-badge ${mode === "MOCK" ? "mode-mock" : "mode-live"}`}>
            {mode === "MOCK" ? "MOCK" : "LIVE SYNTHETIC"}
          </span>
        </div>
        <div className="trace-controls">
          <label>Mode
            <select value={mode} onChange={(event) => changeMode(event.target.value)}>
              <option value="MOCK">MOCK</option>
              <option value="LIVE_SYNTHETIC">LIVE SYNTHETIC</option>
            </select>
          </label>
          {mode === "MOCK" ? (
            <label>Scenario
              <select value={scenario} onChange={(event) => changeScenario(event.target.value)}>
                <option value="SCN-06">SCN-06 · fund trace, hold, cycle, exit</option>
              </select>
            </label>
          ) : (
            <>
              <label>Data context
                <select value={dataContext} onChange={(event) => changeDataContext(event.target.value)}>
                  <option value="ISOLATED_REPLAY">Isolated replay</option>
                  <option value="PRIMARY_SYNTHETIC">Primary synthetic</option>
                  <option value="SCENARIO_REPLAY">Live synthetic scenarios</option>
                </select>
              </label>
              {dataContext === "SCENARIO_REPLAY" && (
                <label>Scenario
                  <select value={scenario} onChange={(event) => changeScenario(event.target.value)}>
                    <option value="SCN-04">SCN-04 · legitimate high activity</option>
                    <option value="SCN-05">SCN-05 · high-risk recommendation</option>
                    <option value="SCN-06">SCN-06 · hold, cycle, trace-boundary exit</option>
                  </select>
                </label>
              )}
            </>
          )}
        </div>
        {mode === "MOCK" && (
          <p className="muted trace-note">
            SCN-06 is the approved synthetic fixture. Other scenarios do not currently define a settled fund-trace seed.
          </p>
        )}
        {mode === "LIVE_SYNTHETIC" && dataContext === "SCENARIO_REPLAY" && (
          <div className="trace-note">
            {scenarioStatusLoading && <span className="muted">Loading {scenario} replay status…</span>}
            {scenarioStatusError && <span className="err" role="alert">{scenarioStatusError}</span>}
            {!scenarioStatusLoading && !scenarioStatusError && scenarioGeneration !== null && (
              <span className="muted">
                Generation {scenarioGeneration} · LIVE SYNTHETIC LEDGER · risk provenance:{" "}
                {scenarioRiskProvenance === "SCENARIO_FIXTURE"
                  ? "deterministic scenario fixture, not trained inference"
                  : scenarioRiskProvenance === "NO_RISK_SCORE_AVAILABLE"
                    ? "no risk score available"
                    : "unavailable"}
              </span>
            )}
          </div>
        )}
        <form className="trace-form" onSubmit={runTrace}>
          <label>Account token
            <input value={accountToken} onChange={(event) => setAccountToken(event.target.value)} required />
          </label>
          <label>Seed transaction selector
            <select
              value={seedChoice}
              onChange={(event) => {
                const choice = event.target.value;
                setSeedChoice(choice);
                setSeedTxnId(
                  choice === "SCN06"
                    ? SCN06_SEED
                    : choice === "SCENARIO"
                      ? SCENARIO_SEEDS[scenario]
                      : "",
                );
              }}
            >
              {mode === "MOCK" && <option value="SCN06">SCN-06 settled seed</option>}
              {mode === "LIVE_SYNTHETIC" && dataContext === "SCENARIO_REPLAY" && (
                <option value="SCENARIO">Selected scenario seed</option>
              )}
              <option value="CUSTOM">Custom transaction ID</option>
            </select>
          </label>
          {seedChoice === "CUSTOM" && (
            <label>Seed transaction ID
              <input value={seedTxnId} onChange={(event) => setSeedTxnId(event.target.value)} required />
            </label>
          )}
          <label>Start timestamp (Unix seconds)
            <input type="number" min="0" step="1" value={startTs} onChange={(event) => setStartTs(event.target.value)} required />
          </label>
          <label>Start order
            <input type="number" min="0" step="1" value={startOrder} onChange={(event) => setStartOrder(event.target.value)} />
          </label>
          <label>As-of timestamp (Unix seconds)
            <input type="number" min="0" step="1" value={asOfTs} onChange={(event) => setAsOfTs(event.target.value)} required />
          </label>
          <label>As-of order
            <input type="number" min="1" step="1" value={asOfOrder} onChange={(event) => setAsOfOrder(event.target.value)} />
          </label>
          <button className="act" type="submit" disabled={loading}>
            {loading ? "Tracing…" : "Run trace"}
          </button>
        </form>
        {mode === "LIVE_SYNTHETIC" && (
          <div className="muted trace-note">
            Live traces require a settled seed and server-configured data context. Held and pending transfers do not create destination credit.
            {dataContext === "SCENARIO_REPLAY" && " Scenario offsets are display-only; ordering uses actual server audit and ledger events."}
          </div>
        )}
        {error && <div className="err trace-message" role="alert">{error}</div>}
        {loading && <div className="muted trace-message">Loading trace evidence…</div>}
      </div>

      <div className="card">
        <div className="trace-heading">
          <div>
            <h3>Replay</h3>
            <span className="muted">Cursor {cursor} of {replayTotal || 0} · synthetic events only</span>
          </div>
          <progress value={cursor} max={Math.max(1, replayTotal)} />
        </div>
        <div className="toolbar trace-replay-controls">
          <button className="act" disabled={!canLiveReplay || replayBusy || cursor >= replayTotal} onClick={() => advanceReplay("step")}>Step</button>
          <button className="act" disabled={!canLiveReplay || replayBusy || cursor >= replayTotal} onClick={() => advanceReplay("run")}>Run bounded replay</button>
          <label>Run limit
            <select value={replaySize} onChange={(event) => setReplaySize(event.target.value)}>
              <option value="1">1 event</option>
              {dataContext === "SCENARIO_REPLAY" && mode === "LIVE_SYNTHETIC" ? (
                <>
                  <option value="3">3 events</option>
                  <option value="5">5 events (maximum)</option>
                </>
              ) : (
                <>
                  <option value="5">5 events</option>
                  <option value="10">10 events</option>
                  <option value="50">50 events (maximum)</option>
                </>
              )}
            </select>
          </label>
          <button className="act secondary-act" disabled={!canLiveReplay || replayBusy} onClick={resetReplay}>Reset…</button>
        </div>
        {mode === "LIVE_SYNTHETIC" && dataContext === "PRIMARY_SYNTHETIC" && (
          <div className="muted">Replay is unavailable in the primary banking context. Choose an isolated replay context.</div>
        )}
        {mode === "LIVE_SYNTHETIC" && dataContext === "SCENARIO_REPLAY" && (
          <div className="muted">Scenario replay advances one to five approved steps per request. A reset creates a new generation and preserves prior generation data.</div>
        )}
        {mode === "LIVE_SYNTHETIC" && !authorization && <div className="muted">Enter a Bearer credential to enable live replay.</div>}
        {mode === "LIVE_SYNTHETIC" && authorization && !role && (
          <div className={roleError ? "err" : "muted"}>{roleError || "Checking server-verified role…"}</div>
        )}
        {mode === "LIVE_SYNTHETIC" && role && role !== "ANALYST" && (
          <div className="muted">Replay requires analyst authorization; the verified role is {role}.</div>
        )}
        {mode === "MOCK" && (
          <label className="trace-range-label">Mock replay cursor
            <input
              type="range"
              min="0"
              max={MOCK_HOPS.length}
              value={cursor}
              onChange={(event) => {
                const next = Number(event.target.value);
                setCursor(next);
                setReplayEvents(MOCK_HOPS.slice(0, next));
              }}
            />
          </label>
        )}
        {replayEvents.length > 0 && (
          <div className="trace-replay-feed">
            {replayEvents.map((item, index) => (
              <div className="trace-replay-row" key={item.txn_id || item.event_id || index}>
                <span>{item.step || item.event_order || index + 1}</span>
                <strong>{item.status || item.event_type || "EVENT"}</strong>
                <span className="mono">{item.txn_id}</span>
                {item.amount_paise != null && <span>{formatPaise(item.amount_paise)}</span>}
                <span className="muted">{item.src_bank || item.from_bank} → {item.dst_bank || item.to_bank}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      {trace && (
        <>
          <div className="trace-summary">
            <SummaryValue label="Seed amount" value={trace.seed_amount_paise} bounds={trace.seed_amount_range_paise} />
            <SummaryValue label="Retained" value={trace.retained_total_paise} bounds={trace.retained_total_range_paise} />
            <SummaryValue label="Reserved" value={trace.reserved_total_paise} bounds={trace.reserved_total_range_paise} />
            <SummaryValue label="Exited" value={trace.exited_total_paise} bounds={trace.exited_total_range_paise} />
            <SummaryValue label="Unknown" value={trace.unknown_total_paise} bounds={trace.unknown_total_range_paise} />
            <SummaryValue label="Discrepancy" value={trace.discrepancy_paise} bounds={trace.discrepancy_range_paise} />
          </div>

          <div className="grid c2 trace-detail-grid">
            <div className="card">
              <h3>Trace metadata</h3>
              <div className="kv">
                <span className="k">Seed transaction</span><span className="v mono">{trace.seed_txn_id || "Unavailable"}</span>
                <span className="k">Seed account token</span><span className="v mono">{trace.seed_account_token || "Unavailable"}</span>
                <span className="k">Amount mode</span><span className="v">{trace.amount_mode || "Unavailable"}</span>
                <span className="k">History completeness</span><span className="v">{trace.history_completeness || "Unavailable"}</span>
                <span className="k">Attribution assumption</span><span className="v">{trace.attribution_method || "Unavailable"}</span>
                <span className="k">Accounted total</span><span className="v">{formatAmount(trace.accounted_total_paise, trace.accounted_total_range_paise)}</span>
                <span className="k">Held destination credit</span><span className="v">{formatAmount(conservation.held_destination_credit_paise, null)}</span>
                <span className="k">Double counted</span><span className="v">{typeof trace.double_counted === "boolean" ? String(trace.double_counted) : "Unavailable"}</span>
              </div>
            </div>
            <div className="card">
              <h3>Tokenized fund locations</h3>
              {(trace.estimated_fund_locations || []).length === 0 && <span className="muted">No locations supplied.</span>}
              <div className="location-list">
                {(trace.estimated_fund_locations || []).map((location, index) => (
                  <div className="location-row" key={`${location.account_token || "unknown"}-${location.location_type}-${index}`}>
                    <div><strong>{location.bank_id || "Unknown bank"}</strong> · {location.location_type}</div>
                    <div className="mono">{location.account_token || "Token unavailable"}</div>
                    <div>{formatAmount(location.amount_paise, location.amount_range_paise || (
                      location.amount_lower_bound_paise != null
                        ? { lower_bound_paise: location.amount_lower_bound_paise, upper_bound_paise: location.amount_upper_bound_paise }
                        : null
                    ))}</div>
                    {location.location_type === "RESERVED_AT_SENDER" && (
                      <div className="muted">
                        Reserved at sender {location.reservation_bank || location.bank_id}; destination {location.destination_token || "unavailable"} credited {formatAmount(location.destination_credited_paise, null)}.
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          </div>

          <div className="card">
            <div className="trace-heading">
              <h3>Chronological network</h3>
              <span className="muted">{hops.length} lifecycle events · ordered by event order</span>
            </div>
            <TraceGraph hops={hops} />
            <div className="legend">
              <span><i className="legend-settled" />settled</span>
              <span><i className="legend-held" />held at sender</span>
              <span><i className="legend-released" />released reservation</span>
              <span><i className="legend-exit" />explicit trace-boundary exit</span>
            </div>
          </div>

          <div className="card">
            <h3>Chronological lifecycle timeline</h3>
            <div className="trace-timeline">
              {hops.map((hop, index) => (
                <article className={`trace-event ${statusClass(hop.event_type)}`} key={hop.event_id || `${hop.txn_id}-${index}`}>
                  <div className="trace-event-top">
                    <span className="badge">{hop.event_type || "UNKNOWN"}</span>
                    <span className="muted">order {hop.event_order ?? hop.hop ?? "Unavailable"} · {formatTimestamp(hop.ts)}</span>
                  </div>
                  <div className="mono trace-txn">{hop.txn_id || "Transaction reference unavailable"}</div>
                  <div className="trace-route">
                    <span>{hop.from_bank || "Unknown"} · <code>{hop.from_token || "Token unavailable"}</code></span>
                    <span aria-hidden="true">→</span>
                    <span>{hop.to_bank || "Unknown"} · <code>{hop.to_token || "Token unavailable"}</code></span>
                  </div>
                  <div className="trace-event-values">
                    <span>Transaction: {formatTransactionAmount(hop)}</span>
                    <span>Attributed: {formatAmount(hop.attributed_flow_paise, hop.attributed_flow_range_paise)}</span>
                  </div>
                  {hop.event_type === "HELD" && (() => {
                    const reservation = findReservation(trace, hop);
                    const expiresTs = hop.hold_expires_ts ?? reservation?.hold_expires_ts;
                    return (
                      <div className="trace-hold-note">
                        Reserved at sender {hop.reservation_bank || hop.from_bank}; destination credited {formatAmount(hop.destination_credited_paise, null)}.
                        {" "}Hold TTL: {expiresTs == null ? "Unavailable" : `expires ${formatTimestamp(expiresTs)}`}.
                        {" "}Release status: {hop.release_status || holdStatus(hop, hops)}.
                      </div>
                    );
                  })()}
                  {hop.event_type === "RELEASED" && <div className="trace-release-note">Reservation released back to sender; no destination credit.</div>}
                  {hop.event_type === "EXPLICIT_EXIT" && <div className="trace-exit-note">Synthetic trace-boundary classification only.</div>}
                </article>
              ))}
            </div>
          </div>
          {trace.limitations?.length > 0 && (
            <div className="card">
              <h3>Limitations</h3>
              <ul className="trace-limitations">{trace.limitations.map((item, index) => <li key={`${item}-${index}`}>{item}</li>)}</ul>
            </div>
          )}
          <div className="card">
            <div className="trace-heading">
              <div>
                <h3>Intervention evaluation</h3>
                <span className="muted">Uses server-side trusted risk and the completed trace; it does not enforce an action.</span>
              </div>
              <button
                className="act"
                disabled={!authorization || role !== "ANALYST" || !lastTraceRequest || evaluationLoading}
                onClick={evaluateIntervention}
              >
                {evaluationLoading ? "Evaluating…" : "Evaluate policy"}
              </button>
            </div>
            {!authorization && <div className="muted">Enter a Bearer credential to request an evaluation.</div>}
            {authorization && role !== "ANALYST" && (
              <div className={roleError ? "err" : "muted"}>
                {roleError || (role ? `Verified role ${role} cannot create an intervention case.` : "Checking server-verified analyst role…")}
              </div>
            )}
            {evaluationError && <div className="err" role="alert">{evaluationError}</div>}
            {evaluation && (
              <>
                {["RESTRICT", "RECOMMEND_LIEN"].includes(evaluation.recommended_level)
                  && evaluation.requires_analyst_review && (
                    <div className="pending-auth-notice">
                      High-risk recommendation pending analyst authorization. No automatic restriction or lien action has occurred.
                    </div>
                  )}
                <div className="grid c3 intervention-metrics">
                  <div><span className="muted">Trusted combined risk</span><strong>{Number.isFinite(evaluation.combined_risk) ? evaluation.combined_risk.toFixed(3) : "Unavailable"}</strong></div>
                  <div><span className="muted">Local model risk</span><strong>{Number.isFinite(evaluation.local_model_risk) ? evaluation.local_model_risk.toFixed(3) : "Unavailable"}</strong></div>
                  <div><span className="muted">Propagated risk</span><strong>{Number.isFinite(evaluation.propagated_risk) ? evaluation.propagated_risk.toFixed(3) : "Unavailable"}</strong></div>
                  <div><span className="muted">Evidence quality</span><strong>{evaluation.evidence_completeness || "Unavailable"}</strong></div>
                  <div><span className="muted">Recommended level</span><strong>{evaluation.recommended_level || "Unavailable"}</strong></div>
                  <div><span className="muted">Actual enforced level</span><strong>{evaluation.enforced_level || "Unavailable"}</strong></div>
                  <div><span className="muted">Workflow state</span><strong>{evaluation.workflow_state || "Unavailable"}</strong></div>
                  <div><span className="muted">Case reference</span><strong className="mono">{evaluation.case?.case_id || "Unavailable"}</strong></div>
                  <div><span className="muted">Synthetic demo</span><strong>{typeof evaluation.synthetic_demo === "boolean" ? String(evaluation.synthetic_demo) : "Unavailable"}</strong></div>
                </div>
                <div className="intervention-reasons">
                  <strong>Approved reason codes</strong>
                  <div>{evaluation.reason_codes?.length
                    ? evaluation.reason_codes.map((code) => <span className="reason-chip" key={code}>{code}</span>)
                    : <span className="muted">Unavailable</span>}</div>
                  <span className="muted">Raw SHAP feature values are not exposed.</span>
                </div>
                <div className="intervention-provenance">
                  <strong>Model provenance</strong>
                  <span>{evaluation.model_provenance
                    ? [evaluation.model_provenance.model_name, evaluation.model_provenance.model_version, evaluation.model_provenance.evidence_source].filter(Boolean).join(" · ") || "Unavailable"
                    : "Unavailable"}</span>
                </div>
              </>
            )}
          </div>
        </>
      )}
    </section>
  );
}
