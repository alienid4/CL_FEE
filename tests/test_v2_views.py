"""V2 S9：畫面用的唯讀查詢（案件清單、總覽、可分攤請款、待辦），用示範資料驗口徑。"""
from fastapi.testclient import TestClient


def _client(tmp_path, monkeypatch, login="ap04"):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "views.db"))
    from app.main import create_app
    c = TestClient(create_app())
    c.__enter__()
    c.post("/api/auth/login", json={"username": login, "password": "T3st!Pass"})
    return c


def _loaded(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    d = c.post("/api/dev-console/v2-demo/load").json()["data"]
    return c, d


def test_overview_numbers_match_design(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    assert o["kpi"] == {"contract_total": 120000, "claimed": 60000, "unclaimed": 60000, "sent": 20000,
                        "in_progress": 20000, "unallocated": 20000}
    assert [p["state"] for p in o["periods"]] == ["已交會計", "交件中", "待分攤", "還沒請款", "還沒請款", "還沒請款"]
    assert [p["action"] for p in o["periods"]][:3] == ["form", "delivery", "allocate"]
    assert o["contract"]["contract_code"] == "DEMO-CT-074"
    c.__exit__(None, None, None)


def test_settlements_and_lists(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    sets = c.get(f"/api/v2/cases/{d['case_id']}/settlements").json()["data"]
    assert [(s["invoice_no"], s["free"]) for s in sets] == [("DEMO-INV-0905", 0), ("DEMO-INV-1105", 0),
                                                            ("DEMO-INV-1201", 20000)]
    cases = c.get("/api/v2/cases").json()["data"]
    assert any(x["case_code"] == "DEMO-2026-0074" for x in cases)
    assert len(c.get("/api/v2/units").json()["data"]) >= 3
    me = c.get("/api/v2/me").json()["data"]
    assert me["reviewer"] is True and me["read_only"] is False
    c.__exit__(None, None, None)


def test_workbench_lanes(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    w = c.get("/api/v2/workbench").json()["data"]
    # 10 個示範案件合計：W1 還沒分攤 10 筆、W2 分攤草稿 1、W3 退回＋草稿 2、W4 交件包未齊 3、W5 可交會計 2
    assert w["counts"] == {"W1": 10, "W2": 1, "W3": 2, "W4": 3, "W5": 2}
    w4 = next(r for r in w["lanes"]["W4"] if r["case_id"] == d["case_id"])
    w1 = next(r for r in w["lanes"]["W1"] if r["case_id"] == d["case_id"])
    assert "分攤表" in w4["why"] and w1["amount"] == 20000
    assert sorted(r["tag"] for r in w["lanes"]["W3"]) == ["草稿", "退回"]
    assert sum(1 for r in w["lanes"]["W4"] + w["lanes"]["W5"] if r.get("self_checked")) >= 1
    c.__exit__(None, None, None)


def test_handler_scope_and_unknown_case(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    c.__exit__(None, None, None)
    h = _client(tmp_path, monkeypatch, login="ap03")          # 示範案件負責人是 ap03
    assert h.get(f"/api/v2/cases/{d['case_id']}/overview").status_code == 200
    assert h.get("/api/v2/cases/99999/overview").status_code == 404
    h.__exit__(None, None, None)


# ── 2026-11-26 Antigravity 畫面審查實測案例（回歸） ──

def test_group_leader_cannot_load_demo_and_no_residue(tmp_path, monkeypatch):
    import sqlite3
    c = _client(tmp_path, monkeypatch, login="ap05")
    assert c.post("/api/dev-console/v2-demo/load").status_code == 403
    conn = sqlite3.connect(tmp_path / "views.db")
    assert conn.execute("SELECT COUNT(*) FROM cases WHERE case_code = 'DEMO-2026-0074'").fetchone()[0] == 0
    conn.close()
    c.__exit__(None, None, None)


def test_admin_cannot_read_v2_business_data(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, login="admin")
    for path in ("/api/v2/cases", "/api/v2/workbench", "/api/v2/forms", "/api/v2/units"):
        assert c.get(path).status_code == 403, path
    c.__exit__(None, None, None)


def test_period_state_and_kpi_with_several_forms(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    sid = d["pending_settlement"]
    V = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲", "vendor_tax_id": "12345678"}
    units = c.get("/api/v2/units").json()["data"]
    uid = next(u["id"] for u in units if u["code"].startswith("DEMO-"))
    f = c.post("/api/v2/forms", json={"case_id": d["case_id"], "lines": [{"settlement_id": sid, "amount": 5000,
               "cost_target_type": "dept", "unit_master_id": uid, **V}], "payees": []}).json()["data"]
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    p3 = o["periods"][2]
    assert (p3["state"], p3["action"], p3["form_id"]) == ("申請單草稿", "form", f["id"])
    c.post(f"/api/v2/forms/{f['id']}/submit")
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    p3 = o["periods"][2]
    assert p3["state"] == "交件中" and p3["in_progress"] == 5000 and p3["unallocated"] == 15000
    assert o["kpi"]["in_progress"] == 25000 and o["kpi"]["unallocated"] == 15000
    c.__exit__(None, None, None)


def test_returned_period_points_to_form(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    f2 = next(f for f in o["forms"] if f["form_no"].endswith("-02"))
    c.post(f"/api/v2/forms/{f2['id']}/return", json={"reason": "補件"})
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    assert (o["periods"][1]["state"], o["periods"][1]["action"]) == ("已退回", "form")
    c.__exit__(None, None, None)


def test_workbench_w2_has_batch_id_and_mine_filter(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    units = [u for u in c.get("/api/v2/units").json()["data"] if u["code"].startswith("DEMO-")]
    c.post("/api/v2/batches", json={"case_id": d["case_id"], "expense_id": c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]["expenses"][0]["id"],
                                    "items": [{"settlement_id": d["pending_settlement"], "covered_amount": 20000}], "basis_type": "headcount",
                                    "units": [{"unit_master_id": u["id"], "basis_value": 1} for u in units]})
    w = c.get("/api/v2/workbench").json()["data"]
    assert w["lanes"]["W2"][0]["batch_id"] and w["lanes"]["W2"][0]["days"] is not None
    mine = c.get("/api/v2/workbench?mine=true").json()["data"]          # ap04 建過批次 → 算經手
    assert mine["counts"]["W2"] == 2                                  # 示範的影印機案分攤草稿也是 ap04 建的
    c.__exit__(None, None, None)


def test_null_deduction_rejected_and_no_invoice_leak(tmp_path, monkeypatch):
    import sqlite3
    c, d = _loaded(tmp_path, monkeypatch)
    V = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲", "vendor_tax_id": "12345678"}
    units = c.get("/api/v2/units").json()["data"]
    uid = next(u["id"] for u in units if u["code"].startswith("DEMO-"))
    r = c.post("/api/v2/forms", json={"case_id": d["case_id"], "lines": [{"settlement_id": d["pending_settlement"], "amount": 100,
               "cost_target_type": "dept", "unit_master_id": uid, **V}], "payees": [{**V, "tax_withheld": None}]})
    assert r.status_code == 422 and "代扣稅款" in r.json()["detail"]
    conn = sqlite3.connect(tmp_path / "views.db")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (900, 'X-900', '別人', 'someone')")
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (900, 900, 'x')")
    conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                 " VALUES (900, 900, 1, 1, 123.45, 'SECRET-INV')")
    conn.commit()
    conn.close()
    c.__exit__(None, None, None)
    h = _client(tmp_path, monkeypatch, login="ap03")
    r = h.get("/api/v2/settlements/900/remaining")
    assert r.status_code == 403 and "SECRET" not in r.text
    h.__exit__(None, None, None)


def test_department_summary(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    s = c.get("/api/v2/summary").json()["data"]
    assert s["kpi"] == {"claimed": 927000, "sent": 634000, "in_progress": 153000, "unallocated": 134000}
    assert s["cases"] == 10 and s["returned"] == 1 and s["self_checked"] == 1
    assert s["attention"][0]["kind"] == "超過合約"                   # 超過合約永遠排最前面
    assert max(a["days"] or 0 for a in s["attention"]) > 100         # 網路線路月租那幾期卡很久
    assert len(s["departments"]) == 5
    assert sum(x["amount"] for x in s["departments"]) == 634000 + 153000   # 已交會計＋交件中的分攤
    assert [x["amount"] for x in s["departments"]] == sorted((x["amount"] for x in s["departments"]), reverse=True)
    assert sum(h["count"] for h in s["handlers"]) == 18 and {h["handler"] for h in s["handlers"]} == {"ap03", "ap05"}
    assert c.get("/api/v2/summary?year=1999").json()["data"]["kpi"]["claimed"] == 0
    c.__exit__(None, None, None)
    a = _client(tmp_path, monkeypatch, login="admin")
    assert a.get("/api/v2/summary").status_code == 403
    a.__exit__(None, None, None)


def test_summary_merges_same_unit_and_year_filters_everything(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    units = c.get("/api/v2/units").json()["data"]
    V = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲", "vendor_tax_id": "12345678"}
    u = next(x for x in units if x["code"].startswith("DEMO-") and "乙" in x["name"])
    sets = c.get(f"/api/v2/cases/{d['case_id']}/settlements").json()["data"]
    sid = next(s["id"] for s in sets if s["free"] > 0)
    f = c.post("/api/v2/forms", json={"case_id": d["case_id"], "lines": [{"settlement_id": sid, "amount": 5000,
               "cost_target_type": "dept", "unit_master_id": u["id"], **V}], "payees": []}).json()["data"]
    c.post(f"/api/v2/forms/{f['id']}/submit")
    s = c.get("/api/v2/summary").json()["data"]
    names = [x["name"] for x in s["departments"]]
    assert len(names) == len(set(names))                       # 同一單位不會拆兩列
    assert sum(x["amount"] for x in s["departments"]) == 787000 + 5000
    old = c.get("/api/v2/summary?year=1999").json()["data"]
    assert old["returned"] == 0 and old["attention"] == [] and old["handlers"] == [] and old["cases"] == 0
    c.__exit__(None, None, None)


def test_two_invoices_same_period_both_listed(tmp_path, monkeypatch):
    c, d = _loaded(tmp_path, monkeypatch)
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    assert sum(p["claim"] or 0 for p in o["periods"]) == o["kpi"]["claimed"]
    from app import store
    with store.connect() as conn:
        s = conn.execute("SELECT * FROM expense_settlements WHERE invoice_no = 'DEMO-INV-1201'").fetchone()
        conn.execute("INSERT INTO expense_settlements (expense_id, section_id, schedule_id, claim_amount, invoice_no, settle_month)"
                     " VALUES (?, ?, ?, 5000, 'DEMO-INV-1202', ?)", (s["expense_id"], s["section_id"], s["schedule_id"], s["settle_month"]))
        conn.commit()
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    assert sum(p["claim"] or 0 for p in o["periods"]) == o["kpi"]["claimed"] == 65000
    assert all((x["days"] or 0) >= 0 for lane in c.get("/api/v2/workbench").json()["data"]["lanes"].values() for x in lane)
    c.__exit__(None, None, None)
