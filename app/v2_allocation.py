"""V2 試用版：分攤計算引擎（純計算、不碰 DB）。契約 AI/V2試用版_MVP契約_2026-11-26.md 第 4.1、5 節。

- 金額一律整數元；比例、人數用 Decimal 輸入，計算用分數（Fraction）求精確值，取整與排序不受精度影響。
- 取整與 Excel ROUND(x, 0) 相同：四捨五入（.5 進位），不用 Python round（銀行家捨入）。
- 計算公式：
  headcount（人數）：原額 × 人數 ÷ 人數合計（＝原表 =ROUND((C59/D58)*人數, 0) 的精確值）。
  ratio（比例）：原額 × 比例 ÷ 100（不重新正規化；比例合計跟 100% 的差距會變成尾差，並在結果標示）。
  category（類別）不在這裡處理：由批次 API 先查類別比例表，轉成 ratio 再呼叫。
- 尾差規則：
  top3_round_robin（預設）：差額 1 元 1 元給，取整前金額大的先給（同分比基準值、再比單位代號、再比輸入順序），
      只在前三個（不足三個就全部）基準值 > 0 的單位之間輪流。要扣減時跳過已是 0 的單位；
      前三名都扣到 0 還不夠（只會發生在極小金額），才依同樣順序往第 4 名以後扣。
  designated_unit：整筆差額給指定承擔單位（相容 V1 做法）。
  largest_remainder：先無條件捨去，剩下的依小數部分大小一個一個給（最大餘數法）。
- 部分引用（allocate_partial）一律用最大餘數法，保證每單位本次額不超過它的剩餘額（見函式說明）。
- 分到各單位的合計一定等於原額，任何單位都不會是負數。
"""
from __future__ import annotations

import decimal
from collections.abc import Hashable, Iterable, Mapping
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

BASIS_TYPES = ("ratio", "headcount")
ROUNDING_RULES = ("top3_round_robin", "designated_unit", "largest_remainder")
RATIO_TOLERANCE = Fraction(1, 100)     # 比例合計跟 100 的容差 0.01（33.3333×3＝99.9999 要能過）
TOP_N = 3
MAX_AMOUNT = 10 ** 15                  # 單筆分攤原額上限（千兆元；對應 MSSQL BIGINT 足夠）
MAX_BASIS = 10 ** 9                    # 單一基準值上限（人數或比例）


class AllocationError(ValueError):
    """分攤輸入或規則不合法；訊息給助理看，用白話。"""


