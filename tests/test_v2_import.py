"""V2：匯入助理原本的 附件三 費用核銷申請書＋附件四 費用分攤表（2026-11-28）。

測試檔用 openpyxl 照原表版面現做（假資料），不放公司真實檔案。
"""
import base64
import io
import json
import sqlite3

import openpyxl
import pytest
from fastapi.testclient import TestClient

TAX = "12345678"
UNITS = [("A01", "甲單位", 3), ("B01", "乙單位", 2), ("C01", "丙單位", 1)]


def form_xlsx(lines, *, shift=0, dept="詳費用分攤表", tax=0, note="依合約支付第一期款", date_cell="115/06/02",
              pay="■ 匯款  □ 開立支票  □ 銀行扣帳", ident=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "費用核銷申請單"
    r0 = 2 + shift
    ws.cell(r0, 2, "國泰綜合證券股份有限公司-費用核銷申請單")
    ws.cell(r0, 7, "  申請單位：")
    ws.cell(r0, 8, "資訊架構部")
    ws.cell(r0 + 1, 7, "  申請日期：")
    ws.cell(r0 + 1, 8, date_cell)
    h = r0 + 2
    for col, text in [(2, " 序號"), (3, "項      目"), (5, "費用歸屬部門"), (6, "金  額"), (7, "受  款  人"),
                      (8, "廠商ID/員工編號")]:
        ws.cell(h, col, text)
    total = 0
    for i in range(5):
        ws.cell(h + 1 + i, 2, i + 1)
        if i < len(lines):
            item, amount = lines[i][:2]
            ws.cell(h + 1 + i, 3, item)
            ws.cell(h + 1 + i, 5, lines[i][2] if len(lines[i]) > 2 else dept)
            ws.cell(h + 1 + i, 6, amount)
            ws.cell(h + 1 + i, 7, "甲廠商股份有限公司")
            ws.cell(h + 1 + i, 8, int(TAX) if ident is None else ident)
            total += amount
    t = h + 6
    ws.cell(t, 2, "用  途  說  明")
    ws.cell(t, 5, "合計")
    ws.cell(t, 6, total)
    ws.cell(t + 1, 2, note)
    for k, (lab, v) in enumerate([("代扣稅款", tax), ("代扣補充保費", 0), ("暫借款", 0), ("實付款", total - tax)]):
        ws.cell(t + 1 + k, 5, lab)
        ws.cell(t + 1 + k, 6, v)
    ws.cell(t + 6, 5, pay)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def alloc_xlsx(total, units=UNITS, amounts=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "費用分攤表"
    ws["A1"] = "費用分攤表"
    ws.append(["代號", "部門", "金額", "人數"])
    s = sum(u[2] for u in units)
    vals = amounts or [round(total * u[2] / s) for u in units]
    for u, v in zip(units, vals):
        ws.append([u[0], u[1], v, u[2]])
    ws.append(["合計", None, sum(vals), s])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "imp.db"))
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(tmp_path / "imp.db")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap03')")
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name, vendor_tax_id) VALUES (1, 74, '機房維護費', ?)",
                 (TAX,))
    for uid, code, name in [(101, "A01", "甲單位"), (102, "B01", "乙單位"), (103, "C01", "丙單位")]:
        conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, name))
        conn.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (?, ?, ?)", (uid, code, name))
    for sid, amt, month in [(11, 60000, "2026-05"), (12, 30000, "2026-06"), (13, 30000, "2026-07"),
                            (21, 10000, "2026-08")]:
        conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount,"
                     " invoice_no, settle_month) VALUES (?, 1, 1, ?, ?, ?, ?)", (sid, sid, amt, f"INV-{sid}", month))
    conn.commit()
    conn.close()
    from app import v2_import as im
    return im


def go(im, form, alloc, *, sids=None, filename="", **flags):
    """照畫面流程：先預覽，把預覽對到的請款、要新建的單位帶回去確認。"""
    p = im.preview(74, form, alloc, {"settlement_ids": sids or [], **flags})
    ch = {"settlement_ids": [ln["settlement_id"] for ln in p["lines"]], **flags,
          "confirm_units": (p["allocation"] or {}).get("to_create") or []}
    return im.commit(74, form, alloc, ch, "ap04", filename=filename)


def test_parse_form_reads_by_labels_even_when_shifted(env):
    f = env.parse_form(form_xlsx([("第一期款", 60000)], shift=2))
    assert f["apply_dept"] == "資訊架構部" and f["apply_date"] == "2026-06-02"
    assert f["lines"] == [{"no": 1, "row": 7, "seq": 1, "item_name": "第一期款", "dept": "詳費用分攤表", "amount": 60000,
                           "payee": "甲廠商股份有限公司", "ident": TAX}]
    assert f["total"] == 60000 and f["net_payable"] == 60000 and f["payment_method"] == "transfer"
    assert f["note"] == "依合約支付第一期款"


