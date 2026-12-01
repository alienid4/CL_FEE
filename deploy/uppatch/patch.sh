#!/bin/bash
# 費用系統 FE2（CL_FEE）一行升級：跟 WEBIT3／ProjectApp 一樣的 up-patch 格式
# ===============================================================
# 公司做法：把 patch_clfee_<版本>_<時間>.tar.gz 放進 .14 的 /tmp，用 root 跑 sh /tmp/up-patch.ksh。
#   up-patch 會解開 /tmp 最新的一包、進第一層目錄、執行 ./patch.sh（不帶參數）。
# 也可以手動：解開後 sudo bash patch_clfee_<版本>_<時間>/patch.sh
#   --check   只檢查這台能不能裝：不動費用系統、不另存包（只寫一份 log 到 /var/log/clfee）
#
# 不帶參數時自己判斷，過程不問問題：
#   1. 不是 root、這不是 CL_FEE 的包、包不完整（SHA256SUMS 不符）、/opt/clfee 不是費用系統、
#      上次升級被硬中斷過 → 立刻停，什麼都不改
#   2. 包複製一份到 /root/clfee-bundle/<包名>/（up-patch 結束會把 /tmp 的包搬到 /tmp/del，複製一份才不會跑到一半不見）
#   3. 沒裝過 → install.sh（全新安裝）；裝過 → update.sh（先備份、失敗自動退回）；只剩設定檔 → install.sh --repair
#   4. 安裝程式在自己的 session 跑：SSH 斷線或按 Ctrl-C 不會讓它停在一半
#   5. 最後實際打一次 /health，確認跑的是這一版才算 OK
# 注意：SHA256SUMS 跟包在一起，只能證明「解開後沒壞、沒少、沒多」，不能證明包的來源；來源靠 GitHub Release
#   只有開發者能上傳，下載後可再用同頁的 .sha256 核對整包。
# 紀錄：/var/log/clfee/patch_<時間>.log（固定位置，留最近 30 份）。最後一行一定是 OK … 或 FAIL …。
# 結束碼：0 成功或已是同版；2 參數錯；10 不是 root；11 包不完整或磁碟不夠；12 不是 CL_FEE 的包、這台的 /opt/clfee 不對、
#   或上次升級被硬中斷（都沒改）；13 另一個 patch 正在跑；20 沒有換版、服務正常；21 服務沒在正常跑；22 全新安裝沒成功；
#   23 只檢查：沒過。
# ---------------------------------------------------------------
set -uo pipefail
umask 077
unset PYTHONHOME PYTHONPATH PYTHONSTARTUP LD_PRELOAD LD_AUDIT LD_LIBRARY_PATH
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
export TZ=Asia/Taipei
trap '' HUP PIPE          # SSH 斷了也要把事情做完、把結果寫進 log
exec 3>&1
LOG=""

finish() {   # $1 結束碼，其餘是最後一行
  local code="$1"; shift
  [ -n "$LOG" ] && printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"
  printf '%s\n' "$*" >&3 2>/dev/null
  exit "$code"
}

MODE=run
case "${1:-}" in
  '') ;;
  --check) MODE=check ;;
  *) finish 2 "FAIL CL_FEE 不認得的參數：$1（不帶參數即可；只檢查用 --check）" ;;
esac

[ "$(id -u)" -eq 0 ] || finish 10 "FAIL CL_FEE 請用 root 執行；什麼都沒改"

# ---- 0. 同一時間只能跑一個 patch ----
mkdir -p /run/lock && exec 8>/run/lock/clfee-patch.lock && flock -n 8 \
  || finish 13 "FAIL CL_FEE 另一個 CL_FEE patch 正在跑，等它結束再試；什麼都沒改"

# ---- 1. 核對包（只讀，不寫任何東西）----
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
NAME="$(basename -- "$HERE")"
[[ "$NAME" =~ ^patch_clfee_([0-9]+\.[0-9]+\.[0-9]+)_([0-9]{12})$ ]] \
  || finish 12 "FAIL 這不是 CL_FEE 的包（目錄名稱 $NAME，應該是 patch_clfee_<版本>_<時間>）；什麼都沒改"
PKG_VER="v${BASH_REMATCH[1]}"

