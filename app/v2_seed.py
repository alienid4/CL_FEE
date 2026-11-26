"""V2 試用版假資料（S8）：跟設計稿同一套情境，掛在 V1「示範資料」載入／清空上。

- 所有列都帶 DEMO- 標記（案件、合約、費用名稱、發票、單位代號），清空只刪這些，不碰真資料。
- 情境：案件 DEMO-2026-0074 儲存設備維護，合約 6 期、每期 20,000，按比例 60／30／10：
  第 1 期：分攤鎖定 → 申請單送出 → 交件包全核對 → 已交會計
  第 2 期：分攤鎖定 → 申請單送出（有扣款 1,000／200／300，實付 18,500）→ 交件包還差 2 項
  第 3 期：請款已登錄，還沒分攤
  第 4～6 期：還沒請款
- 示範「做廣不做多」：共 8 個案件，每種情況一個例子，一個案件可同時示範幾種狀況。
  流程起點：0079 只有預算、0080 預算＋專案、0081 合約剛簽；其餘已在核銷。
  0075 退回／自送自核／請款卡很久；0076 超過合約＋申請單與分攤草稿；0077 一次付清、超預算、已全部交會計；
  0078 同一期兩張發票、負責人是另一位（ap05）。
- 到期示範（日期相對今天算，燈號永遠成立）：合約 0076 已到期（紅，有寫進度）、0074 快到期沒寫進度（黃＋追蹤未完成）、
  0078 快到期有寫進度且維護已過期、0075 還很久（綠）、0077 不續約（灰）且保固快到期、0081 未設到期日；
  案件 0079 已逾期、0080 快到期；專案 0075 已延遲、0080 落後且快到期、0077 已完成。
- 每個案件都掛一筆 V1 預算（DEMO-BUD-案號，115 年度）；0075／0077／0080／0081 另掛專案。
- 全部走 V2 服務層（同一套檢核），不是直接塞資料，所以畫面上看到的就是系統真的算出來的。
"""
from __future__ import annotations

from typing import Any

from app import store

PREFIX = "DEMO-"
CASE_CODE = "DEMO-2026-0074"
ACTOR = "ap04"
VENDOR = {"payee_type": "vendor", "payee_key": "12345678", "payee": "DEMO-甲廠商", "vendor_tax_id": "12345678"}
UNITS = [("DEMO-8101", "［測試］甲單位", "60"), ("DEMO-8009", "［測試］乙單位", "30"), ("DEMO-8204", "［測試］丙單位", "10")]
PERIODS = [("2026-09", "2026-09-01", "2026-09-30", "DEMO-INV-0905"),
           ("2026-10", "2026-10-01", "2026-10-31", "DEMO-INV-1105"),
           ("2026-11", "2026-11-01", "2026-11-30", "DEMO-INV-1201"),
           ("2026-12", "2026-12-01", "2026-12-31", None),
           ("2027-01", "2027-01-01", "2027-01-31", None),
           ("2027-02", "2027-02-01", "2027-02-28", None)]
# 其他案件共用的單位（甲乙丙之外再加丁、戊，讓部門排名有 5 個單位）
EXTRA_UNITS = [("DEMO-8302", "［測試］丁單位"), ("DEMO-8410", "［測試］戊單位")]

