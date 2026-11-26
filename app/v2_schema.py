"""V2 助理試用版的新資料表（契約 AI/V2試用版_MVP契約_2026-11-26.md 第 4 節）。

規則（契約 4.0）：
- 只新增，不改 V1 既有表；跟 V1 payments／請款進度不自動同步。
- 金額一律整數元（INTEGER；MSSQL 對應 BIGINT）。比例、人數、取整前精確值存 Decimal 字串（TEXT），
  不讓浮點數進資料庫；計算一律 Decimal（見分攤引擎）。
- 時間欄位由應用層寫入台北時間 ISO（含 +08:00），不用 SQLite CURRENT_TIMESTAMP（UTC）。
  選填的時間欄位沒有值時存 NULL（不存空字串），日後轉 MSSQL DATETIMEOFFSET 不用清洗。
- 唯一鍵、索引用到的文字欄位一律宣告 VARCHAR(n)（SQLite 視同 TEXT），對應 MSSQL NVARCHAR(n)。
- 金額、狀態的底線規則直接寫成 CHECK 約束（ANSI SQL，MSSQL 通用），應用層再做完整檢核。
- 搬 MSSQL 時另寫 T-SQL 遷移腳本（IF NOT EXISTS、AUTOINCREMENT 不是 T-SQL），2026-11-26 裁判同意。
"""
from __future__ import annotations

import sqlite3

V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS allocation_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no VARCHAR(40) NOT NULL UNIQUE,
    case_id INTEGER NOT NULL,                          -- 沒有案件的費用不能建批次（先掛案）
    expense_id INTEGER NOT NULL,
    basis_type VARCHAR(16) NOT NULL DEFAULT 'ratio'
        CHECK (basis_type IN ('ratio', 'headcount', 'category')),
    basis_category VARCHAR(64) NOT NULL DEFAULT '',
    basis_version VARCHAR(32) NOT NULL DEFAULT '',
    basis_date VARCHAR(32) NOT NULL DEFAULT '',
    period_label VARCHAR(64) NOT NULL DEFAULT '',
    original_amount INTEGER NOT NULL CHECK (original_amount > 0),   -- 分攤原額（原表 C59）
    rounding_rule VARCHAR(24) NOT NULL DEFAULT 'top3_round_robin'
        CHECK (rounding_rule IN ('top3_round_robin', 'designated_unit', 'largest_remainder')),
    designated_unit_id INTEGER,
    status VARCHAR(16) NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'locked', 'superseded', 'void')),
    replaces_batch_id INTEGER,
    snapshot_json TEXT NOT NULL DEFAULT '',
    locked_by VARCHAR(64),
    locked_at VARCHAR(32),
    voided_by VARCHAR(64),
    voided_at VARCHAR(32),
    void_reason TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    CHECK (basis_type <> 'category' OR basis_category <> ''),
    CHECK (rounding_rule <> 'designated_unit' OR designated_unit_id IS NOT NULL),
    CHECK (status <> 'void' OR void_reason <> '')
);

CREATE TABLE IF NOT EXISTS allocation_batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    settlement_id INTEGER NOT NULL,                    -- 綁實際請款（V1 expense_settlements）
    schedule_id INTEGER,                               -- 冗餘，供回查排程
    covered_amount INTEGER NOT NULL CHECK (covered_amount > 0),
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(batch_id, settlement_id)
);

CREATE TABLE IF NOT EXISTS allocation_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    unit_master_id INTEGER NOT NULL,                   -- 必綁單位主檔（同碼異名不分裂）
    unit_code VARCHAR(32) NOT NULL DEFAULT '',         -- 鎖定當下的字面，供原格式列印
    unit_name VARCHAR(128) NOT NULL DEFAULT '',
    basis_value TEXT NOT NULL DEFAULT '0',             -- 人數或比例（百分比 0-100），Decimal 字串
    share_pct TEXT NOT NULL DEFAULT '0',               -- 計算用比例，Decimal 字串
    raw_amount TEXT NOT NULL DEFAULT '0',              -- 取整前精確值，Decimal 字串
    computed_amount INTEGER NOT NULL DEFAULT 0 CHECK (computed_amount >= 0),
    rounding_adjust INTEGER NOT NULL DEFAULT 0,
    final_amount INTEGER NOT NULL DEFAULT 0 CHECK (final_amount >= 0),
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(batch_id, unit_master_id),
    UNIQUE(batch_id, seq)
);

