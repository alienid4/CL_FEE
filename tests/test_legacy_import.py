"""匯入專案進度系統的專案清單＋115年預算範本／費用項目整合大表（2026-11-29）。

測試檔用 openpyxl 照原表版面現做（假資料），不放公司真實檔案。
"""
import base64
import io
import sqlite3
from datetime import date, timedelta

import openpyxl
import pytest
from fastapi.testclient import TestClient


def xlsx(sheets):
    """sheets = [(title, rows)]；rows 是 list of list。"""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


PM_HEAD = ["專案編號", "名稱", "狀態", "計畫開始", "計畫結束"]


def pm_file(rows):
    return xlsx([("專案清單", [PM_HEAD] + rows)])


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    monkeypatch.setenv("SQLITE_PATH", str(path))
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO projects (id, project_code, project_name, owner) VALUES (1, 'PRJ20260001', '機房搬遷', 'ap01')")
    conn.execute("INSERT INTO projects (id, project_code, project_name, owner) VALUES (2, 'PRJ20260002', '郵件升級', 'ap02')")
    conn.execute("INSERT INTO projects (id, project_code, project_name, owner) VALUES (3, 'PRJ20260003', '郵件升級', 'ap03')")
    conn.commit()
    conn.close()
    return path


def q(path, sql, *a):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, a).fetchall()]
    finally:
        conn.close()


# ── 專案進度系統清單 ─────────────────────────

def test_pm_preview_suggests_only_unique_name(db):
    from app import legacy_import as li
    past = (date.today() - timedelta(days=10)).isoformat()
    data = pm_file([["PROJ2026001", "機房 搬遷", "進行中", "2026-01-01", past],
                    ["PROJ2026002", "郵件升級", "待處理", None, None],
                    ["PROJ2026003", "新案", "已完成", "2026/1/1", "2026/2/1"]])
    p = li.pm_preview(data, "projects.xlsx")
    assert p["can_commit"] and not p["errors"]
    rows = {r["pm_code"]: r for r in p["rows"]}
    assert rows["PROJ2026001"]["suggest_id"] == 1            # 空白不同也算同名
    assert rows["PROJ2026002"]["suggest_id"] is None         # 同名兩個 → 不預選
    assert len(rows["PROJ2026002"]["suggestions"]) == 2
    assert rows["PROJ2026003"]["suggestions"] == []
    assert rows["PROJ2026001"]["overdue_days"] == 10         # 計畫 10 天前結束、還在進行中
    assert rows["PROJ2026003"]["overdue_days"] == 0          # 已完成不算逾期
    assert rows["PROJ2026003"]["planned_start"] == "2026-01-01"


def test_pm_commit_binds_and_updates(db):
    from app import legacy_import as li
    data = pm_file([["PROJ2026001", "機房搬遷", "進行中", "2026-01-01", "2099-03-31"]])
    r = li.pm_commit(data, "a.xlsx", [{"pm_code": "PROJ2026001", "project_id": 1}], "ap04")
    assert r["created"] == 1 and r["bound"] == 1
    link = q(db, "SELECT * FROM pm_links")[0]
    assert link["project_id"] == 1 and link["link_basis"] == "suggested"
    with pytest.raises(li.LegacyImportError, match="已經匯入過"):
        li.pm_commit(data, "a.xlsx", [], "ap04")
    data2 = pm_file([["PROJ2026001", "機房搬遷", "已完成", "2026-01-01", "2099-03-31"]])
    r = li.pm_commit(data2, "b.xlsx", [], "ap04")
    assert r["changed"] == 1
    assert q(db, "SELECT status FROM pm_projects")[0]["status"] == "done"
    # 狀態倒退（已完成 → 進行中）要另外確認
    with pytest.raises(li.LegacyImportError, match="狀態倒退|變回進行中"):
        li.pm_commit(data, "a.xlsx", [], "ap04", allow_duplicate=True)
    li.pm_commit(data, "a.xlsx", [], "ap04", allow_duplicate=True, accept_regression=True)
    ov = li.pm_overview()
    assert ov["links"][0]["status_label"] == "進行中"
    assert len(q(db, "SELECT * FROM audit_logs WHERE table_name IN ('pm_projects','pm_links')")) >= 3


