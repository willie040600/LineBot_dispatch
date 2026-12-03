// 中繼站零依賴測試：node relay/test_relay.mjs
import assert from "node:assert/strict";
import { createHmac, webcrypto } from "node:crypto";

if (!globalThis.crypto) globalThis.crypto = webcrypto;
const { default: worker } = await import("./src/index.js");

const SECRET = "test-channel-secret";
const PULL_KEY = "test-pull-key-0123456789";
const BASE = "https://relay.example.test";

// ---------------------------------------------------------------- 假 D1（只實作本程式用到的三種 SQL）
class FakeD1 {
  constructor() {
    this.rows = new Map();
    this.failWrites = false;
  }

  prepare(sql) {
    const db = this;
    const make = (args) => ({
      bind: (...next) => make(next),
      async run() {
        return db.exec(sql, args);
      },
      async all() {
        return db.exec(sql, args);
      },
    });
    return make([]);
  }

  async batch(statements) {
    if (this.failWrites) throw new Error("D1_ERROR: simulated outage");
    const out = [];
    for (const s of statements) out.push(await s.run());
    return out;
  }

  exec(sql, args) {
    const s = sql.replace(/\s+/g, " ").trim();
    if (s.startsWith("INSERT OR IGNORE INTO inbox_events")) {
      if (this.failWrites) throw new Error("D1_ERROR: simulated outage");
      const [eventId, receivedAt, payload] = args;
      const fresh = !this.rows.has(eventId);
      if (fresh) this.rows.set(eventId, { event_id: eventId, received_at: receivedAt, payload_json: payload });
      return { success: true, meta: { changes: fresh ? 1 : 0 } };
    }
    if (s.startsWith("SELECT event_id, received_at, payload_json FROM inbox_events")) {
      const limit = args[0];
      const results = [...this.rows.values()]
        .sort((a, b) => (a.received_at < b.received_at ? -1 : a.received_at > b.received_at ? 1
          : a.event_id < b.event_id ? -1 : a.event_id > b.event_id ? 1 : 0))
        .slice(0, limit);
      return { success: true, results };
    }
    if (s.startsWith("DELETE FROM inbox_events WHERE event_id IN")) {
      let changes = 0;
      for (const id of args) if (this.rows.delete(id)) changes += 1;
      return { success: true, meta: { changes } };
    }
    throw new Error(`FakeD1 不支援的 SQL：${s}`);
  }
}

function makeEnv(overrides = {}) {
  return { CHANNEL_SECRET: SECRET, RELAY_PULL_KEY: PULL_KEY, SHADOW_GAS_URL: "", INBOX_DB: new FakeD1(), ...overrides };
}

function makeCtx() {
  const pending = [];
  return { pending, waitUntil: (p) => pending.push(p), passThroughOnException() {} };
}

function sign(body, secret = SECRET) {
  return createHmac("sha256", secret).update(body).digest("base64");
}

function lineEvent(id, text = "測試訊息", extra = {}) {
  return {
    type: "message",
    mode: "active",
    timestamp: 1764646800000,
    webhookEventId: id,
    deliveryContext: { isRedelivery: false },
    source: { type: "group", groupId: "Cgroup-test", userId: "Uuser-test" },
    message: { id: `m-${id}`, type: "text", text },
    ...extra,
  };
}

function postLine(env, events, { signature, ctx = makeCtx(), rawBody } = {}) {
  const body = rawBody ?? JSON.stringify({ destination: "Ubot", events });
  const headers = { "content-type": "application/json" };
  const sig = signature === undefined ? sign(body) : signature;
  if (sig !== null) headers["x-line-signature"] = sig;
  return worker.fetch(new Request(`${BASE}/line`, { method: "POST", headers, body }), env, ctx);
}

function pull(env, { key = PULL_KEY, limit } = {}) {
  const url = new URL(`${BASE}/inbox/pull`);
  if (limit !== undefined) url.searchParams.set("limit", String(limit));
  const headers = key === null ? {} : { authorization: `Bearer ${key}` };
  return worker.fetch(new Request(url, { headers }), env, makeCtx());
}

