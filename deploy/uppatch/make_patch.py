"""產生 up-patch 用的 patch_clfee_<版本>_<時間>.tar.gz（開發機上跑，Windows／Linux 都可以）。

用法：
    python deploy/uppatch/make_patch.py              # 打包 HEAD（只收已 commit 的檔）
    python deploy/uppatch/make_patch.py --ref main   # 打包指定的分支／tag／commit
    python deploy/uppatch/make_patch.py --out dist   # 放到別的資料夾（預設 dist/）

包的長相（第一層只有一個目錄，up-patch 會進去跑 ./patch.sh）：
    patch_clfee_0.99.2_202612011530/
        patch.sh          deploy/uppatch/patch.sh
        SHA256SUMS        src/ 底下每個檔的 sha256（patch.sh 會逐一核對）
        src/              這個 commit 的程式（git archive，不含 tests），加一個 .clfee_source 記 commit
另外產生同名的 .sha256，給下載的人核對整包。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKIP_PREFIXES = ("tests/",)          # 安裝程式本來就不會裝 tests，包小一點
# 只給 --src-dir（測試）用：資料夾裡可能有本機資料庫、密碼、舊包，一律不打包
DIR_SKIP = (".git/", "tests/", "data/", "dist/", "venv/", ".venv/", "logs/", "backups/", "node_modules/", ".pytest_cache/")
DIR_SKIP_SUFFIX = (".db", ".db-wal", ".db-shm", ".db-journal", ".part")
TAIPEI = dt.timezone(dt.timedelta(hours=8))


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True).stdout


def from_git(ref: str) -> tuple[list[tuple[str, bytes, bool]], str, str]:
    if git("status", "--porcelain", "--untracked-files=no").strip():
        print("注意：有改了還沒 commit 的檔，這些改動不會進包（包的是已 commit 的 " + ref + "）", file=sys.stderr)
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    when = git("show", "-s", "--format=%cI", sha).decode().strip()
    src_tar = tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", sha)))
    files: list[tuple[str, bytes, bool]] = []          # (src 內路徑, 內容, 可執行)
    for ti in src_tar.getmembers():
        if ti.name == "pax_global_header" or ti.isdir():
            continue
        if not ti.isfile():
            sys.exit(f"repo 裡有不是一般檔案的東西（連結？）：{ti.name}；patch.sh 會拒收，先拿掉")
        if ti.name.startswith(SKIP_PREFIXES):
            continue
        data = src_tar.extractfile(ti).read()
        files.append((ti.name, data, bool(ti.mode & 0o111) or ti.name.endswith(".sh")))
    return files, sha, when


def from_dir(root: Path) -> tuple[list[tuple[str, bytes, bool]], str, str]:
    """測試用：直接拿一個資料夾打包（不經過 git）。"""
    files = []
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root).as_posix()
        if f.is_dir() or rel.startswith(DIR_SKIP) or rel.endswith(DIR_SKIP_SUFFIX) or "__pycache__" in rel \
                or rel == ".env" or rel.startswith(".env."):
            continue
        if f.is_symlink() or not f.is_file():
            sys.exit(f"不是一般檔案：{rel}")
        files.append((rel, f.read_bytes(), rel.endswith(".sh")))
    return files, "0" * 40, dt.datetime.now(TAIPEI).isoformat(timespec="seconds")


def build(ref: str, out_dir: Path, now: dt.datetime | None = None, src_dir: Path | None = None) -> Path:
    files, sha, when = from_dir(src_dir) if src_dir else from_git(ref)
    by_path = {p: d for p, d, _ in files}
    for need in ("app/main.py", "deploy/uppatch/patch.sh", "deploy/linux/install.sh", "deploy/linux/update.sh"):
        if need not in by_path:
            sys.exit(f"少了 {need}，不能打包")
    if ".clfee_source" in by_path:
        sys.exit("repo 裡不應該有 .clfee_source（打包時才產生），先拿掉")
    crlf = [p for p in by_path if p.startswith("deploy/") and p.endswith(".sh") and b"\r" in by_path[p]]
    if crlf:
        sys.exit("這些 .sh 有 Windows 換行（CRLF），到 Linux 會跑不起來：" + "、".join(crlf))
    main_py = by_path["app/main.py"].decode("utf-8")
    m = re.search(r'^BACKEND_BUILD = ["\']v(\d+\.\d+\.\d+)[" ·]', main_py, re.M)
    if not m:
        sys.exit("讀不到 app/main.py 的 BACKEND_BUILD 版號")
    ver = m.group(1)
    stamp = (now or dt.datetime.now(TAIPEI)).strftime("%Y%m%d%H%M")
    name = f"patch_clfee_{ver}_{stamp}"

    patch_sh = by_path["deploy/uppatch/patch.sh"]
    files.append((".clfee_source", f"{sha[:12]} {when}\n".encode(), False))
    files.sort()

    sums = "".join(f"{hashlib.sha256(d).hexdigest()}  src/{p}\n" for p, d, _ in files).encode()

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name}.tar.gz"
    tmp = out_dir / f"{name}.tar.gz.tmp"
    mtime = int(dt.datetime.fromisoformat(when).timestamp())
    with tarfile.open(tmp, "w:gz", format=tarfile.GNU_FORMAT) as tar:
        def add(path: str, data: bytes | None, mode: int) -> None:
            ti = tarfile.TarInfo(f"{name}/{path}" if path else name)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            ti.mode = mode
            if data is None:
                ti.type = tarfile.DIRTYPE
                tar.addfile(ti)
            else:
                ti.size = len(data)
                tar.addfile(ti, io.BytesIO(data))

        add("", None, 0o755)                         # 第一個項目就是第一層目錄（up-patch 靠它找目錄）
        add("patch.sh", patch_sh, 0o755)
        add("SHA256SUMS", sums, 0o644)
        dirs: set[str] = {"src"}
        for p, _, _ in files:
            parts = p.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                dirs.add("src/" + "/".join(parts[:i]))
        for d in sorted(dirs):
            add(d, None, 0o755)
        for p, data, exe in files:
            add(f"src/{p}", data, 0o755 if exe else 0o644)

    tmp.replace(target)                              # 寫完才改名，磁碟滿不會留下半個包
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    (out_dir / f"{name}.tar.gz.sha256").write_text(f"{digest}  {name}.tar.gz\n", encoding="ascii", newline="\n")
    print(f"{target}\nsha256 {digest}\ncommit {sha[:12]}  檔案 {len(files)} 個  大小 {target.stat().st_size // 1024} KB")
    return target


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--out", default=str(REPO / "dist"))
    ap.add_argument("--src-dir", help="測試用：直接打包這個資料夾，不經過 git")
    a = ap.parse_args()
    build(a.ref, Path(a.out), src_dir=Path(a.src_dir) if a.src_dir else None)
