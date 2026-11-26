"""V2 助理試用版 S1：新資料表（契約 AI/V2試用版_MVP契約_2026-11-26.md 第 4 節）。

只新增、不改 V1 既有表；重跑建表不報錯；唯一鍵、CHECK 約束、索引跟契約一致。
2026-11-26 依 Antigravity 審查 11 點與裁判補強。
"""
import sqlite3

import pytest

COMMON = {"id", "created_by", "created_at"}
V2_TABLES = {
    "allocation_batches": {"batch_no", "case_id", "expense_id", "basis_type", "basis_category",
                           "basis_version", "basis_date", "period_label", "original_amount",
                           "rounding_rule", "designated_unit_id", "status", "replaces_batch_id",
                           "snapshot_json", "locked_by", "locked_at", "voided_by", "voided_at",
                           "void_reason", "note"},
    "allocation_batch_items": {"batch_id", "settlement_id", "schedule_id", "covered_amount"},
    "allocation_lines": {"batch_id", "seq", "unit_master_id", "unit_code", "unit_name",
                         "basis_value", "share_pct", "raw_amount", "computed_amount",
                         "rounding_adjust", "final_amount"},
    "reimbursement_forms": {"form_no", "case_id", "settle_month", "apply_date", "applicant",
                            "apply_dept", "note", "total_amount", "tax_withheld", "nhi_withheld",
                            "advance_offset", "net_payable", "payment_method", "status",
                            "replaces_form_id", "submitted_by", "submitted_at", "returned_by",
                            "returned_at", "return_reason", "sent_by", "sent_at", "voided_by",
                            "voided_at", "void_reason"},
    "reimbursement_payees": {"form_id", "payee_type", "payee_key", "payee", "vendor_tax_id",
                             "employee_no", "gross_amount", "tax_withheld", "nhi_withheld",
                             "advance_offset", "net_payable"},
    "reimbursement_lines": {"form_id", "seq", "settlement_id", "item_name", "amount",
                            "cost_target_type", "allocation_batch_id", "unit_master_id",
                            "dept_name", "payee_type", "payee_key", "payee", "vendor_tax_id",
                            "employee_no", "snap_invoice_no", "snap_invoice_date",
                            "snap_billing_period", "snap_vendor_name"},
    "reimbursement_line_allocations": {"line_id", "unit_master_id", "unit_code", "unit_name", "amount"},
    "delivery_items": {"form_id", "doc_type", "required", "document_id", "received",
                       "received_by", "received_at", "verified", "verified_by", "verified_at",
                       "note"},
    "source_refs": {"entity", "entity_id", "file_name", "file_hash", "sheet", "cell_or_row",
                    "page", "captured_value", "captured_by", "captured_at"},
}
MONEY_COLUMNS = {
    "allocation_batches": ["original_amount"],
    "allocation_batch_items": ["covered_amount"],
    "allocation_lines": ["computed_amount", "rounding_adjust", "final_amount"],
    "reimbursement_forms": ["total_amount", "tax_withheld", "nhi_withheld", "advance_offset", "net_payable"],
    "reimbursement_payees": ["gross_amount", "tax_withheld", "nhi_withheld", "advance_offset", "net_payable"],
    "reimbursement_lines": ["amount"],
    "reimbursement_line_allocations": ["amount"],
}
DECIMAL_TEXT_COLUMNS = {"allocation_lines": ["basis_value", "share_pct", "raw_amount"]}
INDEXES = {"idx_alloc_items_settlement", "idx_reimb_lines_settlement", "idx_reimb_lines_batch",
           "idx_delivery_form", "idx_source_refs_entity", "uq_alloc_replaces_active",
           "uq_form_replaces_active"}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "v2.db"
    monkeypatch.setenv("SQLITE_PATH", str(path))
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(path)
    yield conn
    conn.close()


def _cols(conn, table):
    return {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}


def _batch(db, no="ALC-1", **kw):
    f = {"batch_no": no, "case_id": 1, "expense_id": 1, "original_amount": 100, **kw}
    cols = ", ".join(f)
    db.execute(f"INSERT INTO allocation_batches ({cols}) VALUES ({', '.join('?' * len(f))})", list(f.values()))


def _form(db, no="RMB-1", **kw):
    f = {"form_no": no, "case_id": 1, **kw}
    cols = ", ".join(f)
    db.execute(f"INSERT INTO reimbursement_forms ({cols}) VALUES ({', '.join('?' * len(f))})", list(f.values()))


def test_all_v2_tables_exist_with_contract_columns(db):
    from app.v2_schema import V2_TABLE_NAMES
    assert set(V2_TABLE_NAMES) == set(V2_TABLES)
    for table, expected in V2_TABLES.items():
        cols = _cols(db, table)
        assert cols, f"{table} 沒建出來"
        missing = (expected | COMMON) - set(cols)
        assert not missing, f"{table} 少欄位：{sorted(missing)}"


def test_money_columns_are_integer_and_ratios_are_decimal_text(db):
    for table, columns in MONEY_COLUMNS.items():
        cols = _cols(db, table)
        for c in columns:
            assert cols[c][2].upper() == "INTEGER", f"{table}.{c} 型別是 {cols[c][2]}"
    for table, columns in DECIMAL_TEXT_COLUMNS.items():
        cols = _cols(db, table)
        for c in columns:
            assert cols[c][2].upper() == "TEXT", f"{table}.{c} 不能用浮點數"


