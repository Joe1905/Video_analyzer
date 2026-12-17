const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs/promises");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const bridgePath = path.join(__dirname, "../sellersprite_mcp_chat/server.js");
const expired = "MCP 会话不存在或已过期";

async function listen(server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return server.address().port;
}

async function close(server) {
  await new Promise((resolve) => {
    server.close(resolve);
    server.closeAllConnections();
  });
}

async function startBridge(t, { provider = "sellersprite", v2 = true } = {}) {
  const requests = [];
  const toolName = v2 ? "category.search" : "category_search";
  let onCall = ({ succeed }) => succeed();
  let onInitialize = ({ succeed }) => succeed();
  let handshakes = 0;
  const upstream = http.createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    const rpc = JSON.parse(body);
    const session = req.headers["mcp-session-id"];
    const query = rpc.params?.arguments?.query;
    requests.push({ method: rpc.method, session, query, protocol: req.headers["mcp-protocol-version"], name: rpc.params?.name });

    const send = (status, payload, sessionHeader) => {
      if (sessionHeader) res.setHeader("mcp-session-id", sessionHeader);
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(payload));
    };
    const result = (value, sessionHeader) => send(200, { jsonrpc: "2.0", id: rpc.id, result: value }, sessionHeader);
    if (rpc.method === "initialize") {
      const number = ++handshakes;
      onInitialize({
        number,
        succeed: () => result({ protocolVersion: rpc.params.protocolVersion }, `session-${number}`),
        reject: (message) => send(500, { jsonrpc: "2.0", id: rpc.id, error: { message } }),
      });
    } else if (rpc.method === "notifications/initialized") {
      res.writeHead(202).end();
    } else if (rpc.method === "tools/list") {
      result({ tools: [{ name: toolName, inputSchema: { type: "object" } }] });
    } else {
      onCall({
        session,
        query,
        succeed: (sessionHeader) => result({ content: [{ type: "text", text: query }] }, sessionHeader),
        reject: (status, message = expired, code, sessionHeader) => send(status, {
          jsonrpc: "2.0", id: rpc.id, error: { code, message },
        }, sessionHeader),
        textError: (status, message) => res.writeHead(status, { "content-type": "text/plain" }).end(message),
        disconnect: () => res.destroy(),
      });
    }
  });
  const upstreamPort = await listen(upstream);
  t.after(() => close(upstream));

  const reservation = http.createServer();
  const port = await listen(reservation);
  await close(reservation);
  const dataDir = await fs.mkdtemp(path.join(os.tmpdir(), "mcp-bridge-reconnect-"));
  const bridge = spawn(process.execPath, [bridgePath], {
    env: {
      ...process.env,
      HOST: "127.0.0.1",
      PORT: String(port),
      DATA_DIR: dataDir,
      MCP_TOOL_CACHE_DIR: path.join(dataDir, "cache"),
      MCP_CACHE_TTL_SECONDS: "3600",
      MCP_CHAT_TYPE: provider,
      MCP_CHAT_LABEL: provider === "fastmoss" ? "FastMoss" : "SellerSprite",
      MCP_REMOTE_URL: `http://127.0.0.1:${upstreamPort}${v2 ? "/v2/mcp" : "/mcp"}`,
      SELLERSPRITE_SECRET_KEY: "mock-key",
      FASTMOSS_MCP_API_KEY: "mock-key",
    },
    stdio: ["ignore", "pipe", "inherit"],
  });
  const exited = once(bridge, "close");
  t.after(async () => {
    bridge.kill("SIGKILL");
    await exited;
    await fs.rm(dataDir, { recursive: true, force: true });
  });
  await Promise.race([
    once(bridge.stdout, "data", { signal: AbortSignal.timeout(5000) }),
    exited.then(([code]) => { throw new Error(`Bridge exited before startup: ${code}`); }),
  ]);

  return {
    requests,
    onCall(handler) { onCall = handler; },
    onInitialize(handler) { onInitialize = handler; },
    sessionsFor(query) { return requests.filter((item) => item.query === query).map((item) => item.session); },
    get handshakes() { return handshakes; },
    async call(query) {
      const response = await fetch(`http://127.0.0.1:${port}/mcp`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          jsonrpc: "2.0", id: query, method: "tools/call", params: { name: "category_search", arguments: { query } },
        }),
        signal: AbortSignal.timeout(6000),
      });
      return { status: response.status, body: await response.json() };
    },
  };
}

function assertSuccess(response, query) {
  assert.equal(response.status, 200);
  assert.equal(response.body.id, query);
  assert.equal(response.body.result.content[0].text, query);
}

function assertBridgeError(response, message) {
  assert.equal(response.status, 500);
  assert.deepEqual(response.body.error, { code: -32603, message });
}