CREATE TABLE IF NOT EXISTS reimbursement_forms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_no VARCHAR(40) NOT NULL UNIQUE,
    case_id INTEGER NOT NULL,
    settle_month VARCHAR(7) NOT NULL DEFAULT '',
    apply_date VARCHAR(10) NOT NULL DEFAULT '',
    applicant VARCHAR(64) NOT NULL DEFAULT '',
    apply_dept VARCHAR(128) NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    total_amount INTEGER NOT NULL DEFAULT 0 CHECK (total_amount >= 0),        -- F10
    tax_withheld INTEGER NOT NULL DEFAULT 0 CHECK (tax_withheld >= 0),        -- F11（＝各受款人加總）
    nhi_withheld INTEGER NOT NULL DEFAULT 0 CHECK (nhi_withheld >= 0),        -- F12
    advance_offset INTEGER NOT NULL DEFAULT 0 CHECK (advance_offset >= 0),    -- F13
    net_payable INTEGER NOT NULL DEFAULT 0 CHECK (net_payable >= 0),          -- F14
    payment_method VARCHAR(16) NOT NULL DEFAULT '',
    status VARCHAR(24) NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'submitted', 'returned', 'sent_to_accounting', 'void')),
    replaces_form_id INTEGER,
    submitted_by VARCHAR(64),
    submitted_at VARCHAR(32),
    returned_by VARCHAR(64),
    returned_at VARCHAR(32),
    return_reason TEXT NOT NULL DEFAULT '',
    sent_by VARCHAR(64),
    sent_at VARCHAR(32),
    voided_by VARCHAR(64),
    voided_at VARCHAR(32),
    void_reason TEXT NOT NULL DEFAULT '',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    CHECK (status <> 'void' OR void_reason <> ''),
    CHECK (status <> 'returned' OR return_reason <> '')
);

CREATE TABLE IF NOT EXISTS reimbursement_payees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    payee_type VARCHAR(16) NOT NULL DEFAULT 'vendor' CHECK (payee_type IN ('vendor', 'employee')),
    payee_key VARCHAR(64) NOT NULL,                    -- 識別鍵：廠商用統編、員工用員編（不用顯示名稱）
    payee VARCHAR(128) NOT NULL DEFAULT '',
    vendor_tax_id VARCHAR(8) NOT NULL DEFAULT '',
    employee_no VARCHAR(32) NOT NULL DEFAULT '',
    gross_amount INTEGER NOT NULL DEFAULT 0 CHECK (gross_amount >= 0),
    tax_withheld INTEGER NOT NULL DEFAULT 0 CHECK (tax_withheld >= 0),
    nhi_withheld INTEGER NOT NULL DEFAULT 0 CHECK (nhi_withheld >= 0),
    advance_offset INTEGER NOT NULL DEFAULT 0 CHECK (advance_offset >= 0),
    net_payable INTEGER NOT NULL DEFAULT 0 CHECK (net_payable >= 0),
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(form_id, payee_key),
    CHECK ((payee_type = 'vendor' AND employee_no = '') OR (payee_type = 'employee' AND vendor_tax_id = ''))
);

