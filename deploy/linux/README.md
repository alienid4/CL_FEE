# 費用系統 FE2：Red Hat 安裝、升級、還原

適用：Red Hat 9 系列（RHEL／Rocky／Alma），內網離線也可以裝。
裝好後是開機自動啟動的服務 `clfee`，預設 port **8030**。同台 WEBIT（3000／8081）、ProjectApp（3333）的 port 會被擋下來，不會撞到。

## 主機沒有外網時（.14 就是）：用跳板機一鍵推

1. 把 `deploy/jump/` 裡的 `clfee_push.bat`、`clfee_push.ps1` 放到跳板機的同一個資料夾。跳板機要能上 GitHub，也要能 ssh 到主機。
2. 點兩下 `clfee_push.bat`：
   - 第一次會問主機 IP，之後就記住。要換主機，刪掉同資料夾的 `clfee_push.conf`。
   - 動主機前會列出「目標主機、要裝的版本、commit」，打 Y 才繼續。
   - 每次都會問一次 root 密碼，由 ssh 自己問，程式碰不到密碼。
3. 它會：
   - 查 GitHub 上最新的 commit，就下載那一版（下載途中有人推新版也不會混到）。用 Windows 內建的 tar 確認壓縮檔完整。
   - 傳到主機後，比對主機收到的跟跳板機下載的一模一樣（SHA256），再解開。注意：這只證明傳輸沒壞，不證明 GitHub 上的內容可信；內容是否可信，靠的是只有開發者能推 main。
   - 主機沒裝過就跑 `install.sh`；裝過就跑 `update.sh`；裝到一半壞掉（有設定檔但沒有程式）就跑 `install.sh --repair`。
   - 完整輸出另存在主機的 `/root/clfee_push_last.log`；部署紀錄會寫進這次的 commit。
4. 第一次裝好後，在主機上看密碼：`cat /root/clfee_初始密碼_*.txt`。

其他用法（在跳板機的命令列執行）：
- **只檢查、不改任何東西**：`powershell -File clfee_push.ps1 -Check`。第一次上新主機前先跑一次，會看 Python、磁碟、port、SELinux、防火牆。
- **裝指定版本**（例如退回舊版）：`powershell -File clfee_push.ps1 -Branch <commit 或 tag>`。退版時，主機上的 update.sh 會先擋下來，要人確認。
- 主機指紋：第一次連會記下來；之後指紋變了，ssh 會直接擋下，避免連到冒充的主機。
- 部署紀錄會記下操作的人，也就是跳板機上的 Windows 帳號和電腦名稱。

之後每次升級都一樣，點兩下就好。下面「第一次安裝」「升級」是主機自己能上 GitHub 時的做法。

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
