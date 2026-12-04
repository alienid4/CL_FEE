"""產生 docs/開發者手冊.html：API 清單、資料字典、決策紀錄、待辦、測試清單，全部從程式本身抽出來。

用法（專案根目錄）：
    python scripts/gen_dev_handbook.py

- 用一個暫存的空資料庫啟動 app（不碰 data/ 裡的真資料），讀 FastAPI 路由與 SQLite 結構。
- 手寫的說明（開發流程、業務規則、雷區）在 docs/dev_handbook_template.html，資料以 JSON 塞進 __DATA__。
- 改了 API 或資料表之後重跑一次，手冊就跟程式一致。
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

tmp = tempfile.mkdtemp(prefix="clfee_handbook_")
DB = os.path.join(tmp, "handbook.db")
os.environ["SQLITE_PATH"] = DB
os.environ.setdefault("AUTO_BACKUP", "0")
os.environ.setdefault("PILOT_PASSWORDLESS", "0")
for u in ("AP01", "AP02", "AP03", "AP04", "AP05", "AP06", "ADMIN"):
    os.environ.setdefault(f"{u}_PASSWORD", "handbook-only")

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


def first_line(text: str | None) -> str:
    return (text or "").strip().split("\n")[0].strip()


def leading_comment(fn) -> str:
    """路由函式沒有 docstring 時，取函式內第一行 # 註解（這個專案習慣這樣寫）。"""
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        return ""
    lines = src.split("\n")
    body = next((i + 1 for i, l in enumerate(lines) if re.match(r"\s*(async\s+)?def ", l)
                 or (i and re.search(r"\)\s*(->.*)?:\s*(#.*)?$", l) and "def " in "".join(lines[:i + 1]))), 1)
    # def 那行（或多行參數最後一行）結尾的 # 註解也算
    tail = re.search(r":\s*#\s*(.+)$", lines[body - 1])
    if tail:
        return tail.group(1).strip()
    for line in lines[body:body + 6]:
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()
    return ""


def routes(app) -> list[dict]:
    out = []
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith("/api"):
            continue
        fn = r.endpoint
        mod = fn.__module__.replace("app.", "")
        desc = first_line(fn.__doc__) or leading_comment(fn)
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            out.append({"method": m, "path": r.path, "module": mod, "func": fn.__name__, "desc": desc,
                        "group": r.path.split("/")[3 if r.path.startswith("/api/v2/") else 2] if r.path.count("/") >= 2 else ""})
    out.sort(key=lambda x: (x["path"], x["method"]))
    return out


def table_comments() -> dict[str, str]:
    """從建表 SQL 前一行的 -- 註解或 Python # 註解抓表說明（抓不到就空白）。"""
    notes: dict[str, str] = {}
    for f in (ROOT / "app").glob("*.py"):
        lines = f.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            m = re.search(r"CREATE TABLE IF NOT EXISTS ([a-z_0-9]+)", line)
            if not m or m.group(1) in notes:
                continue
            for j in range(i - 1, max(i - 4, -1), -1):
                s = lines[j].strip()
                if s.startswith(("--", "#")):
                    notes[m.group(1)] = s.lstrip("-#").strip()
                    break
                if s and not s.startswith(('"""', "'''", "conn.execute", "cur.execute")):
                    break
    return notes


def schema(db: str) -> list[dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    notes = table_comments()
    tables = []
    for (name, sql) in con.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        cols = [dict(r) for r in con.execute(f"PRAGMA table_info('{name}')")]
        fks = {r["from"]: f'{r["table"]}.{r["to"]}' for r in con.execute(f"PRAGMA foreign_key_list('{name}')")}
        idx = [r["name"] for r in con.execute(f"PRAGMA index_list('{name}')") if not r["name"].startswith("sqlite_autoindex")]
        checks = re.findall(r"CHECK\s*\((.*?)\)\s*(?:,|\n|$)", sql or "")
        tables.append({
            "name": name, "note": notes.get(name, ""),
            "cols": [{"name": c["name"], "type": c["type"], "notnull": bool(c["notnull"]), "pk": bool(c["pk"]),
                      "default": c["dflt_value"], "fk": fks.get(c["name"], "")} for c in cols],
            "indexes": idx, "checks": [c.strip()[:160] for c in checks],
        })
    con.close()
    return tables


def tests() -> list[dict]:
    out = []
    for f in sorted((ROOT / "tests").glob("test_*.py")):
        src = f.read_text(encoding="utf-8")
        try:
            doc = first_line(ast.get_docstring(ast.parse(src)))
        except SyntaxError:
            doc = ""
        out.append({"file": f.name, "count": len(re.findall(r"^\s*(?:async\s+)?def test_", src, re.M)), "doc": doc})
    return out


def main() -> None:
    app = create_app()
    with TestClient(app):          # 觸發 lifespan：建表
        api = routes(app)
    data = {
        "build": re.search(r'^BACKEND_BUILD = "([^"]+)"', (ROOT / "app/main.py").read_text(encoding="utf-8"), re.M).group(1),
        "api": api,
        "tables": schema(DB),
        "decisions": json.loads((ROOT / ".project/decisions.json").read_text(encoding="utf-8"))["decisions"],
        "backlog": json.loads((ROOT / ".project/backlog.json").read_text(encoding="utf-8")),
        "tests": tests(),
    }
    tpl = (ROOT / "docs/dev_handbook_template.html").read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    out = ROOT / "docs/開發者手冊.html"
    out.write_text(tpl.replace("__DATA__", blob), encoding="utf-8", newline="\n")
    print(f"{out}  API {len(api)} 支、資料表 {len(data['tables'])} 張、決策 {len(data['decisions'])} 條、測試檔 {len(data['tests'])} 個")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
