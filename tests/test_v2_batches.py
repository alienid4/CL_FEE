"""V2 S3：分攤批次（建草稿、鎖定留快照、候選版本與影響清單、作廢）。契約 4.1 規則 2、3、5、6，驗收案例 6、8。"""
import json
import sqlite3

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "alc.db"))
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(tmp_path / "alc.db")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (80, 'DEMO-2026-0080', '別案', 'ap02')")
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (2, 80, '別案費用')")
    for uid, code, name in [(101, "A01", "甲單位"), (102, "B01", "乙單位"), (103, "C01", "丙單位")]:
        conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, name))
        conn.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (?, ?, ?)", (uid, code, name))
    for code, name, pct in [("A01", "甲單位", 60), ("B01", "乙單位", 30), ("C01", "丙單位", 10)]:
        conn.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('台股功能', ?, ?, ?)",
                     (code, name, pct))
    for sid, eid, amt in [(11, 1, 20000), (21, 1, 10000), (22, 1, 20000), (31, 2, 5000)]:
        conn.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                     " VALUES (?, ?, 1, ?, ?, ?)", (sid, eid, sid, amt, f"INV-{sid}"))
    conn.commit()
    conn.close()
    from app import v2_batches as bt
    from app import v2_reimbursement as rm
    bt.rm = rm
    return bt


RATIO = [{"unit_master_id": 101, "basis_value": "60"}, {"unit_master_id": 102, "basis_value": "30"},
         {"unit_master_id": 103, "basis_value": "10"}]
HEAD = [{"unit_master_id": 101, "basis_value": 3}, {"unit_master_id": 102, "basis_value": 2},
        {"unit_master_id": 103, "basis_value": 1}]


def finals(b):
    return {ln["unit_code"]: ln["final_amount"] for ln in b["lines"]}


def test_case1_draft_ratio_and_lock_with_snapshot(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    assert b["status"] == "draft" and b["batch_no"].startswith("ALC-") and b["original_amount"] == 20000
    assert finals(b) == {"A01": 12000, "B01": 6000, "C01": 2000}
    assert b["lines"][0]["unit_name"] == "甲單位"          # 名稱從單位主檔帶
    locked = env.lock(b["id"], "ap04")
    assert locked["status"] == "locked" and locked["locked_by"] == "ap04"
    snap = json.loads(locked["snapshot_json"])
    assert snap["original_amount"] == 20000 and len(snap["lines"]) == 3 and snap["items"][0]["settlement_id"] == 11


def test_case2_two_settlements_headcount(env):
    b = env.create_draft(74, 1, [{"settlement_id": 21, "covered_amount": 10000},
                                 {"settlement_id": 22, "covered_amount": 20000}], "headcount", HEAD, actor="ap04")
    assert b["original_amount"] == 30000 and finals(b) == {"A01": 15000, "B01": 10000, "C01": 5000}
    assert [i["covered_amount"] for i in b["items"]] == [10000, 20000]


def test_category_basis_reads_category_table(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "category",
                         basis_category="台股功能", actor="ap04")
    assert finals(b) == {"A01": 12000, "B01": 6000, "C01": 2000}


def test_case6_locked_batch_cannot_be_edited(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(b["id"], "ap04")
    with pytest.raises(env.BatchError, match="候選版本"):
        env.update_draft(b["id"], [{"settlement_id": 11, "covered_amount": 19000}], "ratio", RATIO, actor="ap04")


def test_case8_same_settlement_cannot_be_allocated_twice(env):
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 1}], "ratio", RATIO, actor="ap04")
    with pytest.raises(env.BatchError, match="已經被其他分攤批次"):
        env.lock(b["id"], "ap04")


def test_half_and_half_is_allowed(env):
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 10000}], "ratio", RATIO, actor="ap04")
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 10000}], "headcount", HEAD, actor="ap04")
    env.lock(a["id"], "ap04")
    env.lock(b["id"], "ap04")


