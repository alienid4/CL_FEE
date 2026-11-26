"""V2 試用版：交件包（契約 AI/V2試用版_MVP契約_2026-11-26.md F 表、4.1 規則 9）。

- 必附項依申請單「當下內容」同步（sync_package），每項有穩定來源鍵 source_key：
  form（申請單）／settlement:ID（每筆請款的發票，名稱用送出時定格的發票號）／batch:ID（引用的分攤批次的分攤表）／
  contract:ID（費用的合約）。申請單改了不再需要的項目標失效（obsolete），又需要時復活並重新核對。
- 送出、修改退回單、交會計前都會同步；申請單內容改過（重送或改退回單）時，「申請單」這一項要重新收件與核對。
- 「收到」「核對過」分開打勾、留誰與何時；沒收到不能勾核對過；已核對的項目要先取消核對（主管或助理）才能取消收到；
  重複勾同一狀態不改人、不改時間、不寫稽核。
- 交會計檢查：申請單已送出、當下應附的每一項都存在且收到並核對過（寫在 v2_reimbursement.mark_sent，交會計時封存交件包快照）。
- 試用版允許同一人送出又核對（V1 主管與助理同一角色），但交件包會標出「自己核對自己送的」項目給主管看。
- 承辦範圍、稽核紀錄照 V1。
"""
from __future__ import annotations

import functools
import sqlite3
from typing import Any

from app import store
from app.v2_reimbursement import ReimbursementError, _form_row, _id, now_tpe

EDITABLE_FORM_STATUSES = ("submitted", "returned")
DOC_LABELS = {"form": "核銷申請單", "allocation": "費用分攤表", "invoice": "發票", "contract": "合約",
              "signoff": "簽呈", "other": "其他"}
STATUS_MSG = {"draft": "申請單要先送出，才能整理交件包", "void": "申請單已作廢，不能整理交件包",
              "sent_to_accounting": "申請單已交會計，交件包不能再改"}


class DeliveryError(ReimbursementError):
    """交件包規則不合法；訊息給助理看。"""


def _friendly(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except DeliveryError:
            raise
        except ReimbursementError as e:
            raise DeliveryError(str(e), http_status=e.http_status) from None
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                raise DeliveryError("系統正在處理別人的操作，請稍候再按一次", http_status=409) from None
            raise
        except sqlite3.IntegrityError as e:
            raise DeliveryError(f"資料不符合規則，沒有存檔（{e}）") from None
    return wrapper


def _one(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    return conn.execute(sql, args).fetchone()


def _editable_form(conn, form_id: int) -> dict[str, Any]:
    f = _form_row(conn, form_id)
    if f["status"] not in EDITABLE_FORM_STATUSES:
        raise DeliveryError(STATUS_MSG.get(f["status"], "這張申請單現在不能整理交件包"))
    return f


def _item(conn, item_id: int) -> dict[str, Any]:
    it = _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (_id(item_id, "交件項目"),))
    if it is None:
        raise DeliveryError(f"找不到交件項目 {item_id}", http_status=404)
    return it


def _audit(conn, item_id: int, action: str, before: dict[str, Any] | None, actor: str) -> None:
    after = _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (item_id,))
    store.write_audit_log(conn, "delivery_items", item_id, action, before, after, actor=actor)


# ── 應附清單 ─────────────────────────────────────────

def expected_items(conn, form_id: int) -> list[dict[str, str]]:
    """這張申請單當下應該附哪些必附文件。"""
    out = [{"source_key": "form", "doc_type": "form", "note": ""}]
    for r in conn.execute(
            "SELECT l.settlement_id AS sid, MAX(TRIM(l.snap_invoice_no)) AS snap, MAX(TRIM(s.invoice_no)) AS cur"
            " FROM reimbursement_lines l LEFT JOIN expense_settlements s ON s.id = l.settlement_id"
            " WHERE l.form_id = ? GROUP BY l.settlement_id ORDER BY l.settlement_id", (form_id,)):
        name = r["snap"] or r["cur"] or f"請款 {r['sid']}"
        out.append({"source_key": f"settlement:{r['sid']}", "doc_type": "invoice", "note": name})
    for r in conn.execute("SELECT DISTINCT b.id, b.batch_no FROM reimbursement_lines l JOIN allocation_batches b"
                          " ON b.id = l.allocation_batch_id WHERE l.form_id = ? ORDER BY b.id", (form_id,)):
        out.append({"source_key": f"batch:{r['id']}", "doc_type": "allocation", "note": r["batch_no"]})
    for r in conn.execute("SELECT DISTINCT c.id, c.contract_code FROM reimbursement_lines l"
                          " JOIN expense_settlements s ON s.id = l.settlement_id"
                          " JOIN expense_masters m ON m.id = s.expense_id JOIN contracts c ON c.id = m.contract_id"
                          " WHERE l.form_id = ? ORDER BY c.id", (form_id,)):
        out.append({"source_key": f"contract:{r['id']}", "doc_type": "contract", "note": r["contract_code"]})
    return out


