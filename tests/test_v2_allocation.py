"""V2 S2：分攤計算引擎（純計算、不碰 DB）。對應契約第 5 節與驗收案例 1、2、5、9、10、11。

規則：
- 取整與 Excel ROUND 相同：四捨五入（2.5 → 3），不用 Python 銀行家捨入。
- 尾差 top3_round_robin：差額 1 元 1 元給，取整前金額大的先給（同分比基準值、再比單位代號），
  只在前三個（不足三個就全部）基準值 > 0 的單位之間輪流；不能把任何單位扣成負數。
- 分到各單位的合計一定等於原額。
"""
from decimal import Decimal

import pytest

from app.v2_allocation import AllocationError, allocate, allocate_partial, combine_items


def U(uid, code, value, name=None):
    return {"unit_master_id": uid, "unit_code": code, "unit_name": name or code, "basis_value": value}


def finals(result):
    return {ln["unit_code"]: ln["final_amount"] for ln in result["lines"]}


# ── 正常 ─────────────────────────────────────────────

def test_case1_ratio_60_30_10():
    r = allocate(20000, [U(1, "A", "60"), U(2, "B", "30"), U(3, "C", "10")], "ratio")
    assert finals(r) == {"A": 12000, "B": 6000, "C": 2000}
    assert r["total"] == 20000 and r["diff"] == 0


def test_case2_headcount_3_2_1_on_combined_periods():
    items = combine_items([
        {"settlement_id": 21, "schedule_id": 2, "claim_amount": 10000, "covered_amount": 10000},
        {"settlement_id": 22, "schedule_id": 3, "claim_amount": 20000, "covered_amount": 20000},
    ])
    assert items["total"] == 30000
    r = allocate(items["total"], [U(1, "A", 3), U(2, "B", 2), U(3, "C", 1)], "headcount")
    assert finals(r) == {"A": 15000, "B": 10000, "C": 5000}


def test_lines_keep_calculation_trail():
    r = allocate(100, [U(1, "A", 1), U(2, "B", 2)], "headcount")
    a = r["lines"][0]
    assert a["raw_amount"] == Decimal("33.3333333333")    # 精確值（顯示到 10 位小數）
    assert a["computed_amount"] == 33                      # 四捨五入
    assert a["computed_amount"] + a["rounding_adjust"] == a["final_amount"]
    assert sum(ln["final_amount"] for ln in r["lines"]) == 100


# ── 邊界 ─────────────────────────────────────────────

def test_case9_equal_three_way_split_minus_one_goes_to_first():
    """20,000 三人平均 → 6,667×3＝20,001，差 −1 給第 1 名（同分比單位代號）。"""
    r = allocate(20000, [U(3, "C", 1), U(1, "A", 1), U(2, "B", 1)], "headcount")
    assert finals(r) == {"A": 6666, "B": 6667, "C": 6667}
    assert r["diff"] == -1


def test_case10_ratio_33_3333_times_three_is_accepted():
    r = allocate(20000, [U(1, "A", "33.3333"), U(2, "B", "33.3333"), U(3, "C", "33.3333")], "ratio")
    assert sum(finals(r).values()) == 20000


def test_case11_one_yuan_three_units():
    r = allocate(1, [U(1, "A", 1), U(2, "B", 1), U(3, "C", 1)], "headcount")
    assert finals(r) == {"A": 1, "B": 0, "C": 0}


def test_round_half_up_like_excel_not_bankers():
    """2.5 要進位成 3（Python round(2.5) 是 2）。5 元按 1:1 分 → 2.5／2.5 → 3／3，差 −1 給第 1 名。"""
    r = allocate(5, [U(1, "A", 1), U(2, "B", 1)], "headcount")
    assert [ln["computed_amount"] for ln in r["lines"]] == [3, 3]
    assert finals(r) == {"A": 2, "B": 3}


