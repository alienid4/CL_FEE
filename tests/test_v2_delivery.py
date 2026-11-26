"""V2 S6：交件包。契約 F 表與 4.1 規則 9。

- 依申請單內容自動列必附文件：申請單、每張發票；有引用分攤批次 → 分攤表；費用有合約 → 合約。
- 「收到」「核對過」分開打勾、留誰與何時；沒收到不能勾核對過；取消收到會一併取消核對。
- 必附項都收到且核對過，才能交會計；交會計後交件包不能再改。
"""
import sqlite3

import pytest

V = {"payee_type": "vendor", "payee_key": "12345678", "vendor_tax_id": "12345678"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "dlv.db"))
    from app import store
    store.initialize_database()
    c = sqlite3.connect(tmp_path / "dlv.db")
    c.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (74, 'DEMO-2026-0074', '機房維護', 'ap04')")
    c.execute("INSERT INTO cases (id, case_code, title, owner) VALUES (80, 'DEMO-2026-0080', '別案', 'ap02')")
    c.execute("INSERT INTO contracts (id, case_id, contract_code, contract_name) VALUES (7, 74, 'CT-DEMO-074', '維護合約')")
    c.execute("INSERT INTO expense_masters (id, case_id, contract_id, expense_name) VALUES (1, 74, 7, '機房維護費')")
    c.execute("INSERT INTO expense_masters (id, case_id, expense_name) VALUES (2, 74, '無合約電信費')")
    c.execute("INSERT INTO unit_master (id, canonical_code, canonical_name) VALUES (101, 'A01', '甲單位')")
    for sid, eid, amt in [(11, 1, 20000), (12, 1, 5000), (13, 2, 3000)]:
        c.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                  " VALUES (?, ?, 1, ?, ?, ?)", (sid, eid, sid, amt, f"INV-{sid}"))
    c.execute("INSERT INTO allocation_batches (id, batch_no, case_id, expense_id, original_amount, status)"
              " VALUES (5, 'ALC-2026-0074-01', 74, 1, 20000, 'locked')")
    c.execute("INSERT INTO allocation_batch_items (batch_id, settlement_id, covered_amount) VALUES (5, 11, 20000)")
    c.execute("INSERT INTO allocation_lines (batch_id, seq, unit_master_id, unit_code, final_amount) VALUES (5, 1, 101, 'A01', 20000)")
    c.commit()
    c.close()
    from app import v2_delivery as dl
    from app import v2_reimbursement as rm
    return dl, rm


def _submitted(rm, lines):
    f = rm.create_draft(74, {}, lines, [V], "ap04")
    return rm.submit(f["id"], "ap04")["id"]


BATCH_LINE = {"settlement_id": 11, "amount": 20000, "cost_target_type": "batch", "allocation_batch_id": 5, **V}
DEPT_LINE = {"settlement_id": 12, "amount": 5000, "cost_target_type": "dept", "unit_master_id": 101, **V}
NO_CONTRACT_LINE = {"settlement_id": 13, "amount": 3000, "cost_target_type": "dept", "unit_master_id": 101, **V}


def complete(dl, fid, actor):
    pkg = dl.build_package(fid, actor)
    for it in pkg["items"]:
        if it["obsolete"]:
            continue
        dl.set_received(it["id"], True, actor)
        dl.set_verified(it["id"], True, actor, is_reviewer=True)
    return dl.package(fid)


def kinds(pkg):
    return sorted((i["doc_type"], i["note"], i["required"]) for i in pkg["items"])


def test_auto_list_from_form_content(env):
    dl, rm = env
    fid = _submitted(rm, [BATCH_LINE, DEPT_LINE])
    pkg = dl.build_package(fid, "ap04")
    assert kinds(pkg) == [("allocation", "ALC-2026-0074-01", 1), ("contract", "CT-DEMO-074", 1),
                          ("form", "", 1), ("invoice", "INV-11", 1), ("invoice", "INV-12", 1)]
    assert pkg["ready"] is False and len(pkg["missing"]) == 5


