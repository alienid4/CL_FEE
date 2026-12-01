#!/usr/bin/env bash
# 費用系統 FE2（CL_FEE）Red Hat 升級
# ===============================================================
# 用法：
#     cd <抓下來的費用系統資料夾> && git pull
#     sudo bash deploy/linux/update.sh                 # 一般升級
#     sudo bash deploy/linux/update.sh --force         # 同一版也重裝
#     sudo bash deploy/linux/update.sh --allow-downgrade   # 允許換成比較舊的版本
#
# 它會自己做完：
#   1. 比對版號（同一版不動；比現在舊的預設不准）、檢查磁碟空間
#   2. 服務照常跑的時候，先在旁邊把新程式＋套件準備好（停機時間只剩換檔和啟動）
#   3. 停服務 → 備份資料庫（pre-update_<舊版>_<時間>.db）→ 換上新程式 → 啟動
#   4. 確認新版本真的跑起來；開防火牆；寫部署紀錄 /opt/clfee/logs/deploy.log
#   5. 任何一步失敗或被中斷 → 自動換回舊程式（新版啟動過才一併還原舊資料庫），再把服務開回來
# 帳號密碼與設定檔（/opt/clfee/clfee.env）不會被改。
# ---------------------------------------------------------------
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$HERE/../.." && pwd)"
# shellcheck source=common.sh
. "$HERE/common.sh"

FORCE=0; DOWNGRADE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --allow-downgrade) DOWNGRADE=1; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) die "看不懂的參數：$1" "只支援 --force、--allow-downgrade" ;;
  esac
done

need_root
take_lock
[ -d "$APP" ] && [ -f "$ENV_FILE" ] || die "這台還沒裝過費用系統" "第一次請用：sudo bash deploy/linux/install.sh"
[ -f "$SRC/app/main.py" ] || die "找不到新版程式（$SRC/app/main.py）" "請在抓下來的費用系統資料夾裡執行"
[ -x "$APP/venv/bin/python" ] || die "現在的安裝少了 $APP/venv" "先跑一次：sudo bash deploy/linux/install.sh --repair"
PYBIN="$(readlink -f "$APP/venv/bin/python")"
"$PYBIN" -c 'import sys, sqlite3, venv; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 12) else 1)' 2>/dev/null \
  || die "現在安裝用的 Python（$PYBIN）不能用了（被移除或換版？）" "先跑一次：sudo bash deploy/linux/install.sh --repair（會重新找 Python）"