def test_diff_only_among_top3():
    """5 個單位、差 +1：只給第 1 名，第 4、5 名不動。"""
    units = [U(i, f"U{i}", v) for i, v in enumerate([5, 4, 3, 2, 1], start=1)]
    # 16 元按 5:4:3:2:1（合計 15）：raw 5.333/4.267/3.2/2.133/1.067 → 5/4/3/2/1＝15，差 +1
    r = allocate(16, units, "headcount")
    assert finals(r) == {"U1": 6, "U2": 4, "U3": 3, "U4": 2, "U5": 1}
    assert r["diff"] == 1


def test_positive_diff_wraps_within_top3():
    """55 個部門平均分 27 元：每個 0.49 → 全部 0，差 +27 → 只在前三名之間繞，各 +9。"""
    units = [U(i, f"U{i:02d}", 1) for i in range(1, 56)]
    r = allocate(27, units, "headcount")
    f = finals(r)
    assert r["diff"] == 27
    assert f["U01"] == f["U02"] == f["U03"] == 9
    assert all(f[f"U{i:02d}"] == 0 for i in range(4, 56))


def test_negative_diff_spills_past_top3_in_rank_order():
    """10 個單位平均分 5 元：0.5 → 各 1＝10，差 −5。前三名扣到 0 後，依序扣第 4、5 名（不跳號）。"""
    units = [U(i, f"U{i:02d}", 1) for i in range(1, 11)]
    f = finals(allocate(5, units, "headcount"))
    assert [f[f"U{i:02d}"] for i in range(1, 11)] == [0, 0, 0, 0, 0, 1, 1, 1, 1, 1]


def test_round_robin_wraps_within_top3():
    units = [U(i, f"U{i}", 1) for i in range(1, 8)]   # 7 人平均
    r = allocate(10, units, "headcount")               # 1.428… ×7 → 1×7＝7，差 +3 → 前三名各 +1
    f = finals(r)
    assert sum(f.values()) == 10
    assert f["U1"] == f["U2"] == f["U3"] == 2
    assert all(f[f"U{i}"] == 1 for i in range(4, 8))


def test_fewer_than_three_units():
    r = allocate(7, [U(1, "A", 1), U(2, "B", 1)], "headcount")   # 3.5/3.5 → 4/4＝8，差 −1
    assert finals(r) == {"A": 3, "B": 4}


def test_zero_basis_unit_never_gets_diff():
    r = allocate(1, [U(1, "A", 1), U(2, "B", 1), U(3, "Z", 0)], "headcount")
    f = finals(r)
    assert f["Z"] == 0 and sum(f.values()) == 1


def test_never_negative():
    for amt in range(1, 30):
        r = allocate(amt, [U(1, "A", 1), U(2, "B", 1), U(3, "C", 1), U(4, "D", 1)], "headcount")
        assert all(v >= 0 for v in finals(r).values())
        assert sum(finals(r).values()) == amt


def test_single_unit_takes_all():
    r = allocate(12345, [U(1, "A", "100")], "ratio")
    assert finals(r) == {"A": 12345} and r["diff"] == 0


# ── 其他尾差規則 ─────────────────────────────────────

def test_designated_unit_takes_whole_diff():
    r = allocate(20000, [U(1, "A", 1), U(2, "B", 1), U(3, "C", 1)], "headcount",
                 rounding_rule="designated_unit", designated_unit_id=3)
    assert finals(r) == {"A": 6667, "B": 6667, "C": 6666}


def test_largest_remainder():
    r = allocate(10, [U(1, "A", 1), U(2, "B", 1), U(3, "C", 1)], "headcount",
                 rounding_rule="largest_remainder")
    assert sum(finals(r).values()) == 10
    assert sorted(finals(r).values()) == [3, 3, 4]


# ── 錯誤（驗收案例 5） ───────────────────────────────

@pytest.mark.parametrize("amount,units,basis,msg", [
    (20000, [U(1, "A", 0), U(2, "B", 0)], "headcount", "人數合計"),
    (20000, [U(1, "A", "60"), U(2, "B", "39")], "ratio", "比例合計"),
    (20000, [U(1, "A", "60"), U(2, "B", "40.02")], "ratio", "比例合計"),
    (20000, [], "headcount", "沒有分攤單位"),
    (0, [U(1, "A", 1)], "headcount", "分攤原額"),
    (-5, [U(1, "A", 1)], "headcount", "分攤原額"),
    (20000, [U(1, "A", -1), U(2, "B", 2)], "headcount", "不能是負數"),
    (20000, [U(1, "A", "1.5"), U(2, "B", 2)], "headcount", "整數"),
    (20000, [U(1, "A", 1), U(1, "A2", 2)], "headcount", "重複"),
    (20000, [U(1, "A", "abc")], "headcount", "不是數字"),
])
def test_invalid_inputs_blocked(amount, units, basis, msg):
    with pytest.raises(AllocationError, match=msg):
        allocate(amount, units, basis)


