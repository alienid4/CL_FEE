# shellcheck shell=bash
# 費用系統 FE2（CL_FEE）Red Hat 安裝／升級／還原共用函式。由 install.sh、update.sh、restore.sh 載入，不單獨執行。

APP_NAME="clfee"
SVC_USER="clfee"
BASE="${CLFEE_BASE:-/opt/clfee}"
APP="$BASE/app"                          # 程式＋它自己的 venv（$APP/venv）；升級時整包換、退回時整包換回
ENV_FILE="$BASE/clfee.env"
UNIT_FILE="/etc/systemd/system/${APP_NAME}.service"
LOCK_FILE="/run/lock/clfee-deploy.lock"
DEPLOY_LOG="$BASE/logs/deploy.log"
DEFAULT_PORT=8030
RESERVED_PORTS="3000 3333 8081"           # 同台 WEBIT（3000/8081）、ProjectApp（3333）在用
export PYTHONUTF8=1                       # requirements 檔有中文註解，不管系統語系都用 UTF-8 讀
umask 027

say()  { printf '\033[1;36m[費用系統]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[注意]\033[0m %s\n' "$*" >&2; }
die()  {   # 第 1 個參數：哪一步失敗；第 2 個：怎麼辦
  printf '\n\033[1;31m[失敗] %s\033[0m\n' "$1" >&2
  [ -n "${2:-}" ] && printf '  怎麼辦：%s\n' "$2" >&2
  exit 1
}

need_root() {
  [ "$(id -u)" -eq 0 ] || die "要用 root 執行" "在指令前面加 sudo，例如：sudo bash $0"
}

# 同一時間只能有一支安裝／升級／還原在跑
take_lock() {
  mkdir -p "$(dirname "$LOCK_FILE")"
  exec 9>"$LOCK_FILE"
  flock -n 9 || die "已經有另一個安裝／升級／還原正在執行" "等它跑完再試；確定沒有在跑的話刪掉 $LOCK_FILE"
}

# 從原始碼讀版號（BACKEND_BUILD 的第一段，例 v0.99.0）；讀不到回空字串
src_version() { sed -n 's/^BACKEND_BUILD = ["'\'']\(v[0-9][0-9.]*\).*/\1/p' "$1/app/main.py" 2>/dev/null | sed -n 1p; }

# 版號比大小：a < b 回 0
ver_lt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$1" ]; }

# 找 3.11 或 3.12（隨包只附這兩版的 pydantic-core），要有 sqlite3、venv、ensurepip。
# 第 1 個參數：使用者用 --python 指定的路徑（可空）。
find_python() {
  local p cands
  if [ -n "${1:-}" ]; then cands="$1"; else cands="python3.11 python3.12 /usr/bin/python3"; fi
  for p in $cands; do
    command -v "$p" >/dev/null 2>&1 || continue
    p="$(command -v "$p")"
    if "$p" -c 'import sys, sqlite3, venv, ensurepip; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 12) else 1)' 2>/dev/null; then
      echo "$p"; return 0
    fi
  done
  return 1
}

# 該 port 有沒有人在聽：有就印出是誰並回 0。沒有 ss 指令時改用 Python 實際綁一次。
port_busy() {
  local out
  if command -v ss >/dev/null 2>&1; then
    out="$(ss -ltnpH "sport = :$1" 2>/dev/null)"
    [ -n "$out" ] && { echo "$out"; return 0; }
    return 1
  fi
  "${PYBIN:-python3}" - "$1" <<'PY' && return 1
import socket, sys
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError as e:
    print(f"port {sys.argv[1]} 綁不到：{e}"); sys.exit(1)
PY
  return 0
}

# 讀設定檔的值：去掉 \r、前後空白、外層引號
env_get() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$ENV_FILE" | tail -n1 | tr -d '\r' \
    | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

# 改設定檔的一個值：整檔重寫到暫存檔（0600）再換掉，不會有可讀的中間檔，也不會黏到上一行
env_set() {
  "${PYBIN:-python3}" - "$ENV_FILE" "$1" "$2" <<'PY' || die "改設定檔失敗：$1" "手動編輯 $ENV_FILE"
import os, sys, tempfile
path, key, val = sys.argv[1:4]
lines = open(path, encoding="utf-8").read().splitlines()
out, done = [], False
for ln in lines:
    if ln.split("=", 1)[0].strip() == key:
        if not done:
            out.append(f"{key}={val}"); done = True
        continue
    out.append(ln)
if not done:
    out.append(f"{key}={val}")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".clfee.env.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
}