def _reset_ticks(conn, item: dict[str, Any], actor: str, action: str) -> None:
    if not (item["received"] or item["verified"]):
        return
    conn.execute("UPDATE delivery_items SET received = 0, received_by = NULL, received_at = NULL, verified = 0,"
                 " verified_by = NULL, verified_at = NULL WHERE id = ?", (item["id"],))
    _audit(conn, item["id"], action, item, actor)


def sync_package(conn, form_id: int, actor: str, form_changed: bool = False) -> None:
    """讓必附項跟申請單當下內容一致（在呼叫端的交易裡做）。form_changed＝申請單內容改過，申請單那一項要重新核對。"""
    want = {e["source_key"]: e for e in expected_items(conn, form_id)}
    have = {r["source_key"]: r for r in conn.execute(
        "SELECT * FROM delivery_items WHERE form_id = ? AND required = 1 AND source_key <> ''", (form_id,))}
    ts = now_tpe()
    for key, e in want.items():
        cur = have.get(key)
        if cur is None:
            new = conn.execute("INSERT INTO delivery_items (form_id, doc_type, required, note, source_key, created_by,"
                               " created_at) VALUES (?, ?, 1, ?, ?, ?, ?)",
                               (form_id, e["doc_type"], e["note"], key, actor, ts)).lastrowid
            _audit(conn, new, "create", None, actor)
            continue
        if cur["obsolete"]:                       # 又需要了：復活，舊的勾選不算，要重新核對
            conn.execute("UPDATE delivery_items SET obsolete = 0, note = ? WHERE id = ?", (e["note"], cur["id"]))
            _audit(conn, cur["id"], "revive", cur, actor)
            _reset_ticks(conn, _item(conn, cur["id"]), actor, "reset")
        elif cur["note"] != e["note"]:
            conn.execute("UPDATE delivery_items SET note = ? WHERE id = ?", (e["note"], cur["id"]))
            _audit(conn, cur["id"], "rename", cur, actor)
        if key == "form" and form_changed:
            _reset_ticks(conn, _item(conn, cur["id"]), actor, "reset_form_changed")
    for key, cur in have.items():
        if key not in want and not cur["obsolete"]:
            conn.execute("UPDATE delivery_items SET obsolete = 1 WHERE id = ?", (cur["id"],))
            _audit(conn, cur["id"], "obsolete", cur, actor)


def evaluate(conn, form: dict[str, Any]) -> dict[str, Any]:
    """交件包狀態（唯讀，不寫資料）：ready＝已送出、當下應附每一項都在且收到並核對過。"""
    items = conn.execute("SELECT * FROM delivery_items WHERE form_id = ? ORDER BY id", (form["id"],)).fetchall()
    for it in items:
        it["doc_label"] = DOC_LABELS.get(it["doc_type"], it["doc_type"])
    active = {it["source_key"]: it for it in items if it["required"] and not it["obsolete"] and it["source_key"]}
    want = expected_items(conn, form["id"])
    missing = []
    for e in want:
        it = active.get(e["source_key"])
        if it is None:
            missing.append({**e, "doc_label": DOC_LABELS[e["doc_type"]], "reason": "還沒列入交件包"})
        elif not (it["received"] and it["verified"]):
            missing.append({**it, "reason": "還沒收到" if not it["received"] else "還沒核對"})
    self_checked = [it for it in items if it["verified"] and it["verified_by"] and
                    it["verified_by"] == form.get("submitted_by")]
    return {"form_id": form["id"], "form_status": form["status"], "items": items, "missing": missing,
            "self_checked": self_checked, "ready": form["status"] == "submitted" and not missing}


# ── 對外操作 ─────────────────────────────────────────

