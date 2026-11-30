"""匯入助理原本的大表（2026-11-29）：

1. 專案進度系統（Project APP）匯出的「專案清單」→ 只記專案狀態與計畫起訖，綁到費用系統的專案。
   工程師只在專案進度系統填進度；這裡不建專案、不改費用系統自己的名稱／預算／案件。
2. 「115年預算範本」「費用項目整合23」「費用合約整合(舊)」→ 預算列（預算編列 費用／資本、資本支出範本）
   ＋合約（費用項目主檔）。付款明細類工作表不匯入：系統裡的請款已經在登錄，
   舊表的付款紀錄再匯一次會把同一筆錢算兩次。隱藏工作表一律不匯。

共同原則：先預覽（不寫入）→ 確認時在同一個交易裡重算一次，跟預覽的「計畫指紋」一致才寫；
同一份檔重匯要另外勾選；每一筆異動寫稽核（含操作人）。只收 .xlsx（專案清單另收 .csv）。

2026-11-29 Antigravity 程式＋設計兩輪檢核（共 58 點）後補強：表頭全半形、合計列、兩列表頭驗證、
年度判斷順序、讀到上限會報錯不靜默截斷、隱藏表不匯、合約同名要期間重疊才合併、同檔兩列不能併到同一份合約、
金額讀不到不覆蓋既有值、停用的資料不偷偷更新、預覽與寫入差異欄位一致。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import unicodedata
import zipfile
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app import store
from app import v2_import as im

MAX_FILE_BYTES = 15 * 1024 * 1024          # 費用項目整合23 原檔 5.7MB
MAX_UNZIPPED = 200 * 1024 * 1024           # 原檔解壓後 78MB
MAX_SCAN_ROWS, MAX_SCAN_COLS = 3000, 60
MAX_PM_ROWS = 3000
MAX_AMOUNT = 10 ** 13
PM_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-./]{0,39}$")
TOTAL_WORDS = ("合計", "小計", "總計")
STALE_DAYS = 14                             # 進度系統資料超過這麼多天沒更新，畫面標「可能過期」

PM_STATUS = {                    # 專案進度系統匯出的中文狀態 → 代碼、給高階看的說明
    "待處理": ("todo", "還沒開工"),
    "進行中": ("doing", "正在做"),
    "等待": ("waiting", "卡在等別人（廠商、使用單位或簽核）"),
    "待確認": ("review", "做完了，等確認或驗收"),
    "已完成": ("done", "已完成"),
    "已取消": ("cancelled", "已取消"),
}
PM_OPEN = {"todo", "doing", "waiting", "review"}
PM_CLOSED = {"done", "cancelled"}
CONTRACT_CLOSED_WORDS = ("已到期", "到期", "終止", "不續約", "作廢", "結案", "已整併")


class LegacyImportError(ValueError):
    """檔案讀不懂；訊息給助理看。"""


# ── 共用 ─────────────────────────────────────────

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm(v: Any) -> str:
    """比對名稱用：全半形統一、去空白、英文小寫。"""
    t = unicodedata.normalize("NFKC", str(v or ""))
    return re.sub(r"\s+", "", t).lower()


def _text(v: Any, limit: int = 500) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return ""
        if v.is_integer():
            v = int(v)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(v)).strip()
    return t[:limit]


def _head(v: Any) -> str:
    if v is None:
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(v)))


def _date(v: Any) -> str:
    """日期 → YYYY-MM-DD；認不得回空字串（交給呼叫端決定要不要報錯）。"""
    if v is None or v == "":
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return ""
        if 20000 < float(v) < 80000:
            return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()   # Excel 日期序號
    try:
        d = im._date(v)
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(d, datetime):
        return d.date().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    s = str(d or "")
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def _amount(v: Any) -> int | None:
    """金額 → 整數元（四捨五入）；空白回 None；負數、太大、不是數字丟錯。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        d = im._num(v)
    except (InvalidOperation, ValueError, OverflowError):
        d = None
    if d is None:
        raise LegacyImportError(f"金額「{_text(v, 30)}」不是數字")
    if not d.is_finite() or d >= MAX_AMOUNT:
        raise LegacyImportError("金額太大，不像正常金額")
    if d < 0:
        raise LegacyImportError("金額不能是負數")
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _check_zip(data: bytes, what: str) -> None:
    if not data:
        raise LegacyImportError(f"沒有收到{what}（檔案是空的）")
    if len(data) > MAX_FILE_BYTES:
        raise LegacyImportError(f"{what}超過 15MB，請確認選對檔案")
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise LegacyImportError(f"{what}是舊版 .xls 或設了開啟密碼：請用 Excel 開啟、拿掉密碼後「另存新檔」成 .xlsx 再上傳")
    if data[:2] != b"PK":
        raise LegacyImportError(f"{what}不是 Excel（.xlsx）檔")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            if len(infos) > 500:
                raise LegacyImportError(f"{what}內容太多，不像一般的工作表")
            total = 0
            for info in infos:                      # 實際解壓算大小，不信任檔頭寫的數字（防壓縮炸彈）
                with z.open(info) as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_UNZIPPED:
                            raise LegacyImportError(f"{what}解開後太大，不像一般的工作表")
    except LegacyImportError:
        raise
    except Exception:  # noqa: BLE001
        raise LegacyImportError(f"{what}打不開，請用 Excel 開啟確認沒有損壞後另存再上傳") from None


def _sheets(data: bytes, what: str, max_rows: int = MAX_SCAN_ROWS) -> list[dict[str, Any]]:
    """[{title, state, rows, truncated}]。用唯讀模式：原檔有工作表格式拉到一百萬列，一般模式要讀 20 幾秒。
    truncated＝超過上限後面還有資料（呼叫端要報錯，不能靜默少讀）。"""
    import openpyxl
    _check_zip(data, what)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001
        raise LegacyImportError(f"{what}打不開，請用 Excel 開啟確認沒有損壞後另存再上傳") from None
    out = []
    try:
        for ws in wb.worksheets:
            rows, truncated, wide = [], False, False
            for k, r in enumerate(ws.iter_rows(max_row=max_rows + 1, max_col=MAX_SCAN_COLS + 1, values_only=True)):
                r = list(r)
                filled = any(c not in (None, "") and not (isinstance(c, str) and not c.strip()) for c in r)
                if k >= max_rows:
                    truncated = truncated or filled
                    break
                if len(r) > MAX_SCAN_COLS:
                    wide = wide or r[MAX_SCAN_COLS] not in (None, "")
                    r = r[:MAX_SCAN_COLS]
                rows.append(r)
            out.append({"title": ws.title, "state": ws.sheet_state, "rows": rows, "truncated": truncated, "wide": wide})
    finally:
        wb.close()
    return out


def _find_header(rows: list[list[Any]], must: set[str], scan: int = 25) -> tuple[int, list[str]] | None:
    for i, r in enumerate(rows[:scan]):
        heads = [_head(c) for c in r]
        if must <= set(heads):
            return i, heads
    return None


def _col(heads: list[str], *names: str, start: bool = False) -> int | None:
    for n in names:
        n = _head(n)
        for j, h in enumerate(heads):
            if (h.startswith(n) if start else h == n):
                return j
    return None


def _cell(r: list[Any], j: int | None) -> Any:
    return r[j] if j is not None and j < len(r) else None


def _is_total(*vals: Any) -> bool:
    return any(_head(v) in TOTAL_WORDS or _head(v).startswith(("合計", "總計")) for v in vals)


def _dup_import(conn, kind: str, sha: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT imported_at, actor, filename FROM legacy_import_batches WHERE kind = ? AND sha256 = ?"
        " ORDER BY id DESC LIMIT 1", (kind, sha)).fetchone()
    return dict(row) if row else None


