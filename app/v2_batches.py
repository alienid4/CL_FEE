"""V2 試用版：分攤批次（契約 AI/V2試用版_MVP契約_2026-11-26.md 4.1 規則 2、3、5、6，A、B、C 表）。

- 草稿可改；鎖定後不能改，只能開候選版本（同一舊版同時只能有一個有效候選）。
- 鎖定時在 BEGIN IMMEDIATE 交易內重驗：每筆請款「已鎖定批次覆蓋額＋直接掛部門的有效核銷額＋這次覆蓋額 ≤ 請款金額」
  （被取代的舊版不算），涵蓋總額＝分攤原額、明細跟重算結果完全一致，並留整份快照（snapshot_json）。
- 候選版本鎖定時取代舊版（舊版轉 superseded）：舊版還被送出／退回／交會計的申請單引用就擋下——要先作廢那張申請單，
  或退回後把明細改成不引用舊版；只被草稿引用可以取代，草稿送出時會因舊版不是鎖定狀態而被擋，要改引用新版。
- 作廢：還被佔額度的申請單引用、或還有草稿候選版本指向它，就不能作廢。
- category 基準：讀 V1 category_shares 該類別比例 > 0 的單位（經 unit_aliases 對到啟用中的單位主檔，代號有歧義就擋），
  同一主檔的多個別名比例加總，轉成 ratio 再算。
- 承辦（handler）不能操作分攤批次（API 層擋）；承辦範圍、稽核紀錄（含明細前後）照 V1。
"""
from __future__ import annotations

import functools
import json
import re
import sqlite3
from decimal import Decimal
from typing import Any

from app import store
from app.v2_allocation import AllocationError, allocate, combine_items
from app.v2_reimbursement import DATE_RE, HOLDING_STATUSES, ReimbursementError, _id, now_tpe

STATUS_LABELS = {"draft": "草稿", "locked": "已鎖定", "superseded": "已被取代", "void": "已作廢"}


class BatchError(ReimbursementError):
    """分攤批次規則不合法；訊息給助理看。"""


