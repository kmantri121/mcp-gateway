// Does the limiter let through exactly what it should under a flood? The key's agent has a
// limit of 60 calls a minute on notes search_notes; this sends 10 calls a second (10 times the
// limit) for 60 seconds. A full bucket holds 60 and refills at 1 a second, so about 60 + 60 = 120
// should pass and the rest be refused. Start with a full bucket: wait a minute between runs.
//
//   docker run --rm --network mcp-gateway_default -v "$PWD/loadtest:/scripts:ro" \
//     -e GATEWAY_KEY=gw_... grafana/k6:2.4.0 run /scripts/limit.js
import http from "k6/http";
import { Counter } from "k6/metrics";

const GATEWAY = __ENV.GATEWAY_URL || "http://gateway:8000/mcp";
const KEY = __ENV.GATEWAY_KEY;
const LIMIT_PER_MINUTE = Number(__ENV.LIMIT_PER_MINUTE || 60);
const RATE = Number(__ENV.RATE || 10);
const SECONDS = Number(__ENV.SECONDS || 60);
const VERSION = "2026-07-28";
const TOOL = "notes__search_notes";

if (!KEY) throw new Error("set GATEWAY_KEY");

const allowed = new Counter("allowed");
const limited = new Counter("rate_limited");
const other = new Counter("other");
let seen = 0; // unexpected answers printed so far, per VU

export const options = {
  scenarios: {
    flood: { executor: "constant-arrival-rate", rate: RATE, timeUnit: "1s", duration: `${SECONDS}s`,
             preAllocatedVUs: 5, maxVUs: RATE * 2 },
  },
};

export default function () {
  const body = JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: {
      name: TOOL, arguments: { query: "limit test" },
      _meta: {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": { name: "k6", version: "1" },
        "io.modelcontextprotocol/clientCapabilities": {},
      },
    },
  });
  const res = http.post(GATEWAY, body, {
    headers: {
      Authorization: `Bearer ${KEY}`,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "Mcp-Protocol-Version": VERSION,
      "Mcp-Method": "tools/call",
      "Mcp-Name": TOOL,
    },
  });
  if (res.status === 200 && res.body.includes('"isError":false')) allowed.add(1);
  else if (res.status === 200 && res.body.includes("Rate limited")) limited.add(1);
  else {
    other.add(1);
    // The first few, so a surprise is visible (k6 prints them with the run).
    if (seen++ < 3) console.warn(`other: status ${res.status} ${res.error || ""} ${String(res.body).slice(0, 150)}`);
  }
}

export function handleSummary(data) {
  const count = (name) => (data.metrics[name] ? data.metrics[name].values.count : 0);
  // The bucket starts full, then refills for as long as the flood lasts.
  const expected = LIMIT_PER_MINUTE + Math.round((LIMIT_PER_MINUTE / 60) * SECONDS);
  const lines = [
    "",
    `sent:          ${count("allowed") + count("rate_limited") + count("other")}`,
    `allowed:       ${count("allowed")} (expected about ${expected})`,
    `rate limited:  ${count("rate_limited")}`,
    `other errors:  ${count("other")}`,
  ];
  return { stdout: lines.join("\n") + "\n" };
}
