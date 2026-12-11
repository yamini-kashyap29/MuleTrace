import React, { useEffect, useState } from "react";
import { api } from "../api.js";
import NetworkGraph from "./NetworkGraph.jsx";

function band(r) {
  if (r >= 0.99) return "CRITICAL";
  if (r >= 0.97) return "HIGH";
  if (r >= 0.93) return "MEDIUM";
  return "LOW";
}

const money = (n) => "₹" + Math.round(n).toLocaleString("en-IN");
const when = (ts) => new Date(ts * 1000).toISOString().slice(0, 16).replace("T", " ");

function formatPaise(value) {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) return "Unavailable";
  const amount = BigInt(value);
  return `₹${(amount / 100n).toLocaleString("en-IN")}.${(amount % 100n).toString().padStart(2, "0")}`;
}

function reasonMessage(action, reasonCode, selected) {
  const label = action === "APPROVE" ? "Approve this synthetic recommendation" : `${action} this case`;
  let warning = "\nNo enforcement is claimed unless the server confirms the resulting state.";
  if (selected?.recommended_level === "RECOMMEND_LIEN") {
    warning = "\nThis remains a synthetic recommendation; no real lien action exists.";
  } else if (action === "APPROVE" && selected?.recommended_level === "RESTRICT") {
    warning = "\nThis authorizes the server workflow and may invoke a configured account-restriction adapter. Enforcement is shown only after server acknowledgement.";
  }
  return `${label} with reason ${reasonCode}?${warning}`;
}

function reasonsForCase(selected) {
  return selected?.reason_codes || [];
}

