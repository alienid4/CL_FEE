"""V2 S3/S5：/api/v2 分攤批次與核銷申請單 API（登入、權限、承辦範圍、錯誤碼）。驗收案例 14。"""
import sqlite3

import pytest
from fastapi.testclient import TestClient

VENDOR = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲廠商", "vendor_tax_id": "12345678"}
RATIO = [{"unit_master_id": 101, "basis_value": "60"}, {"unit_master_id": 102, "basis_value": "30"},
         {"unit_master_id": 103, "basis_value": "10"}]


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    path = tmp_path / "api.db"
    monkeypatch.setenv("SQLITE_PATH", str(path))
    from app.main import create_app
    app = create_app()
    seeded = {"done": False}
    clients = []

    def _make(login):
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        if not seeded["done"]:
            conn = sqlite3.connect(path)
            conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap03')")
            conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (80, 'DEMO-2026-0080', '別案', 'someone')")
            conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
            conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (2, 80, '別案費用')")
            for uid, code in [(101, "A01"), (102, "B01"), (103, "C01")]:
                conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, code))
            for sid, eid, amt in [(11, 1, 20000), (31, 2, 5000)]:
                conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount,"
                             " invoice_no) VALUES (?, ?, 1, ?, ?, ?)", (sid, eid, sid, amt, f"INV-{sid}"))
            conn.commit()
            conn.close()
            seeded["done"] = True
        r = c.post("/api/auth/login", json={"username": login, "password": "T3st!Pass"})
        assert r.status_code == 200, r.text
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def ready(c, fid):
    items = c.post(f"/api/v2/forms/{fid}/package").json()["data"]["items"]
    for it in items:
        assert c.post(f"/api/v2/delivery-items/{it['id']}/received", json={"value": True}).status_code == 200
        assert c.post(f"/api/v2/delivery-items/{it['id']}/verified", json={"value": True}).status_code == 200


def _batch_and_form(c):
    b = c.post("/api/v2/batches", json={"case_id": 74, "expense_id": 1, "basis_type": "ratio", "units": RATIO,
                                        "items": [{"settlement_id": 11, "covered_amount": 20000}]})
    assert b.status_code == 201, b.text
    bid = b.json()["data"]["id"]
    assert c.post(f"/api/v2/batches/{bid}/lock").status_code == 200
    f = c.post("/api/v2/forms", json={"case_id": 74, "header": {"settle_month": "2026-11"},
                                      "lines": [{"settlement_id": 11, "amount": 20000, "cost_target_type": "batch",
                                                 "allocation_batch_id": bid, **VENDOR}],
                                      "payees": [{**VENDOR, "tax_withheld": 1000, "nhi_withheld": 200,
                                                  "advance_offset": 300}]})
    assert f.status_code == 201, f.text
    return bid, f.json()["data"]["id"]


def test_assistant_full_flow(make_client):
    c = make_client("ap04")
    bid, fid = _batch_and_form(c)
    assert c.get(f"/api/v2/forms/{fid}").json()["data"]["net_payable"] == 18500
    assert c.post(f"/api/v2/forms/{fid}/submit").json()["data"]["status"] == "submitted"
    assert c.get("/api/v2/settlements/11/remaining").json()["data"]["remaining"] == 0
    assert c.get(f"/api/v2/forms/{fid}/dept-amounts").json()["data"] == {"101": 12000, "102": 6000, "103": 2000}
    r = c.post(f"/api/v2/forms/{fid}/return", json={"reason": "發票日期不符"})
    assert r.json()["data"]["status"] == "returned"
    c.post(f"/api/v2/forms/{fid}/submit")
    assert c.post(f"/api/v2/forms/{fid}/send").status_code == 422          # 交件包還沒整理
    ready(c, fid)
    assert c.post(f"/api/v2/forms/{fid}/send").json()["data"]["status"] == "sent_to_accounting"
    assert c.post(f"/api/v2/forms/{fid}/void", json={"reason": "寄錯"}).status_code == 403   # 助理不能撤回已交會計
    boss = make_client("ap06")                                                                  # 部長可以
    assert boss.post(f"/api/v2/forms/{fid}/void", json={"reason": "寄錯"}).json()["data"]["status"] == "void"
    assert [x["id"] for x in c.get("/api/v2/forms?case_id=74").json()["data"]] == [fid]
    assert c.get(f"/api/v2/batches/{bid}/impact").json()["data"]["forms"] == []


def test_business_errors_map_to_422_and_404(make_client):
    c = make_client("ap04")
    r = c.post("/api/v2/forms", json={"case_id": 74, "lines": [{"settlement_id": 31, "amount": 1, "cost_target_type": "dept",
                                                                "unit_master_id": 101, **VENDOR}], "payees": []})
    assert r.status_code == 422 and "不屬於" in r.json()["detail"]
    assert c.get("/api/v2/forms/9999").status_code == 404
    assert c.post("/api/v2/batches/9999/lock").status_code == 404


