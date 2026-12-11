import React, { useEffect, useState } from "react";
import { api } from "../api.js";

const PAGE_SIZE = 50;

function formatTimestamp(value) {
  if (!Number.isSafeInteger(value) || value < 0 || value > 8640000000000) return "Unavailable";
  return new Date(value * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

function safeTargetId(item) {
  const targetId = typeof item.target_id === "string" ? item.target_id : "";
  const targetType = typeof item.target_type === "string" ? item.target_type.toLowerCase() : "";
  if (targetType.includes("account")) {
    return /^tok_[A-Za-z0-9._-]{1,120}$/.test(targetId) ? targetId : "Tokenized reference unavailable";
  }
  return /^(tok_|case_|replay_|SCN|REP_|TXN_)[A-Za-z0-9._-]{1,140}$/i.test(targetId)
    ? targetId
    : "Reference hidden";
}

export default function AuditLog({ authorization, dataContext, scenarioId }) {
  const [action, setAction] = useState("");
  const [offset, setOffset] = useState(0);
  const [result, setResult] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setOffset(0);
  }, [action, dataContext, scenarioId]);

  useEffect(() => {
    let active = true;
    setResult(null);
    setError("");
    const auditSupported = ["PRIMARY_SYNTHETIC", "ISOLATED_REPLAY", "SCENARIO_REPLAY"].includes(dataContext);
    if (!authorization || !auditSupported) return () => { active = false; };
    setLoading(true);
    api.audit({
      verify_chain: true,
      action: action.trim() || undefined,
      limit: PAGE_SIZE,
      offset,
      data_context: dataContext,
      scenario_id: dataContext === "SCENARIO_REPLAY" ? scenarioId : undefined,
    }, authorization)
      .then((payload) => {
        if (active) setResult(payload);
      })
      .catch((requestError) => {
        if (active) setError(String(requestError));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => { active = false; };
  }, [action, authorization, dataContext, offset, scenarioId]);

  const hasPrevious = offset > 0;
  const hasNext = Boolean(result && offset + result.limit < result.total);

  return (
    <section className="audit-page">
      <div className="card">
        <div className="trace-heading">
          <div>
            <h2>Audit</h2>
            <p className="muted">Privacy-safe view of authorized audit metadata. Chain status is tamper-evident and unanchored, not immutable.</p>
          </div>
          <span className="mode-badge mode-live">{dataContext.replaceAll("_", " ")}</span>
        </div>
        {!authorization && <div className="muted">Enter a server-verified Bearer credential to load audit records.</div>}
        {!["PRIMARY_SYNTHETIC", "ISOLATED_REPLAY", "SCENARIO_REPLAY"].includes(dataContext) && (
          <div className="audit-context-warning">
            Audit records are not loaded: this context does not expose a compatible audit log. This prevents displaying primary audit events beside trace data from another context.
          </div>
        )}
        {["PRIMARY_SYNTHETIC", "ISOLATED_REPLAY", "SCENARIO_REPLAY"].includes(dataContext) && authorization && (
          <>
            <div className="toolbar audit-filters">
              <label>Action filter
                <input
                  value={action}
                  maxLength={80}
                  onChange={(event) => setAction(event.target.value)}
                  placeholder="All actions"
                />
              </label>
              <span className="muted">
                {dataContext.replaceAll("_", " ")}
                {dataContext === "SCENARIO_REPLAY" && scenarioId ? ` · ${scenarioId}` : ""}
                {" · "}page size {PAGE_SIZE}
              </span>
            </div>
            {loading && <div className="muted">Loading audit chain…</div>}
            {error && <div className="err" role="alert">{error}</div>}
            {result && (
              <>
                <div className={`audit-chain ${result.chain_valid === true ? "chain-valid" : "chain-invalid"}`}>
                  <strong>
                    {result.chain_valid === true ? "Chain verified" : result.chain_valid === false ? "Chain verification failed" : "Chain status unavailable"}
                  </strong>
                  <span>{result.checked_count ?? 0} entries checked</span>
                  {result.first_invalid_seq != null && <span>First invalid sequence: {result.first_invalid_seq}</span>}
                  {result.chain_reason && <span>{result.chain_reason}</span>}
                  <span>Tamper-evident, unanchored SHA-256 chain; not immutable.</span>
                  {result.authenticated_as?.role && <span>Authenticated role: {result.authenticated_as.role}</span>}
                </div>
                <div className="audit-pagination">
                  <span className="muted">{result.total} entries · showing {result.items?.length || 0} from offset {result.offset}</span>
                  <div className="toolbar">
                    <button className="act secondary-act" disabled={!hasPrevious || loading} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</button>
                    <button className="act secondary-act" disabled={!hasNext || loading} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</button>
                  </div>
                </div>
                <div className="audit-list">
                  {(result.items || []).map((item) => (
                    <article className="audit-item" key={item.seq}>
                      <div className="audit-item-top">
                        <strong>{item.action || "Action unavailable"}</strong>
                        <span className="muted">{formatTimestamp(item.timestamp)}</span>
                      </div>
                      <div className="audit-item-meta">
                        <span>Sequence {item.seq}</span>
                        <span>{item.actor_type || "Actor"} · {item.actor_id || "Identity unavailable"}</span>
                        <span>{item.target_type || "Target"} · <code>{safeTargetId(item)}</code></span>
                      </div>
                    </article>
                  ))}
                  {!result.items?.length && <div className="muted">No audit entries for this filter.</div>}
                </div>
              </>
            )}
          </>
        )}
      </div>
    </section>
  );
}