def test_pm_errors_and_csv(db):
    from app import legacy_import as li
    p = li.pm_preview(pm_file([["PROJ1", "甲", "進行中", None, None], ["PROJ1", "乙", "進行中", None, None],
                               ["bad code!", "丙", "", None, None]]), "x.xlsx")
    assert not p["can_commit"]
    assert any("重複" in e for e in p["errors"]) and any("格式不對" in e for e in p["errors"])
    csv_bytes = ("專案編號,名稱,狀態,計畫開始,計畫結束\nPROJ9,乙案,暫停,2026-01-05,2025-12-01\n").encode("cp950")
    p = li.pm_preview(csv_bytes, "x.csv")
    assert p["can_commit"] and p["rows"][0]["name"] == "乙案"
    assert any("新的寫法" in w for w in p["warnings"]) and any("早於" in w for w in p["warnings"])
    assert p["rows"][0]["overdue_days"] == 0                 # 不認得的狀態不算逾期
    p = li.pm_preview(xlsx([("x", [["專案編號", "名稱"], ["P1", "甲"]])]), "x.xlsx")
    assert not p["can_commit"] and "狀態" in p["errors"][0]  # 匯出格式改了要擋，不能把狀態洗成空白
    with pytest.raises(li.LegacyImportError, match="專案編號"):
        li.pm_preview(xlsx([("x", [["a", "b"], [1, 2]])]), "x.xlsx")


def test_pm_link_conflict_and_unlink(db):
    from app import legacy_import as li
    data = pm_file([["PROJ5", "郵件升級", "進行中", None, None]])
    with pytest.raises(li.LegacyImportError, match="兩個不同"):
        li.pm_commit(data, "a.xlsx", [{"pm_code": "PROJ5", "project_id": 2}, {"pm_code": "PROJ5", "project_id": 3}], "u")
    r = li.pm_commit(data, "a.xlsx", [{"pm_code": "PROJ5", "project_id": 99}], "u")
    assert r["bound"] == 0 and "不存在" in r["skipped"][0]
    li.pm_commit(data, "a.xlsx", [{"pm_code": "PROJ5", "project_id": 2}], "u", allow_duplicate=True)
    lid = q(db, "SELECT id FROM pm_links")[0]["id"]
    li.pm_unlink(lid, "u")
    assert q(db, "SELECT * FROM pm_links") == []
    assert q(db, "SELECT * FROM pm_projects")            # 進度系統的資料還在，只是沒綁
    with pytest.raises(LookupError):
        li.pm_unlink(lid, "u")
    assert li.pm_overview()["unlinked"][0]["pm_code"] == "PROJ5"
    li.pm_bind("PROJ5", 3, "u")                          # 事後補綁，不用重匯
    assert q(db, "SELECT project_id FROM pm_links")[0]["project_id"] == 3
    with pytest.raises(li.LegacyImportError, match="已經綁定"):
        li.pm_bind("PROJ5", 2, "u")
    assert q(db, "SELECT actor FROM audit_logs WHERE table_name = 'pm_links' ORDER BY id DESC")[0]["actor"] == "u"


# ── 115年預算範本／費用項目整合 ─────────────────────────

T115_HEAD = ["類別", "區分", "單位名稱", "專案編號", "資訊需求", "預期效益", "執行計劃\n(季)", "負責\n窗口",
             "配合主管機關或法規", "軟體預算", None, "硬體預算", None, "小計", "敘明該筆預算支出\n應分攤的單位"]
T115_SUB = [None, "必要性 & 選擇性", None, None, None, None, None, None, None, "資本化(A1)", "費用化(B1)",
            "資本化(A2)", "費用化(B2)", None, None]