def test_parse_rejects_old_xls_and_bad_allocation(env):
    with pytest.raises(env.ImportError_, match="另存新檔"):
        env.parse_allocation(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 100)
    with pytest.raises(env.ImportError_, match="不是 Excel"):
        env.parse_form(b"hello")
    with pytest.raises(env.ImportError_, match="找不到"):
        env.parse_form(alloc_xlsx(60000))


def test_preview_auto_matches_settlement_and_reproduces_allocation(env):
    p = env.preview(74, form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000))
    assert p["can_commit"], p["errors"]
    assert p["lines"][0]["settlement_id"] == 11
    assert [u["computed"] for u in p["allocation"]["units"]] == [30000, 20000, 10000]


def test_ambiguous_settlement_needs_choice(env):
    p = env.preview(74, form_xlsx([("第二期款", 30000)]), alloc_xlsx(30000))
    assert not p["can_commit"] and any("2 筆同金額" in e for e in p["errors"])
    assert {c["id"] for c in p["lines"][0]["candidates"]} == {11, 12, 13, 21}
    p2 = env.preview(74, form_xlsx([("第二期款", 30000)]), alloc_xlsx(30000), {"settlement_ids": [12]})
    assert p2["can_commit"], p2["errors"]


def test_commit_creates_locked_batch_and_draft_form(env):
    from app import v2_reimbursement as rm
    from app import v2_batches as bt
    form = form_xlsx([("第一期款", 60000)])          # 同一份檔：openpyxl 存檔會寫時間，兩次產生跨秒就是不同檔
    r = go(env, form, alloc_xlsx(60000), filename="附件三.xlsx")
    f = rm.get_form(r["form_id"])
    assert f["status"] == "draft" and f["total_amount"] == 60000 and f["net_payable"] == 60000
    assert f["payment_method"] == "transfer" and f["apply_date"] == "2026-06-02" and f["settle_month"] == "2026-05"
    assert f["lines"][0]["allocation_batch_id"] == r["batch_id"] and f["lines"][0]["vendor_tax_id"] == TAX
    b = bt.get_batch(r["batch_id"])
    assert b["status"] == "locked" and b["basis_type"] == "headcount"
    assert {ln["unit_code"]: ln["final_amount"] for ln in b["lines"]} == {"A01": 30000, "B01": 20000, "C01": 10000}
    p = env.preview(74, form, alloc_xlsx(60000))
    assert any("已經匯入過" in e for e in p["errors"])


def test_hand_adjusted_amounts_are_blocked(env):
    p = env.preview(74, form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000, amounts=[30001, 19999, 10000]))
    assert not p["can_commit"] and any("對不上" in e for e in p["errors"])
    with pytest.raises(env.ImportError_, match="沒有寫入"):
        go(env, form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000, amounts=[30001, 19999, 10000]))


def test_hand_adjusted_rounding_found_by_designated_unit(env):
    from app import v2_batches as bt
    units = [("A01", "甲單位", 1), ("B01", "乙單位", 1), ("C01", "丙單位", 1)]
    p = env.preview(74, form_xlsx([("尾差", 10000, "詳分攤表")]), alloc_xlsx(10000, units, [3333, 3333, 3334]),
                    {"settlement_ids": [21]})
    assert p["can_commit"], p["errors"]
    assert p["allocation"]["rule"] == ("designated_unit", 103) and "丙單位" in p["allocation"]["rule_label"]
    r = go(env, form_xlsx([("尾差", 10000, "詳分攤表")]), alloc_xlsx(10000, units, [3333, 3333, 3334]), sids=[21])
    b = bt.get_batch(r["batch_id"])
    assert b["rounding_rule"] == "designated_unit" and b["designated_unit_id"] == 103


def test_missing_units_can_be_created(env):
    units = UNITS + [("D01", "丁單位", 6)]
    p = env.preview(74, form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000, units))
    assert any("單位主檔裡沒有" in e for e in p["errors"])
    r = go(env, form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000, units), create_missing_units=True)
    from app import v2_batches as bt
    assert {ln["unit_code"]: ln["final_amount"] for ln in bt.get_batch(r["batch_id"])["lines"]}["D01"] == 30000


def test_total_mismatch_and_missing_allocation(env):
    p = env.preview(74, form_xlsx([("第一期款", 60000)]), alloc_xlsx(50000))
    assert any("不一樣" in e for e in p["errors"])
    p = env.preview(74, form_xlsx([("第一期款", 60000)]), None)
    assert any("一起上傳" in e for e in p["errors"])


def test_direct_department_line_without_allocation(env):
    from app import v2_reimbursement as rm
    r = go(env, form_xlsx([("第一期款", 60000, "甲單位")]), None)
    f = rm.get_form(r["form_id"])
    assert r["batch_id"] is None and f["lines"][0]["cost_target_type"] == "dept"
    assert f["lines"][0]["unit_master_id"] == 101


def test_no_settlement_found_explains(env):
    p = env.preview(74, form_xlsx([("第一期款", 99999, "甲單位")]), None)
    assert any("先在費用登錄" in e for e in p["errors"])