data_db()    { local v; v="$(env_get SQLITE_PATH)"; echo "${v:-$BASE/data/fee_control.db}"; }
backup_dir() { local v; v="$(env_get BACKUP_DIR)"; echo "${v:-$BASE/backups}"; }

# 停機前檢查磁碟：要放得下「新程式＋venv」與一份資料庫備份（資料庫大小 3 倍＋300MB）
preflight_disk() {
  local db size need free
  db="$(data_db)"; size=0
  [ -f "$db" ] && size=$(( $(stat -c %s "$db") / 1024 ))
  need=$(( size * 3 + 300 * 1024 ))
  mkdir -p "$BASE"
  free=$(df -Pk "$BASE" | awk 'NR==2 {print $4}')
  [ "${free:-0}" -ge "$need" ] || die "磁碟空間不夠：$BASE 剩 $((free / 1024)) MB，至少要 $((need / 1024)) MB" "清出空間後再跑：df -h $BASE"
}

# 環境提醒（不擋安裝）：時區、時間同步、journald 是否會保留
env_warnings() {
  local tz
  tz="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  [ -n "$tz" ] && [ "$tz" != "Asia/Taipei" ] && warn "主機時區是 $tz；費用系統服務固定用台北時間（備份幾點、紀錄時間都照台北時間）"
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo yes)" = "no" ] && warn "主機時間沒有跟 NTP 同步，紀錄時間可能不準"
  [ -d /var/log/journal ] || warn "journald 沒有永久保存（沒有 /var/log/journal），主機重開機後服務紀錄會不見；要保留請：mkdir -p /var/log/journal && systemctl restart systemd-journald"
}

# 把程式從原始碼資料夾複製到目標（不帶 .git、測試、資料庫、本機設定、本機 venv）
copy_app() {
  local src="$1" dst="$2"
  rm -rf "$dst" && mkdir -p "$dst" || return 1
  tar -C "$src" \
      --exclude=./.git --exclude=./data --exclude=./tests --exclude=./backups --exclude=./logs \
      --exclude=./venv --exclude=./.venv --exclude=./node_modules --exclude=./.pytest_cache \
      --exclude='./.env' --exclude='./.env.*' --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
      --exclude='*.db-journal' --exclude='*.part' --exclude='__pycache__' \
      -cf - . | tar -C "$dst" --no-same-owner --no-same-permissions -xf - || return 1
  chown -R root:root "$dst" || return 1
  chmod -R u=rwX,go=rX,a-st "$dst" || return 1
}

# 在 $1（程式資料夾）裡建它自己的 venv，只用隨包附的 wheels 安裝，不連外網
make_venv() {
  local dir="$1"
  "$PYBIN" -m venv "$dir/venv" || return 1
  "$dir/venv/bin/python" -m pip install -q --no-index --find-links "$dir/deploy/linux/wheels" \
      -r "$dir/deploy/linux/requirements-linux.txt" || return 1
  chmod -R u=rwX,go=rX "$dir/venv"
}

write_unit() {
  local port host db_dir bk_dir tmp
  port="$(env_get APP_PORT)"; port="${port:-$DEFAULT_PORT}"
  host="$(env_get APP_HOST)"; host="${host:-0.0.0.0}"
  db_dir="$(dirname "$(data_db)")"; bk_dir="$(backup_dir)"
  mkdir -p "$db_dir" "$bk_dir" && chown "$SVC_USER:$SVC_USER" "$db_dir" "$bk_dir" && chmod 750 "$db_dir" "$bk_dir" || return 1
  tmp="$(mktemp "$UNIT_FILE.XXXXXX")" || return 1
  cat > "$tmp" <<EOF || { rm -f "$tmp"; return 1; }
# 由 CL_FEE deploy/linux 安裝程式產生；要改請改原始碼的 common.sh 後跑 update.sh（手改會被蓋掉）
[Unit]
Description=費用系統 FE2 (CL_FEE)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP
EnvironmentFile=$ENV_FILE
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUTF8=1
Environment=TZ=Asia/Taipei
ExecStart=$APP/venv/bin/python -m uvicorn app.main:app --host $host --port $port
Restart=on-failure
RestartSec=5
TimeoutStopSec=40
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$db_dir $bk_dir $BASE/logs
UMask=0077
MemoryMax=2G
TasksMax=256
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
EOF
  chmod 644 "$tmp" && mv -f "$tmp" "$UNIT_FILE"
}

