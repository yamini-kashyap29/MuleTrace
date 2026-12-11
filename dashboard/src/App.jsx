import React, { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";
import Overview from "./components/Overview.jsx";
import AlertQueue from "./components/AlertQueue.jsx";
import Rings from "./components/Rings.jsx";
import LiveTrace from "./components/LiveTrace.jsx";
import AuditLog from "./components/AuditLog.jsx";

const TABS = [
  ["overview", "Overview"],
  ["alerts", "Alerts"],
  ["rings", "Rings"],
  ["trace", "Live Trace"],
  ["audit", "Audit"],
];

export default function App() {
  const [tab, setTab] = useState("overview");
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [credential, setCredential] = useState("");
  const [traceDataContext, setTraceDataContext] = useState("PRIMARY_SYNTHETIC");
  const [traceScenarioId, setTraceScenarioId] = useState("");

  const handleTraceContextChange = useCallback((context, scenarioId) => {
    setTraceDataContext(context);
    setTraceScenarioId(scenarioId || "");
  }, []);

  useEffect(() => {
    api.overview().then(setData).catch((e) => setErr(String(e)));
  }, []);

  return (
    <div className="app">
      <header>
        <h1>MuleNet</h1>
        <span className="sub">
          federated mule detection
          {data && ` · ${data.meta.banks.join(" · ")} · run ${data.meta.generated_at}`}
        </span>
        {["alerts", "trace", "audit"].includes(tab) && (
          <label className="credential-input">
            Analyst / auditor Bearer credential
            <input
              type="password"
              autoComplete="off"
              value={credential}
              onChange={(event) => setCredential(event.target.value)}
              placeholder="analyst_id:secret"
            />
          </label>
        )}
        <nav>
          {TABS.map(([id, label]) => (
            <button key={id} className={tab === id ? "on" : ""} onClick={() => setTab(id)}>
              {label}
            </button>
          ))}
        </nav>
      </header>

      <main>
        {tab === "overview" && err && (
          <div className="card err">
            {err}
            <div className="muted" style={{ marginTop: 8 }}>
              Start the API with <code>uvicorn api.main:app --port 8000</code> after
              running <code>scripts/run_pipeline.py</code>.
            </div>
          </div>
        )}
        {tab === "overview" && !data && !err && <div className="muted">loading…</div>}
        {tab === "overview" && data && <Overview data={data} />}
        {tab === "alerts" && data && (
          <AlertQueue
            banks={data.banks}
            authorization={credential}
            dataContext={traceDataContext}
            scenarioId={traceScenarioId}
          />
        )}
        {tab === "alerts" && !data && (
          <div className="card err">{err || "Overview artifacts are unavailable; Alerts requires them."}</div>
        )}
        {tab === "rings" && data && <Rings />}
        {tab === "rings" && !data && (
          <div className="card err">{err || "Overview artifacts are unavailable; Rings requires them."}</div>
        )}
        {tab === "trace" && (
          <LiveTrace
            authorization={credential}
            onDataContextChange={handleTraceContextChange}
          />
        )}
        {tab === "audit" && (
          <AuditLog
            authorization={credential}
            dataContext={traceDataContext}
            scenarioId={traceScenarioId}
          />
        )}
      </main>
    </div>
  );
}
