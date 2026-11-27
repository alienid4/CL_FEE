"""V2 試用版 API：分攤批次與核銷申請單（/api/v2/*）。

登入、唯讀角色（CIO）擋寫入、承辦可視範圍，都沿用 V1 的 _auth_gate 與 bind_actor（每個請求已綁好）。
本模組負責：轉呼叫服務層、把業務錯誤轉成 HTTP 狀態碼、角色檢查。

角色（2026-11-26 開發者暫定，可推翻；V1 本來就把主管與助理放在同一個角色 manager_assistant）：
- 承辦（handler）：建申請單、改自己的草稿與退回單、送出；不能交會計、退回、管分攤批次。
- 主管／助理／組長／部長（V1 REVIEWER_ROLES）：上面全部，加上交會計、退回、分攤批次。
- 已交會計的單作廢或更正：只限組長、部長（VOID_SENT_ROLES）。
- 系統管理員（admin）：不碰業務資料的審核動作。
"""
from __future__ import annotations

from typing import Annotated, Any

from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt

from app import store
from app import v2_batches as bt
from app import v2_delivery as dl
from app import v2_export as ex
from app import v2_import as im
from app import v2_seed as sd
from app import v2_views as vw
from app import v2_reimbursement as rm

REVIEWER_ROLES = ("manager_assistant", "group_leader", "department_head")   # 比照 V1，不含 admin
# 已交會計的單要作廢或更正：只限組長、部長（內控分權：助理交會計，不自己撤回；契約 4.2，2026-11-26 從嚴）
VOID_SENT_ROLES = ("group_leader", "department_head")
MAX_ID = 2 ** 63 - 1


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _actor() -> str:
    return store._current_actor.get()


def _role() -> str:
    from app.main import get_account   # 延後匯入，避免循環
    return (get_account(_actor()) or {}).get("role_code", "")


def _http(exc: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(exc, "http_status", 422), detail=str(exc))


def _need_reviewer(what: str) -> None:
    if _role() not in REVIEWER_ROLES:
        raise HTTPException(status_code=403, detail=f"只有主管或助理能{what}")


def _no_admin() -> None:
    if _role() == "admin":
        raise HTTPException(status_code=403, detail="系統管理員不處理業務資料")


def _check_path_id(*ids: int) -> None:
    for i in ids:
        if i <= 0 or i > MAX_ID:
            raise HTTPException(status_code=404, detail="找不到這筆資料")


def _call(fn, *a, **kw):
    try:
        return _ok(fn(*a, **kw))
    except rm.ReimbursementError as exc:          # BatchError 是它的子類別
        raise _http(exc) from None


Id = StrictInt
Money = StrictInt


class Unit(BaseModel):
    unit_master_id: Id = Field(ge=1, le=MAX_ID)
    basis_value: str | StrictInt


class Item(BaseModel):
    settlement_id: Id = Field(ge=1, le=MAX_ID)
    covered_amount: Money = Field(ge=1, le=10 ** 15)


class BatchIn(BaseModel):
    case_id: Id = Field(ge=1, le=MAX_ID)
    expense_id: Id = Field(ge=1, le=MAX_ID)
    items: list[Item]
    basis_type: str = "ratio"
    units: list[Unit] | None = None
    basis_category: str = ""
    basis_version: str = ""
    basis_date: str = ""
    period_label: str = ""
    rounding_rule: str = "top3_round_robin"
    designated_unit_id: Id | None = Field(default=None, ge=1, le=MAX_ID)
    note: str = ""


class BatchUpdateIn(BaseModel):
    items: list[Item]
    basis_type: str = "ratio"
    units: list[Unit] | None = None
    basis_category: str = ""
    rounding_rule: str | None = None
    designated_unit_id: Id | None = Field(default=None, ge=1, le=MAX_ID)
    basis_version: str | None = None
    basis_date: str | None = None
    period_label: str | None = None
    note: str | None = None


class CandidateIn(BaseModel):
    basis_type: str | None = None
    units: list[Unit] | None = None
    basis_category: str | None = None
    items: list[Item] | None = None
    rounding_rule: str | None = None
    designated_unit_id: Id | None = Field(default=None, ge=1, le=MAX_ID)
    basis_version: str | None = None
    basis_date: str | None = None
    period_label: str | None = None
    note: str = ""


class ReasonIn(BaseModel):
    reason: str = ""


class FlagIn(BaseModel):
    value: bool = True


class DeliveryItemIn(BaseModel):
    doc_type: str = "other"
    note: str = ""
    document_id: Id | None = Field(default=None, ge=1, le=MAX_ID)


class AttachIn(BaseModel):
    document_id: Id | None = Field(default=None, ge=1, le=MAX_ID)