def t115(rows, total=None):
    body = [T115_HEAD, T115_SUB] + rows
    if total is not None:
        body.append([None] * 13 + [total])
    return xlsx([("資訊處_資本支出", body)])


def test_budget_template_reads_and_checks_total(db):
    from app import legacy_import as li
    rows = [["資訊安全", "必要性", "甲資訊部", None, "後台升級", "修補弱點", "115/Q2", "王小明", None, 3000000, None, None, None, 3000000, "甲部"],
            ["基礎建設", "選擇性", "乙資訊部", None, "異地備援", "備援", "115/Q4", "李小華", None, None, 800000, 750000, None, 1550000, "乙部"]]
    p = li.book_preview(t115(rows, total=4550000), "115年預算範本.xlsx")
    assert p["can_commit"] and p["counts"]["budget_new"] == 2
    assert [w for w in p["warnings"] if "費用化" in w] == p["warnings"]   # 只提醒費用化金額
    b = p["budgets"][1]
    assert (b["fiscal_year"], b["kind"], b["amount"], b["unit_name"]) == (2026, "capex", 1550000, "乙資訊部")
    assert "軟體費用化：800000" in b["note"] and "硬體資本化：750000" in b["note"]
    p = li.book_preview(t115(rows, total=9999999), "115年預算範本.xlsx")
    assert any("表底合計" in w for w in p["total_mismatch"])
    with pytest.raises(li.LegacyImportError, match="合計"):
        li.book_commit(t115(rows, total=9999999), "115年預算範本.xlsx", "ap04", p["plan"])
    r = li.book_commit(t115(rows, total=9999999), "115年預算範本.xlsx", "ap04", p["plan"], accept_total_mismatch=True)
    assert r["budget_created"] == 2
    p = li.book_preview(t115(rows), "預算範本.xlsx")             # 看不出年度
    assert not p["budgets"] and any("哪一年" in w for w in p["warnings"])


def book23(budget_rows=None, cost_rows=None):
    return xlsx([
        ("預算編列(費用)", [["年度", "主分類", "子分類", "費用名稱", "組別", "負責人", "預算金額", "差異(2025 vs 2026)"]]
         + (budget_rows if budget_rows is not None else [[2025, "固定支出", "郵電費", "數據線路月租費", "網路組", "甲", 120000, None],
                                                          [2025, "雜支費用", "維護費", "機房維護費", "主機組", "乙", 160000, None]])),
        ("預算編列(資本)", [["年度", "類別", "項目屬性", "資訊需求", "負責窗口", "組別", "預算金額", "軟體資本化", "軟體費用化",
                          "硬體資本化", "硬體費用化", "日期", "備註"],
                         [2025, "工具", "必要性", "監控軟體", "丙", "主機組", 5640000, 5000000, 640000, None, None, None, None]]),
        ("費用項目主檔", [["費用項目代碼", "費用項目名稱", "廠商", "統編", "是否為專案費", "是否為維護費", "付款方式", "合約總金額",
                         "合約起日", "合約迄日", "組別", "負責窗口", "合約狀態", "備註"]]
         + (cost_rows if cost_rows is not None else [["IT-001", "機房維護", "甲公司", 2403534, None, "是", "季", 1150000,
                                                      "2025-01-01", "2025-12-31", "主機組", "乙", "新約已完成續約", None],
                                                     ["IT-002", "數據線路", "乙公司", None, None, "是", None, "無合約",
                                                      "無合約期間", "無合約期間", "網路組", "甲", None, None]])),
        ("專案付款明細", [["項次", "核銷項目", "核銷金額"], [None, "某案第一期", 960000]]),
    ])