if [ -d "$SRC/.git" ] && [ -n "$(git -C "$SRC" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
  die "這個資料夾有被改過的檔案（git status 不乾淨），不知道裝上去的是哪一版" "還原它：git -C $SRC checkout -- . 再 git pull；或重新 clone"
fi

OLD="$(src_version "$APP")"; NEW="$(src_version "$SRC")"
[ -n "$NEW" ] || die "讀不到新版程式的版號" "確認抓下來的程式完整"
PORT="$(env_get APP_PORT)"; PORT="${PORT:-$DEFAULT_PORT}"
DB="$(data_db)"; BK="$(backup_dir)"
COMMIT="$(src_commit "$SRC")"
say "目前版本：${OLD:-?}　→　新版本：$NEW（$COMMIT）"
if [ "$OLD" = "$NEW" ] && [ "$FORCE" = 0 ]; then
  say "已經是最新版，不用升級（要強制重裝：加 --force）"
  exit 0
fi
if [ -n "$OLD" ] && ver_lt "$NEW" "$OLD" && [ "$DOWNGRADE" = 0 ]; then
  die "新抓的 $NEW 比現在的 $OLD 舊" "確認是不是抓錯分支；真的要退版：加 --allow-downgrade"
fi
env_warnings
preflight_disk
[ -f "$DB" ] || die "找不到資料庫 $DB" "確認 $ENV_FILE 的 SQLITE_PATH"

TS="$(date +%Y%m%d_%H%M%S)"
SNAP="$BK/pre-update_${OLD:-unknown}_$TS.db"
SWAPPED=0; STARTED_NEW=0; ROLLED=0

rollback() {
  [ "$ROLLED" = 1 ] && return
  ROLLED=1
  trap - INT TERM HUP
  warn "升級失敗，退回 ${OLD:-舊版}…"
  rm -rf "$APP.new"
  if [ "$SWAPPED" = 0 ]; then                       # 還沒換程式：舊程式、資料庫都沒動過，開回服務就好
    systemctl start "$APP_NAME" 2>/dev/null || true
  else
    systemctl stop "$APP_NAME" 2>/dev/null || true
    rm -rf "$APP.failed"; mv "$APP" "$APP.failed"; mv "$APP.prev" "$APP"
    [ -f "$UNIT_FILE.prev" ] && mv -f "$UNIT_FILE.prev" "$UNIT_FILE"
    if [ "$STARTED_NEW" = 1 ]; then
      # 新版啟動時可能改過資料庫結構，舊程式要配舊資料庫；升級期間服務停著，沒有新資料會丟
      if ! restore_db_file "$SNAP" "$DB"; then
        # 舊程式配上新結構的資料庫可能把資料弄壞：寧可停著，等人手動還原
        deploy_log "update FAILED ${OLD:-?} -> $NEW $COMMIT（資料庫還原失敗，服務停著）"
        printf '\n\033[1;31m[失敗] 升級失敗，而且資料庫還原失敗；為了保護資料，服務先停著\033[0m\n  怎麼辦：照 README「還原資料庫」用 %s 手動還原，再 systemctl start %s\n' "$SNAP" "$APP_NAME" >&2
        exit 1
      fi
    fi
    fix_selinux; systemctl daemon-reload; systemctl start "$APP_NAME"
  fi
  if wait_healthy "$PORT" "$OLD"; then
    warn "已退回 ${OLD:-舊版}，服務正常。"
    [ "$SWAPPED" = 1 ] && warn "失敗的新版程式留在 $APP.failed 給開發者查"
  else
    warn "退回後服務還是沒起來，請看：journalctl -u $APP_NAME -n 80"
  fi
  deploy_log "update FAILED ${OLD:-?} -> $NEW $COMMIT（已退回）"
}
fail() { rollback; die "$1" "${2:-把上面的訊息給開發者}"; }
trap 'fail "升級被中斷"' INT TERM HUP

# ---- 1. 服務照常跑，先準備新程式 ----
say "準備新程式與套件（服務照常運作）"
copy_app "$SRC" "$APP.new" || fail "複製新程式失敗" "確認磁碟空間：df -h $BASE"
make_venv "$APP.new" || fail "安裝套件失敗" "隨包的 wheels 可能不完整"

# ---- 2. 停服務、備份、換程式 ----
say "停止服務"
systemctl stop "$APP_NAME" || fail "停不了服務" "手動跑：systemctl stop $APP_NAME，再重跑本腳本"
say "備份資料庫 → $SNAP"
backup_db "$DB" "$SNAP" || fail "資料庫備份失敗，沒有升級" "確認 $BK 有空間：df -h $BK"
chown "$SVC_USER:$SVC_USER" "$SNAP"
rm -rf "$APP.prev"
mv "$APP" "$APP.prev" || fail "保留舊程式失敗"
SWAPPED=1
mv "$APP.new" "$APP" || fail "換上新程式失敗"
cp -f "$UNIT_FILE" "$UNIT_FILE.prev" 2>/dev/null || true
write_unit || fail "寫入服務設定失敗"
fix_selinux
systemctl daemon-reload

# ---- 3. 啟動驗收 ----
say "啟動新版本…"
STARTED_NEW=1
systemctl start "$APP_NAME" || fail "服務啟動失敗"
if ! wait_healthy "$PORT" "$NEW"; then
  journalctl -u "$APP_NAME" -n 40 --no-pager >&2 || true
  fail "新版本沒有正常起來（上面是最後 40 行紀錄）"
fi
trap - INT TERM HUP
rm -f "$UNIT_FILE.prev"
open_firewall "$PORT" "$PORT" || warn "防火牆確認失敗；請手動：firewall-cmd --add-port=$PORT/tcp && firewall-cmd --permanent --add-port=$PORT/tcp"
# 升級前備份只留最近 10 份
ls -1t "$BK"/pre-update_*.db 2>/dev/null | tail -n +11 | while read -r f; do rm -f "$f"; done
deploy_log "update ${OLD:-?} -> $NEW $COMMIT"
IP="$(host_ip)"
say "升級完成：${OLD:-?} → $NEW"
say "網址：http://${IP:-本機IP}:$PORT"
say "升級前的資料庫備份：$SNAP；舊程式：$APP.prev（下次升級才會清掉）"