function InterventionCases({ authorization, dataContext, scenarioId }) {
  const [cases, setCases] = useState([]);
  const [selectedId, setSelectedId] = useState("");
  const [role, setRole] = useState("");
  const [signals, setSignals] = useState([]);
  const [action, setAction] = useState("APPROVE");
  const [reasonCode, setReasonCode] = useState("INSUFFICIENT_EVIDENCE");
  const [transactionId, setTransactionId] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const selected = cases.find((item) => item.case_id === selectedId) || null;
  const permittedStates = {
    APPROVE: ["PENDING_ANALYST_AUTH", "ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED"],
    RELEASE: ["OPEN", "PENDING_ANALYST_AUTH", "APPROVED", "ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED", "ENFORCED"],
    OVERRIDE: ["OPEN", "PENDING_ANALYST_AUTH", "APPROVED", "ENFORCEMENT_PENDING", "ENFORCEMENT_FAILED", "ENFORCED"],
  };
  const legitimateReasons = ["INSUFFICIENT_EVIDENCE", "VERIFIED_LEGITIMATE_ACTIVITY", "BUSINESS_PEAK"];
  const decisionReasons = action === "RELEASE" || action === "OVERRIDE"
    ? legitimateReasons
    : Array.from(new Set([...legitimateReasons, ...reasonsForCase(selected)]));
  const actionStateAllowed = selected && (
    action === "RELEASE" && selected.enforced_level === "TEMPORARY_HOLD"
      ? selected.workflow_state === "ENFORCED" && Boolean(transactionId.trim())
      : selected.enforced_level !== "TEMPORARY_HOLD"
        && permittedStates[action]?.includes(selected.workflow_state)
  );
  const reasonAllowed = decisionReasons.includes(reasonCode);

  async function loadCases() {
    const result = await api.interventions({
      data_context: dataContext,
      scenario_id: scenarioId || undefined,
      limit: 100,
    }, authorization);
    setCases(result.items || []);
    if (selectedId && !(result.items || []).some((item) => item.case_id === selectedId)) {
      setSelectedId("");
    } else if (!selectedId && result.items?.length) {
      setSelectedId(result.items[0].case_id);
    }
    return result.items || [];
  }

  useEffect(() => {
    let active = true;
    setCases([]);
    setSelectedId("");
    setSignals([]);
    setRole("");
    setError("");
    setMessage("");
    if (!authorization) return () => { active = false; };

    setLoading(true);
    Promise.all([
      api.interventions({
        data_context: dataContext,
        scenario_id: scenarioId || undefined,
        limit: 100,
      }, authorization),
      api.audit({ verify_chain: false, limit: 1 }, authorization),
    ])
      .then(([caseResult, authResult]) => {
        if (!active) return;
        const items = caseResult.items || [];
        setCases(items);
        setSelectedId(items[0]?.case_id || "");
        setRole(authResult.authenticated_as?.role || "");
      })
      .catch((requestError) => {
        if (active) setError(String(requestError));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => { active = false; };
  }, [authorization, dataContext, scenarioId]);

  useEffect(() => {
    setTransactionId(selected?.enforcement_txn_id || "");
  }, [selectedId, selected?.enforcement_txn_id]);

  useEffect(() => {
    if (!decisionReasons.includes(reasonCode)) setReasonCode(decisionReasons[0]);
  }, [action, selected?.case_id]);

  useEffect(() => {
    let active = true;
    setSignals([]);
    if (!authorization || !selected?.account_token) return () => { active = false; };
    api.hubSignals({
      account_token: selected.account_token,
      data_context: selected.data_context || dataContext,
      scenario_id: scenarioId || undefined,
      limit: 100,
    }, authorization)
      .then((result) => {
        if (active) setSignals(result.items || []);
      })
      .catch((requestError) => {
        if (active) setError(String(requestError));
      });
    return () => { active = false; };
  }, [authorization, dataContext, scenarioId, selected?.account_token, selected?.data_context]);

  async function submitDecision(event) {
    event.preventDefault();
    if (!selected || role !== "ANALYST" || !authorization) return;
    if (!window.confirm(reasonMessage(action, reasonCode, selected))) return;
    setError("");
    setMessage("");
    setLoading(true);
    try {
      const operationId = crypto.randomUUID();
      let response;
      if (action === "RELEASE" && selected.enforced_level === "TEMPORARY_HOLD") {
        if (!transactionId.trim()) throw new Error("Enter the case-bound held transaction ID to release its sender reservation.");
        response = await api.releaseTransaction(transactionId.trim(), {
          case_id: selected.case_id,
          expected_version: selected.version,
          data_context: selected.data_context || dataContext,
          scenario_id: scenarioId || undefined,
          operation_id: operationId,
          reason_code: reasonCode,
          synthetic_confirmation: true,
        }, authorization);
      } else {
        response = await api.decideIntervention(selected.case_id, {
          decision: action,
          expected_version: selected.version,
          operation_id: operationId,
          reason_code: reasonCode,
          data_context: selected.data_context || dataContext,
          scenario_id: scenarioId || undefined,
        }, authorization);
      }
      const refreshed = await api.interventions({
        data_context: selected.data_context || dataContext,
        scenario_id: scenarioId || undefined,
        limit: 100,
      }, authorization);
      const updatedCases = refreshed.items || [];
      setCases(updatedCases);
      const updated = updatedCases.find((item) => item.case_id === selected.case_id);
      if (updated) setSelectedId(updated.case_id);
      const serverCase = response.case || response;
      setMessage(updated
        ? `Server-confirmed case state: ${updated.workflow_state} · enforced level: ${updated.enforced_level}`
        : `Decision response received; refreshed case was not present. Server state: ${serverCase.workflow_state || "unavailable"}.`);
    } catch (requestError) {
      setError(String(requestError));
      try {
        await loadCases();
      } catch {
        // Keep the original action error visible; a failed refresh cannot confirm a state change.
      }
    } finally {
      setLoading(false);
    }
  }

  const signal = signals[0];
  const reasons = Array.from(new Set([
    ...(selected?.reason_codes || []),
    ...(signal?.approved_reason_codes || []),
  ]));
  const provenance = selected?.score_provenance || signal?.model_provenance;
  const isPendingAuthorization = selected && ["RESTRICT", "RECOMMEND_LIEN"].includes(selected.recommended_level)
    && selected.workflow_state === "PENDING_ANALYST_AUTH";
  const canDecide = Boolean(authorization && selected && role === "ANALYST" && !loading);

  return (
    <div className="card intervention-panel">
      <div className="trace-heading">
        <div>
          <h3>Intervention cases</h3>
          <span className="muted">Server-backed cases · {dataContext.replaceAll("_", " ")}</span>
        </div>
        <span className="muted">{cases.length} loaded</span>
      </div>
      {!authorization && <div className="muted">Enter a Bearer credential to load protected intervention cases.</div>}
      {authorization && loading && <div className="muted">Loading case records…</div>}
      {error && <div className="err" role="alert">{error}</div>}
      {authorization && !loading && !error && cases.length === 0 && <div className="muted">No cases are available in this data context.</div>}
      {cases.length > 0 && (
        <div className="intervention-layout">
          <label>Case
            <select value={selectedId} onChange={(event) => {
              setSelectedId(event.target.value);
              setMessage("");
            }}>
              {cases.map((item) => (
                <option key={item.case_id} value={item.case_id}>
                  {item.case_id} · {item.recommended_level} · {item.workflow_state}
                </option>
              ))}
            </select>
          </label>
          {selected && (
            <>
              {isPendingAuthorization && (
                <div className="pending-auth-notice">
                  High-severity recommendation is pending analyst authorization. No enforcement is confirmed.
                </div>
              )}
              <div className="grid c3 intervention-metrics">
                <div><span className="muted">Trusted combined risk</span><strong>{Number.isFinite(selected.combined_risk) ? selected.combined_risk.toFixed(3) : "Unavailable"}</strong></div>
                <div><span className="muted">Local model risk</span><strong>{Number.isFinite(selected.local_model_risk) ? selected.local_model_risk.toFixed(3) : "Unavailable"}</strong></div>
                <div><span className="muted">Propagated risk</span><strong>{Number.isFinite(selected.propagated_risk) ? selected.propagated_risk.toFixed(3) : "Unavailable"}</strong></div>
                <div><span className="muted">Hub signal score · provenance unverified</span><strong>{Number.isFinite(signal?.score) ? signal.score.toFixed(3) : "Unavailable"}</strong></div>
                <div><span className="muted">Evidence quality</span><strong>{selected.evidence_completeness || signal?.evidence_completeness || "Unavailable"}</strong></div>
                <div><span className="muted">Trace completeness</span><strong>{selected.history_completeness || "Unavailable"}</strong></div>
              </div>
              <div className="grid c2 intervention-meta">
                <div><span className="muted">Recommended level</span><strong>{selected.recommended_level || "Unavailable"}</strong></div>
                <div><span className="muted">Actual enforced level</span><strong>{selected.enforced_level || "Unavailable"}</strong></div>
                <div><span className="muted">Workflow state</span><strong>{selected.workflow_state || "Unavailable"}</strong></div>
                <div><span className="muted">Attributed amount</span><strong>{selected.amount_paise != null
                  ? formatPaise(selected.amount_paise)
                  : selected.amount_lower_bound_paise != null && selected.amount_upper_bound_paise != null
                    ? `${formatPaise(selected.amount_lower_bound_paise)}–${formatPaise(selected.amount_upper_bound_paise)} (range)`
                    : "Unavailable"}</strong></div>
              </div>
              <div className="intervention-reasons">
                <strong>Approved reason codes</strong>
                <div>{reasons.length ? reasons.map((code) => <span className="reason-chip" key={code}>{code}</span>) : <span className="muted">Unavailable</span>}</div>
                <span className="muted">Raw SHAP feature values are not exposed.</span>
              </div>
              <div className="intervention-provenance">
                <strong>Model provenance</strong>
                {provenance ? (
                  <span>{[provenance.model_name, provenance.model_version, provenance.evidence_source].filter(Boolean).join(" · ") || "Unavailable"}</span>
                ) : <span className="muted">Unavailable</span>}
              </div>
              <form className="intervention-actions" onSubmit={submitDecision}>
                <label>Decision
                  <select value={action} onChange={(event) => setAction(event.target.value)}>
                    <option value="APPROVE">Approve simulation</option>
                    <option value="RELEASE">Release</option>
                    <option value="OVERRIDE">Override</option>
                  </select>
                </label>
                <label>Structured reason
                  <select value={reasonCode} onChange={(event) => setReasonCode(event.target.value)}>
                    {decisionReasons.map((code) => <option key={code} value={code}>{code}</option>)}
                  </select>
                </label>
                {action === "RELEASE" && selected.enforced_level === "TEMPORARY_HOLD" && (
                  <label>Case-bound transaction ID
                    <input value={transactionId} onChange={(event) => setTransactionId(event.target.value)} />
                  </label>
                )}
                <button className="act" type="submit" disabled={!canDecide || !actionStateAllowed || !reasonAllowed}>
                  {loading ? "Submitting…" : action === "APPROVE" ? "Approve simulation" : action}
                </button>
                {!actionStateAllowed && selected.enforced_level !== "TEMPORARY_HOLD" && (
                  <span className="muted">This decision is unavailable in the current workflow state.</span>
                )}
                {selected.enforced_level === "TEMPORARY_HOLD" && action !== "RELEASE" && (
                  <span className="muted">Release the case-bound sender reservation through the Release action before any case override.</span>
                )}
                {action === "RELEASE" && selected.enforced_level === "TEMPORARY_HOLD" && !transactionId.trim() && (
                  <span className="muted">A case-bound transaction ID is required to release its reservation.</span>
                )}
                {authorization && role && role !== "ANALYST" && (
                  <span className="muted">Verified role {role} is read-only for case decisions.</span>
                )}
                {!role && authorization && <span className="muted">Actions remain disabled until the server verifies an analyst role.</span>}
              </form>
              {message && <div className="server-confirmation">{message}</div>}
            </>
          )}
        </div>
      )}
    </div>
  );
}

export default function AlertQueue({ banks, authorization, dataContext, scenarioId }) {
  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [bank, setBank] = useState("");
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);
  const [net, setNet] = useState(null);
  const [tab, setTab] = useState("note");

  useEffect(() => {
    api.alerts({ bank, limit: 150 }).then((d) => {
      setRows(d.items);
      setTotal(d.total);
      if (d.items.length) setSel(d.items[0].account_id);
    });
  }, [bank]);

  useEffect(() => {
    if (!sel) return;
    setDetail(null);
    setNet(null);
    api.account(sel).then(setDetail);
    api.network(sel, 2).then(setNet);
  }, [sel]);

  return (
    <>
    <div className="split">
      <div className="card" style={{ padding: 0, overflow: "hidden" }}>
        <div style={{ padding: "12px 14px", borderBottom: "1px solid var(--line)" }}>
          <div className="toolbar" style={{ marginBottom: 0 }}>
            <select value={bank} onChange={(e) => setBank(e.target.value)}>
              <option value="">all banks</option>
              {banks.map((b) => <option key={b} value={b}>{b}</option>)}
            </select>
            <span className="muted">{total} in queue</span>
          </div>
        </div>
        <div style={{ maxHeight: "calc(100vh - 190px)", overflow: "auto" }}>
          <table>
            <thead>
              <tr>
                <th>#</th><th>account</th><th>bank</th><th className="num">risk</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  key={r.account_id}
                  className={r.account_id === sel ? "sel" : ""}
                  onClick={() => setSel(r.account_id)}
                >
                  <td className="muted">{r.rank}</td>
                  <td className="mono" style={{ fontSize: 12 }}>{r.account_id}</td>
                  <td className="muted">{r.bank}</td>
                  <td className="num">
                    <span className={`badge b-${band(r.risk)}`}>{r.risk.toFixed(3)}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <div>
        {!detail && <div className="card muted">Select an account.</div>}
        {detail && (
          <>
            <div className="card" style={{ marginBottom: 14 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
                <div>
                  <div className="mono" style={{ fontSize: 16 }}>{detail.account_id}</div>
                  <div className="muted" style={{ fontSize: 12 }}>
                    {detail.score.bank} · cluster{" "}
                    {detail.score.cluster == null ? "—" : detail.score.cluster}
                  </div>
                </div>
                <span className={`badge b-${band(detail.score.risk)}`} style={{ fontSize: 13, padding: "3px 10px" }}>
                  {band(detail.score.risk)} {detail.score.risk.toFixed(3)}
                </span>
                <div style={{ marginLeft: "auto" }} className="toolbar">
                  {["note", "network", "transactions", "features"].map((t) => (
                    <button
                      key={t}
                      className="act"
                      style={{
                        background: tab === t ? "var(--accent)" : "var(--panel-2)",
                        color: tab === t ? "#06121c" : "var(--muted)",
                      }}
                      onClick={() => setTab(t)}
                    >
                      {t}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {tab === "note" && (
              <div className="card">
                {detail.case ? (
                  <pre className="note">{detail.case.note}</pre>
                ) : (
                  <div className="muted">
                    No case note pre-rendered for this account. run_pipeline.py renders
                    the top N by default; raise --n-cases to cover more of the queue.
                  </div>
                )}
              </div>
            )}

            {tab === "network" && (
              <div className="card">
                <h3>Money flow, 2 hops</h3>
                {net ? <NetworkGraph data={net} onPick={setSel} /> : <div className="muted">loading…</div>}
              </div>
            )}

            {tab === "transactions" && (
              <div className="card">
                <h3>Last 50 transactions</h3>
                <div style={{ maxHeight: 460, overflow: "auto" }}>
                  <table>
                    <thead>
                      <tr>
                        <th>when</th><th>dir</th><th>counterparty</th>
                        <th>channel</th><th className="num">amount</th>
                      </tr>
                    </thead>
                    <tbody>
                      {detail.recent_transactions.map((t) => (
                        <tr key={t.txn_id} style={{ cursor: "default" }}>
                          <td className="muted mono" style={{ fontSize: 11.5 }}>{when(t.ts)}</td>
                          <td style={{ color: t.direction === "in" ? "var(--ok)" : "var(--high)" }}>
                            {t.direction}
                          </td>
                          <td className="mono" style={{ fontSize: 11.5 }}>
                            {t.direction === "in" ? t.src_account : t.dst_account}
                          </td>
                          <td className="muted">{t.channel}</td>
                          <td className="num">{money(t.amount_inr)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {tab === "features" && (
              <div className="card">
                <h3>Feature vector</h3>
                <div className="grid c3">
                  {Object.entries(detail.features)
                    .filter(([, v]) => typeof v === "number")
                    .map(([k, v]) => (
                      <div className="kv" key={k}>
                        <span className="k">{k}</span>
                        <span className="v">
                          {Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : v.toFixed(3)}
                        </span>
                      </div>
                    ))}
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </div>
    <InterventionCases authorization={authorization} dataContext={dataContext} scenarioId={scenarioId} />
    </>
  );
}
