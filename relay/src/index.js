// 台崧 LINE 收件中繼站（Cloudflare Workers + D1）
//
// LINE 平台只能把訊息送到「公開網址」，辦公室看板在內網收不到；
// 這個 Worker 負責：驗證簽章 → 先把事件寫進 D1 → 回 200 給 LINE。
// 看板定時來拉取（/inbox/pull），處理完再確認刪除（/inbox/ack）。
// 沒有自動過期：事件會一直保留到看板確認收下為止。

const encoder = new TextEncoder();
const MAX_PULL = 50;
const DEFAULT_PULL = 20;
const MAX_ACK = 100;

function text(body, status = 200) {
  return new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8" } });
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function toBase64(buffer) {
  let binary = "";
  for (const byte of new Uint8Array(buffer)) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function toHex(buffer) {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// 先各自做 SHA-256 再比較：長度固定，比較時間不會洩漏「前幾個字元對了」。
async function safeEqual(a, b) {
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(String(a))),
    crypto.subtle.digest("SHA-256", encoder.encode(String(b))),
  ]);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(da, db);
  }
  // Node 測試環境沒有 timingSafeEqual，改用逐位元 XOR（同樣不提早結束）。
  const x = new Uint8Array(da);
  const y = new Uint8Array(db);
  let diff = 0;
  for (let i = 0; i < x.length; i += 1) diff |= x[i] ^ y[i];
  return diff === 0;
}

async function lineSignature(secret, rawBody) {
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  return toBase64(await crypto.subtle.sign("HMAC", key, rawBody));
}

async function authorized(request, env) {
  const expected = env.RELAY_PULL_KEY || "";
  const header = request.headers.get("authorization") || "";
  const match = /^Bearer\s+(.+)$/i.exec(header);
  if (!expected || !match) return false;
  return safeEqual(match[1].trim(), expected);
}

async function eventId(event) {
  if (event && typeof event.webhookEventId === "string" && event.webhookEventId) {
    return event.webhookEventId;
  }
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(JSON.stringify(event)));
  return `sha256:${toHex(digest)}`;
}

async function handleLine(request, env, ctx) {
  // 貼上祕密時常多帶空白或換行（舊中繼站也是先 trim 再比對）。
  const secret = (env.CHANNEL_SECRET || "").trim();
  if (!secret) return text("relay not configured", 500);
  const signature = request.headers.get("x-line-signature") || "";
  const rawBody = await request.arrayBuffer();
  if (!signature) return text("missing signature", 401);
  const expected = await lineSignature(secret, rawBody);
  if (!(await safeEqual(signature, expected))) return text("bad signature", 401);

  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(rawBody));
  } catch {
    return text("invalid json", 400);
  }
  const events = Array.isArray(parsed?.events) ? parsed.events : [];

  if (events.length) {
    // 同一批事件的收件時間逐筆 +1 ms，拉取時才能保持 LINE 送來的先後順序。
    const base = Date.now();
    try {
      const statements = [];
      for (let i = 0; i < events.length; i += 1) {
        statements.push(
          env.INBOX_DB.prepare(
            "INSERT OR IGNORE INTO inbox_events (event_id, received_at, payload_json) VALUES (?, ?, ?)",
          ).bind(await eventId(events[i]), new Date(base + i).toISOString(), JSON.stringify(events[i])),
        );
      }
      await env.INBOX_DB.batch(statements);
    } catch (err) {
      console.error("D1 write failed", err);
      // 回 500 讓 LINE 重送，絕不靜默丟訊息。
      return text("storage unavailable", 500);
    }
  }

  // 確定寫入成功後才並行轉送舊系統；轉送失敗不影響回給 LINE 的 200。
  const shadowUrl = (env.SHADOW_GAS_URL || "").trim();
  if (shadowUrl && ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(
      fetch(shadowUrl, {
        method: "POST",
        headers: { "content-type": "application/json", "x-line-signature": signature },
        body: rawBody,
      }).catch((err) => console.error("shadow forward failed", err)),
    );
  }
  return text("OK", 200);
}

async function handlePull(request, env) {
  if (!(await authorized(request, env))) return json({ error: "unauthorized" }, 401);
  const url = new URL(request.url);
  const requested = Number.parseInt(url.searchParams.get("limit") || "", 10);
  const limit = Number.isFinite(requested) ? Math.min(MAX_PULL, Math.max(1, requested)) : DEFAULT_PULL;
  const { results = [] } = await env.INBOX_DB.prepare(
    "SELECT event_id, received_at, payload_json FROM inbox_events ORDER BY received_at ASC, event_id ASC LIMIT ?",
  ).bind(limit).all();
  const events = results.map((row) => {
    let event = null;
    try {
      event = JSON.parse(row.payload_json);
    } catch {
      event = null;
    }
    return { event_id: row.event_id, received_at: row.received_at, event };
  });
  return json({ events, count: events.length });
}

async function handleAck(request, env) {
  if (!(await authorized(request, env))) return json({ error: "unauthorized" }, 401);
  let body;
  try {
    body = await request.json();
  } catch {
    return json({ error: "invalid json" }, 400);
  }
  const ids = Array.isArray(body?.event_ids)
    ? [...new Set(body.event_ids.filter((id) => typeof id === "string" && id))]
    : null;
  if (!ids) return json({ error: "event_ids must be an array" }, 400);
  if (ids.length > MAX_ACK) return json({ error: `at most ${MAX_ACK} event_ids per ack` }, 400);
  if (!ids.length) return json({ acked: 0 });
  const marks = ids.map(() => "?").join(", ");
  const result = await env.INBOX_DB.prepare(`DELETE FROM inbox_events WHERE event_id IN (${marks})`)
    .bind(...ids)
    .run();
  return json({ acked: result?.meta?.changes ?? 0 });
}

export default {
  async fetch(request, env, ctx) {
    const { pathname } = new URL(request.url);
    const method = request.method.toUpperCase();
    try {
      if (pathname === "/" && (method === "GET" || method === "HEAD")) return text("relay ok");
      // 一律 await，D1 拋出的錯誤才會被下面的 catch 接住並回 500。
      if (pathname === "/line") return method === "POST" ? await handleLine(request, env, ctx) : text("method not allowed", 405);
      if (pathname === "/inbox/pull") return method === "GET" ? await handlePull(request, env) : text("method not allowed", 405);
      if (pathname === "/inbox/ack") return method === "POST" ? await handleAck(request, env) : text("method not allowed", 405);
      return text("not found", 404);
    } catch (err) {
      console.error("relay error", err);
      return text("internal error", 500);
    }
  },
};