# 情境代號：sent＝已交會計、partial＝交件包還差文件、ready＝都核對過等交會計、self＝助理自己送又自己核對、
# returned＝被退回、draft＝申請單草稿、batch＝分攤草稿、claim＝請款已登錄還沒分攤、None＝還沒請款
# 每期可以是一個情境，或 (情境, 金額) 改請款金額，或 [情境, 情境] 表示同一期兩張發票
OTHER_CASES = [
    {"no": "0075", "title": "［測試］防火牆授權續約（退回、自送自核、卡很久）", "vendor": ("DEMO-乙廠商", "87654321"),
     "owner": "ap03", "per": 15000, "start": "2026-04", "units": [("甲", 50), ("乙", 50)],
     "plan": ["sent", "claim", "claim", "sent", "returned", "self", "ready", None, None, None, None, None],
     "project": (60, -200, -5), "contract": {"end": 200}},
    {"no": "0076", "title": "［測試］機房空調保養（超過合約、草稿）", "vendor": ("DEMO-丁廠商", "22334455"), "owner": "ap03",
     "per": 20000, "start": "2026-08", "units": [("乙", 60), ("戊", 40)],
     "plan": ["sent", "draft", "batch", ("claim", 30000)],
     "contract": {"end": -30, "note": "合約已到期，續約簽呈 12 月送出，期間先以舊約價格延續"}},
    {"no": "0077", "title": "［測試］資料庫軟體年費（一次付清、超預算、已結案）", "vendor": ("DEMO-辛廠商", "66778899"),
     "owner": "ap03", "per": 360000, "start": "2026-06",
     "units": [("甲", 30), ("乙", 25), ("丙", 15), ("丁", 20), ("戊", 10)],
     "plan": ["sent"], "budget": 300000, "project": (100, -180, -30),
     "contract": {"end": -60, "reason": "not_renew", "warranty": 20}},
    {"no": "0078", "title": "［測試］OA 設備維修（同期兩張發票）", "vendor": ("DEMO-癸廠商", "88990011"), "owner": "ap05",
     "per": 10000, "start": "2026-09", "units": [("丙", 50), ("丁", 50)],
     "plan": ["sent", ["partial", "claim"], None],
     "contract": {"end": 75, "note": "續約洽談中，廠商報價 12/10 前回覆", "maint": -10}},
    {"no": "0081", "title": "［測試］郵件系統升級（合約剛簽）", "vendor": ("DEMO-甲廠商", "12345678"), "owner": "ap03",
     "per": 45000, "start": "2027-01", "units": [("甲", 50), ("丁", 50)],
     "plan": [None] * 6, "project": (15, -10, 180), "contract": {}},
]
# 還沒走到合約的案件：流程起點不同（只有預算／預算＋專案），V2 案件清單用「目前階段」區分
EARLY_CASES = [
    {"no": "0079", "title": "［測試］AI 平台建置（預算階段、已逾期）", "owner": "ap03", "budget": 2000000, "project": None,
     "due": -10},
    {"no": "0080", "title": "［測試］核心交換器汰換（專案階段、快到期）", "owner": "ap03", "budget": 1500000,
     "project": (30, -120, 7), "due": 7},
]
# 舊版示範用過、這版拿掉的案號：清空時一起清，避免升版後留下舊示範案件
_RETIRED = ["0082", "0083", "0084", "0085", "0086"]
CASE_CODES = [CASE_CODE] + [f"DEMO-2026-{c['no']}" for c in OTHER_CASES + EARLY_CASES] + [f"DEMO-2026-{n}" for n in _RETIRED]


