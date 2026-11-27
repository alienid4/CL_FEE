"""V2 試用版：匯入助理原本的「附件三 費用核銷申請書」＋「附件四 費用分攤表」（2026-11-28）。

使用者要求：不要另外設計範本，直接吃助理原本在用的 Excel。

流程：上傳 → 預覽（不寫入）→ 確認後在同一個交易裡：
  1. （申請書寫「詳費用分攤表」時）照原檔「人數」建分攤批次並鎖定。系統依序試 預設尾差／最大餘數／指定某單位承擔，
     找得到一種算出來跟原檔各部門金額一模一樣的就用它（助理手調過尾差也收）；都對不上才擋。
     鎖定會佔請款額度；申請單作廢後，要到「請款與分攤」把這個批次作廢才會放出額度。
  2. 建一張「草稿」申請單（明細、受款人、扣款、用途說明照原檔），助理檢查後照平常流程送出。

防呆（2026-11-28 Antigravity 檢核 42 點後補）：
- 讀檔認標籤不認格子；合併儲存格會補值；公式沒存值、統編開頭 0 被 Excel 吃掉、隱藏工作表、勾選符號多種寫法都處理。
- 請款只在「金額完全一樣、統編相符、而且只有一筆」時自動預選，其餘一律讓助理選；剩餘額度跟鎖定時同一套算法。
- 預覽到確認之間資料變了（對到的請款、要新建的單位）就擋下、要求重新預覽；同一個檔重複匯入要另外勾選確認。
只收 .xlsx：舊版 .xls 請用 Excel 另存新檔。
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app import store
from app import v2_batches as bt
from app import v2_reimbursement as rm
from app.v2_allocation import MAX_AMOUNT, AllocationError, allocate

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNZIPPED = 60 * 1024 * 1024          # 防壓縮炸彈
MAX_ZIP_ENTRIES = 500
MAX_ROWS, MAX_COLS = 400, 40             # 只掃這個範圍；原表都在 70 列、15 欄內
MAX_FORM_LINES = 5                       # 原表 B5:B9 只有 5 列
ALLOC_RE = re.compile(r"^(詳見|詳如|詳|如|見)?(費用)?分攤(表|明細)$")
CHECK_MARKS = "■☑✓✔●▣◼"
PAY_LABELS = (("開立支票", "check"), ("銀行扣帳", "debit"), ("匯款", "transfer"))
TOTAL_LABELS = {"合計": "total", "代扣稅款": "tax_withheld", "代扣補充保費": "nhi_withheld",
                "暫借款": "advance_offset", "實付款": "net_payable"}
HEAD_LABELS = {"申請單位", "申請日期", "申請人", "單號"}
RULES = ("top3_round_robin", "largest_remainder")       # 先試這兩種，再試「指定某單位承擔」


class ImportError_(rm.ReimbursementError):
    """原檔讀不懂或對不上；訊息給助理看。"""


def _n(v: Any) -> str:
    """去掉所有空白（原表標籤常寫成「項      目」「金  額」）。"""
    return re.sub(r"\s+", "", str(v)) if v is not None else ""


def _label(v: Any) -> str:
    return _n(v).rstrip("：:")


def clean_filename(name: str) -> str:
    base = re.split(r"[\\/]", str(name or ""))[-1]
    return re.sub(r"[\x00-\x1f\x7f]", "", base)[:100]


# ── 讀檔：值、合併儲存格、公式沒存值 ──────────────────

class Grid:
    """一張工作表的格子值（已補合併儲存格）。copied＝從合併格複製來的位置；nocache＝公式但沒有存值。"""

    def __init__(self, ws, ws_f):
        self.title = ws.title
        nr, nc = min(ws.max_row or 0, MAX_ROWS), min(ws.max_column or 0, MAX_COLS)
        self.rows = [[c for c in r] for r in ws.iter_rows(min_row=1, max_row=nr, max_col=nc, values_only=True)]
        for r in self.rows:
            r.extend([None] * (nc - len(r)))
        self.copied: set[tuple[int, int]] = set()
        for rg in ws.merged_cells.ranges:
            v = ws.cell(rg.min_row, rg.min_col).value
            for i in range(rg.min_row, min(rg.max_row, nr) + 1):
                for j in range(rg.min_col, min(rg.max_col, nc) + 1):
                    if (i, j) != (rg.min_row, rg.min_col):
                        self.rows[i - 1][j - 1] = v
                        self.copied.add((i - 1, j - 1))
        self.nocache: set[tuple[int, int]] = set()
        if ws_f is not None:
            for i, r in enumerate(ws_f.iter_rows(min_row=1, max_row=nr, max_col=nc, values_only=True)):
                for j, v in enumerate(r):
                    if isinstance(v, str) and v.startswith("=") and self.rows[i][j] is None:
                        self.nocache.add((i, j))


def _load(data: bytes, what: str) -> list[Grid]:
    import openpyxl
    if not data:
        raise ImportError_(f"沒有收到{what}")
    if len(data) > MAX_FILE_BYTES:
        raise ImportError_(f"{what}超過 5MB，請確認選對檔案")
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ImportError_(f"{what}是舊版 .xls，請用 Excel 開啟後「另存新檔」成 .xlsx 再上傳")
    if data[:2] != b"PK":
        raise ImportError_(f"{what}不是 Excel（.xlsx）檔")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED:
                raise ImportError_(f"{what}內容太大，不像一般的申請書或分攤表")
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
        wbf = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    except ImportError_:
        raise
    except Exception:  # noqa: BLE001  細節不回給前端
        raise ImportError_(f"{what}打不開，請用 Excel 開啟確認沒有損壞後另存再上傳") from None
    try:
        sheets = sorted(wb.worksheets, key=lambda w: w.sheet_state != "visible")   # 看得到的工作表優先
        return [Grid(w, wbf[w.title] if w.title in wbf.sheetnames else None) for w in sheets]
    finally:
        wb.close()
        wbf.close()


def _num(v: Any) -> Decimal | None:
    """格子裡的數字（含 "NT$1,234元"、全形逗號）；不是數字回 None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, Decimal)):
        d = Decimal(v)
    elif isinstance(v, float):
        d = Decimal(repr(v))
    else:
        t = re.sub(r"[\s,，　]|NT\$|\$|元", "", str(v))
        if not re.fullmatch(r"-?\d+(\.\d+)?", t):
            return None
        d = Decimal(t)
    return d if d.is_finite() else None