def test_settlement_must_belong_to_same_expense_and_case(env):
    with pytest.raises(env.BatchError, match="不屬於"):
        env.create_draft(74, 1, [{"settlement_id": 31, "covered_amount": 100}], "ratio", RATIO, actor="ap04")
    with pytest.raises(env.BatchError, match="費用不屬於"):
        env.create_draft(74, 2, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap04")


def test_bad_basis_blocked_at_draft(env):
    with pytest.raises(env.BatchError, match="比例合計"):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio",
                         [{"unit_master_id": 101, "basis_value": "60"}], actor="ap04")
    with pytest.raises(env.BatchError, match="單位主檔"):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio",
                         [{"unit_master_id": 999, "basis_value": "100"}], actor="ap04")
    with pytest.raises(env.BatchError, match="超過請款"):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20001}], "ratio", RATIO, actor="ap04")


def test_candidate_replaces_and_impact_list(env):
    rm = env.rm
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    vendor = {"payee_type": "vendor", "payee_key": "12345678", "vendor_tax_id": "12345678"}
    draft = rm.create_draft(74, {}, [{"settlement_id": 11, "amount": 5000, "cost_target_type": "batch",
                                      "allocation_batch_id": a["id"], **vendor}], [vendor], "ap04")
    c = env.create_candidate(a["id"], "ap04", basis_type="headcount", units=HEAD)
    assert c["status"] == "draft" and c["replaces_batch_id"] == a["id"]
    assert finals(c) == {"A01": 10000, "B01": 6667, "C01": 3333}
    imp = env.impact(a["id"])
    assert [f["form_no"] for f in imp["forms"]] == [draft["form_no"]] and imp["blocking"] == []
    env.lock(c["id"], "ap04")                       # 只被草稿引用 → 可以取代
    assert env.get_batch(a["id"])["status"] == "superseded"
    with pytest.raises(rm.ReimbursementError, match="鎖定"):
        rm.submit(draft["id"], "ap04")             # 草稿要重驗：舊批次已被取代


def test_candidate_blocked_when_submitted_form_uses_old_batch(env):
    rm = env.rm
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    vendor = {"payee_type": "vendor", "payee_key": "12345678", "vendor_tax_id": "12345678"}
    f = rm.create_draft(74, {}, [{"settlement_id": 11, "amount": 5000, "cost_target_type": "batch",
                                  "allocation_batch_id": a["id"], **vendor}], [vendor], "ap04")
    rm.submit(f["id"], "ap04")
    c = env.create_candidate(a["id"], "ap04", basis_type="headcount", units=HEAD)
    assert env.impact(a["id"])["blocking"][0]["form_no"] == f["form_no"]
    with pytest.raises(env.BatchError, match="先作廢"):
        env.lock(c["id"], "ap04")
    with pytest.raises(env.BatchError, match="先作廢"):
        env.void(a["id"], "ap04", "不要了")


def test_only_one_candidate_at_a_time(env):
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    env.create_candidate(a["id"], "ap04")
    with pytest.raises(env.BatchError, match="候選版本"):
        env.create_candidate(a["id"], "ap04")


def test_candidate_needs_locked_source(env):
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    with pytest.raises(env.BatchError, match="鎖定"):
        env.create_candidate(a["id"], "ap04")


def test_void_rules(env):
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    with pytest.raises(env.BatchError, match="原因"):
        env.void(a["id"], "ap04", " ")
    env.void(a["id"], "ap04", "建錯")
    assert env.get_batch(a["id"])["status"] == "void"
    with pytest.raises(env.BatchError, match="已作廢"):
        env.lock(a["id"], "ap04")


def test_scope_and_audit(env):
    from app import store
    from app.settings import get_settings
    store.set_owner_scope("ap02", "owner")
    try:
        with pytest.raises(env.BatchError, match="看不到"):
            env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap02")
    finally:
        store.set_owner_scope(None)
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    c = sqlite3.connect(get_settings().database_path)
    acts = [r[0] for r in c.execute("SELECT action FROM audit_logs WHERE table_name = 'allocation_batches'")]
    c.close()
    assert acts == ["create", "lock"]


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

V = {"payee_type": "vendor", "payee_key": "12345678", "vendor_tax_id": "12345678"}


def _db():
    from app.settings import get_settings
    return sqlite3.connect(get_settings().database_path)


