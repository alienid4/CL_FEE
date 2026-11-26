"""V2 試用版：原格式 Excel 匯出（契約 AI/V2試用版_MVP契約_2026-11-26.md N4、驗收案例 16）。

- 範本由程式產生（不放公司原檔、不放真實資料），版面、合併儲存格、表頭文字與公式位置照原件：
  申請單「費用核銷申請單」：B4:H4 表頭；第 5～9 列明細（C:D 合併）；F10=SUM(F5,F6,F7,F8,F9)；
    F11 代扣稅款、F12 代扣補充保費、F13 暫借款；F14=F10-F11-F12-F13；E16 付款方式勾選；
    G10:H13 法令遵循事項（系統不判斷，留空框給法遵勾）；B17:H18 簽核欄（申請人寫在 G18）。
    原表只有 5 列明細，超過就擋下。單號寫在原件空白的 B3:D3。
  分攤表「費用分攤表」：A 代號、B 部門、C 金額、D 人數（或比例）；第 3～57 列（最多 55 個單位）；
    C58=SUM(C3:C57)、D58=SUM(D3:D57)、C59 分攤原額。
- 分攤表兩種寫法：
  公式模式（這張單引用整個批次）：按人數 C 欄 =ROUND(($C$59/$D$58)*D列,0)，按比例／類別 =ROUND($C$59*D列/100,0)；
    系統最終額跟公式四捨五入結果不同的列，寫成「原公式＋差額」，Excel 重算結果跟系統完全一致（任何尾差規則都成立）。
  金額模式（只引用批次一部分）：C 欄寫本次分攤額、C59 寫本次合計；E 批次原分攤額、F 送出當下其他單已用（定格）、
    G 本次後剩餘 =E-F-C（表內可驗算，2026-11-26 裁判：主欄放本次額，原額與剩餘另欄備查）。
- 多位受款人或有扣款時，另附「受款人扣款明細」表（各戶請款、三項扣款、實付公式）。
- 所有使用者輸入的文字一律防公式注入（= + - @ 開頭加 '），只有系統自己寫的公式是公式。
- 只回傳新檔內容（bytes），不讀也不改任何既有檔案。只有已送出、已交會計的單能匯出。
"""
from __future__ import annotations

import io
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side

from app import store
from app.v2_reimbursement import ReimbursementError, _friendly_db_errors, _get_form

FORM_SHEET = "費用核銷申請單"
ALLOC_SHEET = "費用分攤表"
PAYEE_SHEET = "受款人扣款明細"
FORM_ROWS = range(5, 10)          # 原表明細 5 列
ALLOC_FIRST, ALLOC_LAST = 3, 57   # 原表 55 個單位
EXPORTABLE = ("submitted", "sent_to_accounting")
STATUS_MSG = {"draft": "申請單還是草稿，送出後才能匯出原格式",
              "returned": "申請單已退回補件，改好重新送出後才能匯出",
              "void": "申請單已作廢，不能匯出"}
PAY_BOXES = (("transfer", "匯款"), ("check", "開立支票"), ("debit", "銀行扣帳"))
THIN = Side(style="thin")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
NUM = "#,##0"


class ExportError(ReimbursementError):
    """匯出規則不合法；訊息給助理看。"""


def _safe(value: Any) -> Any:
    """使用者輸入的文字防 Excel 公式注入：開頭（略過空白）是 = + - @ 或 tab／換行，就加單引號當純文字。"""
    if not isinstance(value, str):
        return value
    head = value.lstrip(" ")
    if head[:1] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + value
    return value


def _put(ws, coord: str, value: Any) -> None:
    cell = ws[coord]
    cell.value = _safe(value)
    if isinstance(value, str):
        cell.data_type = "s"        # 一律存成文字，就算看起來像公式也不會被執行


def _round_half_up(raw: str) -> int:
    return int(Decimal(raw).quantize(Decimal(1), rounding=ROUND_HALF_UP))


# ── 範本（去識別化，只有版面與公式） ─────────────────