def test_book_import_budgets_contracts_and_reimport(db):
    from app import legacy_import as li
    data = book23()
    p = li.book_preview(data, "費用項目整合23.xlsx")
    assert p["can_commit"], p["errors"]
    assert p["counts"]["budget_new"] == 3 and p["counts"]["contract_new"] == 2
    skip = {s["sheet"]: s for s in p["sheets"]}
    assert "算兩次" in skip["專案付款明細"]["skip_reason"]
    c1 = next(c for c in p["contracts"] if c["cost_item_code"] == "IT-001")
    assert c1["vendor_tax_id"] == "02403534"                       # 統編開頭 0 補回
    c2 = next(c for c in p["contracts"] if c["cost_item_code"] == "IT-002")
    assert c2["amount"] is None and c2["start_date"] == "" and "無合約" in c2["note"]
    r = li.book_commit(data, "費用項目整合23.xlsx", "ap04", p["plan"])
    assert (r["budget_created"], r["contract_created"]) == (3, 2)
    bl = q(db, "SELECT * FROM budgets WHERE source_key <> '' ORDER BY id")
    assert [b["budget_code"] for b in bl] == ["BL2025E001", "BL2025E002", "BL2025C001"]
    assert bl[2]["budget_kind"] == "capex" and bl[0]["case_id"] is None
    ct = q(db, "SELECT * FROM contracts WHERE cost_item_code = 'IT-001'")[0]
    assert ct["contract_code"] == ct["system_code"] and ct["vendor_tax_id"] == "02403534"
    # 同一份再匯：要勾才行；勾了也全部「沒變」
    with pytest.raises(li.LegacyImportError, match="已經匯入過"):
        li.book_commit(data, "x.xlsx", "ap04", p["plan"])
    p1 = li.book_preview(data, "x.xlsx")
    assert p1["counts"]["budget_unchanged"] == 3 and p1["counts"]["contract_unchanged"] == 2
    # 改金額、少一列：更新 1 筆、系統有但檔案沒有 1 筆（不刪）
    data2 = book23(budget_rows=[[2025, "固定支出", "郵電費", "數據線路月租費", "網路組", "甲", 100000, None]])
    p2 = li.book_preview(data2, "費用項目整合23.xlsx")
    assert p2["counts"]["budget_changed"] == 1 and p2["counts"]["budget_missing"] == 1
    assert p2["counts"]["budget_unchanged"] == 1 and p2["counts"]["contract_unchanged"] == 2
    assert "金額：120000" in p2["budgets"][0]["diffs"][0]
    assert any("減為" in w for w in p2["warnings"])
    assert q(db, "SELECT fill_dept FROM budgets WHERE budget_code = 'BL2025E001'")[0]["fill_dept"] == ""
    with pytest.raises(li.LegacyImportError, match="重新按「預覽」"):
        li.book_commit(data2, "x.xlsx", "ap04", "wrong-plan")
    li.book_commit(data2, "x.xlsx", "ap04", p2["plan"])
    assert q(db, "SELECT amount FROM budgets WHERE budget_code = 'BL2025E001'")[0]["amount"] == 100000
    assert len(q(db, "SELECT * FROM budgets WHERE source_key <> ''")) == 3


def test_book_contract_merge_and_skip(db):
    from app import legacy_import as li
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO contracts (contract_code, contract_name, vendor_name, amount, owner) VALUES ('C-1', '機房維護', '甲公司', 0, '')")
    conn.execute("INSERT INTO contracts (contract_code, contract_name) VALUES ('C-2', '數據線路')")
    conn.execute("INSERT INTO contracts (contract_code, contract_name) VALUES ('C-3', '數據線路')")
    conn.commit()
    conn.close()
    p = li.book_preview(book23(), "費用項目整合23.xlsx")
    acts = {c["cost_item_code"]: c["action"] for c in p["contracts"]}
    assert acts == {"IT-001": "merge", "IT-002": "skip"}
    li.book_commit(book23(), "費用項目整合23.xlsx", "ap04", p["plan"])
    c1 = q(db, "SELECT * FROM contracts WHERE contract_code = 'C-1'")[0]
    assert c1["cost_item_code"] == "IT-001" and c1["vendor_name"] == "甲公司" and c1["owner"] == "乙"
    assert c1["amount"] == 1150000          # 原本 0 視為空白，補上


