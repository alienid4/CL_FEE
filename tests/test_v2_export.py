"""V2 S7：原格式 Excel 匯出。驗收案例 16：只產新檔、公式欄保留、重算結果跟系統一致。

公式重算用 LibreOffice（headless 轉檔會重算並存下計算值）；沒裝 LibreOffice 的電腦跳過重算那幾個測試。
"""
import io
import shutil
import sqlite3
import subprocess
from pathlib import Path

import openpyxl
import pytest

V = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲廠商", "vendor_tax_id": "12345678"}
SOFFICE = shutil.which("soffice") or next((p for p in [r"C:\Program Files\LibreOffice\program\soffice.exe"]
                                           if Path(p).exists()), None)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "exp.db"))
    from app import store
    store.initialize_database()
    c = sqlite3.connect(tmp_path / "exp.db")
    c.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
    c.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
    for uid, code, name in [(101, "8101", "甲單位"), (102, "8009", "乙單位"), (103, "8204", "丙單位")]:
        c.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, name))
    for sid, amt in [(11, 20000), (21, 10000), (22, 20000)]:
        c.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no,"
                  " vendor_name) VALUES (?, 1, 1, ?, ?, ?, '甲廠商')", (sid, sid, amt, f"INV-{sid}"))
    c.commit()
    c.close()
    from app import v2_batches as bt
    from app import v2_export as ex
    from app import v2_reimbursement as rm
    return bt, rm, ex, tmp_path


def _form(rm, lines, deductions=None, header=None):
    f = rm.create_draft(74, header or {"apply_dept": "資訊架構部", "apply_date": "2026-11-26", "payment_method": "transfer"},
                        lines, [{**V, **(deductions or {})}], "ap04")
    return rm.submit(f["id"], "ap04")["id"]


def _batch(bt, items, basis, units):
    b = bt.create_draft(74, 1, items, basis, units, actor="ap04")
    return bt.lock(b["id"], "ap04")


def _recalc(data: bytes, tmp: Path) -> openpyxl.Workbook:
    src = tmp / "in.xlsx"
    src.write_bytes(data)
    out = tmp / "out"
    out.mkdir(exist_ok=True)
    profile = (tmp / "lo_profile").resolve().as_uri()          # 獨立設定檔，避免平行測試互鎖
    subprocess.run([SOFFICE, f"-env:UserInstallation={profile}", "--headless", "--calc", "--convert-to", "xlsx",
                    "--outdir", str(out), str(src)], check=True, capture_output=True, timeout=180)
    return openpyxl.load_workbook(out / "in.xlsx", data_only=True)


def test_form_layout_and_formulas_kept(env):
    bt, rm, ex, tmp = env
    fid = _form(rm, [{"settlement_id": 11, "item_name": "機房維護費第2期", "amount": 20000, "cost_target_type": "dept",
                      "unit_master_id": 101, "dept_name": "資訊架構部", **V}],
                {"tax_withheld": 1000, "nhi_withheld": 200, "advance_offset": 300})
    data, info = ex.build_workbook(fid)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb["費用核銷申請單"]
    assert ws["F10"].value == "=SUM(F5,F6,F7,F8,F9)" and ws["F14"].value == "=F10-F11-F12-F13"
    assert (ws["B5"].value, ws["C5"].value, ws["E5"].value, ws["F5"].value, ws["G5"].value, ws["H5"].value) == \
        (1, "機房維護費第2期", "資訊架構部", 20000, "甲廠商", "12345678")
    assert (ws["F11"].value, ws["F12"].value, ws["F13"].value) == (1000, 200, 300)
    assert ws["H2"].value == "資訊架構部" and ws["E16"].value.strip().startswith("■ 匯款")
    assert "C5:D5" in [str(r) for r in ws.merged_cells.ranges]
    assert info["sheets"] == ["費用核銷申請單", "受款人扣款明細"]          # 有扣款就附受款人明細


def test_more_than_five_lines_blocked(env):
    bt, rm, ex, _ = env
    line = {"settlement_id": 11, "amount": 1000, "cost_target_type": "dept", "unit_master_id": 101, **V}
    fid = _form(rm, [line] * 6)
    with pytest.raises(ex.ExportError, match="最多 5 列"):
        ex.build_workbook(fid)


def test_draft_cannot_export(env):
    bt, rm, ex, _ = env
    f = rm.create_draft(74, {}, [{"settlement_id": 11, "amount": 1, "cost_target_type": "dept",
                                  "unit_master_id": 101, **V}], [V], "ap04")
    with pytest.raises(ex.ExportError, match="送出"):
        ex.build_workbook(f["id"])