def _form_template(ws) -> None:
    ws.title = FORM_SHEET
    ws["B2"] = "費用核銷申請單"
    ws["B2"].font = Font(bold=True, size=14)
    ws["G2"] = "  申請單位："
    ws["G3"] = "  申請日期："
    for col, text in zip("BCEFGH", (" 序號", "項      目", "費用歸屬部門", "金  額", "受  款  人", "廠商ID/員工編號")):
        ws[f"{col}4"] = text
        ws[f"{col}4"].font = Font(bold=True)
    for rng in ("B2:E2", "B3:D3", "C4:D4", "B10:C10", "B11:C16", "D11:D16", "E16:F16", "G10:H10", "G11:H11",
                "G12:H12", "B17:C17", "B18:C18"):
        ws.merge_cells(rng)
    for r in FORM_ROWS:
        ws.merge_cells(f"C{r}:D{r}")
    ws["B10"] = "用  途  說  明"
    ws["D10"] = "會  辦  單  位"
    ws["E10"] = "合計"
    ws["F10"] = "=SUM(F5,F6,F7,F8,F9)"
    ws["G10"] = "法  令  遵  循  事  項"
    ws["E11"] = "代扣稅款"
    ws["G11"] = "本件屬  □非利害關係人/交易觀察對象"
    ws["E12"] = "代扣補充保費"
    ws["G12"] = "        □交易觀察對象"
    ws["E13"] = "暫借款"
    ws["G13"] = "        □利害關係人交易"
    ws["E14"] = "實付款"
    ws["F14"] = "=F10-F11-F12-F13"
    ws["G14"] = "交易輸入編號："
    ws["E15"] = "付款方式："
    ws["G15"] = "法遵人員："
    for col, text in zip("BDEFGH", ("董事長", "總經理", "處長/經管主管", "部室主管/督導", "申請人", "財務部")):
        ws[f"{col}17"] = text
    for row in ws.iter_rows(min_row=4, max_row=18, min_col=2, max_col=8):
        for c in row:
            c.border = BOX
    for r in list(FORM_ROWS) + [10, 11, 12, 13, 14]:
        ws[f"F{r}"].number_format = NUM
    ws["B11"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[18].height = 48
    for col, width in zip("ABCDEFGH", (2, 6, 24, 12, 16, 14, 26, 18)):
        ws.column_dimensions[col].width = width


def _alloc_template(ws, title: str) -> None:
    ws.title = title
    ws["A1"] = "費用分攤表"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:C1")
    for col, text in zip("ABCD", ("代號", "部門", "金額", "人數")):
        ws[f"{col}2"] = text
        ws[f"{col}2"].font = Font(bold=True)
    ws["A58"] = "合計"
    ws.merge_cells("A58:B58")
    ws["C58"] = f"=SUM(C{ALLOC_FIRST}:C{ALLOC_LAST})"
    ws["D58"] = f"=SUM(D{ALLOC_FIRST}:D{ALLOC_LAST})"
    for r in range(2, 60):
        for col in "CEFG":
            ws[f"{col}{r}"].number_format = NUM
    for col, width in zip("ABCDEFG", (10, 22, 14, 10, 16, 18, 16)):
        ws.column_dimensions[col].width = width


# ── 分攤表 ───────────────────────────────────────────

def _batch_part(conn, form_id: int, batch: dict[str, Any]) -> dict[str, Any]:
    lines = conn.execute("SELECT * FROM allocation_lines WHERE batch_id = ? ORDER BY seq", (batch["id"],)).fetchall()
    rows = conn.execute(
        "SELECT a.unit_master_id AS u, a.amount, a.prior_used, a.id FROM reimbursement_line_allocations a"
        " JOIN reimbursement_lines l ON l.id = a.line_id WHERE l.form_id = ? AND l.allocation_batch_id = ?"
        " ORDER BY a.id", (form_id, batch["id"])).fetchall()
    this: dict[int, int] = {}
    prior: dict[int, int] = {}
    for r in rows:
        this[r["u"]] = this.get(r["u"], 0) + int(r["amount"])
        prior.setdefault(r["u"], int(r["prior_used"]))      # 本單第一次用到這個部門時，其他單已用多少（送出時定格）
    whole = bool(rows) and all(this.get(ln["unit_master_id"], 0) == ln["final_amount"] for ln in lines)
    return {"lines": lines, "this": this, "prior": prior, "whole": whole}


def _write_alloc(ws, batch: dict[str, Any], part: dict[str, Any]) -> str:
    lines = part["lines"]
    if len(lines) > ALLOC_LAST - ALLOC_FIRST + 1:
        raise ExportError(f"分攤批次 {batch['batch_no']} 有 {len(lines)} 個單位，原分攤表最多 55 個")
    headcount = batch["basis_type"] == "headcount"
    ws["D2"] = "人數" if headcount else "比例(%)"
    for i, ln in enumerate(lines):
        r = ALLOC_FIRST + i
        _put(ws, f"A{r}", ln["unit_code"])
        _put(ws, f"B{r}", ln["unit_name"])
        bv = Decimal(str(ln["basis_value"]))
        ws[f"D{r}"] = int(bv) if bv == bv.to_integral_value() else float(bv)
    if part["whole"]:
        ws["C59"] = int(batch["original_amount"])
        for i, ln in enumerate(lines):
            r = ALLOC_FIRST + i
            base = f"ROUND(($C$59/$D$58)*D{r},0)" if headcount else f"ROUND($C$59*D{r}/100,0)"
            adj = int(ln["final_amount"]) - _round_half_up(str(ln["raw_amount"]))
            ws[f"C{r}"] = f"={base}" if adj == 0 else f"={base}{adj:+d}"
        return "formula"
    for col, text in (("E", "批次原分攤額"), ("F", "其他單已用（送出時）"), ("G", "本次後剩餘")):
        ws[f"{col}2"] = text
        ws[f"{col}2"].font = Font(bold=True)
    total = 0
    for i, ln in enumerate(lines):
        r = ALLOC_FIRST + i
        uid = ln["unit_master_id"]
        amt = part["this"].get(uid, 0)
        total += amt
        ws[f"C{r}"] = amt
        ws[f"E{r}"] = int(ln["final_amount"])
        ws[f"F{r}"] = part["prior"].get(uid, 0)
        ws[f"G{r}"] = f"=E{r}-F{r}-C{r}"
    ws["C59"] = total
    for col in "EFG":
        ws[f"{col}58"] = f"=SUM({col}{ALLOC_FIRST}:{col}{ALLOC_LAST})"
    ws["B59"] = "本次合計"
    return "values"


def _write_payees(wb, payees: list[dict[str, Any]]) -> None:
    ws = wb.create_sheet(PAYEE_SHEET)
    heads = ("受款人", "統編／員編", "請款", "代扣稅款", "代扣補充保費", "暫借款", "實付")
    for i, h in enumerate(heads):
        c = ws.cell(row=1, column=i + 1, value=h)
        c.font = Font(bold=True)
    for n, p in enumerate(payees, start=2):
        _put(ws, f"A{n}", p["payee"])
        _put(ws, f"B{n}", p["vendor_tax_id"] or p["employee_no"])
        for col, key in zip("CDEF", ("gross_amount", "tax_withheld", "nhi_withheld", "advance_offset")):
            ws[f"{col}{n}"] = int(p[key])
        ws[f"G{n}"] = f"=C{n}-D{n}-E{n}-F{n}"
    last = len(payees) + 1
    t = last + 1
    ws[f"A{t}"] = "合計"
    for col in "CDEFG":
        ws[f"{col}{t}"] = f"=SUM({col}2:{col}{last})"
    for row in ws.iter_rows(min_row=2, max_row=t, min_col=3, max_col=7):
        for c in row:
            c.number_format = NUM
    for col, width in zip("ABCDEFG", (22, 14, 12, 12, 14, 12, 12)):
        ws.column_dimensions[col].width = width


# ── 主流程 ───────────────────────────────────────────

@_friendly_db_errors
def build_workbook(form_id: int) -> tuple[bytes, dict[str, Any]]:
    """回傳 (xlsx 內容, 說明)。說明含每張分攤表用公式或金額模式。"""
    with store.connect() as conn:
        f = _get_form(conn, form_id)
        if f["status"] not in EXPORTABLE:
            raise ExportError(STATUS_MSG.get(f["status"], "這張申請單現在不能匯出"))
        lines = f["lines"]
        if len(lines) > len(FORM_ROWS):
            raise ExportError(f"申請單有 {len(lines)} 列明細，原申請單最多 5 列，請拆成兩張單")
        batch_ids = list(dict.fromkeys(ln["allocation_batch_id"] for ln in lines
                                       if ln["allocation_batch_id"] is not None))   # 照明細出現順序
        sheet_of = {bid: (ALLOC_SHEET if len(batch_ids) == 1 else f"{ALLOC_SHEET}{n}")
                    for n, bid in enumerate(batch_ids, start=1)}
        wb = Workbook()
        ws = wb.active
        _form_template(ws)
        _put(ws, "H2", f["apply_dept"])
        _put(ws, "H3", f["apply_date"])
        _put(ws, "B3", f"單號：{f['form_no']}")
        for i, ln in enumerate(lines):
            r = FORM_ROWS[i]
            dept = f"詳{sheet_of[ln['allocation_batch_id']]}" if ln["cost_target_type"] == "batch" else ln["dept_name"]
            ws[f"B{r}"] = i + 1
            _put(ws, f"C{r}", ln["item_name"])
            _put(ws, f"E{r}", dept)
            ws[f"F{r}"] = int(ln["amount"])
            _put(ws, f"G{r}", ln["payee"] or ln["snap_vendor_name"])
            _put(ws, f"H{r}", ln["vendor_tax_id"] or ln["employee_no"])
        ws["F11"] = int(f["tax_withheld"])
        ws["F12"] = int(f["nhi_withheld"])
        ws["F13"] = int(f["advance_offset"])
        ws["E16"] = " " + "  ".join(f"{'■' if f['payment_method'] == k else '□'} {label}" for k, label in PAY_BOXES) + " "
        _put(ws, "B11", f["note"])
        _put(ws, "G18", f["applicant"])
        info: dict[str, Any] = {"form_no": f["form_no"], "sheets": [FORM_SHEET], "allocation_modes": {}}
        for bid in batch_ids:
            b = conn.execute("SELECT * FROM allocation_batches WHERE id = ?", (bid,)).fetchone()
            sheet = wb.create_sheet()
            _alloc_template(sheet, sheet_of[bid])
            _put(sheet, "A60", f"分攤批次 {b['batch_no']}　基準 {b['basis_version'] or '—'}　期間 {b['period_label'] or '—'}")
            info["allocation_modes"][b["batch_no"]] = _write_alloc(sheet, b, _batch_part(conn, form_id, b))
            info["sheets"].append(sheet_of[bid])
        payees = f["payees"]
        if len(payees) > 1 or any(p["tax_withheld"] or p["nhi_withheld"] or p["advance_offset"] for p in payees):
            _write_payees(wb, payees)
            info["sheets"].append(PAYEE_SHEET)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), info