def test_book_errors(db):
    from app import legacy_import as li
    p = li.book_preview(xlsx([("x", [["a"], [1]])]), "x.xlsx")
    assert not p["can_commit"] and "找不到預算" in p["errors"][0]
    dup = book23(cost_rows=[["IT-1", "甲", None, None, None, None, None, 1, None, None, None, None, None, None],
                            ["IT-1", "乙", None, None, None, None, None, 1, None, None, None, None, None, None]])
    assert any("重複" in e for e in li.book_preview(dup, "x.xlsx")["errors"])
    with pytest.raises(li.LegacyImportError, match="xls"):
        li.book_preview(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 100, "x.xls")
    with pytest.raises(li.LegacyImportError, match="不是 Excel"):
        li.book_preview(b"hello", "x.xlsx")


def test_api_roles_and_settings(tmp_path, monkeypatch):
    path = tmp_path / "api.db"
    monkeypatch.setenv("SQLITE_PATH", str(path))
    from app.main import create_app
    app = create_app()
    with TestClient(app) as c:
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO projects (id, project_code, project_name) VALUES (1, 'PRJ1', '機房搬遷')")
        conn.commit()
        conn.close()
        body = {"file_b64": base64.b64encode(pm_file([["PROJ1", "機房搬遷", "進行中", None, None]])).decode(),
                "filename": "p.xlsx"}
        assert c.post("/api/auth/login", json={"username": "ap03", "password": "T3st!Pass"}).status_code == 200
        assert c.post("/api/pm-projects/import", json=body).status_code == 403
        assert c.post("/api/budget-book/import", json={**body, "file_b64": base64.b64encode(book23()).decode()}).status_code == 403
        assert c.post("/api/auth/login", json={"username": "ap04", "password": "T3st!Pass"}).status_code == 200
        r = c.post("/api/pm-projects/import", json=body)
        assert r.status_code == 200 and r.json()["data"]["rows"][0]["suggest_id"] == 1
        r = c.post("/api/pm-projects/import?commit=true", json={**body, "links": [{"pm_code": "PROJ1", "project_id": 1}]})
        assert r.status_code == 200 and r.json()["data"]["bound"] == 1, r.text
        links = c.get("/api/pm-links").json()["data"]["links"]
        assert links[0]["pm_code"] == "PROJ1"
        assert c.post("/api/pm-projects/import", json={**body, "file_b64": "@@"}).status_code == 400
        assert c.post("/api/pm-projects/import?commit=true", json=body).status_code == 422   # 重複匯入
        bb = {"file_b64": base64.b64encode(book23()).decode(), "filename": "費用項目整合23.xlsx"}
        r = c.post("/api/budget-book/import", json=bb)
        assert r.status_code == 200 and r.json()["data"]["counts"]["budget_new"] == 3
        r = c.post("/api/budget-book/import?commit=true", json={**bb, "plan": r.json()["data"]["plan"]})
        assert r.status_code == 200, r.text
        assert c.get("/api/budgets").status_code == 200
        assert c.get("/api/contracts").status_code == 200
        assert c.delete(f"/api/pm-links/{links[0]['id']}").status_code == 200
        assert c.delete(f"/api/pm-links/{links[0]['id']}").status_code == 404
        assert c.delete("/api/pm-links/0").status_code == 422
        assert c.post("/api/pm-links", json={"pm_code": "PROJ1", "project_id": 1}).status_code == 200
        assert c.post("/api/auth/login", json={"username": "admin", "password": "T3st!Pass"}).status_code == 200
        assert c.patch("/api/admin/settings", json={"pm_system_url": "javascript:alert(1)"}).status_code == 422
        assert c.patch("/api/admin/settings", json={"pm_system_url": "http:///x"}).status_code == 422
        assert c.patch("/api/admin/settings", json={"pm_system_url": "https://pm.example.com/p?q={code}"}).status_code == 200
        assert c.get("/api/options").json()["data"]["pm_system_url"] == "https://pm.example.com/p?q={code}"


