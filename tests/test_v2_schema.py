"""V2 助理試用版 S1：8 張新資料表（契約 AI/V2試用版_MVP契約_2026-11-26.md 第 4 節）。

只新增、不改 V1 既有表；重跑建表不報錯；唯一鍵與欄位跟契約一致。
"""
import os
import sqlite3

import pytest

V2_TABLES = {
    "allocation_batches": {"batch_no", "case_id", "expense_id", "basis_type", "basis_category",
                           "basis_version", "basis_date", "period_label", "original_amount",
                           "rounding_rule", "designated_unit_id", "status", "replaces_batch_id",
                           "snapshot_json", "locked_by", "locked_at", "voided_by", "voided_at",
                           "void_reason", "note", "created_by", "created_at"},
    "allocation_batch_items": {"batch_id", "settlement_id", "schedule_id", "covered_amount"},
    "allocation_lines": {"batch_id", "seq", "unit_master_id", "unit_code", "unit_name",
                         "basis_value", "share_pct", "raw_amount", "computed_amount",
                         "rounding_adjust", "final_amount"},
    "reimbursement_forms": {"form_no", "case_id", "settle_month", "apply_date", "applicant",
                            "apply_dept", "note", "total_amount", "tax_withheld", "nhi_withheld",
                            "advance_offset", "net_payable", "payment_method", "status",
                            "replaces_form_id", "submitted_by", "submitted_at", "returned_by",
                            "returned_at", "return_reason", "sent_by", "sent_at", "voided_by",
                            "voided_at", "void_reason", "created_by", "created_at"},
    "reimbursement_payees": {"form_id", "payee_type", "payee", "vendor_tax_id", "employee_no",
                             "gross_amount", "tax_withheld", "nhi_withheld", "advance_offset",
                             "net_payable"},
    "reimbursement_lines": {"form_id", "seq", "settlement_id", "item_name", "amount",
                            "cost_target_type", "allocation_batch_id", "unit_master_id",
                            "dept_name", "payee_type", "payee", "vendor_tax_id", "employee_no",
                            "snap_invoice_no", "snap_invoice_date", "snap_billing_period",
                            "snap_vendor_name"},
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
}


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "v2.db"
    os.environ["SQLITE_PATH"] = str(path)
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(path)
    yield conn
    conn.close()


def _cols(conn, table):
    return {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}


def test_all_v2_tables_exist_with_contract_columns(db):
    for table, expected in V2_TABLES.items():
        cols = _cols(db, table)
        assert cols, f"{table} 沒建出來"
        missing = expected - set(cols)
        assert not missing, f"{table} 少欄位：{sorted(missing)}"


def test_money_columns_are_integer_not_real(db):
    """金額存整數元（契約 4.0）：不能用 REAL 浮點數。"""
    for table, columns in MONEY_COLUMNS.items():
        cols = _cols(db, table)
        for c in columns:
            assert cols[c][2].upper() == "INTEGER", f"{table}.{c} 型別是 {cols[c][2]}"


def test_raw_amount_keeps_exact_decimal_text(db):
    """取整前的精確值用 Decimal 字串存，不能被截成整數或浮點數。"""
    assert _cols(db, "allocation_lines")["raw_amount"][2].upper() == "TEXT"


def test_initialize_is_idempotent(db, tmp_path):
    from app import store
    store.initialize_database()   # 重跑不能報錯
    store.initialize_database()


def test_unique_keys(db):
    db.execute("INSERT INTO allocation_batches (batch_no, original_amount) VALUES ('ALC-2026-0074-01', 100)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO allocation_batches (batch_no, original_amount) VALUES ('ALC-2026-0074-01', 100)")
    db.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (1, 9, 100)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (1, 9, 50)")
    db.execute("INSERT INTO reimbursement_forms (form_no) VALUES ('RMB-2026-0074-01')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO reimbursement_forms (form_no) VALUES ('RMB-2026-0074-01')")
    db.execute("INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount) VALUES (1, 1, 9, 10)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO reimbursement_lines (form_id, seq, settlement_id, amount) VALUES (1, 1, 9, 10)")


def test_v1_tables_untouched(db):
    """只新增不改既有表：抽查 V1 請款表欄位仍是原樣。"""
    cols = _cols(db, "expense_settlements")
    assert cols["claim_amount"][2].upper() == "REAL"
    assert "allocation_batch_id" not in cols


def test_v2_status_values_registered():
    from app import store
    assert store.STATUS_VALUES["allocation_batches"]["status"] == {"draft", "locked", "superseded", "void"}
    assert store.STATUS_VALUES["reimbursement_forms"]["status"] == {
        "draft", "submitted", "returned", "sent_to_accounting", "void"}