def test_float_amount_rejected():
    with pytest.raises(AllocationError, match="整數"):
        allocate(100.5, [U(1, "A", 1)], "headcount")


def test_designated_unit_must_exist():
    with pytest.raises(AllocationError, match="指定承擔單位"):
        allocate(100, [U(1, "A", 1)], "headcount", rounding_rule="designated_unit", designated_unit_id=9)


def test_unknown_basis_or_rule():
    with pytest.raises(AllocationError):
        allocate(100, [U(1, "A", 1)], "weird")
    with pytest.raises(AllocationError):
        allocate(100, [U(1, "A", 1)], "headcount", rounding_rule="random")


def test_combine_items_checks():
    with pytest.raises(AllocationError, match="覆蓋金額"):
        combine_items([{"settlement_id": 1, "claim_amount": 100, "covered_amount": 0}])
    with pytest.raises(AllocationError, match="超過"):
        combine_items([{"settlement_id": 1, "claim_amount": 100, "covered_amount": 101}])
    with pytest.raises(AllocationError, match="重複"):
        combine_items([{"settlement_id": 1, "claim_amount": 100, "covered_amount": 50},
                       {"settlement_id": 1, "claim_amount": 100, "covered_amount": 50}])
    with pytest.raises(AllocationError, match="沒有涵蓋"):
        combine_items([])


# ── 部分引用（契約 4.1 規則 4、驗收案例 12） ─────────

def test_partial_reference_splits_by_remaining_and_last_takes_rest():
    batch = {1: 15000, 2: 10000, 3: 5000}                 # 0100 批次 30,000
    first = allocate_partial(batch, {}, 22000)
    assert sum(first.values()) == 22000
    assert first == {1: 11000, 2: 7333, 3: 3667}          # 11000/7333.33/3666.67 → 11000/7333/3667
    used = first
    last = allocate_partial(batch, used, 8000)             # 剩下 8,000，最後一次吃掉餘數
    assert last == {1: 4000, 2: 2667, 3: 1333}
    assert {k: first[k] + last[k] for k in batch} == batch


def test_partial_reference_cannot_exceed_remaining():
    with pytest.raises(AllocationError, match="剩餘"):
        allocate_partial({1: 100, 2: 100}, {1: 100}, 101)
    with pytest.raises(AllocationError, match="引用金額"):
        allocate_partial({1: 100}, {}, 0)


# ── 2026-11-26 Antigravity 審查實測案例（回歸） ──────

def test_partial_never_exceeds_unit_remaining_with_many_units():
    batch = {i: 10000 for i in range(1, 11)}
    p1 = allocate_partial(batch, {}, 99994)
    assert sum(p1.values()) == 99994 and all(p1[k] <= 10000 for k in batch)
    p2 = allocate_partial(batch, p1, 6)
    assert {k: p1[k] + p2[k] for k in batch} == batch
    tiny = {i: 1 for i in range(1, 10)}
    q1 = allocate_partial(tiny, {}, 4)
    assert all(v <= 1 for v in q1.values()) and sum(q1.values()) == 4
    q2 = allocate_partial(tiny, q1, 5)
    assert {k: q1[k] + q2[k] for k in tiny} == tiny


def test_partial_uses_real_unit_codes_for_ties():
    out = allocate_partial({10: 100, 2: 100}, {}, 1, unit_codes={10: "B", 2: "A"})
    assert out == {10: 0, 2: 1}