def _one(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    return conn.execute(sql, args).fetchone()


def v2_demo_exists() -> bool:
    with store.connect() as conn:
        return _one(conn, "SELECT 1 FROM cases WHERE case_code = ?", (CASE_CODE,)) is not None


def _month_add(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def _month_end(ym: str) -> str:
    import calendar
    return f"{ym}-{calendar.monthrange(int(ym[:4]), int(ym[5:7]))[1]:02d}"


def clear_v2_demo() -> dict[str, int]:
    """只刪 DEMO 案件底下的 V2 資料與它用到的 V1 費用資料、DEMO 單位。"""
    out: dict[str, int] = {}
    with store.connect() as conn:
        for code in CASE_CODES:
            _clear_case(conn, code, out)
        out["unit_master"] = conn.execute("DELETE FROM unit_master WHERE canonical_code LIKE ?", (PREFIX + "%",)).rowcount
        out["unit_aliases"] = conn.execute("DELETE FROM unit_aliases WHERE alias_code LIKE ?", (PREFIX + "%",)).rowcount
        # 案件與合約本身由 V1 clear_demo_data 刪（DEMO- 開頭）；單獨呼叫時這裡也一起刪
        out["contracts"] = conn.execute("DELETE FROM contracts WHERE contract_code LIKE 'DEMO-CT-0%'").rowcount
        out["cases"] = conn.execute(f"DELETE FROM cases WHERE case_code IN ({','.join('?' * len(CASE_CODES))})",
                                    tuple(CASE_CODES)).rowcount
    return out


def _clear_case(conn, code: str, out: dict[str, int]) -> None:
    case = _one(conn, "SELECT id FROM cases WHERE case_code = ?", (code,))
    if case is not None:
        cid = case["id"]
        forms = f"SELECT id FROM reimbursement_forms WHERE case_id = {int(cid)}"
        lines = f"SELECT id FROM reimbursement_lines WHERE form_id IN ({forms})"
        batches = f"SELECT id FROM allocation_batches WHERE case_id = {int(cid)}"
        expenses = f"SELECT id FROM expense_masters WHERE case_id = {int(cid)}"
        steps = [
            ("source_refs", f"DELETE FROM source_refs WHERE (entity = 'reimbursement_forms' AND entity_id IN ({forms}))"
                            f" OR (entity = 'allocation_batches' AND entity_id IN ({batches}))"),
            ("delivery_items", f"DELETE FROM delivery_items WHERE form_id IN ({forms})"),
            ("reimbursement_line_allocations", f"DELETE FROM reimbursement_line_allocations WHERE line_id IN ({lines})"),
            ("reimbursement_lines", f"DELETE FROM reimbursement_lines WHERE form_id IN ({forms})"),
            ("reimbursement_payees", f"DELETE FROM reimbursement_payees WHERE form_id IN ({forms})"),
            ("reimbursement_forms", f"DELETE FROM reimbursement_forms WHERE case_id = {int(cid)}"),
            ("allocation_lines", f"DELETE FROM allocation_lines WHERE batch_id IN ({batches})"),
            ("allocation_batch_items", f"DELETE FROM allocation_batch_items WHERE batch_id IN ({batches})"),
            ("allocation_batches", f"DELETE FROM allocation_batches WHERE case_id = {int(cid)}"),
            ("expense_settlements", f"DELETE FROM expense_settlements WHERE expense_id IN ({expenses})"),
            ("expense_schedules", f"DELETE FROM expense_schedules WHERE section_id IN"
                                  f" (SELECT id FROM expense_sections WHERE expense_id IN ({expenses}))"),
            ("expense_sections", f"DELETE FROM expense_sections WHERE expense_id IN ({expenses})"),
            ("expense_masters", f"DELETE FROM expense_masters WHERE case_id = {int(cid)}"),
            ("projects", f"DELETE FROM projects WHERE case_id = {int(cid)} AND project_code LIKE 'DEMO-PRJ-0%'"),
            ("budgets", f"DELETE FROM budgets WHERE case_id = {int(cid)} AND budget_code LIKE 'DEMO-BUD-0%'"),
        ]
        for table, sql in steps:
            out[table] = out.get(table, 0) + conn.execute(sql).rowcount


def load_v2_demo() -> dict[str, Any]:
    """建立 V2 情境；已經有就先清掉重建（可重複按）。"""
    from app import v2_batches as bt
    from app import v2_delivery as dl
    from app import v2_reimbursement as rm

    clear_v2_demo()
    token = store._owner_scope.set(None)          # 示範資料由主管／助理建立，建立過程不受範圍限制
    try:
        res = _build(bt, dl, rm)
        res["other_cases"] = _build_others(bt, dl, rm)
        return res
    except Exception:
        clear_v2_demo()                            # 失敗就整套清掉，不留半套
        raise
    finally:
        store._owner_scope.reset(token)


def _build(bt, dl, rm) -> dict[str, Any]:
    with store.connect() as conn:
        cid = conn.execute("INSERT INTO cases (case_code, title, owner, status, amount) VALUES (?, ?, ?, 'approved', ?)",
                           (CASE_CODE, "［測試］儲存設備維護", "ap03", 120000)).lastrowid
        _budget(conn, cid, "0074", "［測試］儲存設備維護", 130000)
        kid = conn.execute("INSERT INTO contracts (contract_code, contract_name, vendor_name, amount, case_id)"
                           " VALUES ('DEMO-CT-074', '［測試］儲存設備維護合約', 'DEMO-甲廠商', 120000, ?)", (cid,)).lastrowid
        _contract_dates(conn, kid, {"end": 45})        # 黃燈（3 個月內到期）且沒寫進度說明 → 追蹤未完成
        eid = conn.execute("INSERT INTO expense_masters (contract_id, case_id, expense_name, vendor_name, vendor_tax_id,"
                           " total_amount, modes, owner) VALUES (?, ?, '［測試］儲存設備維護費', 'DEMO-甲廠商', '12345678',"
                           " 120000, 'periodic', 'ap03')", (kid, cid)).lastrowid
        sec = conn.execute("INSERT INTO expense_sections (expense_id, mode, section_name, section_amount, periods,"
                           " frequency, status) VALUES (?, 'periodic', '月維護費', 120000, 6, 'monthly', 'confirmed')",
                           (eid,)).lastrowid
        unit_ids = []
        for code, name, _ in UNITS:
            uid = conn.execute("INSERT INTO unit_master (canonical_code, canonical_name) VALUES (?, ?)", (code, name)).lastrowid
            conn.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (?, ?, ?)", (uid, code, name))
            unit_ids.append(uid)
        settlements = []
        for seq, (month, start, end, inv) in enumerate(PERIODS, start=1):
            sch = conn.execute("INSERT INTO expense_schedules (section_id, seq, planned_amount, expense_month,"
                               " billing_start, billing_end) VALUES (?, ?, 20000, ?, ?, ?)",
                               (sec, seq, month, start, end)).lastrowid
            if inv:
                sid = conn.execute(
                    "INSERT INTO expense_settlements (expense_id, section_id, schedule_id, settle_month, billing_start,"
                    " billing_end, vendor_name, vendor_tax_id, invoice_date, invoice_no, claim_amount, progress)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'DEMO-甲廠商', '12345678', ?, ?, 20000, 'ready_to_sign')",
                    (eid, sec, sch, month, start, end, end, inv)).lastrowid
                settlements.append(sid)
    units = [{"unit_master_id": u, "basis_value": pct} for u, (_, _, pct) in zip(unit_ids, UNITS)]

    def one_period(sid: int, deductions: dict[str, int], label: str) -> tuple[dict[str, Any], dict[str, Any]]:
        b = bt.create_draft(cid, eid, [{"settlement_id": sid, "covered_amount": 20000}], "ratio", units,
                            period_label=label, basis_version="比例 V01", actor=ACTOR)
        b = bt.lock(b["id"], ACTOR)
        f = rm.create_draft(cid, {"settle_month": label, "apply_date": f"{label}-05" if len(label) == 7 else "",
                                  "applicant": "［測試］王小明", "apply_dept": "資訊架構部", "payment_method": "transfer"},
                            [{"settlement_id": sid, "item_name": f"儲存設備維護費 {label}", "amount": 20000,
                              "cost_target_type": "batch", "allocation_batch_id": b["id"], **VENDOR}],
                            [{**VENDOR, **deductions}], "ap03")
        f = rm.submit(f["id"], "ap03")
        return b, f

    _, f1 = one_period(settlements[0], {}, "2026-09")
    for it in dl.package(f1["id"])["items"]:
        dl.set_received(it["id"], True, "ap03")
        dl.set_verified(it["id"], True, ACTOR, is_reviewer=True)
    rm.mark_sent(f1["id"], ACTOR)

    _, f2 = one_period(settlements[1], {"tax_withheld": 1000, "nhi_withheld": 200, "advance_offset": 300}, "2026-10")
    items = dl.package(f2["id"])["items"]
    for it in items:
        if it["source_key"] == "form" or it["source_key"].startswith("contract:"):
            dl.set_received(it["id"], True, "ap03")
            dl.set_verified(it["id"], True, ACTOR, is_reviewer=True)
        elif it["source_key"].startswith("settlement:"):
            dl.set_received(it["id"], True, "ap03")          # 發票收到、還沒核對；分攤表還沒收到
    return {"case_id": cid, "case_code": CASE_CODE, "forms": [f1["form_no"], f2["form_no"]],
            "pending_settlement": settlements[2]}


def _build_others(bt, dl, rm) -> list[str]:
    """其他 9 個案件：每個案件一種情境，全部走服務層。"""
    with store.connect() as conn:
        unit_ids = {r["canonical_name"].replace("［測試］", "").replace("單位", ""): r["id"] for r in
                    conn.execute("SELECT id, canonical_name FROM unit_master WHERE canonical_code LIKE ?", (PREFIX + "%",))}
        for code, name in EXTRA_UNITS:
            uid = conn.execute("INSERT INTO unit_master (canonical_code, canonical_name) VALUES (?, ?)", (code, name)).lastrowid
            conn.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (?, ?, ?)", (uid, code, name))
            unit_ids[name.replace("［測試］", "").replace("單位", "")] = uid
    built = []
    for c in OTHER_CASES:
        _build_case(bt, dl, rm, c, unit_ids)
        built.append(f"DEMO-2026-{c['no']}")
    with store.connect() as conn:
        for c in EARLY_CASES:
            cid = conn.execute("INSERT INTO cases (case_code, title, owner, status, amount, due_date, next_step)"
                               " VALUES (?, ?, ?, 'reviewing', ?, ?, ?)",
                               (f"DEMO-2026-{c['no']}", c["title"], c["owner"], c["budget"], _d(c.get("due")),
                                "等需求單位確認規格" if (c.get("due") or 0) < 0 else "專案簽呈本週要送")).lastrowid
            _budget(conn, cid, c["no"], c["title"], c["budget"])
            if c["project"] is not None:
                _project(conn, cid, c["no"], c["title"], c["owner"], c["project"])
            built.append(f"DEMO-2026-{c['no']}")
    return built


def _build_case(bt, dl, rm, c: dict[str, Any], unit_ids: dict[str, int]) -> None:
    code, no = f"DEMO-2026-{c['no']}", c["no"]
    base = c["title"].split("（")[0]                    # 括號裡是給人看的情境說明，只留在案名
    vname, vtax = c["vendor"]
    vendor = {"payee_type": "vendor", "payee_key": vtax, "payee": vname, "vendor_tax_id": vtax}
    total = c["per"] * len(c["plan"])
    freq = "one_time" if len(c["plan"]) == 1 else "monthly"
    work: list[tuple[int, str, int, str]] = []          # (settlement_id, 月份, 金額, 情境)
    with store.connect() as conn:
        cid = conn.execute("INSERT INTO cases (case_code, title, owner, status, amount) VALUES (?, ?, ?, 'approved', ?)",
                           (code, c["title"], c["owner"], total)).lastrowid
        _budget(conn, cid, no, c["title"], c.get("budget") or -(-total * 11 // 10000) * 1000)   # 預設合約 1.1 倍取整千
        if c.get("project") is not None:
            _project(conn, cid, no, c["title"], c["owner"], c["project"])
        kid = conn.execute("INSERT INTO contracts (contract_code, contract_name, vendor_name, amount, case_id)"
                           " VALUES (?, ?, ?, ?, ?)", (f"DEMO-CT-{no}", base + "合約", vname, total, cid)).lastrowid
        _contract_dates(conn, kid, c.get("contract") or {})
        eid = conn.execute("INSERT INTO expense_masters (contract_id, case_id, expense_name, vendor_name, vendor_tax_id,"
                           " total_amount, modes, owner) VALUES (?, ?, ?, ?, ?, ?, 'periodic', ?)",
                           (kid, cid, base + "費", vname, vtax, total, c["owner"])).lastrowid
        sec = conn.execute("INSERT INTO expense_sections (expense_id, mode, section_name, section_amount, periods,"
                           " frequency, status) VALUES (?, 'periodic', '服務費', ?, ?, ?, 'confirmed')",
                           (eid, total, len(c["plan"]), freq)).lastrowid
        for seq, step in enumerate(c["plan"], start=1):
            month = _month_add(c["start"], seq - 1)
            start, end = f"{month}-01", _month_end(month)
            sch = conn.execute("INSERT INTO expense_schedules (section_id, seq, planned_amount, expense_month,"
                               " billing_start, billing_end) VALUES (?, ?, ?, ?, ?, ?)",
                               (sec, seq, c["per"], month, start, end)).lastrowid
            steps = step if isinstance(step, list) else [step]
            for k, st in enumerate(steps):
                if st is None:
                    continue
                kind, amt = st if isinstance(st, tuple) else (st, c["per"])
                inv = f"DEMO-INV-{no}-{seq:02d}" + ("" if k == 0 else chr(ord("A") + k))
                sid = conn.execute(
                    "INSERT INTO expense_settlements (expense_id, section_id, schedule_id, settle_month, billing_start,"
                    " billing_end, vendor_name, vendor_tax_id, invoice_date, invoice_no, claim_amount, progress)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready_to_sign')",
                    (eid, sec, sch, month, start, end, vname, vtax, end, inv, amt)).lastrowid
                work.append((sid, month, amt, kind))
    units = [{"unit_master_id": unit_ids[n], "basis_value": str(p)} for n, p in c["units"]]
    for sid, month, amt, kind in work:
        if kind == "claim":
            continue
        b = bt.create_draft(cid, eid, [{"settlement_id": sid, "covered_amount": amt}], "ratio", units,
                            period_label=month, basis_version="比例 V01", actor=ACTOR)
        if kind == "batch":
            continue
        bt.lock(b["id"], ACTOR)
        maker = ACTOR if kind == "self" else "ap03"
        f = rm.create_draft(cid, {"settle_month": month, "apply_date": f"{month}-05", "applicant": "［測試］王小明",
                                  "apply_dept": "資訊架構部", "payment_method": "transfer"},
                            [{"settlement_id": sid, "item_name": f"{base.replace('［測試］', '')} {month}",
                              "amount": amt, "cost_target_type": "batch", "allocation_batch_id": b["id"], **vendor}],
                            [vendor], maker)
        if kind == "draft":
            continue
        rm.submit(f["id"], maker)
        if kind == "returned":
            rm.return_form(f["id"], ACTOR, "發票抬頭打錯，請廠商重開後再送")
            continue
        for it in dl.package(f["id"])["items"]:
            if kind == "partial" and it["source_key"] != "form":
                continue
            dl.set_received(it["id"], True, maker)
            dl.set_verified(it["id"], True, ACTOR, is_reviewer=True)
        if kind == "sent":
            rm.mark_sent(f["id"], ACTOR)


def _budget(conn, cid: int, no: str, title: str, amount: int) -> None:
    """V1 預算（唯讀給 V2 顯示用）：流程從預算開始。115＝民國年度，對應 2026。"""
    conn.execute("INSERT INTO budgets (budget_code, category, unit_name, fiscal_year, amount, case_id, note)"
                 " VALUES (?, '［測試］資訊維護費', '資訊架構部', '115', ?, ?, '示範資料，可一鍵清除')",
                 (f"DEMO-BUD-{no}", amount, cid))


def _project(conn, cid: int, no: str, title: str, owner: str, spec: tuple[int, int, int]) -> None:
    """spec＝(進度 %, 開始日距今天數, 完成日距今天數)：日期相對今天算，示範的燈號永遠成立。"""
    progress, start, end = spec
    conn.execute("INSERT INTO projects (project_code, project_name, source, necessity, progress, owner, case_id, note,"
                 " start_date, end_date, due_date) VALUES (?, ?, 'DEMO', '必要', ?, ?, ?, '示範資料，可一鍵清除', ?, ?, ?)",
                 (f"DEMO-PRJ-{no}", title.split("（")[0].replace("［測試］", "［測試］專案：", 1), progress, owner, cid,
                  _d(start), _d(end), _d(end)))


def _d(days: int | None) -> str:
    """距今天幾天的日期；None＝不填。"""
    from datetime import date, timedelta
    return "" if days is None else (date.today() + timedelta(days=days)).isoformat()


def _contract_dates(conn, kid: int, spec: dict[str, Any]) -> None:
    """合約到期相關欄位（日期相對今天算）：end 到期日、reason 提前結束（灰燈）、note 進度說明、
    warranty 保固到期、maint 維護到期。spec 空＝不設到期日（示範「未設到期日」）。"""
    conn.execute("UPDATE contracts SET start_date = ?, end_date = ?, end_reason = ?, progress_note = ?,"
                 " warranty_end_date = ?, maintenance_end_date = ? WHERE id = ?",
                 (_d(-365) if "end" in spec else "", _d(spec.get("end")), spec.get("reason", ""), spec.get("note", ""),
                  _d(spec.get("warranty")), _d(spec.get("maint")), kid))