CREATE TABLE IF NOT EXISTS reimbursement_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    settlement_id INTEGER NOT NULL,
    item_name VARCHAR(256) NOT NULL DEFAULT '',
    amount INTEGER NOT NULL CHECK (amount > 0),
    cost_target_type VARCHAR(8) NOT NULL DEFAULT 'batch' CHECK (cost_target_type IN ('batch', 'dept')),
    allocation_batch_id INTEGER,
    unit_master_id INTEGER,
    dept_name VARCHAR(128) NOT NULL DEFAULT '',
    payee_type VARCHAR(16) NOT NULL DEFAULT 'vendor' CHECK (payee_type IN ('vendor', 'employee')),
    payee_key VARCHAR(64) NOT NULL DEFAULT '',
    payee VARCHAR(128) NOT NULL DEFAULT '',
    vendor_tax_id VARCHAR(8) NOT NULL DEFAULT '',
    employee_no VARCHAR(32) NOT NULL DEFAULT '',
    snap_invoice_no VARCHAR(32) NOT NULL DEFAULT '',   -- 送出時定格
    snap_invoice_date VARCHAR(10) NOT NULL DEFAULT '',
    snap_billing_period VARCHAR(32) NOT NULL DEFAULT '',
    snap_vendor_name VARCHAR(128) NOT NULL DEFAULT '',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(form_id, seq),
    -- 二選一：分攤批次 或 部門
    CHECK ((cost_target_type = 'batch' AND allocation_batch_id IS NOT NULL AND unit_master_id IS NULL)
        OR (cost_target_type = 'dept' AND allocation_batch_id IS NULL AND unit_master_id IS NOT NULL)),
    -- 二選一：廠商統編 或 員工編號
    CHECK ((payee_type = 'vendor' AND employee_no = '') OR (payee_type = 'employee' AND vendor_tax_id = ''))
);

-- 部分引用分攤批次時，各部門「本次分攤額」（2026-11-26 裁判第 2 點；合計＝該列 amount）
CREATE TABLE IF NOT EXISTS reimbursement_line_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id INTEGER NOT NULL,
    unit_master_id INTEGER NOT NULL,
    unit_code VARCHAR(32) NOT NULL DEFAULT '',
    unit_name VARCHAR(128) NOT NULL DEFAULT '',
    amount INTEGER NOT NULL CHECK (amount >= 0),
    prior_used INTEGER NOT NULL DEFAULT 0,             -- 送出當下，這個部門在同一批次已被其他單（含本單前面列）用掉多少（定格）
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(line_id, unit_master_id)
);

CREATE TABLE IF NOT EXISTS delivery_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    doc_type VARCHAR(16) NOT NULL DEFAULT 'other'
        CHECK (doc_type IN ('form', 'allocation', 'invoice', 'contract', 'signoff', 'other')),
    required INTEGER NOT NULL DEFAULT 0 CHECK (required IN (0, 1)),
    document_id INTEGER,
    received INTEGER NOT NULL DEFAULT 0 CHECK (received IN (0, 1)),
    received_by VARCHAR(64),
    received_at VARCHAR(32),
    verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    verified_by VARCHAR(64),
    verified_at VARCHAR(32),
    note TEXT NOT NULL DEFAULT '',
    source_key VARCHAR(64) NOT NULL DEFAULT '',        -- 必附項的來源：form / settlement:ID / batch:ID / contract:ID
    obsolete INTEGER NOT NULL DEFAULT 0 CHECK (obsolete IN (0, 1)),   -- 申請單改了、不再需要的必附項
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    CHECK (verified = 0 OR received = 1)               -- 沒收到不能勾核對過
);

CREATE TABLE IF NOT EXISTS source_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity VARCHAR(40) NOT NULL CHECK (entity IN (
        'allocation_batches', 'allocation_batch_items', 'allocation_lines', 'reimbursement_forms',
        'reimbursement_payees', 'reimbursement_lines', 'reimbursement_line_allocations', 'delivery_items')),
    entity_id INTEGER NOT NULL,
    file_name VARCHAR(256) NOT NULL DEFAULT '',
    file_hash VARCHAR(64) NOT NULL DEFAULT '',
    sheet VARCHAR(64) NOT NULL DEFAULT '',
    cell_or_row VARCHAR(32) NOT NULL DEFAULT '',
    page VARCHAR(16) NOT NULL DEFAULT '',
    captured_value TEXT NOT NULL DEFAULT '',
    captured_by VARCHAR(64) NOT NULL DEFAULT '',
    captured_at VARCHAR(32) NOT NULL DEFAULT '',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at VARCHAR(32) NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_alloc_items_settlement ON allocation_batch_items(settlement_id);