def _friendly(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except BatchError:
            raise
        except AllocationError as e:
            raise BatchError(str(e)) from None
        except ReimbursementError as e:
            raise BatchError(str(e), http_status=e.http_status) from None
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                raise BatchError("系統正在處理別人的操作，請稍候再按一次", http_status=409) from None
            raise
        except sqlite3.IntegrityError as e:
            raise BatchError(f"資料不符合規則，沒有存檔（{e}）") from None
        except OverflowError:
            raise BatchError("編號或金額超出範圍") from None
    return wrapper


def _st(s: str) -> str:
    return STATUS_LABELS.get(s, s)


def _one(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    return conn.execute(sql, args).fetchone()


def _check_scope(conn, case_id: int) -> None:
    scope = store._owner_scope.get()
    if scope and not store._row_in_scope(conn, "cases", case_id, scope):
        raise BatchError("你看不到這個案件，不能操作", http_status=403)


def _row(conn, batch_id: int) -> dict[str, Any]:
    b = _one(conn, "SELECT * FROM allocation_batches WHERE id = ?", (_id(batch_id, "分攤批次"),))
    if b is None:
        raise BatchError(f"找不到分攤批次 {batch_id}", http_status=404)
    _check_scope(conn, b["case_id"])
    return b


def _get(conn, batch_id: int) -> dict[str, Any]:
    b = _row(conn, batch_id)
    b["items"] = conn.execute("SELECT * FROM allocation_batch_items WHERE batch_id = ? ORDER BY id", (batch_id,)).fetchall()
    b["lines"] = conn.execute("SELECT * FROM allocation_lines WHERE batch_id = ? ORDER BY seq", (batch_id,)).fetchall()
    return b


def _audit(conn, batch_id: int, action: str, before: dict[str, Any] | None, actor: str) -> None:
    """前後都含涵蓋請款與分攤明細，比例或單位改了也看得出來。"""
    after = _get(conn, batch_id)
    store.write_audit_log(conn, "allocation_batches", batch_id, action, before, after, actor=actor)


# ── 單位與基準 ───────────────────────────────────────

def _unit_by_alias(conn, code: str, name: str) -> dict[str, Any] | None:
    code, name = (code or "").strip(), (name or "").strip()
    if code and name:
        r = _one(conn, "SELECT m.* FROM unit_aliases a JOIN unit_master m ON m.id = a.master_id"
                       " WHERE a.alias_code = ? AND a.alias_name = ?", (code, name))
        if r:
            return r
    if code:
        rows = conn.execute("SELECT DISTINCT m.* FROM unit_aliases a JOIN unit_master m ON m.id = a.master_id"
                            " WHERE a.alias_code = ?", (code,)).fetchall()
        if len(rows) > 1:
            raise BatchError(f"單位代號 {code} 對到好幾個單位主檔，請先在單位主檔把「{name}」對照清楚")
        if rows:
            return rows[0]
        r = _one(conn, "SELECT * FROM unit_master WHERE canonical_code = ?", (code,))
        if r:
            return r
    if name:
        rows = conn.execute("SELECT * FROM unit_master WHERE canonical_name = ?", (name,)).fetchall()
        if len(rows) == 1:
            return rows[0]
    return None


def _resolve_units(conn, basis_type: str, units: list[dict[str, Any]] | None,
                   basis_category: str) -> tuple[str, list[dict[str, Any]]]:
    """回傳 (實際計算用的 basis_type, 單位清單)。category 轉成 ratio。"""
    if basis_type == "category":
        if units:
            raise BatchError("按類別分攤會讀類別比例表，不能同時給單位清單；要自訂比例請改用按比例")
        if not basis_category:
            raise BatchError("按類別分攤要選類別")
        rows = conn.execute("SELECT unit_code, unit_name, share_pct FROM category_shares WHERE category = ?"
                            " AND share_pct > 0 ORDER BY id", (basis_category,)).fetchall()
        if not rows:
            raise BatchError(f"類別比例表找不到「{basis_category}」（或比例都是 0）")
        merged: dict[int, dict[str, Any]] = {}
        for r in rows:
            m = _unit_by_alias(conn, r["unit_code"], r["unit_name"])
            if m is None:
                raise BatchError(f"類別比例表的單位 {r['unit_code']} {r['unit_name']} 對不到單位主檔，請先在單位主檔建立")
            if m.get("status", "active") != "active":
                raise BatchError(f"類別比例表的單位 {m['canonical_name']} 已停用")
            pct = Decimal(repr(r["share_pct"])) if isinstance(r["share_pct"], float) else Decimal(str(r["share_pct"]))
            if m["id"] in merged:
                merged[m["id"]]["basis_value"] += pct       # 同一單位的新舊名稱，比例加總
            else:
                merged[m["id"]] = {"unit_master_id": m["id"], "unit_code": m["canonical_code"],
                                   "unit_name": m["canonical_name"], "basis_value": pct}
        return "ratio", list(merged.values())
    if not units:
        raise BatchError("沒有分攤單位")
    out = []
    for n, u in enumerate(units, start=1):
        uid = _id(u.get("unit_master_id"), f"第 {n} 個單位")
        m = _one(conn, "SELECT * FROM unit_master WHERE id = ?", (uid,))
        if m is None:
            raise BatchError(f"第 {n} 個單位不在單位主檔裡")
        if m.get("status", "active") != "active":
            raise BatchError(f"第 {n} 個單位 {m['canonical_name']} 已停用")
        out.append({"unit_master_id": uid, "unit_code": m["canonical_code"], "unit_name": m["canonical_name"],
                    "basis_value": u.get("basis_value")})
    return basis_type, out


def _check_items(conn, case_id: int, expense_id: int, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    full = []
    for n, it in enumerate(items or [], start=1):
        sid = _id(it.get("settlement_id"), f"第 {n} 筆請款")
        s = _one(conn, "SELECT s.*, m.case_id AS case_id FROM expense_settlements s"
                       " LEFT JOIN expense_masters m ON m.id = s.expense_id WHERE s.id = ?", (sid,))
        if s is None or s["case_id"] != case_id:      # 不分「不存在」或「別案」，也不帶別案發票號
            raise BatchError(f"請款 {sid} 不屬於這個案件，或你看不到它")
        if s["expense_id"] != expense_id:
            raise BatchError(f"請款 {s['invoice_no'] or sid} 不屬於這筆費用")
        claim = Decimal(str(s["claim_amount"] or 0))
        if claim != claim.to_integral_value() or claim <= 0:
            raise BatchError(f"請款 {s['invoice_no'] or sid} 的金額不是正的整數元")
        full.append({"settlement_id": sid, "schedule_id": s["schedule_id"], "claim_amount": int(claim),
                     "covered_amount": it.get("covered_amount")})
    combined = combine_items(full)
    by_id = {x["settlement_id"]: x for x in full}
    for x in combined["items"]:
        src = _one(conn, "SELECT invoice_no FROM expense_settlements WHERE id = ?", (x["settlement_id"],))
        x["invoice_no"] = src["invoice_no"] or ""
        x["claim_amount"] = by_id[x["settlement_id"]]["claim_amount"]
    return combined["items"]


def _check_options(basis_type: str, rounding_rule: str, basis_category: str, designated_unit_id: Any,
                   basis_date: str) -> None:
    try:
        store.validate_status_fields("allocation_batches", {"rounding_rule": rounding_rule, "basis_type": basis_type})
    except ValueError as e:
        raise BatchError(f"選項不在允許範圍：{e}") from None
    if basis_type != "category" and basis_category:
        raise BatchError("不是按類別分攤，不要填類別")
    if rounding_rule != "designated_unit" and designated_unit_id is not None:
        raise BatchError("尾差不是指定單位承擔，不要填指定承擔單位")
    if basis_date and not DATE_RE.match(basis_date):
        raise BatchError(f"基準日要用 YYYY-MM-DD，收到 {basis_date}")


def _compute(conn, case_id, expense_id, items, basis_type, units, basis_category, rounding_rule,
             designated_unit_id):
    calc_basis, unit_list = _resolve_units(conn, basis_type, units, basis_category)
    norm_items = _check_items(conn, case_id, expense_id, items)
    total = sum(x["covered_amount"] for x in norm_items)
    result = allocate(total, unit_list, calc_basis, rounding_rule=rounding_rule,
                      designated_unit_id=designated_unit_id)
    return norm_items, result


def _batch_no(conn, case_id: int, year: str) -> str:
    case = _one(conn, "SELECT case_code FROM cases WHERE id = ?", (case_id,))
    groups = re.findall(r"\d+", (case or {}).get("case_code") or "")
    tail = (groups[-1] if groups and not (len(groups) == 1 and groups[0] == year) else str(case_id)).zfill(4)
    prefix = f"ALC-{year}-{tail}-"
    last = 0
    for r in conn.execute("SELECT batch_no FROM allocation_batches WHERE substr(batch_no, 1, ?) = ?",
                          (len(prefix), prefix)):
        sfx = r["batch_no"][len(prefix):]
        if sfx.isdigit():
            last = max(last, int(sfx))
    return f"{prefix}{last + 1:02d}"


def _write_children(conn, batch_id: int, items: list[dict[str, Any]], result: dict[str, Any], actor: str) -> None:
    conn.execute("DELETE FROM allocation_batch_items WHERE batch_id = ?", (batch_id,))
    conn.execute("DELETE FROM allocation_lines WHERE batch_id = ?", (batch_id,))
    ts = now_tpe()
    for it in items:
        conn.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, schedule_id, covered_amount,"
                     " created_by, created_at) VALUES (?,?,?,?,?,?)",
                     (batch_id, it["settlement_id"], it["schedule_id"], it["covered_amount"], actor, ts))
    for ln in result["lines"]:
        conn.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id, unit_code, unit_name, basis_value,"
                     " share_pct, raw_amount, computed_amount, rounding_adjust, final_amount, created_by, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (batch_id, ln["seq"], ln["unit_master_id"], ln["unit_code"], ln["unit_name"],
                      str(ln["basis_value"]), str(ln["share_pct"]), str(ln["raw_amount"]), ln["computed_amount"],
                      ln["rounding_adjust"], ln["final_amount"], actor, ts))
    conn.execute("UPDATE allocation_batches SET original_amount = ? WHERE id = ?", (result["total"], batch_id))