# 開防火牆（runtime＋永久，不做全域 reload，不影響同台其他系統）；改 port 時關掉舊的
open_firewall() {
  local port="$1" old="${2:-}"
  if ! systemctl is-active --quiet firewalld 2>/dev/null; then
    warn "這台沒有開 firewalld，防火牆不用設定（如果公司用別的防火牆，請另外開 $port/tcp）"
    return 0
  fi
  if [ -n "$old" ] && [ "$old" != "$port" ]; then
    firewall-cmd --remove-port="$old/tcp" >/dev/null 2>&1 || true
    firewall-cmd --permanent --remove-port="$old/tcp" >/dev/null 2>&1 || true
  fi
  firewall-cmd --add-port="$port/tcp" >/dev/null && firewall-cmd --permanent --add-port="$port/tcp" >/dev/null || return 1
  say "防火牆已開 $port/tcp（區域：$(firewall-cmd --get-default-zone 2>/dev/null)，立即生效＋永久）"
}

fix_selinux() {
  command -v getenforce >/dev/null 2>&1 || return 0
  [ "$(getenforce)" = "Disabled" ] && return 0
  restorecon -RF "$BASE" "$UNIT_FILE" 2>/dev/null || warn "SELinux 標籤沒修好；服務起不來時查：ausearch -m avc -ts recent"
}

# 等服務起來；成功回 0。第 2 個參數＝預期版號（有給就要完全對上 build 的第一段）
wait_healthy() {
  local port="$1" want="${2:-}" i
  for i in $(seq 1 45); do
    if curl -fsS --max-time 3 "http://127.0.0.1:$port/health" 2>/dev/null | "$PYBIN" -c '
import json, sys
d = json.load(sys.stdin); want = sys.argv[1]
sys.exit(0 if d.get("ok") and (not want or str(d.get("build", "")).split(" ")[0] == want) else 1)' "$want" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# 用 SQLite 線上備份 API 存一份一致的資料庫：先寫 .part、檢查、再改名，權限 0600
backup_db() {
  local db="$1" dest="$2"
  [ -f "$db" ] || return 2
  "$PYBIN" - "$db" "$dest" <<'PY'
import os, sqlite3, sys
db, dest = sys.argv[1], sys.argv[2]
part = dest + ".part"
src = sqlite3.connect(f"file:{db}?mode=ro", uri=True); dst = sqlite3.connect(part)
src.backup(dst); dst.close(); src.close()
os.chmod(part, 0o600)
chk = sqlite3.connect(f"file:{part}?mode=ro", uri=True); r = chk.execute("PRAGMA quick_check").fetchone()[0]; chk.close()
if r != "ok":
    os.remove(part); sys.exit(1)
os.replace(part, dest)
PY
}

# 把備份檔還原成正式資料庫：先複製到同目錄暫存檔再改名，失敗不會把正式檔弄壞
restore_db_file() {
  local snap="$1" db="$2" tmp
  tmp="$(mktemp "$db.restore.XXXXXX")" || return 1
  cp -f "$snap" "$tmp" && chown "$SVC_USER:$SVC_USER" "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$db" || { rm -f "$tmp"; return 1; }
  rm -f "$db-wal" "$db-shm" "$db-journal"
}

# 部署紀錄（稽核用）：時間、誰、做什麼、版本、commit
deploy_log() {
  mkdir -p "$BASE/logs"
  printf '%s\t%s\t%s\n' "$(date '+%F %T %z')" "${SUDO_USER:-$(id -un)}" "$*" >> "$DEPLOY_LOG"
  chmod 640 "$DEPLOY_LOG" 2>/dev/null || true
}

src_commit() { git -C "$1" rev-parse --short HEAD 2>/dev/null || echo "非 git 資料夾"; }

host_ip() { hostname -I 2>/dev/null | awk '{print $1}'; }