def test_headcount_whole_batch_uses_formula_with_diff(env):
    bt, rm, ex, _ = env
    b = _batch(bt, [{"settlement_id": 11, "covered_amount": 20000}], "headcount",
               [{"unit_master_id": u, "basis_value": 1} for u in (101, 102, 103)])     # 6,667×3 → 尾差 −1
    fid = _form(rm, [{"settlement_id": 11, "amount": 20000, "cost_target_type": "batch",
                      "allocation_batch_id": b["id"], **V}])
    data, info = ex.build_workbook(fid)
    assert info["allocation_modes"] == {b["batch_no"]: "formula"}
    ws = openpyxl.load_workbook(io.BytesIO(data))["費用分攤表"]
    assert ws["C59"].value == 20000 and ws["C58"].value == "=SUM(C3:C57)" and ws["D58"].value == "=SUM(D3:D57)"
    # 三人同分時尾差給單位代號最小的（8009，第 4 列）
    assert ws["C4"].value == "=ROUND(($C$59/$D$58)*D4,0)-1" and ws["A4"].value == "8009"
    assert ws["C3"].value == "=ROUND(($C$59/$D$58)*D3,0)" and ws["C5"].value == "=ROUND(($C$59/$D$58)*D5,0)"
    assert (ws["A3"].value, ws["B3"].value, ws["D3"].value) == ("8101", "甲單位", 1)


def test_partial_reference_uses_values_with_original_and_remaining(env):
    bt, rm, ex, _ = env
    b = _batch(bt, [{"settlement_id": 21, "covered_amount": 10000}, {"settlement_id": 22, "covered_amount": 20000}],
               "headcount", [{"unit_master_id": 101, "basis_value": 3}, {"unit_master_id": 102, "basis_value": 2},
                             {"unit_master_id": 103, "basis_value": 1}])
    fid = _form(rm, [{"settlement_id": 21, "amount": 10000, "cost_target_type": "batch", "allocation_batch_id": b["id"], **V},
                     {"settlement_id": 22, "amount": 12000, "cost_target_type": "batch", "allocation_batch_id": b["id"], **V}])
    data, info = ex.build_workbook(fid)
    assert info["allocation_modes"] == {b["batch_no"]: "values"}
    ws = openpyxl.load_workbook(io.BytesIO(data))["費用分攤表"]
    this = [ws[f"C{r}"].value for r in (3, 4, 5)]
    assert sum(this) == 22000 and ws["C59"].value == 22000
    assert [ws[f"E{r}"].value for r in (3, 4, 5)] == [15000, 10000, 5000]
    assert [ws[f"F{r}"].value for r in (3, 4, 5)] == [0, 0, 0]                  # 送出時其他單已用
    assert ws["G3"].value == "=E3-F3-C3"
    fsheet = openpyxl.load_workbook(io.BytesIO(data))["費用核銷申請單"]
    assert fsheet["E5"].value == "詳費用分攤表"


def test_export_does_not_touch_any_file(env, tmp_path):
    bt, rm, ex, _ = env
    fid = _form(rm, [{"settlement_id": 11, "amount": 100, "cost_target_type": "dept", "unit_master_id": 101, **V}])
    before = sorted(p.name for p in tmp_path.iterdir())
    ex.build_workbook(fid)
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.skipif(SOFFICE is None, reason="沒有 LibreOffice，無法重算公式")
def test_case16_recalculated_values_match_system(env):
    bt, rm, ex, tmp = env
    b = _batch(bt, [{"settlement_id": 11, "covered_amount": 20000}], "headcount",
               [{"unit_master_id": u, "basis_value": 1} for u in (101, 102, 103)])
    fid = _form(rm, [{"settlement_id": 11, "amount": 20000, "cost_target_type": "batch",
                      "allocation_batch_id": b["id"], **V}], {"tax_withheld": 1000, "nhi_withheld": 200,
                                                                "advance_offset": 300})
    data, _ = ex.build_workbook(fid)
    wb = _recalc(data, tmp)
    f = wb["費用核銷申請單"]
    assert (f["F10"].value, f["F14"].value) == (20000, 18500)
    a = wb["費用分攤表"]
    system = {ln["unit_code"]: ln["final_amount"] for ln in b["lines"]}
    excel = {a[f"A{r}"].value: a[f"C{r}"].value for r in (3, 4, 5)}
    assert excel == system and a["C58"].value == 20000


def test_api_download(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "api.db"))
    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app()
    with TestClient(app) as c:
        conn = sqlite3.connect(tmp_path / "api.db")
        conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
        conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
        conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (101, '8101', '甲單位')")
        conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                     " VALUES (11, 1, 1, 11, 20000, 'INV-11')")
        conn.commit()
        conn.close()
        c.post("/api/auth/login", json={"username": "ap04", "password": "T3st!Pass"})
        fid = c.post("/api/v2/forms", json={"case_id": 74, "lines": [{"settlement_id": 11, "amount": 100,
                     "cost_target_type": "dept", "unit_master_id": 101, **V}], "payees": []}).json()["data"]["id"]
        assert c.get(f"/api/v2/forms/{fid}/export.xlsx").status_code == 422        # 草稿不能匯出
        c.post(f"/api/v2/forms/{fid}/submit")
        r = c.get(f"/api/v2/forms/{fid}/export.xlsx")
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
        assert "filename*=UTF-8''" in r.headers["content-disposition"]
        openpyxl.load_workbook(io.BytesIO(r.content))


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

