"""V2 試用版：給畫面用的唯讀查詢（設計稿第 2 版：案件總覽、請款與分攤、我的待辦）。

只讀不寫；承辦可視範圍照 V1（set_owner_scope）。數字口徑（每筆請款各自算，再加總）：
- 已交會計 sent：引用這筆請款、狀態 sent_to_accounting 的申請單金額。
- 核銷進行中 in_progress：送出或退回中的申請單金額。
- 還沒分攤 unallocated：請款金額 − 已鎖定批次覆蓋 − 直接掛部門的有效核銷。
- 已封存的費用區段（舊版排程）不算。合約總額＝案件下各費用對到的合約金額加總（同一合約只算一次）。
查詢一律批次撈（不逐案、逐單查），避免待辦頁查詢次數隨案件數暴增。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app import store
from app.v2_reimbursement import HOLDING_STATUSES, ReimbursementError, _friendly_db_errors, _id


def _case_scope(alias: str = "c") -> tuple[str, list[Any]]:
    """限縮到操作者看得到的案件（承辦比負責人、組長比組別；其他角色看全部）。"""
    scope = store._owner_scope.get()
    if not scope:
        return "", []
    w, p = store._scope_where("cases", scope, alias)
    return f" AND {w}", p


def _check_case(conn, case_id: int) -> dict[str, Any]:
    c = conn.execute("SELECT * FROM cases WHERE id = ?", (_id(case_id, "案件"),)).fetchone()
    if c is None:
        raise ReimbursementError(f"找不到案件 {case_id}", http_status=404)
    scope = store._owner_scope.get()
    if scope and not store._row_in_scope(conn, "cases", c["id"], scope):
        raise ReimbursementError("你看不到這個案件", http_status=403)
    return c


def _marks(seq) -> str:
    return ",".join("?" * len(seq))


def _settlements(conn, case_ids: list[int]) -> list[dict[str, Any]]:
    """多個案件的請款，一次撈完，附每筆的覆蓋、核銷、交會計、掛部門金額與涵蓋它的鎖定批次。"""
    if not case_ids:
        return []
    h = _marks(HOLDING_STATUSES)
    rows = conn.execute(f"""
        SELECT s.id, s.expense_id, s.schedule_id, s.invoice_no, s.invoice_date, s.claim_amount, s.settle_month,
               s.billing_start, s.billing_end, s.vendor_name, s.vendor_tax_id, m.case_id
          FROM expense_settlements s JOIN expense_masters m ON m.id = s.expense_id
          LEFT JOIN expense_sections se ON se.id = s.section_id
         WHERE m.case_id IN ({_marks(case_ids)}) AND COALESCE(se.archived, 0) = 0
         ORDER BY s.billing_start, s.id""", tuple(case_ids)).fetchall()
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    im = _marks(ids)
    cov: dict[int, int] = {}
    batches: dict[int, list[dict[str, Any]]] = {}
    for r in conn.execute(f"SELECT i.settlement_id AS s, i.covered_amount AS c, b.id, b.batch_no FROM allocation_batch_items i"
                          f" JOIN allocation_batches b ON b.id = i.batch_id WHERE b.status = 'locked'"
                          f" AND i.settlement_id IN ({im}) ORDER BY b.id", tuple(ids)):
        cov[r["s"]] = cov.get(r["s"], 0) + int(r["c"])
        batches.setdefault(r["s"], []).append({"id": r["id"], "batch_no": r["batch_no"], "covered": int(r["c"])})
    ref: dict[int, dict[str, int]] = {}
    forms: dict[int, list[dict[str, Any]]] = {}
    for r in conn.execute(f"SELECT l.settlement_id AS s, l.amount, l.allocation_batch_id AS b, f.id, f.form_no, f.status"
                          f" FROM reimbursement_lines l JOIN reimbursement_forms f ON f.id = l.form_id"
                          f" WHERE l.settlement_id IN ({im}) AND f.status <> 'void' ORDER BY f.id", tuple(ids)):
        d = ref.setdefault(r["s"], {"referenced": 0, "sent": 0, "dept_used": 0})
        if r["status"] in HOLDING_STATUSES:
            d["referenced"] += int(r["amount"])
            if r["b"] is None:
                d["dept_used"] += int(r["amount"])
        if r["status"] == "sent_to_accounting":
            d["sent"] += int(r["amount"])
        lst = forms.setdefault(r["s"], [])
        if not any(x["id"] == r["id"] for x in lst):
            lst.append({"id": r["id"], "form_no": r["form_no"], "status": r["status"]})
    out = []
    for r in rows:
        claim = int(r["claim_amount"] or 0)
        d = ref.get(r["id"], {"referenced": 0, "sent": 0, "dept_used": 0})
        covered = cov.get(r["id"], 0)
        out.append({**r, "claim_amount": claim, "covered": covered, **d,
                    "in_progress": d["referenced"] - d["sent"],
                    "free": max(claim - covered - d["dept_used"], 0), "remaining": claim - d["referenced"],
                    "batches": batches.get(r["id"], []), "forms": forms.get(r["id"], []),
                    "batch_no": (batches.get(r["id"]) or [{}])[-1].get("batch_no")})
    return out


def _period_state(s: dict[str, Any] | None) -> tuple[str, str, int | None]:
    """(狀態, 下一步動作, 相關申請單 id)；同一筆請款有多張單時依急迫程度取一個。"""
    if s is None:
        return "還沒請款", "register", None
    by = {f["status"]: f for f in s["forms"]}
    if "returned" in by:
        return "已退回", "form", by["returned"]["id"]
    if "submitted" in by:
        return "交件中", "delivery", by["submitted"]["id"]
    if "draft" in by:
        return "申請單草稿", "form", by["draft"]["id"]
    if s["free"] > 0:
        return "待分攤", "allocate", None
    if s["remaining"] > 0:
        return "待開申請單", "form", None
    if s["sent"] >= s["claim_amount"] and s["claim_amount"] > 0:
        return "已交會計", "form", (by.get("sent_to_accounting") or {}).get("id")
    return "處理中", "form", None


@_friendly_db_errors
def list_cases() -> list[dict[str, Any]]:
    """V2 案件清單：有預算、專案、合約或費用資料的案件，附「目前階段」（流程從哪裡開始、走到哪）。"""
    with store.connect() as conn:
        w, p = _case_scope("c")
        rows = conn.execute(f"""
            SELECT c.id, c.case_code, c.title, c.owner, c.status,
                   CASE WHEN EXISTS (SELECT 1 FROM expense_settlements s JOIN expense_masters m ON m.id = s.expense_id
                                      WHERE m.case_id = c.id) THEN '核銷中'
                        WHEN EXISTS (SELECT 1 FROM expense_masters m WHERE m.case_id = c.id)
                          OR EXISTS (SELECT 1 FROM contracts k WHERE k.case_id = c.id) THEN '合約已簽、還沒請款'
                        WHEN EXISTS (SELECT 1 FROM projects j WHERE j.case_id = c.id) THEN '專案進行中'
                        ELSE '預算階段' END AS stage,
                   (SELECT COALESCE(SUM(b.amount), 0) FROM budgets b WHERE b.case_id = c.id AND b.status = 'active') AS budget,
                   (SELECT COUNT(*) FROM reimbursement_forms f WHERE f.case_id = c.id AND f.status <> 'void') AS forms,
                   (SELECT COUNT(*) FROM reimbursement_forms f WHERE f.case_id = c.id AND f.status = 'submitted') AS open_forms
              FROM cases c
             WHERE (EXISTS (SELECT 1 FROM expense_masters m WHERE m.case_id = c.id)
                    OR EXISTS (SELECT 1 FROM contracts k WHERE k.case_id = c.id)
                    OR EXISTS (SELECT 1 FROM projects j WHERE j.case_id = c.id AND j.status = 'active')
                    OR EXISTS (SELECT 1 FROM budgets b WHERE b.case_id = c.id AND b.status = 'active')){w}
             ORDER BY c.case_code""", tuple(p)).fetchall()
        # 核銷中的案件再分一次：合約都請完款、每筆請款都交會計了＝「已全部交會計」（部門結案）
        busy = [r["id"] for r in rows if r["stage"] == "核銷中"]
        if busy:
            sets = _settlements(conn, busy)
            totals = {r["case_id"]: r["t"] for r in conn.execute(
                f"SELECT m.case_id, SUM(COALESCE(k.amount, m.total_amount)) AS t FROM expense_masters m"
                f" LEFT JOIN contracts k ON k.id = m.contract_id WHERE m.case_id IN ({_marks(busy)}) GROUP BY m.case_id",
                tuple(busy))}
            for r in rows:
                mine = [x for x in sets if x["case_id"] == r["id"]]
                if mine and all(x["sent"] >= x["claim_amount"] for x in mine)                         and sum(x["claim_amount"] for x in mine) >= (totals.get(r["id"]) or 0):
                    r["stage"] = "已全部交會計"
        return rows


@_friendly_db_errors
def case_overview(case_id: int) -> dict[str, Any]:
    with store.connect() as conn:
        c = _check_case(conn, case_id)
        contracts = [dict(k) for k in conn.execute(
            "SELECT DISTINCT k.id, k.contract_code, k.contract_name, k.amount, k.end_date, k.end_reason, k.progress_note,"
            " k.warranty_end_date, k.maintenance_end_date FROM expense_masters m"
            " JOIN contracts k ON k.id = m.contract_id WHERE m.case_id = ? ORDER BY k.id", (c["id"],))]
        for k in contracts:                     # 到期燈號沿用 V1 規則（紅已到期／黃 3 個月內／綠／灰不續約或整併／未設）
            k["expiry_light"] = store.contract_expiry_light(k["end_date"], k["end_reason"])
            k["expiry_label"] = store.CONTRACT_LIGHT_LABEL[k["expiry_light"]]
            k["needs_note"] = store.contract_needs_progress_note(k)
        expenses = conn.execute("SELECT id, expense_name, total_amount, contract_id FROM expense_masters WHERE case_id = ?",
                                (c["id"],)).fetchall()
        schedules = conn.execute("""
            SELECT sc.id, sc.seq, sc.expense_month, sc.planned_amount, m.id AS expense_id
              FROM expense_schedules sc JOIN expense_sections se ON se.id = sc.section_id
              JOIN expense_masters m ON m.id = se.expense_id
             WHERE m.case_id = ? AND COALESCE(se.archived, 0) = 0 ORDER BY sc.expense_month, sc.seq""",
            (c["id"],)).fetchall()
        sets = _settlements(conn, [c["id"]])
        by_schedule: dict[Any, list[dict[str, Any]]] = {}
        for s in sets:
            by_schedule.setdefault(s["schedule_id"], []).append(s)
        forms = conn.execute("SELECT id, form_no, status, total_amount, net_payable, submitted_by, replaces_form_id"
                             " FROM reimbursement_forms WHERE case_id = ? ORDER BY id", (c["id"],)).fetchall()
        periods = []
        rows = [(sc, s) for sc in schedules for s in (by_schedule.get(sc["id"]) or [None])]
        for n, (sc, s) in enumerate(rows, start=1):
            state, action, form_id = _period_state(s)
            periods.append({"no": n, "schedule_id": sc["id"], "expense_id": sc["expense_id"], "month": sc["expense_month"],
                            "seq": sc["seq"], "planned": int(sc["planned_amount"] or 0),
                            "settlement_id": s and s["id"], "invoice_no": s and s["invoice_no"],
                            "claim": s and s["claim_amount"], "referenced": s and s["referenced"],
                            "sent": s["sent"] if s else 0, "in_progress": s["in_progress"] if s else 0,
                            "unallocated": s["free"] if s else 0,
                            "batch_no": s and s["batch_no"], "forms": s["forms"] if s else [],
                            "state": state, "action": action, "form_id": form_id})
        contract_total = sum(int(k["amount"] or 0) for k in contracts)
        no_contract = sum(int(e["total_amount"] or 0) for e in expenses if not e["contract_id"])
        total = contract_total + no_contract
        claimed = sum(s["claim_amount"] for s in sets)
        budgets = [dict(b) for b in conn.execute("SELECT id, budget_code, category, fiscal_year, amount FROM budgets"
                                                 " WHERE case_id = ? AND status = 'active' ORDER BY id", (case_id,))]
        projects = [dict(j) for j in conn.execute("SELECT id, project_code, project_name, progress, start_date, end_date FROM projects"
                                                  " WHERE case_id = ? AND status = 'active' ORDER BY id", (case_id,))]
        return {"case": c, "contract": contracts[0] if contracts else None, "contracts": contracts, "budgets": budgets,
                "projects": [{**j, "light": store.wbs_auto_rag(j["progress"] or 0, j["start_date"], j["end_date"])}
                             for j in projects],
                "expenses": expenses, "periods": periods, "forms": forms,
                "kpi": {"contract_total": total, "claimed": claimed, "unclaimed": max(total - claimed, 0),
                        "sent": sum(s["sent"] for s in sets), "in_progress": sum(s["in_progress"] for s in sets),
                        "unallocated": sum(s["free"] for s in sets)}}


@_friendly_db_errors
def allocatable_settlements(case_id: int) -> list[dict[str, Any]]:
    with store.connect() as conn:
        c = _check_case(conn, case_id)
        return _settlements(conn, [c["id"]])


@_friendly_db_errors
def case_documents(case_id: int) -> list[dict[str, Any]]:
    """這個案件在 V1 的文件（給交件包掛檔用）。"""
    with store.connect() as conn:
        c = _check_case(conn, case_id)
        return conn.execute("SELECT d.id, d.file_name, d.document_type FROM documents d LEFT JOIN contracts k"
                            " ON k.id = d.contract_id WHERE d.status = 'active' AND (d.case_id = ? OR k.case_id = ?)"
                            " ORDER BY d.id", (c["id"], c["id"])).fetchall()


@_friendly_db_errors
def units() -> list[dict[str, Any]]:
    with store.connect() as conn:
        return conn.execute("SELECT id, canonical_code AS code, canonical_name AS name FROM unit_master"
                            " WHERE status = 'active' ORDER BY canonical_code").fetchall()


@_friendly_db_errors
def categories() -> list[str]:
    with store.connect() as conn:
        return [r["category"] for r in conn.execute(
            "SELECT DISTINCT category FROM category_shares WHERE share_pct > 0 ORDER BY category")]


def _days_since(day: str) -> int | None:
    try:
        return max((date.today() - date.fromisoformat((day or "")[:10])).days, 0)
    except ValueError:
        return None


@_friendly_db_errors
def workbench(mine_only: bool = False, actor: str = "") -> dict[str, Any]:
    """我的待辦：W1 請款待分攤、W2 分攤草稿、W3 申請單草稿／退回、W4 交件包待核對、W5 可以交會計。

    mine_only＝「我經手的」：我負責的案件，或我建立／送出過申請單、建立過分攤批次的案件。
    """
    from app import v2_delivery as dl
    with store.connect() as conn:
        w, p = _case_scope("c")
        mine, margs = "", []
        if mine_only:
            mine = (" AND (c.owner = ? OR EXISTS (SELECT 1 FROM reimbursement_forms f WHERE f.case_id = c.id"
                    " AND (f.created_by = ? OR f.submitted_by = ?)) OR EXISTS (SELECT 1 FROM allocation_batches b"
                    " WHERE b.case_id = c.id AND b.created_by = ?))")
            margs = [actor] * 4
        cases = {c["id"]: c for c in conn.execute(
            f"SELECT c.id, c.case_code, c.title, c.owner FROM cases c WHERE 1 = 1{w}{mine}", tuple([*p, *margs]))}
        lanes: dict[str, list[dict[str, Any]]] = {k: [] for k in ("W1", "W2", "W3", "W4", "W5")}
        ids = list(cases)
        base = {cid: {"case_id": cid, "case": f"{c['case_code']} {c['title']}", "handler": c["owner"]}
                for cid, c in cases.items()}
        for s in _settlements(conn, ids):
            if s["free"] > 0:
                lanes["W1"].append({**base[s["case_id"]], "ref": s["invoice_no"] or f"請款 {s['id']}", "amount": s["free"],
                                    "why": "還沒分攤", "since": s["settle_month"], "days": _days_since(s["billing_end"])})
        if ids:
            for b in conn.execute(f"SELECT id, case_id, batch_no, original_amount, created_at FROM allocation_batches"
                                  f" WHERE case_id IN ({_marks(ids)}) AND status = 'draft'", tuple(ids)):
                lanes["W2"].append({**base[b["case_id"]], "ref": b["batch_no"], "batch_id": b["id"],
                                    "amount": int(b["original_amount"]), "why": "草稿還沒鎖定",
                                    "since": b["created_at"][:10], "days": _days_since(b["created_at"])})
            for f in conn.execute(f"SELECT * FROM reimbursement_forms WHERE case_id IN ({_marks(ids)})"
                                  f" AND status IN ('draft', 'returned', 'submitted') ORDER BY id", tuple(ids)):
                row = {**base[f["case_id"]], "ref": f["form_no"], "form_id": f["id"], "amount": int(f["total_amount"])}
                if f["status"] == "returned":
                    lanes["W3"].insert(0, {**row, "tag": "退回", "why": f"退回：{f['return_reason']}",
                                           "since": (f["returned_at"] or "")[:10], "days": _days_since(f["returned_at"])})
                elif f["status"] == "draft":
                    lanes["W3"].append({**row, "tag": "草稿", "why": "還沒送出", "since": f["created_at"][:10],
                                        "days": _days_since(f["created_at"])})
                else:
                    pkg = dl.evaluate(conn, f)
                    since = (f["submitted_at"] or "")[:10]
                    if pkg["ready"]:
                        lanes["W5"].append({**row, "why": "交件包都核對過了", "since": since, "days": _days_since(since),
                                            "self_checked": len(pkg["self_checked"])})
                    else:
                        gap = "、".join(f"{m['doc_label']}{(' ' + m['note']) if m.get('note') else ''}" for m in pkg["missing"])
                        lanes["W4"].append({**row, "why": gap, "self_checked": len(pkg["self_checked"]), "since": since,
                                            "days": _days_since(since)})
        return {"lanes": lanes, "counts": {k: len(v) for k, v in lanes.items()}}


def _add_dept(dept: dict[Any, dict[str, Any]], r: Any) -> None:
    """同一個單位（主檔 id）不論批次分攤或直接掛部門，都合成一列。"""
    key = r["u"] if r["u"] is not None else f"name:{r['unit_name']}"
    name = f"{r['unit_code'] or ''} {r['unit_name'] or ''}".strip() or f"單位 {r['u']}"
    row = dept.setdefault(key, {"name": name, "amount": 0})
    row["amount"] += int(r["s"] or 0)


@_friendly_db_errors
def department_summary(year: str = "") -> dict[str, Any]:
    """全部門總覽（部長／處長）：四個金額、各部門本期分攤合計、需要注意的單、各承辦待辦數。只算看得到的案件。"""
    with store.connect() as conn:
        w, p = _case_scope("c")
        cases = {c["id"]: c for c in conn.execute(f"SELECT c.id, c.case_code, c.title, c.owner FROM cases c"
                                                   f" WHERE EXISTS (SELECT 1 FROM expense_masters m WHERE m.case_id = c.id){w}",
                                                   tuple(p))}
        ids = list(cases)
        sets = [s for s in _settlements(conn, ids) if not year or (s["settle_month"] or "").startswith(year)]
        kpi = {"claimed": sum(s["claim_amount"] for s in sets), "sent": sum(s["sent"] for s in sets),
               "in_progress": sum(s["in_progress"] for s in sets), "unallocated": sum(s["free"] for s in sets)}
        year_cases = {s["case_id"] for s in sets}
        dept: dict[Any, dict[str, Any]] = {}
        returned = self_checked = 0
        attention: list[dict[str, Any]] = []
        if ids:
            m = _marks(ids)
            for r in conn.execute(f"SELECT a.unit_master_id AS u, COALESCE(um.canonical_name, a.unit_name) AS unit_name,"
                                  f" COALESCE(um.canonical_code, a.unit_code) AS unit_code, SUM(a.amount) AS s"
                                  f" FROM reimbursement_line_allocations a JOIN reimbursement_lines l ON l.id = a.line_id"
                                  f" LEFT JOIN unit_master um ON um.id = a.unit_master_id"
                                  f" JOIN reimbursement_forms f ON f.id = l.form_id WHERE f.case_id IN ({m})"
                                  f" AND f.status IN ('submitted', 'returned', 'sent_to_accounting')"
                                  f"{' AND f.settle_month LIKE ?' if year else ''} GROUP BY a.unit_master_id",
                                  tuple([*ids, *([year + '%'] if year else [])])):
                _add_dept(dept, r)
            for r in conn.execute(f"SELECT l.unit_master_id AS u, COALESCE(um.canonical_name, l.dept_name) AS unit_name,"
                                  f" COALESCE(um.canonical_code, '') AS unit_code, SUM(l.amount) AS s FROM reimbursement_lines l"
                                  f" JOIN reimbursement_forms f ON f.id = l.form_id"
                                  f" LEFT JOIN unit_master um ON um.id = l.unit_master_id WHERE f.case_id IN ({m})"
                                  f" AND l.cost_target_type = 'dept' AND f.status IN ('submitted', 'returned', 'sent_to_accounting')"
                                  f"{' AND f.settle_month LIKE ?' if year else ''} GROUP BY l.unit_master_id, l.dept_name",
                                  tuple([*ids, *([year + '%'] if year else [])])):
                _add_dept(dept, r)
            returned = conn.execute(f"SELECT COUNT(*) AS n FROM reimbursement_forms WHERE case_id IN ({m}) AND status = 'returned'"
                                    f"{' AND settle_month LIKE ?' if year else ''}",
                                    tuple([*ids, *([year + '%'] if year else [])])).fetchone()["n"]
            # 已請款超過合約總額
            for r in conn.execute(f"SELECT m.case_id, k.contract_code, k.amount, SUM(s.claim_amount) AS claimed"
                                  f" FROM expense_settlements s JOIN expense_masters m ON m.id = s.expense_id"
                                  f" JOIN contracts k ON k.id = m.contract_id WHERE m.case_id IN ({m})"
                                  f" GROUP BY m.case_id, k.id HAVING k.amount > 0 AND SUM(s.claim_amount) > k.amount", tuple(ids)):
                if year and r["case_id"] not in year_cases:     # 選年度時只提醒當年有請款的案件
                    continue
                c = cases[r["case_id"]]
                attention.append({"case_id": r["case_id"], "case": f"{c['case_code']} {c['title']}", "kind": "超過合約",
                                  "detail": f"合約 {r['contract_code']} {int(r['amount']):,}，已請款 {int(r['claimed']):,}", "days": None})
        wb = workbench()
        if year:
            wb["lanes"] = {k: [r for r in v if (r.get("since") or "").startswith(year)] for k, v in wb["lanes"].items()}
        others: list[dict[str, Any]] = []
        for lane, label in (("W3", "退回或草稿"), ("W4", "交件包卡住"), ("W1", "還沒分攤")):
            for row in wb["lanes"][lane]:
                if (row.get("days") or 0) >= 3 or row.get("tag") == "退回":
                    others.append({"case_id": row["case_id"], "case": row["case"], "kind": label,
                                      "detail": f"{row['ref']}：{row['why']}", "days": row.get("days"),
                                      "form_id": row.get("form_id")})
        self_checked = sum(1 for r in wb["lanes"]["W4"] + wb["lanes"]["W5"] if r.get("self_checked"))
        load: dict[str, int] = {}
        for rows in wb["lanes"].values():
            for r in rows:
                load[r["handler"] or "（未指定）"] = load.get(r["handler"] or "（未指定）", 0) + 1
        others.sort(key=lambda a: -(a["days"] or 0))
        attention = attention + others[:20]                 # 超過合約永遠在最前面、不會被截掉
        n_cases = len(year_cases) if year else len(ids)
        return {"kpi": kpi, "cases": n_cases, "returned": returned, "self_checked": self_checked,
                "departments": sorted(dept.values(), key=lambda d: -d["amount"]),
                "attention": attention, "handlers": sorted(({"handler": k, "count": v} for k, v in load.items()),
                                                               key=lambda d: -d["count"])}