def create_tables(conn) -> None:
    """只新增表／欄位／索引，不改既有資料。"""
    conn.executescript("""
CREATE TABLE IF NOT EXISTS pm_projects (
    pm_code TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    planned_start TEXT NOT NULL DEFAULT '',
    planned_end TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    last_batch_id INTEGER,
    sync_source TEXT NOT NULL DEFAULT 'manual'
);
CREATE TABLE IF NOT EXISTS pm_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    pm_code TEXT NOT NULL UNIQUE,
    link_basis TEXT NOT NULL DEFAULT 'manual',
    linked_by TEXT NOT NULL DEFAULT '',
    linked_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_pm_links_project ON pm_links(project_id);
CREATE TABLE IF NOT EXISTS legacy_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_legacy_batches_kind_sha ON legacy_import_batches(kind, sha256);
""")
    store.ensure_column(conn, "budgets", "source_key", "TEXT NOT NULL DEFAULT ''")
    store.ensure_column(conn, "budgets", "source_file", "TEXT NOT NULL DEFAULT ''")
    store.ensure_column(conn, "budgets", "budget_kind", "TEXT NOT NULL DEFAULT ''")     # expense 費用 / capex 資本
    store.ensure_column(conn, "budgets", "source_sheet", "TEXT NOT NULL DEFAULT ''")    # 從哪一種表匯進來
    # 2026-11-30：費用項目整合表只有「組別」（處內的組），不是「單位」（部門）。另存一欄，
    # 不塞進 unit_name，免得在「單位預算 vs 實付」跟部門混成同一層。
    store.ensure_column(conn, "budgets", "team_name", "TEXT NOT NULL DEFAULT ''")
    store.ensure_column(conn, "contracts", "cost_item_code", "TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_budgets_source_key ON budgets(source_key) WHERE source_key <> ''")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_contracts_cost_item ON contracts(cost_item_code) WHERE cost_item_code <> ''")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log_batch(conn, kind: str, filename: str, sha: str, actor: str) -> int:
    cur = conn.execute(
        "INSERT INTO legacy_import_batches (kind, filename, sha256, actor, imported_at, summary) VALUES (?,?,?,?,?,'')",
        (kind, filename, sha, actor, _now()))
    return cur.lastrowid


def recent_batches(kind: str, limit: int = 10) -> list[dict[str, Any]]:
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, filename, actor, imported_at, summary FROM legacy_import_batches WHERE kind = ?"
            " ORDER BY id DESC LIMIT ?", (kind, limit)).fetchall()]


def _plan_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:24]


# ── 1. 專案進度系統的專案清單 ─────────────────────────

