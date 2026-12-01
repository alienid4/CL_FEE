#!/usr/bin/env bash
# 費用系統 FE2（CL_FEE）Red Hat 一鍵安裝
# ===============================================================
# 用法（在抓下來的程式資料夾裡）：
#     sudo bash deploy/linux/install.sh                      # 第一次安裝，預設 port 8030
#     sudo bash deploy/linux/install.sh --port 8031          # 指定 port
#     sudo bash deploy/linux/install.sh --python /路徑/python3.11   # 指定 Python
#     sudo bash deploy/linux/install.sh --repair [--port N]  # 已裝過：修復重裝或改 port（會先備份資料庫）
#     sudo bash deploy/linux/install.sh --check              # 只檢查這台能不能裝，什麼都不改
#
# 它會自己做完：
#   1. 檢查 Python 3.11／3.12、磁碟空間、port 沒被別人占用
#   2. 建系統帳號 clfee、資料夾 /opt/clfee/{app,data,backups,logs}
#   3. 用隨包附的套件離線安裝（不連外網）
#   4. 產生設定檔：每個帳號各一組隨機密碼，寫在只有 root 能讀的檔案（不印在螢幕上）
#   5. 註冊成開機自動啟動的服務（systemd：clfee），固定台北時間
#   6. 修 SELinux 標籤、開防火牆該 port（不重新載入整個防火牆，不影響同台其他系統）
#   7. 等服務起來，印出網址；寫部署紀錄 /opt/clfee/logs/deploy.log
# 升級請用 update.sh（會先備份、失敗自動退回）。
# ---------------------------------------------------------------
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$HERE/../.." && pwd)"
# shellcheck source=common.sh
. "$HERE/common.sh"

PORT=""; PY_ARG=""; REPAIR=0; CHECK=0
while [ $# -gt 0 ]; do
  case "$1" in
    --port)     [ $# -ge 2 ] || die "--port 後面要接數字" "例：--port 8030"; PORT="$2"; shift 2 ;;
    --port=*)   PORT="${1#*=}"; shift ;;
    --python)   [ $# -ge 2 ] || die "--python 後面要接 Python 路徑" "例：--python /usr/bin/python3.11"; PY_ARG="$2"; shift 2 ;;
    --python=*) PY_ARG="${1#*=}"; shift ;;
    --repair)   REPAIR=1; shift ;;
    --check)    CHECK=1; shift ;;
    -h|--help)  sed -n '2,20p' "$0"; exit 0 ;;
    *) die "看不懂的參數：$1" "只支援 --port <數字>、--python <路徑>、--repair、--check" ;;
  esac
done

need_root
take_lock
[ -f "$SRC/app/main.py" ] || die "找不到程式（$SRC/app/main.py）" "請在抓下來的費用系統資料夾裡執行：sudo bash deploy/linux/install.sh"
INSTALLED=0; [ -d "$APP" ] && [ -f "$ENV_FILE" ] && INSTALLED=1
if [ "$INSTALLED" = 1 ] && [ "$REPAIR" = 0 ] && [ "$CHECK" = 0 ]; then
  die "這台已經裝過費用系統了" "升級請用：sudo bash deploy/linux/update.sh；要修復重裝或改 port：加 --repair"
fi
[ -f /etc/redhat-release ] && say "作業系統：$(cat /etc/redhat-release)" || warn "這台看起來不是 Red Hat 系列，繼續嘗試安裝"
VER="$(src_version "$SRC")"
[ -n "$VER" ] || die "讀不到程式版號（app/main.py 的 BACKEND_BUILD）" "確認抓下來的程式完整"
say "要安裝的版本：$VER（$(src_commit "$SRC")）"
env_warnings

# ---- 1. Python、磁碟 ----
NEED_COPY=""
if ! PYBIN="$(find_python "$PY_ARG")"; then
  [ -n "$PY_ARG" ] && die "指定的 Python 不能用：$PY_ARG" "要 3.11 或 3.12，且有 sqlite3、venv 模組"
  NEED_COPY="$(runtime_candidates | head -n1 | cut -f1)"
  [ -n "$NEED_COPY" ] || die "找不到 Python 3.11 或 3.12" \
    "請系統管理員安裝：dnf install -y python3.11（需要公司的 RHEL 套件來源）；或用 --python 指定"
  say "系統沒有 Python 3.11／3.12；檢查都通過後，會從 $NEED_COPY 複製一份到 $RUNTIME 自己用"
else
  say "使用 Python：$PYBIN（$("$PYBIN" -V 2>&1)）"
fi
preflight_disk