def test_book_hidden_total_and_merge_rules(db):
    from app import legacy_import as li
    wb_rows = [["年度", "主分類", "子分類", "費用名稱", "組別", "負責人", "預算金額"],
               [2025, "固定支出", "郵電費", "線路", "網路組", "甲", 100],
               [None, "合計", None, None, None, None, 100]]
    data = xlsx([("預算編列(費用)", wb_rows), ("備份", wb_rows)])
    wb = openpyxl.load_workbook(io.BytesIO(data))
    wb["備份"].sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    p = li.book_preview(buf.getvalue(), "x.xlsx")
    assert len(p["budgets"]) == 1                                   # 合計列不算、隱藏表不匯
    assert next(s for s in p["sheets"] if s["sheet"] == "備份")["skip_reason"].startswith("隱藏")
    # 合約：同名但期間不重疊（續約）→ 建新的；同檔兩列對到同一份 → 都跳過
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO contracts (contract_code, contract_name, start_date, end_date, amount)"
                 " VALUES ('C-9', '機房維護', '2023-01-01', '2023-12-31', 500)")
    conn.execute("INSERT INTO contracts (contract_code, contract_name, amount) VALUES ('C-8', '數據線路', 0)")
    conn.commit()
    conn.close()
    cost = [["IT-001", "機房維護", "甲公司", None, None, "是", "季", 1150000, "2025-01-01", "2025-12-31", "主機組", "乙", "已到期", None],
            ["IT-002", "數據線路", None, None, None, None, None, None, None, None, None, None, None, None],
            ["IT-003", "數據線路", None, None, None, None, None, None, None, None, None, None, None, None]]
    p = li.book_preview(book23(cost_rows=cost), "x.xlsx")
    acts = {c["cost_item_code"]: (c["action"], c["why"]) for c in p["contracts"]}
    assert acts["IT-001"][0] == "new" and "續約" in acts["IT-001"][1]
    assert acts["IT-002"][0] == "skip" and acts["IT-003"][0] == "skip"
    assert next(c for c in p["contracts"] if c["cost_item_code"] == "IT-001")["status"] == "closed"


def test_book_amount_not_overwritten_and_possible_dup(db):
    from app import legacy_import as li
    data = book23()
    p = li.book_preview(data, "x.xlsx")
    li.book_commit(data, "x.xlsx", "ap04", p["plan"])
    cost = [["IT-001", "機房維護", "甲公司", 2403534, None, "是", "季", None, "2025-01-01", "2025-12-31", "主機組", "乙", "新約已完成續約", None]]
    p = li.book_preview(book23(cost_rows=cost), "y.xlsx")
    assert next(c for c in p["contracts"] if c["cost_item_code"] == "IT-001")["action"] == "unchanged"
    li.book_commit(book23(cost_rows=cost), "y.xlsx", "ap04", p["plan"])
    assert q(db, "SELECT amount FROM contracts WHERE cost_item_code = 'IT-001'")[0]["amount"] == 1150000
    # 系統裡已有手動建的同年同名預算 → 標可能重複，可選擇這次不新增
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO budgets (budget_code, expense_detail, fiscal_year, amount) VALUES ('B-OLD', '監控軟體2', '2025', 1)")
    conn.commit()
    conn.close()
    head = ["年度", "類別", "項目屬性", "資訊需求", "負責窗口", "組別", "預算金額"]
    data3 = xlsx([("預算編列(資本)", [head, [2025, "工具", "必要性", "監控軟體2", "丙", "主機組", 99]])])
    p = li.book_preview(data3, "z.xlsx")
    assert p["counts"]["budget_dup"] == 1 and any("可能重複" in w for w in p["warnings"])
    r = li.book_commit(data3, "z.xlsx", "ap04", p["plan"], skip_dup_budgets=True)
    assert r["budget_created"] == 0 and r["budget_skipped"] == 1
    p = li.book_preview(xlsx([("預算編列(資本)", [head, [2025, "工具", "必要性", "某案", "丙", "主機組", -5]])]), "n.xlsx")
    assert not p["can_commit"] and "負數" in p["errors"][0]