# 整棵包都要是 root 擁有、別人不能改、沒有捷徑或特殊檔（/tmp 大家都能寫，要防包被人換掉）
check_tree() {
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  [ -z "$(find "$1" \( ! -user 0 -o -perm /022 -o \( ! -type f ! -type d \) \) -print -quit 2>/dev/null)" ]
}
# 每個檔都要對得上，而且 src 的檔案清單要跟 SHA256SUMS 一模一樣（不能多、不能少、不能重複）
check_sums() {
  local d="$1"
  [ -f "$d/SHA256SUMS" ] && [ ! -L "$d/SHA256SUMS" ] || return 1
  grep -qvE '^[0-9a-f]{64}  src/[^[:cntrl:]]+$' "$d/SHA256SUMS" && return 1
  ( cd "$d" && sha256sum --quiet --strict -c SHA256SUMS ) >/dev/null 2>&1 || return 1
  diff -q <(cut -c67- "$d/SHA256SUMS" | LC_ALL=C sort) <(cd "$d" && find src -type f | LC_ALL=C sort) >/dev/null || return 2
  [ -z "$(cut -c67- "$d/SHA256SUMS" | LC_ALL=C sort | uniq -d)" ] || return 1
  cmp -s "$d/patch.sh" "$d/src/deploy/uppatch/patch.sh"      # 外面跑的這支要跟包裡登記的一樣
}
check_tree "$HERE" || finish 11 "FAIL CL_FEE 包裡有不是 root 擁有、別人可以改、或捷徑的檔（$HERE）；請用 root 解開；什麼都沒改"
check_sums "$HERE"; rc=$?
[ "$rc" = 2 ] && finish 11 "FAIL CL_FEE 包的檔案跟清單不一樣（多了或少了檔）；可能是 /tmp 有上次沒清掉的同名目錄：rm -rf $HERE 後重放一次；什麼都沒改"
[ "$rc" = 0 ] || finish 11 "FAIL CL_FEE 包損毀或不完整（SHA256 對不上），請重新下載；什麼都沒改"