def test_case14_handler_sees_only_own_cases(make_client):
    admin_side = make_client("ap04")
    other = admin_side.post("/api/v2/forms", json={"case_id": 80, "lines": [{"settlement_id": 31, "amount": 100,
                            "cost_target_type": "dept", "unit_master_id": 101, **VENDOR}], "payees": []})
    assert other.status_code == 201, other.text
    oid = other.json()["data"]["id"]
    h = make_client("ap03")                     # 承辦，只負責案件 74
    assert h.get(f"/api/v2/forms/{oid}").status_code == 403
    r = h.post("/api/v2/forms", json={"case_id": 80, "lines": [{"settlement_id": 31, "amount": 100,
               "cost_target_type": "dept", "unit_master_id": 101, **VENDOR}], "payees": []})
    assert r.status_code == 403
    assert all(x["case_id"] == 74 for x in h.get("/api/v2/forms").json()["data"])
    mine = h.post("/api/v2/forms", json={"case_id": 74, "lines": [{"settlement_id": 11, "amount": 100,
                  "cost_target_type": "dept", "unit_master_id": 101, **VENDOR}], "payees": []})
    assert mine.status_code == 201, mine.text
    fid = mine.json()["data"]["id"]
    h.post(f"/api/v2/forms/{fid}/submit")
    assert h.post(f"/api/v2/forms/{fid}/return", json={"reason": "x"}).status_code == 403   # 承辦不能退回
    assert h.post(f"/api/v2/forms/{fid}/send").status_code == 403                             # 承辦不能交會計
    pkg = h.post(f"/api/v2/forms/{fid}/package").json()["data"]["items"]
    assert h.post(f"/api/v2/delivery-items/{pkg[0]['id']}/received", json={"value": True}).status_code == 200
    assert h.post(f"/api/v2/delivery-items/{pkg[0]['id']}/verified", json={"value": True}).status_code == 403  # 承辦不能核對
    ready(admin_side, fid)
    assert admin_side.post(f"/api/v2/forms/{fid}/send").status_code == 200
    r = h.post(f"/api/v2/forms/{fid}/void", json={"reason": "錯"})
    assert r.status_code == 403 and "部長" in r.json()["detail"]                              # 已交會計只有主管能作廢


def test_cio_is_read_only(make_client):
    c = make_client("ap01")
    r = c.post("/api/v2/batches", json={"case_id": 74, "expense_id": 1, "items": [], "units": RATIO})
    assert r.status_code == 403
    assert c.get("/api/v2/forms").status_code == 200


def test_requires_login(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "anon.db"))
    from app.main import create_app
    with TestClient(create_app()) as c:
        assert c.get("/api/v2/forms").status_code == 401


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

def test_handler_cannot_touch_batches(make_client):
    a = make_client("ap04")
    bid, _ = _batch_and_form(a)
    h = make_client("ap03")
    assert h.post(f"/api/v2/batches/{bid}/void", json={"reason": "x"}).status_code == 403
    assert h.post(f"/api/v2/batches/{bid}/candidate", json={}).status_code == 403
    assert h.post("/api/v2/batches", json={"case_id": 74, "expense_id": 1, "units": RATIO,
                                           "items": [{"settlement_id": 11, "covered_amount": 1}]}).status_code == 403
    assert h.get(f"/api/v2/batches/{bid}").status_code == 200          # 看可以


def test_admin_is_not_manager(make_client):
    a = make_client("ap04")
    _, fid = _batch_and_form(a)
    a.post(f"/api/v2/forms/{fid}/submit")
    ready(a, fid)
    assert a.post(f"/api/v2/forms/{fid}/send").status_code == 200
    adm = make_client("admin")
    r = adm.post(f"/api/v2/forms/{fid}/void", json={"reason": "x"})
    assert r.status_code == 403


def test_huge_ids_are_404_not_500(make_client):
    c = make_client("ap04")
    big = 99999999999999999999
    assert c.get(f"/api/v2/batches/{big}").status_code == 404
    assert c.get(f"/api/v2/forms/{big}").status_code == 404
    assert c.post("/api/v2/batches", json={"case_id": big, "expense_id": 1, "units": RATIO,
                                           "items": [{"settlement_id": 11, "covered_amount": 1}]}).status_code == 422


def test_put_header_only_keeps_lines(make_client):
    c = make_client("ap04")
    _, fid = _batch_and_form(c)
    r = c.put(f"/api/v2/forms/{fid}", json={"header": {"note": "只改備註"}})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["note"] == "只改備註" and len(d["lines"]) == 1 and d["total_amount"] == 20000


def test_bool_amount_rejected(make_client):
    c = make_client("ap04")
    r = c.post("/api/v2/batches", json={"case_id": 74, "expense_id": 1, "units": RATIO,
                                        "items": [{"settlement_id": 11, "covered_amount": True}]})
    assert r.status_code == 422


def test_body_fk_not_found_is_422_and_path_is_404(make_client):
    c = make_client("ap04")
    r = c.post("/api/v2/batches", json={"case_id": 74, "expense_id": 1, "units": RATIO,
                                        "items": [{"settlement_id": 9999, "covered_amount": 1}]})
    assert r.status_code == 422
    assert c.get("/api/v2/settlements/9999/remaining").status_code == 404
