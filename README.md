# CL_FEE 費用系統

資訊部門的費用管控系統：把「預算 → 合約 → 每期請款 → 分攤到各部門 → 核銷申請單 → 交會計」從助理的 Excel 搬進系統，主管看得到每案卡在哪。

- 技術：Python（FastAPI）＋ SQLite ＋ 原生 HTML/JS（不用 build）
- 目前版本與歷程：`CHANGELOG.md`
- 公司測試主機：.14（port 8030），用 up-patch 安裝／升級，見 `deploy/linux/README.md`

## 新接手先看

**`docs/接手導覽.html`**（下載後用瀏覽器直接開，不用網路）：架構圖、業務流程與畫面、程式地圖、資料表、安裝升級、專案時程表、文件索引（哪些舊文件已過時）。

要寫程式再看 **`docs/開發者手冊.html`**：API 清單、資料字典（每張表每個欄位）、業務規則、雷區、測試、決策紀錄。由 `python scripts/gen_dev_handbook.py` 從程式自動產生，改了 API 或資料表就重跑。

## 本機開發

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --port 8000
pytest
```

規矩：每次 commit 升版號（`app/main.py` BACKEND_BUILD、`app/web/app.js` BUILD_TAG、`CHANGELOG.md`、`index.html` 的 `?v=`）；repo 公開，不放公司 IP、帳密、真實資料。

（原本放在這裡的「開發包範本」說明移到 `docs/README_開發包範本_舊.md`。）