CREATE INDEX IF NOT EXISTS idx_reimb_lines_settlement ON reimbursement_lines(settlement_id);
CREATE INDEX IF NOT EXISTS idx_reimb_lines_batch ON reimbursement_lines(allocation_batch_id);
CREATE INDEX IF NOT EXISTS idx_delivery_form ON delivery_items(form_id);
CREATE INDEX IF NOT EXISTS idx_source_refs_entity ON source_refs(entity, entity_id);
-- 取代關係最後防線：同一舊版最多被一個有效新版取代（SQLite／MSSQL 都支援帶條件的唯一索引）
CREATE UNIQUE INDEX IF NOT EXISTS uq_alloc_replaces_active ON allocation_batches(replaces_batch_id)
    WHERE replaces_batch_id IS NOT NULL AND status IN ('draft', 'locked');
CREATE UNIQUE INDEX IF NOT EXISTS uq_form_replaces_active ON reimbursement_forms(replaces_form_id)
    WHERE replaces_form_id IS NOT NULL AND status <> 'void';
"""

V2_TABLE_NAMES = (
    "allocation_batches", "allocation_batch_items", "allocation_lines", "reimbursement_forms",
    "reimbursement_payees", "reimbursement_lines", "reimbursement_line_allocations",
    "delivery_items", "source_refs",
)

V2_STATUS_VALUES: dict[str, dict[str, set[str]]] = {
    "allocation_batches": {
        "status": {"draft", "locked", "superseded", "void"},
        "basis_type": {"ratio", "headcount", "category"},
        "rounding_rule": {"top3_round_robin", "designated_unit", "largest_remainder"},
    },
    "reimbursement_forms": {
        "status": {"draft", "submitted", "returned", "sent_to_accounting", "void"},
        # 照原申請單 E16：匯款／開立支票／銀行扣帳（空＝未填）
        "payment_method": {"", "transfer", "check", "debit"},
    },
    "reimbursement_lines": {
        "cost_target_type": {"batch", "dept"},
        "payee_type": {"vendor", "employee"},
    },
    "reimbursement_payees": {
        "payee_type": {"vendor", "employee"},
    },
    "delivery_items": {
        "doc_type": {"form", "allocation", "invoice", "contract", "signoff", "other"},
    },
    "source_refs": {
        "entity": set(V2_TABLE_NAMES) - {"source_refs"},
    },
}


def create_v2_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(V2_SCHEMA)
    # 早期建出的 delivery_items 沒有來源鍵與失效標記，補欄位（只新增欄位，不動資料）
    cols = {r[1] if not isinstance(r, dict) else r["name"] for r in conn.execute("PRAGMA table_info(delivery_items)")}
    if "source_key" not in cols:
        conn.execute("ALTER TABLE delivery_items ADD COLUMN source_key VARCHAR(64) NOT NULL DEFAULT ''")
    if "obsolete" not in cols:
        conn.execute("ALTER TABLE delivery_items ADD COLUMN obsolete INTEGER NOT NULL DEFAULT 0")
    ra = {r[1] if not isinstance(r, dict) else r["name"] for r in conn.execute("PRAGMA table_info(reimbursement_line_allocations)")}
    if "prior_used" not in ra:
        conn.execute("ALTER TABLE reimbursement_line_allocations ADD COLUMN prior_used INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_delivery_source ON delivery_items(form_id, source_key)"
                 " WHERE source_key <> ''")
