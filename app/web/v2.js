/* V2 費用核銷（試用）畫面：照 Claude Design 設計稿第 2 版（AI/設計稿/CL_FEE_V2介面設計稿_v2.html）。
 * 掛在 V1 外框：左側選單兩張卡（我的待辦（核銷）、費用核銷（試用））→ 面板 #v2-workbench、#v2-fee。
 * 沿用 app.js 的 api()、escapeHtml()、currentUser；面板顯示時才載入（用 MutationObserver 看 hidden，不改 V1 函式）。
 * 三件套：每張表第一欄項次（排序後號碼不變）、欄位標題點了排序、彙總數字點了右側列出明細。
 * 2026-11-26 依 Antigravity 畫面審查修正：全部輸出跳脫、換帳號清狀態、金額去逗號驗證、防連點、讀取快取、無障礙。
 */
(() => {
  "use strict";
  const fresh = () => ({
    me: null, user: null, caseId: null, tab: "overview", ov: null, sort: {}, formId: null, batchId: null,
    alloc: null, formDraft: null, deliveryFormId: null, wb: { lane: "W1", mine: null, data: null, handler: "" },
    units: null, cats: null, msg: null, busy: false, year: "", cache: new Map(),
  });
  let V2 = fresh();
  const esc = (v) => escapeHtml(v);
  const money = (n) => (n === null || n === undefined || n === "" ? "—" : Number(n).toLocaleString("en-US"));
  const FORM_STATE = { draft: ["草稿", ""], submitted: ["已送出", "info"], returned: ["已退回", "warn"],
    sent_to_accounting: ["已交會計", "ok"], void: ["已作廢", ""] };
  const BATCH_STATE = { draft: ["草稿", "warn"], locked: ["已鎖定", "ok"], superseded: ["已被取代", ""], void: ["已作廢", ""] };
  const tag = (map, s) => `<span class="v2-tag ${(map[s] || [s, ""])[1]}">${esc((map[s] || [s])[0])}</span>`;
  const PAY = { transfer: "匯款", check: "開立支票", debit: "銀行扣帳" };

  // 金額：去千分位逗號，必須是 0 以上整數；不合法回 null
  function parseMoney(v) {
    const t = String(v ?? "").replace(/[,\s]/g, "");
    if (t === "") return 0;
    return /^\d+$/.test(t) ? Number(t) : null;
  }

  async function get(path) {
    if (V2.cache.has(path)) return V2.cache.get(path);
    const d = (await api(path)).data;
    V2.cache.set(path, d);
    return d;
  }
  async function send(path, method, body) {
    V2.cache.clear();                                    // 有寫入就讓所有讀取重抓
    return (await api(path, { method, headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body) })).data;
  }
  function say(kind, text) { V2.msg = { kind, text }; }
  async function run(fn, okText) {
    try { const r = await fn(); if (okText) say("ok", okText); return r; }
    catch (e) { say("err", e.message || String(e)); return null; }
  }

  // 換了登入的人就整個重來（避免承辦繼承主管的按鈕或草稿）
  function checkUser() {
    const who = (typeof currentUser !== "undefined" && currentUser) ? currentUser.username : null;
    if (V2.user !== who) { V2 = fresh(); V2.user = who; closeDrawer(); }
  }

  // ── 可排序表格（項次固定） ─────────────────────────
  function table(key, cols, rows, foot, caption) {
    const s = V2.sort[key] || { k: "_no", dir: 1 };
    const sorted = [...rows].sort((a, b) => {
      const k = s.k === "_no" ? "_seq" : s.k;
      const x = a[k], y = b[k];
      if (x === y) return a._seq - b._seq;
      if (x === null || x === undefined || x === "") return 1;
      if (y === null || y === undefined || y === "") return -1;
      return (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "zh-Hant")) * s.dir;
    });
    const th = cols.map((c) => {
      if (c.nosort) return `<th scope="col" class="${c.num ? "num" : ""}">${esc(c.label)}</th>`;
      const on = s.k === c.k;
      const aria = on ? (s.dir > 0 ? "ascending" : "descending") : "none";
      const arrow = on ? (s.dir > 0 ? "▲" : "▼") : "↕";
      return `<th scope="col" class="${c.num ? "num" : ""}" aria-sort="${aria}"><button type="button" data-act="sort" data-key="${esc(key)}" data-col="${esc(c.k)}">${esc(c.label)} <span class="arrow" aria-hidden="true">${arrow}</span></button></th>`;
    }).join("");
    const body = sorted.map((r) => `<tr>${cols.map((c) => `<td class="${c.num ? "num" : ""}${c.k === "_no" ? " no" : ""}">${c.html ? c.html(r) : esc(r[c.k] ?? "—")}</td>`).join("")}</tr>`).join("");
    const empty = rows.length ? "" : `<tr><td colspan="${cols.length}" class="v2-note">目前沒有資料。</td></tr>`;
    return `<div class="v2-tablebox"><table>${caption ? `<caption class="v2-sr">${esc(caption)}</caption>` : ""}<thead><tr>${th}</tr></thead><tbody>${body}${empty}</tbody>${foot ? `<tfoot>${foot}</tfoot>` : ""}</table></div>`;
  }
  function numbered(rows, prefix) { return rows.map((r, i) => ({ ...r, _seq: i, _no: `${prefix}${i + 1}` })); }
  const NO = { k: "_no", label: "項次", html: (r) => esc(r._no) };
  const link = (act, attrs, text) => `<button type="button" class="linkish" data-act="${act}" ${attrs}>${text}</button>`;

  // ── 右側明細抽屜（對話框） ─────────────────────────
  let lastFocus = null;
  function drawer(title, html) {
    const d = document.getElementById("v2-drawer");
    lastFocus = document.activeElement;
    d.setAttribute("role", "dialog");
    d.setAttribute("aria-modal", "true");
    d.setAttribute("aria-label", title);
    d.innerHTML = `<div class="v2 v2-drawer-inner"><div class="v2-head"><h2 style="margin:0;font-size:18px">${esc(title)}</h2><button type="button" class="v2-btn" data-act="drawer-close">關閉</button></div>${html}</div>`;
    d.hidden = false;
    d.querySelector("[data-act=drawer-close]").focus();
  }
  function closeDrawer() {
    const d = document.getElementById("v2-drawer");
    if (d && !d.hidden) { d.hidden = true; if (lastFocus && lastFocus.focus) lastFocus.focus(); }
  }
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

  // ── 共用外框與重繪（保留焦點） ─────────────────────
  function shell(inner) {
    const m = V2.msg ? `<div class="v2-msg ${V2.msg.kind}" role="${V2.msg.kind === "err" ? "alert" : "status"}">${esc(V2.msg.text)}</div>` : "";
    V2.msg = null;
    const ro = V2.me && V2.me.read_only ? `<div class="v2-msg info">檢視模式：所有資料只能看，不能修改。</div>` : "";
    return `<div class="v2"><div class="v2-banner" role="note">試用中：本區核銷資料與 V1「付款」「主管看板」分開計算，不會自動同步。</div>${ro}${m}${inner}</div>`;
  }
  function paint(root, html) {
    const a = document.activeElement;
    const keep = a && root.contains(a) && a.dataset && a.dataset.act
      ? ["act", "id", "i", "f", "key", "col", "tab", "lane"].map((k) => (a.dataset[k] !== undefined ? `[data-${k}="${CSS.escape(a.dataset[k])}"]` : "")).join("") : null;
    root.innerHTML = html;
    if (keep) { const n = root.querySelector(keep); if (n) n.focus(); }
  }
  const canEdit = () => V2.me && !V2.me.read_only && !V2.me.admin;
  const reviewer = () => V2.me && V2.me.reviewer;

  async function ensureMe() {
    checkUser();
    if (!V2.me) V2.me = await run(() => get("/api/v2/me"));
    if (!V2.units) V2.units = (await run(() => get("/api/v2/units"))) || [];
    if (V2.wb.mine === null) V2.wb.mine = V2.me ? !V2.me.reviewer : false;     // 承辦預設看我經手的
  }
  const unitName = (id) => { const u = (V2.units || []).find((x) => x.id === Number(id)); return u ? `${u.code} ${u.name}` : `單位 ${id}`; };

  // ── 費用核銷面板 ───────────────────────────────────
  async function renderFee() {
    const root = document.getElementById("v2-fee-root");
    if (!root) return;
    await ensureMe();
    if (!V2.caseId) { paint(root, shell(await caseListHtml())); return; }
    V2.ov = await run(() => get(`/api/v2/cases/${V2.caseId}/overview`));
    if (!V2.ov) { V2.caseId = null; paint(root, shell(await caseListHtml())); return; }
    const body = await ({ overview: overviewHtml, allocation: allocationHtml, form: formHtml, delivery: deliveryHtml }[V2.tab] || overviewHtml)();
    paint(root, shell(caseHeader() + body));
  }

  async function caseListHtml() {
    const cases = (await run(() => get("/api/v2/cases"))) || [];
    const rows = numbered(cases, "K");
    const cols = [NO, { k: "case_code", label: "案號", html: (r) => link("open-case", `data-id="${esc(r.id)}"`, esc(r.case_code)) },
      { k: "title", label: "案名" }, { k: "stage", label: "目前階段" },
      { k: "budget", label: "預算", num: true, html: (r) => (r.budget ? money(r.budget) : "—") },
      { k: "owner", label: "承辦" }, { k: "forms", label: "申請單", num: true },
      { k: "open_forms", label: "交件中", num: true }];
    const demo = canEdit() && V2.me.role === "manager_assistant" ? `<button type="button" class="v2-btn" data-act="demo-load">載入示範資料</button>` : "";
    return `<p class="v2-crumb">費用核銷（試用）</p><section class="v2-card"><div class="v2-head"><h2>案件（預算 → 專案 → 合約 → 核銷，點案號進去）</h2>${demo}</div>
      ${cases.length ? table("cases", cols, rows, "", "案件清單") : `<div class="v2-empty"><span>目前沒有可核銷的案件。</span><span class="v2-note">先在 V1「費用」建立費用與請款${demo ? "；或按「載入示範資料」看一個完整案例" : ""}。</span></div>`}</section>`;
  }

  function caseHeader() {
    const o = V2.ov, c = o.case;
    const open = o.forms.filter((f) => f.status === "submitted").length;
    const LIGHT = { red: "#c0392b", yellow: "#b7791f", green: "#2f855a", gray: "#718096", none: "#718096" };
    const dateNote = (label, d) => {
      if (!d) return "";
      const t0 = new Date(); t0.setHours(0, 0, 0, 0);            // 本地日期（台北），不用 UTC，免得早上 8 點前少算一天
      const days = Math.round((new Date(`${String(d).slice(0, 10)}T00:00:00`) - t0) / 86400000);
      return `・${label} ${esc(d)}${days < 0 ? `<b style="color:${LIGHT.red}">（已過期 ${-days} 天）</b>` : days <= 30 ? `<b style="color:${LIGHT.yellow}">（剩 ${days} 天）</b>` : ""}`;
    };
    const PLIGHT = { red: ["已延遲", "red"], yellow: ["有延遲風險", "yellow"], green: ["如期", "green"], gray: ["已完成", "gray"], white: ["未開始", "gray"] };
    const kTxt = o.contracts.length ? o.contracts.map((k) => `${esc(k.contract_code)}（${money(k.amount)}）`
      + ` <b style="color:${LIGHT[k.expiry_light] || "inherit"}" title="${esc(k.progress_note || "")}">● ${esc(k.expiry_label || "")}${k.end_date ? " " + esc(k.end_date) : ""}</b>`
      + (k.needs_note ? `<b style="color:${LIGHT.red}">（到期追蹤未完成：還沒寫處理進度）</b>` : k.progress_note && ["red", "yellow"].includes(k.expiry_light) ? `（進度：${esc(k.progress_note)}）` : "")
      + dateNote("保固到", k.warranty_end_date) + dateNote("維護到", k.maintenance_end_date)).join("、") : "無合約";
    const used = o.kpi.contract_total ? Math.round(o.kpi.claimed * 100 / o.kpi.contract_total) : null;
    const usage = used === null ? "" : `　｜　合約已請款 <b style="color:${used > 100 ? "var(--v2-err)" : "inherit"}">${used}%</b>${used > 100 ? "（超過合約金額）" : ""}`;
    const bTot = (o.budgets || []).reduce((t, b) => t + (b.amount || 0), 0);
    const bUsed = bTot ? Math.round(o.kpi.claimed * 100 / bTot) : null;
    const bTxt = !(o.budgets || []).length ? "預算 未掛（V1 預算沒有連到這個案件）"
      : `預算 ${o.budgets.map((b) => `${esc(b.budget_code)}（${esc(b.fiscal_year)} 年度 ${money(b.amount)}）`).join("、")}・已請款用掉 <b style="color:${bUsed > 100 ? "var(--v2-err)" : "inherit"}">${bUsed}%</b>${bUsed > 100 ? "（超過預算）" : ""}`;
    // 流程從哪裡開始、走到哪：預算 → 專案 → 合約 → 請款 → 交會計（有就打勾；專案不是每案都有，沒有標「略過」）
    const hasB = (o.budgets || []).length > 0, hasP = (o.projects || []).length > 0, hasK = o.contracts.length > 0 || o.expenses.length > 0;
    const steps = [["預算", hasB], ["專案", hasP, !hasP && hasK], ["合約", hasK], ["請款", o.kpi.claimed > 0], ["交會計", o.kpi.sent > 0]];
    const nextStep = !hasB ? "到 V1 掛預算" : !hasK ? (hasP ? "專案進行中，簽約後到 V1 建合約與費用" : "到 V1 立專案或直接建合約")
      : !(o.kpi.claimed > 0) ? "等廠商請款，到 V1 費用登錄請款" : "";
    const flow = `<div class="v2-sub" aria-label="流程進度">流程：${steps.map(([l, done, skip]) =>
      `<span style="white-space:nowrap;${done ? "font-weight:600" : "color:var(--v2-mute)"}">${done ? "✔" : skip ? "－" : "□"} ${l}${skip ? "（略過）" : ""}</span>`).join(" → ")}${nextStep ? `　｜　下一步：<b>${nextStep}</b>` : ""}${c.due_date ? "　｜　案件預計完成" + dateNote("", c.due_date).slice(1) : ""}</div>`;
    const tabs = [["overview", "總覽", ""], ["allocation", "請款與分攤", ""],
      ["form", "申請單", `<small style="color:var(--v2-mute)">${o.forms.filter((f) => f.status !== "void").length}</small>`],
      ["delivery", "交件包", open ? `<small>交件中 ${open}</small>` : ""]];
    return `<nav class="v2-crumb" aria-label="目前位置"><button type="button" data-act="case-list">費用核銷（試用）</button> › ${esc(c.case_code)} ${esc(c.title)}</nav>
      <header class="v2-card" style="padding:12px 20px"><div class="v2-head"><div><h1>${esc(c.case_code)} ${esc(c.title)}</h1>
      ${flow}<div class="v2-sub">${bTxt}${(o.projects || []).length ? `　｜　專案 ${o.projects.map((j) => `${esc(j.project_code)}（進度 ${Math.round(j.progress || 0)}%${j.light && PLIGHT[j.light] ? `・<b style="color:${LIGHT[PLIGHT[j.light][1]]}">${PLIGHT[j.light][0]}</b>` : ""}）${(j.progress || 0) < 100 ? dateNote("完成日", j.end_date) : ""}`).join("、")}` : ""}</div><div class="v2-sub">承辦 ${esc(c.owner || "—")}　｜　合約 ${kTxt}　｜　費用 ${o.expenses.map((e) => esc(e.expense_name)).join("、") || "—"}${usage}</div></div></div></header>
      <div class="v2-tabs" role="tablist" aria-label="案件分頁">${tabs.map(([k2, l, extra]) => `<button type="button" role="tab" aria-selected="${V2.tab === k2}" data-act="tab" data-tab="${k2}">${l} ${extra}</button>`).join("")}
      <button type="button" role="tab" aria-selected="false" data-act="v1-cases">文件與紀錄（V1）</button></div>`;
  }

  // 總覽
  async function overviewHtml() {
    const o = V2.ov;
    const live = o.forms.filter((f) => ["submitted", "returned", "draft"].includes(f.status));
    const focus = live.find((f) => f.id === V2.formId) || live[0];
    let steps = "", next = null;
    const reviewerOnly = { allocation: true };
    if (focus) {
      const pkg = focus.status === "draft" ? null : await run(() => get(`/api/v2/forms/${focus.id}/package`));
      const st = (s, name, txt) => `<li class="${s}"><div class="bar" aria-hidden="true"></div><b>${name}</b><small>${esc(txt)}</small></li>`;
      const req = pkg ? pkg.items.filter((i) => i.required && !i.obsolete) : [];
      const verified = req.filter((i) => i.verified).length;
      steps = `<ol class="v2-steps" aria-label="${esc(focus.form_no)} 的進度">${st("done", "1. 請款登錄", "已登錄")}${st("done", "2. 當期分攤", "已鎖定或直接掛部門")}
        ${st(focus.status === "draft" || focus.status === "returned" ? "now" : "done", "3. 核銷申請單", `${focus.form_no} ${(FORM_STATE[focus.status] || [focus.status])[0]}`)}
        ${st(focus.status === "draft" ? "" : (pkg && pkg.ready ? "done" : "now"), "4. 交件包", focus.status === "draft" ? "送出後才有" : `${req.length} 項中 ${verified} 項已核對`)}
        ${st("", "5. 交會計", "還沒交")}</ol>`;
      if (focus.status === "returned") next = ["申請單被退回，改好明細後重新送出。", "form", "去改申請單"];
      else if (focus.status === "draft") next = ["申請單還是草稿，檢查後送出。", "form", "去送出"];
      else if (pkg && pkg.ready) next = [reviewer() ? "交件包都核對過了，可以交會計。" : "交件包都核對過了，等助理或主管交會計。", "delivery", reviewer() ? "去交會計" : "看交件包"];
      else next = [`交件包還差 ${pkg ? pkg.missing.length : "?"} 項：${pkg ? pkg.missing.map((m) => `${m.doc_label}${m.note ? " " + m.note : ""}（${m.reason}）`).join("、") : ""}`, "delivery", "去核對交件包"];
      next.push(focus.id);
    } else if (o.kpi.unallocated > 0) {
      next = reviewer() ? [`有 ${money(o.kpi.unallocated)} 元的請款還沒分攤。`, "allocation", "去分攤", ""] : [`有 ${money(o.kpi.unallocated)} 元的請款還沒分攤，等助理或主管處理。`, null, null, ""];
    }
    const pick = live.length > 1 ? `<label class="v2-row" style="font-size:14px">看哪一張 <select data-act="focus-form" aria-label="看哪一張申請單">${live.map((f) => `<option value="${esc(f.id)}" ${f.id === (focus && focus.id) ? "selected" : ""}>${esc(f.form_no)}（${esc((FORM_STATE[f.status] || [f.status])[0])}）</option>`).join("")}</select></label>` : "";
    const kpi = o.kpi;
    const cards = [["K1", "合約總額", kpi.contract_total, `已請款 ${money(kpi.claimed)}・未請款 ${money(kpi.unclaimed)}`, "claimed"],
      ["K2", "已交會計", kpi.sent, "點看是哪幾期", "sent"], ["K3", "核銷進行中", kpi.in_progress, "送出或退回中", "progress"],
      ["K4", "已請款還沒分攤", kpi.unallocated, "點看是哪幾期", "unallocated"]];
    const years = [...new Set(o.periods.map((p) => (p.month || "").slice(0, 4)).filter(Boolean))];
    const all = numbered(o.periods.map((p) => ({ ...p, claimN: p.claim, refN: p.referenced })), "E");
    const periods = V2.year ? all.filter((p) => (p.month || "").startsWith(V2.year)) : all;
    const actLabel = { register: "登錄請款（V1 費用）", allocate: "去分攤", form: "看申請單", delivery: "去交件包" };
    const cols = [NO, { k: "month", label: "期別", html: (r) => `${esc(r.month)} 第 ${esc(r.seq)} 期` },
      { k: "invoice_no", label: "發票", html: (r) => r.settlement_id ? link("period", `data-id="${esc(r.settlement_id)}"`, esc(r.invoice_no || "請款 " + r.settlement_id)) : "—" },
      { k: "claimN", label: "請款金額", num: true, html: (r) => r.settlement_id ? link("period", `data-id="${esc(r.settlement_id)}"`, money(r.claim)) : "—" },
      { k: "refN", label: "已核銷（含進行中）", num: true, html: (r) => r.settlement_id ? link("period", `data-id="${esc(r.settlement_id)}"`, money(r.referenced)) : "—" },
      { k: "batch_no", label: "分攤批次", html: (r) => r.batch_no ? link("tab", `data-tab="allocation"`, esc(r.batch_no)) : "—" },
      { k: "state", label: "狀態", html: (r) => `<span class="v2-tag ${{ 已交會計: "ok", 交件中: "warn", 待分攤: "warn", 已退回: "warn", 申請單草稿: "info" }[r.state] || ""}">${esc(r.state)}</span>` },
      { k: "action", label: "動作", nosort: true, html: (r) => r.action === "register" ? link("v1-expenses", "", actLabel.register)
        : (r.action === "allocate" && !reviewer()) ? '<span class="v2-note">等助理或主管分攤</span>'
        : link("tab", `data-tab="${esc(r.action)}" data-form="${esc(r.form_id || "")}"`, actLabel[r.action]) }];
    const nextBtn = next && next[1] ? `<button type="button" class="v2-btn primary" data-act="tab" data-tab="${esc(next[1])}" data-form="${esc(next[3] || "")}">${esc(next[2])}</button>` : "";
    return `<section class="v2-card"><div class="v2-head"><h2>進行中的單走到哪</h2>${pick}</div>
      ${steps || `<p class="v2-note">目前沒有進行中的申請單。</p>`}
      ${next ? `<div class="v2-next"><div><b>下一步：</b>${esc(next[0])}</div>${nextBtn}</div>` : ""}</section>
      <div class="v2-kpis">${cards.map(([no, l, v, sub, key]) => `<button type="button" class="v2-kpi" data-act="kpi" data-key="${key}" aria-label="${l} ${money(v)}，點看明細"><span>${no}　${l}</span><b>${money(v)}</b><small>${esc(sub)}</small></button>`).join("")}</div>
      <section class="v2-card"><div class="v2-head"><h2>各期費用</h2>${years.length > 1 ? `<label class="v2-row" style="font-size:14px">年度 <select data-act="year" aria-label="年度"><option value="">全部</option>${years.map((y) => `<option ${y === V2.year ? "selected" : ""}>${esc(y)}</option>`).join("")}</select></label>` : ""}</div>
      ${table("periods", cols, periods, "", "各期費用")}</section>`;
  }

  function kpiDrawer(key) {
    const pick = { claimed: (p) => p.claim, sent: (p) => p.sent > 0, progress: (p) => p.in_progress > 0, unallocated: (p) => p.unallocated > 0 }[key];
    const val = { claimed: "claim", sent: "sent", progress: "in_progress", unallocated: "unallocated" }[key];
    const rows = numbered(V2.ov.periods, "E").filter(pick).map((r) => ({ ...r, v: r[val] }));
    const cols = [NO, { k: "month", label: "期別" }, { k: "invoice_no", label: "發票" }, { k: "v", label: "金額", num: true, html: (r) => money(r.v) }, { k: "state", label: "狀態" }];
    drawer({ claimed: "已請款的期別", sent: "已交會計的期別", progress: "核銷進行中的期別", unallocated: "已請款還沒分攤的期別" }[key],
      table("kpi-" + key, cols, rows, `<tr><td colspan="3">合計</td><td class="num">${money(rows.reduce((a, r) => a + (r.v || 0), 0))}</td><td></td></tr>`));
  }

  async function periodDrawer(sid) {
    const sets = (await run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))) || [];
    const s = sets.find((x) => x.id === sid);
    if (!s) return;
    const forms = numbered(s.forms, "L");
    drawer(`請款 ${s.invoice_no || s.id} 的明細`, `<div class="v2-grid2" style="font-size:14px">
      <span>請款金額</span><b style="text-align:right">${money(s.claim_amount)}</b><span>已鎖定批次覆蓋</span><span style="text-align:right">${money(s.covered)}</span>
      <span>直接掛部門</span><span style="text-align:right">${money(s.dept_used)}</span><span>已交會計</span><span style="text-align:right">${money(s.sent)}</span>
      <span>核銷進行中</span><span style="text-align:right">${money(s.in_progress)}</span><span>還可核銷</span><b style="text-align:right">${money(s.remaining)}</b></div>
      <h3 style="margin:8px 0 0;font-size:15px">引用這筆請款的申請單</h3>${table("pd-forms", [NO, { k: "form_no", label: "單號", html: (r) => link("tab", `data-tab="form" data-form="${esc(r.id)}"`, esc(r.form_no)) }, { k: "status", label: "狀態", html: (r) => tag(FORM_STATE, r.status) }], forms)}
      <h3 style="margin:8px 0 0;font-size:15px">涵蓋它的分攤批次</h3>${table("pd-batches", [NO, { k: "batch_no", label: "批次" }, { k: "covered", label: "覆蓋", num: true, html: (r) => money(r.covered) }], numbered(s.batches, "B"))}`);
  }

  // 請款與分攤
  async function allocationHtml() {
    const [batches, sets] = await Promise.all([run(() => get(`/api/v2/batches?case_id=${V2.caseId}`)), run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))]);
    if (!V2.cats) V2.cats = (await run(() => get("/api/v2/categories"))) || [];
    const list = (batches || []).slice().reverse();
    const chips = list.map((b) => `<button type="button" class="v2-chip" aria-pressed="${b.id === V2.batchId}" data-act="pick-batch" data-id="${esc(b.id)}">${esc(b.batch_no)} <span class="v2-note">${esc(b.period_label || "")} ${money(b.original_amount)}</span> ${tag(BATCH_STATE, b.status)}</button>`).join("");
    const add = canEdit() && reviewer() ? `<button type="button" class="v2-btn dashed" data-act="new-batch">＋ 新增分攤批次</button>` : "";
    const ro = !reviewer() ? `<div class="v2-msg info">只能看：分攤批次由助理或主管建立與鎖定。你可以在申請單引用已鎖定的批次。</div>` : "";
    let body = "";
    const cur = V2.batchId ? await run(() => get(`/api/v2/batches/${V2.batchId}`)) : null;
    if (cur && cur.status !== "draft") body = batchDetailHtml(cur);
    else if (reviewer() && canEdit()) body = await batchEditorHtml(cur, sets || []);
    else body = `<div class="v2-empty"><span>請選一個分攤批次查看。</span></div>`;
    return `<section class="v2-card" style="padding:12px 20px"><div class="v2-row"><span class="v2-note">這個案件的分攤批次：</span>${chips || '<span class="v2-note">還沒有</span>'}${add}</div></section>${ro}${body}`;
  }

  async function batchEditorHtml(draft, sets) {
    if (!V2.alloc || (draft && V2.alloc.id !== draft.id) || (!draft && V2.alloc.id)) {
      V2.alloc = draft ? {
        id: draft.id, replaces: draft.replaces_batch_id, items: Object.fromEntries(draft.items.map((i) => [i.settlement_id, String(i.covered_amount)])),
        basis: draft.basis_type, category: draft.basis_category, period: draft.period_label, version: draft.basis_version, date: draft.basis_date,
        rule: draft.rounding_rule, designated: draft.designated_unit_id,
        units: draft.basis_type === "category" ? [] : draft.lines.map((l) => ({ unit_master_id: l.unit_master_id, basis_value: l.basis_value })),
      } : { id: null, replaces: null, items: {}, basis: "ratio", category: "", period: "", version: "", date: "", rule: "top3_round_robin", designated: null, units: [] };
    }
    const a = V2.alloc;
    let giveBack = {};
    if (a.replaces) {                                   // 候選版本：舊版鎖定的覆蓋額加回來算可分攤
      const old = await run(() => get(`/api/v2/batches/${a.replaces}`));
      if (old) giveBack = Object.fromEntries(old.items.map((i) => [i.settlement_id, i.covered_amount]));
    }
    const claimRows = sets.map((s, i) => {
      const picked = Object.prototype.hasOwnProperty.call(a.items, s.id);
      const free = s.free + (giveBack[s.id] || 0);
      const can = free > 0 || picked;
      return `<div class="v2-row" style="padding:10px 12px;border:1px solid ${picked ? "var(--v2-ok)" : "var(--v2-line)"};border-radius:8px;background:${picked ? "#f4fbf2" : can ? "#fff" : "#faf9f5"}">
        <label class="v2-row" style="flex:1 1 260px"><input type="checkbox" data-act="claim-pick" data-id="${esc(s.id)}" data-free="${esc(free)}" ${picked ? "checked" : ""} ${can ? "" : "disabled"} style="width:20px;height:20px">
        <span><b>C${i + 1}　${esc(s.settle_month || "")}　${esc(s.invoice_no || "請款 " + s.id)}</b><br><span class="v2-note">請款 ${money(s.claim_amount)}・其他批次已分攤 ${money(s.covered - (giveBack[s.id] || 0))}・直接掛部門 ${money(s.dept_used)}・可分攤 ${money(free)}</span></span></label>
        <label class="v2-row" style="font-size:14px">本次覆蓋 <input type="text" inputmode="numeric" class="amt" aria-label="C${i + 1} 本次覆蓋金額" data-act="claim-cover" data-id="${esc(s.id)}" value="${esc(picked ? a.items[s.id] : "")}" ${picked ? "" : "disabled"}></label></div>`;
    }).join("") || `<div class="v2-empty"><span>這個案件還沒有請款。</span><button type="button" class="v2-btn primary" data-act="v1-expenses">去 V1「費用」登錄請款</button></div>`;
    const total = Object.values(a.items).reduce((x, y) => x + (parseMoney(y) || 0), 0);
    const unitOpts = V2.units.map((u) => `<option value="${esc(u.id)}">${esc(u.code)} ${esc(u.name)}</option>`).join("");
    const unitRows = numbered(a.units.map((u) => ({ ...u, ...(V2.units.find((x) => x.id === Number(u.unit_master_id)) || {}) })), "A");
    const unitTable = a.basis === "category" ? `<label class="field">類別<select data-act="alloc-field" data-f="category"><option value="">請選</option>${V2.cats.map((c) => `<option ${c === a.category ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></label><p class="v2-note">比例自動從類別比例表帶入、不能手改。</p>` :
      `${table("alloc-units", [NO, { k: "name", label: "部門", html: (r) => `${esc(r.code || "")} ${esc(r.name || "")}` },
        { k: "basis_value", label: a.basis === "headcount" ? "人數" : "比例（%）", num: true, nosort: true, html: (r) => `<input type="text" class="amt" aria-label="${esc(r.name || "")} ${a.basis === "headcount" ? "人數" : "比例"}" data-act="unit-val" data-id="${esc(r.unit_master_id)}" value="${esc(r.basis_value)}">` },
        { k: "x", label: "", nosort: true, html: (r) => link("unit-del", `data-id="${esc(r.unit_master_id)}"`, "移除") }], unitRows)}
       <div class="v2-row"><select id="v2-unit-add" aria-label="要加入的部門">${unitOpts}</select><button type="button" class="v2-btn" data-act="unit-add">加入部門</button>
       <button type="button" class="v2-btn" data-act="alloc-reuse">沿用上一批的方式與部門</button></div>
       ${(() => { const sum = a.units.reduce((x, u) => x + (Number(String(u.basis_value).replace(/,/g, "")) || 0), 0);
         if (a.basis === "ratio") { const ok = Math.abs(sum - 100) <= 0.01; return `<div class="v2-msg ${ok ? "ok" : "warn"}" role="status">比例合計 ${sum.toFixed(4).replace(/\.?0+$/, "")}%${ok ? " ✓" : "，要等於 100%"}</div>`; }
         return `<div class="v2-msg info" role="status">人數合計 ${sum}</div>`; })()}`;
    const lines = draft ? numbered(draft.lines.map((l) => ({ ...l, finalN: l.final_amount, rawN: Number(l.raw_amount) })), "A") : [];
    const result = draft ? `<section class="v2-card"><div class="v2-head"><h2>③ 分攤結果　${esc(draft.batch_no)}（草稿${draft.replaces_batch_id ? "・候選版本" : ""}）　<span style="font-size:14px;color:var(--v2-ok-dark)">合計 ${money(draft.original_amount)} ✓ 等於原額</span></h2>
      <div class="v2-row"><button type="button" class="v2-btn" data-act="batch-void" data-id="${esc(draft.id)}">作廢草稿…</button><button type="button" class="v2-btn primary" data-act="batch-lock" data-id="${esc(draft.id)}" ${a.dirty ? "disabled" : ""}>確認並鎖定 → 接著開申請單</button></div></div>
      ${a.dirty ? '<div class="v2-msg warn" role="status">上面改過了，下面還是舊的結果：請先按「重新計算並存草稿」再鎖定。</div>' : ""}
      ${linesTable("alloc-result", lines, draft.original_amount)}</section>` : "";
    return `<div class="v2-split"><section class="v2-card"><h2>① 這次分攤哪些請款、各分多少</h2>${claimRows}<div>分攤原額：<b style="font-size:18px">${money(total)}</b></div></section>
      <section class="v2-card"><h2>② 分攤方式</h2><div class="v2-row" role="radiogroup" aria-label="分攤方式">
      ${[["headcount", "按人數"], ["ratio", "按比例"], ["category", "按類別（讀類別比例表）"]].map(([k, l]) => `<label class="v2-chip" style="min-height:44px"><input type="radio" name="v2-basis" data-act="alloc-basis" value="${k}" ${a.basis === k ? "checked" : ""}> ${l}</label>`).join("")}</div>
      <div class="v2-grid2"><label class="field">費用期間<input type="text" data-act="alloc-field" data-f="period" value="${esc(a.period)}" placeholder="例 2026-11"></label>
      <label class="field">基準版本<input type="text" data-act="alloc-field" data-f="version" value="${esc(a.version)}" placeholder="例 比例 V01"></label>
      <label class="field">基準日<input type="text" data-act="alloc-field" data-f="date" value="${esc(a.date)}" placeholder="YYYY-MM-DD"></label>
      <label class="field">尾差處理<select data-act="alloc-field" data-f="rule">
      ${[["top3_round_robin", "分攤最多的前三個部門輪流（預設）"], ["designated_unit", "指定一個單位承擔"], ["largest_remainder", "最大餘數法"]].map(([k, l]) => `<option value="${k}" ${a.rule === k ? "selected" : ""}>${l}</option>`).join("")}</select></label>
      ${a.rule === "designated_unit" ? `<label class="field" style="grid-column:1/-1">指定承擔單位<select data-act="alloc-field" data-f="designated"><option value="">請選</option>${V2.units.map((u) => `<option value="${esc(u.id)}" ${Number(a.designated) === u.id ? "selected" : ""}>${esc(u.code)} ${esc(u.name)}</option>`).join("")}</select></label>` : ""}</div>
      ${unitTable}<div class="v2-row"><button type="button" class="v2-btn primary" data-act="alloc-save">${draft ? "重新計算並存草稿" : "計算並存成草稿"}</button></div></section></div>${result}`;
  }

  function linesTable(key, lines, total) {
    return table(key, [NO, { k: "unit_name", label: "部門", html: (r) => `${esc(r.unit_code)} ${esc(r.unit_name)}` }, { k: "basis_value", label: "基準", num: true },
      { k: "rawN", label: "計算值", num: true, html: (r) => link("why-line", `data-raw="${esc(r.raw_amount)}" data-adj="${esc(r.rounding_adjust)}" data-name="${esc(r.unit_name)}"`, esc(Number(r.raw_amount).toFixed(2))) },
      { k: "rounding_adjust", label: "尾差", num: true }, { k: "finalN", label: "分攤額", num: true, html: (r) => `<b>${money(r.final_amount)}</b>` }], lines,
      `<tr><td colspan="5">合計</td><td class="num">${money(total)}</td></tr>`, "分攤結果");
  }

  function batchDetailHtml(b) {
    const lines = numbered(b.lines.map((l) => ({ ...l, finalN: l.final_amount, rawN: Number(l.raw_amount) })), "A");
    const can = canEdit() && reviewer() && b.status === "locked";
    const basis = b.basis_type === "headcount" ? "按人數" : b.basis_type === "ratio" ? "按比例" : "按類別 " + b.basis_category;
    return `<section class="v2-card"><div class="v2-head"><h2>${esc(b.batch_no)} ${tag(BATCH_STATE, b.status)}　<span class="v2-note">${esc(basis)}・期間 ${esc(b.period_label || "—")}・原額 ${money(b.original_amount)}</span></h2>
      ${can ? `<div class="v2-row"><button type="button" class="v2-btn" data-act="batch-impact" data-id="${esc(b.id)}">開候選版本…</button><button type="button" class="v2-btn" data-act="batch-void" data-id="${esc(b.id)}">作廢…</button></div>` : ""}</div>
      ${linesTable("batch-lines", lines, b.original_amount)}
      <p class="v2-note">涵蓋請款：${b.items.map((i) => `請款 ${esc(i.settlement_id)} 覆蓋 ${money(i.covered_amount)}`).join("、")}</p></section>`;
  }

  function collectAllocPayload(sets) {
    const a = V2.alloc;
    const items = [];
    for (const [sid, v] of Object.entries(a.items)) {
      const n = parseMoney(v);
      if (n === null || n <= 0) throw new Error(`請款 ${sid} 的本次覆蓋金額要填正的整數（可以有逗號）`);
      items.push({ settlement_id: Number(sid), covered_amount: n });
    }
    if (!items.length) throw new Error("至少要勾一筆請款");
    const exp = [...new Set(items.map((i) => (sets.find((s) => s.id === i.settlement_id) || {}).expense_id))];
    if (exp.length !== 1 || !exp[0]) throw new Error("一個分攤批次只能放同一筆費用的請款");
    const body = { items, basis_type: a.basis, basis_category: a.basis === "category" ? a.category : "", rounding_rule: a.rule,
      period_label: a.period || "", basis_version: a.version || "", basis_date: a.date || "" };
    if (a.basis !== "category") body.units = a.units.map((u) => ({ unit_master_id: Number(u.unit_master_id), basis_value: String(u.basis_value).trim() }));
    if (a.rule === "designated_unit") body.designated_unit_id = a.designated ? Number(a.designated) : null;
    return { body, expense_id: exp[0] };
  }

  // 申請單
  async function formHtml() {
    const o = V2.ov;
    const chips = o.forms.map((f) => `<button type="button" class="v2-chip" aria-pressed="${f.id === V2.formId}" data-act="pick-form" data-id="${esc(f.id)}">${esc(f.form_no)} ${tag(FORM_STATE, f.status)}</button>`).join("");
    const add = (canEdit() ? `<button type="button" class="v2-btn dashed" data-act="new-form">＋ 新增核銷申請單</button>` : "")
      + (canEdit() && reviewer() ? `<button type="button" class="v2-btn" data-act="imp-open">匯入原檔（附件三＋附件四）</button>` : "");
    let body;
    if (V2.formDraft && !V2.formDraft.id) body = await formEditorHtml(null);
    else if (V2.formId) {
      const f = await run(() => get(`/api/v2/forms/${V2.formId}`));
      body = f ? (["draft", "returned"].includes(f.status) && canEdit() ? await formEditorHtml(f) : await formDetailHtml(f)) : "";
    } else body = `<div class="v2-empty"><span>${o.forms.length ? "請選一張申請單。" : "這個案件還沒有申請單。"}</span>${add}</div>`;
    return `<section class="v2-row">${chips}${add}</section>${body}`;
  }

  function toolbar(f) {
    const b = [];
    if (f.status === "submitted") {
      b.push(`<button type="button" class="v2-btn primary" data-act="tab" data-tab="delivery" data-form="${esc(f.id)}">前往交件包</button>`);
      if (reviewer() && canEdit()) b.push(`<button type="button" class="v2-btn" data-act="form-return" data-id="${esc(f.id)}">退回補件…</button>`);
    }
    const mgr = canEdit() && V2.me && ["group_leader", "department_head"].includes(V2.me.role);   // 已交會計的單只有組長、部長能作廢或更正
    if (canEdit() && (["submitted", "returned"].includes(f.status) || (f.status === "sent_to_accounting" && mgr))) b.push(`<button type="button" class="v2-btn" data-act="form-replace" data-id="${esc(f.id)}">開更正單…</button>`);
    if (canEdit() && f.status !== "void" && (f.status !== "sent_to_accounting" || mgr)) b.push(`<button type="button" class="v2-btn" data-act="form-void" data-id="${esc(f.id)}">作廢…</button>`);
    if (["submitted", "sent_to_accounting"].includes(f.status)) b.push(`<button type="button" class="v2-btn" data-act="export" data-id="${esc(f.id)}">匯出原格式 Excel（申請單＋分攤表）</button>`);
    return b.join("");
  }

  async function batchNames() {
    const all = (await run(() => get(`/api/v2/batches?case_id=${V2.caseId}`))) || [];
    return Object.fromEntries(all.map((b) => [b.id, b.batch_no]));
  }

  async function formDetailHtml(f) {
    const names = await batchNames();
    const sets = (await run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))) || [];
    const remain = Object.fromEntries(sets.map((s) => [s.id, s.remaining]));
    const lines = numbered(f.lines.map((l) => ({ ...l, amountN: l.amount, left: remain[l.settlement_id] })), "L");
    const payees = numbered(f.payees, "P");
    const dept = await run(() => get(`/api/v2/forms/${f.id}/dept-amounts`)) || {};
    const deptRows = numbered(Object.entries(dept).map(([id, v]) => ({ name: unitName(id), v })), "S");
    const newer = V2.ov.forms.find((x) => x.replaces_form_id === f.id);
    const banner = f.status === "returned" ? `<div class="v2-msg warn"><b>已退回：${esc(f.return_reason)}</b>　退回人 ${esc(f.returned_by || "")}・${esc((f.returned_at || "").slice(0, 16))}</div>` :
      f.status === "void" ? `<div class="v2-msg info">已作廢：${esc(f.void_reason)}${newer ? `　取代它的新單：${link("pick-form", `data-id="${esc(newer.id)}"`, esc(newer.form_no))}` : ""}</div>` : "";
    const formula = (label, v) => link("why-total", `data-label="${esc(label)}"`, money(v));
    return `${banner}<div class="v2-card"><div class="v2-head"><div class="v2-row"><b style="font-size:18px">${esc(f.form_no)}</b>${tag(FORM_STATE, f.status)}
      <span class="v2-sub">申請人 ${esc(f.applicant || "—")}・${esc(f.apply_dept || "—")}・申請日 ${esc(f.apply_date || "—")}・核銷月份 ${esc(f.settle_month || "—")}・付款 ${esc(PAY[f.payment_method] || "未填")}</span></div>
      <div class="v2-row">${toolbar(f)}</div></div><p class="v2-note">按「…」的動作會先問原因；「開更正單」會同時把這張作廢、開一張新草稿。</p></div>
      <section class="v2-card"><h2>申請明細（原表最多 5 列）</h2>${table("form-lines", [NO, { k: "item_name", label: "項目" },
        { k: "snap_invoice_no", label: "引用請款", html: (r) => link("period", `data-id="${esc(r.settlement_id)}"`, esc(r.snap_invoice_no || "請款 " + r.settlement_id)) },
        { k: "cost_target_type", label: "費用歸屬", html: (r) => r.cost_target_type === "batch" ? `分攤批次 ${link("pick-batch-go", `data-id="${esc(r.allocation_batch_id)}"`, esc(names[r.allocation_batch_id] || r.allocation_batch_id))}` : esc(r.dept_name) },
        { k: "amountN", label: "金額", num: true, html: (r) => money(r.amount) }, { k: "left", label: "請款剩餘", num: true, html: (r) => money(r.left) },
        { k: "payee", label: "受款人" }, { k: "payee_key", label: "統編／員編" }], lines, "", "申請明細")}</section>
      <div class="v2-split"><section class="v2-card"><h2>每位受款人的扣款與實付</h2>${table("form-payees", [NO, { k: "payee", label: "受款人", html: (r) => `${esc(r.payee)}（${esc(r.payee_key)}）` },
        { k: "gross_amount", label: "請款", num: true, html: (r) => money(r.gross_amount) }, { k: "tax_withheld", label: "代扣稅款", num: true, html: (r) => money(r.tax_withheld) },
        { k: "nhi_withheld", label: "補充保費", num: true, html: (r) => money(r.nhi_withheld) }, { k: "advance_offset", label: "暫借款", num: true, html: (r) => money(r.advance_offset) },
        { k: "net_payable", label: "實付", num: true, html: (r) => `<b>${money(r.net_payable)}</b>` }], payees, "", "受款人扣款")}</section>
      <section class="v2-card"><h2>原表合計（系統自動算）</h2><div class="v2-grid2" style="font-size:15px">
        <span>合計 F10</span><b style="text-align:right">${formula("F10", f.total_amount)}</b><span>代扣稅款 F11</span><span style="text-align:right">${formula("F11", f.tax_withheld)}</span>
        <span>代扣補充保費 F12</span><span style="text-align:right">${formula("F12", f.nhi_withheld)}</span><span>暫借款 F13</span><span style="text-align:right">${formula("F13", f.advance_offset)}</span>
        <b>實付款 F14</b><b style="text-align:right;font-size:20px">${formula("F14", f.net_payable)}</b></div></section></div>
      <section class="v2-card"><details><summary style="cursor:pointer;font-weight:700">這張單各部門分到多少：${deptRows.length} 個部門，合計 ${money(Object.values(dept).reduce((a, b) => a + b, 0))}（點開看明細）</summary>
      ${table("form-dept", [NO, { k: "name", label: "部門" }, { k: "v", label: "本次分攤", num: true, html: (r) => money(r.v) }], deptRows, "", "各部門本次分攤")}</details></section>`;
  }

  async function formEditorHtml(f) {
    const sets = (await run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))) || [];
    const names = await batchNames();
    if (!V2.formDraft || V2.formDraft.id !== (f && f.id)) {
      V2.formDraft = f ? {
        id: f.id, header: { apply_date: f.apply_date, settle_month: f.settle_month, applicant: f.applicant, apply_dept: f.apply_dept, payment_method: f.payment_method || "transfer", note: f.note },
        lines: f.lines.map((l) => ({ settlement_id: l.settlement_id, item_name: l.item_name, amount: String(l.amount), cost_target_type: l.cost_target_type, allocation_batch_id: l.allocation_batch_id, unit_master_id: l.unit_master_id, dept_name: l.dept_name, payee_type: l.payee_type, payee: l.payee, vendor_tax_id: l.vendor_tax_id, employee_no: l.employee_no })),
        payees: f.payees.map((p) => ({ payee_key: p.payee_key, tax_withheld: String(p.tax_withheld), nhi_withheld: String(p.nhi_withheld), advance_offset: String(p.advance_offset) })),
      } : (V2.formDraft || { id: null, header: newHeader(), lines: [], payees: [] });
    }
    const d = V2.formDraft;
    const banner = f && f.status === "returned" ? `<div class="v2-msg warn"><b>已退回：${esc(f.return_reason)}</b>　改好明細後按「重新送出」。</div>` : "";
    const setOpts = (sel) => sets.map((s) => `<option value="${esc(s.id)}" ${Number(sel) === s.id ? "selected" : ""}>${esc(s.invoice_no || "請款 " + s.id)}（請款 ${money(s.claim_amount)}，剩 ${money(s.remaining)}）</option>`).join("");
    const batchOpts = (sid, sel) => { const s = sets.find((x) => x.id === Number(sid)); const avail = s ? s.batches : []; return avail.map((b) => `<option value="${esc(b.id)}" ${Number(sel) === b.id ? "selected" : ""}>${esc(b.batch_no)}（覆蓋這筆 ${money(b.covered)}）</option>`).join(""); };
    const unitOpts = (sel) => V2.units.map((u) => `<option value="${esc(u.id)}" ${Number(sel) === u.id ? "selected" : ""}>${esc(u.code)} ${esc(u.name)}</option>`).join("");
    const lineRows = d.lines.map((l, i) => `<tr><td class="no">L${i + 1}</td>
      <td><input type="text" aria-label="L${i + 1} 項目" data-act="fl" data-i="${i}" data-f="item_name" value="${esc(l.item_name || "")}" placeholder="項目"></td>
      <td><select aria-label="L${i + 1} 引用請款" data-act="fl" data-i="${i}" data-f="settlement_id"><option value="">選請款</option>${setOpts(l.settlement_id)}</select></td>
      <td><select aria-label="L${i + 1} 費用歸屬" data-act="fl" data-i="${i}" data-f="cost_target_type"><option value="batch" ${l.cost_target_type === "batch" ? "selected" : ""}>引用分攤批次</option><option value="dept" ${l.cost_target_type === "dept" ? "selected" : ""}>直接掛部門</option></select>
        ${l.cost_target_type === "dept" ? `<select aria-label="L${i + 1} 部門" data-act="fl" data-i="${i}" data-f="unit_master_id"><option value="">選部門</option>${unitOpts(l.unit_master_id)}</select>` : `<select aria-label="L${i + 1} 分攤批次" data-act="fl" data-i="${i}" data-f="allocation_batch_id"><option value="">${l.settlement_id ? "選批次" : "先選請款"}</option>${batchOpts(l.settlement_id, l.allocation_batch_id)}</select>${l.settlement_id && !batchOpts(l.settlement_id, null) ? '<div class="v2-note">這筆請款還沒有鎖定的分攤批次：請助理先分攤，或改成直接掛部門</div>' : ""}`}</td>
      <td class="num"><input type="text" inputmode="numeric" class="amt" aria-label="L${i + 1} 金額" data-act="fl" data-i="${i}" data-f="amount" value="${esc(l.amount ?? "")}"></td>
      <td><select aria-label="L${i + 1} 受款人類型" data-act="fl" data-i="${i}" data-f="payee_type"><option value="vendor" ${l.payee_type !== "employee" ? "selected" : ""}>廠商</option><option value="employee" ${l.payee_type === "employee" ? "selected" : ""}>員工</option></select>
        <input type="text" aria-label="L${i + 1} 受款人" data-act="fl" data-i="${i}" data-f="payee" value="${esc(l.payee || "")}" placeholder="受款人" style="width:120px"></td>
      <td><input type="text" aria-label="L${i + 1} ${l.payee_type === "employee" ? "員工編號" : "統編"}" data-act="fl" data-i="${i}" data-f="${l.payee_type === "employee" ? "employee_no" : "vendor_tax_id"}" value="${esc(l.payee_type === "employee" ? (l.employee_no || "") : (l.vendor_tax_id || ""))}" placeholder="${l.payee_type === "employee" ? "員工編號" : "統編 8 碼"}" style="width:110px"></td>
      <td>${link("fl-del", `data-i="${i}" aria-label="刪除 L${i + 1}"`, "刪")}</td></tr>`).join("");
    const keys = payeeKeys(d);
    const payRows = keys.map((k, i) => { const p = d.payees.find((x) => x.payee_key === k) || {}; return `<tr><td class="no">P${i + 1}</td><td>${esc(payeeName(d, k))}（${esc(k)}）</td>
      ${[["tax_withheld", "代扣稅款"], ["nhi_withheld", "補充保費"], ["advance_offset", "暫借款"]].map(([fld, lab]) => `<td class="num"><input type="text" inputmode="numeric" class="amt" aria-label="${esc(k)} ${lab}" data-act="fp" data-key="${esc(k)}" data-f="${fld}" value="${esc(p[fld] ?? "0")}"></td>`).join("")}</tr>`; }).join("");
    const h = d.header;
    const isNew = !d.id;
    return `${banner}<section class="v2-card"><div class="v2-head"><h2>${isNew ? "新的核銷申請單" : esc(f.form_no) + "（" + esc((FORM_STATE[f.status] || [f.status])[0]) + "，可以修改）"}</h2>
      <div class="v2-row"><button type="button" class="v2-btn" data-act="form-save">${isNew ? "存成草稿" : "儲存"}</button>
      ${!isNew ? `<button type="button" class="v2-btn primary" data-act="form-submit" data-id="${esc(d.id)}">${f.status === "returned" ? "重新送出" : "送出"}</button><button type="button" class="v2-btn" data-act="form-void" data-id="${esc(d.id)}">作廢…</button>` : ""}
      ${isNew ? `<button type="button" class="v2-btn" data-act="form-cancel">取消</button>` : ""}</div></div>
      <div class="v2-grid2"><label class="field">申請人<input type="text" data-act="fh" data-f="applicant" value="${esc(h.applicant || "")}"></label>
      <label class="field">申請部門<input type="text" data-act="fh" data-f="apply_dept" value="${esc(h.apply_dept || "")}"></label>
      <label class="field">申請日期<input type="text" data-act="fh" data-f="apply_date" value="${esc(h.apply_date || "")}" placeholder="YYYY-MM-DD"></label>
      <label class="field">核銷月份<input type="text" data-act="fh" data-f="settle_month" value="${esc(h.settle_month || "")}" placeholder="YYYY-MM"></label>
      <label class="field">付款方式<select data-act="fh" data-f="payment_method">${Object.entries(PAY).map(([k, l]) => `<option value="${k}" ${h.payment_method === k ? "selected" : ""}>${l}</option>`).join("")}</select></label>
      <label class="field">用途說明<input type="text" data-act="fh" data-f="note" value="${esc(h.note || "")}"></label></div></section>
      <section class="v2-card"><div class="v2-head"><h2>申請明細（原表最多 5 列）</h2><button type="button" class="v2-btn dashed" data-act="fl-add" ${d.lines.length >= 5 ? "disabled" : ""}>＋ 加一列</button></div>
      <div class="v2-tablebox"><table><caption class="v2-sr">申請明細編輯</caption><thead><tr><th scope="col">項次</th><th scope="col">項目</th><th scope="col">引用請款（剩餘）</th><th scope="col">費用歸屬（二選一）</th><th scope="col" class="num">金額</th><th scope="col">受款人</th><th scope="col">統編／員編</th><th scope="col"><span class="v2-sr">刪除</span></th></tr></thead>
      <tbody>${lineRows || `<tr><td colspan="8" class="v2-note">還沒有明細，按「＋ 加一列」。</td></tr>`}</tbody></table></div></section>
      ${d.lines.length ? `<div class="v2-msg info" role="note">送出後交件包要附：申請單、${[...new Set(d.lines.map((l) => { const st = sets.find((x) => x.id === Number(l.settlement_id)); return st ? `發票 ${st.invoice_no || "請款 " + st.id}` : ""; }).filter(Boolean))].join("、")}${d.lines.some((l) => l.cost_target_type === "batch" && l.allocation_batch_id) ? "、分攤表" : ""}${V2.ov.contracts.length ? "、合約" : ""}。</div>` : ""}
      <div class="v2-msg info" role="status" id="v2-live-total">${liveTotals(d)}</div>
      <section class="v2-card"><h2>每位受款人的扣款（實付不能小於 0）</h2><div class="v2-tablebox"><table><caption class="v2-sr">受款人扣款編輯</caption><thead><tr><th scope="col">項次</th><th scope="col">受款人</th><th scope="col" class="num">代扣稅款</th><th scope="col" class="num">補充保費</th><th scope="col" class="num">暫借款</th></tr></thead>
      <tbody>${payRows || `<tr><td colspan="5" class="v2-note">明細填了統編或員編後，這裡會出現受款人。</td></tr>`}</tbody></table></div></section>`;
  }

  function newHeader() {
    const t = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    let dept = "";
    try { dept = localStorage.getItem("v2.applyDept") || ""; } catch (_e) { dept = ""; }
    return { payment_method: "transfer", apply_date: `${t.getFullYear()}-${pad(t.getMonth() + 1)}-${pad(t.getDate())}`,
      settle_month: `${t.getFullYear()}-${pad(t.getMonth() + 1)}`, applicant: (V2.me && V2.me.display_name) || "", apply_dept: dept };
  }

  function autoItem(st) {
    const e = V2.ov && V2.ov.expenses.find((x) => x.id === st.expense_id);
    return `${(e && e.expense_name) || "費用"} ${st.settle_month || ""}`.trim();
  }

  // C02 編輯時即時試算 F10 與每位受款人實付
  function liveTotals(d) {
    const num = (v) => Number(String(v ?? "").replace(/,/g, "")) || 0;
    const f10 = d.lines.reduce((x, l) => x + num(l.amount), 0);
    const per = payeeKeys(d).map((k) => {
      const gross = d.lines.filter((l) => ((l.payee_type === "employee" ? l.employee_no : l.vendor_tax_id) || "").trim() === k).reduce((x, l) => x + num(l.amount), 0);
      const p = d.payees.find((x) => x.payee_key === k) || {};
      const net = gross - num(p.tax_withheld) - num(p.nhi_withheld) - num(p.advance_offset);
      return `${esc(payeeName(d, k))}：請款 ${money(gross)}，實付 <b style="color:${net < 0 ? "var(--v2-err)" : "inherit"}">${money(net)}</b>${net < 0 ? "（不能小於 0）" : ""}`;
    });
    return `F10 合計 <b>${money(f10)}</b>${per.length ? "　｜　" + per.join("　｜　") : ""}`;
  }

  function payeeName(d, k) {
    const l = d.lines.find((x) => ((x.payee_type === "employee" ? x.employee_no : x.vendor_tax_id) || "").trim() === k);
    return (l && l.payee) || k;
  }

  function payeeKeys(d) { return [...new Set(d.lines.map((l) => ((l.payee_type === "employee" ? l.employee_no : l.vendor_tax_id) || "").trim()).filter(Boolean))]; }

  function formPayload() {
    const d = V2.formDraft;
    const lines = d.lines.map((l, i) => {
      const amt = parseMoney(l.amount);
      if (amt === null || amt <= 0) throw new Error(`L${i + 1} 的金額要填正的整數（可以有逗號）`);
      const o = { settlement_id: l.settlement_id ? Number(l.settlement_id) : null, item_name: l.item_name || "", amount: amt,
        cost_target_type: l.cost_target_type || "batch", payee_type: l.payee_type || "vendor", payee: l.payee || "" };
      if (o.cost_target_type === "batch") o.allocation_batch_id = l.allocation_batch_id ? Number(l.allocation_batch_id) : null;
      else { o.unit_master_id = l.unit_master_id ? Number(l.unit_master_id) : null; o.dept_name = l.dept_name || ""; }
      if (o.payee_type === "employee") { o.employee_no = (l.employee_no || "").trim(); o.vendor_tax_id = ""; } else { o.vendor_tax_id = (l.vendor_tax_id || "").trim(); o.employee_no = ""; }
      return o;
    });
    const keys = new Set(payeeKeys(d));
    const payees = d.payees.filter((p) => keys.has(p.payee_key)).map((p) => {     // 已經不在明細的受款人扣款丟掉
      const out = { payee_key: p.payee_key };
      for (const [fld, lab] of [["tax_withheld", "代扣稅款"], ["nhi_withheld", "補充保費"], ["advance_offset", "暫借款"]]) {
        const n = parseMoney(p[fld]);
        if (n === null) throw new Error(`受款人 ${p.payee_key} 的${lab}要填 0 以上整數（可以有逗號）`);
        out[fld] = n;
      }
      return out;
    });
    return { header: d.header, lines, payees };
  }

  // 交件包
  async function deliveryHtml() {
    const forms = V2.ov.forms.filter((f) => ["submitted", "returned", "sent_to_accounting"].includes(f.status));
    if (!forms.length) return `<div class="v2-empty"><span>還沒有送出的申請單，送出後才會有交件包。</span><button type="button" class="v2-btn primary" data-act="tab" data-tab="form">去申請單</button></div>`;
    const cur = forms.find((f) => f.id === V2.deliveryFormId) || forms.find((f) => f.status === "submitted") || forms[0];
    V2.deliveryFormId = cur.id;
    const pkg = await run(() => get(`/api/v2/forms/${cur.id}/package`));
    if (!pkg) return "";
    const docs = Object.fromEntries(((await run(() => get(`/api/v2/cases/${V2.caseId}/documents`))) || []).map((x) => [x.id, x.file_name]));
    const live = cur.status === "submitted" || cur.status === "returned";
    const req = pkg.items.filter((i) => i.required && !i.obsolete);
    const done = req.filter((i) => i.received && i.verified).length;
    const selfIds = new Set(pkg.self_checked.map((i) => i.id));
    const rows = numbered(pkg.items.map((i) => ({ ...i, kind: i.obsolete ? "不需要" : i.required ? "必附" : "選填" })), "D");
    const box = (r, f2) => {
      const lock = f2 === "received" ? (!live || r.obsolete || r.verified || !canEdit()) : (!live || r.obsolete || !r.received || !reviewer() || !canEdit());
      const who = f2 === "received" ? (r.received ? `${r.received_by} ${(r.received_at || "").slice(5, 10)}` : "還沒收到") : (r.verified ? `${r.verified_by} ${(r.verified_at || "").slice(5, 10)}` : "還沒核對");
      const lab = `${r._no} ${f2 === "received" ? "收到" : "核對過"}`;
      return `<label class="v2-row"><input type="checkbox" aria-label="${esc(lab)}" data-act="dl-${f2}" data-id="${esc(r.id)}" ${r[f2] ? "checked" : ""} ${lock ? "disabled" : ""} style="width:20px;height:20px"><span class="v2-note">${esc(who)}</span>${f2 === "verified" && selfIds.has(r.id) ? '<span class="v2-tag warn">自送自核</span>' : ""}</label>`;
    };
    const cols = [NO, { k: "kind", label: "類型", html: (r) => `<span class="v2-tag ${r.kind === "必附" ? "ok" : ""}">${esc(r.kind)}</span>` },
      { k: "doc_label", label: "文件", html: (r) => `${esc(r.doc_label)} ${esc(r.note)}` }, { k: "received", label: "收到", html: (r) => box(r, "received") },
      { k: "verified", label: "核對過", html: (r) => box(r, "verified") },
      { k: "document_id", label: "檔案", html: (r) => r.document_id ? esc(docs[r.document_id] || `文件 ${r.document_id}`) : "—" },
      { k: "x", label: "動作", nosort: true, html: (r) => (live && canEdit() && !r.obsolete ? link("dl-attach", `data-id="${esc(r.id)}"`, r.document_id ? "換檔案" : "掛檔案") : "") + (live && !r.required && canEdit() ? " " + link("dl-remove", `data-id="${esc(r.id)}"`, "刪除") : "") }];
    const missing = pkg.missing.map((m) => `${m.doc_label}${m.note ? " " + m.note : ""}（${m.reason}）`).join("、");
    const head = cur.status === "sent_to_accounting" ? `<div class="v2-msg ok">這張已交會計（${esc(cur.form_no)}），交件包只能看。</div>` :
      `<section class="v2-next" style="background:${pkg.ready ? "var(--v2-ok-bg)" : "var(--v2-warn-bg)"}"><div><b>${req.length} 項必附文件，${done} 項已核對</b><br>${pkg.ready ? "都核對過了，可以交會計。" : esc("還差：" + missing)}
        ${pkg.self_checked.length ? `<br><span style="color:var(--v2-warn)">⚠ 有 ${pkg.self_checked.length} 項是送出的人自己核對的，交會計時會標示給主管看</span>` : ""}</div>
        <button type="button" class="v2-btn primary" data-act="form-send" data-id="${esc(cur.id)}" ${pkg.ready && reviewer() && canEdit() ? "" : "disabled"}>${reviewer() ? "交會計" : "交會計（助理或主管）"}</button></section>`;
    const pick = forms.length > 1 ? `<label class="v2-row" style="font-size:14px">哪一張申請單 <select data-act="dl-form" aria-label="哪一張申請單的交件包">${forms.map((f) => `<option value="${esc(f.id)}" ${f.id === cur.id ? "selected" : ""}>${esc(f.form_no)}（${esc((FORM_STATE[f.status] || [f.status])[0])}）</option>`).join("")}</select></label>` : "";
    const bulk = live && canEdit() ? `<button type="button" class="v2-btn" data-act="dl-all" data-f="received">必附全部標成收到</button>${reviewer() ? `<button type="button" class="v2-btn" data-act="dl-all" data-f="verified">收到的全部標成核對過</button>` : ""}` : "";
    return `${pick}${head}<section class="v2-card"><div class="v2-head"><h2>文件清單（必附的由系統依申請單自動列出）</h2><div class="v2-row">${bulk}${live && canEdit() ? `<button type="button" class="v2-btn dashed" data-act="dl-add" data-id="${esc(cur.id)}">＋ 加選填文件</button>` : ""}</div></div>
      ${table("dl-items", cols, rows, "", "交件文件")}<p class="v2-note">已核對的項目，「收到」會鎖住（要先由主管或助理取消核對）。申請單改過，「申請單」那一項會自動變回待核對；不再需要的項目標「不需要」、不擋交會計。</p></section>
      <section class="v2-card"><div class="v2-head"><h2>要交給會計的檔案</h2>${["submitted", "sent_to_accounting"].includes(cur.status) ? `<button type="button" class="v2-btn" data-act="export" data-id="${esc(cur.id)}">匯出原格式 Excel（申請單＋分攤表）</button>` : `<span class="v2-note">退回的單要重新送出後才能匯出</span>`}</div><p class="v2-note">版面與公式跟原本的 Excel 一樣，打開會自己算。</p></section>`;
  }

  async function attachDrawer(itemId) {
    const docs = (await run(() => get(`/api/v2/cases/${V2.caseId}/documents`))) || [];
    drawer("掛檔案", docs.length ? `<p class="v2-note">選這個案件在 V1「文件」裡的檔案：</p>${table("attach", [NO, { k: "file_name", label: "檔名" }, { k: "document_type", label: "類型" },
      { k: "x", label: "", nosort: true, html: (r) => link("dl-attach-pick", `data-id="${esc(itemId)}" data-doc="${esc(r.id)}"`, "選這個") }], numbered(docs, "F"))}` :
      `<div class="v2-empty"><span>這個案件在 V1 還沒有文件。</span><button type="button" class="v2-btn" data-act="v1-cases">去 V1 上傳文件</button></div>`);
  }

  // ── 全部門總覽（部長／處長／助理；放在待辦最上面） ─
  async function summaryHtml() {
    const y = V2.sumYear || "";
    const s = await run(() => get(`/api/v2/summary${y ? "?year=" + encodeURIComponent(y) : ""}`));
    if (!s) return "";
    V2.summary = s;
    const k = s.kpi;
    const cards = [["T1", "已請款", k.claimed, `${s.cases} 個案件`, "claimed"], ["T2", "已交會計", k.sent, "部門已結案", "sent"],
      ["T3", "核銷進行中", k.in_progress, `退回 ${s.returned} 張`, "progress"], ["T4", "還沒分攤", k.unallocated, s.self_checked ? `自送自核 ${s.self_checked} 張` : "", "unallocated"]];
    const depts = numbered(s.departments, "U");
    const att = numbered(s.attention, "N");
    const thisYear = String(new Date().getFullYear());
    return `<section class="v2-card"><div class="v2-head"><h2>全部門總覽（看得到的案件）</h2>
      <label class="v2-row" style="font-size:14px">年度 <select data-act="sum-year" aria-label="總覽年度"><option value="">全部</option>${[thisYear, String(+thisYear + 1), String(+thisYear - 1)].map((yy) => `<option ${yy === y ? "selected" : ""}>${yy}</option>`).join("")}</select></label></div>
      <div class="v2-kpis">${cards.map(([no, l, v, sub, key]) => `<button type="button" class="v2-kpi" data-act="sum-kpi" data-key="${key}" aria-label="${l} ${money(v)}，點看明細"><span>${no}　${l}</span><b>${money(v)}</b><small>${esc(sub)}</small></button>`).join("")}</div>
      <div class="v2-split"><div><h3 style="margin:4px 0;font-size:15px">各部門本期分攤（送出以上）</h3>${table("sum-dept", [NO, { k: "name", label: "部門" }, { k: "amount", label: "金額", num: true, html: (r) => money(r.amount) }], depts, "", "各部門分攤")}</div>
      <div><h3 style="margin:4px 0;font-size:15px">需要注意（停 3 天以上、退回、超過合約）</h3>${table("sum-att", [NO, { k: "kind", label: "類型", html: (r) => `<span class="v2-tag warn">${esc(r.kind)}</span>` },
        { k: "case", label: "案件", html: (r) => link("wb-go", `data-case="${esc(r.case_id)}" data-tab="${r.form_id ? "form" : "overview"}" data-form="${esc(r.form_id || "")}"`, esc(r.case)) },
        { k: "detail", label: "說明" }, { k: "days", label: "天", num: true, html: (r) => r.days === null || r.days === undefined ? "—" : esc(r.days) }], att, "", "需要注意")}</div></div>
      <p class="v2-note">各承辦手上的待辦：${s.handlers.map((h) => `${esc(h.handler)} ${h.count} 筆`).join("、") || "沒有"}</p></section>`;
  }

  async function sumKpiDrawer(key) {
    const sets = [];
    for (const c of (await run(() => get("/api/v2/cases"))) || []) {
      const rows = (await run(() => get(`/api/v2/cases/${c.id}/settlements`))) || [];
      rows.forEach((s) => sets.push({ ...s, case: `${c.case_code} ${c.title}`, case_id: c.id }));
    }
    const y = V2.sumYear || "";
    const val = { claimed: "claim_amount", sent: "sent", progress: "in_progress", unallocated: "free" }[key];
    const rows = numbered(sets.filter((s) => (!y || (s.settle_month || "").startsWith(y)) && s[val] > 0).map((s) => ({ ...s, v: s[val] })), "R");
    drawer({ claimed: "已請款明細", sent: "已交會計明細", progress: "核銷進行中明細", unallocated: "還沒分攤明細" }[key],
      table("sumk-" + key, [NO, { k: "case", label: "案件", html: (r) => link("wb-go", `data-case="${esc(r.case_id)}" data-tab="overview"`, esc(r.case)) },
        { k: "invoice_no", label: "發票" }, { k: "settle_month", label: "月份" }, { k: "v", label: "金額", num: true, html: (r) => money(r.v) }], rows,
        `<tr><td colspan="4">合計</td><td class="num">${money(rows.reduce((a, r) => a + r.v, 0))}</td></tr>`));
  }

  // ── 我的待辦 ───────────────────────────────────────
  async function renderWorkbench(refetch) {
    const root = document.getElementById("v2-wb-root");
    if (!root) return;
    await ensureMe();
    if (refetch || !V2.wb.data) V2.wb.data = await run(() => get(`/api/v2/workbench${V2.wb.mine ? "?mine=true" : ""}`));
    const w = V2.wb.data;
    if (!w) { paint(root, shell("")); return; }
    const names = { W1: "請款待分攤", W2: "分攤草稿待鎖定", W3: "申請單草稿／退回", W4: "交件包待核對", W5: "可以交會計" };
    const notes = { W3: (rows) => rows.filter((r) => r.tag === "退回").length ? `含退回 ${rows.filter((r) => r.tag === "退回").length} 筆` : "",
      W4: (rows) => rows.filter((r) => r.self_checked).length ? `含自送自核 ${rows.filter((r) => r.self_checked).length} 筆` : "" };
    const lanes = Object.keys(names).map((k) => `<button type="button" class="v2-lane" aria-pressed="${V2.wb.lane === k}" data-act="lane" data-lane="${k}"><span>${k}　${names[k]}</span><b>${w.counts[k]}</b><span style="color:var(--v2-warn)">${esc((notes[k] || (() => ""))(w.lanes[k]))}</span></button>`).join("");
    const handlers = [...new Set(Object.values(w.lanes).flat().map((r) => r.handler).filter(Boolean))];
    const rowsAll = numbered(w.lanes[V2.wb.lane], V2.wb.lane + "-");
    const qText = (V2.wb.q || "").trim();
    const rows = rowsAll.filter((r) => (!V2.wb.handler || r.handler === V2.wb.handler)
      && (!qText || `${r.case} ${r.ref} ${r.why}`.includes(qText)));
    const summary = reviewer() || (V2.me && V2.me.read_only) ? await summaryHtml() : "";
    const readOnly = V2.me && V2.me.read_only;
    const reviewerLane = ["W1", "W2", "W5"].includes(V2.wb.lane);
    const waitOnly = readOnly || (!reviewer() && reviewerLane);
    const target = { W1: "allocation", W2: "allocation", W3: "form", W4: "delivery", W5: "delivery" }[V2.wb.lane];
    const cols = [NO, { k: "tag", label: "標記", html: (r) => r.tag ? `<span class="v2-tag ${r.tag === "退回" ? "warn" : ""}">${esc(r.tag)}</span>` : (r.self_checked ? '<span class="v2-tag warn">自送自核</span>' : "") },
      { k: "case", label: "案件" }, { k: "ref", label: "單號／發票" }, { k: "handler", label: "承辦" },
      { k: "amount", label: "金額", num: true, html: (r) => money(r.amount) }, { k: "why", label: "原因／還差什麼" }, { k: "days", label: "停了幾天", num: true, html: (r) => r.days === null || r.days === undefined ? "—" : `${esc(r.days)} 天` },
      { k: "go", label: "", nosort: true, html: (r) => waitOnly ? '<span class="v2-note">等助理或主管處理（追蹤中）</span>' : link("wb-go", `data-case="${esc(r.case_id)}" data-tab="${target}" data-form="${esc(r.form_id || "")}" data-batch="${esc(r.batch_id || "")}"`, "去處理 ›") }];
    paint(root, shell(`<div class="v2-head"><div><h1 style="margin:0;font-size:24px">我的待辦（核銷）</h1><div class="v2-sub">點數字看是哪幾筆，再點一筆直接進那個案件的那一頁。</div></div>
      <div class="v2-row"><div class="v2-row" role="radiogroup" aria-label="看誰的"><label class="v2-chip"><input type="radio" name="v2-scope" data-act="wb-scope" value="all" ${V2.wb.mine ? "" : "checked"}> 全部看得到的</label>
      <label class="v2-chip"><input type="radio" name="v2-scope" data-act="wb-scope" value="mine" ${V2.wb.mine ? "checked" : ""}> 我經手的</label></div>
      <label class="v2-row" style="font-size:14px">承辦 <select data-act="wb-handler" aria-label="依承辦篩選"><option value="">全部</option>${handlers.map((h) => `<option ${h === V2.wb.handler ? "selected" : ""}>${esc(h)}</option>`).join("")}</select></label>
      <label class="v2-row" style="font-size:14px">找 <input type="text" data-act="wb-q" aria-label="用案號、單號或發票找" placeholder="案號／單號／發票" value="${esc(V2.wb.q || "")}" style="width:160px"></label></div></div>
      ${summary}<div class="v2-lanes">${lanes}</div><section class="v2-card"><h2>${V2.wb.lane} ${names[V2.wb.lane]}（${rows.length} 筆）</h2>${table("wb-" + V2.wb.lane, cols, rows, "", names[V2.wb.lane])}</section>`));
  }

  // ── 事件 ───────────────────────────────────────────
  // ── 匯入助理原本的 附件三 費用核銷申請書＋附件四 費用分攤表 ──
  // 2026-11-28 Antigravity 檢核後：綁定案件、換檔清選擇、處理中鎖住、預覽結果原樣帶回確認（資料變了後端會擋）。
  const IMP_MAX = 5 * 1024 * 1024;
  function readB64(file) {
    return new Promise((ok, bad) => {
      const r = new FileReader();
      r.onload = () => ok(String(r.result).split(",")[1] || "");
      r.onerror = () => bad(new Error("檔案讀不到，請重新選檔"));
      r.readAsDataURL(file);
    });
  }
  function impBody() {
    const m = V2.imp, p = m.preview;
    return { case_id: m.caseId, form_b64: m.form || "", alloc_b64: m.alloc || "", filename: m.formName || "",
      settlement_ids: m.sids, create_missing_units: !!m.mkUnits, allow_duplicate: !!m.dup,
      confirm_units: (p && p.allocation && p.allocation.to_create) || [] };
  }
  function impDrawer(errText) {
    const m = V2.imp, p = m.preview;
    let res = "";
    if (p) {
      const errs = p.errors.length ? `<div class="v2-msg err" role="alert" id="imp-errs"><b>還不能匯入（${p.errors.length} 項）</b><ol>${p.errors.map((x) => `<li>${esc(x)}</li>`).join("")}</ol></div>` : `<div class="v2-msg ok" role="status">檢查通過，可以匯入。</div>`;
      const warns = p.warnings.length ? `<div class="v2-msg info"><b>請留意</b><ol>${p.warnings.map((x) => `<li>${esc(x)}</li>`).join("")}</ol></div>` : "";
      const lines = numbered(p.lines.map((l, i) => ({ ...l, i, ptype: l.payee_type === "employee" ? "員工" : "廠商" })), "L");
      const lcols = [NO, { k: "item_name", label: "項目" }, { k: "dept", label: "費用歸屬部門" }, { k: "amount", label: "金額", num: true, html: (r) => money(r.amount) },
        { k: "payee", label: "受款人", html: (r) => `${esc(r.payee)}<br><small>${esc(r.ptype)} ${esc(r.ident)}</small>` },
        { k: "settlement_id", label: "對到的請款", nosort: true, html: (r) => `<select data-act="imp-sid" data-i="${r.i}" aria-label="明細第 ${r.i + 1} 列對到哪一筆請款" ${m.busy ? "disabled" : ""}><option value="">（請選）</option>${r.candidates.map((c) => `<option value="${esc(c.id)}" ${c.id === r.settlement_id ? "selected" : ""}>${esc(c.invoice_no || "請款 " + c.id)}・${esc(c.settle_month || "")}・${esc(c.expense_name || "")}・${esc(c.vendor || "")}・請款 ${money(c.claim_amount)}・可用 ${money(c.remaining)}</option>`).join("")}</select>` }];
      const a = p.allocation;
      const units = a ? numbered(a.units, "U") : [];
      const ucols = [NO, { k: "code", label: "代號" }, { k: "name", label: "部門" }, { k: "headcount", label: "人數", num: true },
        { k: "amount", label: "原檔金額", num: true, html: (r) => money(r.amount) },
        { k: "computed", label: "系統重算", num: true, html: (r) => (r.computed === undefined || r.computed === null ? "—" : r.computed === r.amount ? money(r.computed) : `<b style="color:var(--v2-err)">${money(r.computed)}</b>`) },
        { k: "status", label: "單位主檔", html: (r) => (r.status === "對到" ? "對到" : `<b>${esc(r.status)}</b>`) }];
      const f = p.form, d = p.deductions;
      const dupErr = p.errors.some((x) => x.includes("已經匯入過"));
      res = `${errs}${warns}<h3>申請書（${esc(f.sheet)}）</h3><p class="v2-sub">申請單位 ${esc(f.apply_dept || "—")}・申請日期 ${esc(f.apply_date || "（空白，匯入後可補）")}・付款 ${esc(PAY[f.payment_method] || "（沒勾）")}</p>
        <p class="v2-sub">合計 ${money(p.total)}・代扣稅款 ${money(d.tax_withheld)}・代扣補充保費 ${money(d.nhi_withheld)}・暫借款 ${money(d.advance_offset)}・實付款 <b>${money(p.net)}</b></p>
        ${table("imp-lines", lcols, lines, "", "申請書明細")}<p class="v2-note" style="white-space:pre-line">用途說明：${esc(f.note || "—")}</p>
        ${a ? `<h3>分攤表（${esc(a.sheet)}，合計 ${money(a.total)}）</h3>${a.rule_label ? `<p class="v2-sub">尾差規則：${esc(a.rule_label)}（照原檔對出來的）</p>` : ""}${(a.to_create || []).length ? `<p class="v2-sub">匯入時會在單位主檔新建 ${a.to_create.length} 個單位：${esc(a.to_create.map((x) => x.split("|")[1]).join("、"))}</p>` : ""}${table("imp-units", ucols, units, "", "分攤表各部門")}` : ""}
        ${dupErr ? `<p><label><input type="checkbox" data-act="imp-dup" ${m.dup ? "checked" : ""}> 確認不是重複匯入（同一份申請書要再匯一次）</label></p>` : ""}
        <p class="v2-note">匯入後：申請單是「草稿」，檢查後照平常流程送出；分攤批次會直接「鎖定」並佔用請款額度——如果之後作廢這張申請單，記得到「請款與分攤」把這個批次也作廢。</p>
        <div class="v2-row"><button type="button" class="v2-btn primary" data-act="imp-commit" ${p.can_commit && !m.busy ? "" : "disabled"}>確認匯入（建成草稿，檢查後再送出）</button>${errText ? `<span class="v2-msg err" role="alert">${esc(errText)}</span>` : ""}</div>`;
    }
    const err = errText && !p ? `<div class="v2-msg err" role="alert">${esc(errText)}</div>` : "";
    drawer("匯入原檔：附件三 費用核銷申請書＋附件四 費用分攤表", `${err}<p class="v2-note">直接用助理原本的 Excel（.xlsx，5MB 以內）。舊版 .xls 請先用 Excel「另存新檔」成 .xlsx。請款（發票）要先在費用登錄登錄好。</p>
      <p><label>附件三 費用核銷申請書 <input type="file" accept=".xlsx" data-act="imp-file" data-f="form"></label>${m.formName ? `<br><small>已選：${esc(m.formName)}</small>` : ""}</p>
      <p><label>附件四 費用分攤表（申請書寫「詳費用分攤表」時要附） <input type="file" accept=".xlsx" data-act="imp-file" data-f="alloc"></label>${m.allocName ? `<br><small>已選：${esc(m.allocName)}</small> <button type="button" class="linkish" data-act="imp-clear-alloc">清除</button>` : ""}</p>
      <p><label><input type="checkbox" data-act="imp-mk" ${m.mkUnits ? "checked" : ""}> 分攤表有單位主檔沒有的部門時，匯入時自動新建（只適用分攤表；申請書直接寫的部門要先在單位主檔建好）</label></p>
      <div class="v2-row"><button type="button" class="v2-btn" data-act="imp-preview" ${m.form && !m.busy ? "" : "disabled"}>${m.busy ? "處理中…" : "預覽（不會寫入）"}</button></div>${res}`);
    if (errText && p) document.querySelector("#v2-drawer [data-act=imp-commit]")?.scrollIntoView({ block: "center" });
  }
  async function impPreview() {
    const m = V2.imp;
    if (!m || m.busy) return;
    const seq = (m.seq = (m.seq || 0) + 1);
    m.busy = true;
    impDrawer();
    let errText = null, data = null;
    try { data = await send("/api/v2/import/form", "POST", impBody()); } catch (e) { errText = e.message || String(e); }
    if (V2.imp !== m || m.seq !== seq) return;      // 換案件、關掉或有更新的預覽：丟掉這次回應
    m.busy = false;
    if (document.getElementById("v2-drawer").hidden) { V2.imp = null; return; }   // 按 Esc 關掉了
    m.preview = data;
    if (data) m.sids = data.lines.map((l) => l.settlement_id);   // 預覽對到的請款原樣帶回確認
    impDrawer(errText);
  }
  async function impCommit() {
    const m = V2.imp;
    if (!m || m.busy || !m.preview || !m.preview.can_commit) return;
    m.busy = true;
    impDrawer();
    let r = null, errText = null;
    try { r = await send("/api/v2/import/form?commit=true", "POST", impBody()); } catch (e) { errText = e.message || String(e); }
    if (V2.imp !== m) return;
    m.busy = false;
    if (!r && document.getElementById("v2-drawer").hidden) { V2.imp = null; say("err", errText); return renderFee(); }
    if (!r) return impDrawer(errText);
    closeDrawer();
    say("ok", `已匯入：申請單 ${r.form_no}（草稿）${r.batch_no ? `、分攤批次 ${r.batch_no}（已鎖定）` : ""}。請檢查後送出。`);
    V2.imp = null;
    if (V2.caseId === m.caseId) { V2.tab = "form"; V2.formId = r.form_id; V2.formDraft = null; }
    return renderFee();
  }

  const feeVisible = () => document.getElementById("v2-fee")?.hidden === false;
  async function refresh() { await (feeVisible() ? renderFee() : renderWorkbench()); }
  function ask(q) { const r = window.prompt(q); return r === null ? null : r.trim(); }
  const WRITES = new Set(["demo-load", "alloc-save", "batch-lock", "batch-void", "batch-impact", "form-save", "form-submit", "form-return",
    "form-void", "form-replace", "form-send", "dl-add", "dl-remove", "dl-attach-pick"]);

  async function onClick(e) {
    const el = e.target.closest("[data-act]");
    if (!el || !el.closest(".v2, #v2-drawer")) return;
    const act = el.dataset.act, id = Number(el.dataset.id) || null;
    if (["claim-pick", "dl-received", "dl-verified", "alloc-basis", "wb-scope"].includes(act)) return;   // 由 change 處理
    if (WRITES.has(act)) {
      if (V2.busy) return;                       // 處理中不接受第二次點擊
      V2.busy = true;
      el.disabled = true;
      el.dataset.label = el.textContent;
      el.textContent = "處理中…";
      try { await handle(act, el, id); } finally { V2.busy = false; }
      return;
    }
    await handle(act, el, id);
  }

  async function handle(act, el, id) {
    if (act === "sort") {
      const s = V2.sort[el.dataset.key] || { k: "_no", dir: 1 };
      V2.sort[el.dataset.key] = { k: el.dataset.col, dir: s.k === el.dataset.col ? -s.dir : 1 };
      if (el.closest("#v2-drawer")) {
        if (el.dataset.key.startsWith("kpi-")) return kpiDrawer(el.dataset.key.slice(4));
        if (el.dataset.key.startsWith("imp-") && V2.imp) return impDrawer();
        return;
      }
      return feeVisible() ? renderFee() : renderWorkbench(false);
    }
    if (act === "drawer-close") { V2.imp = null; return closeDrawer(); }
    if (act === "imp-open") { V2.imp = { caseId: V2.caseId, sids: [], mkUnits: false }; return impDrawer(); }
    if (act === "imp-preview") return impPreview();
    if (act === "imp-commit") return impCommit();
    if (act === "imp-clear-alloc") { V2.imp.alloc = ""; V2.imp.allocName = ""; V2.imp.preview = null; return impDrawer(); }
    if (act === "open-case") { V2.imp = null; V2.caseId = id; V2.tab = "overview"; V2.formId = V2.batchId = V2.alloc = V2.formDraft = null; V2.year = ""; return renderFee(); }
    if (act === "case-list") { V2.imp = null; V2.caseId = null; return renderFee(); }
    if (act === "tab") {
      closeDrawer();
      V2.tab = el.dataset.tab;
      if (el.dataset.form) { V2.formId = Number(el.dataset.form); V2.deliveryFormId = V2.formId; }
      V2.formDraft = null;
      return renderFee();
    }
    if (act === "pick-batch-go") { V2.tab = "allocation"; V2.batchId = id; V2.alloc = null; return renderFee(); }
    if (act === "v1-cases") { closeDrawer(); return document.querySelector('a.module-card[href="#cases-module"]')?.click(); }
    if (act === "v1-expenses") { closeDrawer(); return document.querySelector('a.module-card[href="#purchases"]')?.click(); }
    if (act === "kpi") return kpiDrawer(el.dataset.key);
    if (act === "sum-kpi") return sumKpiDrawer(el.dataset.key);
    if (act === "export") {
      if (V2.busy) return;
      V2.busy = true; el.disabled = true; const label = el.textContent; el.textContent = "匯出中…";
      try {
        const r = await fetch(`/api/v2/forms/${id}/export.xlsx`, { credentials: "same-origin" });
        if (!r.ok) { let m = `匯出失敗（${r.status}）`; try { const j = await r.json(); m = j.detail || j.message || m; } catch (_e) { /* 不是 JSON */ } say("err", typeof m === "string" ? m : JSON.stringify(m)); return renderFee(); }
        const cd = r.headers.get("content-disposition") || "";
        const mt = cd.match(/filename\*=UTF-8''([^;]+)/) || cd.match(/filename="([^"]+)"/);
        const a = document.createElement("a");
        a.href = URL.createObjectURL(await r.blob()); a.download = mt ? decodeURIComponent(mt[1]) : `form-${id}.xlsx`;
        document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      } finally { V2.busy = false; el.disabled = false; el.textContent = label; }
      return;
    }
    if (act === "dl-all") {
      const field = el.dataset.f;                 // received／verified
      if (field === "verified" && !window.confirm("確定把「已收到」的必附文件全部標成核對過？請確認每份都真的看過。")) return;
      const pkg = await run(() => get(`/api/v2/forms/${V2.deliveryFormId}/package`));
      if (!pkg || V2.busy) return;
      V2.busy = true;
      let failed = false, n = 0;
      try {
        for (const it of pkg.items.filter((i) => i.required && !i.obsolete && !i[field] && (field === "received" || i.received))) {
          if (!(await run(() => send(`/api/v2/delivery-items/${it.id}/${field}`, "POST", { value: true })))) { failed = true; break; }
          n += 1;
        }
      } finally { V2.busy = false; }
      await renderFee();
      if (!failed) say("ok", `${n} 份必附文件${field === "received" ? "標成收到了" : "標成核對過了"}`);
      return;
    }
    if (act === "alloc-reuse") {
      const all = (await run(() => get(`/api/v2/batches?case_id=${V2.caseId}&status=locked`))) || [];
      if (!all.length) { say("info", "這個案件還沒有鎖定過的批次可以沿用"); return renderFee(); }
      const last = await run(() => get(`/api/v2/batches/${all[0].id}`));
      if (last) {
        V2.alloc.basis = last.basis_type; V2.alloc.category = last.basis_category; V2.alloc.rule = last.rounding_rule;
        V2.alloc.designated = last.designated_unit_id; V2.alloc.version = last.basis_version;
        V2.alloc.units = last.basis_type === "category" ? [] : last.lines.map((l) => ({ unit_master_id: l.unit_master_id, basis_value: l.basis_value }));
        say("ok", `已沿用 ${last.batch_no} 的分攤方式與各部門基準`); V2.alloc.dirty = true;
      }
      return renderFee();
    }
    if (act === "period") return periodDrawer(id);
    if (act === "why-line") return drawer(`${el.dataset.name} 的分攤額怎麼來`, `<p>取整前精確值 <b>${esc(el.dataset.raw)}</b>，四捨五入後再加尾差 <b>${esc(el.dataset.adj)}</b>。</p><p class="v2-note">尾差規則：預設給分攤最多的前三個部門輪流，1 元 1 元給；也可改成指定單位或最大餘數法。</p>`);
    if (act === "why-total") return drawer(`${el.dataset.label} 怎麼算`, `<p>${{ F10: "合計＝各列明細金額加總", F11: "代扣稅款＝各受款人代扣稅款加總", F12: "代扣補充保費＝各受款人加總", F13: "暫借款＝各受款人加總", F14: "實付款＝F10 − F11 − F12 − F13" }[el.dataset.label] || ""}</p><p class="v2-note">各受款人的數字在「每位受款人的扣款與實付」表。</p>`);
    if (act === "demo-load") { await run(() => send("/api/dev-console/v2-demo/load", "POST"), "已載入示範資料：DEMO-2026-0074"); return renderFee(); }
    // 分攤
    if (act === "pick-batch") { V2.batchId = id; V2.alloc = null; return renderFee(); }
    if (act === "new-batch") { V2.batchId = null; V2.alloc = null; return renderFee(); }
    if (["unit-add", "unit-del"].includes(act) && V2.alloc) V2.alloc.dirty = true;
    if (act === "unit-add") { const v = Number(document.getElementById("v2-unit-add").value); if (v && !V2.alloc.units.some((u) => Number(u.unit_master_id) === v)) V2.alloc.units.push({ unit_master_id: v, basis_value: "" }); return renderFee(); }
    if (act === "unit-del") { V2.alloc.units = V2.alloc.units.filter((u) => Number(u.unit_master_id) !== id); return renderFee(); }
    if (act === "alloc-save") {
      const sets = (await run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))) || [];
      let p;
      try { p = collectAllocPayload(sets); } catch (err) { say("err", err.message); return renderFee(); }
      const r = V2.alloc.id ? await run(() => send(`/api/v2/batches/${V2.alloc.id}`, "PUT", p.body), "已重新計算並存草稿")
        : await run(() => send("/api/v2/batches", "POST", { ...p.body, case_id: V2.caseId, expense_id: p.expense_id }), "已計算並存成草稿");
      if (r) { V2.batchId = r.id; V2.alloc = null; }
      return renderFee();
    }
    if (act === "batch-lock") {
      const b = await run(() => send(`/api/v2/batches/${id}/lock`, "POST"), "已鎖定，接著開申請單");
      if (b) {
        V2.cache.clear && V2.cache.clear();
        const sets = (await run(() => get(`/api/v2/cases/${V2.caseId}/settlements`))) || [];
        V2.tab = "form"; V2.formId = null;
        V2.formDraft = { id: null, header: newHeader(), payees: [],
          lines: b.items.slice(0, 5).map((i) => {
            const st = sets.find((x) => x.id === i.settlement_id) || {};
            const auto = { payee: st.vendor_name || "", vendor_tax_id: st.vendor_tax_id || "", item_name: st.id ? autoItem(st) : "" };
            return { settlement_id: i.settlement_id, amount: String(i.covered_amount), cost_target_type: "batch", allocation_batch_id: b.id,
              payee_type: "vendor", ...auto, _auto: { ...auto } };
          }) };
        if (b.items.length > 5) { await renderFee(); return say("warn", `這個批次涵蓋 ${b.items.length} 筆請款，一張申請單最多 5 列：先帶入前 5 筆，其餘請另開一張。`); }
      }
      return renderFee();
    }
    if (act === "batch-void") { const r = ask("作廢原因（必填）"); if (!r) return renderFee(); const ok = await run(() => send(`/api/v2/batches/${id}/void`, "POST", { reason: r }), "已作廢"); if (ok) { V2.batchId = null; V2.alloc = null; } return renderFee(); }
    if (act === "batch-impact") {
      const imp = await run(() => get(`/api/v2/batches/${id}/impact`));
      if (!imp) return renderFee();
      if (imp.blocking.length) { await renderFee(); return drawer("目前不能開候選版本", `<div class="v2-msg warn">這個批次還被 ${imp.blocking.map((f) => esc(f.form_no) + "（" + esc((FORM_STATE[f.status] || [f.status])[0]) + "）").join("、")} 引用中。</div><p>要先作廢那張申請單，或退回後把明細改成不引用這個批次，才能取代或作廢。</p>`); }
      const c = await run(() => send(`/api/v2/batches/${id}/candidate`, "POST", {}), "已開候選版本（草稿），改好後鎖定就會取代舊版");
      if (c) { V2.batchId = c.id; V2.alloc = null; }
      return renderFee();
    }
    // 申請單
    if (act === "pick-form") { closeDrawer(); V2.tab = "form"; V2.formId = id; V2.formDraft = null; return renderFee(); }
    if (act === "new-form") { V2.formId = null; V2.formDraft = { id: null, header: newHeader(), lines: [], payees: [] }; return renderFee(); }
    if (act === "form-cancel") { V2.formDraft = null; return renderFee(); }
    if (act === "fl-add") { V2.formDraft.lines.push({ cost_target_type: "batch", payee_type: "vendor" }); return renderFee(); }
    if (act === "fl-del") { if (!window.confirm(`確定刪除 L${Number(el.dataset.i) + 1}？`)) return; V2.formDraft.lines.splice(Number(el.dataset.i), 1); return renderFee(); }
    if (act === "form-save") {
      let p;
      try { p = formPayload(); } catch (err) { say("err", err.message); return renderFee(); }
      const r = V2.formDraft.id ? await run(() => send(`/api/v2/forms/${V2.formDraft.id}`, "PUT", p), "已儲存")
        : await run(() => send("/api/v2/forms", "POST", { case_id: V2.caseId, ...p }), "已存成草稿");
      if (r) { V2.formId = r.id; V2.formDraft = null; }
      return renderFee();
    }
    if (act === "form-submit") {
      if (V2.formDraft) {
        const d = V2.formDraft, h = d.header || {};
        const miss = [["applicant", "申請人"], ["apply_dept", "申請部門"], ["apply_date", "申請日期"], ["settle_month", "核銷月份"], ["payment_method", "付款方式"]]
          .filter(([k]) => !String(h[k] || "").trim()).map(([, lab]) => lab);
        d.lines.forEach((l, i) => { if (!String(l.item_name || "").trim()) miss.push(`L${i + 1} 項目`); if (!String(l.payee || "").trim()) miss.push(`L${i + 1} 受款人`); });
        if (miss.length) { say("err", `送出前還沒填：${miss.join("、")}`); return renderFee(); }
        let p;
        try { p = formPayload(); } catch (err) { say("err", err.message); return renderFee(); }
        if (!(await run(() => send(`/api/v2/forms/${id}`, "PUT", p)))) return renderFee();
      }
      const r = await run(() => send(`/api/v2/forms/${id}/submit`, "POST"), "已送出，交件包已自動列出要附的文件");
      if (r) { V2.formDraft = null; V2.formId = id; }
      return renderFee();
    }
    if (act === "form-return") { const r = ask("退回原因（必填，承辦會看到）"); if (!r) return renderFee(); await run(() => send(`/api/v2/forms/${id}/return`, "POST", { reason: r }), "已退回"); return renderFee(); }
    if (act === "form-void") { const r = ask("作廢原因（必填）"); if (!r) return renderFee(); const ok = await run(() => send(`/api/v2/forms/${id}/void`, "POST", { reason: r }), "已作廢"); if (ok) V2.formDraft = null; return renderFee(); }
    if (act === "form-replace") {
      const r = ask("更正原因（必填）。按確定會把這張作廢、開一張內容相同的新草稿。"); if (!r) return renderFee();
      const old = await run(() => get(`/api/v2/forms/${id}`)); if (!old) return renderFee();
      const lines = old.lines.map((l) => ({ settlement_id: l.settlement_id, item_name: l.item_name, amount: l.amount, cost_target_type: l.cost_target_type, allocation_batch_id: l.allocation_batch_id, unit_master_id: l.unit_master_id, dept_name: l.dept_name, payee_type: l.payee_type, payee: l.payee, vendor_tax_id: l.vendor_tax_id, employee_no: l.employee_no }));
      const n = await run(() => send(`/api/v2/forms/${id}/replace`, "POST", { reason: r, header: {}, lines, payees: old.payees.map((p) => ({ payee_key: p.payee_key, tax_withheld: p.tax_withheld, nhi_withheld: p.nhi_withheld, advance_offset: p.advance_offset })) }), "已開更正單（草稿），舊單已作廢");
      if (n) { V2.formId = n.id; V2.formDraft = null; }
      return renderFee();
    }
    if (act === "form-send") { if (!window.confirm("確定交會計？交了之後這張就算部門結案。")) return renderFee(); await run(() => send(`/api/v2/forms/${id}/send`, "POST"), "已交會計"); return renderFee(); }
    // 交件包
    if (act === "dl-add") { const n = ask("選填文件說明（例如：簽呈 SIG-…）"); if (!n) return renderFee(); await run(() => send(`/api/v2/forms/${id}/package/items`, "POST", { doc_type: "other", note: n }), "已加入"); return renderFee(); }
    if (act === "dl-remove") { await run(() => send(`/api/v2/delivery-items/${id}`, "DELETE"), "已刪除"); return renderFee(); }
    if (act === "dl-attach") return attachDrawer(id);
    if (act === "dl-attach-pick") { closeDrawer(); await run(() => send(`/api/v2/delivery-items/${id}/document`, "POST", { document_id: Number(el.dataset.doc) }), "已掛上檔案"); return renderFee(); }
    // 待辦
    if (act === "lane") { V2.wb.lane = el.dataset.lane; return renderWorkbench(false); }
    if (act === "wb-go") {
      V2.caseId = Number(el.dataset.case); V2.tab = el.dataset.tab; V2.formId = Number(el.dataset.form) || null;
      V2.deliveryFormId = V2.formId; V2.batchId = Number(el.dataset.batch) || null; V2.alloc = V2.formDraft = null;
      document.querySelector('a.module-card[href="#v2-fee"]')?.click();
    }
  }
  document.addEventListener("click", onClick);

  document.addEventListener("input", (e) => {
    const el = e.target.closest("[data-act]");
    if (!el || !el.closest(".v2")) return;
    const act = el.dataset.act;
    if (act === "unit-val" && V2.alloc) {
      const u = V2.alloc.units.find((x) => Number(x.unit_master_id) === Number(el.dataset.id));
      if (u) u.basis_value = el.value;
      V2.alloc.dirty = true;
      const box = el.closest(".v2-card") && el.closest(".v2-card").querySelector(".v2-msg[role=status]");
      const sum = V2.alloc.units.reduce((x, v) => x + (Number(String(v.basis_value).replace(/,/g, "")) || 0), 0);
      if (box && V2.alloc.basis === "ratio") { const ok = Math.abs(sum - 100) <= 0.01; box.className = `v2-msg ${ok ? "ok" : "warn"}`; box.textContent = `比例合計 ${sum.toFixed(4).replace(/\.?0+$/, "")}%${ok ? " ✓" : `，還差 ${(100 - sum).toFixed(2).replace(/\.?0+$/, "")}%`}`; }
      else if (box) box.textContent = `人數合計 ${sum}`;
      return;
    }
    if ((act === "fl" && el.dataset.f === "amount") || act === "fp") {
      const d = V2.formDraft; if (!d) return;
      if (act === "fl") d.lines[Number(el.dataset.i)].amount = el.value;
      else { const k = el.dataset.key; let p = d.payees.find((x) => x.payee_key === k); if (!p) { p = { payee_key: k }; d.payees.push(p); } p[el.dataset.f] = el.value; }
      const box = document.getElementById("v2-live-total");
      if (box) box.innerHTML = liveTotals(d);
    }
  });

  document.addEventListener("change", async (e) => {
    const el = e.target.closest("[data-act]");
    if (!el || !el.closest(".v2")) return;
    const act = el.dataset.act, id = Number(el.dataset.id) || null;
    if (act === "imp-file") {
      const m = V2.imp;
      if (!m || m.busy) return;
      const file = el.files && el.files[0];
      const k = el.dataset.f;
      let errText = null;
      m.preview = null;
      if (k === "form") { m.sids = []; m.dup = false; }               // 換申請書：之前選的請款不能沿用
      if (!file) { m[k] = ""; m[k + "Name"] = ""; }
      else if (!/\.xlsx$/i.test(file.name)) errText = /\.xls$/i.test(file.name) ? "這是舊版 .xls，請用 Excel「另存新檔」成 .xlsx 再選" : "請選 .xlsx 檔";
      else if (file.size > IMP_MAX) errText = "檔案超過 5MB，請確認選對檔案";
      else { try { m[k] = await readB64(file); m[k + "Name"] = file.name; } catch (err) { errText = err.message; } }
      if (V2.imp !== m) return;
      return impDrawer(errText);
    }
    if (act === "imp-mk") { if (!V2.imp || V2.imp.busy) { el.checked = !el.checked; return; } V2.imp.mkUnits = el.checked; return V2.imp.preview ? impPreview() : impDrawer(); }
    if (act === "imp-dup") { if (!V2.imp || V2.imp.busy) { el.checked = !el.checked; return; } V2.imp.dup = el.checked; return impPreview(); }
    if (act === "imp-sid") { if (!V2.imp || V2.imp.busy) return; V2.imp.sids[Number(el.dataset.i)] = el.value ? Number(el.value) : null; return impPreview(); }
    if (["claim-pick", "claim-cover", "alloc-basis", "alloc-field", "unit-val"].includes(act) && V2.alloc) V2.alloc.dirty = true;
    if (act === "claim-pick") { if (el.checked) V2.alloc.items[id] = String(el.dataset.free || ""); else delete V2.alloc.items[id]; return renderFee(); }
    if (act === "claim-cover") { V2.alloc.items[id] = el.value; return renderFee(); }
    if (act === "alloc-basis") { V2.alloc.basis = el.value; return renderFee(); }
    if (act === "alloc-field") { V2.alloc[el.dataset.f] = el.value; if (el.dataset.f === "rule") return renderFee(); return; }
    if (act === "unit-val") { const u = V2.alloc.units.find((x) => Number(x.unit_master_id) === id); if (u) u.basis_value = el.value; return renderFee(); }
    if (act === "fh") {
      V2.formDraft.header[el.dataset.f] = el.value;
      if (el.dataset.f === "apply_dept") { try { localStorage.setItem("v2.applyDept", el.value); } catch (_e) { /* 瀏覽器不給存就算了 */ } }
      return;
    }
    if (act === "fl") {
      const l = V2.formDraft.lines[Number(el.dataset.i)];
      l[el.dataset.f] = el.value;
      if (el.dataset.f === "unit_master_id") l.dept_name = "";                  // 換部門：名稱跟著主檔重帶
      if (el.dataset.f === "settlement_id") {                                    // 換請款：批次要重選，廠商與統編從請款帶
        l.allocation_batch_id = null;
        const sets = V2.cache.get(`/api/v2/cases/${V2.caseId}/settlements`) || [];
        const st = sets.find((x) => x.id === Number(el.value));
        if (st) {
          const auto = l._auto || {};
          const fill = (f, v) => { if (!l[f] || l[f] === auto[f]) { l[f] = v; auto[f] = v; } };
          fill("payee", st.vendor_name || "");
          if ((l.payee_type || "vendor") === "vendor") fill("vendor_tax_id", st.vendor_tax_id || "");
          fill("item_name", autoItem(st));
          fill("amount", st.remaining > 0 ? String(st.remaining) : "");
          l._auto = auto;
          if (st.batches.length === 1 && (l.cost_target_type || "batch") === "batch") l.allocation_batch_id = st.batches[0].id;
        }
      }
      if (["cost_target_type", "payee_type", "settlement_id", "vendor_tax_id", "employee_no"].includes(el.dataset.f)) return renderFee();
      return;
    }
    if (act === "fp") { const k = el.dataset.key; let p = V2.formDraft.payees.find((x) => x.payee_key === k); if (!p) { p = { payee_key: k }; V2.formDraft.payees.push(p); } p[el.dataset.f] = el.value; return; }
    if (act === "focus-form") { V2.formId = Number(el.value); return renderFee(); }
    if (act === "year") { V2.year = el.value; return renderFee(); }
    if (act === "dl-form") { V2.deliveryFormId = Number(el.value); return renderFee(); }
    if (act === "dl-received" || act === "dl-verified") {
      if (V2.busy) { el.checked = !el.checked; return; }
      V2.busy = true;
      try { await run(() => send(`/api/v2/delivery-items/${id}/${act === "dl-received" ? "received" : "verified"}`, "POST", { value: el.checked })); }
      finally { V2.busy = false; }
      return renderFee();
    }
    if (act === "wb-scope") { V2.wb.mine = el.value === "mine"; return renderWorkbench(true); }
    if (act === "wb-handler") { V2.wb.handler = el.value; return renderWorkbench(false); }
    if (act === "wb-q") { V2.wb.q = el.value; return renderWorkbench(false); }
    if (act === "sum-year") { V2.sumYear = el.value; return renderWorkbench(false); }
  });

  // 面板變成看得到時才載入；看不到時關抽屜（用 MutationObserver，不覆寫 V1 的函式）
  function watch(id, fn) {
    const panel = document.getElementById(id);
    if (!panel) return;
    new MutationObserver(() => {
      if (!panel.hidden) { V2.cache.clear(); fn(true); }
      else if (document.getElementById("v2-fee")?.hidden !== false && document.getElementById("v2-workbench")?.hidden !== false) closeDrawer();
    }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
  }
  watch("v2-fee", () => renderFee());
  watch("v2-workbench", (re) => renderWorkbench(re));
  // 登出或換人時，登入畫面出現 → 清狀態、關抽屜
  const loginView = document.getElementById("login-shell");
  if (loginView) new MutationObserver(() => { if (!loginView.hidden) { V2 = fresh(); closeDrawer(); } }).observe(loginView, { attributes: true, attributeFilter: ["hidden"] });
  window.V2Fee = { renderFee, renderWorkbench, get state() { return V2; } };
})();