@pytest.mark.parametrize("finals_,used,amount,msg", [
    ({1: 100, 2: 100}, {1: -50}, 250, "已引用金額"),
    ({1: 100, 2: 100}, {999: 50}, 200, "沒有的單位"),
    ({1: True, 2: 100}, {}, 101, "整數"),
    ({1: 100.5, 2: 100.5}, {}, 100, "整數"),
    ({1: 100}, {1: 150}, 1, "超過批次分攤額"),
    ({}, {}, 1, "沒有任何單位"),
])
def test_partial_input_guards(finals_, used, amount, msg):
    with pytest.raises(AllocationError, match=msg):
        allocate_partial(finals_, used, amount)


def test_ratio_uses_percent_not_renormalised():
    """比例按 ÷100 算（跟 Excel ×比例% 一致），合計 99.99% 的差額走尾差、並標示 ratio_gap。"""
    r = allocate(100_000_000, [U(1, "A", "50"), U(2, "B", "49.99")], "ratio")
    assert [ln["computed_amount"] for ln in r["lines"]] == [50_000_000, 49_990_000]
    assert r["diff"] == 10_000 and r["ratio_gap"] == Decimal("-0.01")
    assert sum(finals(r).values()) == 100_000_000


def test_single_ratio_over_100_blocked():
    with pytest.raises(AllocationError, match="超過 100%"):
        allocate(10000, [U(1, "A", "100.01")], "ratio")


def test_independent_of_global_decimal_precision():
    import decimal
    with decimal.localcontext() as ctx:
        ctx.prec = 4
        r = allocate(200000, [U(1, "A", 1), U(2, "B", 1), U(3, "C", 1)], "headcount")
    assert sum(finals(r).values()) == 200000


def test_exact_half_detection_with_tiny_ratios():
    r = allocate(1, [U(1, "A", "50"), U(2, "B", "49.9999"), U(3, "C", "0.0001")], "ratio")
    f = finals(r)
    assert f == {"A": 1, "B": 0, "C": 0}


def test_largest_remainder_never_negative_diff():
    r = allocate(10**12, [U(1, "A", 10**8), U(2, "B", 4)], "headcount", rounding_rule="largest_remainder")
    assert sum(finals(r).values()) == 10**12


@pytest.mark.parametrize("amount,units,basis,kw", [
    (100, [U(1, "A", 1), U(2, "B", 1)], "headcount", {"designated_unit_id": None}),
    (100, [U(1, "A", 1), U(2, "B", 1), U(3, "Z", 0)], "headcount", {"designated_unit_id": 3}),
])
def test_designated_unit_checked_even_without_diff(amount, units, basis, kw):
    with pytest.raises(AllocationError, match="指定承擔單位"):
        allocate(amount, units, basis, rounding_rule="designated_unit", **kw)


@pytest.mark.parametrize("amount,units", [
    (Decimal("Infinity"), [U(1, "A", 1)]),
    (Decimal("sNaN"), [U(1, "A", 1)]),
    (10**16, [U(1, "A", 1)]),
    (100, [U(1, "A", "1e999999")]),
    (100, None),
    (100, [None]),
    (100, [U([1], "A", 1)]),
    (100, "abc"),
])
def test_bad_inputs_become_allocation_error(amount, units):
    with pytest.raises(AllocationError):
        allocate(amount, units, "headcount")


@pytest.mark.parametrize("items", [
    [{"claim_amount": 100, "covered_amount": 50}],
    [{"settlement_id": "", "claim_amount": 100, "covered_amount": 50}],
    [{"settlement_id": [1], "claim_amount": 100, "covered_amount": 50}],
    None,
])
def test_combine_items_requires_settlement_id(items):
    with pytest.raises(AllocationError):
        combine_items(items)


def test_category_must_be_converted_first():
    with pytest.raises(AllocationError, match="類別基準"):
        allocate(100, [U(1, "A", 100)], "category")


def test_unit_code_none_sorts_as_empty_not_text_none():
    r = allocate(1, [U(1, "Z", 1), {"unit_master_id": 2, "unit_code": None, "basis_value": 1}], "headcount")
    # 0.5/0.5 → 1/1＝2，差 −1：空代號排在 Z 前面，所以空代號那位被扣
    assert [ln["final_amount"] for ln in r["lines"]] == [1, 0]
