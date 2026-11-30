#!/usr/bin/env bash
# 費用系統 FE2（CL_FEE）資料庫還原
# ===============================================================
# 用法：
#     sudo bash deploy/linux/restore.sh                       # 列出可以還原的備份
#     sudo bash deploy/linux/restore.sh /opt/clfee/backups/fee_20261130_020000.db
#
# 它會自己做完：檢查備份檔完整 → 停服務 → 先把「現在的」資料庫另存一份 pre-restore_<時間>.db
# → 換上備份 → 清掉 -wal/-shm → 修權限與 SELinux → 啟動並確認服務正常 → 寫部署紀錄。
# 還原後，備份時間點之後的資料會不見（另存的 pre-restore 檔還留著）。
# ---------------------------------------------------------------
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=common.sh
. "$HERE/common.sh"

need_root
[ -x "$APP/venv/bin/python" ] && [ -f "$ENV_FILE" ] || die "這台還沒裝過費用系統" "先跑 install.sh"
PYBIN="$(readlink -f "$APP/venv/bin/python")"
BK="$(backup_dir)"; DB="$(data_db)"
PORT="$(env_get APP_PORT)"; PORT="${PORT:-$DEFAULT_PORT}"

if [ $# -eq 0 ]; then
  say "可以還原的備份（新的在上面）："
  ls -1t "$BK"/*.db 2>/dev/null | head -n 30 | nl -w2 -s'. '
  say "還原：sudo bash $0 <上面其中一個檔案的完整路徑>"
  exit 0
fi
SNAPIN="$1"
[ -f "$SNAPIN" ] || die "找不到備份檔：$SNAPIN" "不帶參數執行可以列出所有備份"
take_lock

say "檢查備份檔完整性（integrity_check）"
"$PYBIN" - "$SNAPIN" <<'PY' || die "備份檔壞了或不是費用系統的資料庫，沒有還原" "換另一份備份"
import sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
ok = ok and c.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('budgets','contracts','settings')").fetchone()[0] == 3
c.close(); sys.exit(0 if ok else 1)
PY

TS="$(date +%Y%m%d_%H%M%S)"
KEEP="$BK/pre-restore_$TS.db"
say "停止服務"
systemctl stop "$APP_NAME" || die "停不了服務" "手動跑：systemctl stop $APP_NAME"
if [ -f "$DB" ]; then
  backup_db "$DB" "$KEEP" || { systemctl start "$APP_NAME"; die "另存現在的資料庫失敗，沒有還原（服務已開回）" "確認 $BK 有空間"; }
  chown "$SVC_USER:$SVC_USER" "$KEEP"
  say "現在的資料庫另存為：$KEEP"
fi
restore_db_file "$SNAPIN" "$DB" || { systemctl start "$APP_NAME"; die "換上備份失敗（原資料庫沒動，服務已開回）" "看上面的錯誤訊息"; }
fix_selinux
systemctl start "$APP_NAME"
if wait_healthy "$PORT"; then
  deploy_log "restore $(basename "$SNAPIN")（原資料另存 $(basename "$KEEP")）"
  say "還原完成：$(basename "$SNAPIN")"
  say "要反悔：sudo bash $0 $KEEP"
else
  journalctl -u "$APP_NAME" -n 40 --no-pager >&2 || true
  die "還原後服務沒起來" "換回原本的：sudo bash $0 $KEEP"
fi
