"""V2 S4：核銷申請單計算與額度檢核。對應契約 4.1 規則 1、3、4、6、8 與驗收案例 3、4、7、12、13、15。

- 草稿不佔額度；送出、退回、交會計佔額度；作廢退回額度。
- 送出時在寫入交易內（BEGIN IMMEDIATE）重驗，兩人同時送出只會一張成功。
- 扣款記在受款人層級，表頭 F11–F13 是加總；實付款 F14 = F10 − F11 − F12 − F13，負數擋下。
"""
import sqlite3
import threading

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "rmb.db"))
    from app import store
    store.initialize_database()
    conn = sqlite3.connect(tmp_path / "rmb.db")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
    conn.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (80, 'DEMO-2026-0080', '別人的案子', 'ap02')")
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (1, 74, '機房維護費')")
    for uid, code in [(101, "A"), (102, "B"), (103, "C")]:
        conn.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (?, ?, ?)", (uid, code, code))
    conn.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (2, 80, '別案費用')")
    # 請款：0074 第 2 期 20,000；0100 第 2、3 期合併 30,000 用的兩筆；別案一筆
    for sid, eid, sch, amt, inv in [(11, 1, 2, 20000, "INV-1105"), (21, 1, 3, 10000, "INV-1201"),
                                    (22, 1, 4, 20000, "INV-1202"), (23, 1, 5, 10000, "INV-1203"),
                                    (31, 2, 9, 5000, "INV-X")]:
        conn.execute(
            "INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no,"
            " invoice_date, billing_start, billing_end, vendor_name, vendor_tax_id)"
            " VALUES (?, ?, 1, ?, ?, ?, '2026-11-05', '2026-10-01', '2026-10-31', '甲廠商', '12345678')",
            (sid, eid, sch, amt, inv))
    # 已鎖定的分攤批次：0100 合併 30,000 按人數 3/2/1 → 15,000/10,000/5,000
    conn.execute("INSERT INTO allocation_batches (id, batch_no, case_id, expense_id, basis_type, original_amount,"
                 " status) VALUES (5, 'ALC-2026-0074-01', 74, 1, 'headcount', 30000, 'locked')")
    conn.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (5, 21, 10000)")
    conn.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (5, 22, 20000)")
    for seq, (uid, code, amt) in enumerate([(101, "A", 15000), (102, "B", 10000), (103, "C", 5000)], 1):
        conn.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id, unit_code, final_amount)"
                     " VALUES (5, ?, ?, ?, ?)", (seq, uid, code, amt))
    conn.execute("INSERT INTO allocation_batches (id, batch_no, case_id, expense_id, original_amount, status)"
                 " VALUES (6, 'ALC-2026-0074-02', 74, 1, 100, 'draft')")
    # 請款 23（10,000）由批次 7、8 各覆蓋一半
    for bid, no in [(7, "ALC-2026-0074-03"), (8, "ALC-2026-0074-04")]:
        conn.execute("INSERT INTO allocation_batches (id, batch_no, case_id, expense_id, original_amount, status)"
                     " VALUES (?, ?, 74, 1, 5000, 'locked')", (bid, no))
        conn.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (?, 23, 5000)", (bid,))
        conn.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id, unit_code, final_amount)"
                     " VALUES (?, 1, 101, 'A', 5000)", (bid,))
    conn.commit()
    conn.close()
    from app import v2_reimbursement as rm
    return rm


def ready(fid):
    """交會計前把交件包整理好（S6 起交會計要先核對必附文件）。"""
    from app import v2_delivery as dl
    for it in dl.build_package(fid, "ap04")["items"]:
        dl.set_received(it["id"], True, "ap04")
        dl.set_verified(it["id"], True, "ap04", is_reviewer=True)


VENDOR = {"payee_type": "vendor", "payee_key": "12345678", "payee": "甲廠商", "vendor_tax_id": "12345678"}


def dept_line(sid, amount, **kw):
    return {"settlement_id": sid, "item_name": "維護費", "amount": amount, "cost_target_type": "dept",
            "unit_master_id": 101, "dept_name": "資訊架構部", **VENDOR, **kw}


