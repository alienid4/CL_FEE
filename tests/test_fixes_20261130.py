"""2026-11-30 修的 4 個中嚴重度問題：刪除確認、組別不混進單位、維運指令限管理員、自動備份。"""
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

PW = "T3st!Pass"
ROOT = Path(__file__).resolve().parents[1]


def _client(tmp_path, monkeypatch):
    monkeypatch.delenv("PILOT_PASSWORDLESS", raising=False)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    os.environ["SQLITE_PATH"] = str(tmp_path / "fix.db")
    from app.main import create_app
    return TestClient(create_app())


def _login(c, u):
    assert c.post("/api/auth/login", json={"username": u, "password": PW}).status_code == 200


def test_case_delete_and_disable_ask_first():
    js = (ROOT / "app" / "web" / "app.js").read_text(encoding="utf-8")
    block = js
    d = block.index('await api(`/api/cases/${id}`, { method: "DELETE" })')
    assert "window.confirm(`再次確認" in block[d - 400:d]
    s = block.index('await api(`/api/cases/${id}/disable`')
    assert "window.confirm(`確定停用" in block[s - 300:s]


def test_team_budget_not_mixed_with_units(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        conn = sqlite3.connect(tmp_path / "fix.db")
        conn.execute("INSERT INTO budgets (budget_code, unit_name, amount, fiscal_year) VALUES ('B1','投資部',100,2026)")
        conn.execute("INSERT INTO budgets (budget_code, unit_name, team_name, amount, fiscal_year) "
                     "VALUES ('B2','','系統組',50,2026)")
        conn.commit()
        conn.close()
        _login(c, "ap01")
        from app import store
        rows = {r["unit"]: (r["budget"], r["level"]) for r in store.unit_budget_vs_actual(2026)["rows"]}
        assert rows == {"投資部": (100, "unit"), "組別：系統組": (50, "team")}


def test_budget_book_puts_group_in_team_name():
    from app.legacy_import import BUDGET_FIELDS
    src = (ROOT / "app" / "legacy_import.py").read_text(encoding="utf-8")
    assert '"unit_name": grp' not in src
    assert src.count('"unit_name": "", "team_name": grp') == 2
    assert "team_name" in BUDGET_FIELDS


def test_dev_console_real_run_admin_only(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        _login(c, "ap02")    # 助理：狀態、試跑、執行都不行
        assert c.get("/api/dev-console/status").status_code == 403
        assert c.post("/api/dev-console/run", json={"command_id": "profile", "dry_run": False}).status_code == 403
        assert c.post("/api/dev-console/run", json={"command_id": "profile", "dry_run": True}).status_code == 403
        c.post("/api/auth/logout")
        _login(c, "admin")
        assert c.post("/api/dev-console/run", json={"command_id": "profile", "dry_run": True}).status_code == 200
        monkeypatch.setenv("APP_ENV", "production")   # 正式環境不能真正執行
        assert c.post("/api/dev-console/run", json={"command_id": "profile", "dry_run": False}).status_code == 403


def test_backup_now_and_settings(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        _login(c, "admin")
        s = c.get("/api/admin/settings").json()["data"]
        assert s["auto_backup_enabled"] == "1" and s["auto_backup_hour"] == "2" and s["auto_backup_keep_days"] == "30"
        r = c.post("/api/admin/backup-now")
        assert r.status_code == 200, r.text
        f = tmp_path / "bk" / r.json()["data"]["file"]
        assert f.exists()
        chk = sqlite3.connect(f)
        assert chk.execute("SELECT count(*) FROM budgets").fetchone()[0] == 0
        chk.close()
        s = c.get("/api/admin/settings").json()["data"]
        assert s["auto_backup_status"]["last_file"] == f.name
        assert r.json()["data"]["status"]["last_file"] == f.name
        hb = c.get("/health").json()["backup"]
        assert hb["ok"] is True and hb["hours_since"] is not None and "dir" not in hb
        assert (f.stat().st_mode & 0o077) == 0 or os.name == "nt"
        assert c.patch("/api/admin/settings", json={"auto_backup_hour": ""}).status_code == 200   # 空白＝不改
        assert c.patch("/api/admin/settings", json={"auto_backup_hour": 25}).status_code == 422
        assert c.patch("/api/admin/settings", json={"auto_backup_hour": "3", "auto_backup_keep_days": "7",
                                                     "auto_backup_enabled": "0"}).status_code == 200
        s = c.get("/api/admin/settings").json()["data"]
        assert (s["auto_backup_enabled"], s["auto_backup_hour"], s["auto_backup_keep_days"]) == ("0", "3", "7")
        c.post("/api/auth/logout")
        _login(c, "ap01")
        assert c.post("/api/admin/backup-now").status_code == 403


def test_prune_and_due(tmp_path):
    from app import auto_backup
    now = datetime(2026, 11, 30, 3, 0, 0)
    old = tmp_path / f"fee_{now - timedelta(days=40):%Y%m%d_%H%M%S}.db"
    new = tmp_path / f"fee_{now - timedelta(days=1):%Y%m%d_%H%M%S}.db"
    other = tmp_path / "fee_important.db"
    for f in (old, new, other):
        f.write_bytes(b"x")
    assert auto_backup.prune(tmp_path, 30, now, min_keep=1) == [old.name]
    assert auto_backup.prune(tmp_path, 30, now) == []          # 預設至少留 7 份
    assert new.exists() and other.exists()
    cfg = {"enabled": True, "hour": 2, "last_sched_day": "2026-11-29"}
    assert auto_backup.is_due(now, cfg)
    assert not auto_backup.is_due(now.replace(hour=1), cfg)
    assert not auto_backup.is_due(now, {**cfg, "last_sched_day": "2026-11-30"})
    assert not auto_backup.is_due(now, {**cfg, "enabled": False})
