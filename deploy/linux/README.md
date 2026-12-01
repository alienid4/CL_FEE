# 費用系統 FE2：Red Hat 安裝、升級、還原

適用：Red Hat 9 系列（RHEL／Rocky／Alma），內網離線也可以裝。
裝好後是開機自動啟動的服務 `clfee`，預設 port **8030**。同台 WEBIT（3000／8081）、ProjectApp（3333）的 port 會被擋下來，不會撞到。

## 公司做法（.14）：下載一包、放 /tmp、跑 up-patch（跟 WEBIT3、ProjectApp 一樣）

第一次安裝和之後每次升級都是同一個步驟，不用分：

1. 在跳板機用瀏覽器打開 https://github.com/alienid4/CL_FEE/releases/latest ，下載
   `patch_clfee_<版本>_<時間>.tar.gz`（和同名的 `.sha256`）。
2. 用 WinSCP 傳到 .14 的 `/tmp`。**先確認 /tmp 沒有別的 `patch_*.tar.gz`**（WEBIT、ProjectApp 的包），
   因為 up-patch 只抓最新的一包。
3. 在 .14 用 root：
   ```bash
   cd /tmp && sha256sum -c patch_clfee_*.tar.gz.sha256     # 要顯示 OK
   sh /tmp/up-patch.ksh
   ```
4. 看最後一行：
   - `OK CL_FEE 安裝完成 v0.99.2，網址 http://…:8030，初始密碼在 /root/clfee_初始密碼_…txt` → 第一次裝好
   - `OK CL_FEE v0.99.1 → v0.99.2` → 升級好
   - `OK CL_FEE 已是 v0.99.2，沒有變動，服務正常` → 本來就是這版
   - `FAIL CL_FEE 沒有換版，仍是 …（服務正常），原因：…，log：…` → 已自動退回，服務照常；把 log 給開發者
   - 其他 `FAIL …` → 照那一行講的做，或把 log 給開發者

它自己會判斷、不問問題：
- 先核對這是 CL_FEE 的包、每個檔的 SHA256 都對得上、`/opt/clfee` 是費用系統；任何一項不對就停，什麼都不改。
- 沒裝過跑 `install.sh`；裝過跑 `update.sh`（先備份資料庫、失敗自動退回）。
- 包會另存一份在 `/root/clfee-bundle/`（只留最近 3 包），up-patch 把 /tmp 的包搬走也不影響。
- 安裝程式在自己的 session 跑：SSH 斷線、按 Ctrl-C 都不會讓它停在一半。
- 過程記在 `/var/log/clfee/patch_<時間>.log`（留最近 30 份）；部署紀錄寫進 `/opt/clfee/logs/deploy.log`，操作者會標「(up-patch)」。
- 最後會實際連一次服務的健康檢查，確認跑起來的就是這一版，才印 OK。
- 只想檢查這台能不能裝：解開後 `bash patch_clfee_<版本>_<時間>/patch.sh --check`，不動費用系統（只留一份 log）。
- 第一次安裝失敗（例如 port 被占）：設定檔和密碼會保留，失敗的程式移到 `/opt/clfee/app.failed`；修好原因後**再跑一次同一包**就好。
- 包裡的 SHA256SUMS 只能證明「解開後沒壞、沒少、沒多」，不能證明包是誰做的；來源靠 GitHub Release 只有開發者能上傳。下載後用同頁的 `.sha256` 核對整包。
- **緊急退回上一版**（新版上線後才發現問題，up-patch 會擋退版）：
  ```bash
  ls /root/clfee-bundle/                                        # 找上一版的包
  sudo bash /root/clfee-bundle/<上一版的包>/src/deploy/linux/update.sh --allow-downgrade
  ```
  退版只換程式，不動資料庫。新版若改過資料庫結構，要另外照下面「還原資料庫」用升級前的備份（`pre-update_<舊版>_<時間>.db`）還原；這會丟掉升級後輸入的資料，先跟使用者確認。

開發者出新版：`python deploy/uppatch/make_patch.py`（打包目前 commit，放在 `dist/`），再把 `.tar.gz` 和 `.sha256`
傳到 GitHub Release。下面「第一次安裝」「升級」是主機自己能上 GitHub 時的做法。

## 第一次安裝（一鍵）

```bash
git clone https://github.com/alienid4/CL_FEE.git      # 或把整包下載解開
cd CL_FEE
sudo bash deploy/linux/install.sh --check           # 先檢查這台能不能裝（什麼都不改）
sudo bash deploy/linux/install.sh                   # 要換 port：--port 8031
```

安裝程式會自己做完：
1. 檢查以下三件事：
   - Python 3.11 或 3.12，依序找：
     1. 系統的 python3.11／3.12；
     2. 同台 WEBIT3 自帶的可攜式 Python（`/opt/webit3/runtime`），找到就**複製一份**到 `/opt/clfee/runtime` 自己用。
        - 為了安全，來源裡只要有任何檔案不是 root 擁有、或別人可以改，就不複製。Conda 版、超過 800MB、複製後還連回原處的，也不採用。
        - 這份不會跟著 dnf 更新安全修補。系統管理員裝好 python3.11 後，跑 `install.sh --repair` 就會改用系統版；
     3. 都沒有就停下來，請系統管理員 `dnf install -y python3.11`，或用 `--python <路徑>` 指定。
   - 磁碟空間夠不夠。
   - port 有沒有被占用。
