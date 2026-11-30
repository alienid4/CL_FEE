// 匯入助理原本的大表（2026-11-29）：
// 1) 專案進度系統匯出的專案清單 → 綁到費用系統的專案，只帶狀態與計畫起訖（工程師不用在這裡填）
// 2) 115年預算範本／費用項目整合23／費用合約整合(舊) → 預算列＋合約（付款紀錄類、隱藏工作表不匯）
// 都是「預覽（不寫入）→ 確認匯入」；表格點欄名排序、上方數字可點開明細、每列有項次。
/* global api, escapeHtml, refresh, currentUser */
(function () {
  const $ = (s) => document.querySelector(s);
  const MAX_BYTES = 15 * 1024 * 1024;
  const fmt = (n) => (n === null || n === undefined || n === "" || !Number.isFinite(Number(n)) ? "—" : Number(n).toLocaleString("zh-TW"));
  const num = (n) => (Number.isFinite(Number(n)) ? Number(n) : 0);
  const canEdit = () => {
    try { return !!currentUser && ["manager_assistant", "admin"].includes(currentUser.role_code); } catch (_e) { return false; }
  };
  const JSON_HDR = { "Content-Type": "application/json" };

  function readB64(file) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result).split(",")[1] || "");
      r.onerror = () => reject(new Error("讀不到檔案"));
      r.readAsDataURL(file);
    });
  }
  function checkFile(file, exts) {
    if (!file) return "請先選檔案";
    if (!exts.some((e) => file.name.toLowerCase().endsWith(e))) return `只收 ${exts.join("、")} 檔；舊版 .xls 請用 Excel 另存新檔成 .xlsx`;
    if (file.size === 0) return "這個檔案是空的";
    if (file.size > MAX_BYTES) return "檔案超過 15MB，請確認選對檔案";
    return "";
  }

  // 共用：可排序表格。cols=[{k,label,num,cell,sort}]，st={col,dir}
  function sortRows(rows, cols, st) {
    const c = st && cols[st.col];
    if (!c) return rows;
    const val = (r) => (c.sort ? c.sort(r) : r[c.k]);
    return rows.slice().sort((a, b) => {
      const va = val(a), vb = val(b);
      let x;
      if (typeof va === "number" || typeof vb === "number") x = num(va) - num(vb);
      else x = String(va ?? "").localeCompare(String(vb ?? ""), "zh-Hant");
      return st.dir === "desc" ? -x : x;
    });
  }
  function table(id, rows, cols, st) {
    const head = cols.map((c, i) => {
      const arrow = st && st.col === i ? (st.dir === "asc" ? " ▲" : " ▼") : "";
      return `<th class="sortable" data-li-sort="${id}" data-li-col="${i}" title="點欄名排序，再點反向">${escapeHtml(c.label)}${arrow}</th>`;
    }).join("");
    const body = sortRows(rows, cols, st).map((r) =>
      `<tr>${cols.map((c) => `<td${c.num ? ' class="num"' : ""}>${c.cell ? c.cell(r) : escapeHtml(String(r[c.k] ?? ""))}</td>`).join("")}</tr>`).join("");
    return `<div class="grid-scroll"><table class="grid-table">`
      + `<thead><tr>${head}</tr></thead><tbody>${body || `<tr><td colspan="${cols.length}" class="muted">沒有資料</td></tr>`}</tbody></table></div>`;
  }
  function chips(name, items, active) {
    return `<div class="li-chips">${items.map((it) =>
      `<button type="button" class="btn-sm ${active === it.k ? "" : "secondary"}" data-li-chip="${escapeHtml(name)}" data-k="${escapeHtml(it.k)}"`
      + ` title="點開看是哪幾筆">${escapeHtml(it.label)} <strong>${fmt(it.n)}</strong></button>`).join(" ")}</div>`;
  }
  function msgList(title, arr, cls) {
    if (!arr || !arr.length) return "";
    return `<div class="${cls}"><strong>${escapeHtml(title)}（${arr.length}）</strong><ol>`
      + arr.slice(0, 50).map((m) => `<li>${escapeHtml(m)}</li>`).join("") + (arr.length > 50 ? `<li>…另 ${arr.length - 50} 則</li>` : "")
      + `</ol></div>`;
  }
  function statusTag(label, code, hint) {
    const cls = { done: "ok", cancelled: "muted", waiting: "warn", review: "info" }[code] || "";
    return `<span class="li-st ${cls}" title="${escapeHtml(hint || "")}">${escapeHtml(label || "—")}</span>`;
  }
  async function busy(btn, fn) {
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try { await fn(); } finally { if (document.body.contains(btn)) btn.disabled = false; }
  }

  // ── 1. 專案進度系統清單 ─────────────────────────
  const PM = { file: null, b64: "", preview: null, filter: "all", sort: { col: 0, dir: "asc" }, pick: {}, seq: 0, dup: false, reg: false };
  const PM_FILTERS = {
    all: () => true,
    new: (r) => r.change === "new",
    changed: (r) => r.change === "changed",
    unchanged: (r) => r.change === "unchanged",
    linked: (r) => r.linked.length > 0,
    unlinked: (r) => r.linked.length === 0,
    regression: (r) => r.regression,
    overdue: (r) => r.overdue_days > 0,
  };
  function pmPicked(r) {
    if (r.linked.length) return "";
    return PM.pick[r.pm_code] !== undefined ? PM.pick[r.pm_code] : "";
  }
  function pmPickCell(r, projects) {
    if (r.linked.length) {
      return r.linked.map((p) => `已綁：${escapeHtml(p.code)} ${escapeHtml(p.name)}${p.disabled ? ' <span class="badge warn">專案已停用，請到下方解除綁定</span>' : ""}`).join("<br>");
    }
    const cur = pmPicked(r);
    const sugIds = new Set(r.suggestions.map((s) => s.id));
    const opts = [`<option value="">先不綁</option>`]
      .concat(r.suggestions.map((s) => `<option value="${num(s.id)}" ${cur === String(s.id) ? "selected" : ""}>★同名：${escapeHtml(s.code)} ${escapeHtml(s.name)}｜${escapeHtml(s.owner || "")}</option>`))
      .concat(projects.filter((p) => !sugIds.has(p.id)).map((p) =>
        `<option value="${num(p.id)}" ${cur === String(p.id) ? "selected" : ""}>${escapeHtml(p.code)} ${escapeHtml(p.name)}</option>`));
    const warn = r.suggestions.length > 1 ? `<div class="muted">同名 ${r.suggestions.length} 個，請自己選</div>` : "";
    return `<select data-pm-pick="${escapeHtml(r.pm_code)}" aria-label="綁到費用系統的哪個專案">${opts.join("")}</select>${warn}`;
  }
  function pmPickSummary() {
    const p = PM.preview;
    if (!p) return { n: 0, multi: [] };
    const byPid = {};
    for (const r of p.rows) {
      const v = pmPicked(r);
      if (v) (byPid[v] = byPid[v] || []).push(r.pm_code);
    }
    const multi = Object.entries(byPid).filter(([, codes]) => codes.length > 1)
      .map(([pid, codes]) => `${(p.projects.find((x) => String(x.id) === pid) || {}).code || pid}：${codes.join("、")}`);
    return { n: Object.values(byPid).reduce((a, c) => a + c.length, 0), multi };
  }
  function pmUpdateCommitLine() {
    const s = pmPickSummary();
    const btn = $("#pm-imp-commit");
    if (btn) btn.textContent = `確認匯入（預計新綁 ${s.n} 個）`;
    const w = $("#pm-multi");
    if (w) w.innerHTML = s.multi.length ? `<div class="li-warn">這幾個費用系統專案綁了不只一個進度專案，確定是一案拆成多個子專案嗎？<ol>${s.multi.map((m) => `<li>${escapeHtml(m)}</li>`).join("")}</ol></div>` : "";
  }
  function pmRender() {
    const box = $("#pm-imp-box");
    const p = PM.preview;
    if (!box) return;
    if (!p) { box.innerHTML = ""; return; }
    const rows = p.rows.filter(PM_FILTERS[PM.filter] || PM_FILTERS.all);
    const n = (k) => p.rows.filter(PM_FILTERS[k]).length;
    const cols = [
      { k: "no", label: "項次", num: true },
      { k: "pm_code", label: "進度系統編號" },
      { k: "name", label: "名稱" },
      { k: "status_label", label: "狀態", cell: (r) => `${statusTag(r.status_label, r.status, r.status_hint)}${r.regression ? ' <span class="badge warn" title="原本是已完成／已取消">狀態倒退</span>' : ""}` },
      { k: "planned_start", label: "計畫開始" },
      { k: "planned_end", label: "計畫結束", cell: (r) => `${escapeHtml(r.planned_end || "—")}${num(r.overdue_days) ? ` <span class="badge warn" title="還沒完成，已超過計畫結束日">逾期 ${num(r.overdue_days)} 天</span>` : ""}` },
      { k: "change", label: "這次變動", sort: (r) => ({ new: 0, changed: 1, unchanged: 2 })[r.change], cell: (r) => (r.change === "new" ? "新出現" : r.change === "changed" ? escapeHtml(r.diffs.join("；")) : '<span class="muted">沒變</span>') },
      { k: "bind", label: "綁到費用系統的專案", sort: (r) => (r.linked.length ? 0 : 1), cell: (r) => pmPickCell(r, p.projects) },
    ];
    box.innerHTML = `
      ${msgList("有錯誤，不能匯入", p.errors, "li-err")}
      ${msgList("提醒", p.warnings, "li-warn")}
      <p class="muted">只帶「狀態、計畫起訖」進來，不會改費用系統的專案名稱、預算或案件。名稱完全一樣、而且只有一個的會標「★同名」，`
      + `可以按「套用同名建議」一次選好，再逐列看過；其他請自己選或先不綁。`
      + `這份檔只有匯出那個人看得到的專案；已經綁定、但這次檔案沒有的 ${fmt(p.linked_not_in_file)} 個不會動。</p>
      ${chips("pm", [
        { k: "all", label: "全部", n: p.rows.length }, { k: "new", label: "新出現", n: n("new") },
        { k: "changed", label: "有變動", n: n("changed") }, { k: "unchanged", label: "沒變", n: n("unchanged") },
        { k: "linked", label: "已綁定", n: n("linked") }, { k: "unlinked", label: "未綁定", n: n("unlinked") },
        { k: "regression", label: "狀態倒退", n: n("regression") }, { k: "overdue", label: "逾期", n: n("overdue") },
      ], PM.filter)}
      ${p.rows.some((r) => r.suggest_id && !r.linked.length) ? `<div class="io-row"><button type="button" class="secondary btn-sm" id="pm-apply-sugg">套用同名建議（${p.rows.filter((r) => r.suggest_id && !r.linked.length).length} 個）</button></div>` : ""}
      ${table("pm", rows, cols, PM.sort)}
      <div id="pm-multi"></div>
      ${p.duplicate ? `<label class="li-check"><input type="checkbox" id="pm-dup" ${PM.dup ? "checked" : ""}> 這份檔 ${escapeHtml(p.duplicate.imported_at)} 已由 ${escapeHtml(p.duplicate.actor)} 匯入過，我確定要重新匯入</label>` : ""}
      ${p.counts.regression ? `<label class="li-check"><input type="checkbox" id="pm-reg" ${PM.reg ? "checked" : ""}> 有 ${num(p.counts.regression)} 個專案從「已完成／已取消」變回進行中，我確認沒有選到舊檔</label>` : ""}
      <div class="io-row"><button type="button" id="pm-imp-commit" class="btn-sm" ${p.can_commit ? "" : "disabled"}>確認匯入</button>
        <span class="muted" id="pm-imp-status2" role="status" aria-live="polite"></span></div>`;
    pmUpdateCommitLine();
  }
  async function pmPreview() {
    const el = $("#pm-imp-status");
    const file = $("#pm-imp-file")?.files?.[0];
    const bad = checkFile(file, [".xlsx", ".csv"]);
    if (bad) { if (el) el.textContent = bad; return; }
    const seq = ++PM.seq;
    if (el) el.textContent = "解析中…";
    try {
      const b64 = await readB64(file);
      if (seq !== PM.seq) return;
      const res = (await api("/api/pm-projects/import?commit=false", { method: "POST", headers: JSON_HDR, body: JSON.stringify({ file_b64: b64, filename: file.name }) })).data;
      if (seq !== PM.seq) return;
      Object.assign(PM, { b64, file, preview: res, filter: "all", pick: {}, dup: false, reg: false, sort: { col: 0, dir: "asc" } });
      if (el) el.textContent = `讀到 ${res.rows.length} 個專案`;
      pmRender();
    } catch (e) {
      if (seq === PM.seq && el) el.textContent = `失敗：${e.message}`;
    }
  }
  async function pmCommit(btn) {
    const p = PM.preview;
    if (!p || !p.can_commit || !PM.b64) return;
    const links = [];
    for (const r of p.rows) {
      const v = pmPicked(r);
      if (v) links.push({ pm_code: r.pm_code, project_id: Number(v) });
    }
    if (!window.confirm(`確定匯入？更新 ${p.rows.length} 個專案的狀態，新綁定 ${links.length} 個。`)) return;
    const el = $("#pm-imp-status2");
    if (el) el.textContent = "匯入中…";
    await busy(btn, async () => {
      try {
        const res = (await api("/api/pm-projects/import?commit=true", { method: "POST", headers: JSON_HDR, body: JSON.stringify({
          file_b64: PM.b64, filename: PM.file?.name || "", links, allow_duplicate: PM.dup, accept_regression: PM.reg }) })).data;
        const msg = `匯入完成：新出現 ${res.created}、有變動 ${res.changed}、沒變 ${res.unchanged}；新綁定 ${res.bound} 個`
          + (res.skipped.length ? `；沒綁成的 ${res.skipped.length} 個：${res.skipped.join("、")}` : "");
        Object.assign(PM, { preview: null, b64: "", file: null });
        pmRender();
        const top = $("#pm-imp-status"); if (top) top.textContent = msg;
        if (typeof refresh === "function") await refresh(); else await loadPmLinksPanel();
      } catch (e) {
        if (el) el.textContent = `失敗：${e.message}`;
      }
    });
  }

  // 已綁定清單＋還沒綁的＋最近匯入紀錄
  const PL = { sort: { col: 0, dir: "asc" }, usort: { col: 0, dir: "asc" }, data: null, projects: [] };
  async function loadPmLinksPanel() {
    const box = $("#pm-links-box");
    if (!box) return;
    try {
      PL.data = (await api("/api/pm-links")).data;
      if (canEdit() && PL.data.unlinked.length) {
        const pr = (await api("/api/projects?limit=500")).data;
        PL.projects = (Array.isArray(pr) ? pr : (pr && pr.items) || []).filter((x) => x.status !== "disabled");
      }
    } catch (e) { box.innerHTML = `<p class="muted">讀不到綁定清單：${escapeHtml(e.message)}</p>`; return; }
    pmLinksRender();
  }
  function pmLinksRender() {
    const box = $("#pm-links-box");
    const d = PL.data;
    if (!box || !d) return;
    const edit = canEdit();
    const rows = d.links.map((x, i) => ({ ...x, no: i + 1 }));
    const cols = [
      { k: "no", label: "項次", num: true },
      { k: "project_code", label: "費用系統專案", cell: (r) => `${escapeHtml(r.project_code || "#" + num(r.project_id))} ${escapeHtml(r.project_name || "")}${r.project_status === "disabled" ? ' <span class="badge warn">已停用</span>' : ""}` },
      { k: "pm_code", label: "進度系統編號" },
      { k: "name", label: "進度系統名稱" },
      { k: "status_label", label: "狀態", cell: (r) => `${statusTag(r.status_label, r.status, r.status_hint)}${num(r.overdue_days) ? ` <span class="badge warn">逾期 ${num(r.overdue_days)} 天</span>` : ""}` },
      { k: "last_seen_at", label: "資料時間", cell: (r) => `${escapeHtml(r.last_seen_at || "—")}${r.stale ? ` <span class="badge warn" title="超過 ${num(d.stale_days_limit)} 天沒有在匯入檔看到">可能過期</span>` : ""}` },
      { k: "link_basis", label: "怎麼綁的", cell: (r) => `${r.link_basis === "suggested" ? "同名建議" : "人工選"}｜${escapeHtml(r.linked_by || "")}` },
    ];
    if (edit) cols.push({ k: "x", label: "", cell: (r) => `<button type="button" class="secondary btn-sm" data-pm-unlink="${num(r.id)}">解除綁定</button>` });
    const urows = d.unlinked.map((x, i) => ({ ...x, no: i + 1 }));
    const ucols = [
      { k: "no", label: "項次", num: true }, { k: "pm_code", label: "進度系統編號" }, { k: "name", label: "名稱" },
      { k: "status_label", label: "狀態", cell: (r) => statusTag(r.status_label, r.status, r.status_hint) },
      { k: "planned_end", label: "計畫結束" },
    ];
    if (edit) {
      ucols.push({ k: "bind", label: "綁到", cell: (r) => `<select data-pm-bind-sel="${escapeHtml(r.pm_code)}"><option value="">選費用系統的專案</option>${PL.projects.map((p) => `<option value="${num(p.id)}">${escapeHtml(p.project_code)} ${escapeHtml(p.project_name)}</option>`).join("")}</select> <button type="button" class="btn-sm" data-pm-bind="${escapeHtml(r.pm_code)}">綁定</button>` });
    }
    const hist = (d.batches || []).map((b, i) => `<li>${i + 1}. ${escapeHtml(b.imported_at)}｜${escapeHtml(b.actor)}｜${escapeHtml(b.filename)}｜${escapeHtml(b.summary)}</li>`).join("");
    box.innerHTML = `<h5>已綁定（${rows.length}）${d.last_import_at ? `　最近一次匯入：${escapeHtml(d.last_import_at)}` : "　還沒匯入過"}</h5>`
      + table("pml", rows, cols, PL.sort)
      + (urows.length ? `<h5>進度系統有、還沒綁的（${urows.length}）</h5><p class="muted">之前匯過、當時費用系統還沒有對應專案的，建好專案後可以在這裡直接綁，不用重匯。</p>` + table("pmu", urows, ucols, PL.usort) : "")
      + (hist ? `<h5>最近匯入</h5><ul class="muted li-hist">${hist}</ul>` : "");
  }

  // ── 2. 預算／費用項目大表 ─────────────────────────
  const BK = { file: null, b64: "", preview: null, filter: "budget_new", sort: { col: 0, dir: "asc" }, sheetSort: { col: 0, dir: "asc" }, subSort: { col: 0, dir: "asc" }, seq: 0, dup: false, skipDup: false };
  const BK_GROUPS = {
    budget_new: { label: "預算・新增", src: "budgets", f: (r) => r.change === "new" },
    budget_dup: { label: "預算・可能重複", src: "budgets", f: (r) => r.change === "new" && r.possible_dup.length },
    budget_changed: { label: "預算・有變動", src: "budgets", f: (r) => r.change === "changed" },
    budget_unchanged: { label: "預算・沒變", src: "budgets", f: (r) => r.change === "unchanged" },
    budget_disabled: { label: "預算・已停用不動", src: "budgets", f: (r) => r.change === "disabled" },
    budget_missing: { label: "預算・這次檔案沒有（不會刪）", src: "missing_budgets", f: () => true },
    contract_new: { label: "合約・新增", src: "contracts", f: (r) => r.action === "new" },
    contract_update: { label: "合約・更新", src: "contracts", f: (r) => r.action === "update" },
    contract_merge: { label: "合約・補空白欄位", src: "contracts", f: (r) => r.action === "merge" },
    contract_unchanged: { label: "合約・沒變", src: "contracts", f: (r) => r.action === "unchanged" },
    contract_skip: { label: "合約・跳過", src: "contracts", f: (r) => r.action === "skip" },
  };
  const caseCell = (r) => (r.case ? `${escapeHtml(r.case.code)} ${escapeHtml(r.case.title)}` : '<span class="muted">不歸戶</span>');
  function bkRender() {
    const box = $("#book-imp-box");
    const p = BK.preview;
    if (!box) return;
    if (!p) { box.innerHTML = ""; return; }
    const g = BK_GROUPS[BK.filter] || BK_GROUPS.budget_new;
    const rows = (p[g.src] || []).filter(g.f).map((r, i) => ({ ...r, no: r.no || i + 1 }));
    let cols;
    if (g.src === "budgets") {
      cols = [
        { k: "no", label: "項次", num: true }, { k: "sheet", label: "工作表" }, { k: "row", label: "原檔列", num: true },
        { k: "fiscal_year", label: "年度", num: true }, { k: "kind", label: "種類", cell: (r) => (r.kind === "capex" ? "資本" : "費用") },
        { k: "category", label: "類別" }, { k: "unit_name", label: "單位／組別", cell: (r) => escapeHtml(r.unit_name || (r.team_name ? `組別：${r.team_name}` : "")),
          sort: (r) => r.unit_name || r.team_name || "" }, { k: "expense_detail", label: "名稱" },
        { k: "estimator", label: "負責人" }, { k: "amount", label: "金額", num: true, cell: (r) => fmt(r.amount) },
        { k: "case", label: "歸到案件", cell: caseCell, sort: (r) => (r.case ? r.case.code : "") },
        { k: "diffs", label: "變動／提醒", cell: (r) => escapeHtml((r.diffs || []).join("；"))
          + (r.possible_dup && r.possible_dup.length ? `<span class="badge warn">系統已有同名：${r.possible_dup.map((d) => escapeHtml(d.budget_code) + " " + fmt(d.amount)).join("、")}</span>` : "") },
      ];
    } else if (g.src === "missing_budgets") {
      cols = [
        { k: "no", label: "項次", num: true }, { k: "budget_code", label: "預算編號" }, { k: "fiscal_year", label: "年度" },
        { k: "unit_name", label: "單位／組別", cell: (r) => escapeHtml(r.unit_name || (r.team_name ? `組別：${r.team_name}` : "")),
          sort: (r) => r.unit_name || r.team_name || "" }, { k: "expense_detail", label: "名稱" },
        { k: "amount", label: "金額", num: true, cell: (r) => fmt(r.amount) },
        { k: "x", label: "", cell: (r) => `<button type="button" class="secondary btn-sm" data-bk-disable="${num(r.id)}" title="新版預算表已經刪掉這一筆：停用後不再算進總額（可以再啟用）">停用</button>` },
      ];
    } else {
      cols = [
        { k: "no", label: "項次", num: true }, { k: "row", label: "原檔列", num: true }, { k: "cost_item_code", label: "費用項目代碼" },
        { k: "contract_name", label: "名稱" }, { k: "vendor_name", label: "廠商" }, { k: "vendor_tax_id", label: "統編" },
        { k: "amount", label: "合約總金額", num: true, cell: (r) => fmt(r.amount) }, { k: "start_date", label: "起日" }, { k: "end_date", label: "迄日" },
        { k: "target", label: "對到系統的合約", cell: (r) => (r.target ? `${escapeHtml(r.target.contract_code)} ${escapeHtml(r.target.contract_name)}` : "—"), sort: (r) => (r.target ? r.target.contract_code : "") },
        { k: "case", label: "歸到案件", cell: caseCell, sort: (r) => (r.case ? r.case.code : "") },
        { k: "why", label: "變動／說明", cell: (r) => escapeHtml([r.why].concat(r.diffs || []).filter(Boolean).join("；")) },
      ];
    }
    const sheetCols = [
      { k: "no", label: "項次", num: true }, { k: "sheet", label: "工作表" },
      { k: "state", label: "顯示", cell: (r) => (r.state === "visible" ? "看得到" : "隱藏") },
      { k: "use", label: "匯成什麼", cell: (r) => escapeHtml(r.use || "不匯") },
      { k: "count", label: "筆數", num: true, cell: (r) => fmt(r.count) },
      { k: "amount", label: "金額合計", num: true, cell: (r) => fmt(r.amount) },
      { k: "skip_reason", label: "不匯的原因" },
    ];
    const subCols = [
      { k: "no", label: "項次", num: true }, { k: "fiscal_year", label: "年度", num: true },
      { k: "kind", label: "種類", cell: (r) => (r.kind === "capex" ? "資本" : "費用") },
      { k: "count", label: "筆數", num: true }, { k: "amount", label: "金額合計", num: true, cell: (r) => fmt(r.amount) },
    ];
    const sheets = (p.sheets || []).map((s, i) => ({ ...s, no: i + 1 }));
    const subs = (p.subtotals || []).map((s, i) => ({ ...s, no: i + 1 }));
    const hist = (p.batches || []).map((b, i) => `<li>${i + 1}. ${escapeHtml(b.imported_at)}｜${escapeHtml(b.actor)}｜${escapeHtml(b.filename)}｜${escapeHtml(b.summary)}</li>`).join("");
    box.innerHTML = `
      ${msgList("有錯誤，不能匯入", p.errors, "li-err")}
      ${msgList("表底合計對不上", p.total_mismatch, "li-err")}
      ${msgList("提醒", p.warnings, "li-warn")}
      <h5>讀到的預算（按年度、種類加總，可跟原檔小計核對）</h5>${table("bksub", subs, subCols, BK.subSort)}
      <details><summary>這份檔的工作表（${sheets.length}）</summary>${table("bks", sheets, sheetCols, BK.sheetSort)}</details>
      <p class="muted">同一年、同單位、同名稱的預算再匯一次會更新、不會多一筆；系統有但檔案沒有的不會刪（可在「這次檔案沒有」逐筆停用）。`
      + `合約先用費用項目代碼對；沒有代碼時同名、期間重疊的只補空白欄位，期間不重疊（續約）會建新的一份。檔案沒填的欄位不會蓋掉系統的值。</p>
      ${chips("bk", Object.entries(BK_GROUPS).map(([k, v]) => ({ k, label: v.label, n: p.counts[k] })), BK.filter)}
      ${table("bk", rows, cols, BK.sort)}
      ${p.duplicate ? `<label class="li-check"><input type="checkbox" id="bk-dup" ${BK.dup ? "checked" : ""}> 這份檔 ${escapeHtml(p.duplicate.imported_at)} 已由 ${escapeHtml(p.duplicate.actor)} 匯入過，我確定要重新匯入</label>` : ""}
      ${(p.total_mismatch || []).length ? `<label class="li-check"><input type="checkbox" id="bk-total" ${BK.total ? "checked" : ""}> 我確認合計差額沒問題（不是漏列）</label>` : ""}
      ${p.counts.budget_dup ? `<label class="li-check"><input type="checkbox" id="bk-skipdup" ${BK.skipDup ? "checked" : ""}> 「可能重複」的 ${num(p.counts.budget_dup)} 筆這次不要新增</label>` : ""}
      <div class="io-row"><button type="button" id="bk-imp-commit" class="btn-sm" ${p.can_commit ? "" : "disabled"}>確認匯入</button>
        <span class="muted" id="bk-imp-status2" role="status" aria-live="polite"></span></div>
      ${hist ? `<h5>最近匯入</h5><ul class="muted li-hist">${hist}</ul>` : ""}`;
  }
  async function bkPreview() {
    const el = $("#book-imp-status");
    const file = $("#book-imp-file")?.files?.[0];
    const bad = checkFile(file, [".xlsx"]);
    if (bad) { if (el) el.textContent = bad; return; }
    const seq = ++BK.seq;
    if (el) el.textContent = "解析中…（大檔約 5 秒）";
    try {
      const b64 = await readB64(file);
      if (seq !== BK.seq) return;
      const res = (await api("/api/budget-book/import?commit=false", { method: "POST", headers: JSON_HDR, body: JSON.stringify({ file_b64: b64, filename: file.name }) })).data;
      if (seq !== BK.seq) return;
      Object.assign(BK, { b64, file, preview: res, dup: false, skipDup: false, total: false, sort: { col: 0, dir: "asc" },
        filter: Object.keys(BK_GROUPS).find((k) => res.counts[k]) || "budget_new" });
      if (el) el.textContent = `讀到預算 ${res.budgets.length} 筆、合約 ${res.contracts.length} 筆`;
      bkRender();
    } catch (e) {
      if (seq === BK.seq && el) el.textContent = `失敗：${e.message}`;
    }
  }
  async function bkCommit(btn) {
    const p = BK.preview;
    if (!p || !p.can_commit || !BK.b64) return;
    const c = p.counts;
    const nb = c.budget_new - (BK.skipDup ? c.budget_dup : 0);
    if (!window.confirm(`確定匯入？預算新增 ${nb}、更新 ${c.budget_changed}；合約新增 ${c.contract_new}、更新 ${c.contract_update + c.contract_merge}。`)) return;
    const el = $("#bk-imp-status2");
    if (el) el.textContent = "匯入中…";
    await busy(btn, async () => {
      try {
        const res = (await api("/api/budget-book/import?commit=true", { method: "POST", headers: JSON_HDR, body: JSON.stringify({
          file_b64: BK.b64, filename: BK.file?.name || "", allow_duplicate: BK.dup, plan: p.plan, skip_dup_budgets: BK.skipDup,
          accept_total_mismatch: BK.total }) })).data;
        Object.assign(BK, { preview: null, b64: "", file: null });
        bkRender();
        const top = $("#book-imp-status"); if (top) top.textContent = `匯入完成：${res.summary}`;
        if (typeof refresh === "function") await refresh();
      } catch (e) {
        if (el) el.textContent = `失敗：${e.message}`;
      }
    });
  }

  // ── 事件 ─────────────────────────
  document.addEventListener("click", async (ev) => {
    if (!(ev.target instanceof Element)) return;
    const t = ev.target;
    if (t.closest("#pm-imp-preview")) return pmPreview();
    if (t.closest("#pm-imp-commit")) return pmCommit(t.closest("#pm-imp-commit"));
    if (t.closest("#pm-apply-sugg") && PM.preview) {
      for (const r of PM.preview.rows) if (r.suggest_id && !r.linked.length) PM.pick[r.pm_code] = String(r.suggest_id);
      pmRender();
      return;
    }
    if (t.closest("#book-imp-preview")) return bkPreview();
    if (t.closest("#bk-imp-commit")) return bkCommit(t.closest("#bk-imp-commit"));
    const chip = t.closest("[data-li-chip]");
    if (chip) {
      if (chip.dataset.liChip === "pm") { PM.filter = chip.dataset.k; PM.sort = { col: 0, dir: "asc" }; pmRender(); }
      else { BK.filter = chip.dataset.k; BK.sort = { col: 0, dir: "asc" }; bkRender(); }
      return;
    }
    const th = t.closest("[data-li-sort]");
    if (th) {
      const id = th.dataset.liSort, col = Number(th.dataset.liCol);
      const key = { pm: [PM, "sort"], bk: [BK, "sort"], bks: [BK, "sheetSort"], bksub: [BK, "subSort"], pml: [PL, "sort"], pmu: [PL, "usort"] }[id];
      if (!key) return;
      const [obj, prop] = key;
      const st = obj[prop];
      obj[prop] = st && st.col === col ? { col, dir: st.dir === "asc" ? "desc" : "asc" } : { col, dir: "asc" };
      if (id === "pm") pmRender(); else if (id === "pml" || id === "pmu") pmLinksRender(); else bkRender();
      return;
    }
    const un = t.closest("[data-pm-unlink]");
    if (un) {
      if (!window.confirm("解除這個綁定？費用系統的專案不會被刪，只是不再顯示進度系統的狀態。")) return;
      await busy(un, async () => {
        try {
          await api(`/api/pm-links/${num(un.dataset.pmUnlink)}`, { method: "DELETE" });
          if (typeof refresh === "function") await refresh(); else await loadPmLinksPanel();
        } catch (e) { window.alert(e.message); }
      });
      return;
    }
    const bind = t.closest("[data-pm-bind]");
    if (bind) {
      const code = bind.dataset.pmBind;
      const sel = [...document.querySelectorAll("[data-pm-bind-sel]")].find((s) => s.dataset.pmBindSel === code);
      if (!sel || !sel.value) { window.alert("請先選要綁到哪個費用系統的專案"); return; }
      await busy(bind, async () => {
        try {
          await api("/api/pm-links", { method: "POST", headers: JSON_HDR, body: JSON.stringify({ pm_code: code, project_id: Number(sel.value) }) });
          if (typeof refresh === "function") await refresh(); else await loadPmLinksPanel();
        } catch (e) { window.alert(e.message); }
      });
      return;
    }
    const dis = t.closest("[data-bk-disable]");
    if (dis) {
      if (!window.confirm("停用這筆預算？停用後不算進總額，之後可以在預算清單再啟用。")) return;
      await busy(dis, async () => {
        try {
          await api(`/api/budgets/${num(dis.dataset.bkDisable)}/disable`, { method: "POST" });
          dis.textContent = "已停用";
          dis.disabled = true;
        } catch (e) { window.alert(e.message); }
      });
    }
  });
  document.addEventListener("change", (ev) => {
    if (!(ev.target instanceof Element)) return;
    const sel = ev.target.closest("[data-pm-pick]");
    if (sel) { PM.pick[sel.dataset.pmPick] = sel.value; pmUpdateCommitLine(); return; }
    if (ev.target.id === "pm-dup") PM.dup = ev.target.checked;
    if (ev.target.id === "pm-reg") PM.reg = ev.target.checked;
    if (ev.target.id === "bk-dup") BK.dup = ev.target.checked;
    if (ev.target.id === "bk-skipdup") BK.skipDup = ev.target.checked;
    if (ev.target.id === "bk-total") BK.total = ev.target.checked;
    if (ev.target.id === "pm-imp-file") { PM.seq++; Object.assign(PM, { preview: null, b64: "", file: null }); pmRender(); const s = $("#pm-imp-status"); if (s) s.textContent = ""; }
    if (ev.target.id === "book-imp-file") { BK.seq++; Object.assign(BK, { preview: null, b64: "", file: null }); bkRender(); const s = $("#book-imp-status"); if (s) s.textContent = ""; }
  });
  window.loadPmLinksPanel = loadPmLinksPanel;
})();
