// What the gateway costs: the same search_notes call sent straight to the notes server and
// through the gateway, at 10, 50 and 100 calls a second. Runs inside the stack's Docker network:
//
//   docker run --rm --network mcp-gateway_default -v "$PWD/loadtest:/scripts:ro" \
//     -e GATEWAY_KEY=gw_... grafana/k6:2.4.0 run /scripts/gateway.js
//
// The key's agent needs limits above the test's rate (see README), or the limiter, not the
// gateway, decides the result.
import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { Counter, Trend } from "k6/metrics";

const GATEWAY = __ENV.GATEWAY_URL || "http://gateway:8000/mcp";
const DIRECT = __ENV.DIRECT_URL || "http://notes:8001/mcp";
const KEY = __ENV.GATEWAY_KEY;
const RATES = (__ENV.RATES || "10,50,100").split(",").map(Number);
const STEP_SECONDS = Number(__ENV.STEP_SECONDS || 60);
const PAUSE_SECONDS = 5;
const VERSION = "2026-07-28";

if (!KEY) throw new Error("set GATEWAY_KEY");

// One latency series and one failure count per path and rate, e.g. gateway_50.
const latency = {};
const failed = {};
const scenarios = {};
let start = 0;
for (const rate of RATES) {
  for (const path of ["direct", "gateway"]) {
    const name = `${path}_${rate}`;
    latency[name] = new Trend(`latency_${name}`, true);
    failed[name] = new Counter(`failed_${name}`);
    scenarios[name] = {
      executor: "constant-arrival-rate",
      exec: path,
      rate,
      timeUnit: "1s",
      duration: `${STEP_SECONDS}s`,
      startTime: `${start}s`,
      preAllocatedVUs: Math.max(5, rate / 5),
      maxVUs: rate * 2,
    };
    start += STEP_SECONDS + PAUSE_SECONDS;
  }
}
export const options = { scenarios, summaryTrendStats: ["p(50)", "p(95)", "p(99)", "max", "count"] };

function call(url, tool, headers, name) {
  const body = JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: {
      name: tool, arguments: { query: "load test" },
      _meta: {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": { name: "k6", version: "1" },
        "io.modelcontextprotocol/clientCapabilities": {},
      },
    },
  });
  const res = http.post(url, body, {
    headers: Object.assign({
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "Mcp-Protocol-Version": VERSION,
      "Mcp-Method": "tools/call",
      "Mcp-Name": tool,
    }, headers),
  });
  const ok = check(res, {
    "status 200": (r) => r.status === 200,
    "tool answered": (r) => r.body.includes('"isError":false'),
  });
  if (ok) latency[name].add(res.timings.duration);
  else failed[name].add(1);
}

export function direct() {
  call(DIRECT, "search_notes", {}, `direct_${currentRate()}`);
}

export function gateway() {
  call(GATEWAY, "notes__search_notes", { Authorization: `Bearer ${KEY}` }, `gateway_${currentRate()}`);
}

function currentRate() {
  return exec.scenario.name.split("_")[1];
}

export function handleSummary(data) {
  const ms = (v) => (v === undefined ? "-" : v.toFixed(1));
  const lines = ["", "calls/s | path    | p50 ms | p95 ms | p99 ms | max ms | calls | failed"];
  for (const rate of RATES) {
    for (const path of ["direct", "gateway"]) {
      const name = `${path}_${rate}`;
      const m = data.metrics[`latency_${name}`];
      const v = m ? m.values : {};
      const f = data.metrics[`failed_${name}`];
      lines.push(`${String(rate).padStart(7)} | ${path.padEnd(7)} | ${ms(v["p(50)"]).padStart(6)} | ${ms(v["p(95)"]).padStart(6)} | `
        + `${ms(v["p(99)"]).padStart(6)} | ${ms(v.max).padStart(6)} | ${String(v.count || 0).padStart(5)} | ${f ? f.values.count : 0}`);
    }
  }
  return { stdout: lines.join("\n") + "\n" };
}