def test_lock_counts_direct_dept_reimbursement(env):
    rm = env.rm
    f = rm.create_draft(74, {}, [{"settlement_id": 11, "amount": 20000, "cost_target_type": "dept",
                                  "unit_master_id": 101, **V}], [V], "ap04")
    rm.submit(f["id"], "ap04")
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    with pytest.raises(env.BatchError, match="直接掛部門核銷 20,000"):
        env.lock(b["id"], "ap04")


def test_returned_form_still_blocks_with_clear_message(env):
    rm = env.rm
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    f = rm.create_draft(74, {}, [{"settlement_id": 11, "amount": 5000, "cost_target_type": "batch",
                                  "allocation_batch_id": a["id"], **V}], [V], "ap04")
    rm.submit(f["id"], "ap04")
    rm.return_form(f["id"], "ap04", "補件")
    with pytest.raises(env.BatchError, match="退回後把明細改成不引用"):
        env.void(a["id"], "ap04", "不要")
    with pytest.raises(rm.ReimbursementError, match="分攤批次分攤"):     # 退回單修改會重驗：不能改掛部門繞過批次
        rm.update_draft(f["id"], [{"settlement_id": 11, "amount": 5000, "cost_target_type": "dept",
                                   "unit_master_id": 101, **V}], [V], "ap04")
    rm.void(f["id"], "ap04", "重開")
    assert env.void(a["id"], "ap04", "不要")["status"] == "void"


def test_category_alias_rules(env):
    c = _db()
    c.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (201, '', '財務處')")
    c.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('空代號', '', '未登錄', 100)")
    c.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (301, 'X01', '甲組')")
    c.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (302, 'X01', '乙組')")
    c.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (301, 'X01', '甲組')")
    c.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (302, 'X01', '乙組')")
    c.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('歧義', 'X01', '丙組', 100)")
    c.execute("INSERT INTO unit_aliases (master_id, alias_code, alias_name) VALUES (101, 'A01', '舊甲單位')")
    for name, pct in [("甲單位", 40), ("舊甲單位", 20)]:
        c.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('合併', 'A01', ?, ?)",
                  (name, pct))
    c.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('合併', 'B01', '乙單位', 40)")
    c.execute("INSERT INTO category_shares (category, unit_code, unit_name, share_pct) VALUES ('合併', 'Z99', '不存在', 0)")
    c.commit()
    c.close()
    it = [{"settlement_id": 11, "covered_amount": 20000}]
    with pytest.raises(env.BatchError, match="對不到"):
        env.create_draft(74, 1, it, "category", basis_category="空代號", actor="ap04")
    with pytest.raises(env.BatchError, match="好幾個單位主檔"):
        env.create_draft(74, 1, it, "category", basis_category="歧義", actor="ap04")
    b = env.create_draft(74, 1, it, "category", basis_category="合併", actor="ap04")
    assert finals(b) == {"A01": 12000, "B01": 8000}


def test_disabled_unit_blocked(env):
    c = _db()
    c.execute("UPDATE unit_master SET status = 'disabled' WHERE id = 102")
    c.commit()
    c.close()
    with pytest.raises(env.BatchError, match="停用"):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap04")


def test_replacement_cannot_cross_case_and_void_needs_candidate_handled(env):
    with pytest.raises(TypeError):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap04",
                         replaces_batch_id=1)
    a = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    env.lock(a["id"], "ap04")
    cand = env.create_candidate(a["id"], "ap04")
    with pytest.raises(env.BatchError, match="候選版本"):
        env.void(a["id"], "ap04", "直接作廢")
    env.void(cand["id"], "ap04", "不用了")
    env.void(a["id"], "ap04", "直接作廢")


def test_snapshot_complete_and_lines_match(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO,
                         period_label="2026-11", actor="ap04")
    c = _db()
    c.execute("UPDATE unit_master SET canonical_code = 'A01-NEW', canonical_name = '甲單位(改名後)' WHERE id = 101")
    c.commit()
    c.close()
    locked = env.lock(b["id"], "ap04")
    snap = json.loads(locked["snapshot_json"])
    assert snap["period_label"] == "2026-11" and snap["case_id"] == 74 and snap["expense_id"] == 1
    assert snap["items"][0] == {"settlement_id": 11, "schedule_id": 11, "invoice_no": "INV-11",
                                "claim_amount": 20000, "covered_amount": 20000}
    assert (locked["lines"][0]["unit_code"], snap["lines"][0]["unit_code"]) == ("A01-NEW", "A01-NEW")