def test_indexes_exist(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert INDEXES <= names


def test_initialize_is_idempotent(db):
    from app import store
    store.initialize_database()
    store.initialize_database()


def test_unique_keys(db):
    _batch(db, "ALC-2026-0074-01")
    with pytest.raises(sqlite3.IntegrityError):
        _batch(db, "ALC-2026-0074-01")
    db.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (1, 9, 100)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (1, 9, 50)")
    db.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id) VALUES (1, 1, 5)")
    with pytest.raises(sqlite3.IntegrityError):   # 同批次同單位
        db.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id) VALUES (1, 2, 5)")
    with pytest.raises(sqlite3.IntegrityError):   # 同批次同序號
        db.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id) VALUES (1, 1, 6)")
    with pytest.raises(sqlite3.IntegrityError):   # 單位必填（NULL 會讓唯一鍵失效）
        db.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id) VALUES (1, 3, NULL)")
    _form(db, "RMB-2026-0074-01")
    with pytest.raises(sqlite3.IntegrityError):
        _form(db, "RMB-2026-0074-01")
    db.execute("INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, allocation_batch_id) VALUES (1, 1, 9, 10, 1)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, allocation_batch_id) VALUES (1, 1, 9, 10, 1)")


def test_same_payee_with_different_name_is_one_payee(db):
    """同一張單同一統編，名稱寫法不同也只能一筆（識別鍵用統編，不用顯示名稱）。"""
    db.execute("INSERT INTO reimbursement_payees (form_id, payee_key, payee, vendor_tax_id) VALUES (1, '96979933', '中華電信', '96979933')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO reimbursement_payees (form_id, payee_key, payee, vendor_tax_id) VALUES (1, '96979933', '中華電信股份有限公司', '96979933')")


@pytest.mark.parametrize("sql", [
    "INSERT INTO allocation_batches (batch_no, case_id, expense_id, original_amount) VALUES ('X', 1, 1, 0)",
    "INSERT INTO allocation_batches (batch_no, case_id, expense_id, original_amount) VALUES ('X', NULL, 1, 10)",
    "INSERT INTO allocation_batches (batch_no, case_id, expense_id, original_amount, basis_type) VALUES ('X', 1, 1, 10, 'category')",
    "INSERT INTO allocation_batches (batch_no, case_id, expense_id, original_amount, status) VALUES ('X', 1, 1, 10, 'void')",
    "INSERT INTO allocation_batches (batch_no, case_id, expense_id, original_amount, status) VALUES ('X', 1, 1, 10, 'bogus')",
    "INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (1, 1, 0)",
    "INSERT INTO allocation_lines (batch_id, seq, unit_master_id, final_amount) VALUES (1, 1, 1, -1)",
    "INSERT INTO reimbursement_forms (form_no, case_id, tax_withheld) VALUES ('X', 1, -1)",
    "INSERT INTO reimbursement_forms (form_no, case_id, net_payable) VALUES ('X', 1, -1)",
    "INSERT INTO reimbursement_forms (form_no, case_id, status) VALUES ('X', 1, 'void')",
    "INSERT INTO reimbursement_forms (form_no, case_id, status) VALUES ('X', 1, 'returned')",
    "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, allocation_batch_id) VALUES (1, 1, 1, 0, 1)",
    # 二選一：batch 卻沒給批次、dept 卻沒給部門、兩個都給
    "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount) VALUES (1, 1, 1, 10)",
    "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, cost_target_type) VALUES (1, 1, 1, 10, 'dept')",
    "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, allocation_batch_id, unit_master_id) VALUES (1, 1, 1, 10, 1, 1)",
    "INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount, allocation_batch_id, vendor_tax_id, employee_no) VALUES (1, 1, 1, 10, 1, '12345678', 'E1')",
    "INSERT INTO delivery_items (form_id, received, verified) VALUES (1, 0, 1)",
    "INSERT INTO delivery_items (form_id, doc_type) VALUES (1, 'bogus')",
    "INSERT INTO source_refs (entity, entity_id) VALUES ('cases', 1)",
])
def test_check_constraints_block_bad_rows(db, sql):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(sql)


def test_replacement_chain_cannot_fork(db):
    """同一舊版只能被一個有效新版取代；作廢的不算。"""
    _batch(db, "ALC-1")
    _batch(db, "ALC-2", replaces_batch_id=1)
    with pytest.raises(sqlite3.IntegrityError):
        _batch(db, "ALC-3", replaces_batch_id=1)
    _batch(db, "ALC-4", replaces_batch_id=1, status="void", void_reason="重開")   # 作廢的可以
    _form(db, "RMB-1")
    _form(db, "RMB-2", replaces_form_id=1)
    with pytest.raises(sqlite3.IntegrityError):
        _form(db, "RMB-3", replaces_form_id=1)


def test_v1_untouched(db):
    """只新增不改既有表；V1 狀態字典不被改動。"""
    from app import store
    from app.v2_schema import V2_TABLE_NAMES
    cols = _cols(db, "expense_settlements")
    assert cols["claim_amount"][2].upper() == "REAL"
    assert "allocation_batch_id" not in cols
    assert not set(V2_TABLE_NAMES) & set(store.STATUS_VALUES)


def test_validate_status_fields_covers_v2():
    from app import store
    store.validate_status_fields("reimbursement_forms", {"status": "submitted", "payment_method": "transfer"})
    store.validate_status_fields("allocation_batches", {"basis_type": "headcount", "rounding_rule": "designated_unit"})
    with pytest.raises(ValueError):
        store.validate_status_fields("reimbursement_forms", {"status": "approved"})
    with pytest.raises(ValueError):
        store.validate_status_fields("allocation_batches", {"rounding_rule": "random"})
    with pytest.raises(ValueError):
        store.validate_status_fields("source_refs", {"entity": "cases"})
    store.validate_status_fields("cases", {"status": "approved"})   # V1 照舊