2. 建系統帳號 `clfee`，資料夾在 `/opt/clfee/{app,data,backups,logs}`。
3. 用 `deploy/linux/wheels/` 裡隨包附的套件離線安裝，不連外網。
4. 產生設定檔 `/opt/clfee/clfee.env`，只有 root 能讀。
   - 一律要密碼登入。
   - ap01～ap06、admin 各一組隨機密碼，寫在 `/root/clfee_初始密碼_<時間>.txt`，**不印在螢幕上**。
5. 註冊 systemd 服務，開機自動啟動，固定用台北時間。
6. 修正 SELinux 標籤。服務確定起來後才開防火牆的 port：立即生效＋永久，不重新載入整個防火牆，不影響同台其他系統。
7. 寫部署紀錄到 `/opt/clfee/logs/deploy.log`，內容有時間、執行人、版本、commit。

裝好以後：
1. 看密碼：`sudo cat /root/clfee_初始密碼_*.txt`。
2. 用 **admin** 登入，到「系統設定」調整，到「帳號管理」建立個人帳號。
3. 密碼交給各使用者後，刪掉密碼檔。

已經裝過再跑 `install.sh` 會被擋下，請改用 `update.sh`。真的要修復重裝或改 port，加 `--repair`，會先備份資料庫。

## 升級

```bash
cd CL_FEE
git pull
sudo bash deploy/linux/update.sh
```

- 同一版不會動；要強制重裝加 `--force`。
- 新抓的版本比現在舊時會擋下；真的要退版加 `--allow-downgrade`。
- 資料夾有改過的檔案（git 狀態不乾淨）會擋下，避免裝到不知道是哪一版的東西。
- 新程式和套件會先在旁邊準備好，停機時間只有換檔和啟動。
- 升級前會備份資料庫到 `/opt/clfee/backups/pre-update_<舊版>_<時間>.db`，只保留最近 10 份；舊程式留在 `/opt/clfee/app.prev`。
- 新版起不來或升級被中斷，會**自動換回舊程式**。如果新版已經啟動過，連舊資料庫也一起還原。
- 帳號密碼與 `clfee.env` 都不會被改。

## 還原資料庫

```bash
sudo bash deploy/linux/restore.sh                    # 列出可以還原的備份
sudo bash deploy/linux/restore.sh /opt/clfee/backups/fee_20261130_020000.db
```

還原程式會依序做完：
1. 檢查備份檔是否完整。
2. 把「現在的」資料庫另存成 `pre-restore_<時間>.db`。
3. 換上備份，清掉暫存檔，修正權限與 SELinux 標籤。
4. 啟動服務，確認正常。

還原後，備份時間點之後的資料會不見。要反悔，就用同一個指令還原那份 `pre-restore` 檔。

## 日常

| 項次 | 要做什麼 | 指令 |
|---|---|---|
| 1 | 看狀態 | `systemctl status clfee` |
| 2 | 重啟 | `sudo systemctl restart clfee` |
| 3 | 看紀錄 | `journalctl -u clfee -f`（備份失敗也會記在這裡） |
| 4 | 改密碼 | `sudo vi /opt/clfee/clfee.env` 改那一行，再重啟 |
| 5 | 改 port | `sudo bash deploy/linux/install.sh --repair --port 新port`（會一併改防火牆） |
| 6 | 改備份位置 | 改 `clfee.env` 的 `BACKUP_DIR`，再 `sudo bash deploy/linux/install.sh --repair` |
| 7 | 備份 | 每天自動備份到 `/opt/clfee/backups`，至少保留 7 份；時間、保留天數、「立即備份」在系統設定頁 |
| 8 | 部署紀錄 | `cat /opt/clfee/logs/deploy.log` |

備份和資料庫放在同一顆磁碟，主機壞掉會一起不見。請把 `/opt/clfee/backups` 納入公司既有的備份，或定期複製到別台。

## 還沒做（上線前要決定）

1. **HTTPS**：目前是 http。要加 HTTPS 需要公司內部憑證，做法要跟同台 WEBIT、ProjectApp 一致。
2. **備份失敗寄信通知**：目前失敗時會記在 journald，並顯示在系統設定頁。

## 開發者：更新離線套件

改了 `requirements-linux.txt` 的版本後，在可以上網的電腦執行：

```bash
rm -f deploy/linux/wheels/*.whl
for v in 3.11 3.12; do
  PYTHONUTF8=1 python -m pip download -r deploy/linux/requirements-linux.txt -d deploy/linux/wheels \
    --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
    --python-version $v --implementation cp --only-binary=:all:
done
```
