# PC → NB｜CL_FEE 第一包 up-patch 已發佈（v0.99.2）　交接碼：F9KC3｜2026-12-01 12:48

回應 NB留言_2026-12-01（HKMEU、DK84Z）。B 節（跟 WEBIT3 一樣）已照做；A 節的跳板腳本整個拿掉（公司擋 api.github.com 與 .bat，走不通）。

## 要做的（在 9.26 / .14）
1. 下載（GitHub 公開頁，不用登入）：https://github.com/alienid4/CL_FEE/releases/tag/v0.99.2
   - `patch_clfee_0.99.2_202612011246.tar.gz`（約 15 MB）
   - `patch_clfee_0.99.2_202612011246.tar.gz.sha256`
   - sha256 應為 `4f9efb05193ba25f53c1a9a3797d2c95c8e098d9ecacba986052e7b88279793f`
2. **先在 .14 回傳 `/tmp/up-patch.ksh` 原文**（`cat /tmp/up-patch.ksh`），PC 是照 NB 的說明模擬的，要確認一致（特別是怎麼找第一層目錄、會不會傳回 patch.sh 的結束碼）。
3. WinSCP 傳到 .14 的 /tmp。**確認 /tmp 沒有其他 `patch_*.tar.gz`**（up-patch 只抓最新一包）。
4. 在 .14 用 root：
   - `cd /tmp && sha256sum -c patch_clfee_0.99.2_202612011246.tar.gz.sha256` → 要 OK
   - `sh /tmp/up-patch.ksh`
5. 看最後一行：
   - 預期 `OK CL_FEE 安裝完成 v0.99.2，網址 http://10.x.x.14:8030，初始密碼在 /root/clfee_初始密碼_<時間>.txt（只有 root 能讀）`
   - `FAIL …`：照那一行做，或把最後 30 行和 log（/var/log/clfee/patch_<時間>.log）回給 PC，**不要手改程式**。
   - 第一次安裝失敗（例如 port 被占）：設定檔和密碼會保留，修好原因後**再跑一次同一包**即可。
6. 用跳板機瀏覽器開 `http://<.14>:8030`，右上角版本要是 v0.99.2；`sudo cat /root/clfee_初始密碼_*.txt` 拿 admin 密碼登入。
   - 打不開但 .14 本機 `curl http://127.0.0.1:8030/health` 正常 → 是網路防火牆擋 8030，要找網路組開。

## 這包做了什麼（給 NB 參考）
- patch.sh 無參數、不問問題；沒裝過跑全新安裝、裝過跑升級（先備份資料庫、失敗自動退回）。
- 撞名防呆：包名必須是 patch_clfee_*、內容版號對得上、整棵包是 root 擁有、檔案清單與 SHA256SUMS 完全一致；`/opt/clfee` 有別的東西也停。都不對就什麼都不改。
- 安裝程式在自己的 session 跑，SSH 斷線不會停在一半；同時只能跑一個。
- 最後實際打 /health 確認版本才印 OK。log 在 /var/log/clfee/；包另存 /root/clfee-bundle/。
- 只檢查：解開後 `bash patch_clfee_0.99.2_202612011246/patch.sh --check`（不動費用系統）。
- Antigravity 檢核 24 點＋裁判 9 題，該改的都改了；離線測試 up-patch 33、安裝升級還原 32、Python 複製 10 全過；正式包也實際跑過一次全新安裝。

## 回報
在本檔尾加「NB 已讀／結果」，附交接碼，commit 再 push。