ver_of() { sed -n 's/^BACKEND_BUILD = ["'\'']\(v[0-9][0-9.]*\)[" ·].*/\1/p' "$1/app/main.py" 2>/dev/null | sed -n 1p; }
[ "$(ver_of "$HERE/src")" = "$PKG_VER" ] && grep -q '^APP_NAME="clfee"' "$HERE/src/deploy/linux/common.sh" 2>/dev/null \
  || finish 12 "FAIL 包內容不是 CL_FEE $PKG_VER（版號或程式對不上）；什麼都沒改"

# ---- 2. 核對這台 ----
BASE="${CLFEE_BASE:-/opt/clfee}"
OLD=""
if [ -e "$BASE" ]; then
  if [ ! -d "$BASE/app" ] && [ -d "$BASE/app.prev" ] && [ -f "$BASE/clfee.env" ]; then
    finish 12 "FAIL CL_FEE 上次升級在換程式的時候被硬中斷（只剩 $BASE/app.prev）；請先 mv $BASE/app.prev $BASE/app 再 systemctl start clfee，然後重跑；什麼都沒改"
  fi
  if [ -f "$BASE/clfee.env" ]; then
    OLD="$(ver_of "$BASE/app")"
  elif [ -n "$(ls -A "$BASE" 2>/dev/null | grep -v -x -E '(app|runtime)(\.(new|old|prev|failed))?|data|backups|logs')" ]; then
    finish 12 "FAIL $BASE 已經有東西，但看起來不是費用系統（沒有 clfee.env）；請先確認那是什麼；什麼都沒改"
  fi
fi

# ---- 3. 紀錄、複製包（只檢查時不複製）----
TS="$(date +%Y%m%d_%H%M%S)"
mkdir -p /var/log/clfee && chmod 700 /var/log/clfee || finish 11 "FAIL CL_FEE 建不了紀錄資料夾 /var/log/clfee；什麼都沒改"
LOG="/var/log/clfee/patch_${TS}.log"
{ : > "$LOG" && chmod 600 "$LOG"; } 2>/dev/null || { LOG=""; finish 11 "FAIL CL_FEE 寫不了 log（/var/log 滿了或唯讀？）；什麼都沒改"; }
ls -1t /var/log/clfee/patch_*.log 2>/dev/null | tail -n +31 | while read -r f; do rm -f -- "$f"; done
printf '[%s] 包：%s（%s）；這台目前：%s；模式：%s\n' "$(date '+%F %T')" "$NAME" "$PKG_VER" "${OLD:-沒裝過}" "$MODE" >> "$LOG"

if [ "$MODE" = check ]; then
  SRC="$HERE/src"
else
  BUNDLES=/root/clfee-bundle
  KEEP="$BUNDLES/$NAME"
  mkdir -p "$BUNDLES" && chmod 700 "$BUNDLES" || finish 11 "FAIL CL_FEE 建不了 $BUNDLES；什麼都沒改，log：$LOG"
  need=$(( $(du -sk "$HERE" | awk '{print $1}') * 2 + 51200 ))
  free=$(df -Pk "$BUNDLES" | awk 'NR==2 {print $4}')
  [ "${free:-0}" -ge "$need" ] || finish 11 "FAIL CL_FEE $BUNDLES 所在磁碟只剩 $((free / 1024)) MB，至少要 $((need / 1024)) MB；什麼都沒改，log：$LOG"
  rm -rf "$KEEP.tmp" && cp -a "$HERE/." "$KEEP.tmp" && check_sums "$KEEP.tmp" && rm -rf "$KEEP" && mv "$KEEP.tmp" "$KEEP" && touch "$KEEP" \
    || { rm -rf "$KEEP.tmp"; finish 11 "FAIL CL_FEE 複製包到 $BUNDLES 沒成功（磁碟滿？）；什麼都沒改，log：$LOG"; }
  # 只留最近 3 包（不會刪到這次的）
  ls -1dt "$BUNDLES"/patch_clfee_* 2>/dev/null | grep -v '\.tmp$' | grep -v -x -F "$KEEP" | tail -n +3 | while read -r d; do rm -rf -- "$d"; done
  SRC="$KEEP/src"
fi

# ---- 4. 決定要做什麼 ----
if [ "$MODE" = check ]; then
  SCRIPT=install.sh; ARGS=(--check)
elif [ -d "$BASE/app" ] && [ -f "$BASE/clfee.env" ]; then
  SCRIPT=update.sh; ARGS=()
elif [ -f "$BASE/clfee.env" ]; then
  SCRIPT=install.sh; ARGS=(--repair)
else
  SCRIPT=install.sh; ARGS=()
fi
OP="$(logname 2>/dev/null || true)"; OP="${SUDO_USER:-${OP:-root}}"
export CLFEE_OPERATOR="$(printf '%s' "$OP" | tr -cd 'A-Za-z0-9._@-')(up-patch)"
printf '[%s] 執行：%s %s（操作者 %s）\n' "$(date '+%F %T')" "$SCRIPT" "${ARGS[*]+${ARGS[*]}}" "$CLFEE_OPERATOR" >> "$LOG"
case "$MODE/$SCRIPT" in
  check/*)       printf '%s\n' "檢查這台能不能裝 CL_FEE $PKG_VER（不動費用系統）…" >&3 ;;
  run/update.sh) printf '%s\n' "升級 CL_FEE ${OLD:-?} → $PKG_VER，約 1～2 分鐘，過程也寫在 $LOG" >&3 ;;
  *)             printf '%s\n' "安裝 CL_FEE $PKG_VER，約 1～2 分鐘，過程也寫在 $LOG" >&3 ;;
esac

# 安裝程式放在自己的 session 跑：SSH 斷了、按 Ctrl-C 都不會讓它停在一半；畫面同步顯示 log
trap 'printf "%s\n" "（安裝程式會自己跑完再結束，中途停下比較危險；請稍候）" >&3 2>/dev/null' INT TERM
START=$(( $(stat -c %s "$LOG") + 1 ))
setsid bash "$SRC/deploy/linux/$SCRIPT" ${ARGS[@]+"${ARGS[@]}"} >> "$LOG" 2>&1 < /dev/null 3>&- 8>&- &
CPID=$!
tail -c +"$START" --pid="$CPID" -f "$LOG" >&3 2>/dev/null 8>&- &
TPID=$!
while :; do
  wait "$CPID"; RC=$?
  kill -0 "$CPID" 2>/dev/null || break
done
for _ in 1 2 3 4 5; do kill -0 "$TPID" 2>/dev/null || break; sleep 1; done   # 讓畫面印完最後幾行
kill "$TPID" 2>/dev/null; wait "$TPID" 2>/dev/null
trap - INT TERM
printf '[%s] 安裝程式結束碼：%s\n' "$(date '+%F %T')" "$RC" >> "$LOG"

# ---- 5. 結果（以這台實際狀態為準，不只看結束碼）----
# 原因只取安裝程式自己的「[失敗]」行（行首是顏色碼），不會抓到服務紀錄裡的字
REASON="$(grep -a $'^\e\\[1;31m\\[失敗\\]' "$LOG" | tail -n 1 | sed 's/\x1b\[[0-9;]*m//g; s/^\[失敗\] *//; s/（上面[^）]*）//')"
HOWTO="$(grep -a '^  怎麼辦：' "$LOG" | tail -n 1 | sed 's/^  怎麼辦：//')"
REASON="${REASON:-看 log}${HOWTO:+（怎麼辦：$HOWTO）}"
if [ "$MODE" = check ]; then
  [ "$RC" = 0 ] && finish 0 "OK CL_FEE 檢查通過：這台可以裝 $PKG_VER（沒有動到費用系統），log：$LOG"
  finish 23 "FAIL CL_FEE 檢查沒過，原因：$REASON（沒有動到費用系統），log：$LOG"
fi
env_port() { sed -n 's/^APP_PORT=//p' "$BASE/clfee.env" 2>/dev/null | tail -n 1 | tr -cd '0-9'; }
PORT="$(env_port)"; PORT="${PORT:-8030}"
RUNNING=""   # 服務實際回報的版本（/health），不只看 systemctl
for _ in $(seq 1 10); do
  RUNNING="$(curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$PORT/health" 2>/dev/null \
    | grep -o '"build" *: *"v[0-9][0-9.]*' | grep -o 'v[0-9][0-9.]*$')"
  [ -n "$RUNNING" ] && break; sleep 1