def test_tampered_lines_rejected_at_lock(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 20000}], "ratio", RATIO, actor="ap04")
    c = _db()
    c.execute("UPDATE allocation_lines SET computed_amount = 999999, rounding_adjust = -993999 WHERE batch_id = ? AND seq = 2",
              (b["id"],))
    c.commit()
    c.close()
    with pytest.raises(env.BatchError, match="不一致"):
        env.lock(b["id"], "ap04")


def test_no_leak_of_other_case_invoice(env):
    with pytest.raises(env.BatchError) as e:
        env.create_draft(74, 1, [{"settlement_id": 31, "covered_amount": 100}], "ratio", RATIO, actor="ap04")
    assert "INV-31" not in str(e.value)


def test_candidate_category_handling(env):
    it = [{"settlement_id": 11, "covered_amount": 20000}]
    bc = env.create_draft(74, 1, it, "category", basis_category="台股功能", actor="ap04")
    env.lock(bc["id"], "ap04")
    c = _db()
    c.execute("UPDATE category_shares SET share_pct = 50 WHERE unit_code = 'A01'")
    c.execute("UPDATE category_shares SET share_pct = 40 WHERE unit_code = 'B01'")
    c.commit()
    c.close()
    with pytest.raises(env.BatchError, match="按比例"):
        env.create_candidate(bc["id"], "ap04", units=RATIO)
    cand = env.create_candidate(bc["id"], "ap04", basis_type="category")
    assert cand["basis_type"] == "category" and cand["basis_category"] == "台股功能"
    assert finals(cand) == {"A01": 10000, "B01": 8000, "C01": 2000}


def test_update_keeps_designated_unit_and_header_fields(env):
    it = [{"settlement_id": 11, "covered_amount": 20000}]
    b = env.create_draft(74, 1, it, "headcount", [{"unit_master_id": 101, "basis_value": 1},
                                                 {"unit_master_id": 102, "basis_value": 1},
                                                 {"unit_master_id": 103, "basis_value": 1}],
                         rounding_rule="designated_unit", designated_unit_id=103, actor="ap04")
    u = env.update_draft(b["id"], it, "headcount", [{"unit_master_id": 101, "basis_value": 1},
                                                    {"unit_master_id": 102, "basis_value": 1},
                                                    {"unit_master_id": 103, "basis_value": 1}],
                         period_label="2026-12", note="改期間", actor="ap04")
    assert u["designated_unit_id"] == 103 and u["period_label"] == "2026-12" and u["note"] == "改期間"


@pytest.mark.parametrize("kw", [
    {"basis_category": "不該存的類別"},
    {"basis_date": "不是日期!!!"},
    {"designated_unit_id": 101},
])
def test_meaningless_options_blocked(env, kw):
    with pytest.raises(env.BatchError):
        env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap04", **kw)


def test_audit_update_records_line_changes(env):
    it = [{"settlement_id": 11, "covered_amount": 10000}]
    b = env.create_draft(74, 1, it, "ratio", RATIO, actor="ap04")
    env.update_draft(b["id"], it, "ratio", [{"unit_master_id": 101, "basis_value": "50"},
                                            {"unit_master_id": 102, "basis_value": "30"},
                                            {"unit_master_id": 103, "basis_value": "20"}], actor="ap04")
    c = _db()
    row = c.execute("SELECT before_json, after_json FROM audit_logs WHERE table_name = 'allocation_batches'"
                    " AND action = 'update'").fetchone()
    c.close()
    assert row[0] != row[1]


def test_batch_remaining_zero_when_not_locked(env):
    b = env.create_draft(74, 1, [{"settlement_id": 11, "covered_amount": 100}], "ratio", RATIO, actor="ap04")
    r = env.rm.batch_remaining(b["id"])
    assert r["status"] == "draft" and r["remaining"] == 0