function ack(env, eventIds, { key = PULL_KEY } = {}) {
  const headers = { "content-type": "application/json" };
  if (key !== null) headers.authorization = `Bearer ${key}`;
  return worker.fetch(
    new Request(`${BASE}/inbox/ack`, { method: "POST", headers, body: JSON.stringify({ event_ids: eventIds }) }),
    env,
    makeCtx(),
  );
}

// ---------------------------------------------------------------- 測試案例
const tests = [];
const test = (name, fn) => tests.push({ name, fn });

test("GET / 健康檢查", async () => {
  const res = await worker.fetch(new Request(`${BASE}/`), makeEnv(), makeCtx());
  assert.equal(res.status, 200);
  assert.equal(await res.text(), "relay ok");
});

test("POST /line 簽章正確 → 先寫入 D1 → 200", async () => {
  const env = makeEnv();
  const res = await postLine(env, [lineEvent("01JTESTA"), lineEvent("01JTESTB")]);
  assert.equal(res.status, 200);
  assert.equal(env.INBOX_DB.rows.size, 2);
  const stored = env.INBOX_DB.rows.get("01JTESTA");
  assert.equal(JSON.parse(stored.payload_json).message.text, "測試訊息");
  assert.match(stored.received_at, /^\d{4}-\d{2}-\d{2}T/);
});

test("POST /line 空事件（LINE 驗證網址）→ 200", async () => {
  const env = makeEnv();
  const res = await postLine(env, []);
  assert.equal(res.status, 200);
  assert.equal(env.INBOX_DB.rows.size, 0);
});

test("POST /line CHANNEL_SECRET 前後多了空白或換行（貼上時常見）→ 照樣驗證通過", async () => {
  const env = makeEnv({ CHANNEL_SECRET: `  ${SECRET}\r\n` });
  const res = await postLine(env, [lineEvent("01JTRIM")]);
  assert.equal(res.status, 200);
  assert.equal(env.INBOX_DB.rows.size, 1);
});

test("POST /line 簽章錯誤或缺少 → 401，且不寫入", async () => {
  const env = makeEnv();
  assert.equal((await postLine(env, [lineEvent("01JBAD")], { signature: "bm90LXZhbGlk" })).status, 401);
  assert.equal((await postLine(env, [lineEvent("01JBAD")], { signature: null })).status, 401);
  const body = JSON.stringify({ events: [lineEvent("01JBAD")] });
  assert.equal((await postLine(env, [], { rawBody: body, signature: sign(body, "wrong-secret") })).status, 401);
  assert.equal(env.INBOX_DB.rows.size, 0);
});

test("POST /line 重複 webhookEventId → 冪等只存一筆", async () => {
  const env = makeEnv();
  assert.equal((await postLine(env, [lineEvent("01JDUP")])).status, 200);
  assert.equal((await postLine(env, [lineEvent("01JDUP")])).status, 200);
  assert.equal(env.INBOX_DB.rows.size, 1);
});

test("POST /line 缺 webhookEventId 時改用事件內容 SHA-256", async () => {
  const env = makeEnv();
  const ev = lineEvent("x");
  delete ev.webhookEventId;
  assert.equal((await postLine(env, [ev])).status, 200);
  assert.equal((await postLine(env, [ev])).status, 200);
  assert.equal(env.INBOX_DB.rows.size, 1);
  assert.match([...env.INBOX_DB.rows.keys()][0], /^sha256:[0-9a-f]{64}$/);
});