def test_leading_zero_tax_id_is_restored(env):
    import os
    conn = sqlite3.connect(os.environ["SQLITE_PATH"])
    conn.execute("UPDATE expense_masters SET vendor_tax_id = '01234567' WHERE id = 1")
    conn.commit()
    conn.close()
    p = env.preview(74, form_xlsx([("第一期款", 60000)], ident=1234567), alloc_xlsx(60000))
    assert p["lines"][0]["ident"] == "01234567" and p["lines"][0]["settlement_id"] == 11, p["errors"]


def test_two_lines_cannot_overuse_one_settlement(env):
    p = env.preview(74, form_xlsx([("第一期款", 40000), ("第一期款追加", 30000)]), alloc_xlsx(70000),
                    {"settlement_ids": [11, 11]})
    assert any("超過了" in e for e in p["errors"])


def test_api_preview_and_role(tmp_path, monkeypatch):
    path = tmp_path / "api.db"
    monkeypatch.setenv("SQLITE_PATH", str(path))
    from app.main import create_app
    app = create_app()
    with TestClient(app) as c:
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap03')")
        conn.execute("INSERT INTO expense_masters (id, case_id, expense_name, vendor_tax_id)"
                     " VALUES (1, 74, '機房維護費', '12345678')")
        for uid, code, name in [(101, "A01", "甲單位"), (102, "B01", "乙單位"), (103, "C01", "丙單位")]:
            conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, name))
        conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                     " VALUES (11, 1, 1, 11, 60000, 'INV-11')")
        conn.commit()
        conn.close()
        body = {"case_id": 74, "form_b64": base64.b64encode(form_xlsx([("第一期款", 60000)])).decode(),
                "alloc_b64": base64.b64encode(alloc_xlsx(60000)).decode(), "filename": "附件三.xlsx"}
        assert c.post("/api/auth/login", json={"username": "ap03", "password": "T3st!Pass"}).status_code == 200
        assert c.post("/api/v2/import/form", json=body).status_code == 403      # 承辦不能匯入
        assert c.post("/api/auth/login", json={"username": "ap04", "password": "T3st!Pass"}).status_code == 200
        r = c.post("/api/v2/import/form", json=body)
        assert r.status_code == 200 and r.json()["data"]["can_commit"], r.text
        body["settlement_ids"] = [ln["settlement_id"] for ln in r.json()["data"]["lines"]]
        assert c.post("/api/v2/import/form?commit=true", json={**body, "settlement_ids": [0]}).status_code == 422
        r = c.post("/api/v2/import/form?commit=true", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["form_no"].startswith("RMB-")
        bad = {**body, "form_b64": "@@@"}
        assert c.post("/api/v2/import/form", json=bad).status_code == 400
        assert json.dumps(r.json(), ensure_ascii=False)


def test_vertical_merged_payee_and_formula_without_cache(env):
    wb = openpyxl.load_workbook(io.BytesIO(form_xlsx([("第一期款", 40000), ("第二期款", 20000)])))
    ws = wb.active
    ws["G6"] = None
    ws["H6"] = None
    ws.merge_cells("G5:G6")
    ws.merge_cells("H5:H6")
    buf = io.BytesIO()
    wb.save(buf)
    f = env.parse_form(buf.getvalue())
    assert [ln["ident"] for ln in f["lines"]] == [TAX, TAX]
    ws["F10"] = "=SUM(F5:F9)"                     # openpyxl 存檔不會寫快取值＝公式沒存值
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(env.ImportError_, match="公式但沒有存值"):
        env.parse_form(buf.getvalue())


def test_payment_marks_and_bad_date_warn(env):
    f = env.parse_form(form_xlsx([("第一期款", 60000)], pay="□ 匯款  ☑ 開立支票  □ 銀行扣帳", date_cell="下週"))
    assert f["payment_method"] == "check" and any("申請日期" in w for w in f["parse_warnings"])
    f = env.parse_form(form_xlsx([("第一期款", 60000)], date_cell="民國115年6月2日"))
    assert f["apply_date"] == "2026-06-02"


def test_failed_commit_leaves_no_new_units(env):
    import os
    units = UNITS + [("D01", "丁單位", 6)]
    form, alloc = form_xlsx([("第一期款", 60000)]), alloc_xlsx(60000, units)
    p = env.preview(74, form, alloc, {"create_missing_units": True})
    with pytest.raises(env.ImportError_, match="新建的單位跟預覽時不一樣"):
        env.commit(74, form, alloc, {"settlement_ids": [11], "create_missing_units": True, "confirm_units": []}, "ap04")
    conn = sqlite3.connect(os.environ["SQLITE_PATH"])
    assert conn.execute("SELECT COUNT(*) FROM unit_master WHERE canonical_code = 'D01'").fetchone()[0] == 0
    assert p["allocation"]["to_create"] == ["D01|丁單位"]