def _units(*vals):
    return [{"unit_master_id": u, "basis_value": v} for u, v in zip((101, 102, 103), vals)]


@pytest.mark.skipif(SOFFICE is None, reason="沒有 LibreOffice，無法重算公式")
@pytest.mark.parametrize("basis,vals,rule", [
    ("headcount", (1, 1, 1), "largest_remainder"),
    ("headcount", (1, 1, 1), "top3_round_robin"),
    ("ratio", ("60", "30", "10"), "top3_round_robin"),
    ("ratio", ("33.3333", "33.3333", "33.3333"), "top3_round_robin"),
])
def test_recalc_matches_for_every_rule_and_basis(env, basis, vals, rule):
    bt, rm, ex, tmp = env
    b = bt.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], basis, _units(*vals),
                        rounding_rule=rule, actor="ap04")
    b = bt.lock(b["id"], "ap04")
    fid = _form(rm, [{"settlement_id": 11, "amount": 20000, "cost_target_type": "batch",
                      "allocation_batch_id": b["id"], **V}])
    data, info = ex.build_workbook(fid)
    assert info["allocation_modes"][b["batch_no"]] == "formula"
    wb = _recalc(data, tmp)
    a = wb["費用分攤表"]
    assert {a[f"A{r}"].value: a[f"C{r}"].value for r in (3, 4, 5)} == {ln["unit_code"]: ln["final_amount"]
                                                                        for ln in b["lines"]}
    assert a["C58"].value == 20000


def test_formula_injection_is_neutralised(env):
    bt, rm, ex, _ = env
    c = sqlite3.connect(Path(env[3]) / "exp.db")
    c.execute("UPDATE unit_master SET canonical_code = '=1+2', canonical_name = '=3+4' WHERE id = 101")
    c.commit()
    c.close()
    b = _batch(bt, [{"settlement_id": 11, "covered_amount": 20000}], "headcount", _units(1, 1, 1))
    fid = _form(rm, [{"settlement_id": 11, "item_name": "=100+23", "amount": 20000, "cost_target_type": "batch",
                      "allocation_batch_id": b["id"], **{**V, "payee": "@SUM(1,2)"}}],
                header={"apply_dept": "=1+1", "note": "=SUM(F5:F9)*2", "applicant": "-2+3"})
    data, _ = ex.build_workbook(fid)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    f, a = wb["費用核銷申請單"], wb["費用分攤表"]
    for cell in (f["H2"], f["B11"], f["C5"], f["G5"], f["G18"], a["A3"], a["B3"]):
        assert cell.data_type == "s" and str(cell.value).startswith("'"), cell.coordinate


def test_partial_remaining_is_frozen_and_checkable(env):
    bt, rm, ex, _ = env
    b = _batch(bt, [{"settlement_id": 21, "covered_amount": 10000}, {"settlement_id": 22, "covered_amount": 20000}],
               "headcount", _units(3, 2, 1))
    f1 = _form(rm, [{"settlement_id": 21, "amount": 10000, "cost_target_type": "batch", "allocation_batch_id": b["id"], **V},
                    {"settlement_id": 22, "amount": 12000, "cost_target_type": "batch", "allocation_batch_id": b["id"], **V}])
    first, _ = ex.build_workbook(f1)
    f2 = _form(rm, [{"settlement_id": 22, "amount": 8000, "cost_target_type": "batch", "allocation_batch_id": b["id"], **V}])
    again, _ = ex.build_workbook(f1)
    w1 = openpyxl.load_workbook(io.BytesIO(first))["費用分攤表"]
    w1b = openpyxl.load_workbook(io.BytesIO(again))["費用分攤表"]
    assert [w1[f"F{r}"].value for r in (3, 4, 5)] == [w1b[f"F{r}"].value for r in (3, 4, 5)] == [0, 0, 0]
    w2 = openpyxl.load_workbook(io.BytesIO(ex.build_workbook(f2)[0]))["費用分攤表"]
    for r in (3, 4, 5):     # 第二張：原額 − 第一張已用 − 本次 ＝ 0
        assert w2[f"E{r}"].value - w2[f"F{r}"].value - w2[f"C{r}"].value == 0


