"""V2 試用版：核銷申請單計算與額度檢核（契約 AI/V2試用版_MVP契約_2026-11-26.md 4.0、4.1、D、D2、E、E2）。

- 草稿不佔額度；送出、退回、交會計佔額度；作廢退回額度。
- 額度三道檢查（送出、修改退回單時都在 BEGIN IMMEDIATE 交易內重驗，兩人同時送出只會一張成功）：
  1. 同一筆請款被所有有效申請單引用的總額 ≤ 請款金額。
  2. 引用分攤批次時：同一組（批次, 請款）引用總額 ≤ 該批次對這筆請款的覆蓋額；同一批次引用總額 ≤ 批次原額。
  3. 直接掛部門時：同一筆請款的部門引用總額 ≤ 請款金額 − 已鎖定批次覆蓋的部分（被批次分攤的錢只能透過批次核銷）。
- 退回單可修改：修改後立刻重驗額度、重算各部門本次分攤額與發票快照，狀態維持退回（仍佔額度）。
- 扣款記在受款人層級（reimbursement_payees），表頭 F11–F13 是加總；F14 = F10 − F11 − F12 − F13，負數擋下。
- 引用分攤批次的明細用最大餘數法算各部門本次分攤額（allocate_partial），存 reimbursement_line_allocations。
- 承辦只能碰自己可視範圍內的案件（沿用 V1 set_owner_scope）；所有寫入寫 V1 audit_logs。
- 跟 V1 payments／請款進度不同步（契約第 3 節界線）。
"""
from __future__ import annotations

import functools
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from app import store
from app.v2_allocation import MAX_AMOUNT, AllocationError, allocate_partial

TPE = timezone(timedelta(hours=8))
HOLDING_STATUSES = ("submitted", "returned", "sent_to_accounting")   # 佔額度的狀態
EDITABLE_STATUSES = ("draft", "returned")
DEDUCTION_FIELDS = ("tax_withheld", "nhi_withheld", "advance_offset")
FIELD_LABELS = {"tax_withheld": "代扣稅款", "nhi_withheld": "代扣補充保費", "advance_offset": "暫借款"}
STATUS_LABELS = {"draft": "草稿", "submitted": "已送出", "returned": "已退回",
                 "sent_to_accounting": "已交會計", "void": "已作廢"}