test("POST /line D1 寫入失敗 → 500（讓 LINE 重送），也不轉送舊系統", async () => {
  const env = makeEnv({ SHADOW_GAS_URL: "https://shadow.example.test/exec" });
  env.INBOX_DB.failWrites = true;
  const calls = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (...args) => { calls.push(args); return new Response("ok"); };
  try {
    const ctx = makeCtx();
    const res = await postLine(env, [lineEvent("01JFAIL")], { ctx });
    assert.equal(res.status, 500);
    assert.equal(ctx.pending.length, 0);
    assert.equal(calls.length, 0);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("POST /line 設定 SHADOW_GAS_URL → 以 waitUntil 轉送原始內容，不擋 200", async () => {
  const env = makeEnv({ SHADOW_GAS_URL: "https://shadow.example.test/exec" });
  const calls = [];
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    await gate; // 模擬舊系統很慢
    throw new Error("shadow down"); // 而且最後還失敗
  };
  try {
    const ctx = makeCtx();
    const events = [lineEvent("01JSHADOW")];
    const raw = JSON.stringify({ destination: "Ubot", events });
    const res = await postLine(env, events, { ctx, rawBody: raw });
    assert.equal(res.status, 200, "轉送還沒結束就已回 200");
    assert.equal(ctx.pending.length, 1);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "https://shadow.example.test/exec");
    assert.equal(calls[0].init.headers["x-line-signature"], sign(raw));
    assert.equal(new TextDecoder().decode(calls[0].init.body), raw);
    release();
    await Promise.all(ctx.pending); // 失敗被吞掉，不會拋出
    assert.equal(env.INBOX_DB.rows.size, 1);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("GET /inbox/pull 未授權 → 401；授權 → 依時間順序回傳", async () => {
  const env = makeEnv();
  await postLine(env, [lineEvent("01JB-second", "第一則"), lineEvent("01JA-first", "第二則")]);
  await new Promise((resolve) => setTimeout(resolve, 5)); // 確保第二批的收件時間較晚
  await postLine(env, [lineEvent("01JC-third", "第三則")]);
  assert.equal((await pull(env, { key: null })).status, 401);
  assert.equal((await pull(env, { key: "wrong-key" })).status, 401);
  assert.equal((await pull(makeEnv({ RELAY_PULL_KEY: "" }), { key: "" })).status, 401);

  const res = await pull(env);
  assert.equal(res.status, 200);
  const body = await res.json();
  assert.equal(body.count, 3);
  assert.deepEqual(body.events.map((e) => e.event.message.text), ["第一則", "第二則", "第三則"]);
  assert.equal(body.events[0].event_id, "01JB-second");
  assert.ok(body.events[0].received_at);
});

test("GET /inbox/pull limit 夾在 1..50", async () => {
  const env = makeEnv();
  await postLine(env, Array.from({ length: 60 }, (_, i) => lineEvent(`01JL${String(i).padStart(3, "0")}`)));
  assert.equal((await (await pull(env, { limit: 0 })).json()).count, 1);
  assert.equal((await (await pull(env, { limit: 999 })).json()).count, 50);
  assert.equal((await (await pull(env, { limit: "abc" })).json()).count, 20);
  assert.equal((await (await pull(env)).json()).count, 20);
});

test("POST /inbox/ack 刪除後下次拉取為空；未授權 401", async () => {
  const env = makeEnv();
  await postLine(env, [lineEvent("01JACK1"), lineEvent("01JACK2")]);
  assert.equal((await ack(env, ["01JACK1"], { key: "nope" })).status, 401);
  assert.equal(env.INBOX_DB.rows.size, 2);

  const first = await (await pull(env)).json();
  const res = await ack(env, first.events.map((e) => e.event_id));
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { acked: 2 });
  assert.equal((await (await pull(env)).json()).count, 0);
  assert.deepEqual(await (await ack(env, ["01JACK1"])).json(), { acked: 0 }, "重複確認不出錯");
});

test("POST /inbox/ack 格式錯誤 → 400", async () => {
  const env = makeEnv();
  const res = await worker.fetch(
    new Request(`${BASE}/inbox/ack`, {
      method: "POST",
      headers: { authorization: `Bearer ${PULL_KEY}`, "content-type": "application/json" },
      body: JSON.stringify({ event_ids: "not-a-list" }),
    }),
    env,
    makeCtx(),
  );
  assert.equal(res.status, 400);
});

test("未知路徑 404、錯誤方法 405", async () => {
  assert.equal((await worker.fetch(new Request(`${BASE}/nope`), makeEnv(), makeCtx())).status, 404);
  assert.equal((await worker.fetch(new Request(`${BASE}/line`), makeEnv(), makeCtx())).status, 405);
});

let failed = 0;
for (const { name, fn } of tests) {
  try {
    await fn();
    console.log(`✔ ${name}`);
  } catch (err) {
    failed += 1;
    console.error(`✘ ${name}\n  ${err.stack || err}`);
  }
}
console.log(`\n${tests.length - failed}/${tests.length} passed`);
if (failed) process.exit(1);
