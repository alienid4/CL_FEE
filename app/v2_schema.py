"""V2 助理試用版的 8 張新資料表（契約 AI/V2試用版_MVP契約_2026-11-26.md 第 4 節）。

規則（契約 4.0）：
- 只新增，不改 V1 既有表；跟 V1 payments／請款進度不自動同步。
- 金額一律整數元（INTEGER，MSSQL 用 BIGINT）；比例存百分比 REAL 只用於顯示與計算輸入，
  計算一律 Decimal（見之後的分攤引擎）。
- 時間欄位由應用層寫入台北時間 ISO（含 +08:00），不用 SQLite CURRENT_TIMESTAMP（UTC）。
- 不用 SQLite 專屬語法以外的東西；AUTOINCREMENT 對應 MSSQL IDENTITY。
"""
from __future__ import annotations

import sqlite3

V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS allocation_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT NOT NULL UNIQUE,
    case_id INTEGER,
    expense_id INTEGER,
    basis_type TEXT NOT NULL DEFAULT 'ratio',          -- ratio / headcount / category
    basis_category TEXT NOT NULL DEFAULT '',
    basis_version TEXT NOT NULL DEFAULT '',
    basis_date TEXT NOT NULL DEFAULT '',
    period_label TEXT NOT NULL DEFAULT '',
    original_amount INTEGER NOT NULL DEFAULT 0,        -- 分攤原額（原表 C59）
    rounding_rule TEXT NOT NULL DEFAULT 'top3_round_robin',
    designated_unit_id INTEGER,
    status TEXT NOT NULL DEFAULT 'draft',              -- draft / locked / superseded / void
    replaces_batch_id INTEGER,
    snapshot_json TEXT NOT NULL DEFAULT '',
    locked_by TEXT NOT NULL DEFAULT '',
    locked_at TEXT NOT NULL DEFAULT '',
    voided_by TEXT NOT NULL DEFAULT '',
    voided_at TEXT NOT NULL DEFAULT '',
    void_reason TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS allocation_batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    settlement_id INTEGER NOT NULL,                    -- 綁實際請款（V1 expense_settlements）
    schedule_id INTEGER,                               -- 冗餘，供回查排程
    covered_amount INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(batch_id, settlement_id)
);

CREATE TABLE IF NOT EXISTS allocation_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    unit_master_id INTEGER,
    unit_code TEXT NOT NULL DEFAULT '',                -- 鎖定當下的字面，供原格式列印
    unit_name TEXT NOT NULL DEFAULT '',
    basis_value REAL NOT NULL DEFAULT 0,               -- 人數或比例（百分比 0-100）
    share_pct REAL NOT NULL DEFAULT 0,
    raw_amount TEXT NOT NULL DEFAULT '0',              -- 取整前的精確值，Decimal 字串（不用浮點數）
    computed_amount INTEGER NOT NULL DEFAULT 0,
    rounding_adjust INTEGER NOT NULL DEFAULT 0,
    final_amount INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(batch_id, unit_master_id)
);

CREATE TABLE IF NOT EXISTS reimbursement_forms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_no TEXT NOT NULL UNIQUE,
    case_id INTEGER,
    settle_month TEXT NOT NULL DEFAULT '',
    apply_date TEXT NOT NULL DEFAULT '',
    applicant TEXT NOT NULL DEFAULT '',
    apply_dept TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    total_amount INTEGER NOT NULL DEFAULT 0,           -- F10
    tax_withheld INTEGER NOT NULL DEFAULT 0,           -- F11（＝各受款人加總）
    nhi_withheld INTEGER NOT NULL DEFAULT 0,           -- F12
    advance_offset INTEGER NOT NULL DEFAULT 0,         -- F13
    net_payable INTEGER NOT NULL DEFAULT 0,            -- F14
    payment_method TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',              -- draft / submitted / returned / sent_to_accounting / void
    replaces_form_id INTEGER,
    submitted_by TEXT NOT NULL DEFAULT '',
    submitted_at TEXT NOT NULL DEFAULT '',
    returned_by TEXT NOT NULL DEFAULT '',
    returned_at TEXT NOT NULL DEFAULT '',
    return_reason TEXT NOT NULL DEFAULT '',
    sent_by TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL DEFAULT '',
    voided_by TEXT NOT NULL DEFAULT '',
    voided_at TEXT NOT NULL DEFAULT '',
    void_reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reimbursement_payees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    payee_type TEXT NOT NULL DEFAULT 'vendor',         -- vendor / employee
    payee TEXT NOT NULL DEFAULT '',
    vendor_tax_id TEXT NOT NULL DEFAULT '',
    employee_no TEXT NOT NULL DEFAULT '',
    gross_amount INTEGER NOT NULL DEFAULT 0,
    tax_withheld INTEGER NOT NULL DEFAULT 0,
    nhi_withheld INTEGER NOT NULL DEFAULT 0,
    advance_offset INTEGER NOT NULL DEFAULT 0,
    net_payable INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(form_id, payee_type, payee, vendor_tax_id, employee_no)
);