class FormIn(BaseModel):
    case_id: Id = Field(ge=1, le=MAX_ID)
    header: dict[str, Any] = Field(default_factory=dict)
    lines: list[dict[str, Any]] = Field(default_factory=list)
    payees: list[dict[str, Any]] = Field(default_factory=list)


class FormUpdateIn(BaseModel):
    header: dict[str, Any] | None = None
    lines: list[dict[str, Any]] | None = None       # 不傳＝不改明細（只改表頭時不會清掉）
    payees: list[dict[str, Any]] | None = None


class ReplaceIn(BaseModel):
    reason: str = ""
    header: dict[str, Any] = Field(default_factory=dict)
    lines: list[dict[str, Any]] = Field(default_factory=list)
    payees: list[dict[str, Any]] = Field(default_factory=list)


class ImportIn(BaseModel):
    case_id: Id = Field(ge=1, le=MAX_ID)
    form_b64: str = Field(max_length=8 * 1024 * 1024)          # 附件三（base64）
    alloc_b64: str = Field(default="", max_length=8 * 1024 * 1024)   # 附件四（base64，可省略）
    filename: str = Field(default="", max_length=200)
    settlement_ids: list[Annotated[Id, Field(ge=1, le=MAX_ID)] | None] = Field(default_factory=list,
                                                                               max_length=im.MAX_FORM_LINES)
    create_missing_units: bool = False
    confirm_units: list[str] = Field(default_factory=list, max_length=2000)   # 預覽時列出、助理確認要新建的單位
    allow_duplicate: bool = False


def _b64(s: str, what: str) -> bytes | None:
    import base64
    import binascii
    if not s:
        return None
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail=f"{what}上傳內容壞掉，請重新選檔") from None


def _units(units: list[Unit] | None) -> list[dict[str, Any]] | None:
    return None if units is None else [u.model_dump() for u in units]


def _items(items: list[Item] | None) -> list[dict[str, Any]] | None:
    return None if items is None else [i.model_dump() for i in items]


