"""2026-11-29 全系統檢查後修的 5 個高嚴重度問題。"""
import os
import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

PW = "T3st!Pass"


def _client(tmp_path, monkeypatch):
    monkeypatch.delenv("PILOT_PASSWORDLESS", raising=False)
    os.environ["SQLITE_PATH"] = str(tmp_path / "fix.db")
    from app.main import create_app
    return TestClient(create_app())


def _login(c, u):
    assert c.post("/api/auth/login", json={"username": u, "password": PW}).status_code == 200


def test_lists_return_more_than_100(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        conn = sqlite3.connect(tmp_path / "fix.db")
        conn.executemany("INSERT INTO budgets (budget_code, amount, fiscal_year) VALUES (?, 1, '2026')",
                         [(f"B{i:04d}",) for i in range(150)])
        conn.commit()
        conn.close()
        _login(c, "ap02")
        assert len(c.get("/api/budgets").json()["data"]) == 150     # 原本只回 100 筆


def test_handler_cannot_use_handover_or_cross_links(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        _login(c, "ap03")
        body = {"from_name": "甲", "to_name": "乙", "include_closed": False, "reason": "x"}
        assert c.post("/api/handover/apply", json=body).status_code == 403
        assert c.get("/api/cross-links").status_code == 403
        assert c.get("/api/personnel-workload").status_code == 403


def test_db_account_listed_and_can_login_in_password_mode(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        _login(c, "admin")
        r = c.post("/api/admin/users", json={"username": "newbie", "role_code": "handler", "display_name": "新同仁",
                                              "password": "Xy9!long-pass"})
        assert r.status_code == 201, r.text
        c.post("/api/auth/logout")
        opt = c.get("/api/auth/options").json()["data"]
        assert opt["passwordless"] is False
        assert "newbie" in {a["username"] for a in opt["accounts"]}   # 正式模式也選得到
        assert c.post("/api/auth/login", json={"username": "newbie", "password": "wrong"}).status_code == 401
        assert c.post("/api/auth/login", json={"username": "newbie", "password": "Xy9!long-pass"}).status_code == 200


def test_expense_section_form_has_no_undefined_variable():
    js = (Path(__file__).resolve().parents[1] / "app" / "web" / "app.js").read_text(encoding="utf-8")
    assert 'f.querySelector("[data-sec-carry]")' not in js
    assert 'form.querySelector("[data-sec-carry]")' in js


def test_service_script_defaults_to_password_mode():
    ps = (Path(__file__).resolve().parents[1] / "notebook-package" / "service.ps1").read_text(encoding="utf-8-sig")
    assert "1qaz@WSX" not in ps
    assert "PILOT_PASSWORDLESS=0" in ps and "PILOT_PASSWORDLESS=1" not in ps
    assert re.search(r'"AP05", "AP06", "ADMIN"', ps)