# ---- 2. Port ----
OLD_PORT="$(env_get APP_PORT)"
PORT="${PORT:-${OLD_PORT:-$DEFAULT_PORT}}"
case "$PORT" in ''|*[!0-9]*) die "port 要是數字：$PORT" "例：--port 8030" ;; esac
[ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || die "port 要在 1024～65535：$PORT" "例：--port 8030"
for r in $RESERVED_PORTS; do
  [ "$PORT" = "$r" ] && die "port $PORT 是同台其他系統在用的（WEBIT 3000/8081、ProjectApp 3333）" "換一個，例：--port 8030"
done
if [ "$PORT" != "$OLD_PORT" ] || ! systemctl is-active --quiet "$APP_NAME"; then
  if busy="$(port_busy "$PORT")"; then
    echo "$busy" >&2
    die "port $PORT 已經有別的程式在用（上面那行）" "換一個沒人用的：--port 8031"
  fi
fi
say "port：$PORT"

# ---- 只檢查：到這裡為止都沒有改任何東西 ----
if [ "$CHECK" = 1 ]; then
  say "SELinux：$(getenforce 2>/dev/null || echo 沒有)；firewalld：$(firewall-cmd --state 2>/dev/null || echo 沒有在跑)"
  [ "$INSTALLED" = 1 ] && say "這台已經裝過（之後請用 update.sh）"
  say "檢查完成：這台可以安裝。這次沒有改任何東西。"
  exit 0
fi
if [ -n "$NEED_COPY" ]; then
  mkdir -p "$BASE" && chmod 755 "$BASE"
  PYBIN="$(copy_runtime)" || die "複製 Python 沒成功（原因在上面）" \
    "請系統管理員安裝：dnf install -y python3.11（需要公司的 RHEL 套件來源）；或用 --python 指定"
  say "使用 Python：$PYBIN（$("$PYBIN" -V 2>&1)）"
fi

# ---- 3. 帳號與資料夾 ----
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$BASE" --no-create-home --shell /sbin/nologin "$SVC_USER" \
  || die "建立系統帳號 $SVC_USER 失敗" "看上面的錯誤訊息"
mkdir -p "$BASE"/{data,backups,logs} && chmod 755 "$BASE" \
  && chown "$SVC_USER:$SVC_USER" "$BASE"/{data,backups,logs} && chmod 750 "$BASE"/{data,backups,logs} \
  || die "建立資料夾失敗" "確認 $BASE 可以寫入"

# ---- 4. 程式與套件（先在旁邊準備好，服務照常跑）----
say "準備程式與套件（離線，用隨包附的 wheels）"
copy_app "$SRC" "$APP.new" || { rm -rf "$APP.new"; die "複製程式失敗" "確認磁碟空間：df -h $BASE"; }
make_venv "$APP.new" || { rm -rf "$APP.new"; die "安裝套件失敗" "隨包的 wheels 可能不完整：在可上網的電腦重抓（見 deploy/linux/README.md）"; }

# ---- 5. 設定檔（已經有就保留，不改密碼）----
NEW_PW_FILE=""
if [ ! -f "$ENV_FILE" ]; then
  NEW_PW_FILE="/root/clfee_初始密碼_$(date +%Y%m%d_%H%M%S).txt"
  "$PYBIN" - "$ENV_FILE" "$PORT" "$BASE" "$NEW_PW_FILE" <<'PY' || die "產生設定檔失敗" "看上面的錯誤訊息"
import os, secrets, sys
path, port, base, pwfile = sys.argv[1:5]
abc = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
sym = "!@#%+=?"
def pw():
    while True:
        p = "".join(secrets.choice(abc) for _ in range(13)) + secrets.choice(sym) + secrets.choice("23456789")
        if any(c.isupper() for c in p) and any(c.islower() for c in p):
            return p
pws = {u: pw() for u in ("AP01", "AP02", "AP03", "AP04", "AP05", "AP06", "ADMIN")}
lines = [
    "# 費用系統設定（install.sh 產生）。改完要重啟：systemctl restart clfee",
    "APP_ENV=production",
    "APP_HOST=0.0.0.0",
    f"APP_PORT={port}",
    f"SQLITE_PATH={base}/data/fee_control.db",
    f"BACKUP_DIR={base}/backups",
    f"SESSION_SECRET={secrets.token_hex(32)}",
    "PILOT_PASSWORDLESS=0",
] + [f"{u}_PASSWORD={p}" for u, p in pws.items()]
def write_new(p, text):
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
write_new(path, "\n".join(lines) + "\n")
write_new(pwfile, "費用系統各帳號初始密碼（交給各使用者後請刪掉這個檔：rm " + pwfile + "）\n\n"
          + "\n".join(f"{u.lower():<6} {p}" for u, p in pws.items()) + "\n")
PY
  say "已產生設定檔與各帳號初始密碼"
else
  say "設定檔已存在，保留原本的密碼與設定"
  [ "$PORT" != "$OLD_PORT" ] && env_set APP_PORT "$PORT" && say "port 改成 $PORT"
fi
chown root:root "$ENV_FILE" && chmod 600 "$ENV_FILE"

# ---- 6. 換上新程式、啟動 ----
SNAP=""
if [ "$INSTALLED" = 1 ]; then
  systemctl stop "$APP_NAME" 2>/dev/null || true
  SNAP="$(backup_dir)/pre-repair_$(src_version "$APP")_$(date +%Y%m%d_%H%M%S).db"
  if backup_db "$(data_db)" "$SNAP"; then chown "$SVC_USER:$SVC_USER" "$SNAP"; say "修復前已備份資料庫：$SNAP"; fi
fi
rm -rf "$APP.prev"
[ -d "$APP" ] && mv "$APP" "$APP.prev"
mv "$APP.new" "$APP" || die "換上新程式失敗" "看上面的錯誤訊息"
write_unit || die "寫入服務設定失敗" "確認 /etc/systemd/system 可以寫入"
fix_selinux
systemctl daemon-reload
systemctl enable "$APP_NAME" >/dev/null 2>&1 || die "設定開機自動啟動失敗" "手動跑：systemctl enable $APP_NAME"
systemctl restart "$APP_NAME"

say "等服務起來…"
if ! wait_healthy "$PORT" "$VER"; then
  journalctl -u "$APP_NAME" -n 40 --no-pager >&2 || true
  if [ -d "$APP.prev" ]; then
    warn "新程式起不來，換回原本的程式"
    systemctl stop "$APP_NAME"; rm -rf "$APP.failed"; mv "$APP" "$APP.failed"; mv "$APP.prev" "$APP"
    if [ -n "$SNAP" ] && [ -f "$SNAP" ]; then   # 新程式啟動過、可能改了資料庫結構；換回舊程式就要配修復前的資料庫
      if ! restore_db_file "$SNAP" "$(data_db)"; then
        deploy_log "install --repair FAILED $VER（資料庫還原失敗，服務停著）"
        die "修復失敗，而且資料庫還原失敗；為了保護資料，服務先停著" "照 README「還原資料庫」用 $SNAP 手動還原，再 systemctl start $APP_NAME"
      fi
    fi
    [ "$PORT" != "$OLD_PORT" ] && [ -n "$OLD_PORT" ] && env_set APP_PORT "$OLD_PORT"
    write_unit; fix_selinux; systemctl daemon-reload; systemctl start "$APP_NAME"
  else
    # 第一次安裝就起不來：把失敗的程式移開（留給開發者查），設定檔和密碼保留；修好原因後重跑會走 --repair
    systemctl stop "$APP_NAME" 2>/dev/null || true
    rm -rf "$APP.failed"; mv "$APP" "$APP.failed"
  fi
  deploy_log "install FAILED $VER $(src_commit "$SRC")"
  die "服務沒有正常起來（上面是最後 40 行紀錄）" "把上面的紀錄給開發者"
fi

# ---- 7. 防火牆（服務確定起來才開）----
open_firewall "$PORT" "$OLD_PORT" || warn "防火牆沒開成功；請手動：firewall-cmd --add-port=$PORT/tcp && firewall-cmd --permanent --add-port=$PORT/tcp"
deploy_log "install$([ "$INSTALLED" = 1 ] && echo ' --repair') $VER $(src_commit "$SRC") port=$PORT"

IP="$(host_ip)"
echo ""
say "安裝完成：版本 $VER"
say "網址：http://${IP:-本機IP}:$PORT"
if [ -n "$NEW_PW_FILE" ]; then
  say "各帳號初始密碼在：$NEW_PW_FILE（只有 root 能讀）"
  say "  看密碼：sudo cat $NEW_PW_FILE　交給各使用者後刪掉：sudo rm $NEW_PW_FILE"
fi
say "先用 admin 登入，到「系統設定」頁調整其他設定；個人帳號在「帳號管理」建立"
say "服務指令：systemctl status|restart|stop $APP_NAME；紀錄：journalctl -u $APP_NAME -f"
say "資料庫：$(data_db)；每天自動備份到 $(backup_dir)（時間、保留天數在系統設定頁）"