def register_v2_routes(app: FastAPI) -> None:
    # ── 分攤批次 ──
    @app.get("/api/v2/batches")
    def v2_list_batches(case_id: int | None = None, status: str | None = None) -> dict[str, Any]:
        _no_admin()
        return _call(bt.list_batches, case_id, status)

    @app.post("/api/v2/batches", status_code=201)
    def v2_create_batch(p: BatchIn) -> dict[str, Any]:
        _no_admin()
        _need_reviewer("管理分攤批次")
        return _call(bt.create_draft, p.case_id, p.expense_id, _items(p.items), p.basis_type, _units(p.units),
                     basis_category=p.basis_category, basis_version=p.basis_version, basis_date=p.basis_date,
                     period_label=p.period_label, rounding_rule=p.rounding_rule,
                     designated_unit_id=p.designated_unit_id, note=p.note, actor=_actor())

    @app.get("/api/v2/batches/{batch_id}")
    def v2_get_batch(batch_id: int) -> dict[str, Any]:
        _check_path_id(batch_id)
        _no_admin()
        return _call(bt.get_batch, batch_id)

    @app.put("/api/v2/batches/{batch_id}")
    def v2_update_batch(batch_id: int, p: BatchUpdateIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(batch_id)
        _need_reviewer("管理分攤批次")
        kw = {"designated_unit_id": p.designated_unit_id} if "designated_unit_id" in p.model_fields_set else {}
        return _call(bt.update_draft, batch_id, _items(p.items), p.basis_type, _units(p.units),
                     basis_category=p.basis_category, rounding_rule=p.rounding_rule, basis_version=p.basis_version,
                     basis_date=p.basis_date, period_label=p.period_label, note=p.note, actor=_actor(), **kw)

    @app.post("/api/v2/batches/{batch_id}/lock")
    def v2_lock_batch(batch_id: int) -> dict[str, Any]:
        _no_admin()
        _check_path_id(batch_id)
        _need_reviewer("管理分攤批次")
        return _call(bt.lock, batch_id, _actor())

    @app.post("/api/v2/batches/{batch_id}/candidate", status_code=201)
    def v2_candidate(batch_id: int, p: CandidateIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(batch_id)
        _need_reviewer("管理分攤批次")
        kw = {"designated_unit_id": p.designated_unit_id} if "designated_unit_id" in p.model_fields_set else {}
        return _call(bt.create_candidate, batch_id, _actor(), basis_type=p.basis_type, units=_units(p.units),
                     basis_category=p.basis_category, items=_items(p.items), rounding_rule=p.rounding_rule,
                     basis_version=p.basis_version, basis_date=p.basis_date, period_label=p.period_label,
                     note=p.note, **kw)

    @app.get("/api/v2/batches/{batch_id}/impact")
    def v2_impact(batch_id: int) -> dict[str, Any]:
        _check_path_id(batch_id)
        _no_admin()
        return _call(bt.impact, batch_id)

    @app.post("/api/v2/batches/{batch_id}/void")
    def v2_void_batch(batch_id: int, p: ReasonIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(batch_id)
        _need_reviewer("管理分攤批次")
        return _call(bt.void, batch_id, _actor(), p.reason)

    # ── 核銷申請單 ──
    @app.get("/api/v2/forms")
    def v2_list_forms(case_id: int | None = None, status: str | None = None) -> dict[str, Any]:
        _no_admin()
        return _call(rm.list_forms, case_id, status)

    @app.post("/api/v2/forms", status_code=201)
    def v2_create_form(p: FormIn) -> dict[str, Any]:
        _no_admin()
        return _call(rm.create_draft, p.case_id, p.header, p.lines, p.payees, _actor())

    @app.get("/api/v2/forms/{form_id}")
    def v2_get_form(form_id: int) -> dict[str, Any]:
        _check_path_id(form_id)
        _no_admin()
        return _call(rm.get_form, form_id)

    @app.put("/api/v2/forms/{form_id}")
    def v2_update_form(form_id: int, p: FormUpdateIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(rm.update_draft, form_id, p.lines, p.payees, _actor(), header=p.header)

    @app.post("/api/v2/forms/{form_id}/submit")
    def v2_submit(form_id: int) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(rm.submit, form_id, _actor())

    @app.post("/api/v2/forms/{form_id}/return")
    def v2_return(form_id: int, p: ReasonIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        _need_reviewer("退回申請單")
        return _call(rm.return_form, form_id, _actor(), p.reason)

    @app.post("/api/v2/forms/{form_id}/send")
    def v2_send(form_id: int) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        _need_reviewer("把申請單交會計")
        return _call(rm.mark_sent, form_id, _actor())

    @app.post("/api/v2/forms/{form_id}/void")
    def v2_void_form(form_id: int, p: ReasonIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(rm.void, form_id, _actor(), p.reason, is_manager=_role() in VOID_SENT_ROLES)

    @app.post("/api/v2/forms/{form_id}/replace", status_code=201)
    def v2_replace(form_id: int, p: ReplaceIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(rm.create_replacement, form_id, p.header, p.lines, p.payees, _actor(), p.reason,
                     is_manager=_role() in VOID_SENT_ROLES)

    @app.get("/api/v2/forms/{form_id}/dept-amounts")
    def v2_dept_amounts(form_id: int) -> dict[str, Any]:
        _check_path_id(form_id)
        _no_admin()
        return _call(lambda: {str(k): v for k, v in rm.form_dept_amounts(form_id).items()})

    # ── 交件包 ──
    @app.get("/api/v2/forms/{form_id}/package")
    def v2_package(form_id: int) -> dict[str, Any]:
        _check_path_id(form_id)
        _no_admin()
        return _call(dl.package, form_id)

    @app.post("/api/v2/forms/{form_id}/package")
    def v2_build_package(form_id: int) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(dl.build_package, form_id, _actor())

    @app.post("/api/v2/forms/{form_id}/package/items", status_code=201)
    def v2_add_delivery_item(form_id: int, p: DeliveryItemIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(form_id)
        return _call(dl.add_item, form_id, p.doc_type, p.note, _actor(), document_id=p.document_id)

    @app.post("/api/v2/delivery-items/{item_id}/received")
    def v2_received(item_id: int, p: FlagIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(item_id)
        return _call(dl.set_received, item_id, p.value, _actor())

    @app.post("/api/v2/delivery-items/{item_id}/verified")
    def v2_verified(item_id: int, p: FlagIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(item_id)
        _need_reviewer("核對交件文件")
        return _call(dl.set_verified, item_id, p.value, _actor(), is_reviewer=True)

    @app.post("/api/v2/delivery-items/{item_id}/document")
    def v2_attach_document(item_id: int, p: AttachIn) -> dict[str, Any]:
        _no_admin()
        _check_path_id(item_id)
        return _call(dl.attach_document, item_id, p.document_id, _actor())

    @app.delete("/api/v2/delivery-items/{item_id}")
    def v2_remove_delivery_item(item_id: int) -> dict[str, Any]:
        _no_admin()
        _check_path_id(item_id)
        return _call(dl.remove_item, item_id, _actor())

    @app.get("/api/v2/forms/{form_id}/export.xlsx")
    def v2_export(form_id: int) -> Response:
        _check_path_id(form_id)
        _no_admin()
        _no_admin()
        try:
            data, info = ex.build_workbook(form_id)
        except rm.ReimbursementError as exc:
            raise _http(exc) from None
        ascii_name = f"{info['form_no']}.xlsx"                       # 舊下載器看這個
        utf8_name = quote(f"{info['form_no']}_核銷申請單.xlsx", safe="")
        return Response(content=data,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition":
                                 f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"})

    # ── 畫面用的唯讀查詢 ──
    @app.get("/api/v2/cases")
    def v2_cases() -> dict[str, Any]:
        _no_admin()
        return _call(vw.list_cases)

    @app.get("/api/v2/cases/{case_id}/overview")
    def v2_case_overview(case_id: int) -> dict[str, Any]:
        _check_path_id(case_id)
        _no_admin()
        return _call(vw.case_overview, case_id)

    @app.get("/api/v2/cases/{case_id}/settlements")
    def v2_case_settlements(case_id: int) -> dict[str, Any]:
        _check_path_id(case_id)
        _no_admin()
        return _call(vw.allocatable_settlements, case_id)

    @app.get("/api/v2/cases/{case_id}/documents")
    def v2_case_documents(case_id: int) -> dict[str, Any]:
        _check_path_id(case_id)
        _no_admin()
        return _call(vw.case_documents, case_id)

    @app.get("/api/v2/units")
    def v2_units() -> dict[str, Any]:
        _no_admin()
        return _call(vw.units)

    @app.get("/api/v2/categories")
    def v2_categories() -> dict[str, Any]:
        _no_admin()
        return _call(vw.categories)

    @app.get("/api/v2/workbench")
    def v2_workbench(mine: bool = False) -> dict[str, Any]:
        _no_admin()
        return _call(vw.workbench, mine, _actor())

    @app.get("/api/v2/summary")
    def v2_summary(year: str = "") -> dict[str, Any]:
        _no_admin()
        return _call(vw.department_summary, year[:4])

    @app.get("/api/v2/me")
    def v2_me() -> dict[str, Any]:
        _no_admin()
        role = _role()
        from app.main import get_account
        acct = get_account(_actor()) or {}
        return _ok({"username": _actor(), "display_name": acct.get("display_name") or _actor(), "role": role,
                    "reviewer": role in REVIEWER_ROLES,
                    "read_only": role in ("cio",), "admin": role == "admin"})

    # ── V2 示範資料（掛 dev-console：承辦被前綴擋、CIO 唯讀擋） ──
    @app.get("/api/dev-console/v2-demo/status")
    def v2_demo_status() -> dict[str, Any]:
        return _ok({"loaded": sd.v2_demo_exists()})

    @app.post("/api/dev-console/v2-demo/load")
    def v2_demo_load() -> dict[str, Any]:
        _no_admin()
        if _role() != "manager_assistant":
            raise HTTPException(status_code=403, detail="只有主管／助理能載入示範資料")
        return _call(sd.load_v2_demo)

    @app.post("/api/dev-console/v2-demo/clear")
    def v2_demo_clear() -> dict[str, Any]:
        _no_admin()
        return _call(sd.clear_v2_demo)

    # ── 匯入助理原本的 附件三＋附件四 ──
    @app.post("/api/v2/import/form")
    def v2_import_form(p: ImportIn, commit: bool = False) -> dict[str, Any]:
        _no_admin()
        _need_reviewer("匯入原檔")
        if p.create_missing_units and _role() != "manager_assistant":   # 比照 V1：單位主檔只有主管／助理能新增
            raise HTTPException(status_code=403, detail="自動新建單位只限主管／助理；請先請助理在單位主檔建好")
        form = _b64(p.form_b64, "費用核銷申請書")
        if not form:
            raise HTTPException(status_code=400, detail="請選擇附件三 費用核銷申請書")
        alloc = _b64(p.alloc_b64, "費用分攤表")
        choices = {"settlement_ids": p.settlement_ids, "create_missing_units": p.create_missing_units,
                   "confirm_units": p.confirm_units, "allow_duplicate": p.allow_duplicate}
        if not commit:
            return _call(im.preview, p.case_id, form, alloc, choices)
        return _call(im.commit, p.case_id, form, alloc, choices, _actor(), filename=im.clean_filename(p.filename))

    @app.get("/api/v2/settlements/{settlement_id}/remaining")
    def v2_settlement_remaining(settlement_id: int) -> dict[str, Any]:
        _check_path_id(settlement_id)
        _no_admin()
        return _call(rm.settlement_remaining, settlement_id)

    @app.get("/api/v2/batches/{batch_id}/remaining")
    def v2_batch_remaining(batch_id: int) -> dict[str, Any]:
        _check_path_id(batch_id)
        _no_admin()
        return _call(rm.batch_remaining, batch_id)