def test_no_contract_no_batch_minimal_list(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    assert kinds(dl.build_package(fid, "ap04")) == [("form", "", 1), ("invoice", "INV-13", 1)]


def test_build_is_idempotent_and_keeps_ticks(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    pkg = dl.build_package(fid, "ap04")
    first = pkg["items"][0]["id"]
    dl.set_received(first, True, "ap04")
    again = dl.build_package(fid, "ap04")
    assert len(again["items"]) == 2 and next(i for i in again["items"] if i["id"] == first)["received"] == 1


def test_verify_requires_received_and_unreceive_clears_verify(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    item = dl.build_package(fid, "ap04")["items"][0]["id"]
    with pytest.raises(dl.DeliveryError, match="還沒收到"):
        dl.set_verified(item, True, "ap04", is_reviewer=True)
    r = dl.set_received(item, True, "ap03")
    assert r["received_by"] == "ap03" and r["received_at"].endswith("+08:00")
    v = dl.set_verified(item, True, "ap04", is_reviewer=True)
    assert v["verified_by"] == "ap04"
    with pytest.raises(dl.DeliveryError, match="先請主管或助理取消核對"):
        dl.set_received(item, False, "ap03")                   # 已核對：承辦不能用「取消收到」抹掉核對
    dl.set_verified(item, False, "ap04", is_reviewer=True)
    u = dl.set_received(item, False, "ap04")
    assert (u["received"], u["verified"], u["verified_by"]) == (0, 0, None)


def test_send_requires_ready_package(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    with pytest.raises(rm.ReimbursementError, match="交件包"):
        rm.mark_sent(fid, "ap04")
    pkg = dl.build_package(fid, "ap04")
    with pytest.raises(rm.ReimbursementError, match="還沒核對"):
        rm.mark_sent(fid, "ap04")
    for it in pkg["items"]:
        dl.set_received(it["id"], True, "ap04")
        dl.set_verified(it["id"], True, "ap04", is_reviewer=True)
    assert dl.package(fid)["ready"] is True
    assert rm.mark_sent(fid, "ap04")["status"] == "sent_to_accounting"


def test_package_frozen_after_sent(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    pkg = complete(dl, fid, "ap04")
    rm.mark_sent(fid, "ap04")
    with pytest.raises(dl.DeliveryError, match="已交會計"):
        dl.set_received(pkg["items"][0]["id"], False, "ap04")
    with pytest.raises(dl.DeliveryError, match="已交會計"):
        dl.add_item(fid, "other", "補充說明", "ap04")


def test_optional_items_do_not_block(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    complete(dl, fid, "ap04")
    extra = dl.add_item(fid, "signoff", "核准簽擬單", "ap04")
    assert extra["required"] == 0 and dl.package(fid)["ready"] is True


def test_add_item_rules(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    with pytest.raises(dl.DeliveryError, match="選項"):
        dl.add_item(fid, "bogus", "", "ap04")
    with pytest.raises(dl.DeliveryError, match="文件"):
        dl.add_item(fid, "other", "x", "ap04", document_id=9999)
    with pytest.raises(dl.DeliveryError, match="說明"):
        dl.add_item(fid, "other", "  ", "ap04")


def test_draft_or_void_form_has_no_package(env):
    dl, rm = env
    f = rm.create_draft(74, {}, [NO_CONTRACT_LINE], [V], "ap04")
    with pytest.raises(dl.DeliveryError, match="送出"):
        dl.build_package(f["id"], "ap04")
    rm.void(f["id"], "ap04", "不要")
    with pytest.raises(dl.DeliveryError, match="已作廢"):
        dl.build_package(f["id"], "ap04")
    assert dl.package(f["id"])["ready"] is False


def test_scope(env):
    dl, rm = env
    from app import store
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    store.set_owner_scope("ap02", "owner")
    try:
        with pytest.raises(dl.DeliveryError, match="看不到"):
            dl.build_package(fid, "ap02")
    finally:
        store.set_owner_scope(None)


def test_audit(env):
    dl, rm = env
    from app.settings import get_settings
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    item = dl.build_package(fid, "ap04")["items"][0]["id"]
    dl.set_received(item, True, "ap04")
    dl.set_verified(item, True, "ap04", is_reviewer=True)
    c = sqlite3.connect(get_settings().database_path)
    acts = [r[0] for r in c.execute("SELECT action FROM audit_logs WHERE table_name = 'delivery_items' ORDER BY id")]
    c.close()
    assert acts[-2:] == ["received", "verified"] and acts.count("create") == 2


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

def _db():
    from app.settings import get_settings
    return sqlite3.connect(get_settings().database_path)


def test_returned_edit_resyncs_package_and_blocks_send(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    complete(dl, fid, "ap04")
    rm.return_form(fid, "ap04", "補件")
    rm.update_draft(fid, [BATCH_LINE, DEPT_LINE], [V], "ap04")
    rm.submit(fid, "ap04")
    pkg = dl.package(fid)
    active = sorted(i["source_key"] for i in pkg["items"] if not i["obsolete"])
    assert active == ["batch:5", "contract:7", "form", "settlement:11", "settlement:12"]
    assert next(i for i in pkg["items"] if i["source_key"] == "settlement:13")["obsolete"] == 1
    form_item = next(i for i in pkg["items"] if i["source_key"] == "form")
    assert form_item["verified"] == 0                 # 申請單改過 → 要重新核對
    with pytest.raises(rm.ReimbursementError, match="還沒核對"):
        rm.mark_sent(fid, "ap04")


def test_deleted_required_rows_are_recreated_at_send(env):
    dl, rm = env
    fid = _submitted(rm, [BATCH_LINE])
    complete(dl, fid, "ap04")
    c = _db()
    c.execute("DELETE FROM delivery_items WHERE form_id = ? AND source_key <> 'form'", (fid,))
    c.commit()
    c.close()
    with pytest.raises(rm.ReimbursementError, match="還沒核對"):
        rm.mark_sent(fid, "ap04")


def test_removed_sources_do_not_block(env):
    dl, rm = env
    fid = _submitted(rm, [BATCH_LINE, DEPT_LINE])
    rm.return_form(fid, "ap04", "改")
    rm.update_draft(fid, [NO_CONTRACT_LINE], [V], "ap04")
    rm.submit(fid, "ap04")
    complete(dl, fid, "ap04")
    assert rm.mark_sent(fid, "ap04")["status"] == "sent_to_accounting"


def test_idempotent_ticks_do_not_overwrite_or_audit(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    item = dl.package(fid)["items"][0]["id"]
    r1 = dl.set_received(item, True, "ap04")
    dl.set_verified(item, True, "ap04", is_reviewer=True)
    r2 = dl.set_received(item, True, "ap03")
    assert r2["received_by"] == r1["received_by"] == "ap04" and r2["received_at"] == r1["received_at"]
    v2 = dl.set_verified(item, True, "ap02", is_reviewer=True)
    assert v2["verified_by"] == "ap04"
    c = _db()
    n = c.execute("SELECT COUNT(*) FROM audit_logs WHERE table_name = 'delivery_items' AND row_id = ?", (item,)).fetchone()[0]
    c.close()
    assert n == 3                                     # create、received、verified，重複勾不寫


def test_verify_needs_reviewer_at_service_level(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    item = dl.package(fid)["items"][0]["id"]
    dl.set_received(item, True, "ap03")
    with pytest.raises(dl.DeliveryError, match="主管或助理"):
        dl.set_verified(item, True, "ap03")


def test_documents_must_belong_to_case_and_be_active(env):
    dl, rm = env
    c = _db()
    c.execute("INSERT INTO contracts (id, case_id, contract_code, contract_name) VALUES (8, 80, 'CT-80', '別案合約')")
    c.execute("INSERT INTO documents (id, file_name, contract_id) VALUES (100, '別案合約.pdf', 8)")
    c.execute("INSERT INTO documents (id, file_name, case_id, status) VALUES (101, '停用.pdf', 74, 'disabled')")
    c.execute("INSERT INTO documents (id, file_name, contract_id) VALUES (102, '本案合約.pdf', 7)")
    c.commit()
    c.close()
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    for bad in (100, 101):
        with pytest.raises(dl.DeliveryError, match="不屬於這個案件"):
            dl.add_item(fid, "other", "附件", "ap04", document_id=bad)
    ok = dl.add_item(fid, "contract", "合約影本", "ap04", document_id=102)
    assert ok["document_id"] == 102
    item = dl.package(fid)["items"][0]["id"]
    assert dl.attach_document(item, 102, "ap04")["document_id"] == 102


def test_invoice_uses_snapshot_and_same_invoice_no_two_settlements(env):
    dl, rm = env
    c = _db()
    for sid in (14, 15):
        c.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
                  " VALUES (?, 2, 1, ?, 1000, 'INV-DUP')", (sid, sid))
    c.execute("INSERT INTO expense_settlements (id, expense_id, section_id, schedule_id, claim_amount, invoice_no)"
              " VALUES (16, 2, 1, 16, 1000, '   ')")
    c.commit()
    c.close()
    lines = [{**NO_CONTRACT_LINE, "settlement_id": sid, "amount": 1000} for sid in (14, 15, 16)]
    fid = _submitted(rm, lines)
    keys = sorted((i["source_key"], i["note"]) for i in dl.package(fid)["items"])
    assert keys == [("form", ""), ("settlement:14", "INV-DUP"), ("settlement:15", "INV-DUP"), ("settlement:16", "請款 16")]
    c = _db()
    c.execute("UPDATE expense_settlements SET invoice_no = 'INV-14-CHANGED' WHERE id = 14")
    c.commit()
    c.close()
    assert len(dl.build_package(fid, "ap04")["items"]) == 4         # V1 改發票號，不會多長一筆


def test_ready_flag_matches_send_rule(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    dl.add_item(fid, "other", "補充", "ap04")
    assert dl.package(fid)["ready"] is False
    complete(dl, fid, "ap04")
    assert dl.package(fid)["ready"] is True
    rm.void(fid, "ap04", "不要")
    assert dl.package(fid)["ready"] is False


def test_optional_item_can_be_removed_required_cannot(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    extra = dl.add_item(fid, "other", "補充", "ap04")
    dl.remove_item(extra["id"], "ap04")
    req = dl.package(fid)["items"][0]["id"]
    with pytest.raises(dl.DeliveryError, match="不能刪"):
        dl.remove_item(req, "ap04")


def test_send_audit_keeps_delivery_snapshot(env):
    dl, rm = env
    import json
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    complete(dl, fid, "ap04")
    rm.mark_sent(fid, "ap04")
    c = _db()
    after = c.execute("SELECT after_json FROM audit_logs WHERE table_name = 'reimbursement_forms'"
                      " AND action = 'send_to_accounting'").fetchone()[0]
    c.close()
    snap = json.loads(after)["delivery_snapshot"]
    assert {s["source_key"] for s in snap} == {"form", "settlement:13"} and all(s["verified_by"] for s in snap)


def test_self_checked_items_flagged(env):
    dl, rm = env
    fid = _submitted(rm, [NO_CONTRACT_LINE])
    complete(dl, fid, "ap04")
    assert len(dl.package(fid)["self_checked"]) == 2     # 同一人送出又核對：試用版允許但標出來