CREATE TABLE IF NOT EXISTS reimbursement_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    settlement_id INTEGER NOT NULL,
    item_name TEXT NOT NULL DEFAULT '',
    amount INTEGER NOT NULL DEFAULT 0,
    cost_target_type TEXT NOT NULL DEFAULT 'batch',    -- batch / dept
    allocation_batch_id INTEGER,
    unit_master_id INTEGER,
    dept_name TEXT NOT NULL DEFAULT '',
    payee_type TEXT NOT NULL DEFAULT 'vendor',
    payee TEXT NOT NULL DEFAULT '',
    vendor_tax_id TEXT NOT NULL DEFAULT '',
    employee_no TEXT NOT NULL DEFAULT '',
    snap_invoice_no TEXT NOT NULL DEFAULT '',          -- 送出時定格
    snap_invoice_date TEXT NOT NULL DEFAULT '',
    snap_billing_period TEXT NOT NULL DEFAULT '',
    snap_vendor_name TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(form_id, seq)
);

CREATE TABLE IF NOT EXISTS delivery_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL,
    doc_type TEXT NOT NULL DEFAULT '',                 -- form / allocation / invoice / contract / signoff / other
    required INTEGER NOT NULL DEFAULT 0,
    document_id INTEGER,
    received INTEGER NOT NULL DEFAULT 0,
    received_by TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,
    verified_by TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS source_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL DEFAULT '',
    entity_id INTEGER NOT NULL DEFAULT 0,
    file_name TEXT NOT NULL DEFAULT '',
    file_hash TEXT NOT NULL DEFAULT '',
    sheet TEXT NOT NULL DEFAULT '',
    cell_or_row TEXT NOT NULL DEFAULT '',
    page TEXT NOT NULL DEFAULT '',
    captured_value TEXT NOT NULL DEFAULT '',
    captured_by TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_alloc_items_settlement ON allocation_batch_items(settlement_id);
CREATE INDEX IF NOT EXISTS idx_reimb_lines_settlement ON reimbursement_lines(settlement_id);
CREATE INDEX IF NOT EXISTS idx_reimb_lines_batch ON reimbursement_lines(allocation_batch_id);
CREATE INDEX IF NOT EXISTS idx_delivery_form ON delivery_items(form_id);
CREATE INDEX IF NOT EXISTS idx_source_refs_entity ON source_refs(entity, entity_id);
"""

V2_STATUS_VALUES: dict[str, dict[str, set[str]]] = {
    "allocation_batches": {
        "status": {"draft", "locked", "superseded", "void"},
        "basis_type": {"ratio", "headcount", "category"},
        "rounding_rule": {"top3_round_robin", "designated_unit", "largest_remainder"},
    },
    "reimbursement_forms": {
        "status": {"draft", "submitted", "returned", "sent_to_accounting", "void"},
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
}

V2_SOURCE_ENTITIES = frozenset(V2_STATUS_VALUES) | {"allocation_batch_items", "allocation_lines",
                                                    "source_refs"}


def create_v2_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(V2_SCHEMA)
