const BASE = "/api";

function authorizationHeaders(credential) {
  const value = typeof credential === "string" ? credential.trim() : "";
  if (!value) return {};
  return {
    Authorization: value.toLowerCase().startsWith("bearer ")
      ? value
      : `Bearer ${value}`,
  };
}

function queryString(params = {}) {
  const query = new URLSearchParams(
    Object.entries(params).filter(([, value]) => value !== null && value !== undefined && value !== "")
  );
  return query.toString();
}

async function request(path, { method = "GET", body, credential } = {}) {
  if (typeof credential === "string" && credential.trim()) {
    const hostname = typeof window !== "undefined" ? window.location.hostname : "";
    const localHostname = hostname === "localhost"
      || hostname === "127.0.0.1"
      || hostname === "[::1]"
      || hostname === "::1";
    const secureContext = typeof window !== "undefined" && window.location.protocol === "https:";
    if (!secureContext && !localHostname) {
      throw new Error("Credentialed requests require HTTPS outside loopback local development.");
    }
  }
  const headers = authorizationHeaders(credential);
  const options = { method, headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const r = await fetch(BASE + path, options);
  if (!r.ok) {
    const body = await r.text();
    throw new Error(`${r.status} ${body}`);
  }
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.text();
}

function get(path, credential) {
  return request(path, { credential });
}

function post(path, body, credential) {
  return request(path, { method: "POST", body, credential });
}

export const api = {
  health: () => get("/health"),
  overview: () => get("/overview"),
  alerts: (params = {}) => {
    return get(`/alerts?${queryString(params)}`);
  },
  rings: () => get("/rings"),
  ring: (c) => get(`/rings/${c}`),
  account: (id) => get(`/accounts/${id}`),
  network: (id, hops = 2) => get(`/accounts/${id}/network?hops=${hops}`),
  note: (id) => get(`/accounts/${id}/note`),
  authenticatedGet: (path, credential) => get(path, credential),
  authenticatedPost: (path, body, credential) => post(path, body, credential),
  trace: ({ accountToken, ...params }, credential) =>
    get(`/trace/${encodeURIComponent(accountToken)}?${queryString(params)}`, credential),
  hubSignals: (params = {}, credential) =>
    get(`/hub/signals?${queryString(params)}`, credential),
  audit: (params = {}, credential) =>
    get(`/audit?${queryString(params)}`, credential),
  interventions: (params = {}, credential) =>
    get(`/interventions?${queryString(params)}`, credential),
  interventionCase: (caseId, params = {}, credential) =>
    get(`/interventions/cases/${encodeURIComponent(caseId)}?${queryString(params)}`, credential),
  evaluateIntervention: (accountToken, body, credential) =>
    post(`/interventions/${encodeURIComponent(accountToken)}/evaluate`, body, credential),
  decideIntervention: (caseId, body, credential) =>
    post(`/interventions/${encodeURIComponent(caseId)}/decision`, body, credential),
  holdTransaction: (txnId, body, credential) =>
    post(`/transactions/${encodeURIComponent(txnId)}/hold`, body, credential),
  releaseTransaction: (txnId, body, credential) =>
    post(`/transactions/${encodeURIComponent(txnId)}/release`, body, credential),
  replayStart: (body, credential) => post("/replay/start", body, credential),
  replayReset: (body, credential) => post("/replay/reset", body, credential),
  scenarioReplayStatus: (scenarioId, credential) =>
    get(`/replay/scenarios/${encodeURIComponent(scenarioId)}`, credential),
  scenarioReplayStart: (scenarioId, body, credential) =>
    post(`/replay/scenarios/${encodeURIComponent(scenarioId)}/start`, body, credential),
  scenarioReplayReset: (scenarioId, body, credential) =>
    post(`/replay/scenarios/${encodeURIComponent(scenarioId)}/reset`, body, credential),
};
