"""V2 試用版假資料（S8）：跟設計稿同一套情境，掛在 V1「示範資料」載入／清空上。

- 所有列都帶 DEMO- 標記（案件、合約、費用名稱、發票、單位代號），清空只刪這些，不碰真資料。
- 情境：案件 DEMO-2026-0074 儲存設備維護，合約 6 期、每期 20,000，按比例 60／30／10：
  第 1 期：分攤鎖定 → 申請單送出 → 交件包全核對 → 已交會計
  第 2 期：分攤鎖定 → 申請單送出（有扣款 1,000／200／300，實付 18,500）→ 交件包還差 2 項
  第 3 期：請款已登錄，還沒分攤
  第 4～6 期：還沒請款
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


def _one(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    return conn.execute(sql, args).fetchone()


def v2_demo_exists() -> bool:
    with store.connect() as conn:
        return _one(conn, "SELECT 1 FROM cases WHERE case_code = ?", (CASE_CODE,)) is not None


def clear_v2_demo() -> dict[str, int]:
    """只刪 DEMO 案件底下的 V2 資料與它用到的 V1 費用資料、DEMO 單位。"""
    out: dict[str, int] = {}
    with store.connect() as conn:
        case = _one(conn, "SELECT id FROM cases WHERE case_code = ?", (CASE_CODE,))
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
            ]
            for table, sql in steps:
                out[table] = conn.execute(sql).rowcount
        out["unit_master"] = conn.execute("DELETE FROM unit_master WHERE canonical_code LIKE ?", (PREFIX + "%",)).rowcount
        out["unit_aliases"] = conn.execute("DELETE FROM unit_aliases WHERE alias_code LIKE ?", (PREFIX + "%",)).rowcount
        # 案件與合約本身由 V1 clear_demo_data 刪（DEMO- 開頭）；單獨呼叫時這裡也一起刪
        out["contracts"] = conn.execute("DELETE FROM contracts WHERE contract_code = 'DEMO-CT-074'").rowcount
        out["cases"] = conn.execute("DELETE FROM cases WHERE case_code = ?", (CASE_CODE,)).rowcount
    return out


def load_v2_demo() -> dict[str, Any]:
    """建立 V2 情境；已經有就先清掉重建（可重複按）。"""
    from app import v2_batches as bt
    from app import v2_delivery as dl
    from app import v2_reimbursement as rm

    clear_v2_demo()
    token = store._owner_scope.set(None)          # 示範資料由主管／助理建立，建立過程不受範圍限制
    try:
        return _build(bt, dl, rm)
    except Exception:
        clear_v2_demo()                            # 失敗就整套清掉，不留半套
        raise
    finally:
        store._owner_scope.reset(token)


def _build(bt, dl, rm) -> dict[str, Any]:
    with store.connect() as conn:
        cid = conn.execute("INSERT INTO cases (case_code, title, owner, status, amount) VALUES (?, ?, ?, 'approved', ?)",
                           (CASE_CODE, "［測試］儲存設備維護", "ap03", 120000)).lastrowid
        kid = conn.execute("INSERT INTO contracts (contract_code, contract_name, vendor_name, amount, case_id)"
                           " VALUES ('DEMO-CT-074', '［測試］儲存設備維護合約', 'DEMO-甲廠商', 120000, ?)", (cid,)).lastrowid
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