def batch_line(sid, amount, batch=5, **kw):
    return {"settlement_id": sid, "item_name": "維護費", "amount": amount, "cost_target_type": "batch",
            "allocation_batch_id": batch, **VENDOR, **kw}


# ── 純計算 ───────────────────────────────────────────

def test_case3_totals_and_net_payable(env):
    t = env.compute_totals([{"amount": 20000, "payee_key": "12345678"}],
                           [{"payee_key": "12345678", "tax_withheld": 1000, "nhi_withheld": 200, "advance_offset": 300}])
    assert (t["total"], t["tax"], t["nhi"], t["advance"], t["net"]) == (20000, 1000, 200, 300, 18500)
    assert t["payees"]["12345678"]["net_payable"] == 18500


def test_two_payees_deductions_per_payee(env):
    t = env.compute_totals([{"amount": 20000, "payee_key": "V1"}, {"amount": 5000, "payee_key": "E9"}],
                           [{"payee_key": "V1", "tax_withheld": 2000}, {"payee_key": "E9", "advance_offset": 5000}])
    assert t["payees"]["V1"]["net_payable"] == 18000 and t["payees"]["E9"]["net_payable"] == 0
    assert t["net"] == 18000 and t["tax"] == 2000 and t["advance"] == 5000


def test_case7_deduction_larger_than_payee_amount_blocked(env):
    with pytest.raises(env.ReimbursementError, match="實付款"):
        env.compute_totals([{"amount": 1000, "payee_key": "V1"}], [{"payee_key": "V1", "tax_withheld": 1001}])


def test_deduction_for_unknown_payee_blocked(env):
    with pytest.raises(env.ReimbursementError, match="受款人"):
        env.compute_totals([{"amount": 1000, "payee_key": "V1"}], [{"payee_key": "V2", "tax_withheld": 1}])


@pytest.mark.parametrize("field", ["tax_withheld", "nhi_withheld", "advance_offset"])
def test_negative_deduction_blocked(env, field):
    with pytest.raises(env.ReimbursementError):
        env.compute_totals([{"amount": 1000, "payee_key": "V1"}], [{"payee_key": "V1", field: -1}])


# ── 草稿與送出 ───────────────────────────────────────

def test_draft_then_submit_snapshots_invoice(env):
    f = env.create_draft(74, {"settle_month": "2026-11", "applicant": "助理甲"}, [dept_line(11, 20000)],
                         [{**VENDOR, "tax_withheld": 1000, "nhi_withheld": 200, "advance_offset": 300}], "ap04")
    assert f["form_no"].startswith("RMB-2026-0074-") and f["status"] == "draft"
    assert f["net_payable"] == 18500
    assert env.settlement_remaining(11)["remaining"] == 20000          # 草稿不佔額度
    s = env.submit(f["id"], "ap04")
    assert s["status"] == "submitted" and s["submitted_by"] == "ap04" and s["submitted_at"].endswith("+08:00")
    line = env.get_form(f["id"])["lines"][0]
    assert line["snap_invoice_no"] == "INV-1105" and line["snap_billing_period"] == "2026-10-01~2026-10-31"
    assert env.settlement_remaining(11)["remaining"] == 0


