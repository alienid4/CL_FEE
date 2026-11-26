"""V2 S8：示範資料（跟設計稿同一套情境），可重複載入、清空只刪 DEMO、走正式服務層。"""
import sqlite3

from fastapi.testclient import TestClient


def _client(tmp_path, monkeypatch, login="ap04"):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "seed.db"))
    from app.main import create_app
    c = TestClient(create_app())
    c.__enter__()
    if login:
        c.post("/api/auth/login", json={"username": login, "password": "T3st!Pass"})
    return c


def test_load_builds_design_scenario(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.post("/api/dev-console/v2-demo/load")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    forms = c.get(f"/api/v2/forms?case_id={d['case_id']}").json()["data"]
    by_no = {f["form_no"]: f for f in forms}
    assert by_no["RMB-2026-0074-01"]["status"] == "sent_to_accounting"
    f2 = by_no["RMB-2026-0074-02"]
    assert f2["status"] == "submitted" and f2["net_payable"] == 18500
    pkg = c.get(f"/api/v2/forms/{f2['id']}/package").json()["data"]
    assert pkg["ready"] is False and len(pkg["missing"]) == 2
    assert c.get(f"/api/v2/settlements/{d['pending_settlement']}/remaining").json()["data"]["remaining"] == 20000
    assert c.get("/api/dev-console/v2-demo/status").json()["data"]["loaded"] is True
    c.__exit__(None, None, None)


def test_load_twice_and_clear_only_demo(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    c.post("/api/cases", json={"case_code": "REAL-001", "title": "真的案件"})
    c.post("/api/dev-console/v2-demo/load")
    assert c.post("/api/dev-console/v2-demo/load").status_code == 200      # 可以重按
    conn = sqlite3.connect(tmp_path / "seed.db")
    assert conn.execute("SELECT COUNT(*) FROM reimbursement_forms").fetchone()[0] == 12   # 重按不會變兩倍
    assert conn.execute("SELECT COUNT(*) FROM cases WHERE case_code LIKE 'DEMO-2026-%'").fetchone()[0] == 8
    conn.close()
    c.post("/api/dev-console/demo-data/clear")                              # V1 清空也會把 V2 示範清掉
    conn = sqlite3.connect(tmp_path / "seed.db")
    for t in ("reimbursement_forms", "allocation_batches", "delivery_items", "expense_settlements", "expense_schedules"):
        assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
    assert conn.execute("SELECT COUNT(*) FROM unit_master WHERE canonical_code LIKE 'DEMO-%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM budgets WHERE budget_code LIKE 'DEMO-BUD-0%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM projects WHERE project_code LIKE 'DEMO-PRJ-0%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cases WHERE case_code = 'REAL-001'").fetchone()[0] == 1
    conn.close()
    c.__exit__(None, None, None)


def test_handler_and_cio_cannot_load(tmp_path, monkeypatch):
    h = _client(tmp_path, monkeypatch, login="ap03")
    assert h.post("/api/dev-console/v2-demo/load").status_code == 403
    h.__exit__(None, None, None)
    cio = _client(tmp_path, monkeypatch, login="ap01")
    assert cio.post("/api/dev-console/v2-demo/load").status_code == 403
    cio.__exit__(None, None, None)


def test_ten_cases_cover_each_scenario(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    d = c.post("/api/dev-console/v2-demo/load").json()["data"]
    assert len(d["other_cases"]) == 7
    stages = {x["case_code"]: x["stage"] for x in c.get("/api/v2/cases").json()["data"]}
    assert stages["DEMO-2026-0079"] == "預算階段" and stages["DEMO-2026-0080"] == "專案進行中"
    assert stages["DEMO-2026-0081"] == "合約已簽、還沒請款" and stages["DEMO-2026-0074"] == "核銷中"
    assert stages["DEMO-2026-0077"] == "已全部交會計"
    lights = set()
    for code in ("DEMO-2026-0074", "DEMO-2026-0075", "DEMO-2026-0076", "DEMO-2026-0077", "DEMO-2026-0081"):
        cid = next(x["id"] for x in c.get("/api/v2/cases").json()["data"] if x["case_code"] == code)
        lights |= {k["expiry_light"] for k in c.get(f"/api/v2/cases/{cid}/overview").json()["data"]["contracts"]}
    assert lights == {"red", "yellow", "green", "gray", "none"}          # 合約到期燈號每一種都有示範
    o = c.get(f"/api/v2/cases/{d['case_id']}/overview").json()["data"]
    assert o["budgets"][0]["budget_code"] == "DEMO-BUD-0074"
    status = {f["status"] for f in c.get("/api/v2/forms").json()["data"]}
    assert {"draft", "submitted", "returned", "sent_to_accounting"} <= status
    assert len([u for u in c.get("/api/v2/units").json()["data"] if u["code"].startswith("DEMO-")]) == 5
    c.__exit__(None, None, None)