def _int_amount(value: Any, label: str, allow_zero: bool = False) -> int:
    if isinstance(value, bool):
        raise AllocationError(f"{label}必須是整數元，收到 {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise AllocationError(f"{label}必須是整數元，收到 {value!r}")
        value = int(value)
    if not isinstance(value, int):
        raise AllocationError(f"{label}必須是整數元，收到 {value!r}")
    if value < 0 or (value == 0 and not allow_zero):
        raise AllocationError(f"{label}必須大於 0，收到 {value}")
    if value > MAX_AMOUNT:
        raise AllocationError(f"{label}超過上限 {MAX_AMOUNT}")
    return value


def _dec(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise AllocationError(f"{label}不是數字：{value!r}")
    if isinstance(value, float):
        value = repr(value)            # 不讓浮點誤差進來：0.1 → '0.1'
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise AllocationError(f"{label}不是數字：{value!r}") from None
    if not d.is_finite():
        raise AllocationError(f"{label}不是數字：{value!r}")
    if abs(d) > MAX_BASIS:
        raise AllocationError(f"{label}超過上限 {MAX_BASIS}")
    return d


def _round_half_up(x: Fraction) -> int:
    """非負數的四捨五入，跟 Excel ROUND(x, 0) 一致。"""
    return int((x + Fraction(1, 2)) // 1)


def _to_decimal(x: Fraction) -> Decimal:
    with decimal.localcontext() as ctx:
        ctx.prec = 40
        return (Decimal(x.numerator) / Decimal(x.denominator)).quantize(Decimal("0.0000000001"))


def _rank_key(line: dict[str, Any]) -> tuple:
    return (-line["_raw"], -line["_basis"], line["unit_code"], line["seq"])


def _cur(line: dict[str, Any]) -> int:
    return line["computed_amount"] + line["rounding_adjust"]


def _hashable_id(value: Any, label: str) -> Hashable:
    if value is None or value == "" or isinstance(value, bool) or not isinstance(value, Hashable):
        raise AllocationError(f"{label}不合法：{value!r}")
    return value


def allocate(original_amount: Any, units: Any, basis_type: str,
             rounding_rule: str = "top3_round_robin",
             designated_unit_id: Any = None) -> dict[str, Any]:
    """把 original_amount 依 units 的基準值分攤。

    units：[{unit_master_id, unit_code, unit_name, basis_value}]；basis_value 為人數（整數）或比例（百分比 0-100）。
    回傳 {"lines": [...], "total", "diff", "basis_sum", "ratio_gap", "rounding_rule"}；lines 依輸入順序，
    每列含 seq、basis_value、share_pct、raw_amount（Decimal，10 位小數顯示用）、computed_amount、
    rounding_adjust、final_amount。ratio_gap：比例合計跟 100 的差（只有 ratio 才有，0 代表剛好 100%）。
    """
    amount = _int_amount(original_amount, "分攤原額")
    if basis_type == "category":
        raise AllocationError("類別基準要先換成各單位比例（ratio）再分攤")
    if basis_type not in BASIS_TYPES:
        raise AllocationError(f"分攤基準只能是 {'/'.join(BASIS_TYPES)}，收到 {basis_type!r}")
    if rounding_rule not in ROUNDING_RULES:
        raise AllocationError(f"尾差規則只能是 {'/'.join(ROUNDING_RULES)}，收到 {rounding_rule!r}")
    if units is None or isinstance(units, (str, bytes, Mapping)) or not isinstance(units, Iterable):
        raise AllocationError("沒有分攤單位")

    lines: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for seq, u in enumerate(units, start=1):
        if not isinstance(u, Mapping):
            raise AllocationError(f"第 {seq} 個單位資料格式不對")
        uid = u.get("unit_master_id")
        if uid is None:
            raise AllocationError(f"第 {seq} 個單位沒有對到單位主檔")
        uid = _hashable_id(uid, f"第 {seq} 個單位的主檔編號")
        code = str(u.get("unit_code") or "")
        if uid in seen:
            raise AllocationError(f"單位重複：{code or uid}")
        seen.add(uid)
        label = code or str(uid)
        v = _dec(u.get("basis_value"), f"{label} 的基準值")
        if v < 0:
            raise AllocationError(f"{label} 的基準值不能是負數")
        if basis_type == "headcount" and v != v.to_integral_value():
            raise AllocationError(f"{label} 的人數必須是整數")
        if basis_type == "ratio" and v > 100:
            raise AllocationError(f"{label} 的比例超過 100%")
        lines.append({"seq": seq, "unit_master_id": uid, "unit_code": code,
                      "unit_name": str(u.get("unit_name") or ""), "basis_value": v,
                      "_basis": Fraction(v)})
    if not lines:
        raise AllocationError("沒有分攤單位")

    total_basis = sum((ln["_basis"] for ln in lines), Fraction(0))
    ratio_gap = Fraction(0)
    if basis_type == "headcount":
        if total_basis == 0:
            raise AllocationError("人數合計是 0，無法分攤（待確認）")
        denom = total_basis
    else:
        ratio_gap = total_basis - 100
        if total_basis == 0 or abs(ratio_gap) > RATIO_TOLERANCE:
            raise AllocationError(f"比例合計是 {_to_decimal(total_basis).normalize()}%，跟 100% 差太多（待確認）")
        denom = Fraction(100)

    for ln in lines:
        ln["_raw"] = Fraction(amount) * ln["_basis"] / denom
        ln["share_pct"] = _to_decimal(ln["_basis"] * 100 / denom)
        ln["raw_amount"] = _to_decimal(ln["_raw"])
        ln["rounding_adjust"] = 0
        if rounding_rule == "largest_remainder":
            ln["computed_amount"] = int(ln["_raw"] // 1)
        else:
            ln["computed_amount"] = _round_half_up(ln["_raw"])

    eligible = sorted((ln for ln in lines if ln["_basis"] > 0), key=_rank_key)
    target = None
    if rounding_rule == "designated_unit":       # 不管有沒有尾差都先檢查，避免今天能存、改金額才出錯
        target = next((ln for ln in lines if ln["unit_master_id"] == designated_unit_id), None)
        if designated_unit_id is None or target is None or target["_basis"] <= 0:
            raise AllocationError("指定承擔單位不在這次分攤的單位裡（或基準值是 0）")

    diff = amount - sum(ln["computed_amount"] for ln in lines)
    if diff:
        if rounding_rule == "designated_unit":
            if target["computed_amount"] + diff < 0:
                raise AllocationError("指定承擔單位承擔尾差後會變成負數")
            target["rounding_adjust"] = diff
        elif rounding_rule == "largest_remainder":
            by_remainder = sorted(eligible, key=lambda ln: (-(ln["_raw"] - ln["computed_amount"]),) + _rank_key(ln))
            for i in range(diff):                # 精確分數下 0 <= diff < 有小數的單位數
                by_remainder[i]["rounding_adjust"] += 1
        else:
            pool = eligible[:TOP_N]
            if diff > 0:
                q, r = divmod(diff, len(pool))
                for i, ln in enumerate(pool):
                    ln["rounding_adjust"] += q + (1 if i < r else 0)
            else:
                remaining = -diff
                for tier in (pool, eligible[TOP_N:]):
                    while remaining and any(_cur(ln) > 0 for ln in tier):
                        for ln in tier:
                            if remaining and _cur(ln) > 0:
                                ln["rounding_adjust"] -= 1
                                remaining -= 1
                if remaining:
                    raise AllocationError("尾差無法分配（所有單位都已是 0）")

    for ln in lines:
        ln["final_amount"] = ln["computed_amount"] + ln["rounding_adjust"]
        del ln["_basis"], ln["_raw"]
    total = sum(ln["final_amount"] for ln in lines)
    if total != amount or any(ln["final_amount"] < 0 for ln in lines):   # 最後防線，不用 assert（-O 會被跳過）
        raise AllocationError(f"分攤合計 {total} 不等於原額 {amount}，或有單位變成負數")
    return {"lines": lines, "total": total, "diff": diff, "basis_sum": _to_decimal(total_basis),
            "ratio_gap": _to_decimal(ratio_gap), "rounding_rule": rounding_rule}


def combine_items(items: Any) -> dict[str, Any]:
    """多筆請款合成一個分攤批次：檢查每筆覆蓋額 > 0、不超過請款額、同一筆不重複。

    跨批次的「已被其他批次覆蓋多少」要查 DB，在批次 API（S3）做；這裡只檢查單一批次內部。
    """
    if items is None or isinstance(items, (str, bytes, Mapping)) or not isinstance(items, Iterable):
        raise AllocationError("分攤批次沒有涵蓋任何請款")
    items = list(items)
    if not items:
        raise AllocationError("分攤批次沒有涵蓋任何請款")
    seen: set[Any] = set()
    out = []
    for n, it in enumerate(items, start=1):
        if not isinstance(it, Mapping):
            raise AllocationError(f"第 {n} 筆請款資料格式不對")
        sid = _hashable_id(it.get("settlement_id"), f"第 {n} 筆請款的編號")
        if sid in seen:
            raise AllocationError(f"請款 {sid} 在同一批次重複")
        seen.add(sid)
        covered = _int_amount(it.get("covered_amount"), f"請款 {sid} 的覆蓋金額")
        claim = _int_amount(it.get("claim_amount"), f"請款 {sid} 的請款金額")
        if covered > claim:
            raise AllocationError(f"請款 {sid} 的覆蓋金額 {covered} 超過請款金額 {claim}")
        out.append({"settlement_id": sid, "schedule_id": it.get("schedule_id"), "covered_amount": covered})
    return {"items": out, "total": sum(x["covered_amount"] for x in out)}


def allocate_partial(batch_finals: Mapping[Any, int], used: Mapping[Any, int], amount: Any,
                     unit_codes: Mapping[Any, str] | None = None) -> dict[Any, int]:
    """部分引用分攤批次：算各單位「本次分攤額」（契約 4.1 規則 4）。

    batch_finals：批次各單位最終分攤額；used：之前已被引用掉的各單位金額；unit_codes：排序用的單位代號。
    本次金額＝剩餘總額時，直接給各單位剩餘額（最後一次吃掉餘數）；否則依各單位剩餘額比例，用最大餘數法分：
    每單位先無條件捨去、再依小數大小補 1 元，數學上保證 0 ≤ 本次額 ≤ 該單位剩餘額、合計＝本次金額。
    （原批次的尾差規則只用在批次本身；部分引用沿用 top3 輪流會讓單位超額，2026-11-26 審查實測。）
    """
    if not isinstance(batch_finals, Mapping) or not batch_finals:
        raise AllocationError("分攤批次沒有任何單位")
    used = used or {}
    if not isinstance(used, Mapping):
        raise AllocationError("已引用金額格式不對")
    amt = _int_amount(amount, "引用金額")
    extra = set(used) - set(batch_finals)
    if extra:
        raise AllocationError(f"已引用金額有批次裡沒有的單位：{sorted(map(str, extra))}")
    codes = unit_codes or {}
    remaining: dict[Any, int] = {}
    for k, v in batch_finals.items():
        fin = _int_amount(v, f"單位 {codes.get(k, k)} 的批次分攤額", allow_zero=True)
        u = _int_amount(used.get(k, 0), f"單位 {codes.get(k, k)} 的已引用金額", allow_zero=True)
        if u > fin:
            raise AllocationError(f"單位 {codes.get(k, k)} 已引用 {u}，超過批次分攤額 {fin}，資料有誤")
        remaining[k] = fin - u
    left = sum(remaining.values())
    if amt > left:
        raise AllocationError(f"引用金額 {amt} 超過批次剩餘 {left}")
    if amt == left:
        return dict(remaining)
    order = {k: i for i, k in enumerate(batch_finals)}
    raws = {k: Fraction(amt * r, left) for k, r in remaining.items()}
    out = {k: int(x // 1) for k, x in raws.items()}
    short = amt - sum(out.values())
    ranked = sorted(remaining, key=lambda k: (-(raws[k] - out[k]), -raws[k], str(codes.get(k, "")), order[k]))
    for k in ranked[:short]:
        out[k] += 1
    if sum(out.values()) != amt or any(out[k] < 0 or out[k] > remaining[k] for k in out):
        raise AllocationError("部分引用分配失敗：有單位超過剩餘額")
    return out