def test_case4_over_reference_blocked_with_remaining(env):
    a = env.create_draft(74, {}, [dept_line(11, 15000)], [VENDOR], "ap04")
    env.submit(a["id"], "ap04")
    b = env.create_draft(74, {}, [dept_line(11, 6000)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="剩 5,000"):
        env.submit(b["id"], "ap04")


def test_empty_form_cannot_submit(env):
    f = env.create_draft(74, {}, [], [], "ap04")
    with pytest.raises(env.ReimbursementError, match="沒有明細"):
        env.submit(f["id"], "ap04")


def test_cross_case_settlement_blocked(env):
    with pytest.raises(env.ReimbursementError, match="不屬於"):
        env.create_draft(74, {}, [dept_line(31, 100)], [VENDOR], "ap04")


def test_batch_must_be_locked_and_cover_settlement(env):
    with pytest.raises(env.ReimbursementError, match="鎖定"):
        env.create_draft(74, {}, [batch_line(11, 50, batch=6)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="沒有涵蓋"):
        env.create_draft(74, {}, [batch_line(11, 50)], [VENDOR], "ap04")


# ── 部分引用（案例 12） ──────────────────────────────

def test_case12_partial_reference_keeps_remaining_and_dept_amounts(env):
    f = env.create_draft(74, {}, [batch_line(21, 10000), batch_line(22, 12000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    r = env.batch_remaining(5)
    assert r["referenced"] == 22000 and r["remaining"] == 8000
    per_dept = env.form_dept_amounts(f["id"])
    assert sum(per_dept.values()) == 22000 and all(v <= cap for v, cap in zip(
        [per_dept[101], per_dept[102], per_dept[103]], [15000, 10000, 5000]))
    g = env.create_draft(74, {}, [batch_line(22, 8000)], [VENDOR], "ap04")
    env.submit(g["id"], "ap04")
    both = env.form_dept_amounts(f["id"]), env.form_dept_amounts(g["id"])
    assert {k: both[0][k] + both[1][k] for k in (101, 102, 103)} == {101: 15000, 102: 10000, 103: 5000}
    assert env.batch_remaining(5)["remaining"] == 0


def test_batch_over_reference_blocked(env):
    f = env.create_draft(74, {}, [batch_line(21, 10000), batch_line(22, 20000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    g = env.create_draft(74, {}, [batch_line(22, 1)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError):
        env.submit(g["id"], "ap04")


# ── 退回、作廢、重送（案例 13） ──────────────────────

def test_returned_still_holds_amount_and_can_resubmit(env):
    f = env.create_draft(74, {}, [dept_line(11, 20000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    env.return_form(f["id"], "ap02", "發票日期不符")
    assert env.get_form(f["id"])["status"] == "returned"
    assert env.settlement_remaining(11)["remaining"] == 0
    assert env.submit(f["id"], "ap04")["status"] == "submitted"     # 自己不算重複佔用


def test_return_requires_reason(env):
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    with pytest.raises(env.ReimbursementError, match="原因"):
        env.return_form(f["id"], "ap02", "")


def test_case13_void_frees_amount_for_replacement(env):
    f = env.create_draft(74, {}, [dept_line(11, 20000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    g = env.create_replacement(f["id"], {}, [dept_line(11, 19000)], [VENDOR], "ap04", "金額打錯")
    assert env.get_form(f["id"])["status"] == "void" and g["replaces_form_id"] == f["id"]
    assert env.settlement_remaining(11)["remaining"] == 20000
    env.submit(g["id"], "ap04")
    assert env.settlement_remaining(11)["remaining"] == 1000


def test_void_requires_reason_and_accounting_needs_manager(env):
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="原因"):
        env.void(f["id"], "ap04", "")
    env.submit(f["id"], "ap04")
    ready(f["id"]); env.mark_sent(f["id"], "ap04")     # S6 會加交件包檢查；這裡先測狀態
    with pytest.raises(env.ReimbursementError, match="部長"):
        env.void(f["id"], "ap04", "寄錯")
    env.void(f["id"], "ap02", "寄錯", is_manager=True)
    assert env.get_form(f["id"])["status"] == "void"


def test_cannot_submit_void_or_sent(env):
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    env.void(f["id"], "ap04", "不要了")
    with pytest.raises(env.ReimbursementError, match="狀態"):
        env.submit(f["id"], "ap04")


# ── 同時送出（案例 15） ──────────────────────────────

def test_case15_concurrent_submit_only_one_wins(env):
    a = env.create_draft(74, {}, [dept_line(11, 15000)], [VENDOR], "ap04")
    b = env.create_draft(74, {}, [dept_line(11, 15000)], [VENDOR], "ap02")
    results = []
    barrier = threading.Barrier(2)

    def go(fid, who):
        barrier.wait()
        try:
            env.submit(fid, who)
            results.append("ok")
        except env.ReimbursementError:
            results.append("blocked")

    ts = [threading.Thread(target=go, args=(a["id"], "ap04")), threading.Thread(target=go, args=(b["id"], "ap02"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(results) == ["blocked", "ok"]
    assert env.settlement_remaining(11)["referenced"] == 15000


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

def _db():
    import sqlite3 as sq
    from app.settings import get_settings
    return sq.connect(get_settings().database_path)


def test_returned_edit_cannot_exceed_quota_or_empty(env):
    f = env.create_draft(74, {}, [dept_line(11, 10000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    env.return_form(f["id"], "ap02", "補件")
    with pytest.raises(env.ReimbursementError, match="只剩"):
        env.update_draft(f["id"], [dept_line(11, 50000)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="沒有明細"):
        env.update_draft(f["id"], [], [], "ap04")
    assert env.settlement_remaining(11)["remaining"] == 10000      # 失敗的修改沒有寫進去


def test_returned_edit_recomputes_allocations_and_snapshots(env):
    f = env.create_draft(74, {}, [batch_line(21, 10000)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    env.return_form(f["id"], "ap02", "補件")
    env.update_draft(f["id"], [batch_line(21, 10000, item_name="修正說明")], [VENDOR], "ap04")
    assert sum(env.form_dept_amounts(f["id"]).values()) == 10000
    assert env.get_form(f["id"])["lines"][0]["snap_invoice_no"] == "INV-1201"
    g = env.create_draft(74, {}, [batch_line(22, 20000)], [VENDOR], "ap04")
    env.submit(g["id"], "ap04")
    a, b = env.form_dept_amounts(f["id"]), env.form_dept_amounts(g["id"])
    assert {k: a[k] + b[k] for k in (101, 102, 103)} == {101: 15000, 102: 10000, 103: 5000}


def test_batch_cannot_use_other_batch_coverage(env):
    f = env.create_draft(74, {}, [batch_line(23, 10000, batch=7)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="只覆蓋 5,000"):
        env.submit(f["id"], "ap04")
    env.update_draft(f["id"], [batch_line(23, 5000, batch=7)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    g = env.create_draft(74, {}, [batch_line(23, 5000, batch=8)], [VENDOR], "ap04")
    env.submit(g["id"], "ap04")
    assert env.settlement_remaining(23)["remaining"] == 0


def test_dept_line_cannot_bypass_locked_batch(env):
    f = env.create_draft(74, {}, [dept_line(21, 10000)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="分攤批次分攤"):
        env.submit(f["id"], "ap04")


def test_same_form_two_lines_same_settlement_counted_together(env):
    f = env.create_draft(74, {}, [dept_line(11, 15000), dept_line(11, 6000)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="只剩 20,000"):
        env.submit(f["id"], "ap04")


def test_case14_scope_blocks_other_owner(env):
    from app import store
    store.set_owner_scope("ap04", "owner")
    try:
        with pytest.raises(env.ReimbursementError, match="看不到"):
            env.create_draft(80, {}, [dept_line(31, 100)], [VENDOR], "ap04")
        f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
        store.set_owner_scope("ap02", "owner")
        with pytest.raises(env.ReimbursementError, match="看不到"):
            env.get_form(f["id"])
        with pytest.raises(env.ReimbursementError, match="看不到"):
            env.submit(f["id"], "ap02")
    finally:
        store.set_owner_scope(None)


def test_employee_payee_identity_kept_and_deduction_merged(env):
    emp = {"payee_type": "employee", "payee_key": "E001", "payee": "王小明", "employee_no": "E001",
           "vendor_tax_id": ""}
    f = env.create_draft(74, {}, [dept_line(11, 5000, **emp)], [{"payee_key": "E001", "advance_offset": 500}], "ap04")
    p = env.get_form(f["id"])["payees"][0]
    assert (p["payee_type"], p["payee"], p["employee_no"], p["net_payable"]) == ("employee", "王小明", "E001", 4500)


def test_duplicate_payee_deductions_blocked(env):
    with pytest.raises(env.ReimbursementError, match="兩次"):
        env.compute_totals([{"amount": 20000, "payee_key": "12345678"}],
                           [{"payee_key": "12345678", "tax_withheld": 2000},
                            {"payee_key": "12345678", "nhi_withheld": 500}])


def test_conflicting_payee_type_same_key_blocked(env):
    with pytest.raises(env.ReimbursementError, match="類型"):
        env.create_draft(74, {}, [dept_line(11, 100),
                                  dept_line(11, 100, payee_type="employee", vendor_tax_id="",
                                            employee_no="12345678")],
                         [VENDOR], "ap04")


BASE = {"settlement_id": 11, "amount": 100, "cost_target_type": "dept", "unit_master_id": 101, **VENDOR}


@pytest.mark.parametrize("line", [
    {k: v for k, v in BASE.items() if k != "unit_master_id"},                 # 缺部門
    {**BASE, "unit_master_id": 99999},                                         # 部門不存在
    {**BASE, "vendor_tax_id": "ABC", "payee_key": "ABC"},                      # 統編不是 8 碼
    {**BASE, "employee_no": "E1"},                                             # 廠商又填員編
    {**BASE, "cost_target_type": "foo"},
    {**BASE, "settlement_id": True},
    {**BASE, "settlement_id": "abc"},
    {**BASE, "amount": float("nan")},
    {**BASE, "amount": 10 ** 20},
])
def test_bad_lines_become_friendly_errors(env, line):
    with pytest.raises(env.ReimbursementError):
        env.create_draft(74, {}, [line], [VENDOR], "ap04")


def test_bad_header_blocked(env):
    with pytest.raises(env.ReimbursementError, match="YYYY-MM-DD"):
        env.create_draft(74, {"apply_date": "%%%%"}, [dept_line(11, 100)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="選項"):
        env.create_draft(74, {"payment_method": "crypto"}, [dept_line(11, 100)], [VENDOR], "ap04")


def test_form_no_uses_case_tail_and_max_sequence(env):
    c = _db()
    c.execute("INSERT INTO reimbursement_forms (form_no, case_id) VALUES ('RMB-2026-0074-02', 74)")
    c.commit()
    c.close()
    f = env.create_draft(74, {"apply_date": "2026-11-26"}, [dept_line(11, 100)], [VENDOR], "ap04")
    assert f["form_no"] == "RMB-2026-0074-03"


def test_replacement_rules(env):
    d = env.create_draft(74, {"note": "舊備註"}, [dept_line(11, 100)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="草稿"):
        env.create_replacement(d["id"], {}, [dept_line(11, 100)], [VENDOR], "ap04", "改")
    env.submit(d["id"], "ap04")
    for bad in ("", "   ", None):
        with pytest.raises(env.ReimbursementError, match="原因"):
            env.create_replacement(d["id"], {}, [dept_line(11, 100)], [VENDOR], "ap04", bad)
    g = env.create_replacement(d["id"], {"note": ""}, [dept_line(11, 100)], [VENDOR], "ap04", "改金額")
    assert g["note"] == "" and env.get_form(d["id"])["void_reason"] == "更正：改金額"


def test_state_transitions_guarded(env):
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    with pytest.raises(env.ReimbursementError, match="只有已送出"):
        env.return_form(f["id"], "ap02", "x")
    with pytest.raises(env.ReimbursementError, match="只有已送出"):
        env.mark_sent(f["id"], "ap04")


def test_audit_log_written_for_every_change(env):
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    env.submit(f["id"], "ap04")
    env.return_form(f["id"], "ap02", "補件")
    env.submit(f["id"], "ap04")
    ready(f["id"]); env.mark_sent(f["id"], "ap04")
    env.void(f["id"], "ap02", "錯", is_manager=True)
    c = _db()
    acts = [r[0] for r in c.execute(
        "SELECT action FROM audit_logs WHERE table_name = 'reimbursement_forms' ORDER BY id")]
    c.close()
    assert acts == ["create", "submit", "return", "submit", "send_to_accounting", "void"]


def test_error_messages_are_chinese(env):
    with pytest.raises(env.ReimbursementError, match="代扣稅款"):
        env.compute_totals([{"amount": 100, "payee_key": "V"}], [{"payee_key": "V", "tax_withheld": -5}])
    f = env.create_draft(74, {}, [dept_line(11, 100)], [VENDOR], "ap04")
    env.void(f["id"], "ap04", "不要")
    with pytest.raises(env.ReimbursementError, match="已作廢"):
        env.submit(f["id"], "ap04")