TAX_ID_RE = re.compile(r"^\d{8}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


class ReimbursementError(ValueError):
    """申請單規則不合法；訊息給助理看。http_status 給 API 層對應狀態碼（預設 422）。"""

    def __init__(self, message: str = "", http_status: int = 422):
        super().__init__(message)
        self.http_status = http_status


MAX_DB_ID = 2 ** 63 - 1


def _friendly_db_errors(fn):
    """資料庫忙碌（別人正在送出）時給白話訊息，不讓原始例外直接冒出去。"""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                raise ReimbursementError("系統正在處理別人的送出，請稍候再按一次", http_status=409) from None
            raise
        except OverflowError:
            raise ReimbursementError("編號或金額超出範圍") from None
        except sqlite3.IntegrityError as e:
            raise ReimbursementError(f"資料不符合規則，沒有存檔（{e}）") from None
    return wrapper


def now_tpe() -> str:
    return datetime.now(TPE).isoformat(timespec="seconds")


def _status(s: str) -> str:
    return STATUS_LABELS.get(s, s)


def _int(value: Any, label: str, positive: bool = False) -> int:
    if isinstance(value, bool):
        raise ReimbursementError(f"{label}必須是整數元")
    if value is None or value == "":
        value = 0
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise ReimbursementError(f"{label}必須是整數元，收到 {value}")
        value = int(value)
    if not isinstance(value, int):
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            raise ReimbursementError(f"{label}必須是整數元，收到 {value!r}") from None
        if not d.is_finite() or d != d.to_integral_value():
            raise ReimbursementError(f"{label}必須是整數元，收到 {value!r}")
        value = int(d)
    if value < 0 or (positive and value == 0):
        raise ReimbursementError(f"{label}必須{'大於' if positive else '大於等於'} 0，收到 {value}")
    if value > MAX_AMOUNT:
        raise ReimbursementError(f"{label}超過上限")
    return value


def _id(value: Any, label: str) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise ReimbursementError(f"{label}沒有填或格式不對")
    try:
        v = int(str(value).strip())
    except ValueError:
        raise ReimbursementError(f"{label}格式不對：{value!r}") from None
    if v <= 0 or v > MAX_DB_ID:
        raise ReimbursementError(f"{label}格式不對：{value!r}")
    return v


def _money(n: int) -> str:
    return f"{n:,}"


def _validate(table: str, fields: dict[str, Any]) -> None:
    try:
        store.validate_status_fields(table, fields)
    except ValueError as e:
        raise ReimbursementError(f"選項不在允許範圍：{e}") from None


# ── 明細與受款人正規化 ───────────────────────────────

def _normalize_line(n: int, ln: dict[str, Any]) -> dict[str, Any]:
    target = ln.get("cost_target_type") or "batch"
    ptype = ln.get("payee_type") or "vendor"
    _validate("reimbursement_lines", {"cost_target_type": target, "payee_type": ptype})
    tax_id = str(ln.get("vendor_tax_id") or "").strip()
    emp = str(ln.get("employee_no") or "").strip()
    if ptype == "vendor":
        if not TAX_ID_RE.match(tax_id):
            raise ReimbursementError(f"第 {n} 列廠商統編要 8 碼數字，收到 {tax_id or '（空白）'}")
        if emp:
            raise ReimbursementError(f"第 {n} 列是廠商，不能同時填員工編號")
        ident = tax_id
    else:
        if not emp:
            raise ReimbursementError(f"第 {n} 列是員工，要填員工編號")
        if tax_id:
            raise ReimbursementError(f"第 {n} 列是員工，不能同時填廠商統編")
        ident = emp
    key = str(ln.get("payee_key") or ident).strip()
    if key != ident:
        raise ReimbursementError(f"第 {n} 列受款人識別碼 {key} 跟統編／員編 {ident} 不一致")
    out = {"settlement_id": _id(ln.get("settlement_id"), f"第 {n} 列的請款"),
           "item_name": str(ln.get("item_name") or ""),
           "amount": _int(ln.get("amount"), f"第 {n} 列金額", positive=True),
           "cost_target_type": target, "allocation_batch_id": None, "unit_master_id": None,
           "dept_name": str(ln.get("dept_name") or ""), "payee_type": ptype, "payee_key": key,
           "payee": str(ln.get("payee") or ""), "vendor_tax_id": tax_id, "employee_no": emp}
    if target == "batch":
        out["allocation_batch_id"] = _id(ln.get("allocation_batch_id"), f"第 {n} 列的分攤批次")
    else:
        out["unit_master_id"] = _id(ln.get("unit_master_id"), f"第 {n} 列的部門")
    return out


def _normalize(lines: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out = [_normalize_line(n, ln) for n, ln in enumerate(lines or [], start=1)]
    seen: dict[str, dict[str, Any]] = {}
    for n, ln in enumerate(out, start=1):
        first = seen.setdefault(ln["payee_key"], ln)
        if first["payee_type"] != ln["payee_type"]:
            raise ReimbursementError(f"第 {n} 列受款人 {ln['payee_key']} 的類型跟前面不一致")
    return out


# ── 純計算 ───────────────────────────────────────────

def compute_totals(lines: Iterable[dict[str, Any]], payees: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """依明細與各受款人扣款，算 F10–F14 與每位受款人的實付。"""
    gross: dict[str, int] = {}
    for n, ln in enumerate(lines, start=1):
        key = str(ln.get("payee_key") or "").strip()
        if not key:
            raise ReimbursementError(f"第 {n} 列沒有受款人（統編或員編）")
        gross[key] = gross.get(key, 0) + _int(ln.get("amount"), f"第 {n} 列金額", positive=True)
    per: dict[str, dict[str, int]] = {k: {"gross_amount": v, **{f: 0 for f in DEDUCTION_FIELDS}} for k, v in gross.items()}
    seen: set[str] = set()
    for p in payees or []:
        key = str(p.get("payee_key") or "").strip()
        if key in seen:
            raise ReimbursementError(f"受款人 {key} 的扣款填了兩次")
        seen.add(key)
        for f in DEDUCTION_FIELDS:
            if f in p and p[f] is None:
                raise ReimbursementError(f"受款人 {key or '（空白）'} 的{FIELD_LABELS[f]}不是有效的金額")
        vals = {f: _int(p.get(f), f"受款人 {key or '（空白）'} 的{FIELD_LABELS[f]}") for f in DEDUCTION_FIELDS}
        if key not in per:
            if any(vals.values()):
                raise ReimbursementError(f"受款人 {key or '（空白）'} 有扣款，但申請單明細沒有這位受款人")
            continue
        per[key].update(vals)
    for key, d in per.items():
        d["net_payable"] = d["gross_amount"] - sum(d[f] for f in DEDUCTION_FIELDS)
        if d["net_payable"] < 0:
            raise ReimbursementError(
                f"受款人 {key} 扣款合計 {_money(sum(d[f] for f in DEDUCTION_FIELDS))} 大於請款 "
                f"{_money(d['gross_amount'])}，實付款會變負數")
    total = sum(gross.values())
    tax = sum(d["tax_withheld"] for d in per.values())
    nhi = sum(d["nhi_withheld"] for d in per.values())
    adv = sum(d["advance_offset"] for d in per.values())
    return {"total": total, "tax": tax, "nhi": nhi, "advance": adv, "net": total - tax - nhi - adv, "payees": per}


# ── DB 讀取 ──────────────────────────────────────────

def _one(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    return conn.execute(sql, args).fetchone()


def _check_scope(conn, case_id: int) -> None:
    scope = store._owner_scope.get()
    if scope and not store._row_in_scope(conn, "cases", case_id, scope):
        raise ReimbursementError("你看不到這個案件，不能操作", http_status=403)


def _settlement(conn, sid: int, not_found_status: int = 422) -> dict[str, Any]:
    row = _one(conn, "SELECT s.*, m.case_id AS case_id FROM expense_settlements s"
                     " LEFT JOIN expense_masters m ON m.id = s.expense_id WHERE s.id = ?", (sid,))
    if row is None:
        raise ReimbursementError(f"找不到請款 {sid}", http_status=not_found_status)
    claim = Decimal(str(row["claim_amount"] or 0))
    if claim != claim.to_integral_value() or claim <= 0:
        raise ReimbursementError(f"請款 {row['invoice_no'] or sid} 的金額 {claim} 不是正的整數元，請先更正請款資料")
    row["claim_int"] = int(claim)
    return row


def _sum_lines(conn, where: str, args: list[Any], exclude_form: int | None) -> int:
    marks = ",".join("?" * len(HOLDING_STATUSES))
    sql = (f"SELECT COALESCE(SUM(l.amount), 0) AS s FROM reimbursement_lines l JOIN reimbursement_forms f"
           f" ON f.id = l.form_id WHERE {where} AND f.status IN ({marks})")
    args = [*args, *HOLDING_STATUSES]
    if exclude_form is not None:
        sql += " AND f.id <> ?"
        args.append(exclude_form)
    return int(_one(conn, sql, tuple(args))["s"])


def _locked_coverage(conn, sid: int) -> int:
    return int(_one(conn, "SELECT COALESCE(SUM(i.covered_amount), 0) AS s FROM allocation_batch_items i"
                          " JOIN allocation_batches b ON b.id = i.batch_id WHERE i.settlement_id = ?"
                          " AND b.status = 'locked'", (sid,))["s"])


def _batch_used_by_unit(conn, bid: int, exclude_form: int | None = None) -> dict[int, int]:
    marks = ",".join("?" * len(HOLDING_STATUSES))
    sql = (f"SELECT a.unit_master_id AS u, SUM(a.amount) AS s FROM reimbursement_line_allocations a"
           f" JOIN reimbursement_lines l ON l.id = a.line_id JOIN reimbursement_forms f ON f.id = l.form_id"
           f" WHERE l.allocation_batch_id = ? AND f.status IN ({marks})")
    args: list[Any] = [bid, *HOLDING_STATUSES]
    if exclude_form is not None:
        sql += " AND f.id <> ?"
        args.append(exclude_form)
    sql += " GROUP BY a.unit_master_id"
    return {r["u"]: int(r["s"]) for r in conn.execute(sql, tuple(args))}


def _batch(conn, bid: int, not_found_status: int = 422) -> dict[str, Any]:
    b = _one(conn, "SELECT * FROM allocation_batches WHERE id = ?", (bid,))
    if b is None:
        raise ReimbursementError(f"找不到分攤批次 {bid}", http_status=not_found_status)
    return b


def _batch_finals(conn, bid: int) -> tuple[dict[int, int], dict[int, str]]:
    rows = conn.execute("SELECT unit_master_id, unit_code, final_amount FROM allocation_lines"
                        " WHERE batch_id = ? ORDER BY seq", (bid,)).fetchall()
    return ({r["unit_master_id"]: int(r["final_amount"]) for r in rows},
            {r["unit_master_id"]: r["unit_code"] for r in rows})


@_friendly_db_errors
def settlement_remaining(sid: int) -> dict[str, int]:
    with store.connect() as conn:
        own = _one(conn, "SELECT m.case_id FROM expense_settlements s JOIN expense_masters m ON m.id = s.expense_id"
                         " WHERE s.id = ?", (_id(sid, "請款"),))
        if own is None:
            raise ReimbursementError(f"找不到請款 {sid}", http_status=404)
        _check_scope(conn, own["case_id"])          # 先驗範圍，再驗金額，避免洩漏別案發票號
        s = _settlement(conn, sid, not_found_status=404)
        ref = _sum_lines(conn, "l.settlement_id = ?", [sid], None)
        return {"claim": s["claim_int"], "referenced": ref, "remaining": s["claim_int"] - ref}


@_friendly_db_errors
def batch_remaining(bid: int) -> dict[str, int]:
    with store.connect() as conn:
        b = _batch(conn, bid, not_found_status=404)
        _check_scope(conn, b["case_id"])
        ref = _sum_lines(conn, "l.allocation_batch_id = ?", [bid], None)
        usable = b["status"] == "locked"           # 只有已鎖定的批次能被引用；其他狀態剩餘一律視為 0
        return {"status": b["status"], "original": int(b["original_amount"]), "referenced": ref,
                "remaining": int(b["original_amount"]) - ref if usable else 0}


@_friendly_db_errors
def get_form(form_id: int) -> dict[str, Any]:
    with store.connect() as conn:
        return _get_form(conn, form_id)


def _form_row(conn, form_id: int) -> dict[str, Any]:
    f = _one(conn, "SELECT * FROM reimbursement_forms WHERE id = ?", (form_id,))
    if f is None:
        raise ReimbursementError(f"找不到申請單 {form_id}", http_status=404)
    _check_scope(conn, f["case_id"])
    return f


def _get_form(conn, form_id: int) -> dict[str, Any]:
    f = _form_row(conn, form_id)
    f["lines"] = conn.execute("SELECT * FROM reimbursement_lines WHERE form_id = ? ORDER BY seq", (form_id,)).fetchall()
    f["payees"] = conn.execute("SELECT * FROM reimbursement_payees WHERE form_id = ? ORDER BY id", (form_id,)).fetchall()
    return f


@_friendly_db_errors
def form_dept_amounts(form_id: int) -> dict[int, int]:
    """這張申請單各部門本次分攤額（批次明細看引用分攤明細、部門明細看該列金額）。"""
    with store.connect() as conn:
        _form_row(conn, form_id)
        out: dict[int, int] = {}
        for r in conn.execute(
                "SELECT a.unit_master_id AS u, SUM(a.amount) AS s FROM reimbursement_line_allocations a"
                " JOIN reimbursement_lines l ON l.id = a.line_id WHERE l.form_id = ? GROUP BY a.unit_master_id",
                (form_id,)):
            out[r["u"]] = out.get(r["u"], 0) + int(r["s"])
        for r in conn.execute("SELECT unit_master_id AS u, SUM(amount) AS s FROM reimbursement_lines"
                              " WHERE form_id = ? AND cost_target_type = 'dept' GROUP BY unit_master_id", (form_id,)):
            out[r["u"]] = out.get(r["u"], 0) + int(r["s"])
        return out


# ── 檢核 ─────────────────────────────────────────────

def _check_line_refs(conn, case_id: int, lines: list[dict[str, Any]]) -> None:
    for n, ln in enumerate(lines, start=1):
        sid = ln["settlement_id"]
        s = _settlement(conn, sid)
        if s["case_id"] != case_id:          # 先比案件，訊息不帶別案的發票號（避免洩漏）
            raise ReimbursementError(f"第 {n} 列的請款 {sid} 不屬於這個案件，或你看不到它")
        if ln["cost_target_type"] == "batch":
            b = _batch(conn, ln["allocation_batch_id"])
            if b["case_id"] != case_id:      # 先比案件，再講狀態，不洩漏別案批次編號與狀態
                raise ReimbursementError(f"第 {n} 列的分攤批次 {ln['allocation_batch_id']} 不屬於這個案件，或你看不到它")
            if b["status"] != "locked":
                raise ReimbursementError(f"第 {n} 列的分攤批次 {b['batch_no']} 不是已鎖定狀態，不能引用")
            if _one(conn, "SELECT 1 FROM allocation_batch_items WHERE batch_id = ? AND settlement_id = ?",
                    (ln["allocation_batch_id"], sid)) is None:
                raise ReimbursementError(f"第 {n} 列的分攤批次 {b['batch_no']} 沒有涵蓋請款 {s['invoice_no'] or sid}")
        else:
            um = _one(conn, "SELECT canonical_name FROM unit_master WHERE id = ? AND status = 'active'",
                      (ln["unit_master_id"],))
            if um is None:
                raise ReimbursementError(f"第 {n} 列的部門不在單位主檔裡（或已停用）")
            if not str(ln.get("dept_name") or "").strip():
                ln["dept_name"] = um["canonical_name"]      # 沒填部門名稱：用當下單位主檔名稱定格


def _check_quota(conn, form_id: int, lines: list[dict[str, Any]]) -> None:
    per_s: dict[int, int] = {}
    per_dept_s: dict[int, int] = {}
    per_pair: dict[tuple[int, int], int] = {}
    per_b: dict[int, int] = {}
    for ln in lines:
        sid, amt = ln["settlement_id"], ln["amount"]
        per_s[sid] = per_s.get(sid, 0) + amt
        if ln["allocation_batch_id"] is None:
            per_dept_s[sid] = per_dept_s.get(sid, 0) + amt
        else:
            bid = ln["allocation_batch_id"]
            per_pair[(bid, sid)] = per_pair.get((bid, sid), 0) + amt
            per_b[bid] = per_b.get(bid, 0) + amt
    for sid, amt in per_s.items():
        s = _settlement(conn, sid)
        left = s["claim_int"] - _sum_lines(conn, "l.settlement_id = ?", [sid], form_id)
        if amt > left:
            raise ReimbursementError(
                f"請款 {s['invoice_no'] or sid} 只剩 {_money(left)} 元可核銷，這張單要用 {_money(amt)} 元")
    for sid, amt in per_dept_s.items():
        s = _settlement(conn, sid)
        free = s["claim_int"] - _locked_coverage(conn, sid)
        left = free - _sum_lines(conn, "l.settlement_id = ? AND l.allocation_batch_id IS NULL", [sid], form_id)
        if amt > left:
            raise ReimbursementError(
                f"請款 {s['invoice_no'] or sid} 有 {_money(s['claim_int'] - free)} 元已經用分攤批次分攤，"
                f"直接掛部門只剩 {_money(left)} 元，這張單要用 {_money(amt)} 元")
    for (bid, sid), amt in per_pair.items():
        b = _batch(conn, bid)
        cov = int(_one(conn, "SELECT covered_amount FROM allocation_batch_items WHERE batch_id = ? AND settlement_id = ?",
                       (bid, sid))["covered_amount"])
        left = cov - _sum_lines(conn, "l.allocation_batch_id = ? AND l.settlement_id = ?", [bid, sid], form_id)
        if amt > left:
            raise ReimbursementError(
                f"分攤批次 {b['batch_no']} 對這筆請款只覆蓋 {_money(cov)} 元，剩 {_money(left)} 元，"
                f"這張單要用 {_money(amt)} 元")
    for bid, amt in per_b.items():
        b = _batch(conn, bid)
        left = int(b["original_amount"]) - _sum_lines(conn, "l.allocation_batch_id = ?", [bid], form_id)
        if amt > left:
            raise ReimbursementError(
                f"分攤批次 {b['batch_no']} 只剩 {_money(left)} 元可引用，這張單要用 {_money(amt)} 元")


def _lock_in(conn, form_id: int, actor: str) -> None:
    """佔額度狀態下的定格：重算各部門本次分攤額、發票快照。呼叫前要先 _check_quota。"""
    lines = conn.execute("SELECT * FROM reimbursement_lines WHERE form_id = ? ORDER BY seq", (form_id,)).fetchall()
    conn.execute("DELETE FROM reimbursement_line_allocations WHERE line_id IN"
                 " (SELECT id FROM reimbursement_lines WHERE form_id = ?)", (form_id,))
    ts = now_tpe()
    used_cache: dict[int, dict[int, int]] = {}
    for ln in lines:
        s = _settlement(conn, ln["settlement_id"])
        period = f"{s.get('billing_start') or ''}~{s.get('billing_end') or ''}".strip("~")
        conn.execute("UPDATE reimbursement_lines SET snap_invoice_no = ?, snap_invoice_date = ?,"
                     " snap_billing_period = ?, snap_vendor_name = ? WHERE id = ?",
                     (s.get("invoice_no") or "", s.get("invoice_date") or "", period,
                      s.get("vendor_name") or "", ln["id"]))
        bid = ln["allocation_batch_id"]
        if bid is None:
            continue
        finals, codes = _batch_finals(conn, bid)
        used = used_cache.setdefault(bid, _batch_used_by_unit(conn, bid, exclude_form=form_id))
        try:
            part = allocate_partial(finals, used, ln["amount"], unit_codes=codes)
        except AllocationError as e:
            raise ReimbursementError(f"第 {ln['seq']} 列分攤失敗：{e}") from None
        for uid, amt in part.items():
            conn.execute("INSERT INTO reimbursement_line_allocations (line_id, unit_master_id, unit_code,"
                         " unit_name, amount, prior_used, created_by, created_at) SELECT ?, unit_master_id, unit_code,"
                         " unit_name, ?, ?, ?, ? FROM allocation_lines WHERE batch_id = ? AND unit_master_id = ?",
                         (ln["id"], amt, used.get(uid, 0), actor, ts, bid, uid))
            used[uid] = used.get(uid, 0) + amt


# ── 寫入 ─────────────────────────────────────────────

def _year_and_header(header: dict[str, Any]) -> dict[str, str]:
    h = {k: str(header.get(k) or "").strip() for k in
         ("settle_month", "apply_date", "applicant", "apply_dept", "note", "payment_method")}
    if h["apply_date"] and not DATE_RE.match(h["apply_date"]):
        raise ReimbursementError(f"申請日期要用 YYYY-MM-DD，收到 {h['apply_date']}")
    if h["settle_month"] and not MONTH_RE.match(h["settle_month"]):
        raise ReimbursementError(f"核銷月份要用 YYYY-MM，收到 {h['settle_month']}")
    _validate("reimbursement_forms", {"payment_method": h["payment_method"]})
    return h


def _form_no(conn, case_id: int, year: str) -> str:
    case = _one(conn, "SELECT case_code FROM cases WHERE id = ?", (case_id,))
    groups = re.findall(r"\d+", (case or {}).get("case_code") or "")
    tail = groups[-1] if groups and not (len(groups) == 1 and len(groups[0]) == 4 and groups[0] == year) else str(case_id)
    tail = tail.zfill(4)
    prefix = f"RMB-{year}-{tail}-"
    last = 0
    for r in conn.execute("SELECT form_no FROM reimbursement_forms WHERE substr(form_no, 1, ?) = ?",
                          (len(prefix), prefix)):
        suffix = r["form_no"][len(prefix):]
        if suffix.isdigit():
            last = max(last, int(suffix))
    return f"{prefix}{last + 1:02d}"


def _write_lines_and_payees(conn, form_id: int, lines: list[dict[str, Any]], payees: list[dict[str, Any]],
                            actor: str) -> dict[str, Any]:
    totals = compute_totals(lines, payees)
    conn.execute("DELETE FROM reimbursement_line_allocations WHERE line_id IN"
                 " (SELECT id FROM reimbursement_lines WHERE form_id = ?)", (form_id,))
    conn.execute("DELETE FROM reimbursement_lines WHERE form_id = ?", (form_id,))
    conn.execute("DELETE FROM reimbursement_payees WHERE form_id = ?", (form_id,))
    ts = now_tpe()
    for seq, ln in enumerate(lines, start=1):
        conn.execute(
            "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, item_name, amount, cost_target_type,"
            " allocation_batch_id, unit_master_id, dept_name, payee_type, payee_key, payee, vendor_tax_id,"
            " employee_no, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (form_id, seq, ln["settlement_id"], ln["item_name"], ln["amount"], ln["cost_target_type"],
             ln["allocation_batch_id"], ln["unit_master_id"], ln["dept_name"], ln["payee_type"],
             ln["payee_key"], ln["payee"], ln["vendor_tax_id"], ln["employee_no"], actor, ts))
    first_line: dict[str, dict[str, Any]] = {}
    for ln in lines:
        first_line.setdefault(ln["payee_key"], ln)
    for key, d in totals["payees"].items():
        base = first_line[key]                     # 受款人身分一律以明細為準，扣款另外填
        conn.execute(
            "INSERT INTO reimbursement_payees (form_id, payee_type, payee_key, payee, vendor_tax_id, employee_no,"
            " gross_amount, tax_withheld, nhi_withheld, advance_offset, net_payable, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (form_id, base["payee_type"], key, base["payee"], base["vendor_tax_id"], base["employee_no"],
             d["gross_amount"], d["tax_withheld"], d["nhi_withheld"], d["advance_offset"], d["net_payable"],
             actor, ts))
    conn.execute("UPDATE reimbursement_forms SET total_amount = ?, tax_withheld = ?, nhi_withheld = ?,"
                 " advance_offset = ?, net_payable = ? WHERE id = ?",
                 (totals["total"], totals["tax"], totals["nhi"], totals["advance"], totals["net"], form_id))
    return totals


def _audit(conn, form_id: int, action: str, before: dict[str, Any] | None, actor: str) -> None:
    after = _one(conn, "SELECT * FROM reimbursement_forms WHERE id = ?", (form_id,))
    store.write_audit_log(conn, "reimbursement_forms", form_id, action, before, after, actor=actor)


def _create(conn, case_id: int, header: dict[str, Any], lines: list[dict[str, Any]],
            payees: list[dict[str, Any]], actor: str, replaces: int | None = None) -> int:
    case_id = _id(case_id, "案件")
    if _one(conn, "SELECT 1 FROM cases WHERE id = ?", (case_id,)) is None:
        raise ReimbursementError(f"找不到案件 {case_id}")
    _check_scope(conn, case_id)
    h = _year_and_header(header)
    norm = _normalize(lines)
    _check_line_refs(conn, case_id, norm)
    compute_totals(norm, payees)                         # 先驗，再寫
    ts = now_tpe()
    year = h["apply_date"][:4] or ts[:4]
    cur = conn.execute(
        "INSERT INTO reimbursement_forms (form_no, case_id, settle_month, apply_date, applicant, apply_dept, note,"
        " payment_method, status, replaces_form_id, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (_form_no(conn, case_id, year), case_id, h["settle_month"], h["apply_date"], h["applicant"],
         h["apply_dept"], h["note"], h["payment_method"], "draft", replaces, actor, ts))
    form_id = cur.lastrowid
    _write_lines_and_payees(conn, form_id, norm, payees, actor)
    _audit(conn, form_id, "create", None, actor)
    return form_id


@_friendly_db_errors
def create_draft(case_id: int, header: dict[str, Any], lines: list[dict[str, Any]],
                 payees: list[dict[str, Any]], actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        form_id = _create(conn, case_id, header, lines, payees, actor)
        return _get_form(conn, form_id)


@_friendly_db_errors
def update_draft(form_id: int, lines: list[dict[str, Any]] | None, payees: list[dict[str, Any]] | None,
                 actor: str, header: dict[str, Any] | None = None) -> dict[str, Any]:
    """改草稿或退回單。退回單仍佔額度：改完立刻重驗額度、重算分攤與快照，不能改成空單。
    lines／payees 傳 None＝不改（只改表頭時不會把明細清掉）。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _get_form(conn, form_id)
        if before["status"] not in EDITABLE_STATUSES:
            raise ReimbursementError(f"申請單{_status(before['status'])}，不能修改")
        if lines is None:
            lines = [dict(ln) for ln in before["lines"]]
        if payees is None:
            payees = [dict(p) for p in before["payees"]]
        before = {k: v for k, v in before.items() if k not in ("lines", "payees")}
        norm = _normalize(lines)
        if before["status"] == "returned" and not norm:
            raise ReimbursementError("退回的申請單不能改成沒有明細；不要了請作廢")
        _check_line_refs(conn, before["case_id"], norm)
        if header is not None:
            merged = {k: before[k] for k in ("settle_month", "apply_date", "applicant", "apply_dept", "note",
                                             "payment_method")}
            merged.update({k: v for k, v in header.items() if v is not None and k in merged})
            h = _year_and_header(merged)
            conn.execute("UPDATE reimbursement_forms SET settle_month = ?, apply_date = ?, applicant = ?,"
                         " apply_dept = ?, note = ?, payment_method = ? WHERE id = ?",
                         (h["settle_month"], h["apply_date"], h["applicant"], h["apply_dept"], h["note"],
                          h["payment_method"], form_id))
        _write_lines_and_payees(conn, form_id, norm, payees, actor)
        if before["status"] == "returned":
            _check_quota(conn, form_id, norm)
            _lock_in(conn, form_id, actor)
            from app import v2_delivery as dl      # 延後匯入（v2_delivery 也匯入本模組）
            dl.sync_package(conn, form_id, actor, form_changed=True)
        _audit(conn, form_id, "update", before, actor)
        return _get_form(conn, form_id)


@_friendly_db_errors
def submit(form_id: int, actor: str) -> dict[str, Any]:
    """送出：在寫入交易內重驗額度、算部分引用的各部門分攤額、定格發票快照。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _get_form(conn, form_id)
        if before["status"] not in EDITABLE_STATUSES:
            raise ReimbursementError(f"申請單{_status(before['status'])}，狀態不能送出")
        lines = before["lines"]
        if not lines:
            raise ReimbursementError("申請單沒有明細，不能送出")
        _check_line_refs(conn, before["case_id"], lines)
        compute_totals(lines, before["payees"])
        _check_quota(conn, form_id, lines)
        _lock_in(conn, form_id, actor)
        conn.execute("UPDATE reimbursement_forms SET status = 'submitted', submitted_by = ?, submitted_at = ?"
                     " WHERE id = ?", (actor, now_tpe(), form_id))
        from app import v2_delivery as dl          # 送出時自動列出交件包；重送（退回後）申請單那一項要重新核對
        dl.sync_package(conn, form_id, actor, form_changed=before["status"] == "returned")
        _audit(conn, form_id, "submit", {k: v for k, v in before.items() if k not in ("lines", "payees")}, actor)
        return _get_form(conn, form_id)


@_friendly_db_errors
def return_form(form_id: int, actor: str, reason: str) -> dict[str, Any]:
    if not str(reason or "").strip():
        raise ReimbursementError("退回要寫原因")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _form_row(conn, form_id)
        if before["status"] != "submitted":
            raise ReimbursementError(f"申請單{_status(before['status'])}，只有已送出的能退回")
        conn.execute("UPDATE reimbursement_forms SET status = 'returned', returned_by = ?, returned_at = ?,"
                     " return_reason = ? WHERE id = ?", (actor, now_tpe(), str(reason).strip(), form_id))
        _audit(conn, form_id, "return", before, actor)
        return _get_form(conn, form_id)


@_friendly_db_errors
def mark_sent(form_id: int, actor: str) -> dict[str, Any]:
    """交會計＝部門結案。必附文件都要收到且核對過（交件包，契約 4.1 規則 9）。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _form_row(conn, form_id)
        if before["status"] != "submitted":
            raise ReimbursementError(f"申請單{_status(before['status'])}，只有已送出的能交會計")
        from app import v2_delivery as dl
        dl.sync_package(conn, form_id, actor)
        pkg = dl.evaluate(conn, before)
        if pkg["missing"]:
            names = "、".join(f"{m['doc_label']}{(' ' + m['note']) if m.get('note') else ''}（{m['reason']}）"
                             for m in pkg["missing"])
            raise ReimbursementError(f"交件包還有 {len(pkg['missing'])} 項必附文件還沒核對：{names}")
        conn.execute("UPDATE reimbursement_forms SET status = 'sent_to_accounting', sent_by = ?, sent_at = ?"
                     " WHERE id = ?", (actor, now_tpe(), form_id))
        after = _one(conn, "SELECT * FROM reimbursement_forms WHERE id = ?", (form_id,))
        after["delivery_snapshot"] = [{k: it[k] for k in ("doc_type", "note", "source_key", "received_by", "received_at",
                                                         "verified_by", "verified_at", "document_id")}
                                      for it in pkg["items"] if it["required"] and not it["obsolete"]]
        store.write_audit_log(conn, "reimbursement_forms", form_id, "send_to_accounting", before, after, actor=actor)
        return _get_form(conn, form_id)


def _void(conn, form_id: int, actor: str, reason: str, is_manager: bool) -> None:
    if not str(reason or "").strip():
        raise ReimbursementError("作廢要寫原因")
    before = _form_row(conn, form_id)
    if before["status"] == "void":
        raise ReimbursementError("申請單已經作廢")
    if before["status"] == "sent_to_accounting" and not is_manager:
        raise ReimbursementError("已交會計的申請單只有組長或部長能作廢或更正", http_status=403)
    conn.execute("UPDATE reimbursement_forms SET status = 'void', voided_by = ?, voided_at = ?, void_reason = ?"
                 " WHERE id = ?", (actor, now_tpe(), str(reason).strip(), form_id))
    _audit(conn, form_id, "void", before, actor)


@_friendly_db_errors
def void(form_id: int, actor: str, reason: str, is_manager: bool = False) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _void(conn, form_id, actor, reason, is_manager)
        return _get_form(conn, form_id)


@_friendly_db_errors
def create_replacement(old_form_id: int, header: dict[str, Any], lines: list[dict[str, Any]],
                       payees: list[dict[str, Any]], actor: str, reason: str,
                       is_manager: bool = False) -> dict[str, Any]:
    """更正單：同一個交易裡把舊單作廢、開新草稿並記取代關係（新單送出前不佔額度）。
    只有已送出、退回、交會計的單能開更正單；草稿直接改就好。"""
    if not str(reason or "").strip():
        raise ReimbursementError("開更正單要寫原因")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = _form_row(conn, old_form_id)
        if old["status"] not in HOLDING_STATUSES:
            raise ReimbursementError(f"申請單{_status(old['status'])}，不能開更正單（草稿請直接修改）")
        _void(conn, old_form_id, actor, f"更正：{str(reason).strip()}", is_manager)
        merged = {k: old[k] for k in ("settle_month", "apply_date", "applicant", "apply_dept", "note",
                                      "payment_method")}
        merged.update({k: v for k, v in (header or {}).items() if v is not None and k in merged})
        new_id = _create(conn, old["case_id"], merged, lines, payees, actor, replaces=old_form_id)
        return _get_form(conn, new_id)


@_friendly_db_errors
def list_forms(case_id: int | None = None, status: str | None = None) -> list[dict[str, Any]]:
    with store.connect() as conn:
        where, args = ["1 = 1"], []
        scope = store._owner_scope.get()
        if scope:
            w, p = store._scope_where("contracts", scope)      # 依案件歸屬限縮（case_id IN 自己的案件）
            where.append(w)
            args += p
        if case_id is not None:
            where.append("case_id = ?")
            args.append(_id(case_id, "案件"))
        if status:
            where.append("status = ?")
            args.append(status)
        return conn.execute(f"SELECT * FROM reimbursement_forms WHERE {' AND '.join(where)} ORDER BY id DESC",
                            tuple(args)).fetchall()