@_friendly
def build_package(form_id: int, actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        f = _editable_form(conn, form_id)
        sync_package(conn, form_id, actor)
        return evaluate(conn, f)


@_friendly
def package(form_id: int) -> dict[str, Any]:
    with store.connect() as conn:
        return evaluate(conn, _form_row(conn, form_id))


def _check_document(conn, form: dict[str, Any], document_id: int) -> None:
    d = _one(conn, "SELECT d.status, d.case_id, c.case_id AS contract_case FROM documents d"
                   " LEFT JOIN contracts c ON c.id = d.contract_id WHERE d.id = ?", (_id(document_id, "文件"),))
    owner_case = (d or {}).get("case_id") if (d or {}).get("case_id") is not None else (d or {}).get("contract_case")
    if d is None or d["status"] != "active" or owner_case != form["case_id"]:
        raise DeliveryError("找不到這份文件，或它不屬於這個案件、或已停用")


@_friendly
def add_item(form_id: int, doc_type: str, note: str, actor: str, document_id: int | None = None) -> dict[str, Any]:
    """加一項選填文件（不擋交會計）。"""
    try:
        store.validate_status_fields("delivery_items", {"doc_type": doc_type})
    except ValueError as e:
        raise DeliveryError(f"選項不在允許範圍：{e}") from None
    if not str(note or "").strip():
        raise DeliveryError("加文件要寫說明（例如文件名稱）")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        f = _editable_form(conn, form_id)
        if document_id is not None:
            _check_document(conn, f, document_id)
        new = conn.execute("INSERT INTO delivery_items (form_id, doc_type, required, document_id, note, created_by,"
                           " created_at) VALUES (?, ?, 0, ?, ?, ?, ?)",
                           (form_id, doc_type, document_id, str(note).strip(), actor, now_tpe())).lastrowid
        _audit(conn, new, "create", None, actor)
        return _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (new,))


@_friendly
def remove_item(item_id: int, actor: str) -> dict[str, Any]:
    """刪掉選填項（必附項不能刪，申請單改了會自動標失效）。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _item(conn, item_id)
        f = _editable_form(conn, before["form_id"])
        if before["required"]:
            raise DeliveryError("必附文件不能刪；申請單改了不需要時系統會自動標成不需要")
        conn.execute("DELETE FROM delivery_items WHERE id = ?", (before["id"],))
        store.write_audit_log(conn, "delivery_items", before["id"], "delete", before, None, actor=actor)
        return evaluate(conn, f)


@_friendly
def attach_document(item_id: int, document_id: int | None, actor: str) -> dict[str, Any]:
    """替交件項目掛（或拿掉）系統裡的文件檔。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _item(conn, item_id)
        f = _editable_form(conn, before["form_id"])
        if document_id is not None:
            _check_document(conn, f, document_id)
        if before["document_id"] == document_id:
            return before
        conn.execute("UPDATE delivery_items SET document_id = ? WHERE id = ?", (document_id, before["id"]))
        _audit(conn, before["id"], "attach", before, actor)
        return _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (before["id"],))


@_friendly
def set_received(item_id: int, value: bool, actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _item(conn, item_id)
        _editable_form(conn, before["form_id"])
        if before["obsolete"]:
            raise DeliveryError("這一項已經不需要了（申請單改過），不用打勾")
        if bool(before["received"]) == bool(value):
            return before                          # 狀態沒變：不改人、不改時間、不寫稽核
        if not value and before["verified"]:
            raise DeliveryError("這一項已經核對過，要先請主管或助理取消核對，才能取消收到")
        if value:
            conn.execute("UPDATE delivery_items SET received = 1, received_by = ?, received_at = ? WHERE id = ?",
                         (actor, now_tpe(), before["id"]))
        else:
            conn.execute("UPDATE delivery_items SET received = 0, received_by = NULL, received_at = NULL WHERE id = ?",
                         (before["id"],))
        _audit(conn, before["id"], "received" if value else "unreceived", before, actor)
        return _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (before["id"],))


@_friendly
def set_verified(item_id: int, value: bool, actor: str, *, is_reviewer: bool = False) -> dict[str, Any]:
    if not is_reviewer:
        raise DeliveryError("只有主管或助理能核對交件文件", http_status=403)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _item(conn, item_id)
        _editable_form(conn, before["form_id"])
        if before["obsolete"]:
            raise DeliveryError("這一項已經不需要了（申請單改過），不用核對")
        if bool(before["verified"]) == bool(value):
            return before
        if value:
            if not before["received"]:
                raise DeliveryError(f"{DOC_LABELS.get(before['doc_type'], before['doc_type'])}還沒收到，不能勾核對過")
            conn.execute("UPDATE delivery_items SET verified = 1, verified_by = ?, verified_at = ? WHERE id = ?",
                         (actor, now_tpe(), before["id"]))
        else:
            conn.execute("UPDATE delivery_items SET verified = 0, verified_by = NULL, verified_at = NULL WHERE id = ?",
                         (before["id"],))
        _audit(conn, before["id"], "verified" if value else "unverified", before, actor)
        return _one(conn, "SELECT * FROM delivery_items WHERE id = ?", (before["id"],))
