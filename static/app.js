/* 桃園台崧物流內網派車看板前端（零外部依賴・安全跳脫・支援樂觀鎖與兩階段換車） */
(() => {
  const state = {
    orders: [],
    currentOrder: null,
    pendingConflict: null,
    draftItems: [],
    today: null, // 伺服器的台灣日期（/api/health）
    todayFetchedOn: null, // 取得 today 時，瀏覽器換算的台灣日期
    editBaseVersion: null, // 編輯表單內容是以哪一版為基準
    demoMode: false,
    editItems: [],
    originalItems: "[]",
    syncToken: null,
    syncing: false,
    boardSequence: 0,
    drawerSequence: 0,
    rosterSequence: 0,
    secondaryTab: "active", // 下方區塊目前的頁籤：active（出車中／已完成）或 cancelled（已取消）
    secondaryOrders: [],
    cancelledOrders: null, // null＝還沒抓過
    unassignedRange: "today",
    unassignedSequence: 0,
    driversSequence: 0,
    aiErrorsSequence: 0,
    actor: null, // 「我是誰」選的名字；null＝還沒選，API 暫時用預設的「內勤調度員」
    settings: [], // 設定頁載入時的值（存檔時只送有改的）
    settingsSequence: 0,
    driversAdmin: new Map(), // 司機管理頁載入時的資料，id -> 司機
    driversAdminSequence: 0,
    accuracyDays: 7,
    accuracySequence: 0,
    outboxSequence: 0,
  };

  const EDIT_INPUTS = "#editOrderForm input";
  const DRAWER_INPUTS = "#drawerContent input, #drawerContent select";
  const tripLabels = { pending: "待派車", dispatched: "已派未確認", acked: "司機已確認", in_transit: "運送中", completed: "已完成" };
  const sourceLabels = { manual: "手動登錄", line_text: "LINE 訊息", excel: "客戶 Excel", image: "貨物照片", image_manual: "貨物照片", bonsai_27b_draft: "文字辨識草稿", bonsai_27b_image_draft: "圖片辨識草稿" };
  const pushLabels = { preview: "預覽未發送", sent: "已發送", failed: "發送失敗", not_configured: "尚未設定發送" };
  const lineRoleLabels = { ignored: "忽略（僅紀錄）", 華碩: "華碩", 專車: "專車", 客戶: "客戶", 大車: "大車", 小車: "小車" };
  const lineStatusLabels = { pending: "待處理", converted: "已轉單", bound_order: "防迴圈已綁單", reply_noted: "回覆提示", ignored: "僅紀錄", auto: "自動處理" };
  const aiJobTypeLabels = { order: "讀單", dispatch: "派車配對", change: "異動" };
  const UNASSIGNED_CHIPS = { today: "unassignedToday", tomorrow: "unassignedTomorrow", upcoming: "unassignedUpcoming" };
  const lineTypeLabels = { text: "文字", image: "圖片", file: "檔案", sticker: "貼圖", other: "其他" };
  // 「我是誰」可以選的名字（要增減直接改這一行）；沒有你的名字就選「其他」自己輸入。
  const ACTOR_CHOICES = ["內勤調度員", "行政", "調度主管"];
  const ACTOR_OTHER = "其他（自己輸入）";
  const ACTOR_KEY = "taisong_actor"; // localStorage 的 key
  const DEFAULT_ACTOR = "內勤調度員"; // 還沒選、或瀏覽器存不了的時候用

  const $ = (id) => document.getElementById(id);
  const esc = (v) =>
    String(v ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");

  const actor = () => state.actor || DEFAULT_ACTOR;

  function toast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.style.background = isError ? "#b91c1c" : "#0f172a";
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 3600);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(typeof data.detail === "string" ? data.detail : "資料未能送出，請確認欄位後再試。");
      err.status = res.status;
      err.code = data.code;
      err.latest = data.latest;
      throw err;
    }
    return data;
  }

  function sendJson(url, body, method = "POST") {
    return api(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, actor: actor() }),
    });
  }

  function onBusy(element, event, handler) {
    element?.addEventListener(event, async (ev) => {
      if (event === "submit") ev.preventDefault();
      if (element.dataset.busy) return;
      const button = element.tagName === "FORM" ? element.querySelector('[type="submit"]') : element;
      const label = button.textContent;
      element.dataset.busy = "true";
      button.disabled = true;
      button.textContent = "處理中…";
      try { await handler(ev); }
      catch (e) { toast(e.message, true); }
      finally {
        delete element.dataset.busy;
        button.disabled = false;
        button.textContent = label;
      }
    });
  }

  // 事件委派用的按鈕（畫面會重畫，沒辦法一顆顆綁 onBusy）：處理中鎖住按鈕，失敗用 toast 顯示。
  async function withBusy(button, task) {
    if (button.dataset.busy) return;
    const label = button.textContent;
    button.dataset.busy = "true";
    button.disabled = true;
    button.textContent = "處理中…";
    try { await task(); }
    catch (e) { toast(e.message, true); }
    finally {
      delete button.dataset.busy;
      button.disabled = false;
      button.textContent = label;
    }
  }

  function applyDemoVisibility() {
    document.querySelectorAll("[data-demo-only]").forEach((el) => el.classList.toggle("hidden", !state.demoMode));
  }

  const itemsDirty = () => JSON.stringify(state.editItems) !== state.originalItems;
  const drawerDirty = () => itemsDirty() || Object.keys(captureInputs(DRAWER_INPUTS)).length > 0
    || !!$("drawerContent").querySelector("[data-busy]");

  async function pollSync() {
    if (state.syncing) return;
    state.syncing = true;
    try {
      const res = await api("/api/sync/token");
      if (state.syncToken !== res.token) {
        const applied = await loadBoard();
        if (!applied) return; // 搜尋條件剛變更，留給下一輪確認。
        if (state.currentOrder && !$("detailDrawer").classList.contains("hidden")) {
          if (drawerDirty()) $("drawerSyncNotice").classList.remove("hidden");
          else await openOrder(state.currentOrder.id, { background: true });
        }
        if (!$("lineInboxModal").classList.contains("hidden")) {
          await loadLineInbox().catch(() => {});
          if (outboxShown()) await loadLineOutbox().catch(() => {});
        }
        await refreshOpenPanels();
        state.syncToken = res.token;
      }
      $("syncStatus").textContent = `最後同步 ${new Intl.DateTimeFormat("zh-TW", { timeZone: "Asia/Taipei", hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(new Date(res.now))}`;
    } catch {
      $("syncStatus").textContent = "同步暫停，稍後自動重試";
    } finally { state.syncing = false; }
  }

  const browserTaipeiDate = () =>
    new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei" }).format(new Date());

  // 以伺服器日期為準；頁面開過夜、伺服器日期已過期時，改用瀏覽器換算的台灣日期。
  function taipeiToday() {
    const current = browserTaipeiDate();
    return state.today && state.todayFetchedOn === current ? state.today : current;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("已複製 LINE 文字，可直接貼回群組！");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast("已複製 LINE 文字！");
    }
  }

  // ---------------------------------------------------------------- Refresh Board
  function boardParams() {
    const params = new URLSearchParams();
    const q = $("searchInput").value.trim();
    const fleet = $("fleetFilter").value;
    if (q) params.set("q", q);
    if (fleet && fleet !== "全部") params.set("fleet_type", fleet);
    if ($("filterPost1630").checked) params.set("post_1630", "true");
    if ($("filterReturn").checked) params.set("has_return", "true");
    return params;
  }

  // 已取消的單不在預設清單裡；切到「已取消」頁籤才另外抓（搜尋與篩選條件照用）。
  async function loadCancelledOrders() {
    const params = boardParams();
    params.set("status", "cancelled");
    const res = await api(`/api/orders?${params.toString()}`);
    return res.orders || [];
  }

  async function loadBoard() {
    const sequence = ++state.boardSequence;
    const [health, listRes, cancelled, side] = await Promise.all([
      api("/api/health"),
      api(`/api/orders?${boardParams().toString()}`),
      state.secondaryTab === "cancelled" ? loadCancelledOrders() : null,
      loadSideSummaries(),
    ]);

    if (sequence !== state.boardSequence) return false;
    renderHealth(health);
    state.orders = listRes.orders || [];
    if (cancelled) state.cancelledOrders = cancelled;
    renderBoard(state.orders);
    renderSideSummaries(side);
    return true;
  }

  function renderHealth(h) {
    state.today = h.today || null;
    state.todayFetchedOn = browserTaipeiDate();
    state.demoMode = h.demo_mode === true;
    applyDemoVisibility();

    const s = h.stats || {};
    $("kpiTotal").textContent = s.total_active ?? 0;
    $("kpiRed").textContent = s.red_alert_orders ?? 0;
    $("kpiUnacked").textContent = s.dispatched_unacked ?? 0;
    $("kpiPost1630").textContent = s.post_1630_count ?? 0;
    $("kpiHandoff").textContent = s.pending_handoff_count ?? 0;
    renderLineInboxButton(h.pending_line_events ?? 0, h.line_relay || {});

    const pill = $("aiStatusPill");
    const aiBtn = $("btnToggleAi");
    state.bonsai = h.bonsai || {};
    const queue = h.ai_queue || {};
    const waiting = (queue.pending ?? 0) + (queue.running ?? 0);
    const failed = queue.error ?? 0;
    $("aiQueueCount").textContent = waiting;
    $("aiErrorCount").textContent = failed;
    $("aiQueueInfo").classList.remove("hidden");
    $("btnOpenAiErrors").classList.toggle("pill-link-alert", failed > 0);
    pill.title = `排隊：等著 ${queue.pending ?? 0}、處理中 ${queue.running ?? 0}；錯誤：讀了 3 次都失敗 ${failed}`;
    if (h.bonsai?.online) {
      pill.className = "pill pill-online";
      $("aiStatusText").textContent = "🟢 AI 在線";
      if (aiBtn) {
        if (h.bonsai.managed) {
          aiBtn.classList.remove("hidden");
          aiBtn.textContent = "⏹ 關閉本機 AI";
          aiBtn.title = "關閉本機 AI 並釋放顯卡記憶體";
        } else {
          aiBtn.classList.add("hidden");
        }
      }
    } else {
      pill.className = "pill pill-muted";
      $("aiStatusText").textContent = "⚪ AI 離線";
      if (aiBtn) {
        if (h.bonsai?.can_start) {
          aiBtn.classList.remove("hidden");
          aiBtn.textContent = "⚡ 啟動本機 AI";
          aiBtn.title = "一鍵啟動本機顯卡 AI 讀圖輔助（約 8 秒）";
        } else {
          aiBtn.classList.add("hidden");
        }
      }
    }
  }

  function renderBoard(orders) {
    const cols = {
      pending_verify: [],
      ready_dispatch: [],
      dispatched_unacked: [],
      changed_notify: [],
    };
    const secondary = [];

    for (const o of orders) {
      if (cols[o.status]) cols[o.status].push(o);
      else secondary.push(o);
    }

    for (const [key, list] of Object.entries(cols)) {
      $(`count-${key}`).textContent = list.length;
      const box = $(`col-${key}`);
      if (!list.length) {
        box.innerHTML = `<div class="empty-col">目前沒有派單</div>`;
      } else {
        box.innerHTML = list.map(renderCard).join("");
      }
    }

    state.secondaryOrders = secondary;
    renderSecondary();
  }

  // 下方區塊：出車中／已完成，或「已取消」頁籤（LINE 上取消的單，內容與車次已鎖定）。
  function renderSecondary() {
    const cancelled = state.secondaryTab === "cancelled";
    const list = (cancelled ? state.cancelledOrders : state.secondaryOrders) || [];
    const loading = cancelled && state.cancelledOrders === null;
    document.querySelectorAll("[data-secondary-tab]").forEach((b) => {
      const active = b.dataset.secondaryTab === state.secondaryTab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    $("secondarySummary").textContent = loading
      ? "讀取中…"
      : cancelled
      ? `共 ${list.length} 單｜LINE 上取消的單，內容與車次已鎖定`
      : `共 ${list.length} 單｜母單須全數車次完成才可結案`;
    $("secondaryGrid").innerHTML = loading
      ? ""
      : list.length
      ? list.map(renderCard).join("")
      : `<div class="empty-col">${cancelled ? "目前沒有已取消的派單" : "目前沒有出車中或已完成派單"}</div>`;
  }

  const TAG_CLASSES = { 急單: "badge-red", 尚未核對: "badge-yellow", "AI 建單": "badge-blue" };
  const TAG_HINTS = { 尚未核對: "派車時這張單還沒核對；行政之後仍要按「確認核對無誤」" };

  function renderTags(o) {
    return (o.tags || [])
      .map((tag) => {
        const cls = TAG_CLASSES[tag] || (tag.startsWith("缺資料") ? "badge-yellow" : tag.startsWith("另派司機") ? "badge-orange" : "");
        return `<span class="badge ${cls}"${TAG_HINTS[tag] ? ` title="${esc(TAG_HINTS[tag])}"` : ""}>${esc(tag)}</span>`;
      })
      .join("");
  }

  function renderCard(o) {
    const redAlerts = (o.guardrails || []).filter((g) => g.level === "red" && !g.resolved);
    const allWeighed = (o.items || []).length > 0 && o.items.every((i) => i.weight_kg !== null);
    const weightText =
      o.computed_weight && allWeighed
        ? `明細 ${o.computed_weight.toLocaleString()} kg`
        : o.stated_weight
        ? `${o.stated_weight.toLocaleString()} kg`
        : o.computed_weight
        ? `明細部分小計 ${o.computed_weight.toLocaleString()} kg`
        : "未填重";

    const badges = [
      `<span class="badge badge-blue">v${esc(o.version)}</span>`,
      o.fleet_type && o.fleet_type !== "未指定"
        ? `<span class="badge">${esc(o.fleet_type)}</span>`
        : "",
      o.post_1630 ? `<span class="badge badge-purple">16:30後</span>` : "",
      o.has_return ? `<span class="badge badge-green">含回程</span>` : "",
      redAlerts.length ? `<span class="badge badge-red">紅燈 ${redAlerts.length}</span>` : "",
      o.has_pending_handoff ? `<span class="badge badge-orange">換車鎖定</span>` : "",
      o.line_reply_unread > 0 ? `<span class="badge badge-line">💬 新 LINE 回覆 (${esc(o.line_reply_unread)})</span>` : "",
    ]
      .filter(Boolean)
      .join("");

    const tagsHtml = renderTags(o);
    const deliveryText = [o.delivery_date, o.delivery_time].filter(Boolean).join(" ");

    const tripHtml = (o.trips || [])
      .map((t) => {
        const leg = t.leg_type === "return" ? "回程" : "去程";
        const drv = t.driver || "待指派";
        const tag =
          t.handoff_status === "handoff_pending_cancel_ack"
            ? `🔒待${esc(t.driver)}取消`
            : esc(tripLabels[t.status] || "待確認");
        return `<div class="trip-mini"><span>${leg}${t.truck_type ? `・${esc(t.truck_type)}` : ""}</span><span>${esc(drv)} (${tag})</span></div>`;
      })
      .join("");

    return `
      <article class="order-card ${redAlerts.length ? "has-red" : ""} ${
      o.has_pending_handoff ? "has-handoff" : ""
    }" data-order-id="${o.id}">
        <div class="card-top">
          <span class="card-no">${esc(o.order_no)}</span>
          <div class="card-badges">${badges}</div>
        </div>
        <div class="card-customer">${esc(o.customer || "（未填客戶）")}</div>
        <div class="card-route">${esc(o.origin || "？")} → ${esc(o.destination || "？")}</div>
        <div class="card-meta">
          <span>📅 ${esc(o.ship_date || "未定")}</span>
          <span>📦 ${esc(o.pallet_text || (o.stated_pieces ? o.stated_pieces + "件" : "未填"))}</span>
          <span>⚖️ ${esc(weightText)}</span>
          ${o.pickup_time ? `<span title="取貨時間">🕘 取貨 ${esc(o.pickup_time)}</span>` : ""}
          ${deliveryText ? `<span title="交貨日期時間">🚚 交貨 ${esc(deliveryText)}</span>` : ""}
          ${o.quantity_text ? `<span title="貨量原文">📋 ${esc(o.quantity_text)}</span>` : ""}
        </div>
        ${tagsHtml ? `<div class="card-tags">${tagsHtml}</div>` : ""}
        ${
          redAlerts.length
            ? `<div class="card-alert">⛔ ${esc(redAlerts[0].title)}：${esc(redAlerts[0].message)}</div>`
            : ""
        }
        ${
          o.has_pending_handoff
            ? `<div class="card-handoff">🔒 兩階段換車進行中：原司機尚未確認取消，新司機待命鎖定</div>`
            : ""
        }
        ${tripHtml ? `<div class="card-trips">${tripHtml}</div>` : ""}
      </article>
    `;
  }

  // ---------------------------------------------------------------- Order Detail Drawer
  // 收集使用者改過、尚未送出的欄位（defaultValue 是伺服器給的原值）。
  function captureInputs(selector) {
    const values = {};
    document.querySelectorAll(selector).forEach((el) => {
      if (!el.id) return;
      if (el.type === "checkbox") {
        if (el.checked !== el.defaultChecked) values[el.id] = el.checked;
        return;
      }
      const original = el.tagName === "SELECT" ? Array.from(el.options).find((o) => o.defaultSelected)?.value ?? el.options[0]?.value : el.defaultValue;
      if (el.value !== original) values[el.id] = el.value;
    });
    return values;
  }

  // keep：重繪後要還原哪些未送出的輸入（CSS selector）；不給就全部採用最新版。
  // baseVersion：只有確定版本是「自己剛才那一步」推進的，才可更新編輯草稿的基準版本。
  // 否則草稿沿用舊基準，儲存時會跳出衝突比對，不會默默蓋掉同事的修改。
  async function openOrder(orderId, { keep = "", baseVersion = null, background = false } = {}) {
    const sequence = ++state.drawerSequence;
    const order = await api(`/api/orders/${orderId}`);
    if (sequence !== state.drawerSequence) return;
    if (background && ($("detailDrawer").classList.contains("hidden") || state.currentOrder?.id !== orderId)) return;
    if (background && drawerDirty()) {
      $("drawerSyncNotice").classList.remove("hidden");
      return;
    }
    const sameOrder = state.currentOrder?.id === orderId;
    const values = keep && sameOrder ? captureInputs(keep) : {};
    const hasEditDraft = keep && sameOrder && (itemsDirty() || Object.keys(captureInputs(EDIT_INPUTS)).length > 0);
    const savedItems = hasEditDraft ? state.editItems : null;

    state.currentOrder = order;
    state.editBaseVersion = hasEditDraft ? baseVersion ?? state.editBaseVersion : order.version;
    renderDrawer(order);
    if (savedItems) { state.editItems = savedItems; renderEditItems(); }
    for (const [id, value] of Object.entries(values)) {
      if ($(id)) $(id).value = value;
    }
    $("detailDrawer").classList.remove("hidden");
  }

  // 抽屜內所有「帶版本鎖」動作的共同流程：失敗時也不清掉尚未送出的輸入。
  async function runOrderAction(o, request, successMessage) {
    let result;
    try {
      result = await request();
    } catch (e) {
      toast(e.message, true);
      await refreshAfterAction(o.id, { keep: DRAWER_INPUTS });
      return;
    }
    toast(successMessage);
    const baseVersion = state.editBaseVersion === o.version ? result.version : null;
    await refreshAfterAction(o.id, { keep: EDIT_INPUTS, baseVersion });
  }

  async function refreshAfterAction(orderId, options) {
    try {
      await Promise.all([loadBoard(), openOrder(orderId, options)]);
    } catch (e) {
      toast(`重新載入失敗：${e.message}`, true);
    }
  }

  function renderDrawer(o) {
    state.editItems = (o.items || []).map((i) => ({ ...i }));
    state.originalItems = JSON.stringify(state.editItems);
    const closed = ["completed", "archived", "cancelled"].includes(o.status);
    $("dOrderNo").textContent = o.order_no;
    $("dVersion").textContent = `v${o.version}`;
    $("dStatus").textContent = o.status_label;
    $("dStatus").className =
      "badge " +
      (o.unresolved_red_count
        ? "badge-red"
        : o.status === "changed_notify"
        ? "badge-purple"
        : o.status === "completed"
        ? "badge-green"
        : o.status === "cancelled"
        ? ""
        : "badge-blue");
    $("dPost1630").classList.toggle("hidden", !o.post_1630);
    $("dSubtitle").textContent = `${o.customer}｜${o.origin} → ${o.destination}｜來源：${sourceLabels[o.source] || "匯入草稿"}`;

    const grHtml = (o.guardrails || []).length
      ? o.guardrails
          .map((g) => {
            const cls = g.resolved
              ? "gr-resolved"
              : g.level === "red"
              ? "gr-red"
              : "gr-yellow";
            const icon = g.resolved ? "✅ 已覆核" : g.level === "red" ? "⛔ 紅燈阻擋" : "⚠️ 黃燈提醒";
            return `<div class="gr-item ${cls}">
              <div>
                <strong>${icon}｜${esc(g.title)}</strong>
                <div>${esc(g.message)}</div>
                ${g.resolution_note ? `<div><small>覆核備註：${esc(g.resolution_note)}</small></div>` : ""}
              </div>
            </div>`;
          })
          .join("")
      : `<div class="gr-item gr-resolved">✅ 自動核對通過（重量／日期／數量無矛盾）</div>`;

    // 沒核對的單都要有核對按鈕：LINE 上先派出去的單（尚未核對標籤）也在其中，行政之後補核對，結果照樣算進正確率。
    const dispatchedFirst = Boolean(o.dispatched_unverified) && !o.verified;
    const verifySection =
      !closed && (o.status === "pending_verify" || o.unresolved_red_count > 0 || !o.verified)
        ? `<div class="section-card">
            <h4>${dispatchedFirst ? "補核對（司機已在 LINE 派出，核對不會擋住出車）" : "人工核對放行（確認無誤後才進入待派車）"}</h4>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;">
              <input id="verifyNoteInput" class="input" style="flex:1;min-width:200px;" placeholder="若有紅燈，請填寫確認說明（例：已電聯客戶以 4,029 kg 為準）" />
              <button class="btn btn-success" id="btnVerifyOrder">${dispatchedFirst ? "確認核對無誤" : "確認核對無誤 ➔ 待派車"}</button>
            </div>
          </div>`
        : "";

    const tripsHtml = (o.trips || []).length
      ? o.trips
          .map((t) => {
            const locked = t.handoff_status === "handoff_pending_cancel_ack";
            return `<div class="trip-card ${locked ? "handoff-locked" : ""}">
              <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                <strong>車次 #${t.seq}［${t.leg_type === "return" ? "跨日回程" : "去程"}］${esc(t.truck_type)}（${esc(t.fleet_type)}）</strong>
                <span class="badge ${t.status === "completed" ? "badge-green" : "badge-blue"}">${esc(tripLabels[t.status] || "待確認")}</span>
              </div>
              <div class="muted" style="margin-top:4px;">
                日期：${esc(t.trip_date || "-")}｜${esc(t.origin)} → ${esc(t.destination)}｜${esc(t.load_note || "一般載運")}
              </div>
              <div style="margin-top:6px;font-size:13px;">
                目前司機：<strong>${esc(t.driver || "尚未指派")}</strong>
                ${t.previous_driver ? `<span class="muted">（前司機：${esc(t.previous_driver)} 已取消）</span>` : ""}
                ${t.handoff_status === "released" && t.standby_driver ? `<div class="banner">${esc(t.standby_driver)} 保持待命，核對完成後才可派車。</div>` : ""}
              </div>
              ${
                t.reassigned_via_line && !closed
                  ? `<div class="banner" style="margin-top:8px;">
                      LINE 另一則訊息又派了「${esc(t.driver)}」，原司機那一趟還在，請確認：
                      <div class="trip-actions">
                        <button class="btn btn-sm btn-amber" data-action="line-reassign" data-choice="reassign" data-trip-id="${t.id}">是改派（原司機那趟換成 ${esc(t.driver)}）</button>
                        <button class="btn btn-sm btn-secondary" data-action="line-reassign" data-choice="add_truck" data-trip-id="${t.id}">是加車（兩趟都留）</button>
                      </div>
                    </div>`
                  : ""
              }
              ${
                locked
                  ? `<div class="card-handoff" style="margin-top:8px;">
                      🔒 兩階段換車鎖定中：等待原司機「${esc(t.driver)}」確認取消，新司機「${esc(t.standby_driver)}」保持待命禁止放行！<br/>
                      <small>理由：${esc(t.handoff_reason)}</small>
                      <div class="trip-actions">
                        <button class="btn btn-sm btn-danger hidden" data-demo-only data-action="test-release" data-trip-id="${t.id}">測試直接放行新司機（應被擋下）</button>
                        <button class="btn btn-sm btn-success" data-action="confirm-cancel-ack" data-trip-id="${t.id}">登錄原司機已確認取消${!o.verified || o.unresolved_red_count ? "（新司機仍待命）" : ` ➔ 放行 ${esc(t.standby_driver)}`}</button>
                      </div>
                    </div>`
                  : closed
                  ? ""
                  : `<div class="trip-actions">
                      ${
                        t.status !== "completed"
                          ? `<input type="date" class="input" style="width:150px;" id="tripDate-${t.id}" value="${esc(t.trip_date || "")}" />
                             <button class="btn btn-sm btn-secondary" data-action="trip-date" data-trip-id="${t.id}">更新日期</button>
                             <select class="input" aria-label="執行車隊" id="tripFleet-${t.id}">
                               ${["", "大車", "小車"].map((f) => `<option value="${f}" ${t.executing_fleet === f ? "selected" : ""}>${f || "執行車隊待確認"}</option>`).join("")}
                             </select>
                             <button class="btn btn-sm btn-secondary" data-action="trip-fleet" data-trip-id="${t.id}">更新執行車隊</button>`
                          : ""
                      }
                      ${
                        !t.driver
                          ? `<input class="input" style="width:130px;" placeholder="輸入司機姓名" id="drvInput-${t.id}" />
                             <button class="btn btn-sm btn-primary" data-action="assign-driver" data-trip-id="${t.id}">派給司機</button>`
                          : ""
                      }
                      ${
                        t.status === "dispatched"
                          ? `<button class="btn btn-sm btn-success" data-action="trip-status" data-status="acked" data-trip-id="${t.id}">司機已回覆收到</button>`
                          : ""
                      }
                      ${
                        t.status === "acked" || t.status === "dispatched"
                          ? `<button class="btn btn-sm btn-secondary" data-action="trip-status" data-status="in_transit" data-trip-id="${t.id}">標記出車中</button>`
                          : ""
                      }
                      ${
                        t.status !== "completed" && t.driver
                          ? `<button class="btn btn-sm btn-success" data-action="trip-status" data-status="completed" data-trip-id="${t.id}">標記此趟完成</button>
                             <button class="btn btn-sm btn-amber" data-action="start-handoff" data-trip-id="${t.id}">發起兩階段換車</button>`
                          : ""
                      }
                    </div>`
              }
            </div>`;
          })
          .join("")
      : `<p class="muted">尚未安排車次，可在下方新增拆分車次或跨日回程。</p>`;

    const itemsSummary = (o.items || []).length
      ? `<table style="width:100%;font-size:12px;border-collapse:collapse;margin-top:6px;">
          <thead><tr style="border-bottom:1px solid #cbd5e1;text-align:left;">
            <th>品名</th><th>數量</th><th>板/箱</th><th>重量(kg)</th><th>備註</th>
          </tr></thead>
          <tbody>
            ${o.items
              .map(
                (i) => `<tr style="border-bottom:1px solid #e2e8f0;">
                  <td>${esc(i.name)}</td>
                  <td>${esc(i.quantity ?? "")}${esc(i.unit || "")}</td>
                  <td>${esc(i.pallet_text)}</td>
                  <td>${esc(i.weight_kg ?? "-")}</td>
                  <td>${esc(i.note)}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`
      : `<p class="muted">無逐筆明細列</p>`;

    const lineReplies = o.line_replies || [];
    const lineRepliesHtml = lineReplies.length || o.line_reply_unread > 0
      ? `<div class="section-card ${o.line_reply_unread > 0 ? "line-reply-unread" : ""}">
          <h4>
            <span>💬 LINE 群組相關訊息${o.line_reply_unread > 0 ? `（${esc(o.line_reply_unread)} 則未讀回覆）` : ""}</span>
            ${o.line_reply_unread > 0 ? `<button class="btn btn-sm btn-success" id="btnClearLineReplies" type="button">已讀回覆</button>` : ""}
          </h4>
          ${o.line_reply_unread > 0 ? `<p class="muted">LINE 回覆不會自動改單；若要改期或改內容，請在下方編輯訂單後再通知。</p>` : ""}
          <div class="line-reply-list">
            ${lineReplies.map((r) => `<div class="line-reply-item">
              <div><span class="badge ${r.status === "reply_noted" ? "badge-line" : ""}">${esc(lineStatusLabels[r.status] || r.status)}</span>
                <span class="muted">${esc(r.received_at)}</span></div>
              <div class="line-reply-text">${esc(r.raw_text)}</div>
            </div>`).join("")}
          </div>
        </div>`
      : "";

    const auditsHtml = (o.audit_logs || [])
      .map(
        (a) =>
          `<div class="audit-item"><strong>${esc(a.actor)}</strong>｜${esc(a.detail)}<br/><span class="muted">${esc(a.created_at)}</span></div>`
      )
      .join("");

    const hintFacts = [
      o.pickup_time ? `取貨時間：${esc(o.pickup_time)}` : "",
      o.delivery_date || o.delivery_time ? `交貨：${esc([o.delivery_date, o.delivery_time].filter(Boolean).join(" "))}` : "",
      o.quantity_text ? `貨量：${esc(o.quantity_text)}` : "",
    ].filter(Boolean);
    const hintsHtml = (o.tags || []).length || hintFacts.length
      ? `<div class="section-card order-hints">
          ${(o.tags || []).length ? `<div class="card-tags">${renderTags(o)}</div>` : ""}
          ${hintFacts.length ? `<div class="muted">${hintFacts.join("｜")}</div>` : ""}
        </div>`
      : "";

    $("drawerContent").innerHTML = `
      <button type="button" id="drawerSyncNotice" class="banner sync-notice hidden">同事剛更新了資料，可點此重新載入</button>
      ${hintsHtml}
      <div class="section-card">
        <h4>
          <span>一鍵複製標準化 LINE 訊息（先取號再貼群組）</span>
          <div style="display:flex;gap:6px;">
            <button class="btn btn-sm btn-primary" id="btnDrawerCopyLine">複製 LINE 文字</button>
            <button class="btn btn-sm btn-secondary" id="btnDrawerPushRemind">單向推播預覽</button>
            ${
              o.status === "changed_notify" && !o.has_pending_handoff
                ? `<button class="btn btn-sm btn-success" id="btnMarkNotified">標記已通知最新版</button>`
                : ""
            }
          </div>
        </h4>
        <pre class="line-preview">${esc(o.line_text)}</pre>
      </div>

      ${lineRepliesHtml}

      <div class="section-card">
        <h4>派車前自動核對</h4>
        <div class="guardrail-list">${grHtml}</div>
      </div>

      ${verifySection}

      <div class="section-card">
        <h4>
          <span>多車拆分 ／ 跨日回程 ／ 兩階段換車交接</span>
          ${
            !closed
              ? `<button class="btn btn-sm btn-success" id="btnCompleteOrder">母單結案（須全數車次完成）</button>`
              : `<span class="badge ${o.status === "cancelled" ? "badge-red" : "badge-green"}">${o.status === "cancelled" ? "LINE 上已取消，內容與車次已鎖定" : "已結案，內容與車次已鎖定"}</span>`
          }
        </h4>
        ${tripsHtml}
        <form id="addTripForm" class="form-grid ${closed ? "hidden" : ""}" style="margin-top:10px;padding-top:10px;border-top:1px dashed #cbd5e1;">
          <div class="field">
            <label>去程／回程</label>
            <select id="tLegType" class="input">
              <option value="outbound">去程拆分車次</option>
              <option value="return">跨日回程車次</option>
            </select>
          </div>
          <div class="field">
            <label>車型</label>
            <input id="tTruckType" class="input" value="17T 中車" />
          </div>
          <div class="field">
            <label>車隊別</label>
            <select id="tFleetType" class="input">
              <option value="大車">大車</option>
              <option value="小車">小車</option>
              <option value="跨隊支援">跨隊支援</option>
            </select>
          </div>
          <div class="field">
            <label>實際執行車隊</label>
            <select id="tExecutingFleet" class="input">
              <option value="大車">大車</option><option value="小車">小車</option><option value="">待確認</option>
            </select>
          </div>
          <div class="field">
            <label>車次日期</label>
            <input type="date" id="tTripDate" class="input" value="${esc(o.ship_date || "")}" />
          </div>
          <div class="field">
            <label>司機（可先留空待派）</label>
            <input id="tDriver" class="input" placeholder="例如：甲司機" />
          </div>
          <div class="field">
            <label>載運說明</label>
            <input id="tLoadNote" class="input" placeholder="例如：第二批 8板 / 空板返倉" />
          </div>
          <div class="field-full" style="text-align:right;">
            <button type="submit" class="btn btn-sm btn-primary">＋ 新增車次</button>
          </div>
        </form>
      </div>

      ${o.attachment_id ? `<details class="section-card cargo-photo">
        <summary>查看貨物照片</summary>
        <img src="/api/attachments/${o.attachment_id}" alt="上傳的貨物照片" loading="lazy" />
        <a class="btn btn-outline" href="/api/attachments/${o.attachment_id}?download=true" download>下載原始照片</a>
      </details>` : ""}

      <div class="section-card">
        <h4>貨物明細（表頭總重：${esc(o.stated_weight ?? "-")} kg｜明細加總：${esc(o.computed_weight ?? "-")} kg）</h4>
        ${itemsSummary}
      </div>

      <div class="section-card ${closed ? "hidden" : ""}">
        <h4>
          <span>編輯訂單（第 ${state.editBaseVersion} 版，儲存前會確認有無他人修改）</span>
          <button class="btn btn-sm btn-outline hidden" data-demo-only id="btnSimulateConflict" type="button">測試多人同時改單衝突</button>
        </h4>
        <form id="editOrderForm" class="form-grid">
          <div class="field"><label>客戶</label><input id="eCustomer" class="input" value="${esc(o.customer)}" /></div>
          <div class="field"><label>板數／箱數</label><input id="ePalletText" class="input" value="${esc(o.pallet_text)}" /></div>
          <div class="field"><label>起點</label><input id="eOrigin" class="input" value="${esc(o.origin)}" /></div>
          <div class="field"><label>迄點</label><input id="eDestination" class="input" value="${esc(o.destination)}" /></div>
          <div class="field"><label>出車日</label><input type="date" id="eShipDate" class="input" value="${esc(o.ship_date || "")}" /></div>
          <div class="field"><label>原文日期</label><input id="eDateText" class="input" value="${esc(o.date_text)}" /></div>
          <div class="field"><label>表頭總重 (kg)</label><input type="number" step="0.1" id="eStatedWeight" class="input" value="${esc(o.stated_weight ?? "")}" /></div>
          <div class="field"><label>總件數</label><input type="number" step="any" id="eStatedPieces" class="input" value="${esc(o.stated_pieces ?? "")}" /></div>
          <div class="field"><label>回程日</label><input type="date" id="eReturnDate" class="input" value="${esc(o.return_date || "")}" /></div>
          <div class="field field-full"><label>備註</label><input id="eNote" class="input" value="${esc(o.note)}" /></div>
          <div class="field-full">
            <div class="items-header"><label>貨物明細列（品名／數量／單位／重量／板箱文字）</label>
              <button type="button" id="btnAddEditItem" class="btn btn-sm btn-secondary">＋ 新增明細列</button></div>
            <div id="editItemsContainer" class="items-editor"></div>
          </div>
          <div class="field-full" style="text-align:right;">
            <button type="submit" class="btn btn-primary">儲存修改（帶入版本 v${state.editBaseVersion}）</button>
          </div>
        </form>
      </div>

      <div class="section-card">
        <h4>操作紀錄</h4>
        <div class="audit-list">${auditsHtml || '<span class="muted">尚無紀錄</span>'}</div>
      </div>
    `;

    renderEditItems();
    applyDemoVisibility();
    bindDrawerEvents(o);
  }

  function renderEditItems() {
    const box = $("editItemsContainer");
    box.innerHTML = state.editItems.map((it, idx) => `<div class="item-row">
      ${[["name", "品名"], ["quantity", "數量"], ["unit", "單位"], ["weight_kg", "重量（公斤）"], ["pallet_text", "板箱文字"]].map(([field, label]) =>
        `<input class="input" aria-label="${label}" placeholder="${label}" data-idx="${idx}" data-field="${field}" ${["quantity", "weight_kg"].includes(field) ? 'type="number" step="any"' : ''} value="${esc(it[field] ?? "")}" />`).join("")}
      <button type="button" class="btn btn-sm btn-ghost" data-delete="${idx}" aria-label="刪除明細列">刪除</button>
    </div>`).join("") || '<p class="muted">尚無貨物明細，可按「新增明細列」補上。</p>';
    box.querySelectorAll("input").forEach((input) => input.addEventListener("input", () => {
      state.editItems[Number(input.dataset.idx)][input.dataset.field] = input.type === "number" ? (input.value === "" ? null : Number(input.value)) : input.value;
    }));
    box.querySelectorAll("[data-delete]").forEach((button) => button.addEventListener("click", () => {
      state.editItems.splice(Number(button.dataset.delete), 1);
      renderEditItems();
    }));
  }

  function bindDrawerEvents(o) {
    $("drawerSyncNotice").addEventListener("click", () => openOrder(o.id).catch((e) => toast(e.message, true)));
    $("btnAddEditItem").addEventListener("click", () => {
      state.editItems.push({ name: "", quantity: null, unit: "板", weight_kg: null, pallet_text: "", note: "" });
      renderEditItems();
    });
    $("btnDrawerCopyLine")?.addEventListener("click", () => copyText(o.line_text));

    onBusy($("btnDrawerPushRemind"), "click", async () => {
      try {
        const log = await sendJson("/api/push/remind", { order_id: o.id, dry_run: true });
        toast(`已產生 LINE 提醒預覽（${pushLabels[log.status] || "待確認"}）並留存紀錄！`);
        await openOrder(o.id, { keep: DRAWER_INPUTS });
      } catch (e) {
        toast(e.message, true);
      }
    });

    // 已讀只清提示、不改版本，所以不走版本鎖流程，也保留抽屜內尚未送出的輸入。
    onBusy($("btnClearLineReplies"), "click", async () => {
      await sendJson(`/api/orders/${o.id}/clear-line-replies`, {});
      toast("已讀 LINE 回覆");
      await refreshAfterAction(o.id, { keep: DRAWER_INPUTS });
    });

    onBusy($("btnMarkNotified"), "click", () =>
      runOrderAction(
        o,
        () => sendJson(`/api/orders/${o.id}/notified`, { version: o.version }),
        "已標記通知最新版！"
      )
    );

    onBusy($("btnVerifyOrder"), "click", () => {
      const note = $("verifyNoteInput")?.value || "";
      return runOrderAction(
        o,
        () => sendJson(`/api/orders/${o.id}/verify`, { version: o.version, resolution_note: note }),
        "已完成人工核對！"
      );
    });

    onBusy($("btnCompleteOrder"), "click", () =>
      runOrderAction(
        o,
        () => sendJson(`/api/orders/${o.id}/complete`, { version: o.version }),
        "全數車次完成，母單已正式結案！"
      )
    );

    onBusy($("addTripForm"), "submit", (ev) => {
      ev.preventDefault();
      const trip = {
        version: o.version,
        leg_type: $("tLegType").value,
        truck_type: $("tTruckType").value,
        fleet_type: $("tFleetType").value,
        executing_fleet: $("tExecutingFleet").value,
        trip_date: $("tTripDate").value || null,
        driver: $("tDriver").value,
        load_note: $("tLoadNote").value,
      };
      return runOrderAction(o, () => sendJson(`/api/orders/${o.id}/trips`, trip), "已新增車次！");
    });

    onBusy($("editOrderForm"), "submit", async (ev) => {
      ev.preventDefault();
      await submitOrderEdit(o.id, state.editBaseVersion);
    });

    onBusy($("btnSimulateConflict"), "click", async () => {
      await submitOrderEdit(o.id, Math.max(0, o.version - 1));
    });

    $("drawerContent").querySelectorAll("[data-action]").forEach((btn) => {
      onBusy(btn, "click", () => {
        const act = btn.dataset.action;
        const tripId = Number(btn.dataset.tripId);
        const tripUrl = `/api/trips/${tripId}`;
        const version = o.version;

        if (act === "assign-driver") {
          const driver = $(`drvInput-${tripId}`)?.value.trim();
          if (!driver) return toast("請先輸入司機姓名", true);
          return runOrderAction(
            o,
            () => sendJson(tripUrl, { version, driver }, "PATCH"),
            `已指派司機「${driver}」！`
          );
        }
        if (act === "trip-date") {
          const tripDate = $(`tripDate-${tripId}`)?.value;
          if (!tripDate) return toast("請先選擇車次日期", true);
          return runOrderAction(
            o,
            () => sendJson(tripUrl, { version, trip_date: tripDate }, "PATCH"),
            "已更新車次日期！"
          );
        }
        if (act === "trip-status") {
          return runOrderAction(
            o,
            () => sendJson(tripUrl, { version, status: btn.dataset.status }, "PATCH"),
            "已更新車次狀態！"
          );
        }
        if (act === "trip-fleet") {
          return runOrderAction(o, () => sendJson(tripUrl, { version, executing_fleet: $(`tripFleet-${tripId}`).value }, "PATCH"), "已更新執行車隊！");
        }
        if (act === "start-handoff") {
          const standby = window.prompt("請輸入接手待命的新司機姓名（原司機未確認取消前將鎖定禁止出車）：", "");
          if (!standby) return undefined;
          const body = { version, standby_driver: standby, reason: "現場臨時換車調度" };
          return runOrderAction(
            o,
            () => sendJson(`${tripUrl}/handoff/initiate`, body),
            `已進入兩階段換車鎖定：待原司機確認取消後才放行 ${standby}`
          );
        }
        if (act === "test-release") {
          return runOrderAction(
            o,
            () => sendJson(`${tripUrl}/handoff/release`, { version }),
            "此車次目前沒有換車鎖定"
          );
        }
        if (act === "line-reassign") {
          const choice = btn.dataset.choice;
          return runOrderAction(
            o,
            () => sendJson(`${tripUrl}/line-reassign`, { version, choice }),
            choice === "reassign" ? "已改派：原司機那一趟換成新司機，記得通知原司機" : "已確認是加車，兩趟都保留"
          );
        }
        if (act === "confirm-cancel-ack") {
          const trip = o.trips.find((t) => t.id === tripId);
          const body = {
            version,
            expected_previous_driver: trip.driver,
            expected_standby_driver: trip.standby_driver,
            note: "原司機已電話／LINE 回覆取消確認",
          };
          return runOrderAction(
            o,
            () => sendJson(`${tripUrl}/handoff/confirm-cancel-ack`, body),
            "已登錄原司機取消確認，請查看新司機的派車狀態。"
          );
        }
        return undefined;
      });
    });
  }

  async function submitOrderEdit(orderId, sendVersion) {
    const draft = {
      version: sendVersion,
      customer: $("eCustomer").value,
      origin: $("eOrigin").value,
      destination: $("eDestination").value,
      ship_date: $("eShipDate").value || null,
      return_date: $("eReturnDate").value || null,
      date_text: $("eDateText").value,
      stated_weight: $("eStatedWeight").value ? Number($("eStatedWeight").value) : null,
      stated_pieces: $("eStatedPieces").value === "" ? null : Number($("eStatedPieces").value),
      items: state.editItems.map((i) => ({ ...i })),
      pallet_text: $("ePalletText").value,
      note: $("eNote").value,
      actor: actor(),
    };
    try {
      await api(`/api/orders/${orderId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(draft),
      });
    } catch (e) {
      handleEditError(orderId, draft, e);
      return;
    }
    toast("訂單已更新並升級版本！");
    await refreshAfterAction(orderId);
  }

  // 第一次儲存與「覆寫到最新版」共用：再次衝突時會換上更新的最新版，草稿仍完整保留。
  function handleEditError(orderId, draft, e) {
    if (e.status !== 409 || e.code !== "VERSION_CONFLICT" || !e.latest) {
      toast(e.message, true);
      return;
    }
    state.pendingConflict = { orderId, draft, latest: e.latest };
    $("conflictMessage").textContent = e.message;
    const summarize = (order) => ({
      客戶: order.customer,
      路線: `${order.origin} → ${order.destination}`,
      出車日: order.ship_date,
      回程日: order.return_date,
      表頭總重: order.stated_weight,
      總件數: order.stated_pieces,
      貨物明細: (order.items || []).map((i) => ({ 品名: i.name, 數量: i.quantity, 單位: i.unit, 重量: i.weight_kg, 板箱文字: i.pallet_text, 備註: i.note })),
      板箱: order.pallet_text,
      備註: order.note,
    });
    $("conflictDraftPre").textContent = JSON.stringify(summarize(draft), null, 2);
    $("conflictLatestPre").textContent = JSON.stringify(
      { 版本: `v${e.latest.version}`, ...summarize(e.latest) },
      null,
      2
    );
    $("conflictModal").classList.remove("hidden");
  }

  // ---------------------------------------------------------------- Intake Modal
  function renderDraftItems() {
    const box = $("draftItemsContainer");
    if (!state.draftItems.length) {
      box.innerHTML = `<div class="muted">（選填）若新增明細列，系統將自動加總重量比對客戶表頭總重。</div>`;
      return;
    }
    box.innerHTML = state.draftItems
      .map(
        (it, idx) => `<div class="item-row">
          <input class="input" data-idx="${idx}" data-field="name" placeholder="品名" value="${esc(it.name || "")}" />
          <input class="input" type="number" step="0.1" data-idx="${idx}" data-field="quantity" placeholder="數量" value="${esc(it.quantity ?? "")}" />
          <input class="input" data-idx="${idx}" data-field="unit" placeholder="單位" value="${esc(it.unit || "")}" />
          <input class="input" type="number" step="0.1" data-idx="${idx}" data-field="weight_kg" placeholder="重量kg" value="${esc(it.weight_kg ?? "")}" />
          <input class="input" data-idx="${idx}" data-field="pallet_text" placeholder="板/箱" value="${esc(it.pallet_text || "")}" />
          <button type="button" class="btn btn-sm btn-ghost" data-del-item="${idx}">✕</button>
        </div>`
      )
      .join("");

    box.querySelectorAll("input[data-idx]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const i = Number(inp.dataset.idx);
        const f = inp.dataset.field;
        state.draftItems[i][f] = inp.type === "number" ? (inp.value === "" ? null : Number(inp.value)) : inp.value;
      });
    });
    box.querySelectorAll("[data-del-item]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.draftItems.splice(Number(btn.dataset.delItem), 1);
        renderDraftItems();
      });
    });
  }

  function applyParsedDraft(res) {
    const d = res.draft || {};
    $("fCustomer").value = d.customer || "";
    $("fOrigin").value = d.origin || "";
    $("fDestination").value = d.destination || "";
    $("fShipDate").value = d.ship_date || "";
    $("fReturnDate").value = d.return_date || "";
    $("fDateText").value = d.date_text || "";
    $("fFleetType").value = ["大車", "小車", "跨隊支援"].includes(d.fleet_type) ? d.fleet_type : "未指定";
    $("fStatedWeight").value = d.stated_weight ?? "";
    $("fStatedPieces").value = d.stated_pieces ?? "";
    $("fPalletText").value = d.pallet_text || "";
    $("fNote").value = d.note || "";
    $("fSource").value = d.source || "manual";
    $("fAttachmentId").value = d.attachment_id ?? "";
    // 建單時的原始訊息取自這一欄；Excel／圖片解析後也要同步，才不會存到上一張單的文字。
    $("intakeRawText").value = d.source_text || "";
    state.draftItems = (d.items || []).map((x) => ({ ...x }));
    renderDraftItems();

    const banner = $("parseBanner");
    banner.textContent = res.ai_status === "offline" ? "已保留原始內容，請核對並補齊下方欄位。" : "已整理草稿並自動核對，請確認下方欄位。";
    banner.classList.remove("hidden");

    const preview = $("intakeGuardrailsPreview");
    const grs = d.guardrails || [];
    if (grs.length) {
      preview.innerHTML = grs
        .map(
          (g) =>
            `<div class="gr-item ${g.level === "red" ? "gr-red" : "gr-yellow"}"><strong>${
              g.level === "red" ? "⛔ 預警紅燈" : "⚠️ 預警黃燈"
            }｜${esc(g.title)}：</strong><span>${esc(g.message)}</span></div>`
        )
        .join("");
      preview.classList.remove("hidden");
    } else {
      preview.classList.add("hidden");
    }
  }

  // ---------------------------------------------------------------- Snapshots & Push Modals
  async function openSnapshotsModal() {
    const res = await api("/api/snapshots");
    const snaps = res.snapshots || [];
    const body = $("snapshotModalBody");
    if (!snaps.length) {
      body.innerHTML = `<p class="muted">尚未拍攝任何 16:30 收單快照。</p>`;
    } else {
      body.innerHTML = snaps
        .map((s) => {
          const added = s.diff?.added_after_1630 || [];
          const mod = s.diff?.modified_after_1630 || [];
          return `<div class="section-card" style="margin-bottom:10px;">
            <h4>
              <span>📸 ${esc(s.business_date)} 第 ${s.seq} 次快照（${esc(s.captured_at)}｜${esc(s.captured_by)}）</span>
              <span class="badge badge-purple">事後異動 ${s.diff?.total_post_1630_changes ?? 0} 單</span>
            </h4>
            <p class="muted">快照當時：${s.order_count} 單 / ${s.trip_count} 車次</p>
            ${
              added.length
                ? `<div style="margin-top:6px;"><strong>16:30 後新增：</strong>${added
                    .map((a) => `${esc(a.order_no)} ${esc(a.customer)}`)
                    .join("、")}</div>`
                : ""
            }
            ${
              mod.length
                ? `<div style="margin-top:6px;"><strong>16:30 後改單：</strong>${mod
                    .map(
                      (m) =>
                        `${esc(m.order_no)} ${esc(m.customer)}（v${m.snapshot_version} ➔ v${m.current_version}）`
                    )
                    .join("、")}</div>`
                : ""
            }
          </div>`;
        })
        .join("");
    }
    $("snapshotModal").classList.remove("hidden");
  }

  async function openPushLogsModal() {
    const res = await api("/api/push/logs");
    const logs = res.logs || [];
    $("pushModalBody").innerHTML = logs.length
      ? logs
          .map(
            (l) => `<div class="section-card" style="margin-bottom:10px;">
              <h4><span>${esc(l.order_no)} v${l.version}｜${esc(l.created_at)}</span><span class="badge badge-blue">${esc(pushLabels[l.status] || "待確認")}</span></h4>
              <p class="muted">${esc(l.detail)}</p>
              <pre class="line-preview">${esc(l.message)}</pre>
            </div>`
          )
          .join("")
      : `<p class="muted">尚無推播紀錄。可點開任一張訂單按下「單向推播預覽」測試。</p>`;
    $("pushModal").classList.remove("hidden");
  }

  // ---------------------------------------------------------------- 未派清單、司機面板、AI 失敗工作
  const countGroups = (groups) => Object.values(groups || {}).reduce((sum, rows) => sum + rows.length, 0);
  const shortStamp = (iso) => String(iso || "").replace("T", " ").slice(0, 16);

  // 看板頂部的小提示（未派幾趟、幾位司機等著點「完成哪一趟」）。抓不到不影響主看板，所以這裡不丟錯誤。
  async function loadSideSummaries() {
    const [counts, board] = await Promise.all([
      Promise.all(Object.keys(UNASSIGNED_CHIPS).map((range) =>
        api(`/api/unassigned?range=${range}`).then((res) => countGroups(res.groups)).catch(() => null))),
      api("/api/drivers/board").then((res) => res.drivers || []).catch(() => null),
    ]);
    return { counts: Object.fromEntries(Object.keys(UNASSIGNED_CHIPS).map((range, i) => [range, counts[i]])), drivers: board };
  }

  function renderSideSummaries(side) {
    for (const [range, id] of Object.entries(UNASSIGNED_CHIPS)) {
      const n = side.counts[range];
      $(id).textContent = n ?? "-";
      $(id).parentElement.classList.toggle("has-unassigned", n > 0);
    }
    if (side.drivers) renderDriversButton(side.drivers);
  }

  function renderDriversButton(drivers) {
    const waiting = drivers.filter((d) => d.needs_pick).length;
    $("driversPickCount").textContent = waiting;
    $("driversPickCount").classList.toggle("hidden", !(waiting > 0));
    $("btnOpenDrivers").title = waiting > 0 ? `${waiting} 位司機回報結束，等著點選完成哪一趟` : "司機今天幾趟、最後回報空車的時間";
  }

  function refreshOpenPanels() {
    const isOpen = (id) => !$(id).classList.contains("hidden");
    const jobs = [];
    if (isOpen("unassignedDrawer")) jobs.push(loadUnassigned());
    if (isOpen("driversModal")) jobs.push(loadDrivers());
    if (isOpen("aiErrorsModal")) jobs.push(loadAiErrors());
    if (isOpen("adminModal")) jobs.push(loadAdminTab(visibleAdminTab()));
    return Promise.allSettled(jobs);
  }

  // ---- 未派清單
  async function openUnassigned(range) {
    state.unassignedRange = range;
    document.querySelectorAll("#unassignedDrawer [data-unassigned-range]").forEach((b) =>
      b.classList.toggle("active", b.dataset.unassignedRange === range));
    $("unassignedDrawer").classList.remove("hidden");
    $("unassignedBody").innerHTML = `<p class="muted">讀取中…</p>`;
    await loadUnassigned();
  }

  function unassignedWhen(row) {
    const day = /^\d{4}-\d{2}-\d{2}$/.test(row.ship_date || "") ? row.ship_date.slice(5).replace("-", "/") : row.ship_date || "日期不明";
    return [day, row.pickup_time].filter(Boolean).join(" ");
  }

  function renderUnassignedRow(row) {
    const route = row.origin || row.destination ? `${row.origin || "？"} → ${row.destination || "？"}` : row.quantity_text;
    return `<button type="button" class="unassigned-row" data-order-id="${esc(row.order_id)}">
      <span class="unassigned-row-top">
        <strong>${esc(row.order_no)}</strong>
        ${row.trip_seq && row.trip_count > 1 ? `<span>第 ${esc(row.trip_seq)} 趟</span>` : ""}
        <span class="muted">${esc(unassignedWhen(row))}</span>
        ${row.urgent ? `<span class="badge badge-red">急單</span>` : ""}
        ${row.missing_fields ? `<span class="badge badge-yellow">缺${esc(row.missing_fields)}</span>` : ""}
      </span>
      <span class="unassigned-row-customer">${esc(row.customer || "（未填客戶）")}</span>
      ${route ? `<span class="muted">${esc(route)}</span>` : ""}
    </button>`;
  }

  async function loadUnassigned() {
    const sequence = ++state.unassignedSequence;
    const res = await api(`/api/unassigned?range=${encodeURIComponent(state.unassignedRange)}`);
    if (sequence !== state.unassignedSequence) return;
    $("unassignedLabel").textContent = `${res.label}｜共 ${countGroups(res.groups)} 趟`;
    $("unassignedBody").innerHTML = Object.entries(res.groups || {})
      .map(([title, rows]) => `<section class="unassigned-group">
        <h4><span>${esc(title)}</span><span class="col-count">${rows.length}</span></h4>
        ${rows.length ? rows.map(renderUnassignedRow).join("") : `<p class="muted">沒有</p>`}
      </section>`)
      .join("");
  }

  // ---- 司機面板
  function reportTime(iso) {
    if (!iso) return "";
    const day = iso.slice(0, 10);
    return `${day === taipeiToday() ? "今天" : day.slice(5).replace("-", "/")} ${iso.slice(11, 16)}`;
  }

  function driverTripLabel(t) {
    return [t.order_no, t.customer, t.destination ? `→ ${t.destination}` : ""].filter(Boolean).join(" ");
  }

  function renderDriverCard(d) {
    const open = d.open_trips || [];
    const report = d.last_empty_at
      ? `最後回報：${esc(reportTime(d.last_empty_at))}${d.last_report_text ? `「${esc(d.last_report_text)}」` : ""}`
      : "還沒回報過空車";
    let tripsHtml = "";
    if (d.needs_pick) {
      tripsHtml = `<div class="driver-pick" role="group" aria-label="${esc(d.name)} 手上的車次">
        <strong>司機 ${esc(d.name)} 回報結束，請點選完成哪一趟</strong>
        ${open.map((t) => `<div class="driver-pick-row">
          <button type="button" class="link-btn" data-order-id="${esc(t.order_id)}" title="開啟這張單">${esc(driverTripLabel(t))}</button>
          <button type="button" class="btn btn-sm btn-success" data-complete-trip="${esc(t.trip_id)}">完成</button>
        </div>`).join("")}
      </div>`;
    } else if (open.length) {
      tripsHtml = `<div class="muted driver-open">手上還有 ${open.length} 趟：${open.map((t) =>
        `<button type="button" class="link-btn" data-order-id="${esc(t.order_id)}">${esc(driverTripLabel(t))}</button>`).join("、")}</div>`;
    }
    return `<div class="driver-card ${d.needs_pick ? "needs-pick" : ""}">
      <div class="driver-head">
        <strong>${esc(d.name)}</strong>
        ${d.fleet ? `<span class="badge">${esc(d.fleet)}</span>` : ""}
        ${d.area ? `<span class="muted">${esc(d.area)}</span>` : ""}
        <span class="driver-trips">今天 ${esc(d.trips_today)} 趟</span>
      </div>
      <div class="muted">${report}</div>
      ${tripsHtml}
    </div>`;
  }

  async function loadDrivers() {
    const sequence = ++state.driversSequence;
    const res = await api("/api/drivers/board");
    if (sequence !== state.driversSequence) return;
    const list = res.drivers || [];
    renderDriversButton(list);
    $("driversBody").innerHTML = list.length
      ? list.map(renderDriverCard).join("")
      : `<p class="muted">目前沒有司機。司機第一次在大車、小車群組出現時，會自動建檔。</p>`;
  }

  async function openDrivers() {
    $("driversModal").classList.remove("hidden");
    $("driversBody").innerHTML = `<p class="muted">讀取中…</p>`;
    await loadDrivers();
  }

  // ---- AI 失敗的工作
  function renderAiJob(job) {
    return `<div class="section-card ai-job">
      <h4>
        <span>#${esc(job.id)}｜${esc(aiJobTypeLabels[job.type] || job.type)}${job.group_role ? `｜${esc(lineRoleLabels[job.group_role] || job.group_role)}群` : ""}</span>
        <button type="button" class="btn btn-sm btn-primary" data-ai-retry="${esc(job.id)}">重試</button>
      </h4>
      <div class="muted">失敗 ${esc(job.attempts)} 次｜${esc(shortStamp(job.finished_at || job.created_at))}</div>
      <div class="line-event-text ai-job-text">${esc(job.text)}</div>
      ${job.error ? `<div class="ai-job-error">${esc(job.error)}</div>` : ""}
    </div>`;
  }

  async function loadAiErrors() {
    const sequence = ++state.aiErrorsSequence;
    const res = await api("/api/ai/jobs?status=error&limit=100");
    if (sequence !== state.aiErrorsSequence) return;
    const jobs = res.jobs || [];
    $("aiErrorsBody").innerHTML = jobs.length ? jobs.map(renderAiJob).join("") : `<p class="muted">目前沒有失敗的 AI 工作 👍</p>`;
  }

  async function openAiErrors() {
    $("aiErrorsModal").classList.remove("hidden");
    $("aiErrorsBody").innerHTML = `<p class="muted">讀取中…</p>`;
    await loadAiErrors();
  }

  async function retryAiJob(jobId) {
    try {
      await api(`/api/ai/jobs/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
      toast("已重新排進 AI 佇列");
    } finally {
      // 失敗（例如同事已經按過重試，409）時也重抓，畫面才不會停在過期的清單。
      await Promise.allSettled([loadAiErrors(), loadBoard()]);
    }
  }

  // ---------------------------------------------------------------- 我是誰（操作員）
  // 瀏覽器可能擋掉 localStorage（隱私模式、被停用），讀寫都包 try/catch：讀不到當作沒選過，存不了只在這次開著的期間有效。
  function readStoredActor() {
    try { return (localStorage.getItem(ACTOR_KEY) || "").trim() || null; }
    catch { return null; }
  }

  function storeActor(name) {
    try { localStorage.setItem(ACTOR_KEY, name); return true; }
    catch { return false; }
  }

  const renderActorName = () => { $("actorName").textContent = actor(); };

  // 選「其他（自己輸入）」才顯示文字框。
  function syncActorOther() {
    const other = document.querySelector('input[name="actorChoice"]:checked')?.value === ACTOR_OTHER;
    $("actorOtherInput").classList.toggle("hidden", !other);
    if (other) $("actorOtherInput").focus();
  }

  function openActorPicker() {
    const current = actor();
    const known = ACTOR_CHOICES.includes(current);
    $("actorOptions").innerHTML = [...ACTOR_CHOICES, ACTOR_OTHER]
      .map((name) => {
        const checked = name === ACTOR_OTHER ? !known : name === current;
        return `<label class="actor-option"><input type="radio" name="actorChoice" value="${esc(name)}" ${checked ? "checked" : ""} /><span>${esc(name)}</span></label>`;
      })
      .join("");
    $("actorOtherInput").value = known ? "" : current;
    $("actorModal").classList.remove("hidden");
    syncActorOther();
  }

  function saveActorChoice() {
    const picked = document.querySelector('input[name="actorChoice"]:checked')?.value;
    const name = (picked === ACTOR_OTHER ? $("actorOtherInput").value : picked || "").trim();
    if (!name) return toast("請輸入你的名字", true);
    state.actor = name;
    const stored = storeActor(name);
    renderActorName();
    $("actorModal").classList.add("hidden");
    return toast(stored ? `目前操作員：${name}` : `目前操作員：${name}（這個瀏覽器存不下選擇，下次打開要再選一次）`);
  }

  // ---------------------------------------------------------------- 設定與管理：設定、司機管理、AI 正確率
  // 四個用下拉選單的設定與可選的值（跟後端 settings._CHOICES 一致）；其他設定用文字框。
  const SETTING_CHOICES = {
    核對模式: ["人工核對", "自動放行"],
    LINE發話: ["開啟", "關閉"],
    華碩建單來源: ["Excel", "文字"],
    華碩日期順延: ["是", "否"],
  };
  const LINE_SPEAK_KEY = "LINE發話";
  const LINE_SPEAK_CONFIRM = "打開後機器人會真的在 LINE 群組回話和推播，確定？";
  const DRIVER_FLEETS = ["大車", "小車"]; // 車隊下拉選單；後端不檢查內容，系統裡實際用的就是這兩個（再加「未指定」＝空白）

  const ADMIN_LOADERS = {
    adminTabSettings: () => loadSettings(),
    adminTabDrivers: () => loadDriversAdmin(),
    adminTabAccuracy: () => loadAccuracy(),
  };
  const visibleAdminTab = () => document.querySelector("#adminModal .tab-panel:not(.hidden)")?.id;
  const loadAdminTab = (tabId) => (ADMIN_LOADERS[tabId] ? ADMIN_LOADERS[tabId]() : Promise.resolve());
  // 有輸入框改了還沒存的時候，背景同步不重畫，免得打到一半被清掉。
  const hasUnsavedInputs = (selector) => Object.keys(captureInputs(selector)).length > 0;

  // ---- 設定
  function settingInput(item, idx) {
    const choices = SETTING_CHOICES[item.key];
    const attrs = `id="setting-${idx}" class="input" data-setting-key="${esc(item.key)}"`;
    if (!choices) return `<input ${attrs} value="${esc(item.value)}" />`;
    // 資料庫裡的值不在選項內（手動改過）時也列出來，免得存檔時被默默換成第一個選項。
    const options = choices.includes(item.value) ? choices : [item.value, ...choices];
    return `<select ${attrs} data-prev="${esc(item.value)}">${options
      .map((v) => `<option value="${esc(v)}" ${v === item.value ? "selected" : ""}>${esc(v)}</option>`)
      .join("")}</select>`;
  }

  function renderSettings(items) {
    state.settings = items;
    $("settingsBody").innerHTML = items
      .map((item, idx) => `<div class="setting-row">
        <div>
          <label class="setting-name" for="setting-${idx}">${esc(item.key)}</label>
          <p class="muted setting-desc">${esc(item.description)}</p>
        </div>
        <div>${settingInput(item, idx)}</div>
      </div>`)
      .join("");
  }

  async function loadSettings() {
    const sequence = ++state.settingsSequence;
    const res = await api("/api/settings");
    if (sequence !== state.settingsSequence) return;
    if (hasUnsavedInputs("#settingsBody input, #settingsBody select")) return;
    renderSettings(res.settings || []);
  }

  async function saveSettings() {
    const before = new Map(state.settings.map((item) => [item.key, item.value]));
    const values = {};
    document.querySelectorAll("#settingsBody [data-setting-key]").forEach((el) => {
      if (el.value.trim() !== before.get(el.dataset.settingKey)) values[el.dataset.settingKey] = el.value.trim();
    });
    if (!Object.keys(values).length) return toast("沒有要儲存的變更");
    const res = await sendJson("/api/settings", { values }, "PUT");
    // 存成功了：改用伺服器回的值重畫（會是存檔後整理過的樣子），也讓還在路上的舊讀取作廢。
    ++state.settingsSequence;
    renderSettings(res.settings || []);
    return toast("設定已儲存");
  }

  // 「LINE發話」切到開啟之前要再確認一次；取消就退回原來的值，什麼都不會存。
  function confirmLineSpeak(select) {
    if (select.value === "開啟" && !window.confirm(LINE_SPEAK_CONFIRM)) select.value = select.dataset.prev;
    select.dataset.prev = select.value;
  }

  // ---- 司機管理
  const driverFleetOptions = (current) =>
    ["", ...DRIVER_FLEETS, ...(current && !DRIVER_FLEETS.includes(current) ? [current] : [])]
      .map((fleet) => `<option value="${esc(fleet)}" ${fleet === current ? "selected" : ""}>${esc(fleet || "未指定")}</option>`)
      .join("");

  function renderDriverRow(d) {
    const id = esc(d.id);
    return `<tr data-driver-id="${id}" class="${d.active ? "" : "driver-inactive"}">
      <td data-label="姓名"><input class="input" id="drvName-${id}" aria-label="姓名" value="${esc(d.name)}" /></td>
      <td data-label="別名"><input class="input" id="drvAliases-${id}" aria-label="別名" placeholder="逗號分開" value="${esc(d.aliases)}" /></td>
      <td data-label="LINE 使用者ID"><input class="input" id="drvUser-${id}" aria-label="LINE 使用者ID" value="${esc(d.line_user_id)}" /></td>
      <td data-label="車隊"><select class="input" id="drvFleet-${id}" aria-label="車隊">${driverFleetOptions(d.fleet)}</select></td>
      <td data-label="常跑區域"><input class="input" id="drvArea-${id}" aria-label="常跑區域" value="${esc(d.area)}" /></td>
      <td data-label="啟用"><input type="checkbox" id="drvActive-${id}" aria-label="啟用" ${d.active ? "checked" : ""} /></td>
      <td class="driver-save"><button class="btn btn-sm btn-primary" type="button" data-driver-save="${id}">儲存</button></td>
    </tr>`;
  }

  function renderDriversAdmin(list) {
    state.driversAdmin = new Map(list.map((d) => [d.id, d]));
    $("driversAdminBody").innerHTML = list.length
      ? `<table class="driver-table">
          <thead><tr><th>姓名</th><th>別名</th><th>LINE 使用者ID</th><th>車隊</th><th>常跑區域</th><th>啟用</th><th></th></tr></thead>
          <tbody>${list.map(renderDriverRow).join("")}</tbody>
        </table>`
      : `<p class="muted">名單還是空的。可以在上面新增，或等司機在群組第一次出現時自動建檔。</p>`;
  }

  async function loadDriversAdmin() {
    const sequence = ++state.driversAdminSequence;
    const res = await api("/api/drivers");
    if (sequence !== state.driversAdminSequence) return;
    if (hasUnsavedInputs("#driversAdminBody input, #driversAdminBody select")) return;
    renderDriversAdmin(res.drivers || []);
  }

  // 只送有改的欄位：別人剛改過的其他欄位不會被這次存檔蓋掉。
  async function saveDriver(button) {
    const id = Number(button.dataset.driverSave);
    const before = state.driversAdmin.get(id) || {};
    const now = {
      name: $(`drvName-${id}`).value.trim(),
      aliases: $(`drvAliases-${id}`).value.trim(),
      line_user_id: $(`drvUser-${id}`).value.trim(),
      fleet: $(`drvFleet-${id}`).value,
      area: $(`drvArea-${id}`).value.trim(),
      active: $(`drvActive-${id}`).checked,
    };
    const changes = Object.fromEntries(Object.entries(now).filter(([field, value]) =>
      field === "active" ? value !== Boolean(before.active) : value !== (before[field] ?? "")));
    if (!Object.keys(changes).length) return toast("這位司機沒有要儲存的變更");
    const saved = await sendJson(`/api/drivers/${id}`, changes, "PATCH");
    state.driversAdmin.set(id, saved);
    const row = button.closest("tr");
    if (row) row.outerHTML = renderDriverRow(saved); // 這一列重畫，「有沒有改過」就以存好的值為準
    return toast(`已儲存司機「${saved.name}」`);
  }

  async function createDriver() {
    const created = await sendJson("/api/drivers", {
      name: $("newDrvName").value,
      aliases: $("newDrvAliases").value,
      line_user_id: $("newDrvUser").value,
      fleet: $("newDrvFleet").value,
      area: $("newDrvArea").value,
      active: $("newDrvActive").checked,
    });
    $("driverAddForm").reset();
    toast(`已新增司機「${created.name}」`);
    const tbody = document.querySelector("#driversAdminBody tbody");
    if (tbody && hasUnsavedInputs("#driversAdminBody input, #driversAdminBody select")) {
      // 表格上還有沒存的修改：只加一列，不整張重畫。
      state.driversAdmin.set(created.id, created);
      tbody.insertAdjacentHTML("beforeend", renderDriverRow(created));
    } else {
      await loadDriversAdmin();
    }
  }

  // ---- AI 正確率
  const pctText = (pct) => (pct === null || pct === undefined ? "—" : `${pct}%`); // 沒有分母時是 null

  function renderAccuracy(res) {
    const orders = res.orders || {};
    const dispatch = res.dispatch || {};
    const fields = orders.by_field || [];
    const top = Math.max(1, ...fields.map((f) => f.count));
    $("accuracyBody").innerHTML = `
      <div class="section-card">
        <h4>AI 建單</h4>
        <p class="accuracy-headline">AI 建單 <strong>${esc(orders.reviewed ?? 0)}</strong> 張，沒改就確認 <strong>${esc(orders.unchanged ?? 0)}</strong> 張（<strong>${esc(pctText(orders.unchanged_pct))}</strong>）</p>
        <p class="muted">只算這段期間內勤核對過的 AI 單；「沒改就確認」是核對時沒有動任何欄位。</p>
      </div>
      <div class="section-card">
        <h4>欄位被改次數排行</h4>
        ${fields.length
          ? `<ol class="accuracy-rank">${fields.map((f) => `<li>
              <span class="accuracy-label">${esc(f.label)}</span>
              <span class="accuracy-bar" aria-hidden="true"><span style="width:${Math.round((f.count * 100) / top)}%"></span></span>
              <span class="accuracy-count">${esc(f.count)} 次</span>
            </li>`).join("")}</ol>`
          : `<p class="muted">${orders.reviewed ? "這段期間沒有欄位被改過。" : "這段期間還沒有核對過的 AI 單。"}</p>`}
      </div>
      <div class="section-card">
        <h4>派車配對被改正的比例</h4>
        <p class="accuracy-headline">機器人在 LINE 派車配對 <strong>${esc(dispatch.matched ?? 0)}</strong> 趟，被看板改正 <strong>${esc(dispatch.corrected ?? 0)}</strong> 趟（<strong>${esc(pctText(dispatch.corrected_pct))}</strong>）</p>
      </div>`;
  }

  async function loadAccuracy() {
    const sequence = ++state.accuracySequence;
    const res = await api(`/api/stats/ai-accuracy?days=${state.accuracyDays}`);
    if (sequence !== state.accuracySequence) return;
    renderAccuracy(res);
  }

  // ---------------------------------------------------------------- LINE 收件匣
  function relayStatusText(relay) {
    if (!relay.configured) return "⚪ 尚未連接 LINE 中繼站（可先用示範模擬體驗流程）";
    if (relay.online) return `🟢 LINE 中繼站連線中｜最後拉取 ${relay.last_pull_at || "-"}`;
    return `🔴 LINE 中繼站暫時連不上，系統會自動重試${relay.last_error ? `（${relay.last_error}）` : ""}`;
  }

  function renderLineInboxButton(count, relay) {
    const badge = $("lineInboxCount");
    if (badge) {
      badge.textContent = count;
      badge.classList.toggle("hidden", !(count > 0));
    }
    $("btnOpenLineInbox").title = relayStatusText(relay);
  }

  function lineGroupLabel(e) {
    const name = e.group_name || "未命名群組";
    return `${name}（${lineRoleLabels[e.group_role] || "忽略（僅紀錄）"}）`;
  }

  function lineEventContent(e) {
    const attachment = e.attachment_id
      ? String(e.attachment_mime || "").startsWith("image/")
        ? `<a href="/api/attachments/${e.attachment_id}" target="_blank" rel="noopener"><img class="line-thumb" src="/api/attachments/${e.attachment_id}" alt="LINE 群組圖片" loading="lazy" /></a>`
        : `<a class="btn btn-sm btn-outline" href="/api/attachments/${e.attachment_id}?download=true" download>下載附件：${esc(e.attachment_filename || "檔案")}</a>`
      : "";
    return `<div class="line-event-text">${esc(e.raw_text)}</div>${attachment}
      ${e.note ? `<div class="muted line-event-note">${esc(e.note)}</div>` : ""}`;
  }

  function renderLineEvent(e, actions) {
    return `<div class="line-event">
      <div class="line-event-head">
        <span><strong>${esc(lineGroupLabel(e))}</strong>｜${esc(lineTypeLabels[e.msg_type] || "其他")}</span>
        <span class="muted">${esc(e.received_at)}</span>
      </div>
      ${lineEventContent(e)}
      ${actions
        ? `<div class="line-event-actions">
            <button class="btn btn-sm btn-primary" type="button" data-line-action="convert" data-event-id="${esc(e.event_id)}">一鍵轉成訂單</button>
            <button class="btn btn-sm btn-ghost" type="button" data-line-action="ignore" data-event-id="${esc(e.event_id)}">忽略</button>
          </div>`
        : `<div class="line-event-actions"><span class="badge ${e.status === "reply_noted" ? "badge-line" : e.status === "converted" ? "badge-green" : e.status === "auto" ? "badge-blue" : ""}">${esc(lineStatusLabels[e.status] || e.status)}</span>
            ${e.linked_order_no ? `<span class="muted">→ ${esc(e.linked_order_no)}</span>` : ""}</div>`}
    </div>`;
  }

  function renderLineGroups(groups) {
    const box = $("lineGroupsList");
    // 正在編輯群組名稱或角色時，背景同步不重畫，避免打到一半被清掉。
    if (Object.keys(captureInputs("#lineGroupsList input, #lineGroupsList select")).length) return;
    state.lineGroups = groups;
    if (!groups.length) {
      box.innerHTML = `<p class="muted">尚未偵測到任何 LINE 群組。把機器人加入群組並有人發言後，群組就會出現在這裡。</p>`;
      return;
    }
    box.innerHTML = `<table class="line-groups-table">
      <thead><tr><th>群組名稱（自訂）</th><th>角色</th><th>訊息數</th><th>最後訊息</th><th></th></tr></thead>
      <tbody>${groups.map((g, idx) => `<tr>
        <td><input class="input" id="lineGroupName-${idx}" value="${esc(g.name)}" placeholder="例如：專車叫車群" maxlength="60" /></td>
        <td><select class="input" id="lineGroupRole-${idx}" aria-label="群組角色">
          ${Object.entries(lineRoleLabels).map(([value, label]) => `<option value="${esc(value)}" ${g.role === value ? "selected" : ""}>${esc(label)}</option>`).join("")}
        </select></td>
        <td>${esc(g.event_count ?? 0)}</td>
        <td class="muted">${esc(g.last_event_at || "-")}</td>
        <td><button class="btn btn-sm btn-primary" type="button" data-line-action="save-group" data-idx="${idx}">儲存</button></td>
      </tr>`).join("")}</tbody>
    </table>`;
  }

  async function loadLineInbox() {
    const sequence = (state.lineSequence = (state.lineSequence || 0) + 1);
    const [pending, all] = await Promise.all([
      api("/api/line/inbox?status=pending"),
      api("/api/line/inbox?status=all"),
    ]);
    if (sequence !== state.lineSequence) return;
    $("lineRelayStatus").textContent = relayStatusText(pending.relay_status || {});
    renderLineInboxButton(pending.pending_count ?? 0, pending.relay_status || {});
    const events = pending.events || [];
    $("linePendingList").innerHTML = events.length
      ? events.map((e) => renderLineEvent(e, true)).join("")
      : `<p class="muted">目前沒有待處理的 LINE 訊息。</p>`;
    const history = (all.events || []).filter((e) => e.status !== "pending").slice(0, 30);
    $("lineHistoryList").innerHTML = history.length
      ? history.map((e) => renderLineEvent(e, false)).join("")
      : `<p class="muted">尚無紀錄。</p>`;
    renderLineGroups(pending.groups || []);
  }

  // ---- 發話紀錄（機器人對 LINE 說的每一句話，包含因為「LINE發話」關閉而沒送出的）
  const OUTBOX_STATUS = {
    muted: ["只記錄", ""],
    sent: ["已送出", "badge-green"],
    failed: ["送出失敗", "badge-red"],
    stale_skipped: ["過期未送", "badge-yellow"],
    not_configured: ["沒設定，沒送", "badge-yellow"],
  };
  const OUTBOX_KINDS = { reply: "回覆", push: "推播", notify: "通知提醒對象" };
  const outboxShown = () => !$("lineTabOutbox").classList.contains("hidden");

  function renderOutboxRow(row) {
    const [label, cls] = OUTBOX_STATUS[row.status] || [row.status, ""];
    return `<div class="line-event">
      <div class="line-event-head">
        <span><span class="badge ${cls}">${esc(label)}</span> <strong>${esc(OUTBOX_KINDS[row.kind] || row.kind)}</strong>${row.target ? `<span class="muted outbox-target"> → ${esc(row.target)}</span>` : ""}</span>
        <span class="muted">${esc(shortStamp(row.created_at))}</span>
      </div>
      <div class="line-event-text">${esc(row.text)}</div>
      ${row.detail ? `<div class="muted line-event-note">${esc(row.detail)}</div>` : ""}
    </div>`;
  }

  async function loadLineOutbox() {
    const sequence = ++state.outboxSequence;
    const res = await api("/api/line/outbox");
    if (sequence !== state.outboxSequence) return;
    const rows = res.outbox || [];
    $("lineOutboxList").innerHTML = rows.length ? rows.map(renderOutboxRow).join("") : `<p class="muted">還沒有發話紀錄。</p>`;
  }

  function resetIntakeForm() {
    $("createOrderForm").reset();
    $("intakeRawText").value = "";
    $("intakeExcelFile").value = "";
    $("intakeImageFile").value = "";
    $("fShipDate").value = taipeiToday();
    $("fSource").value = "manual";
    $("fAttachmentId").value = "";
    $("fLineEventId").value = "";
    $("parseBanner").classList.add("hidden");
    $("intakeGuardrailsPreview").classList.add("hidden");
    state.draftItems = [];
    renderDraftItems();
  }

  async function convertLineEvent(eventId) {
    const res = await api(`/api/line/events/${encodeURIComponent(eventId)}/draft`, { method: "POST" });
    resetIntakeForm();
    applyParsedDraft(res);
    $("fLineEventId").value = res.line_event_id || eventId;
    $("parseBanner").textContent = `已從 LINE 收件匣帶入草稿（${res.ai_note || "請核對欄位"}）。建單後這則訊息會自動標記為已轉單。`;
    $("lineInboxModal").classList.add("hidden");
    $("intakeModal").classList.remove("hidden");
  }

  async function handleLineAction(button) {
    const action = button.dataset.lineAction;
    const eventId = button.dataset.eventId;
    if (action === "convert") return convertLineEvent(eventId);
    if (action === "ignore") {
      await sendJson(`/api/line/events/${encodeURIComponent(eventId)}/ignore`, {});
      toast("已忽略這則訊息（仍保留在最近紀錄）");
    } else if (action === "save-group") {
      const idx = Number(button.dataset.idx);
      const group = (state.lineGroups || [])[idx];
      if (!group) return undefined;
      const body = { name: $(`lineGroupName-${idx}`).value, role: $(`lineGroupRole-${idx}`).value };
      await sendJson(`/api/line/groups/${encodeURIComponent(group.group_id)}`, body, "PATCH");
      $(`lineGroupName-${idx}`).defaultValue = body.name;
      Array.from($(`lineGroupRole-${idx}`).options).forEach((o) => { o.defaultSelected = o.value === body.role; });
      toast(`已儲存群組設定：${lineRoleLabels[body.role]}`);
    } else if (action === "simulate") {
      const res = await sendJson("/api/line/simulate", { scenario: button.dataset.lineSim });
      $("lineDemoResult").textContent = res.message;
      $("lineDemoResult").classList.remove("hidden");
      toast(res.message);
    }
    await Promise.all([loadLineInbox(), loadBoard()]);
    return undefined;
  }

  // ---------------------------------------------------------------- Event Wiring
  let rosterFleet = "大車";
  async function loadRoster() {
    const sequence = ++state.rosterSequence;
    $("btnCopyRoster").disabled = true;
    $("rosterText").value = "";
    $("rosterCounts").textContent = "正在整理總表…";
    try {
      const res = await api(`/api/rosters/preview?${new URLSearchParams({ ship_date: $("rosterDate").value, fleet: rosterFleet })}`);
      if (sequence !== state.rosterSequence) return;
      const c = res.counts;
      $("rosterCounts").textContent = `本隊 ${c.execution_trips} 趟／${c.drivers} 位司機・他隊支援 ${c.support_references} 趟・待處理 ${c.pending} 筆・跨日回程 ${c.future_returns} 趟`;
      $("rosterText").value = res.roster_text;
      $("btnCopyRoster").disabled = false;
    } catch (e) {
      if (sequence === state.rosterSequence) $("rosterCounts").textContent = e.message;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    onBusy($("btnOpenRoster"), "click", async () => {
      $("rosterDate").value = taipeiToday();
      $("rosterModal").classList.remove("hidden");
      await loadRoster();
    });
    $("rosterDate").addEventListener("change", loadRoster);
    document.querySelectorAll("[data-roster-fleet]").forEach((button) => button.addEventListener("click", () => {
      rosterFleet = button.dataset.rosterFleet;
      document.querySelectorAll("[data-roster-fleet]").forEach((b) => {
        const active = b.dataset.rosterFleet === rosterFleet;
        b.classList.toggle("btn-primary", active);
        b.classList.toggle("btn-outline", !active);
        b.setAttribute("aria-pressed", String(active));
      });
      loadRoster();
    }));
    onBusy($("btnRefreshRoster"), "click", loadRoster);
    onBusy($("btnCopyRoster"), "click", () => copyText($("rosterText").value));
    $("boardGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-order-id]");
      if (card) openOrder(Number(card.dataset.orderId));
    });
    $("secondaryGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-order-id]");
      if (card) openOrder(Number(card.dataset.orderId));
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
    });
    $("btnCloseDrawer").addEventListener("click", () => $("detailDrawer").classList.add("hidden"));

    let searchTimer;
    const scheduleBoard = () => {
      ++state.boardSequence;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadBoard().catch((e) => toast(e.message, true)), 300);
    };
    ["searchInput", "fleetFilter", "filterPost1630", "filterReturn"].forEach((id) => {
      $(id).addEventListener("input", scheduleBoard);
      $(id).addEventListener("change", scheduleBoard);
    });

    $("btnNewOrder").addEventListener("click", () => {
      resetIntakeForm();
      $("intakeModal").classList.remove("hidden");
    });

    // 分頁只切換同一個視窗內的頁籤（新增派單與 LINE 收件匣各自獨立）。
    document.querySelectorAll(".tab-btn[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const scope = btn.closest(".modal") || document;
        scope.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        scope.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
        btn.classList.add("active");
        $(btn.dataset.tab).classList.remove("hidden");
      });
    });

    $("btnOpenLineInbox").addEventListener("click", async () => {
      $("lineInboxModal").classList.remove("hidden");
      try {
        await loadLineInbox();
        if (outboxShown()) await loadLineOutbox();
      } catch (e) { toast(e.message, true); }
    });
    document.querySelector('[data-tab="lineTabOutbox"]').addEventListener("click", () => loadLineOutbox().catch((e) => toast(e.message, true)));
    onBusy($("btnRefreshOutbox"), "click", loadLineOutbox);
    $("lineInboxModal").addEventListener("click", (ev) => {
      const button = ev.target.closest("[data-line-action]");
      if (button) withBusy(button, () => handleLineAction(button));
    });

    $("btnFillSampleText").addEventListener("click", () => {
      $("intakeRawText").value =
        "客戶：南桃園精密科技 F\n" +
        "中壢工業區 F 倉 → 新竹科學園區\n" +
        "出車日：12/04 (週三) 26T大車\n" +
        "1. 機台框架 6板 1,500kg\n" +
        "2. 控制箱 4板 1,200kg\n" +
        "總重：2,100kg\n" +
        "備註：請注意 12/04 星期與總重加總是否正確";
    });

    onBusy($("btnParseText"), "click", async () => {
      const text = $("intakeRawText").value.trim();
      if (!text) return toast("請先貼上文字", true);
      try {
        const res = await api("/api/intake/parse-text", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, use_ai: $("intakeUseAi").checked }),
        });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    onBusy($("btnParseExcel"), "click", async () => {
      const f = $("intakeExcelFile").files[0];
      if (!f) return toast("請先選擇 .xlsx 檔案", true);
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await api("/api/intake/parse-excel", { method: "POST", body: fd });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    onBusy($("btnParseImage"), "click", async () => {
      const f = $("intakeImageFile").files[0];
      if (!f) return toast("請先選擇圖片檔案", true);
      const fd = new FormData();
      fd.append("file", f);
      fd.append("use_ai", "true");
      try {
        const res = await api("/api/intake/parse-image", { method: "POST", body: fd });
        applyParsedDraft(res);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnAddDraftItem").addEventListener("click", () => {
      state.draftItems.push({ name: "", quantity: null, unit: "板", weight_kg: null, pallet_text: "", note: "" });
      renderDraftItems();
    });

    onBusy($("createOrderForm"), "submit", async (ev) => {
      ev.preventDefault();
      try {
        const payload = {
          customer: $("fCustomer").value,
          origin: $("fOrigin").value,
          destination: $("fDestination").value,
          ship_date: $("fShipDate").value || null,
          return_date: $("fReturnDate").value || null,
          date_text: $("fDateText").value,
          fleet_type: $("fFleetType").value,
          stated_weight: $("fStatedWeight").value ? Number($("fStatedWeight").value) : null,
          stated_pieces: $("fStatedPieces").value ? Number($("fStatedPieces").value) : null,
          pallet_text: $("fPalletText").value,
          note: $("fNote").value,
          source: $("fSource").value || "manual",
          source_text: $("intakeRawText").value || "",
          attachment_id: $("fAttachmentId").value ? Number($("fAttachmentId").value) : null,
          line_event_id: $("fLineEventId").value || null,
          items: state.draftItems.filter(
            (x) => x.name || x.pallet_text || x.weight_kg !== null || x.quantity !== null
          ),
          actor: actor(),
        };
        const created = await api("/api/orders", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        $("intakeModal").classList.add("hidden");
        $("fLineEventId").value = "";
        $("copyLineTitle").textContent = `已取號 ${created.order_no} v${created.version}（請複製貼回 LINE）`;
        $("copyLinePre").textContent = created.line_text;
        $("copyLineModal").classList.remove("hidden");
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnCopyLineNow").addEventListener("click", () => copyText($("copyLinePre").textContent));

    onBusy($("btnCapture1630"), "click", async () => {
      try {
        await api("/api/snapshots/1630", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ actor: actor() }),
        });
        toast("已拍下 16:30 收單快照！之後新增或修改的訂單都會自動標記「16:30 後異動」。");
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnOpenSnapshots").addEventListener("click", openSnapshotsModal);
    $("btnOpenPushLogs").addEventListener("click", openPushLogsModal);

    $("btnToggleAi")?.addEventListener("click", async () => {
      const btn = $("btnToggleAi");
      const isOnline = Boolean(state.bonsai?.online);
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = isOnline ? "⏳ 關閉本機 AI 中…" : "⏳ 啟動本機 AI 中（約 8 秒）…";
      try {
        const res = await api(isOnline ? "/api/ai/stop" : "/api/ai/start", { method: "POST" });
        toast(res.message || (isOnline ? "已關閉本機 AI" : "本機 AI 已啟動！"));
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
        btn.textContent = origText;
      } finally {
        btn.disabled = false;
      }
    });

    onBusy($("btnResetDemo"), "click", async () => {
      if (!window.confirm("確定要重設為 5 筆虛構示範情境嗎？（會先自動備份目前訂單資料）")) return;
      try {
        await api("/api/demo/reset", { method: "POST" });
        $("detailDrawer").classList.add("hidden");
        state.currentOrder = null; // 重設後編號會重複使用，不可把舊單草稿套到新單
        toast("已還原 5 筆虛構示範情境！");
        await loadBoard();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("btnReloadLatest").addEventListener("click", async () => {
      $("conflictModal").classList.add("hidden");
      if (state.pendingConflict) await openOrder(state.pendingConflict.orderId);
    });

    $("btnRetryWithLatest").addEventListener("click", async () => {
      if (!state.pendingConflict) return;
      const { orderId, draft, latest } = state.pendingConflict;
      const btn = $("btnRetryWithLatest");
      btn.disabled = true; // 避免連點造成自己跟自己衝突
      try {
        await sendJson(`/api/orders/${orderId}`, { ...draft, version: latest.version }, "PATCH");
      } catch (e) {
        // 失敗時保持比對視窗開啟，草稿不會遺失
        handleEditError(orderId, draft, e);
        return;
      } finally {
        btn.disabled = false;
      }
      state.pendingConflict = null;
      $("conflictModal").classList.add("hidden");
      toast(`已以最新版 v${latest.version} 為基準合併存檔！`);
      await refreshAfterAction(orderId);
    });

    // 未派清單：頂部小數字與抽屜裡的頁籤都用 data-unassigned-range；點清單裡的單，訂單詳情會蓋在抽屜上面。
    document.querySelectorAll("[data-unassigned-range]").forEach((btn) =>
      btn.addEventListener("click", () => openUnassigned(btn.dataset.unassignedRange).catch((e) => toast(e.message, true))));
    $("unassignedBody").addEventListener("click", (ev) => {
      const row = ev.target.closest("[data-order-id]");
      if (row) openOrder(Number(row.dataset.orderId)).catch((e) => toast(e.message, true));
    });

    $("btnOpenDrivers").addEventListener("click", () => openDrivers().catch((e) => toast(e.message, true)));
    $("driversBody").addEventListener("click", (ev) => {
      const done = ev.target.closest("[data-complete-trip]");
      if (done) {
        withBusy(done, async () => {
          await sendJson(`/api/trips/${encodeURIComponent(done.dataset.completeTrip)}`, { status: "completed" }, "PATCH");
          toast("已標記這一趟完成");
          await Promise.all([loadDrivers(), loadBoard()]);
        });
        return;
      }
      const link = ev.target.closest("[data-order-id]");
      if (link) openOrder(Number(link.dataset.orderId)).catch((e) => toast(e.message, true));
    });

    $("btnOpenAiErrors").addEventListener("click", () => openAiErrors().catch((e) => toast(e.message, true)));
    $("aiErrorsBody").addEventListener("click", (ev) => {
      const retry = ev.target.closest("[data-ai-retry]");
      if (retry) withBusy(retry, () => retryAiJob(retry.dataset.aiRetry));
    });

    // 我是誰：第一次打開（還沒選過）自動跳出；之後點頂部的名字切換。
    state.actor = readStoredActor();
    renderActorName();
    $("btnActor").addEventListener("click", openActorPicker);
    $("actorOptions").addEventListener("change", syncActorOther);
    $("actorForm").addEventListener("submit", (ev) => { ev.preventDefault(); saveActorChoice(); });
    if (!state.actor) openActorPicker();

    // 設定與管理
    $("newDrvFleet").innerHTML = driverFleetOptions("");
    $("btnOpenAdmin").addEventListener("click", () => {
      $("adminModal").classList.remove("hidden");
      loadAdminTab(visibleAdminTab()).catch((e) => toast(e.message, true));
    });
    document.querySelectorAll("#adminModal .tab-btn[data-tab]").forEach((btn) =>
      btn.addEventListener("click", () => loadAdminTab(btn.dataset.tab).catch((e) => toast(e.message, true))));
    onBusy($("btnSaveSettings"), "click", saveSettings);
    $("settingsBody").addEventListener("change", (ev) => {
      if (ev.target.dataset.settingKey === LINE_SPEAK_KEY && ev.target.tagName === "SELECT") confirmLineSpeak(ev.target);
    });
    onBusy($("driverAddForm"), "submit", createDriver);
    $("driversAdminBody").addEventListener("click", (ev) => {
      const save = ev.target.closest("[data-driver-save]");
      if (save) withBusy(save, () => saveDriver(save));
    });
    document.querySelectorAll("[data-accuracy-days]").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.accuracyDays = Number(btn.dataset.accuracyDays);
        document.querySelectorAll("[data-accuracy-days]").forEach((b) => {
          const active = b === btn;
          b.classList.toggle("btn-primary", active);
          b.classList.toggle("btn-outline", !active);
          b.setAttribute("aria-pressed", String(active));
        });
        loadAccuracy().catch((e) => toast(e.message, true));
      }));

    document.querySelectorAll("[data-secondary-tab]").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.secondaryTab = btn.dataset.secondaryTab;
        renderSecondary();
        if (state.secondaryTab === "cancelled") {
          loadCancelledOrders()
            .then((list) => { state.cancelledOrders = list; renderSecondary(); })
            .catch((e) => toast(e.message, true));
        }
      }));

    pollSync();
    setInterval(pollSync, 8000);
  });
})();