def _money(g: Grid, i: int, j: int, label: str) -> int:
    v = g.rows[i][j] if j is not None and j < len(g.rows[i]) else None
    if v is None or (isinstance(v, str) and not v.strip()):
        if (i, j) in g.nocache:
            raise ImportError_(f"{label}是公式但沒有存值：請用 Excel 開啟後按存檔，再上傳")
        return 0
    d = _num(v)
    if d is None:
        raise ImportError_(f"{label}不是金額：{v!r}")
    r = d.to_integral_value()
    if abs(d - r) > Decimal("0.000001"):                 # 容忍公式浮點誤差 30000.000000000004
        raise ImportError_(f"{label}不是整數元：{v}")
    if r < 0:
        raise ImportError_(f"{label}是負數（試用版不支援負數）：{v}")
    if r > MAX_AMOUNT:
        raise ImportError_(f"{label}金額大得不合理：{v}")
    return int(r)


def _date(v: Any) -> str:
    """申請日期：Excel 日期、2026/06/02、115/06/02、民國115年6月2日、20260602 都收；讀不懂回空白。"""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    t = re.sub(r"\s+", "", str(v or "")).replace("中華民國", "").replace("民國", "")
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", t) or re.match(r"^(\d{2,4})[./\-年](\d{1,2})[./\-月](\d{1,2})", t)
    if not m:
        return ""
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 70 <= y <= 200:
        y += 1911
    elif y < 1900:
        return ""
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return ""


