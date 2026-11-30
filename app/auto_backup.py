"""自動備份（2026-11-30）：每天定時把資料庫用 SQLite 線上備份 API 存一份，保留 N 天。

- 設定在網頁「系統設定」調（啟用、幾點、保留幾天），存在 settings 表，不用改設定檔。
- 備份位置：環境變數 BACKUP_DIR；沒設就放在資料庫同一層的 backups/。（開機必需的路徑，設定頁唯讀顯示）
- 只刪自己產生的檔（fee_YYYYMMDD_HHMMSS*.db），而且至少留最近 MIN_KEEP 份，不碰資料夾裡其他東西。
- 排程每分鐘看一次；同一天只排程備一次（以 auto_backup_last_sched_day 為準，手動備份不會讓當天排程跳過）。
- 失敗：寫進設定頁顯示的「最近一次失敗」，同時印到 stderr（Red Hat 上會進 journald：journalctl -u clfee）。
- 環境變數 AUTO_BACKUP=0 時不啟動排程執行緒（測試用）。服務只跑單一 worker；多 worker 要改用跨行程鎖。
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .settings import get_settings
from .store import backup_database, read_settings, write_settings

KEYS = ("auto_backup_enabled", "auto_backup_hour", "auto_backup_keep_days")
STATUS_KEYS = ("auto_backup_last_at", "auto_backup_last_file", "auto_backup_last_error", "auto_backup_last_sched_day")
DEFAULTS = {"auto_backup_enabled": "1", "auto_backup_hour": "2", "auto_backup_keep_days": "30"}
NAME_RE = re.compile(r"^fee_(\d{8}_\d{6})(?:_\d+)?\.db$")
MIN_KEEP = 7

_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None


def _log(msg: str) -> None:
    print(f"[auto-backup] {datetime.now():%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)


def _save(values: dict[str, str]) -> None:
    """記狀態；連這個都寫不進去（磁碟滿、鎖住）時只記 log，不讓呼叫端炸掉。"""
    try:
        write_settings(values)
    except Exception as exc:  # noqa: BLE001
        _log(f"狀態寫不進資料庫：{exc}")


def backup_dir() -> Path:
    d = os.getenv("BACKUP_DIR", "").strip()
    return Path(d) if d else Path(get_settings().database_path).resolve().parent / "backups"


def config() -> dict[str, Any]:
    raw = read_settings(list(KEYS) + list(STATUS_KEYS))

    def num(k: str, lo: int, hi: int) -> int:
        v = raw.get(k)
        try:
            n = int(str(DEFAULTS[k] if v in (None, "") else v))
        except ValueError:
            n = int(DEFAULTS[k])
        return min(max(n, lo), hi)

    en = raw.get("auto_backup_enabled")
    return {
        "enabled": str(DEFAULTS["auto_backup_enabled"] if en in (None, "") else en) == "1",
        "hour": num("auto_backup_hour", 0, 23),
        "keep_days": num("auto_backup_keep_days", 1, 365),
        "last_at": raw.get("auto_backup_last_at") or "",
        "last_file": raw.get("auto_backup_last_file") or "",
        "last_error": raw.get("auto_backup_last_error") or "",
        "last_sched_day": raw.get("auto_backup_last_sched_day") or "",
        "dir": str(backup_dir()),
        "running": _lock.locked(),
    }


def health() -> dict[str, Any]:
    """給 /health 用的精簡狀態（不含路徑）：監控可以抓 ok=false 告警。超過 48 小時沒成功備份或最近一次失敗＝不 ok。"""
    try:
        cfg = config()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"讀不到備份狀態：{exc}"}
    hours = None
    if cfg["last_at"]:
        try:
            hours = round((datetime.now() - datetime.strptime(cfg["last_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600, 1)
        except ValueError:
            pass
    ok = (not cfg["enabled"]) or (hours is not None and hours <= 48 and not cfg["last_error"])
    return {"ok": ok, "enabled": cfg["enabled"], "last_at": cfg["last_at"], "hours_since": hours,
            "last_error": bool(cfg["last_error"])}


def is_due(now: datetime, cfg: dict[str, Any]) -> bool:
    if not cfg["enabled"] or now.hour < cfg["hour"]:
        return False
    return cfg.get("last_sched_day", "") != now.strftime("%Y-%m-%d")


def prune(folder: Path, keep_days: int, now: datetime, min_keep: int = MIN_KEEP) -> list[str]:
    """刪超過保留天數的舊備份，但永遠留最近 min_keep 份（備份停了很久再恢復，不會一口氣刪光）。"""
    files = []
    for f in folder.glob("fee_*.db"):
        m = NAME_RE.match(f.name)
        if not m:
            continue
        try:
            files.append((datetime.strptime(m.group(1), "%Y%m%d_%H%M%S"), f))
        except ValueError:
            continue
    files.sort(reverse=True)
    cutoff = now - timedelta(days=keep_days)
    removed = []
    for when, f in files[min_keep:]:
        if when < cutoff:
            try:
                f.unlink()
                removed.append(f.name)
            except OSError as exc:
                _log(f"舊備份刪不掉 {f.name}：{exc}")
    return removed


def run_backup(now: datetime | None = None, scheduled: bool = False, wait: bool = False) -> dict[str, Any]:
    """備份一次。已經有一份在跑：wait=False 直接回 busy（給「立即備份」按鈕），不排隊重做。"""
    if not _lock.acquire(blocking=wait):
        return {"ok": False, "busy": True, "error": "已經有一份備份正在進行，請稍候"}
    try:
        now = now or datetime.now()
        cfg = config()
        folder = backup_dir()
        base = f"fee_{now:%Y%m%d_%H%M%S}"
        final = folder / f"{base}.db"
        n = 2
        while final.exists():                      # 同一秒按兩次也不會蓋掉前一份
            final = folder / f"{base}_{n}.db"
            n += 1
        tmp = final.with_name(final.name + ".part")
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            backup_database(str(tmp))
            os.chmod(tmp, 0o600)                   # 備份檔有全部財務資料，只給服務帳號讀
            chk = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            try:
                res = chk.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                chk.close()
            if res != "ok":
                raise RuntimeError(f"備份檔檢查沒過：{res}")
            os.replace(tmp, final)
            removed = prune(folder, cfg["keep_days"], now)
            vals = {"auto_backup_last_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "auto_backup_last_file": final.name, "auto_backup_last_error": ""}
            if scheduled:
                vals["auto_backup_last_sched_day"] = now.strftime("%Y-%m-%d")
            _save(vals)
            return {"ok": True, "file": final.name, "dir": str(folder), "size": final.stat().st_size,
                    "removed": removed}
        except Exception as exc:  # noqa: BLE001 — 失敗要記下來給人看，不能讓執行緒死掉
            for f in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
            _log(f"備份失敗：{exc}")
            _save({"auto_backup_last_error": f"{now:%Y-%m-%d %H:%M} {exc}"[:500]})
            return {"ok": False, "error": str(exc), "dir": str(folder)}
    finally:
        _lock.release()


def _loop() -> None:
    fail_hour = ""
    while not _stop.wait(60):
        try:
            now = datetime.now()
            cfg = config()
            # 失敗後同一小時內不重試（錯誤已記在設定頁與 journald），下一小時再試
            if is_due(now, cfg) and fail_hour != now.strftime("%Y-%m-%d %H"):
                r = run_backup(now, scheduled=True, wait=True)
                if not r["ok"]:
                    fail_hour = now.strftime("%Y-%m-%d %H")
        except Exception as exc:  # noqa: BLE001
            _log(f"排程檢查出錯：{exc}")


def start() -> None:
    global _thread
    if os.getenv("AUTO_BACKUP", "1") == "0" or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="auto-backup", daemon=True)
    _thread.start()


def stop(timeout: float = 30) -> None:
    """服務關閉時呼叫：不再排新的，正在跑的那份等它做完（最多 timeout 秒）。"""
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout)