def _decode_csv(data: bytes) -> list[list[str]]:
    for enc in ("utf-8-sig", "cp950"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise LegacyImportError("CSV 編碼認不得（請用 UTF-8 或 Big5）")
    if "\x00" in text:
        raise LegacyImportError("CSV 裡有不該出現的字元，請重新從專案進度系統匯出")
    rows = []
    try:
        for r in csv.reader(io.StringIO(text, newline="")):
            rows.append(r)
            if len(rows) > MAX_PM_ROWS + 50:
                raise LegacyImportError(f"超過 {MAX_PM_ROWS} 筆，請分批匯入")
    except csv.Error:
        raise LegacyImportError("CSV 格式壞掉（引號沒有成對），請重新從專案進度系統匯出") from None
    return rows


def parse_pm(data: bytes, filename: str = "") -> dict[str, Any]:
    """回傳 rows[{no,row,pm_code,name,status,status_label,planned_start,planned_end}]、errors、warnings。"""
    if not data:
        raise LegacyImportError("沒有收到專案清單檔（檔案是空的）")
    if len(data) > MAX_FILE_BYTES:
        raise LegacyImportError("專案清單檔超過 15MB，請確認選對檔案")
    if filename.lower().endswith(".csv"):
        rows = _decode_csv(data)
    else:
        sheets = [s for s in _sheets(data, "專案清單檔", max_rows=MAX_PM_ROWS + 10) if s["state"] == "visible"]
        hit = next((s for s in sheets if _find_header(s["rows"], {"專案編號", "名稱"})), None)
        if hit and hit["truncated"]:
            raise LegacyImportError(f"超過 {MAX_PM_ROWS} 筆，請分批匯入")
        rows = hit["rows"] if hit else []
    found = _find_header(rows, {"專案編號", "名稱"})
    if not found:
        raise LegacyImportError("找不到「專案編號」「名稱」欄：請確認上傳的是專案進度系統匯出的專案清單")
    hi, heads = found
    jc, jn = _col(heads, "專案編號"), _col(heads, "名稱")
    js, jb, je = _col(heads, "狀態"), _col(heads, "計畫開始"), _col(heads, "計畫結束")
    out, errors, warnings = [], [], []
    if js is None:
        errors.append("找不到「狀態」欄：專案進度系統的匯出格式可能改了，請通知系統管理員")
    if jb is None or je is None:
        warnings.append("找不到「計畫開始」或「計畫結束」欄，這次只更新狀態，起訖日不動")
    seen: dict[str, int] = {}
    code_by_label = {c: label for label, (c, _) in PM_STATUS.items()}
    for i, r in enumerate(rows[hi + 1:], start=hi + 2):
        code, name = _text(_cell(r, jc), 40), _text(_cell(r, jn), 200)
        if not code and not name:
            continue
        if len(out) >= MAX_PM_ROWS:
            errors.append(f"超過 {MAX_PM_ROWS} 筆，請分批匯入")
            break
        if not PM_CODE_RE.match(code):
            errors.append(f"第 {i} 列：專案編號「{code or '（空白）'}」格式不對")
            continue
        key = code.upper()
        if key in seen:
            errors.append(f"第 {i} 列：專案編號 {code} 跟第 {seen[key]} 列重複")
            continue
        seen[key] = i
        raw_st = _text(_cell(r, js), 20)
        if raw_st in PM_STATUS:
            st, label = PM_STATUS[raw_st][0], raw_st
        elif raw_st.lower() in code_by_label:            # 直接寫英文代碼
            st, label = raw_st.lower(), code_by_label[raw_st.lower()]
        else:
            st, label = raw_st, raw_st
            if raw_st:
                warnings.append(f"第 {i} 列：狀態「{raw_st}」是新的寫法，先照原文顯示、不算逾期（請通知系統管理員加對照）")
        b_raw, e_raw = _cell(r, jb), _cell(r, je)
        b, e = _date(b_raw), _date(e_raw)
        if b_raw not in (None, "") and not b:
            warnings.append(f"第 {i} 列：計畫開始日「{_text(b_raw, 20)}」看不懂，先留空")
        if e_raw not in (None, "") and not e:
            warnings.append(f"第 {i} 列：計畫結束日「{_text(e_raw, 20)}」看不懂，先留空")
        if b and e and e < b:
            warnings.append(f"第 {i} 列：計畫結束日早於開始日")
        out.append({"no": len(out) + 1, "row": i, "pm_code": code, "name": name,
                    "status": st, "status_label": label, "planned_start": b, "planned_end": e,
                    "has_dates": jb is not None and je is not None})
    if not out and not errors:
        errors.append("檔案裡沒有任何專案")
    return {"rows": out, "errors": errors, "warnings": warnings}


def status_label(code: str) -> str:
    for label, (c, _) in PM_STATUS.items():
        if c == code:
            return label
    return code or ""


def status_hint(code: str) -> str:
    for c, hint in PM_STATUS.values():
        if c == code:
            return hint
    return "專案進度系統的新狀態，系統還沒有對照" if code else ""


def overdue_days(status: str, planned_end: str, today: date | None = None) -> int:
    """只有確定還沒完成（待處理／進行中／等待／待確認）才算逾期；不認得的狀態不算。"""
    if not planned_end or status not in PM_OPEN:
        return 0
    try:
        end = date.fromisoformat(planned_end)
    except ValueError:
        return 0
    d = ((today or date.today()) - end).days
    return d if d > 0 else 0


def _projects(conn) -> dict[int, dict[str, Any]]:
    return {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, project_code, project_name, owner, status, start_date, end_date FROM projects ORDER BY id").fetchall()}


def _pm_build(conn, parsed: dict[str, Any]) -> dict[str, Any]:
    projects = _projects(conn)
    active = [p for p in projects.values() if p["status"] != "disabled"]
    by_norm: dict[str, list[dict[str, Any]]] = {}
    for p in active:
        if _norm(p["project_name"]):
            by_norm.setdefault(_norm(p["project_name"]), []).append(p)
    links: dict[str, list[int]] = {}
    for r in conn.execute("SELECT pm_code, project_id FROM pm_links").fetchall():
        links.setdefault(r["pm_code"], []).append(r["project_id"])
    existing = {r["pm_code"]: dict(r) for r in conn.execute("SELECT * FROM pm_projects").fetchall()}
    rows, counts = [], {"new": 0, "changed": 0, "unchanged": 0, "linked": 0, "unlinked": 0, "regression": 0}
    for r in parsed["rows"]:
        old = existing.get(r["pm_code"])
        diffs = []
        keys = [("status", "狀態"), ("name", "名稱")] + ([("planned_start", "計畫開始"), ("planned_end", "計畫結束")]
                                                       if r["has_dates"] else [])
        if old:
            for k, label in keys:
                if (old.get(k) or "") != (r.get(k) or ""):
                    ov = status_label(old.get(k)) if k == "status" else old.get(k)
                    nv = status_label(r.get(k)) if k == "status" else r.get(k)
                    diffs.append(f"{label}：{ov or '（空）'} → {nv or '（空）'}")
        change = "new" if not old else ("changed" if diffs else "unchanged")
        regression = bool(old and old.get("status") in PM_CLOSED and r["status"] not in PM_CLOSED)
        counts[change] += 1
        counts["regression"] += regression
        linked = [projects[pid] for pid in links.get(r["pm_code"], []) if pid in projects]
        sugg = [] if (linked or not _norm(r["name"])) else by_norm.get(_norm(r["name"]), [])
        counts["linked" if linked else "unlinked"] += 1
        rows.append({**r, "change": change, "diffs": diffs, "regression": regression,
                     "overdue_days": overdue_days(r["status"], r["planned_end"]),
                     "status_hint": status_hint(r["status"]),
                     "linked": [{"id": p["id"], "code": p["project_code"], "name": p["project_name"],
                                 "disabled": p["status"] == "disabled"} for p in linked],
                     "suggestions": [{"id": p["id"], "code": p["project_code"], "name": p["project_name"],
                                      "owner": p["owner"], "start": p["start_date"], "end": p["end_date"],
                                      "status": p["status"]} for p in sugg],
                     "suggest_id": sugg[0]["id"] if len(sugg) == 1 else None})
    in_file = {r["pm_code"] for r in parsed["rows"]}
    linked_missing = sum(1 for c in links if c not in in_file)
    return {"rows": rows, "counts": counts, "linked_not_in_file": linked_missing,
            "projects": [{"id": p["id"], "code": p["project_code"], "name": p["project_name"],
                          "owner": p["owner"], "status": p["status"]} for p in active]}


def pm_preview(data: bytes, filename: str) -> dict[str, Any]:
    parsed = parse_pm(data, filename)
    sha = _sha(data)
    with store.connect() as conn:
        built = _pm_build(conn, parsed)
        dup = _dup_import(conn, "pm_projects", sha)
    return {**built, "errors": parsed["errors"], "warnings": parsed["warnings"], "sha256": sha,
            "duplicate": dup, "can_commit": not parsed["errors"]}


def _link(conn, pm_code: str, pid: int, basis: str, actor: str, batch: int | None, valid_pid: set[int]) -> str | None:
    """綁一個；綁不成回原因。"""
    if pid not in valid_pid:
        return "費用系統的專案不存在或已停用"
    if conn.execute("SELECT 1 FROM pm_links WHERE pm_code = ?", (pm_code,)).fetchone():
        return "已經綁定了（可能別人剛綁），沒有動"
    cur = conn.execute("INSERT INTO pm_links (project_id, pm_code, link_basis, linked_by, linked_at) VALUES (?,?,?,?,?)",
                       (pid, pm_code, basis, actor, _now()))
    store.write_audit_log(conn, "pm_links", cur.lastrowid, "create", None,
                          {"project_id": pid, "pm_code": pm_code, "link_basis": basis, "batch": batch}, actor=actor)
    return None


def pm_commit(data: bytes, filename: str, links: list[dict[str, Any]], actor: str,
              allow_duplicate: bool = False, accept_regression: bool = False) -> dict[str, Any]:
    parsed = parse_pm(data, filename)
    if parsed["errors"]:
        raise LegacyImportError("檔案還有錯誤，請先看預覽：" + "；".join(parsed["errors"][:3]))
    sha = _sha(data)
    want: dict[str, int] = {}
    for item in links or []:
        code, pid = str(item.get("pm_code") or ""), item.get("project_id")
        if not code or not pid:
            continue
        if code in want and want[code] != int(pid):
            raise LegacyImportError(f"專案編號 {code} 被指定綁到兩個不同的專案")
        want[code] = int(pid)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _dup_import(conn, "pm_projects", sha) and not allow_duplicate:
            raise LegacyImportError("這份檔案之前已經匯入過；確定要再匯一次，請勾選「我確定要重新匯入」")
        built = _pm_build(conn, parsed)
        if built["counts"]["regression"] and not accept_regression:
            raise LegacyImportError("有專案從「已完成／已取消」變回進行中，可能上傳到舊檔；"
                                    "確認沒選錯檔，請勾選「我確認狀態倒退是對的」")
        by_code = {r["pm_code"]: r for r in built["rows"]}
        valid_pid = {p["id"] for p in built["projects"]}
        now = _now()
        batch = _log_batch(conn, "pm_projects", filename, sha, actor)
        changed = created = 0
        for r in parsed["rows"]:
            old = conn.execute("SELECT rowid AS rid, * FROM pm_projects WHERE pm_code = ?", (r["pm_code"],)).fetchone()
            keys = ["name", "status"] + (["planned_start", "planned_end"] if r["has_dates"] else [])
            vals = {k: r[k] for k in keys}
            if old is None:
                cur = conn.execute(
                    "INSERT INTO pm_projects (pm_code, name, status, planned_start, planned_end, first_seen_at,"
                    " last_seen_at, last_batch_id, sync_source) VALUES (?,?,?,?,?,?,?,?, 'manual')",
                    (r["pm_code"], r["name"], r["status"], r["planned_start"], r["planned_end"], now, now, batch))
                store.write_audit_log(conn, "pm_projects", cur.lastrowid, "import", None,
                                      {"pm_code": r["pm_code"], **vals, "batch": batch}, actor=actor)
                created += 1
                continue
            old = dict(old)
            before = {k: old.get(k) or "" for k in keys}
            sets = ", ".join(f"{k} = ?" for k in keys)
            conn.execute(f"UPDATE pm_projects SET {sets}, last_seen_at = ?, last_batch_id = ?, sync_source = 'manual'"
                         " WHERE pm_code = ?", (*vals.values(), now, batch, r["pm_code"]))
            if before != vals:
                store.write_audit_log(conn, "pm_projects", old["rid"], "import-update",
                                      {"pm_code": r["pm_code"], **before}, {"pm_code": r["pm_code"], **vals, "batch": batch},
                                      actor=actor)
                changed += 1
        bound, skipped = 0, []
        for code, pid in want.items():
            row = by_code.get(code)
            if row is None:
                skipped.append(f"{code}：這份檔案裡沒有")
                continue
            why = _link(conn, code, pid, "suggested" if row.get("suggest_id") == pid else "manual", actor, batch, valid_pid)
            if why:
                skipped.append(f"{code}：{why}")
            else:
                bound += 1
        summary = f"新 {created}、有變動 {changed}、綁定 {bound}"
        conn.execute("UPDATE legacy_import_batches SET summary = ? WHERE id = ?", (summary, batch))
    return {"batch_id": batch, "created": created, "changed": changed, "unchanged": len(parsed["rows"]) - created - changed,
            "bound": bound, "skipped": skipped}


def pm_bind(pm_code: str, project_id: int, actor: str) -> dict[str, Any]:
    """事後補綁：進度系統的專案之前匯過、當時費用系統還沒有對應專案。"""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM pm_projects WHERE pm_code = ?", (pm_code,)).fetchone():
            raise LookupError("找不到這個進度系統專案，請先匯入專案清單")
        valid = {p["id"] for p in _projects(conn).values() if p["status"] != "disabled"}
        why = _link(conn, pm_code, int(project_id), "manual", actor, None, valid)
        if why:
            raise LegacyImportError(why)
    return {"pm_code": pm_code, "project_id": project_id}


def pm_unlink(link_id: int, actor: str) -> dict[str, Any]:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM pm_links WHERE id = ?", (link_id,)).fetchone()
        if row is None:
            raise LookupError("找不到這個綁定（可能已經被解除）")
        cur = conn.execute("DELETE FROM pm_links WHERE id = ?", (link_id,))
        if cur.rowcount != 1:
            raise LookupError("找不到這個綁定（可能已經被解除）")
        store.write_audit_log(conn, "pm_links", link_id, "delete", dict(row), None, actor=actor)
    return {"id": link_id}


def pm_overview() -> dict[str, Any]:
    """每個費用系統專案綁了哪些進度專案（給專案清單顯示）＋還沒綁的＋最近幾次匯入。"""
    today = date.today()
    with store.connect() as conn:
        links = [dict(r) for r in conn.execute(
            "SELECT l.id, l.project_id, l.pm_code, l.link_basis, l.linked_by, l.linked_at, p.name, p.status,"
            " p.planned_start, p.planned_end, p.last_seen_at, pr.project_code, pr.project_name,"
            " pr.status AS project_status FROM pm_links l"
            " LEFT JOIN pm_projects p ON p.pm_code = l.pm_code LEFT JOIN projects pr ON pr.id = l.project_id"
            " ORDER BY pr.project_code, l.pm_code").fetchall()]
        unlinked = [dict(r) for r in conn.execute(
            "SELECT pm_code, name, status, planned_start, planned_end, last_seen_at FROM pm_projects"
            " WHERE pm_code NOT IN (SELECT pm_code FROM pm_links) ORDER BY pm_code").fetchall()]
        last = conn.execute("SELECT MAX(imported_at) t FROM legacy_import_batches WHERE kind = 'pm_projects'").fetchone()["t"]
    for x in links + unlinked:
        x["status_label"] = status_label(x.get("status") or "")
        x["status_hint"] = status_hint(x.get("status") or "")
        x["overdue_days"] = overdue_days(x.get("status") or "", x.get("planned_end") or "", today)
        seen = (x.get("last_seen_at") or "")[:10]
        try:
            x["stale_days"] = (today - date.fromisoformat(seen)).days if seen else None
        except ValueError:
            x["stale_days"] = None
        x["stale"] = x["stale_days"] is not None and x["stale_days"] > STALE_DAYS
    return {"links": links, "unlinked": unlinked, "batches": recent_batches("pm_projects"),
            "last_import_at": last, "stale_days_limit": STALE_DAYS}


# ── 2. 預算與費用主檔（115年預算範本／費用項目整合23／費用合約整合(舊)）──────

PAYMENT_HEADS = ({"核銷項目", "核銷金額"}, {"費用名稱", "付款金額"}, {"費用名稱", "已付款累計金額"})


def _year(v: Any, fallback: int | None) -> int | None:
    if v is None or v == "":
        return fallback
    m = re.search(r"\d+", _head(v))
    if not m:
        return fallback
    y = int(m.group())
    if 70 <= y <= 200:          # 民國年
        y += 1911
    return y if 2000 <= y <= 2100 else fallback


def _year_from_text(*texts: str) -> int | None:
    """「115年」「2026年」都認；只看第一個有年份的。"""
    for t in texts:
        t = unicodedata.normalize("NFKC", t or "")
        m = re.search(r"(?<!\d)(20\d{2})\s*年", t) or re.search(r"(?<!\d)(1\d{2})\s*年", t)
        if m:
            y = int(m.group(1))
            return y if y >= 2000 else y + 1911
    return None


def _note(parts: list[tuple[str, Any]], warns: list[str] | None = None, where: str = "") -> str:
    s = "；".join(f"{k}：{_text(v, 300)}" for k, v in parts if _text(v))
    if len(s) > 2000:
        if warns is not None:
            warns.append(f"{where}說明超過 2000 字，後面被截掉")
        s = s[:1999] + "…"
    return s


def _parse_budget_sheets(title: str, rows: list[list[Any]], filename: str) -> tuple[str, list[dict], list[str], list[str]] | None:
    """認得的預算工作表 → (種類說明, 預算列, 警告, 錯誤)；不認得回 None。"""
    warns: list[str] = []
    errs: list[str] = []
    out: list[dict[str, Any]] = []

    def amt(i: int, v: Any, label: str = "金額") -> int | None:
        try:
            return _amount(v)
        except LegacyImportError as e:
            errs.append(f"「{title}」第 {i} 列{label}：{e}")
            return None

    # (a) 115年預算範本：資訊需求＋軟體預算／硬體預算＋小計，可能兩列表頭
    f = _find_header(rows, {"資訊需求", "小計"})
    if f and ("軟體預算" in f[1] or "硬體預算" in f[1]):
        hi, heads = f
        sub = [_head(c) for c in rows[hi + 1]] if hi + 1 < len(rows) else []
        has_sub = any("資本化" in s or "費用化" in s for s in sub)
        js, jh = _col(heads, "軟體預算"), _col(heads, "硬體預算")
        part_cols: dict[str, int | None] = {}
        for label, j in (("軟體", js), ("硬體", jh)):
            for k, word in ((0, "資本化"), (1, "費用化")):
                jj = j + k if j is not None else None
                ok = jj is not None and has_sub and jj < len(sub) and word in sub[jj]
                part_cols[f"{label}{word}"] = jj if ok else None
        if has_sub and any(v is None for v in part_cols.values()):
            warns.append(f"「{title}」軟硬體的資本化／費用化欄位跟範本不一樣，拆項先不記，只記小計")
        year_parts = [title] + [h for h in heads + sub if h]
        year = _year_from_text(*year_parts) or _year_from_text(filename)
        fy = _year_from_text(filename)
        if year is None:
            warns.append(f"「{title}」看不出是哪一年的預算（工作表名、表頭或檔名要有「115年」或「2026年」這類字樣），先跳過")
            return ("資本支出範本", [], warns, errs)
        if fy and fy != year:
            warns.append(f"「{title}」檔名寫 {fy - 1911} 年、工作表寫 {year - 1911} 年，以工作表為準，請確認")
        c = {k: _col(heads, k) for k in ("類別", "區分", "單位名稱", "專案編號", "資訊需求", "預期效益", "負責窗口", "小計")}
        c["計畫"] = _col(heads, "執行計劃", "執行計畫", start=True)
        c["法規"] = _col(heads, "配合主管機關或法規")
        c["分攤"] = _col(heads, "敘明該筆預算支出", start=True)
        file_total = None
        expensed = 0
        for i, r in enumerate(rows[hi + (2 if has_sub else 1):], start=hi + (3 if has_sub else 2)):
            name = _text(_cell(r, c["資訊需求"]), 300)
            labels = (_cell(r, c["類別"]), _cell(r, c["區分"]), _cell(r, c["單位名稱"]), _cell(r, c["資訊需求"]))
            if _is_total(*labels) or (not name and not _text(_cell(r, c["類別"])) and not _text(_cell(r, c["單位名稱"]))):
                try:
                    t = _amount(_cell(r, c["小計"]))
                except LegacyImportError:
                    t = None
                if t:
                    file_total = t           # 表底的合計列
                continue
            if not name:
                continue
            total = amt(i, _cell(r, c["小計"]), "小計")
            parts = {k: amt(i, _cell(r, j), k) if j is not None else None for k, j in part_cols.items()}
            psum = sum(v or 0 for v in parts.values())
            if total is None:
                total = psum
            elif psum and psum != total:
                warns.append(f"「{title}」第 {i} 列（{name[:20]}）：軟硬體拆項加起來 {psum:,}，跟小計 {total:,} 不一樣，以小計為準")
            expensed += (parts.get("軟體費用化") or 0) + (parts.get("硬體費用化") or 0)
            unit = _text(_cell(r, c["單位名稱"]), 100)
            out.append({
                "sheet": title, "row": i, "kind": "capex", "fiscal_year": year, "source_sheet": "資本支出範本",
                "category": _text(_cell(r, c["類別"]), 50), "unit_name": unit, "fill_dept": unit,
                "expense_detail": name, "estimator": _text(_cell(r, c["負責窗口"]), 50), "amount": total,
                "note": _note([("區分", _cell(r, c["區分"])), ("專案編號", _cell(r, c["專案編號"])),
                               ("預期效益", _cell(r, c["預期效益"])), ("執行計劃", _cell(r, c["計畫"])),
                               ("配合法規", _cell(r, c["法規"]))] + list(parts.items())
                              + [("分攤說明", _cell(r, c["分攤"]))], warns, f"「{title}」第 {i} 列"),
            })
        got = sum(b["amount"] for b in out)
        if file_total is not None and file_total != got:
            warns.append(f"TOTAL_MISMATCH「{title}」表底合計 {file_total:,} 元，逐列加總 {got:,} 元，差 {file_total - got:,} 元，請確認有沒有漏列")
        if expensed:
            warns.append(f"「{title}」裡有 {expensed:,} 元是「費用化」，整筆照小計記成資本支出預算；"
                         "如果同一筆也列在費用預算表，請不要兩邊都算")
        return ("資本支出範本", out, warns, errs)
    # (b) 預算編列(費用)：年度／主分類／子分類／費用名稱／預算金額
    f = _find_header(rows, {"年度", "主分類", "費用名稱", "預算金額"})
    if f:
        hi, heads = f
        c = {k: _col(heads, k) for k in ("年度", "主分類", "子分類", "費用名稱", "組別", "負責人", "預算金額")}
        jd = _col(heads, "差異", start=True)
        for i, r in enumerate(rows[hi + 1:], start=hi + 2):
            name = _text(_cell(r, c["費用名稱"]), 300)
            if not name or _is_total(_cell(r, c["年度"]), _cell(r, c["主分類"]), _cell(r, c["子分類"]), name):
                continue
            a = amt(i, _cell(r, c["預算金額"]))
            if a is None:
                if not any(e.startswith(f"「{title}」第 {i} 列") for e in errs):
                    warns.append(f"「{title}」第 {i} 列（{name[:20]}）：預算金額空白，記 0 元（如果原本是公式，請用 Excel 開啟後存檔再上傳）")
                a = 0
            year = _year(_cell(r, c["年度"]), None)
            if year is None:
                warns.append(f"「{title}」第 {i} 列：年度看不懂，跳過")
                continue
            grp = _text(_cell(r, c["組別"]), 100)
            out.append({"sheet": title, "row": i, "kind": "expense", "fiscal_year": year, "source_sheet": "預算編列（費用）",
                        "category": _text(_cell(r, c["主分類"]), 50), "unit_name": "", "team_name": grp, "fill_dept": "",
                        "expense_detail": name, "estimator": _text(_cell(r, c["負責人"]), 50), "amount": a,
                        "note": _note([("子分類", _cell(r, c["子分類"])), ("年度差異", _cell(r, jd))])})
        return ("預算編列（費用）", out, warns, errs)
    # (c) 預算編列(資本)：年度／類別／資訊需求／預算金額＋軟硬體資本化／費用化
    f = _find_header(rows, {"年度", "類別", "資訊需求", "預算金額"})
    if f:
        hi, heads = f
        c = {k: _col(heads, k) for k in ("年度", "類別", "項目屬性", "資訊需求", "負責窗口", "組別", "預算金額",
                                         "軟體資本化", "軟體費用化", "硬體資本化", "硬體費用化", "日期", "備註")}
        for i, r in enumerate(rows[hi + 1:], start=hi + 2):
            name = _text(_cell(r, c["資訊需求"]), 300)
            if not name or _is_total(_cell(r, c["年度"]), _cell(r, c["類別"]), name):
                continue
            a = amt(i, _cell(r, c["預算金額"]))
            if a is None:
                if not any(e.startswith(f"「{title}」第 {i} 列") for e in errs):
                    warns.append(f"「{title}」第 {i} 列（{name[:20]}）：預算金額空白，記 0 元（如果原本是公式，請用 Excel 開啟後存檔再上傳）")
                a = 0
            year = _year(_cell(r, c["年度"]), None)
            if year is None:
                warns.append(f"「{title}」第 {i} 列：年度看不懂，跳過")
                continue
            grp = _text(_cell(r, c["組別"]), 100)
            out.append({"sheet": title, "row": i, "kind": "capex", "fiscal_year": year, "source_sheet": "預算編列（資本）",
                        "category": _text(_cell(r, c["類別"]), 50), "unit_name": "", "team_name": grp, "fill_dept": "",
                        "expense_detail": name, "estimator": _text(_cell(r, c["負責窗口"]), 50), "amount": a,
                        "note": _note([("項目屬性", _cell(r, c["項目屬性"])),
                                       ("軟體資本化", _cell(r, c["軟體資本化"])), ("軟體費用化", _cell(r, c["軟體費用化"])),
                                       ("硬體資本化", _cell(r, c["硬體資本化"])), ("硬體費用化", _cell(r, c["硬體費用化"])),
                                       ("日期", _date(_cell(r, c["日期"])) or _cell(r, c["日期"])),
                                       ("備註", _cell(r, c["備註"]))])})
        return ("預算編列（資本）", out, warns, errs)
    return None


def _tax_id(v: Any) -> tuple[str, str]:
    """統編 → (統編, 原文若不合格)。Excel 會把開頭的 0 吃掉，7 碼以下補回 8 碼。"""
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", _text(v, 30)))
    if not t or t in ("-", "無", "N/A", "NA") or set(t) == {"0"}:
        return "", ""
    if t.isascii() and t.isdigit() and 6 <= len(t) <= 8:
        return t.zfill(8), ""
    return "", t


def _parse_cost_items(title: str, rows: list[list[Any]]) -> tuple[list[dict], list[str]] | None:
    f = _find_header(rows, {"費用項目代碼", "費用項目名稱"})
    if not f:
        return None
    hi, heads = f
    keys = ("費用項目代碼", "費用項目名稱", "廠商", "統編", "是否為專案費", "是否為維護費", "是否為電信費",
            "金控/跨子公司合作", "預算內/預算外", "標的分類", "是否新採購/加購", "付款方式", "合約總金額",
            "合約起日", "合約迄日", "組別", "負責窗口", "合約狀態", "備註")
    c = {k: _col(heads, k) for k in keys}
    out, warns = [], []
    for i, r in enumerate(rows[hi + 1:], start=hi + 2):
        code, name = _text(_cell(r, c["費用項目代碼"]), 40), _text(_cell(r, c["費用項目名稱"]), 300)
        if not name or _is_total(code, name):
            continue
        raw_amt = _cell(r, c["合約總金額"])
        try:
            amt = _amount(raw_amt)
        except LegacyImportError as e:
            amt = None
            if _text(raw_amt) not in ("無合約", "-", "無"):
                warns.append(f"「{title}」第 {i} 列（{name[:20]}）合約總金額：{e}，金額先不記")
        tax, bad_tax = _tax_id(_cell(r, c["統編"]))
        if bad_tax:
            warns.append(f"「{title}」第 {i} 列（{name[:20]}）：統編「{bad_tax}」格式不對，先記在備註")
        start, end = _date(_cell(r, c["合約起日"])), _date(_cell(r, c["合約迄日"]))
        if start and end and end < start:
            warns.append(f"「{title}」第 {i} 列（{name[:20]}）：合約迄日早於起日，照原檔匯入，請事後確認")
        status_txt = _text(_cell(r, c["合約狀態"]), 50)
        notes = [(k, _cell(r, c[k])) for k in ("是否為專案費", "是否為維護費", "是否為電信費", "金控/跨子公司合作",
                                               "預算內/預算外", "標的分類", "是否新採購/加購", "合約狀態", "備註")]
        if bad_tax:
            notes.append(("統編原文", bad_tax))
        if amt is None and _text(raw_amt):
            notes.append(("合約總金額", raw_amt))
        for k in ("合約起日", "合約迄日"):
            v = _cell(r, c[k])
            if _text(v) and not _date(v):
                notes.append((k, v))
        out.append({"sheet": title, "row": i, "cost_item_code": code, "contract_name": name,
                    "vendor_name": _text(_cell(r, c["廠商"]), 200).replace("\n", " "), "vendor_tax_id": tax,
                    "payment_method": _text(_cell(r, c["付款方式"]), 20), "amount": amt,
                    "start_date": start, "end_date": end, "group_name": _text(_cell(r, c["組別"]), 50),
                    "owner": _text(_cell(r, c["負責窗口"]), 50),
                    "status": "closed" if any(w in status_txt for w in CONTRACT_CLOSED_WORDS) else "active",
                    "note": _note(notes, warns, f"「{title}」第 {i} 列")})
    return out, warns


def _payment_sheet(rows: list[list[Any]]) -> tuple[int, int] | None:
    """付款紀錄類工作表 → (筆數, 金額合計)；不是回 None。用表頭認，不靠工作表名。"""
    for must in PAYMENT_HEADS:
        f = _find_header(rows, must)
        if f:
            hi, heads = f
            ja = _col(heads, "核銷金額", "付款金額", "已付款累計金額")
            jn = _col(heads, "核銷項目", "費用名稱")
            n = s = 0
            for r in rows[hi + 1:]:
                if not _text(_cell(r, jn)).strip("\n"):
                    continue
                try:
                    a = _amount(_cell(r, ja)) or 0
                except LegacyImportError:
                    a = 0
                if a:
                    n += 1
                    s += a
            return n, s
    return None


def parse_book(data: bytes, filename: str = "") -> dict[str, Any]:
    sheets = _sheets(data, "Excel 檔")
    budgets, contracts, warnings, errors, sheet_info = [], [], [], [], []
    for sh in sheets:
        title, state, rows = sh["title"], sh["state"], sh["rows"]
        info = {"sheet": title, "state": state, "use": "", "count": None, "amount": None, "skip_reason": ""}
        sheet_info.append(info)
        if state != "visible":
            info["skip_reason"] = "隱藏的工作表，不匯（常是備份或舊版）"
            continue
        got = _parse_budget_sheets(title, rows, filename)
        if got is not None:
            label, recs, w, e = got
            budgets.extend(recs)
            warnings.extend(w)
            errors.extend(e)
            info.update(use=label, count=len(recs), amount=sum(b["amount"] for b in recs))
        else:
            ci = _parse_cost_items(title, rows)
            if ci is not None:
                contracts.extend(ci[0])
                warnings.extend(ci[1])
                info.update(use="合約（費用項目主檔）", count=len(ci[0]))
            else:
                pay = _payment_sheet(rows)
                if pay:
                    info.update(count=pay[0], amount=pay[1],
                                skip_reason="付款／核銷紀錄：系統裡的請款已經在登錄，再匯一次同一筆錢會算兩次，所以不匯（數字只給你對照）")
                else:
                    info["skip_reason"] = "不是預算或合約清單，不匯"
                continue
        if sh["truncated"]:
            errors.append(f"「{title}」超過 {MAX_SCAN_ROWS} 列，後面沒讀完；請把資料拆成兩份再匯")
        if sh["wide"]:
            warnings.append(f"「{title}」第 {MAX_SCAN_COLS} 欄之後還有資料，那些欄沒有讀")
    if not (budgets or contracts):
        errors.append("這份檔裡找不到預算或費用項目主檔工作表（要有「預算金額」或「費用項目代碼」欄）")
    # 識別鍵：來源表＋年度＋單位＋名稱；同鍵再出現 → 加「第幾次出現」，不用列號（插一列就會變）
    seen: dict[str, tuple[str, int]] = {}
    occ: dict[str, int] = {}
    for b in budgets:
        b.setdefault("team_name", "")
        base = f"{b['source_sheet']}|{b['fiscal_year']}|{_norm((b['unit_name'] or '').strip() or b.get('team_name', ''))}|{_norm(b['expense_detail'])}"
        occ[base] = occ.get(base, 0) + 1
        key = base if occ[base] == 1 else f"{base}#{occ[base]}"
        if occ[base] > 1:
            ps, pr = seen[base]
            warnings.append(f"「{b['sheet']}」第 {b['row']} 列跟「{ps}」第 {pr} 列是同一年、同單位、同名稱，分開成兩筆"
                            "（依出現順序對應；兩列順序對調的話請檢查金額）")
        else:
            seen[base] = (b["sheet"], b["row"])
        b["source_key"] = hashlib.sha256(key.encode()).hexdigest()[:24]
    mismatch = [w[len("TOTAL_MISMATCH"):] for w in warnings if w.startswith("TOTAL_MISMATCH")]
    warnings = [w for w in warnings if not w.startswith("TOTAL_MISMATCH")]
    seen_c: dict[str, int] = {}
    for c in contracts:
        k = c["cost_item_code"].upper()
        if k and k in seen_c:
            errors.append(f"費用項目代碼 {c['cost_item_code']} 在第 {seen_c[k]} 列和第 {c['row']} 列重複")
        elif k:
            seen_c[k] = c["row"]
    return {"budgets": budgets, "contracts": contracts, "warnings": warnings, "errors": errors, "sheets": sheet_info,
            "total_mismatch": mismatch}


BUDGET_FIELDS = ("category", "unit_name", "team_name", "fill_dept", "expense_detail", "estimator", "amount", "fiscal_year", "note")
BUDGET_LABEL = {"category": "類別", "unit_name": "單位", "team_name": "組別", "fill_dept": "填寫部門", "expense_detail": "名稱",
                "estimator": "負責人", "amount": "金額", "fiscal_year": "年度", "note": "說明"}
CONTRACT_FIELDS = ("vendor_name", "vendor_tax_id", "payment_method", "amount", "start_date", "end_date",
                   "group_name", "owner", "note", "status")
CONTRACT_LABEL = {"vendor_name": "廠商", "vendor_tax_id": "統編", "payment_method": "付款方式", "amount": "金額",
                  "start_date": "起日", "end_date": "迄日", "group_name": "組別", "owner": "負責人", "note": "說明",
                  "status": "狀態"}


def _note_diff(old: str, new: str) -> str:
    def parts(s):
        out = {}
        for p in (s or "").split("；"):
            k, _, v = p.partition("：")
            if k:
                out[k] = v
        return out
    a, b = parts(old), parts(new)
    ch = [f"{k}：{a.get(k, '（空）')[:20]} → {b.get(k, '（空）')[:20]}" for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    return "；".join(ch[:5]) + ("…" if len(ch) > 5 else "")


def _same(field: str, old: Any, new: Any) -> bool:
    if field == "amount":
        try:
            return Decimal(str(old or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP) == Decimal(int(new or 0))
        except InvalidOperation:
            return False
    return str(old if old is not None else "") == str(new if new is not None else "")


def _overlap(a1: str, a2: str, b1: str, b2: str) -> bool:
    """兩段期間有沒有重疊；任何一邊沒有日期當作會重疊（無法判斷就不擋）。"""
    if not (a1 or a2) or not (b1 or b2):
        return True
    a1, a2 = a1 or "0000-01-01", a2 or "9999-12-31"
    b1, b2 = b1 or "0000-01-01", b2 or "9999-12-31"
    return a1 <= b2 and b1 <= a2


def _book_build(conn, parsed: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    cases = [dict(r) for r in conn.execute(
        "SELECT id, case_code, title, fiscal_year FROM cases WHERE status NOT IN ('merged','disabled','rejected')").fetchall()]
    case_by_norm: dict[str, list[dict[str, Any]]] = {}
    for cs in cases:
        case_by_norm.setdefault(_norm(cs["title"]), []).append(cs)

    def case_for(name: str, year: Any = None) -> dict[str, Any] | None:
        hit = case_by_norm.get(_norm(name), [])
        if year is not None:
            hit = [h for h in hit if not h.get("fiscal_year") or str(h["fiscal_year"]) == str(year)]
        return {"id": hit[0]["id"], "code": hit[0]["case_code"], "title": hit[0]["title"]} if len(hit) == 1 else None

    all_b = [dict(r) for r in conn.execute("SELECT * FROM budgets").fetchall()]
    exist_b = {b["source_key"]: b for b in all_b if b.get("source_key")}
    plain_b: dict[tuple[str, str], list[dict[str, Any]]] = {}     # 舊功能或手動建的預算（沒有來源鍵）
    for b in all_b:
        if not b.get("source_key") and b.get("status") != "disabled":
            plain_b.setdefault((str(b.get("fiscal_year") or ""), _norm(b.get("expense_detail") or b.get("budget_code"))), []).append(b)
    used_by_case = {r["case_id"]: r["used"] or 0 for r in conn.execute(
        "SELECT m.case_id, SUM(s.claim_amount) used FROM expense_settlements s"
        " JOIN expense_masters m ON m.id = s.expense_id WHERE m.case_id IS NOT NULL GROUP BY m.case_id").fetchall()}
    b_rows = []
    for no, b in enumerate(parsed["budgets"], start=1):
        old = exist_b.get(b["source_key"])
        diffs, change = [], "new"
        if old and old.get("status") == "disabled":
            change = "disabled"
        elif old:
            for k in BUDGET_FIELDS:
                if not _same(k, old.get(k), b.get(k)):
                    diffs.append(f"說明：{_note_diff(old.get('note') or '', b.get('note') or '')}" if k == "note"
                                 else f"{BUDGET_LABEL[k]}：{old.get(k) if old.get(k) not in (None, '') else '（空）'} → {b.get(k)}")
            change = "changed" if diffs else "unchanged"
            if change == "changed" and int(b["amount"] or 0) < float(old.get("amount") or 0):
                used = used_by_case.get(old.get("case_id"), 0)
                if old.get("case_id") and int(b["amount"] or 0) < used:
                    warnings.append(f"預算 {old['budget_code']}（{b['expense_detail'][:20]}）新金額 {int(b['amount']):,} 元，"
                                    f"比這個案件已請款的 {int(used):,} 元還少，請確認")
                else:
                    warnings.append(f"預算 {old['budget_code']}（{b['expense_detail'][:20]}）金額從 {float(old['amount'] or 0):,.0f} 減為 {int(b['amount']):,} 元")
        dup = plain_b.get((str(b["fiscal_year"]), _norm(b["expense_detail"])), []) if change == "new" else []
        b_rows.append({**b, "no": no, "id": old["id"] if old else None, "change": change, "diffs": diffs,
                       "possible_dup": [{"id": d["id"], "budget_code": d["budget_code"], "amount": d["amount"]} for d in dup],
                       "case": case_for(b["expense_detail"], b["fiscal_year"]) if change == "new" else None})
    n_dup = sum(1 for r in b_rows if r["possible_dup"])
    if n_dup:
        warnings.append(f"有 {n_dup} 筆預算，系統裡已經有同年度、同名稱的預算（之前手動建的或用舊匯入功能匯的），"
                        "這次會再新增一筆，總額可能重複；請在「預算・可能重複」看清楚，不要的請先排除")
    # 同一年度的資本預算同時有兩種來源表 → 可能重複計算
    srcs: dict[tuple[str, str], set[str]] = {}
    for b in [x for x in all_b if x.get("source_key") and x.get("status") != "disabled"] + parsed["budgets"]:
        srcs.setdefault((str(b.get("fiscal_year")), b.get("budget_kind") or b.get("kind") or ""), set()).add(b.get("source_sheet") or "")
    for (y, kind), ss in sorted(srcs.items()):
        ss.discard("")
        if kind == "capex" and len(ss) > 1:
            warnings.append(f"{y} 年的資本預算同時來自「{'、'.join(sorted(ss))}」，兩份如果是同一批預算會重複計算；"
                            "同一年請只用一種表")
    scope = {(b["source_sheet"], str(b["fiscal_year"])) for b in parsed["budgets"]}
    keys = {b["source_key"] for b in parsed["budgets"]}
    missing = [{"id": o["id"], "budget_code": o["budget_code"], "expense_detail": o["expense_detail"],
                "unit_name": o["unit_name"], "team_name": o.get("team_name") or "",
                "amount": o["amount"], "fiscal_year": o["fiscal_year"]}
               for o in exist_b.values()
               if o["source_key"] not in keys and (o.get("source_sheet") or "", str(o.get("fiscal_year"))) in scope
               and o.get("status") != "disabled"]

    contracts = [dict(r) for r in conn.execute("SELECT * FROM contracts").fetchall()]
    by_cost = {c["cost_item_code"].upper(): c for c in contracts if c.get("cost_item_code")}
    c_rows = []
    for no, c in enumerate(parsed["contracts"], start=1):
        hit = by_cost.get(c["cost_item_code"].upper()) if c["cost_item_code"] else None
        action, target, why, diffs = "new", None, "", []
        if hit and hit.get("status") == "disabled":
            action, target, why = "skip", hit, "對到的合約已停用，沒有動；要恢復請先到合約清單啟用"
        elif hit:
            target = hit
            for k in CONTRACT_FIELDS:
                v = c.get(k)
                if v in (None, "") or (k == "status" and hit.get("status") == "closed"):
                    continue                     # 檔案沒值不覆蓋；系統已關閉的不會被改回進行中
                if not _same(k, hit.get(k), v):
                    diffs.append(f"說明：{_note_diff(hit.get(k) or '', v)}" if k == "note"
                                 else f"{CONTRACT_LABEL[k]}：{hit.get(k) if hit.get(k) not in (None, '') else '（空）'} → {v}")
            action = "update" if diffs else "unchanged"
        else:
            same = [x for x in contracts if _norm(x["contract_name"]) == _norm(c["contract_name"])
                    and x.get("status") != "disabled"]
            if c["vendor_tax_id"]:
                same = [x for x in same if not x.get("vendor_tax_id") or x["vendor_tax_id"] == c["vendor_tax_id"]]
            free = [x for x in same if not x.get("cost_item_code")]
            if len(free) == 1 and _overlap(free[0].get("start_date") or "", free[0].get("end_date") or "",
                                            c["start_date"], c["end_date"]):
                action, target, why = "merge", free[0], "同名合約、期間重疊，只補空白欄位"
                diffs = [f"{CONTRACT_LABEL[k]}：（空）→ {c[k]}" for k in CONTRACT_FIELDS
                         if k != "status" and c.get(k) not in (None, "") and not free[0].get(k)]
            elif len(free) == 1:
                why = "系統有同名合約，但期間不重疊（可能是續約），建成新的一份"
            elif len(free) > 1:
                action, why = "skip", f"系統裡有 {len(free)} 份同名合約，請到合約清單手動處理"
            elif same:
                why = "系統有同名合約，但已有別的費用項目代碼，建成新的一份；如果其實是同一份，請到合約清單合併"
        c_rows.append({**c, "no": no, "action": action, "why": why, "diffs": diffs,
                       "case": case_for(c["contract_name"]) if action == "new" else None,
                       "target": {"id": target["id"], "contract_code": target["contract_code"],
                                  "contract_name": target["contract_name"]} if target else None})
    # 同一份檔裡兩列要寫到同一份既有合約 → 兩列都跳過（不然後一列會蓋掉前一列）
    claimed: dict[int, list[dict[str, Any]]] = {}
    for r in c_rows:
        if r["target"] and r["action"] in ("update", "merge", "unchanged"):
            claimed.setdefault(r["target"]["id"], []).append(r)
    for tid, rs in claimed.items():
        if len(rs) > 1:
            for r in rs:
                r["action"], r["why"] = "skip", f"這份檔有 {len(rs)} 列對到同一份合約 {r['target']['contract_code']}，請手動處理"
    counts = {
        "budget_new": sum(r["change"] == "new" for r in b_rows),
        "budget_changed": sum(r["change"] == "changed" for r in b_rows),
        "budget_unchanged": sum(r["change"] == "unchanged" for r in b_rows),
        "budget_dup": n_dup,
        "budget_disabled": sum(r["change"] == "disabled" for r in b_rows),
        "budget_missing": len(missing),
        "contract_new": sum(r["action"] == "new" for r in c_rows),
        "contract_update": sum(r["action"] == "update" for r in c_rows),
        "contract_merge": sum(r["action"] == "merge" for r in c_rows),
        "contract_unchanged": sum(r["action"] == "unchanged" for r in c_rows),
        "contract_skip": sum(r["action"] == "skip" for r in c_rows),
    }
    plan = _plan_hash([[r["source_key"], r["change"], r["id"], r["amount"], r["diffs"],
                        (r["case"] or {}).get("id")] for r in b_rows]
                      + [[r["cost_item_code"], r["action"], (r["target"] or {}).get("id"), r["diffs"],
                          (r["case"] or {}).get("id")] for r in c_rows])
    subtotal: dict[str, dict[str, Any]] = {}
    for b in parsed["budgets"]:
        k = f"{b['fiscal_year']}|{b['kind']}"
        s = subtotal.setdefault(k, {"fiscal_year": b["fiscal_year"], "kind": b["kind"], "count": 0, "amount": 0})
        s["count"] += 1
        s["amount"] += b["amount"]
    return {"budgets": b_rows, "contracts": c_rows, "missing_budgets": missing, "counts": counts,
            "warnings": warnings, "plan": plan, "subtotals": sorted(subtotal.values(), key=lambda s: (s["fiscal_year"], s["kind"]))}


def book_preview(data: bytes, filename: str) -> dict[str, Any]:
    parsed = parse_book(data, filename)
    sha = _sha(data)
    with store.connect() as conn:
        built = _book_build(conn, parsed)
        dup = _dup_import(conn, "budget_book", sha)
    return {**built, "errors": parsed["errors"], "warnings": parsed["warnings"] + built["warnings"],
            "total_mismatch": parsed["total_mismatch"],
            "sheets": parsed["sheets"], "sha256": sha, "duplicate": dup, "can_commit": not parsed["errors"],
            "batches": recent_batches("budget_book")}


def _budget_code_seq(conn) -> dict[str, int]:
    seq: dict[str, int] = {}
    for r in conn.execute("SELECT budget_code FROM budgets WHERE budget_code LIKE 'BL%'").fetchall():
        m = re.fullmatch(r"(BL\d{4}[CE])(\d+)", r["budget_code"] or "")
        if m:
            seq[m.group(1)] = max(seq.get(m.group(1), 0), int(m.group(2)))
    return seq


def book_commit(data: bytes, filename: str, actor: str, plan: str, allow_duplicate: bool = False,
                skip_dup_budgets: bool = False, accept_total_mismatch: bool = False) -> dict[str, Any]:
    parsed = parse_book(data, filename)
    if parsed["errors"]:
        raise LegacyImportError("檔案還有錯誤，請先看預覽：" + "；".join(parsed["errors"][:3]))
    if parsed["total_mismatch"] and not accept_total_mismatch:
        raise LegacyImportError("表底合計跟逐列加總對不上；確認沒有漏列，請勾選「我確認合計差額沒問題」")
    if not plan:
        raise LegacyImportError("請先按「預覽」再確認匯入")
    sha = _sha(data)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _dup_import(conn, "budget_book", sha) and not allow_duplicate:
            raise LegacyImportError("這份檔案之前已經匯入過；確定要再匯一次，請勾選「我確定要重新匯入」")
        built = _book_build(conn, parsed)
        if built["plan"] != plan:
            raise LegacyImportError("預覽之後資料有變動（可能別人剛匯入或改了預算、合約），請重新按「預覽」再確認")
        batch = _log_batch(conn, "budget_book", filename, sha, actor)
        src = f"{filename}#{batch}"
        seq = _budget_code_seq(conn)
        b_new = b_upd = b_skip = 0
        for b in built["budgets"]:
            fields = {k: b[k] for k in BUDGET_FIELDS}
            fields["fiscal_year"] = str(fields["fiscal_year"])
            if b["change"] in ("unchanged", "disabled"):
                continue
            if b["change"] == "changed":
                before = store.get_row(conn, "budgets", b["id"])
                sets = ", ".join(f"{k} = ?" for k in fields)
                conn.execute(f"UPDATE budgets SET {sets}, source_file = ?, source_sheet = ?, budget_kind = ? WHERE id = ?",
                             [*fields.values(), src, b["source_sheet"], b["kind"], b["id"]])
                store.write_audit_log(conn, "budgets", b["id"], "import-update", before,
                                      store.get_row(conn, "budgets", b["id"]), actor=actor)
                b_upd += 1
                continue
            if b["possible_dup"] and skip_dup_budgets:
                b_skip += 1
                continue
            prefix = f"BL{b['fiscal_year']}{'C' if b['kind'] == 'capex' else 'E'}"
            seq[prefix] = seq.get(prefix, 0) + 1
            fields.update({"budget_code": f"{prefix}{seq[prefix]:03d}", "status": "active",
                           "source_key": b["source_key"], "source_file": src,
                           "budget_kind": b["kind"], "source_sheet": b["source_sheet"],
                           "case_id": (b["case"] or {}).get("id")})
            cols = ", ".join(fields)
            cur = conn.execute(f"INSERT INTO budgets ({cols}) VALUES ({', '.join('?' * len(fields))})", list(fields.values()))
            store.write_audit_log(conn, "budgets", cur.lastrowid, "import", None,
                                  {**store.get_row(conn, "budgets", cur.lastrowid), "import_source": src}, actor=actor)
            b_new += 1
        c_new = c_upd = 0
        for c in built["contracts"]:
            if c["action"] in ("skip", "unchanged"):
                continue
            if c["action"] in ("update", "merge"):
                cid = c["target"]["id"]
                before = store.get_row(conn, "contracts", cid)
                vals = {}
                for k in CONTRACT_FIELDS:
                    v = c.get(k)
                    if v in (None, ""):
                        continue                 # 檔案沒值：不覆蓋
                    if c["action"] == "merge" and (before.get(k) not in (None, "", 0) or k == "status"):
                        continue                 # 同名合併：只補空白欄位
                    if k == "status" and before.get("status") == "closed":
                        continue
                    vals[k] = v
                if c["cost_item_code"]:
                    vals["cost_item_code"] = c["cost_item_code"]
                if not vals:
                    continue
                sets = ", ".join(f"{k} = ?" for k in vals)
                conn.execute(f"UPDATE contracts SET {sets} WHERE id = ?", [*vals.values(), cid])
                after = store.get_row(conn, "contracts", cid)
                if dict(after) != dict(before):
                    store.write_audit_log(conn, "contracts", cid, "import-update", before, after, actor=actor)
                    c_upd += 1
                continue
            fields = {k: c[k] for k in ("contract_name", "vendor_name", "vendor_tax_id", "payment_method",
                                        "start_date", "end_date", "group_name", "owner", "note", "status")}
            fields.update({"amount": c["amount"] or 0, "cost_item_code": c["cost_item_code"],
                           "source_file": src, "source_row": int(c["row"]), "case_id": (c["case"] or {}).get("id")})
            fields.update(store.next_contract_system_code(conn, fields))
            fields["contract_code"] = fields["system_code"]     # 跟手動新增一樣：還沒取號就用系統識別碼暫代
            cols = ", ".join(fields)
            cur = conn.execute(f"INSERT INTO contracts ({cols}) VALUES ({', '.join('?' * len(fields))})", list(fields.values()))
            store.write_audit_log(conn, "contracts", cur.lastrowid, "import", None,
                                  {**store.get_row(conn, "contracts", cur.lastrowid), "import_source": src}, actor=actor)
            c_new += 1
        summary = f"預算新增 {b_new}、更新 {b_upd}" + (f"、略過可能重複 {b_skip}" if b_skip else "") + f"；合約新增 {c_new}、更新 {c_upd}"
        conn.execute("UPDATE legacy_import_batches SET summary = ? WHERE id = ?", (summary, batch))
    return {"batch_id": batch, "budget_created": b_new, "budget_updated": b_upd, "budget_skipped": b_skip,
            "contract_created": c_new, "contract_updated": c_upd, "summary": summary}