# ── 寫入 ─────────────────────────────────────────────

def _create(conn, case_id, expense_id, items, basis_type, units, basis_category, basis_version, basis_date,
            period_label, rounding_rule, designated_unit_id, note, actor, replaces_batch_id=None) -> int:
    case_id = _id(case_id, "案件")
    expense_id = _id(expense_id, "費用")
    if _one(conn, "SELECT 1 FROM cases WHERE id = ?", (case_id,)) is None:
        raise BatchError(f"找不到案件 {case_id}")
    _check_scope(conn, case_id)
    exp = _one(conn, "SELECT case_id FROM expense_masters WHERE id = ?", (expense_id,))
    if exp is None or exp["case_id"] != case_id:
        raise BatchError("這筆費用不屬於這個案件")
    basis_category = basis_category or ""
    _check_options(basis_type, rounding_rule, basis_category, designated_unit_id, basis_date or "")
    norm_items, result = _compute(conn, case_id, expense_id, items, basis_type, units, basis_category,
                                  rounding_rule, designated_unit_id)
    ts = now_tpe()
    cur = conn.execute(
        "INSERT INTO allocation_batches (batch_no, case_id, expense_id, basis_type, basis_category, basis_version,"
        " basis_date, period_label, original_amount, rounding_rule, designated_unit_id, status, replaces_batch_id,"
        " note, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_batch_no(conn, case_id, ts[:4]), case_id, expense_id, basis_type, basis_category,
         basis_version or "", basis_date or "", period_label or "", result["total"], rounding_rule,
         designated_unit_id, "draft", replaces_batch_id, note or "", actor, ts))
    bid = cur.lastrowid
    _write_children(conn, bid, norm_items, result, actor)
    _audit(conn, bid, "create", None, actor)
    return bid