def _ident(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


# ── 附件三 ───────────────────────────────────────────

def parse_form(data: bytes) -> dict[str, Any]:
    """附件三 費用核銷申請書 → 表頭、明細（最多 5 列）、合計與扣款、用途說明、付款方式。"""
    g = next((x for x in _load(data, "費用核銷申請書")
              if any("費用核銷申請" in _n(c) for r in x.rows[:15] for c in r)), None)
    if g is None:
        raise ImportError_("找不到「費用核銷申請單」這張表，請確認上傳的是附件三 費用核銷申請書")
    rows = g.rows
    out: dict[str, Any] = {"sheet": g.title, "apply_dept": "", "apply_date": "", "lines": [], "note": "",
                           "payment_method": "", "parse_warnings": [], **{k: None for k in TOTAL_LABELS.values()}}
    head = next((i for i, r in enumerate(rows) if any(_n(c) == "序號" for c in r)
                 and any(_n(c) == "金額" for c in r)), None)
    if head is None:
        raise ImportError_("找不到明細表頭（序號／項目／金額…），格式跟原本的申請書不一樣")

    def right_of(r: list, j: int) -> Any:          # 往右找值，碰到下一個標籤就停
        for c in r[j + 1:]:
            if c is None or str(c).strip() == "" or _label(c) == _label(r[j]):
                continue
            return None if _label(c) in HEAD_LABELS else c
        return None

    for r in rows[:head]:
        for j, c in enumerate(r):
            t = _label(c)
            if t == "申請單位" and not out["apply_dept"]:
                out["apply_dept"] = str(right_of(r, j) or "").strip()
            elif t == "申請日期" and not out["apply_date"]:
                raw = right_of(r, j)
                out["apply_date"] = _date(raw)
                if raw not in (None, "") and str(raw).strip() and not out["apply_date"]:
                    out["parse_warnings"].append(f"申請日期「{raw}」看不懂，匯入後請在申請單補")
    h = [_n(c) for c in rows[head]]

    def col(*names: str) -> int | None:
        return next((h.index(nm) for nm in names if nm in h), None)

    c_seq, c_item, c_dept, c_amt = col("序號"), col("項目"), col("費用歸屬部門", "歸屬部門"), col("金額")
    c_payee, c_id = col("受款人"), col("廠商ID/員工編號", "廠商ID", "統編", "統一編號")
    if None in (c_item, c_amt, c_payee, c_id):
        raise ImportError_("明細表頭缺欄位（要有 項目、金額、受款人、廠商ID/員工編號）")
    end = next((i for i in range(head + 1, len(rows)) if any(_n(c) in ("用途說明", "合計") for c in rows[i])),
               len(rows))
    n = 0
    for i in range(head + 1, end):
        r = rows[i]
        if any(_n(c) == "小計" for c in r):
            continue
        if (i, c_amt) in g.copied:                    # 金額格往下合併：只算第一列，不重複加
            continue
        amount = _money(g, i, c_amt, f"申請書 Excel 第 {i + 1} 列金額")
        item = str(r[c_item] if r[c_item] is not None else "").strip()
        if not amount and not item:
            continue
        n += 1
        if not amount:
            raise ImportError_(f"申請書明細第 {n} 列（Excel 第 {i + 1} 列）有項目「{item}」但沒有金額")
        if not item:
            raise ImportError_(f"申請書明細第 {n} 列（Excel 第 {i + 1} 列）有金額 {amount:,} 但沒有項目名稱")
        out["lines"].append({"no": n, "row": i + 1, "seq": r[c_seq] if c_seq is not None else None,
                             "item_name": item, "dept": str(r[c_dept] or "").strip() if c_dept is not None else "",
                             "amount": amount, "payee": str(r[c_payee] or "").strip(), "ident": _ident(r[c_id])})
    if len(out["lines"]) > MAX_FORM_LINES:
        raise ImportError_(f"申請書明細有 {len(out['lines'])} 列，原表最多 {MAX_FORM_LINES} 列；請拆成兩張申請書分別匯入")
    if not out["lines"]:
        raise ImportError_("申請書沒有任何明細（序號 1～5 都是空的）")
    pays: set[str] = set()
    for i in range(end, len(rows)):
        r = rows[i]
        for j, c in enumerate(r):
            t = _label(c)
            if t in TOTAL_LABELS and out[TOTAL_LABELS[t]] is None:
                k = next((k for k in range(j + 1, len(r)) if r[k] is not None and str(r[k]).strip()
                          and _label(r[k]) != t), None)
                if k is not None and _label(r[k]) not in TOTAL_LABELS and _num(r[k]) is not None:
                    out[TOTAL_LABELS[t]] = _money(g, i, k, f"申請書「{t}」")
                elif k is None and any((i, x) in g.nocache for x in range(j + 1, len(r))):
                    raise ImportError_(f"申請書「{t}」是公式但沒有存值：請用 Excel 開啟後按存檔，再上傳")
            if t == "用途說明" and not out["note"] and (i, j) not in g.copied:
                parts: list[str] = []
                for k in range(i + 1, len(rows)):
                    v = rows[k][j]
                    if any(_n(x) in ("董事長", "總經理", "申請人") for x in rows[k]):
                        break
                    s = str(v).strip() if v is not None else ""
                    if s and (not parts or parts[-1] != s):
                        parts.append(s)
                out["note"] = "\n".join(parts)
            s = str(c or "")
            if (i, j) in g.copied:
                continue
            for lab, code in PAY_LABELS:
                if re.search(f"[{CHECK_MARKS}]\\s*{lab}", s) or (
                        _n(s) in tuple(CHECK_MARKS) and j + 1 < len(r) and _n(r[j + 1]).startswith(lab)):
                    pays.add(code)
    if len(pays) > 1:
        out["parse_warnings"].append("付款方式勾了不只一個，匯入後請在申請單選一個")
    elif pays:
        out["payment_method"] = pays.pop()
    else:
        out["parse_warnings"].append("付款方式沒有勾，匯入後請在申請單選")
    return out


# ── 附件四 ───────────────────────────────────────────

def parse_allocation(data: bytes) -> dict[str, Any]:
    """附件四 費用分攤表 → 各部門 代號／名稱／金額／人數，與合計。"""
    saw_no_headcount = False
    for g in _load(data, "費用分攤表"):
        rows = g.rows
        hi = next((k for k, r in enumerate(rows) if {"代號", "部門", "金額"} <= {_n(c) for c in r}), None)
        if hi is None:
            continue
        h = [_n(c) for c in rows[hi]]
        if "人數" not in h:
            saw_no_headcount = True
            continue
        ci, ni, ai, pi = h.index("代號"), h.index("部門"), h.index("金額"), h.index("人數")
        units, total = [], None
        for k in range(hi + 1, len(rows)):
            r = rows[k]
            code, name = _ident(r[ci]), str(r[ni]).strip() if r[ni] is not None else ""
            if _n(code) in ("合計", "總計") or _n(name) in ("合計", "總計"):
                total = _money(g, k, ai, "分攤表合計")
                break
            if not code and not name:
                continue
            amount = _money(g, k, ai, f"分攤表 Excel 第 {k + 1} 列金額")
            head = _num(r[pi]) if r[pi] not in (None, "") else Decimal(0)
            if head is None or head != head.to_integral_value() or head < 0 or head > 10 ** 7:
                raise ImportError_(f"分攤表 Excel 第 {k + 1} 列人數要是 0 以上的整數：{r[pi]}")
            units.append({"row": k + 1, "code": code, "name": name, "amount": amount, "headcount": int(head)})
        if total is None:
            raise ImportError_("分攤表找不到「合計」列")
        s = sum(u["amount"] for u in units)
        if s != total:
            raise ImportError_(f"分攤表各部門金額加總 {s:,} 跟合計 {total:,} 不一樣")
        seen: dict[tuple[str, str], int] = {}
        for u in units:
            if (u["code"], u["name"]) in seen:
                raise ImportError_(f"分攤表 {u['code']} {u['name']} 出現兩次（Excel 第 {seen[(u['code'], u['name'])]}、"
                                   f"{u['row']} 列），請合併成一列")
            seen[(u["code"], u["name"])] = u["row"]
        return {"sheet": g.title, "units": units, "total": total}
    if saw_no_headcount:
        raise ImportError_("分攤表沒有「人數」欄；試用版目前只支援照人數分攤的原表")
    raise ImportError_("找不到分攤表（要有 代號／部門／金額／人數 表頭），請確認上傳的是附件四 費用分攤表")


# ── 對到系統資料 ─────────────────────────────────────

def _case_settlements(conn, case_id: int) -> list[dict[str, Any]]:
    """案件裡的請款與「還能用的額度」——跟鎖定分攤批次時同一套算法：請款 − 已鎖定批次覆蓋 − 直接掛部門的有效核銷。"""
    rows = conn.execute(
        "SELECT s.id, s.expense_id, s.invoice_no, s.invoice_date, s.settle_month, s.claim_amount,"
        " COALESCE(NULLIF(s.vendor_tax_id, ''), m.vendor_tax_id, '') AS tax_id,"
        " COALESCE(NULLIF(s.vendor_name, ''), m.vendor_name, '') AS vendor, m.expense_name"
        " FROM expense_settlements s JOIN expense_masters m ON m.id = s.expense_id"
        " WHERE m.case_id = ? ORDER BY s.settle_month, s.id", (case_id,)).fetchall()
    hm = ",".join("?" * len(rm.HOLDING_STATUSES))
    out = []
    for r in rows:
        claim = Decimal(str(r["claim_amount"] or 0))
        if claim <= 0 or claim != claim.to_integral_value():
            continue
        dept = int(conn.execute(f"SELECT COALESCE(SUM(l.amount), 0) AS s FROM reimbursement_lines l JOIN"
                                f" reimbursement_forms f ON f.id = l.form_id WHERE l.settlement_id = ?"
                                f" AND l.allocation_batch_id IS NULL AND f.status IN ({hm})",
                                (r["id"], *rm.HOLDING_STATUSES)).fetchone()["s"])
        out.append({**dict(r), "tax_id": str(r["tax_id"] or "").strip(), "claim_amount": int(claim),
                    "remaining": int(claim) - rm._locked_coverage(conn, r["id"]) - dept})
    return out


def _match_units(conn, units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for u in units:
        try:
            m = bt._unit_by_alias(conn, u["code"], u["name"])
            err = ""
        except rm.ReimbursementError as exc:
            m, err = None, str(exc)
        if m is not None and m.get("status", "active") != "active":
            m, err = None, f"單位 {m['canonical_name']} 已停用"
        out.append({**u, "unit_master_id": m["id"] if m else None,
                    "master_name": m["canonical_name"] if m else "", "error": err})
    return out


def find_rule(total: int, units: list[dict[str, Any]]) -> tuple[str, Any] | None:
    """找一種尾差規則，讓系統照人數算出來跟原檔各部門金額完全一樣。units 要有 unit_master_id／headcount／amount。"""
    spec = [{"unit_master_id": u["unit_master_id"], "unit_code": u["code"], "unit_name": u["name"],
             "basis_value": u["headcount"]} for u in units]
    want = [u["amount"] for u in units]
    tries = [(r, None) for r in RULES] + [("designated_unit", u["unit_master_id"]) for u in units if u["headcount"] > 0]
    for rule, des in tries:
        try:
            res = allocate(total, spec, "headcount", rounding_rule=rule, designated_unit_id=des)
        except AllocationError:
            continue
        if [x["final_amount"] for x in res["lines"]] == want:
            return rule, des
    return None


def _build(conn, case_id: int, form: dict[str, Any], alloc: dict[str, Any] | None,
           choices: dict[str, Any]) -> dict[str, Any]:
    """預覽與確認共用的檢查（不寫入）。回傳對照結果與 errors／warnings。"""
    errors: list[str] = []
    warnings: list[str] = list(form.get("parse_warnings") or [])
    settles = _case_settlements(conn, case_id)
    by_id = {s["id"]: s for s in settles}
    tax_ids = {s["tax_id"] for s in settles if s["tax_id"]}
    picked = choices.get("settlement_ids") or []
    lines = []
    for ln in form["lines"]:
        ln, n = dict(ln), ln["no"]
        # Excel 把統編當數字存會吃掉開頭的 0（01234567 → 1234567）：補回 8 碼後對得到這案的廠商才補
        if ln["ident"].isdigit() and len(ln["ident"]) < 8 and ln["ident"].zfill(8) in tax_ids:
            ln["ident"] = ln["ident"].zfill(8)
        ident = ln["ident"]
        is_vendor = (len(ident) == 8 and ident.isdigit()) or ident in tax_ids
        ok_tax = (lambda s: not s["tax_id"] or not is_vendor or s["tax_id"] == ident)
        cands = [s for s in settles if ok_tax(s) and s["remaining"] > 0]
        exact = [s for s in cands if s["claim_amount"] == ln["amount"] and s["remaining"] >= ln["amount"]
                 and s["tax_id"] and s["tax_id"] == ident]
        sid = picked[n - 1] if n - 1 < len(picked) and picked[n - 1] else (exact[0]["id"] if len(exact) == 1 else None)
        if sid is not None and sid not in by_id:
            errors.append(f"明細第 {n} 列選的請款不屬於這個案件")
            sid = None
        if sid is not None:
            s = by_id[sid]
            if s["tax_id"] and is_vendor and s["tax_id"] != ident:
                errors.append(f"明細第 {n} 列受款人統編 {ident} 跟選的請款 {s['invoice_no'] or sid}（統編 {s['tax_id']}）不一樣")
            elif not s["tax_id"]:
                warnings.append(f"明細第 {n} 列選的請款 {s['invoice_no'] or sid} 沒登錄廠商統編，請自己確認是同一家")
            if s["claim_amount"] != ln["amount"]:
                warnings.append(f"明細第 {n} 列金額 {ln['amount']:,} 跟選的請款 {s['invoice_no'] or sid}"
                                f"（{s['claim_amount']:,}）不一樣，確認是分次核銷")
        else:
            near = [s for s in cands if s["claim_amount"] == ln["amount"]]
            used = [s for s in settles if s["claim_amount"] == ln["amount"] and s["remaining"] < ln["amount"]
                    and (not s["tax_id"] or s["tax_id"] == ident)]
            if used and not near:
                errors.append(f"明細第 {n} 列（{ln['amount']:,} 元）同金額的請款 "
                              f"{'、'.join(s['invoice_no'] or str(s['id']) for s in used)} 已經被分攤批次或申請單用掉了"
                              f"（可能之前匯入過）；若是匯錯，先到「請款與分攤」把舊批次作廢、舊申請單作廢")
            else:
                errors.append(f"明細第 {n} 列（{ln['amount']:,} 元）還沒對到請款："
                              + (f"有 {len(near)} 筆同金額的請款，請在下面選一筆" if near else
                                 "沒有同金額的請款；分次核銷的話請在下面選一筆，不然請先在費用登錄把這張發票登錄進系統"
                                 if cands else "這個案件沒有可用的請款，請先在費用登錄把這張發票登錄進系統"))
        dept_n = _n(ln["dept"])
        to_batch = bool(ALLOC_RE.match(dept_n))
        unit, unit_name = None, ""
        if not dept_n:
            errors.append(f"明細第 {n} 列沒填費用歸屬部門")
        elif not to_batch:
            m = _match_units(conn, [{"code": "", "name": ln["dept"]}])[0]
            unit, unit_name = m["unit_master_id"], m["master_name"]
            if unit is None:
                errors.append(f"明細第 {n} 列費用歸屬部門「{ln['dept']}」對不到單位主檔（請先到單位主檔建立或加別名）")
        if not ident:
            errors.append(f"明細第 {n} 列沒有廠商統編或員工編號")
        lines.append({**ln, "to_batch": to_batch, "unit_master_id": unit, "unit_name": unit_name,
                      "payee_type": "vendor" if is_vendor else "employee", "settlement_id": sid,
                      "expense_id": by_id[sid]["expense_id"] if sid else None,
                      "settle_month": by_id[sid]["settle_month"] if sid else "",
                      "candidates": [{k: s[k] for k in ("id", "invoice_no", "invoice_date", "settle_month",
                                                         "claim_amount", "remaining", "vendor", "expense_name")}
                                     for s in cands]})
    use: dict[int, int] = {}
    for ln in lines:                                  # 同一筆請款被這張單的好幾列一起用，不能超過剩餘
        if ln["settlement_id"]:
            use[ln["settlement_id"]] = use.get(ln["settlement_id"], 0) + ln["amount"]
    for sid, amt in use.items():
        if amt > by_id[sid]["remaining"]:
            errors.append(f"請款 {by_id[sid]['invoice_no'] or sid} 只剩 {by_id[sid]['remaining']:,} 元可用"
                          f"（已被分攤批次或其他申請單用掉），這張申請書對到它的金額 {amt:,} 元超過了；"
                          f"若是之前匯錯，先到「請款與分攤」把舊批次作廢")
    batch_lines = [ln for ln in lines if ln["to_batch"]]
    alloc_out = None
    if batch_lines and alloc is None:
        errors.append("申請書寫「詳費用分攤表」，請一起上傳附件四 費用分攤表")
    if alloc is not None:
        if not batch_lines:
            warnings.append("有上傳分攤表，但申請書沒有任何一列寫「詳費用分攤表」，分攤表不會用到")
        units = _match_units(conn, [u for u in alloc["units"] if u["amount"] or u["headcount"]])
        missing = [u for u in units if u["unit_master_id"] is None and not u["error"]]
        for u in missing:                             # 新建前擋撞名（比照 V1 單位主檔新增的規則）
            hit = conn.execute("SELECT m.canonical_name FROM unit_master m WHERE m.canonical_name = ? OR"
                               " (m.canonical_code <> '' AND m.canonical_code = ?) UNION SELECT m.canonical_name"
                               " FROM unit_aliases a JOIN unit_master m ON m.id = a.master_id WHERE a.alias_name = ?"
                               " LIMIT 1", (u["name"], u["code"], u["name"])).fetchone()
            if hit:
                u["error"] = f"名稱或代號跟既有單位「{hit['canonical_name']}」撞到，請先到單位主檔把對照整理好"
        missing = [u for u in missing if not u["error"]]
        for u in units:
            if u["error"]:
                errors.append(f"分攤表 {u['code']} {u['name']}：{u['error']}")
            if u["unit_master_id"] is None and not u["error"] and not u["name"]:
                errors.append(f"分攤表 Excel 第 {u['row']} 列沒有部門名稱")
        to_create = [f"{u['code']}|{u['name']}" for u in missing]
        if missing and not choices.get("create_missing_units"):
            errors.append(f"分攤表有 {len(missing)} 個部門單位主檔裡沒有（{'、'.join(u['name'] for u in missing[:5])}"
                          f"{'…' if len(missing) > 5 else ''}）：勾選「自動建立」，或先到單位主檔建立／加別名")
        seen: dict[int, str] = {}
        for u in units:
            u["status"] = "對到" if u["unit_master_id"] else (u["error"] or (
                "匯入時會新建" if choices.get("create_missing_units") else "單位主檔沒有"))
            if u["unit_master_id"] in seen:
                errors.append(f"分攤表 {u['name']} 跟 {seen[u['unit_master_id']]} 對到同一個單位，請先整理單位主檔")
            elif u["unit_master_id"] is not None:
                seen[u["unit_master_id"]] = u["name"]
        need = sum(ln["amount"] for ln in batch_lines)
        if batch_lines and need != alloc["total"]:
            errors.append(f"申請書寫「詳費用分攤表」的金額合計 {need:,} 跟分攤表合計 {alloc['total']:,} 不一樣")
        rule = None
        if units and alloc["total"] > 0:
            tmp = [{**u, "unit_master_id": u["unit_master_id"] or -(i + 1)} for i, u in enumerate(units)]
            rule = find_rule(alloc["total"], tmp)
            if rule is None:
                spec = [{"unit_master_id": x["unit_master_id"], "unit_code": x["code"], "unit_name": x["name"],
                         "basis_value": x["headcount"]} for x in tmp]
                try:
                    calc = allocate(alloc["total"], spec, "headcount")
                    diffs = [f"{u['name']} 原檔 {u['amount']:,}、系統 {c['final_amount']:,}"
                             for u, c in zip(units, calc["lines"]) if c["final_amount"] != u["amount"]]
                    for u, c in zip(units, calc["lines"]):
                        u["computed"] = c["final_amount"]
                except AllocationError as exc:
                    diffs = [str(exc)]
                errors.append("照人數重算的金額跟原檔對不上（試過預設尾差、最大餘數、指定任一單位承擔都不行）："
                              + "；".join(diffs[:5]) + ("…" if len(diffs) > 5 else ""))
            else:
                for u in units:
                    u["computed"] = u["amount"]
        elif units:
            errors.append("分攤表合計是 0")
        exp_ids = {ln["expense_id"] for ln in batch_lines if ln["settlement_id"]}
        if len(exp_ids) > 1:
            errors.append("寫「詳費用分攤表」的幾列對到不同的費用，同一張分攤表只能分一筆費用；請拆成兩張申請書")
        rule_txt = None
        if rule:
            rule_txt = {"top3_round_robin": "預設（前三大部門輪流承擔尾差）", "largest_remainder": "最大餘數法"}.get(
                rule[0]) or f"尾差由 {next(u['name'] for i, u in enumerate(units) if (u['unit_master_id'] or -(i + 1)) == rule[1])} 承擔"
        alloc_out = {**alloc, "units": units, "to_create": to_create, "rule": rule, "rule_label": rule_txt}
    payee_keys = list(dict.fromkeys(ln["ident"] for ln in lines))
    deductions = {k: form.get(k) or 0 for k in rm.DEDUCTION_FIELDS}
    zeroed = False
    if len(payee_keys) > 1 and any(deductions.values()):
        zeroed = True
        warnings.append("申請書有多位受款人又有扣款，原檔看不出扣誰的；匯入時扣款先填 0，請在申請單裡分給各受款人")
        deductions = {k: 0 for k in deductions}
    total = sum(ln["amount"] for ln in lines)
    if form.get("total") not in (None, total):
        errors.append(f"申請書「合計」{form['total']:,} 跟明細加總 {total:,} 不一樣")
    net = total - sum(deductions.values())
    if net < 0:
        errors.append(f"扣款合計大於申請金額，實付款會變負數（{net:,}）")
    if not zeroed and form.get("net_payable") not in (None, net):
        errors.append(f"申請書「實付款」{form['net_payable']:,} 跟 合計－扣款 {net:,} 不一樣")
    digest = choices.get("digest") or ""
    if digest:
        dup = conn.execute("SELECT row_id FROM audit_logs WHERE table_name = 'reimbursement_forms' AND action = 'import'"
                           " AND after_json LIKE ? LIMIT 1", (f"%{digest}%",)).fetchone()
        if dup:
            f = conn.execute("SELECT form_no, status FROM reimbursement_forms WHERE id = ?", (dup["row_id"],)).fetchone()
            if f and f["status"] != "void" and not choices.get("allow_duplicate"):
                errors.append(f"這份申請書之前已經匯入過（申請單 {f['form_no']}）；真的要再匯一次，請勾選「確認不是重複匯入」")
    for ln in lines:                                  # 內容一樣、但檔案不同的疑似重複
        if ln["settlement_id"] is None:
            continue
        dup = conn.execute("SELECT f.form_no FROM reimbursement_lines l JOIN reimbursement_forms f ON f.id = l.form_id"
                           " WHERE f.case_id = ? AND f.status <> 'void' AND l.settlement_id = ? AND l.amount = ?"
                           " LIMIT 1", (case_id, ln["settlement_id"], ln["amount"])).fetchone()
        if dup:
            warnings.append(f"明細第 {ln['no']} 列可能已經匯過（申請單 {dup['form_no']} 有同一筆請款、同金額）")
    return {"form": {k: v for k, v in form.items() if k not in ("lines", "parse_warnings")}, "lines": lines,
            "allocation": alloc_out, "deductions": deductions, "total": total, "net": net,
            "payee_keys": payee_keys, "errors": errors, "warnings": warnings, "can_commit": not errors}


def _open_case(conn, case_id: int) -> dict[str, Any]:
    rm._check_scope(conn, case_id)                   # 先驗範圍，再查存在、再解析檔案
    case = conn.execute("SELECT id, case_code, title FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        raise ImportError_(f"找不到案件 {case_id}")
    return dict(case)


@rm._friendly_db_errors
def preview(case_id: int, form_data: bytes, alloc_data: bytes | None,
            choices: dict[str, Any] | None = None) -> dict[str, Any]:
    case_id = rm._id(case_id, "案件")
    with store.connect() as conn:
        case = _open_case(conn, case_id)
        form = parse_form(form_data)
        alloc = parse_allocation(alloc_data) if alloc_data else None
        res = _build(conn, case_id, form, alloc, {**(choices or {}), "digest": hashlib.sha256(form_data).hexdigest()})
        return {"case": case, **res}


@rm._friendly_db_errors
def commit(case_id: int, form_data: bytes, alloc_data: bytes | None, choices: dict[str, Any] | None,
           actor: str, filename: str = "") -> dict[str, Any]:
    case_id = rm._id(case_id, "案件")
    choices = dict(choices or {})
    digest = hashlib.sha256(form_data or b"").hexdigest()
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _open_case(conn, case_id)
        form = parse_form(form_data)
        alloc = parse_allocation(alloc_data) if alloc_data else None
        res = _build(conn, case_id, form, alloc, {**choices, "digest": digest})
        if res["errors"]:
            raise ImportError_("還有問題沒解決，沒有寫入：" + "；".join(res["errors"]))
        # 預覽到確認之間資料變了就擋：對到的請款、要新建的單位，都要跟預覽時助理看到的一樣
        sids = [ln["settlement_id"] for ln in res["lines"]]
        if list(choices.get("settlement_ids") or []) != sids:
            raise ImportError_("對到的請款跟預覽時不一樣（可能有人剛改過請款），請重新按「預覽」確認後再匯入")
        want_new = (res["allocation"] or {}).get("to_create") or []
        if want_new and list(choices.get("confirm_units") or []) != want_new:
            raise ImportError_("要新建的單位跟預覽時不一樣，請重新按「預覽」確認後再匯入")
        src = f"匯入原檔 {clean_filename(filename)}".strip()
        batch_id = None
        batch_lines = [ln for ln in res["lines"] if ln["to_batch"]]
        if batch_lines:
            units = res["allocation"]["units"]
            ts = rm.now_tpe()
            for u in units:                           # 驗證全部通過後才新建單位
                if u["unit_master_id"] is None:
                    uid = conn.execute("INSERT INTO unit_master (canonical_code, canonical_name, note, created_at)"
                                       " VALUES (?,?,?,?)", (u["code"], u["name"], "匯入分攤表時建立", ts)).lastrowid
                    conn.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (?,?,?)",
                                 (uid, u["code"], u["name"]))
                    store.write_audit_log(conn, "unit_master", uid, "create", None,
                                          {"canonical_code": u["code"], "canonical_name": u["name"], "source": src},
                                          actor=actor)
                    u["unit_master_id"] = uid
            rule = find_rule(res["allocation"]["total"], units)
            if rule is None:
                raise ImportError_("照人數重算的金額跟原檔對不上，沒有寫入")
            items: dict[int, int] = {}
            for ln in batch_lines:
                items[ln["settlement_id"]] = items.get(ln["settlement_id"], 0) + ln["amount"]
            try:
                batch_id = bt._create(conn, case_id, batch_lines[0]["expense_id"],
                                      [{"settlement_id": s, "covered_amount": a} for s, a in items.items()],
                                      "headcount", [{"unit_master_id": u["unit_master_id"], "basis_value": u["headcount"]}
                                                    for u in units],
                                      "", "原檔分攤表", "", batch_lines[0]["settle_month"] or "", rule[0], rule[1],
                                      src, actor)
                bt._lock(conn, batch_id, actor)
            except AllocationError as exc:
                raise ImportError_(f"建立分攤批次失敗：{exc}") from None
        lines = []
        for ln in res["lines"]:
            emp = ln["payee_type"] == "employee"
            lines.append({"settlement_id": ln["settlement_id"], "item_name": ln["item_name"], "amount": ln["amount"],
                          "cost_target_type": "batch" if ln["to_batch"] else "dept",
                          "allocation_batch_id": batch_id if ln["to_batch"] else None,
                          "unit_master_id": None if ln["to_batch"] else ln["unit_master_id"],
                          "dept_name": "" if ln["to_batch"] else ln["unit_name"],
                          "payee_type": ln["payee_type"], "payee": ln["payee"],
                          "vendor_tax_id": "" if emp else ln["ident"], "employee_no": ln["ident"] if emp else ""})
        payees = [{"payee_key": k, **(res["deductions"] if len(res["payee_keys"]) == 1 else {})}
                  for k in res["payee_keys"]]
        month = res["lines"][0]["settle_month"] or ""
        header = {"settle_month": month if re.match(r"^\d{4}-\d{2}$", month) else "",
                  "apply_date": form["apply_date"], "applicant": "", "apply_dept": form["apply_dept"],
                  "note": form["note"], "payment_method": form["payment_method"]}
        form_id = rm._create(conn, case_id, header, lines, payees, actor)
        out = rm._get_form(conn, form_id)
        store.write_audit_log(conn, "reimbursement_forms", form_id, "import", None,
                              {"source": src, "sha256": digest, "batch_id": batch_id}, actor=actor)
        return {"form_id": form_id, "form_no": out["form_no"], "batch_id": batch_id,
                "batch_no": (bt._get(conn, batch_id)["batch_no"] if batch_id else None)}