done
NOW="$(ver_of "$BASE/app")"
printf '[%s] 結果：結束碼 %s；磁碟上 %s；服務回報 %s\n' "$(date '+%F %T')" "$RC" "${NOW:-無}" "${RUNNING:-沒回應}" >> "$LOG"
if [ "$RC" = 0 ] && [ "$NOW" = "$PKG_VER" ] && [ "$RUNNING" = "$PKG_VER" ]; then
  if [ "$SCRIPT" = install.sh ]; then
    IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    PW="$(grep -a -o '/root/clfee_初始密碼_[0-9_]*\.txt' "$LOG" | tail -n 1)"   # 只報這次新產生的密碼檔
    finish 0 "OK CL_FEE 安裝完成 $PKG_VER，網址 http://${IP:-本機IP}:$PORT${PW:+，初始密碼在 $PW（只有 root 能讀）}"
  fi
  [ "$OLD" = "$PKG_VER" ] && finish 0 "OK CL_FEE 已是 $PKG_VER，沒有變動，服務正常"
  finish 0 "OK CL_FEE $OLD → $PKG_VER"
fi
if [ "$RC" = 0 ] && [ "$NOW" = "$PKG_VER" ]; then
  finish 21 "FAIL CL_FEE 程式已是 $PKG_VER，但服務沒有正常回應（回報：${RUNNING:-沒回應}）；請跑 systemctl restart clfee，起不來再看 journalctl -u clfee -n 80，log：$LOG"
fi
if [ -z "$OLD" ]; then
  finish 22 "FAIL CL_FEE 安裝沒成功，原因：$REASON；修好原因後再跑一次同一包即可，log：$LOG"
fi
if [ -n "$RUNNING" ] && [ "$RUNNING" = "$NOW" ]; then
  finish 20 "FAIL CL_FEE 沒有換版，仍是 $NOW（服務正常），原因：$REASON，log：$LOG"
fi
finish 21 "FAIL CL_FEE 換版沒成功，而且服務現在沒有正常回應（程式版本 ${NOW:-?}），原因：$REASON；請把 log 給開發者，log：$LOG"