@_friendly
def create_draft(case_id: int, expense_id: int, items: list[dict[str, Any]], basis_type: str,
                 units: list[dict[str, Any]] | None = None, *, basis_category: str = "", basis_version: str = "",
                 basis_date: str = "", period_label: str = "", rounding_rule: str = "top3_round_robin",
                 designated_unit_id: Any = None, note: str = "", actor: str) -> dict[str, Any]:
    """建新草稿。要取代既有批次請用 create_candidate（取代關係只在那裡建立）。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bid = _create(conn, case_id, expense_id, items, basis_type, units, basis_category, basis_version,
                      basis_date, period_label, rounding_rule, designated_unit_id, note, actor)
        return _get(conn, bid)


_KEEP = object()


@_friendly
def update_draft(batch_id: int, items: list[dict[str, Any]], basis_type: str,
                 units: list[dict[str, Any]] | None = None, *, basis_category: str = "",
                 rounding_rule: str | None = None, designated_unit_id: Any = _KEEP,
                 basis_version: str | None = None, basis_date: str | None = None,
                 period_label: str | None = None, note: str | None = None, actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _get(conn, batch_id)
        if before["status"] != "draft":
            raise BatchError(f"分攤批次{_st(before['status'])}，不能修改；要改請開候選版本")
        rule = rounding_rule or before["rounding_rule"]
        if designated_unit_id is _KEEP:
            designated_unit_id = before["designated_unit_id"] if rule == "designated_unit" else None
        bv = before["basis_version"] if basis_version is None else basis_version
        bd = before["basis_date"] if basis_date is None else basis_date
        pl = before["period_label"] if period_label is None else period_label
        nt = before["note"] if note is None else note
        _check_options(basis_type, rule, basis_category or "", designated_unit_id, bd)
        norm_items, result = _compute(conn, before["case_id"], before["expense_id"], items, basis_type, units,
                                      basis_category or "", rule, designated_unit_id)
        conn.execute("UPDATE allocation_batches SET basis_type = ?, basis_category = ?, rounding_rule = ?,"
                     " designated_unit_id = ?, basis_version = ?, basis_date = ?, period_label = ?, note = ?"
                     " WHERE id = ?",
                     (basis_type, basis_category or "", rule, designated_unit_id, bv, bd, pl, nt, batch_id))
        _write_children(conn, batch_id, norm_items, result, actor)
        _audit(conn, batch_id, "update", before, actor)
        return _get(conn, batch_id)


def _holding_forms(conn, batch_id: int) -> list[dict[str, Any]]:
    marks = ",".join("?" * len(HOLDING_STATUSES))
    return conn.execute(
        f"SELECT DISTINCT f.id, f.form_no, f.status FROM reimbursement_forms f JOIN reimbursement_lines l"
        f" ON l.form_id = f.id WHERE l.allocation_batch_id = ? AND f.status IN ({marks}) ORDER BY f.id",
        (batch_id, *HOLDING_STATUSES)).fetchall()


def _blocking_message(blocking: list[dict[str, Any]], what: str) -> str:
    names = "、".join(f["form_no"] for f in blocking)
    return (f"還被申請單 {names} 引用中，{what}前請先作廢這些申請單，"
            f"或退回後把明細改成不引用這個批次")


@_friendly
def impact(batch_id: int) -> dict[str, Any]:
    """這個批次被哪些申請單引用；blocking＝佔額度中、會擋取代或作廢的那些。"""
    with store.connect() as conn:
        _row(conn, batch_id)
        forms = conn.execute(
            "SELECT f.id, f.form_no, f.status, SUM(l.amount) AS amount FROM reimbursement_forms f"
            " JOIN reimbursement_lines l ON l.form_id = f.id WHERE l.allocation_batch_id = ? AND f.status <> 'void'"
            " GROUP BY f.id ORDER BY f.id", (batch_id,)).fetchall()
        return {"forms": forms, "blocking": [f for f in forms if f["status"] in HOLDING_STATUSES]}


_COMPARE = ("unit_master_id", "basis_value", "share_pct", "raw_amount", "computed_amount", "rounding_adjust",
            "final_amount")


@_friendly
def lock(batch_id: int, actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _get(conn, batch_id)
        if before["status"] != "draft":
            raise BatchError(f"分攤批次{_st(before['status'])}，只有草稿能鎖定")
        if not before["items"]:
            raise BatchError("分攤批次沒有涵蓋任何請款，不能鎖定")
        old_id = before["replaces_batch_id"]
        old = None
        if old_id is not None:
            old = _row(conn, old_id)
            if old["case_id"] != before["case_id"] or old["expense_id"] != before["expense_id"]:
                raise BatchError("要取代的舊版不是同一個案件、同一筆費用，不能取代")
            if old["status"] != "locked":
                raise BatchError(f"要取代的舊版{_st(old['status'])}，不能取代")
            blocking = _holding_forms(conn, old_id)
            if blocking:
                raise BatchError("舊版" + _blocking_message(blocking, "取代"))
        # 重算一次，存著的分攤明細必須跟現在算的完全一致（防止有人直接改資料庫）
        units = [{"unit_master_id": ln["unit_master_id"], "basis_value": ln["basis_value"]} for ln in before["lines"]]
        calc_basis = "ratio" if before["basis_type"] == "category" else before["basis_type"]
        norm_items = _check_items(conn, before["case_id"], before["expense_id"],
                                  [{"settlement_id": i["settlement_id"], "covered_amount": i["covered_amount"]}
                                   for i in before["items"]])
        total = sum(x["covered_amount"] for x in norm_items)
        if total != before["original_amount"]:
            raise BatchError(f"涵蓋總額 {total:,} 跟分攤原額 {before['original_amount']:,} 不一致")
        _, unit_list = _resolve_units(conn, calc_basis, units, "")
        result = allocate(total, unit_list, calc_basis, rounding_rule=before["rounding_rule"],
                          designated_unit_id=before["designated_unit_id"])
        stored = [[str(ln[k]) for k in _COMPARE] for ln in before["lines"]]
        fresh = [[str(ln[k]) for k in _COMPARE] for ln in result["lines"]]
        if stored != fresh:
            raise BatchError("分攤明細跟重新計算的結果不一致，請重新編輯後再鎖定")
        exclude = [batch_id] + ([old_id] if old_id is not None else [])
        marks = ",".join("?" * len(exclude))
        hmarks = ",".join("?" * len(HOLDING_STATUSES))
        for it in norm_items:
            other = int(_one(conn, f"SELECT COALESCE(SUM(i.covered_amount), 0) AS s FROM allocation_batch_items i"
                                   f" JOIN allocation_batches b ON b.id = i.batch_id WHERE i.settlement_id = ?"
                                   f" AND b.status = 'locked' AND b.id NOT IN ({marks})",
                             (it["settlement_id"], *exclude))["s"])
            dept_used = int(_one(conn, f"SELECT COALESCE(SUM(l.amount), 0) AS s FROM reimbursement_lines l"
                                       f" JOIN reimbursement_forms f ON f.id = l.form_id WHERE l.settlement_id = ?"
                                       f" AND l.allocation_batch_id IS NULL AND f.status IN ({hmarks})",
                                 (it["settlement_id"], *HOLDING_STATUSES))["s"])
            if other + dept_used + it["covered_amount"] > it["claim_amount"]:
                inv = it["invoice_no"] or it["settlement_id"]
                raise BatchError(
                    f"請款 {inv} 已經被其他分攤批次覆蓋 {other:,} 元、直接掛部門核銷 {dept_used:,} 元，"
                    f"這個批次再覆蓋 {it['covered_amount']:,} 元會超過請款 {it['claim_amount']:,} 元")
        # 單位字面以鎖定當下為準，明細跟快照一致
        for ln in result["lines"]:
            conn.execute("UPDATE allocation_lines SET unit_code = ?, unit_name = ? WHERE batch_id = ? AND unit_master_id = ?",
                         (ln["unit_code"], ln["unit_name"], batch_id, ln["unit_master_id"]))
        ts = now_tpe()
        snapshot = {"batch_no": before["batch_no"], "case_id": before["case_id"], "expense_id": before["expense_id"],
                    "replaces_batch_id": old_id, "original_amount": total, "basis_type": before["basis_type"],
                    "basis_category": before["basis_category"], "basis_version": before["basis_version"],
                    "basis_date": before["basis_date"], "period_label": before["period_label"],
                    "note": before["note"], "rounding_rule": before["rounding_rule"],
                    "designated_unit_id": before["designated_unit_id"], "basis_sum": str(result["basis_sum"]),
                    "ratio_gap": str(result["ratio_gap"]), "diff": result["diff"],
                    "items": [{"settlement_id": i["settlement_id"], "schedule_id": i["schedule_id"],
                               "invoice_no": i["invoice_no"], "claim_amount": i["claim_amount"],
                               "covered_amount": i["covered_amount"]} for i in norm_items],
                    "lines": [{k: (str(v) if k in ("basis_value", "share_pct", "raw_amount") else v)
                               for k, v in ln.items()} for ln in result["lines"]],
                    "locked_by": actor, "locked_at": ts}
        if old is not None:
            old_full = _get(conn, old_id)
            conn.execute("UPDATE allocation_batches SET status = 'superseded' WHERE id = ?", (old_id,))
            _audit(conn, old_id, "supersede", old_full, actor)
        conn.execute("UPDATE allocation_batches SET status = 'locked', locked_by = ?, locked_at = ?, snapshot_json = ?"
                     " WHERE id = ?", (actor, ts, json.dumps(snapshot, ensure_ascii=False), batch_id))
        _audit(conn, batch_id, "lock", before, actor)
        return _get(conn, batch_id)


@_friendly
def create_candidate(old_batch_id: int, actor: str, *, basis_type: str | None = None,
                     units: list[dict[str, Any]] | None = None, basis_category: str | None = None,
                     items: list[dict[str, Any]] | None = None, rounding_rule: str | None = None,
                     designated_unit_id: Any = _KEEP, basis_version: str | None = None,
                     basis_date: str | None = None, period_label: str | None = None,
                     note: str = "") -> dict[str, Any]:
    """開候選版本：複製舊版內容成新草稿（可帶要改的部分），記取代關係；舊版要先是鎖定狀態。

    什麼都不改基準時，沿用舊版鎖定當下的各單位基準值（類別批次也是，不重讀可能已變動的類別表）；
    要重讀類別表就明講 basis_type='category'；舊版是類別、這次要自訂比例要明講 basis_type='ratio'。
    """
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = _get(conn, old_batch_id)
        if old["status"] != "locked":
            raise BatchError(f"分攤批次{_st(old['status'])}，只有已鎖定的能開候選版本")
        if _one(conn, "SELECT 1 FROM allocation_batches WHERE replaces_batch_id = ? AND status IN ('draft', 'locked')",
                (old_batch_id,)):
            raise BatchError("這個批次已經有一個候選版本，請先處理那一個（鎖定或作廢）")
        if basis_type is None and basis_category is None and units is None:
            btype, cat = ("ratio" if old["basis_type"] == "category" else old["basis_type"]), ""
            units = [{"unit_master_id": ln["unit_master_id"], "basis_value": ln["basis_value"]} for ln in old["lines"]]
        else:
            btype = basis_type or old["basis_type"]
            if btype == "category" and basis_type is None and units is not None:
                raise BatchError("舊版是按類別分攤；要改成自訂比例請指定分攤基準為按比例")
            cat = (basis_category or old["basis_category"]) if btype == "category" else ""
            if btype != "category" and units is None:
                units = [{"unit_master_id": ln["unit_master_id"], "basis_value": ln["basis_value"]}
                         for ln in old["lines"]]
        rule = rounding_rule or old["rounding_rule"]
        if designated_unit_id is _KEEP:
            designated_unit_id = old["designated_unit_id"] if rule == "designated_unit" else None
        bid = _create(conn, old["case_id"], old["expense_id"],
                      items if items is not None else [{"settlement_id": i["settlement_id"],
                                                        "covered_amount": i["covered_amount"]} for i in old["items"]],
                      btype, units if btype != "category" else None, cat,
                      old["basis_version"] if basis_version is None else basis_version,
                      old["basis_date"] if basis_date is None else basis_date,
                      old["period_label"] if period_label is None else period_label,
                      rule, designated_unit_id, note, actor, replaces_batch_id=old_batch_id)
        return _get(conn, bid)


@_friendly
def void(batch_id: int, actor: str, reason: str) -> dict[str, Any]:
    if not str(reason or "").strip():
        raise BatchError("作廢要寫原因")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _get(conn, batch_id)
        if before["status"] in ("void", "superseded"):
            raise BatchError(f"分攤批次{_st(before['status'])}，不能再作廢")
        blocking = _holding_forms(conn, batch_id)
        if blocking:
            raise BatchError(_blocking_message(blocking, "作廢"))
        cand = _one(conn, "SELECT batch_no FROM allocation_batches WHERE replaces_batch_id = ? AND status = 'draft'",
                    (batch_id,))
        if cand:
            raise BatchError(f"還有草稿候選版本 {cand['batch_no']} 指向這個批次，請先作廢候選版本")
        conn.execute("UPDATE allocation_batches SET status = 'void', voided_by = ?, voided_at = ?, void_reason = ?"
                     " WHERE id = ?", (actor, now_tpe(), str(reason).strip(), batch_id))
        _audit(conn, batch_id, "void", before, actor)
        return _get(conn, batch_id)


@_friendly
def get_batch(batch_id: int) -> dict[str, Any]:
    with store.connect() as conn:
        return _get(conn, batch_id)


@_friendly
def list_batches(case_id: int | None = None, status: str | None = None) -> list[dict[str, Any]]:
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
        return conn.execute(f"SELECT * FROM allocation_batches WHERE {' AND '.join(where)} ORDER BY id DESC",
                            tuple(args)).fetchall()