test("recovers from HTTP 404 and explicit session errors without replaying a successful query", async (t) => {
  const bridge = await startBridge(t);
  const failures = new Map([
    ["404", (call) => call.reject(404, "Not Found")],
    ["rpc-500", (call) => call.reject(500, expired, -32603)],
    ["rpc-200", (call) => call.reject(200)],
    ["plain-text", (call) => call.textError(410, expired)],
  ]);
  bridge.onCall((call) => {
    const fail = failures.get(call.query);
    if (!fail) return call.succeed();
    failures.delete(call.query);
    fail(call);
  });

  assertSuccess(await bridge.call("first"), "first");
  for (const [index, query] of ["404", "rpc-500", "rpc-200", "plain-text"].entries()) {
    assertSuccess(await bridge.call(query), query);
    assert.deepEqual(bridge.sessionsFor(query), [`session-${index + 1}`, `session-${index + 2}`]);
  }
  const cached = await bridge.call("first");
  assertSuccess(cached, "first");
  assert.equal(cached.body.result._cache.hit, true);
  assert.deepEqual(bridge.sessionsFor("first"), ["session-1"]);
  assertSuccess(await bridge.call("next step"), "next step");
  assert.deepEqual(bridge.sessionsFor("next step"), ["session-5"]);
  assert.equal(bridge.handshakes, 5);
  const calls = bridge.requests.filter(({ method }) => method === "tools/call");
  assert.ok(calls.every(({ name, protocol }) => name === "category.search" && protocol === "2025-03-26"));
  assert.equal(bridge.requests.filter(({ method }) => method === "tools/list").length, 1);
  assert.equal(bridge.requests.filter(({ method }) => method === "notifications/initialized").length, 5);
});

test("concurrent expirations share a handshake and late responses cannot restore an old session", async (t) => {
  const bridge = await startBridge(t);
  assertSuccess(await bridge.call("warmup"), "warmup");
  const held = new Map();
  let allReceived;
  const oldCallsReceived = new Promise((resolve) => { allReceived = resolve; });
  bridge.onCall((call) => {
    if (call.session !== "session-1") return call.succeed();
    held.set(call.query, call);
    if (held.size === 4) allReceived();
  });
  const early = [bridge.call("early-a"), bridge.call("early-b")];
  const lateFailure = bridge.call("late failure");
  const lateSuccess = bridge.call("late success");
  const allResponses = Promise.all([...early, lateFailure, lateSuccess]);
  await Promise.race([oldCallsReceived, allResponses]);
  held.get("early-a").reject(200);
  held.get("early-b").reject(404, "Not Found");
  for (const [index, response] of (await Promise.all(early)).entries()) {
    assertSuccess(response, ["early-a", "early-b"][index]);
  }
  held.get("late success").succeed("session-1");
  assertSuccess(await lateSuccess, "late success");
  held.get("late failure").reject(200, expired, -32603, "session-1");
  assertSuccess(await lateFailure, "late failure");
  assertSuccess(await bridge.call("follow-up"), "follow-up");
  for (const query of ["early-a", "early-b", "late failure"]) {
    assert.deepEqual(bridge.sessionsFor(query), ["session-1", "session-2"]);
  }
  assert.deepEqual(bridge.sessionsFor("late success"), ["session-1"]);
  assert.deepEqual(bridge.sessionsFor("follow-up"), ["session-2"]);
  assert.equal(bridge.handshakes, 2);
});

test("a failed replay stops after one attempt and unrelated errors pass through", async (t) => {
  const bridge = await startBridge(t);
  const failures = new Map([
    ["quota", [200, "MCP API 次数用尽"]],
    ["server", [500, "Internal error"]],
    ["permission", [403, "没有权限"]],
    ["rate limit", [429, "Too many requests"]],
    ["ambiguous", [500, "工具执行失败，可能是 MCP 会话不存在或已过期"]],
  ]);
  bridge.onCall((call) => {
    if (call.query === "network") return call.disconnect();
    if (call.query === "expired again") return call.reject(200);
    const failure = failures.get(call.query);
    if (failure) return call.reject(...failure, -32603);
    call.succeed();
  });

  for (const [query, [, message]] of failures) {
    assertBridgeError(await bridge.call(query), message);
    assert.deepEqual(bridge.sessionsFor(query), ["session-1"]);
  }
  assertBridgeError(await bridge.call("network"), "fetch failed");
  assert.deepEqual(bridge.sessionsFor("network"), ["session-1"]);
  assert.equal(bridge.handshakes, 1);
  assertBridgeError(await bridge.call("expired again"), expired);
  assert.deepEqual(bridge.sessionsFor("expired again"), ["session-1", "session-2"]);
  assert.equal(bridge.handshakes, 2);
});

test("late failures from a session share its failed handshake, and a new call can recover", async (t) => {
  const bridge = await startBridge(t);
  assertSuccess(await bridge.call("warmup"), "warmup");
  bridge.onInitialize(({ number, reject, succeed }) => {
    if (number === 2) return reject("handshake failed");
    succeed();
  });
  let holdLateFailure;
  const lateFailureHeld = new Promise((resolve) => { holdLateFailure = resolve; });
  bridge.onCall(({ succeed, reject, query }) => {
    if (query === "early") return reject(200);
    if (query === "late") {
      holdLateFailure(() => reject(200));
      return;
    }
    succeed();
  });

  const late = bridge.call("late");
  const releaseLateFailure = await Promise.race([lateFailureHeld, late]);
  assertBridgeError(await bridge.call("early"), "handshake failed");
  releaseLateFailure();
  assertBridgeError(await late, "handshake failed");
  assert.equal(bridge.handshakes, 2);
  assertSuccess(await bridge.call("new call"), "new call");
  assert.deepEqual(bridge.sessionsFor("new call"), ["session-3"]);
});

for (const provider of ["sellersprite", "fastmoss"]) {
  test(`${provider} legacy transport preserves its existing error behavior`, async (t) => {
    const bridge = await startBridge(t, { provider, v2: false });
    bridge.onCall(({ reject }) => reject(404));
    assertBridgeError(await bridge.call("legacy"), expired);
    assert.deepEqual(bridge.sessionsFor("legacy"), ["session-1"]);
    assert.equal(bridge.handshakes, 1);
    assert.equal(bridge.requests.filter(({ method }) => method === "notifications/initialized").length, 0);
  });
}