def test_layout_matches_original(env):
    bt, rm, ex, _ = env
    fid = _form(rm, [{"settlement_id": 11, "amount": 100, "cost_target_type": "dept", "unit_master_id": 101, **V}],
                header={"apply_dept": "資訊架構部", "apply_date": "2026-11-26", "payment_method": "check",
                        "applicant": "張承辦"})
    ws = openpyxl.load_workbook(io.BytesIO(ex.build_workbook(fid)[0]))["費用核銷申請單"]
    merged = {str(r) for r in ws.merged_cells.ranges}
    assert {"C4:D4", "B2:E2", "E16:F16", "B17:C17", "B18:C18", "B11:C16", "D11:D16"} <= merged
    assert (ws["B10"].value, ws["D10"].value, ws["F17"].value, ws["G10"].value, ws["G14"].value) == \
        ("用  途  說  明", "會  辦  單  位", "部室主管/督導", "法  令  遵  循  事  項", "交易輸入編號：")
    assert ws["G18"].value == "張承辦" and "■ 開立支票" in ws["E16"].value
    assert ws["E5"].value == "甲單位"                     # 沒填部門名稱：用單位主檔名稱定格


def test_multi_payee_sheet(env):
    bt, rm, ex, _ = env
    B = {"payee_type": "vendor", "payee_key": "87654321", "payee": "乙廠商", "vendor_tax_id": "87654321"}
    f = rm.create_draft(74, {}, [
        {"settlement_id": 11, "amount": 10000, "cost_target_type": "dept", "unit_master_id": 101, **V},
        {"settlement_id": 21, "amount": 10000, "cost_target_type": "dept", "unit_master_id": 101, **B}],
        [{**V, "tax_withheld": 1000, "nhi_withheld": 200}, {**B, "advance_offset": 500}], "ap04")
    rm.submit(f["id"], "ap04")
    data, info = ex.build_workbook(f["id"])
    assert "受款人扣款明細" in info["sheets"]
    ws = openpyxl.load_workbook(io.BytesIO(data))["受款人扣款明細"]
    assert ws["A2"].value == "甲廠商" and ws["G2"].value == "=C2-D2-E2-F2" and ws["F3"].value == 500


def test_returned_and_void_messages(env):
    bt, rm, ex, _ = env
    fid = _form(rm, [{"settlement_id": 11, "amount": 100, "cost_target_type": "dept", "unit_master_id": 101, **V}])
    rm.return_form(fid, "ap04", "補件")
    with pytest.raises(ex.ExportError, match="退回"):
        ex.build_workbook(fid)
    rm.void(fid, "ap04", "不要")
    with pytest.raises(ex.ExportError, match="作廢"):
        ex.build_workbook(fid)


def test_multi_batch_sheets_follow_line_order(env):
    bt, rm, ex, _ = env
    ba = _batch(bt, [{"settlement_id": 21, "covered_amount": 10000}], "headcount", _units(1, 1, 1))
    bb = _batch(bt, [{"settlement_id": 22, "covered_amount": 20000}], "headcount", _units(1, 1, 1))
    fid = _form(rm, [{"settlement_id": 22, "amount": 20000, "cost_target_type": "batch", "allocation_batch_id": bb["id"], **V},
                     {"settlement_id": 21, "amount": 10000, "cost_target_type": "batch", "allocation_batch_id": ba["id"], **V}])
    data, info = ex.build_workbook(fid)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    f = wb["費用核銷申請單"]
    assert (f["E5"].value, f["E6"].value) == ("詳費用分攤表1", "詳費用分攤表2")
    assert bb["batch_no"] in wb["費用分攤表1"]["A60"].value and ba["batch_no"] in wb["費用分攤表2"]["A60"].value


def test_api_admin_blocked_and_ascii_filename(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "api2.db"))
    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app()
    with TestClient(app) as c, TestClient(app) as adm:
        conn = sqlite3.connect(tmp_path / "api2.db")
        conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
        conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
        conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (101, '8101', '甲單位')")
        conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                     " VALUES (11, 1, 1, 11, 20000, 'INV-11')")
        conn.commit()
        conn.close()
        c.post("/api/auth/login", json={"username": "ap04", "password": "T3st!Pass"})
        fid = c.post("/api/v2/forms", json={"case_id": 74, "lines": [{"settlement_id": 11, "amount": 100,
                     "cost_target_type": "dept", "unit_master_id": 101, **V}], "payees": []}).json()["data"]["id"]
        c.post(f"/api/v2/forms/{fid}/submit")
        r = c.get(f"/api/v2/forms/{fid}/export.xlsx")
        assert 'filename="RMB-2026-0074-01.xlsx"' in r.headers["content-disposition"]
        adm.post("/api/auth/login", json={"username": "admin", "password": "T3st!Pass"})
        assert adm.get(f"/api/v2/forms/{fid}/export.xlsx").status_code == 403
