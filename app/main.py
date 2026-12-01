from contextlib import asynccontextmanager
import csv
import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as FPath

from . import auto_backup
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

import app.legacy_import as legacy_import  # 專案進度系統清單＋預算大表匯入（2026-11-29）
import app.store as store  # §8 付款排程等新函式用模組別名呼叫（既有 from-import 保留不動）
from app.dev_console import console_status, run_console_command
from app.notify import send_digests, send_test
from app.seed_data import clear_demo_data, clear_test_data, demo_counts, load_demo_data, test_data_counts
from app.import_mapping import mapping_draft_catalog
from app.settings import get_settings
from app.store import (
    approve_case,
    cancel_case_review,
    backfill_all_numbers,
    backfill_case_codes,
    backfill_status,
    case_code_cleanup_plan,
    backup_database,
    reset_database,
    budget_annual_comparison,
    set_budget_periods,
    set_budget_year_note,
    case_360,
    case_progress_overview,
    cases_needing_attention,
    cio_overview,
    orphan_payments,
    overdue_reminders,
    pending_approvals,
    submit_case,
    confirm_import_batch_cases_dry_run,
    confirm_import_batch_cases_write,
    parse_projects_xlsx,
    commit_projects_import,
    parse_budget_xlsx,
    commit_budgets_import,
    list_project_items,
    next_project_item_seq,
    list_budget_allocations,
    budget_unit_rollup,
    unit_conflicts,
    list_unit_master,
    create_unit_master,
    list_personnel_master,
    create_personnel_master,
    merge_units,
    split_units,
    reassign_unit,
    unlink_alias,
    unit_merge_impact,
    list_unit_decisions,
    undo_decision,
    reset_unit_decisions,
    list_name_values,
    merge_names,
    split_names,
    list_name_decisions,
    undo_name_decision,
    reset_name_decisions,
    get_working_year,
    parse_headcount_xlsx,
    commit_headcounts_import,
    list_headcounts,
    parse_category_shares_xlsx,
    commit_category_shares_import,
    list_category_shares,
    compute_budget_allocations,
    expiring_contracts,
    create_import_batch,
    dashboard_summary,
    delete_row,
    disable_row,
    read_settings as store_get_settings,
    write_settings as store_set_settings,
    get_db_user as store_get_db_user,
    list_db_users as store_list_db_users,
    create_db_user as store_create_db_user,
    update_db_user as store_update_db_user,
    delete_db_user as store_delete_db_user,
    get_import_batch,
    initialize_database,
    insert_row,
    list_import_batches,
    list_import_rows,
    list_audit_logs,
    list_rows,
    list_projects,
    cio_changes_since_last_view,
    create_case_wizard,
    manager_focus,
    todo_cards,
    monthly_spending_summary,
    unit_budget_vs_actual,
    vendor_amount_summary,
    preflight_import_batch_confirm,
    preview_import_mapping,
    search_records,
    set_current_actor,
    set_owner_display_name,
    set_owner_scope,
    stage_import_rows,
    update_row,
)


def _load_dotenv(env_path: Path | None = None) -> None:
    """極簡 .env 載入器（無外部依賴）：把 .env 的鍵值放進環境變數。
    用 setdefault，所以已存在的環境變數（測試/正式環境已設定者）優先，不被覆寫。"""
    env_path = env_path or (Path(__file__).resolve().parent.parent / ".env")
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


_load_dotenv()


# 案件申請欄位（助理回饋 2026-07-29）：案件編號改由系統產生，承辦不必填。
# 組別／負責人／預算內外／費用or資本支出／預算名目／案件來源／案件說明為申請時的核心欄位。
class CaseIn(BaseModel):
    case_code: str = ""            # 留空＝系統自動配（暫時號）
    title: str = Field(min_length=1)
    owner: str = ""
    status: str = "draft"
    amount: float = 0
    risk_level: str = "normal"
    note: str = ""
    next_step: str = ""
    due_date: str = ""
    fiscal_year: str = ""  # 所屬年度；空＝用作業年度
    group_name: str = ""
    budget_type: str = ""          # in_budget / out_budget
    expense_kind: str = ""         # expense / capex
    budget_item: str = ""
    source: str = ""
    description: str = ""


class CasePatch(BaseModel):
    case_code: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    owner: str | None = None
    status: str | None = None
    amount: float | None = None
    risk_level: str | None = None
    note: str | None = None
    next_step: str | None = None
    due_date: str | None = None
    fiscal_year: str | None = None
    group_name: str | None = None
    budget_type: str | None = None
    expense_kind: str | None = None
    budget_item: str | None = None
    source: str | None = None
    description: str | None = None


class ContractIn(BaseModel):
    # 留空＝還沒跟廠商簽約、還沒拿到正式合約編號；store 會用系統識別碼暫代，
    # 清單顯示「未取號」。簽約後回來補填即可（使用者 2026-08-28 拍板）。
    contract_code: str = ""
    contract_name: str = Field(min_length=1)
    vendor_name: str = ""
    amount: float | None = 0
    status: str = "active"
    case_id: int | None = None
    purchase_id: int | None = None
    end_date: str = ""
    # §8：付款方式，供預計付款排程自動產生（fixed/installment/periodic/milestone）
    payment_method: str = ""
    installments: int = 0
    # 合約模型：起始日（排程起始月預設帶它）、類型、與舊約的關係、保固/維護到期
    start_date: str = ""
    contract_type: str = ""
    parent_contract_id: int | None = None
    relation_type: str = ""
    warranty_end_date: str = ""
    maintenance_end_date: str = ""
    # 助理 0803 欄位規格：合約主檔要能自己回答「跟誰簽、誰負責、哪個機房、
    # 公司合約系統怎麼查、快到期處理到哪」
    vendor_tax_id: str = ""
    owner: str = ""
    group_name: str = ""
    locations: str = ""          # 可複選，逗號分隔
    external_code: str = ""      # 公司內部合約系統編號
    progress_note: str = ""
    end_reason: str = ""         # merged 已整併 / not_renew 不續約 → 燈號轉灰
    project_id: int | None = None
    # AC-05：核准簽／核銷簽兩個簽呈編號，跟系統自己配發的 Contract ID 是兩回事，非必填
    signoff_ref: str = ""        # 核准簽呈編號
    signoff_no: str = ""         # 核銷簽呈編號

    @field_validator("amount")
    @classmethod
    def _amount_default(cls, v: float | None) -> float:
        # 前端金額留空會送 null；視為 0，避免使用者不填金額就存不進去
        return 0.0 if v is None else v


class ContractPatch(BaseModel):
    contract_code: str | None = Field(default=None, min_length=1)
    contract_name: str | None = Field(default=None, min_length=1)
    vendor_name: str | None = None
    amount: float | None = None
    status: str | None = None
    case_id: int | None = None
    purchase_id: int | None = None
    end_date: str | None = None
    payment_method: str | None = None
    installments: int | None = None
    start_date: str | None = None
    contract_type: str | None = None
    parent_contract_id: int | None = None
    relation_type: str | None = None
    warranty_end_date: str | None = None
    maintenance_end_date: str | None = None
    vendor_tax_id: str | None = None
    owner: str | None = None
    group_name: str | None = None
    locations: str | None = None
    external_code: str | None = None
    progress_note: str | None = None
    end_reason: str | None = None
    project_id: int | None = None
    signoff_ref: str | None = None
    signoff_no: str | None = None


class PaymentIn(BaseModel):
    contract_id: int
    payment_month: str = Field(pattern=r"^\d{4}-\d{2}$")
    payment_amount: float
    invoice_status: str = "not_received"
    status: str = "pending"
    # 對齊真實費用整合表
    item: str = ""
    settle_no: str = ""
    ref_no: str = ""
    period: str = ""
    billing_period: str = ""
    settled_by: str = ""
    vendor: str = ""
    approval_level: str = ""
    owner: str = ""
    owner_email: str = ""
    net_amount: float | None = 0
    tax_amount: float | None = 0
    # §8：實際費用可回指它履行的預計付款排程（留空＝臨時/非合約費用）
    payment_schedule_id: int | None = None

    @field_validator("net_amount", "tax_amount")
    @classmethod
    def _amount_default(cls, v: float | None) -> float:
        # 前端金額留空會送 null；視為 0，避免使用者不填未稅/稅額就存不進去（同 ContractIn 慣例）
        return 0.0 if v is None else v


# ── §8 預計付款排程 ──
class ReviewDecisionIn(BaseModel):
    # 退回補件／拒絕建立都必須寫原因：退件是要讓申請人知道補什麼，駁回是審核紀錄的一部分
    reason: str = ""


class BatchCaseIn(BaseModel):
    """批次審核／狀態動作。第一次上線要處理幾十筆匯入資料，一筆一筆按不合理。
    逐筆獨立處理：某一筆失敗（例如自己建的案不能自己核）不影響其他筆，回報每一筆結果。"""
    ids: list[int] = Field(min_length=1, max_length=500)
    reason: str = ""


class MergeCaseIn(BaseModel):
    target_case_id: int      # 併到哪一件既有案
    reason: str = ""


class AdjustmentIn(BaseModel):
    # §10 費用調整：只需給「調整後金額」，舊值由系統取合約現值，避免前端傳錯造成差額算錯
    new_amount: float
    effective_date: str = ""   # 從哪天起適用（如電費調價生效日）
    reason: str = ""           # 調整原因（機櫃增加 2 台 / 電價調漲…）
    note: str = ""


class ProjectItemExtensionIn(BaseModel):
    # WBS 展延（第三次回饋 8.4）：只需給展延後的結束日，舊值由系統取工作項現值
    new_end_date: str
    reason: str = ""
    note: str = ""


class ClearAllIn(BaseModel):
    # 清空業務資料：確認字串必須完全等於「ClearALL」（大小寫一致），不對就整個動作不執行
    confirm: str


class ScheduleGenerateIn(BaseModel):
    method: str  # fixed / installment / periodic / milestone
    count: int = 1                      # 期數（installment/periodic）
    percents: list[float] = []          # 各期%（milestone）
    remainder_on: str = "last"          # 零頭放 first/last 期
    start_month: str = ""               # 'YYYY-MM'，自動帶預計付款日
    frequency: str = "monthly"          # monthly/quarterly/yearly（periodic 用）
    base_amount: float | None = None    # 只分這個金額（「把剩餘分N期」用）
    clear: bool = True                  # 先清既有排程再產


class ScheduleRowIn(BaseModel):
    contract_id: int
    case_id: int | None = None
    seq: int = 0
    label: str = ""
    method: str = "manual"
    planned_amount: float = 0
    percent: float = 0
    due_date: str = ""
    status: str = "planned"
    note: str = ""


class ScheduleRowPatch(BaseModel):
    seq: int | None = None
    label: str | None = None
    planned_amount: float | None = None
    due_date: str | None = None
    status: str | None = None
    note: str | None = None


class SettleIn(BaseModel):
    payment_month: str = ""
    amount: float | None = None


class PaymentPatch(BaseModel):
    contract_id: int | None = None
    payment_month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    payment_amount: float | None = None
    item: str | None = None
    settle_no: str | None = None
    ref_no: str | None = None
    period: str | None = None
    billing_period: str | None = None
    settled_by: str | None = None
    vendor: str | None = None
    approval_level: str | None = None
    owner: str | None = None
    owner_email: str | None = None
    net_amount: float | None = None
    tax_amount: float | None = None
    invoice_status: str | None = None
    status: str | None = None


class DocumentIn(BaseModel):
    file_name: str = Field(min_length=1)
    document_type: str = "other"
    source_note: str = ""
    status: str = "active"
    case_id: int | None = None
    contract_id: int | None = None


class DocumentPatch(BaseModel):
    file_name: str | None = Field(default=None, min_length=1)
    document_type: str | None = None
    source_note: str | None = None
    status: str | None = None
    case_id: int | None = None
    contract_id: int | None = None


class BudgetIn(BaseModel):
    budget_code: str = Field(min_length=1)
    category: str = ""
    unit_name: str = ""
    expense_detail: str = ""
    fill_dept: str = ""
    estimator: str = ""
    fiscal_year: str = ""
    amount: float = 0
    status: str = "active"
    case_id: int | None = None
    note: str = ""
    alloc_method: str = "fixed"
    alloc_category_kind: str = ""
    alloc_category: str = ""


class BudgetPatch(BaseModel):
    budget_code: str | None = Field(default=None, min_length=1)
    category: str | None = None
    unit_name: str | None = None
    expense_detail: str | None = None
    fill_dept: str | None = None
    estimator: str | None = None
    fiscal_year: str | None = None
    amount: float | None = None
    status: str | None = None
    case_id: int | None = None
    note: str | None = None
    remainder_unit_code: str | None = None
    alloc_method: str | None = None
    alloc_category_kind: str | None = None
    alloc_category: str | None = None


class BudgetYearNoteIn(BaseModel):
    fiscal_year: str = Field(min_length=1)
    note: str = ""


class BudgetPeriodRow(BaseModel):
    fiscal_year: str = ""
    period: str = ""
    amount: float = 0


class BudgetPeriodsIn(BaseModel):
    periods: list[BudgetPeriodRow] = Field(default_factory=list)


class UnitVariant(BaseModel):
    unit_code: str = ""
    unit_name: str = ""


class UnitCreateIn(BaseModel):
    canonical_code: str = ""
    canonical_name: str = Field(min_length=1)
    note: str = ""


class PersonnelCreateIn(BaseModel):
    name: str = Field(min_length=1)
    note: str = ""
    group_name: str = ""     # 歸屬組別（主機組/資料庫組/網路組…），案件負責人要能依組別過濾
    email: str = ""          # 通知寄給誰要靠它


class PersonnelPatch(BaseModel):
    # 人會轉組、會改名、會離職，這些欄位都要能改
    name: str | None = None
    group_name: str | None = None
    note: str | None = None
    status: str | None = None   # active / disabled（停用＝下拉選不到，但歷史資料不動）
    email: str | None = None    # 通知要用（核銷者、負責人存的是人名，靠這欄找到信箱）


class UnitMergeIn(BaseModel):
    variants: list[UnitVariant]
    canonical_code: str = ""
    canonical_name: str = ""
    reason: str = ""


class UnitSplitIn(BaseModel):
    variants: list[UnitVariant]
    reason: str = ""


class UnitReassignIn(BaseModel):
    variant: UnitVariant
    canonical_code: str = ""
    canonical_name: str = ""
    reason: str = ""


class UnitImpactIn(BaseModel):
    variants: list[UnitVariant]


class NameMergeIn(BaseModel):
    kind: str
    names: list[str]
    canonical_name: str = ""
    reason: str = ""


class NameSplitIn(BaseModel):
    kind: str
    names: list[str]
    reason: str = ""


class ProjectIn(BaseModel):
    project_code: str = ""      # 需求書 §6「不另設專案代號」：留空由系統配
    project_name: str = Field(min_length=1)
    vendor_name: str = ""
    cross_company: str = ""     # 是否為集團/跨子公司合作：是/否
    source: str = ""
    necessity: str = ""
    progress: float = 0
    owner: str = ""
    status: str = "active"
    case_id: int | None = None
    due_date: str = ""
    note: str = ""
    level: str = ""
    progress_planned: float = 0
    rag_status: str = ""
    start_date: str = ""
    end_date: str = ""
    # 助理 0803：涉及請購或合約 → 建立時自動排標準採購流程的工作項
    involves_procurement: int = 0


class ProjectPatch(BaseModel):
    project_code: str | None = Field(default=None, min_length=1)
    project_name: str | None = Field(default=None, min_length=1)
    vendor_name: str | None = None
    cross_company: str | None = None
    source: str | None = None
    necessity: str | None = None
    progress: float | None = None
    owner: str | None = None
    status: str | None = None
    case_id: int | None = None
    due_date: str | None = None
    note: str | None = None
    level: str | None = None
    progress_planned: float | None = None
    rag_status: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    involves_procurement: int | None = None


class PersonnelBulkIn(BaseModel):
    """從既有資料補登記人員：names 是使用者勾選的，groups／emails 可個別填。
    email 一起收——建完還要再一個個補 email 等於白做一半。"""
    names: list[str]
    groups: dict[str, str] = {}
    emails: dict[str, str] = {}


class HandoverIn(BaseModel):
    """離職交接：把某人名下的資料整批轉給接手人。
    案件比對登入帳號、其他模組比對人名，所以兩組都要帶。"""
    from_name: str = Field(min_length=1)
    to_name: str = Field(min_length=1)
    from_username: str = ""
    to_username: str = ""
    include_closed: bool = False      # 預設不轉已結案的：那是歷史事實
    reason: str = ""


class CrossLinkIn(BaseModel):
    """跨模組歸戶：把某筆專案／預算掛到指定案件底下（人裁決後才送）。"""
    kind: str            # project / budget
    id: int
    case_id: int


class ProjectSubitemIn(BaseModel):
    """工作項底下的子項目（使用者 2026-08-12：子項總數要能繼續追下去）。"""
    name: str = Field(min_length=1)
    owner: str = ""
    start_date: str = ""
    end_date: str = ""
    done: int = 0
    note: str = ""


class ProjectSubitemPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    owner: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    done: int | None = None
    note: str | None = None
    seq: int | None = None


class BudgetAllocationPatch(BaseModel):
    """人工微調單一單位的分攤：給金額或比例其中一個，另一個由系統換算。"""
    amount: float | None = None
    share_pct: float | None = None


class ExpenseMasterIn(BaseModel):
    """第一層 費用主檔（助理 0803 附件一第四節）。有合約時多數欄位由合約帶入。"""
    contract_id: int | None = None          # 空＝無合約費用
    case_id: int | None = None
    expense_name: str = ""
    vendor_name: str = ""
    vendor_tax_id: str = ""
    start_date: str = ""
    end_date: str = ""
    total_amount: float = 0
    modes: str = ""                         # milestone,periodic,commitment（可複選）
    signoff_ref: str = ""
    signoff_none_reason: str = ""
    owner: str = ""
    note: str = ""
    status: str = "active"


class ExpenseMasterPatch(BaseModel):
    contract_id: int | None = None
    case_id: int | None = None
    expense_name: str | None = None
    vendor_name: str | None = None
    vendor_tax_id: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    total_amount: float | None = None
    modes: str | None = None
    signoff_ref: str | None = None
    signoff_none_reason: str | None = None
    owner: str | None = None
    note: str | None = None
    status: str | None = None


class ExpenseSectionIn(BaseModel):
    """第二層 費用區段：選了幾種模式就有幾段，各段金額合計＝第一層總費用。"""
    mode: str
    section_name: str = ""
    section_amount: float = 0
    price_method: str = ""                  # 里程碑：percent / fixed
    periods: int = 0
    frequency: str = ""                     # 定期費用：monthly/quarterly/semi/yearly
    period_start: str = ""
    period_end: str = ""
    first_amount: float = 0
    first_month: str = ""
    first_due_date: str = ""
    note: str = ""
    # 最低承諾金額（助理 0803 附件一 5.3）
    commit_span_months: int = 0             # 每期期間長度，例 12 個月
    next_amount_rule: str = ""              # same 同第一期 / growth 依比例增減 / manual 逐期調
    growth_pct: float = 0
    carry_over: int = 0                     # 超額是否轉入次期
    achievement_basis: str = ""             # usage 使用金額 / payable 應付金額
    shortfall_action: str = ""              # 期末未達處理方式


class ExpenseActualIn(BaseModel):
    """第三層之一：最低承諾金額的當期實際費用（助理 0803 第六節）。"""
    usage_amount: float = 0
    billing_start: str = ""
    billing_end: str = ""
    description: str = ""
    adjust_amount: float = 0
    adjust_reason: str = ""


class SettlementIn(BaseModel):
    """第三層之二：請款／核銷。一次只對一筆排程＋一張發票，其餘關聯由系統帶。"""
    actual_id: int | None = None
    settle_month: str = ""
    billing_start: str = ""
    billing_end: str = ""
    vendor_name: str = ""
    vendor_tax_id: str = ""
    invoice_date: str = ""
    invoice_no: str = ""
    claim_amount: float = 0
    progress: str = ""
    settler: str = ""
    signoff_no: str = ""
    doc_ref: str = ""
    diff_reason: str = ""
    note: str = ""


class SettlementProgressIn(BaseModel):
    progress: str | None = None
    confirmed: bool | None = None


class ExpenseSectionPatch(BaseModel):
    section_name: str | None = None
    section_amount: float | None = None
    price_method: str | None = None
    periods: int | None = None
    frequency: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    first_amount: float | None = None
    first_month: str | None = None
    first_due_date: str | None = None
    note: str | None = None


class ExpenseSchedulePatch(BaseModel):
    """預覽畫面逐期修正（助理 0803：修正內容要標示為人工調整並保留異動紀錄）。"""
    milestone_name: str | None = None
    custom_name: str | None = None
    percent: float | None = None
    planned_amount: float | None = None
    expense_month: str | None = None
    billing_start: str | None = None
    billing_end: str | None = None
    due_date: str | None = None
    note: str | None = None


class ProjectItemIn(BaseModel):
    item_name: str = Field(min_length=1)
    owner: str = ""
    start_date: str = ""
    end_date: str = ""
    exec_status: str = ""
    sub_total: int = 0
    sub_done: int = 0
    progress: float = 0
    rag: str = ""
    risk_note: str = ""
    decision_needed: str = ""
    support_needed: str = ""
    duration_days: str = ""
    seq: int = 0


class ProjectItemPatch(BaseModel):
    item_name: str | None = Field(default=None, min_length=1)
    owner: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    exec_status: str | None = None
    sub_total: int | None = None
    sub_done: int | None = None
    progress: float | None = None
    rag: str | None = None
    risk_note: str | None = None
    decision_needed: str | None = None
    support_needed: str | None = None
    duration_days: str | None = None
    seq: int | None = None
    status: str | None = None


class SignoffIn(BaseModel):
    signoff_code: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    applicant: str = ""
    amount: float = 0
    status: str = "draft"
    sign_date: str = ""
    case_id: int | None = None
    note: str = ""
    attachment_ref: str = ""


class SignoffPatch(BaseModel):
    signoff_code: str | None = Field(default=None, min_length=1)
    subject: str | None = Field(default=None, min_length=1)
    applicant: str | None = None
    amount: float | None = None
    status: str | None = None
    sign_date: str | None = None
    case_id: int | None = None
    note: str | None = None
    attachment_ref: str | None = None


class PurchaseIn(BaseModel):
    # 留空＝還沒請購、還沒拿到費用編號；store 會自動配一個系統碼，清單顯示「未取號」。
    purchase_code: str = ""
    item_name: str = Field(min_length=1)
    vendor_name: str = ""
    quantity: float = 0
    amount: float = 0
    status: str = "pending"
    case_id: int | None = None
    signoff_id: int | None = None
    note: str = ""


class PurchasePatch(BaseModel):
    purchase_code: str | None = Field(default=None, min_length=1)
    item_name: str | None = Field(default=None, min_length=1)
    vendor_name: str | None = None
    quantity: float | None = None
    amount: float | None = None
    status: str | None = None
    case_id: int | None = None
    signoff_id: int | None = None
    note: str | None = None


class CaseWizardCaseIn(BaseModel):
    case_code: str = ""            # 系統自動配，承辦不必填
    title: str = Field(min_length=1)
    owner: str = ""
    amount: float = 0
    fiscal_year: str = ""
    group_name: str = ""
    budget_type: str = ""
    expense_kind: str = ""
    budget_item: str = ""
    source: str = ""
    description: str = ""


class CaseWizardProjectIn(BaseModel):
    """新案申請的②專案：可直接完整建立 Project（第三次回饋 8.2）——
    涉及請購或合約時系統會在建立後自動排標準 WBS 工作項；不涉及的，
    承辦建完案再到「專案」模組自行建立所需工作項（同一筆持續維護）。"""
    project_name: str = Field(min_length=1)
    level: str = ""                # 公司級/處級/部級
    owner: str = ""                # 預設帶案件負責人，仍可改
    vendor_name: str = ""
    cross_company: str = ""        # 是否為集團/跨子公司合作：是/否
    start_date: str = ""
    end_date: str = ""
    # 助理 0803：涉及請購或合約 → 建立時自動排標準採購流程的工作項（見 case_wizard()）
    involves_procurement: int = 0


class CaseWizardBudgetIn(BaseModel):
    budget_code: str = Field(min_length=1)
    category: str = ""
    unit_name: str = ""
    amount: float = 0
    note: str = ""


class CaseWizardSignoffIn(BaseModel):
    signoff_code: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    applicant: str = ""
    amount: float = 0
    sign_date: str = ""
    note: str = ""


class CaseWizardPurchaseIn(BaseModel):
    purchase_code: str = ""
    item_name: str = Field(min_length=1)
    vendor_name: str = ""
    quantity: float = 0
    amount: float = 0
    note: str = ""


class CaseWizardContractIn(BaseModel):
    contract_code: str = ""
    contract_name: str = Field(min_length=1)
    vendor_name: str = ""
    amount: float | None = 0
    start_date: str = ""
    end_date: str = ""

    @field_validator("amount")
    @classmethod
    def _amount_default(cls, v: float | None) -> float:
        return 0.0 if v is None else v


class CaseWizardPaymentIn(BaseModel):
    payment_month: str = Field(pattern=r"^\d{4}-\d{2}$")
    payment_amount: float
    item: str = ""
    net_amount: float | None = 0
    tax_amount: float | None = 0

    @field_validator("net_amount", "tax_amount")
    @classmethod
    def _amount_default(cls, v: float | None) -> float:
        return 0.0 if v is None else v


class CaseWizardIn(BaseModel):
    """新案申請：單頁四步一次送出——① 案件（必填）② 專案 ③ 合約 ④ 費用，後三步皆可跳過。
    （助理回饋 2026-07-29：預算/簽呈/付款移出申請流程；付款改由付款模組事後建立。）
    budget/signoff/payment 欄位保留給既有匯入流程，UI 不再提供。"""
    case: CaseWizardCaseIn
    project: CaseWizardProjectIn | None = None
    contract: CaseWizardContractIn | None = None
    purchase: CaseWizardPurchaseIn | None = None
    budget: CaseWizardBudgetIn | None = None
    signoff: CaseWizardSignoffIn | None = None
    payment: CaseWizardPaymentIn | None = None

    @model_validator(mode="after")
    def _payment_needs_contract(self) -> "CaseWizardIn":
        if self.payment is not None and self.contract is None:
            raise ValueError("付款步驟需要先填合約（付款要掛在合約下）")
        return self


class ImportBatchIn(BaseModel):
    source_name: str = Field(min_length=1)
    status: str = "created"


class ImportRowsIn(BaseModel):
    rows: list[dict[str, Any]] = Field(min_length=1)


class ConfirmedImportField(BaseModel):
    row_number: int = Field(ge=1)
    target_table: str = Field(min_length=1)
    target_field: str = Field(min_length=1)


class ImportConfirmIn(BaseModel):
    dry_run: bool = True
    target_tables: list[str] = Field(default_factory=lambda: ["cases"], min_length=1)
    confirmed_fields: list[ConfirmedImportField] = Field(default_factory=list)
    accepted_warning_codes: list[str] = Field(default_factory=list)


class DevConsoleRunIn(BaseModel):
    command_id: str = Field(min_length=1)
    dry_run: bool = False


class LoginIn(BaseModel):
    username: str = Field(min_length=1)
    password: str = ""  # 試辦免密碼模式下可留空


class SettingsPatch(BaseModel):
    smtp_host: str | None = None
    smtp_port: str | None = None
    smtp_user: str | None = None
    smtp_from: str | None = None
    smtp_password: str | None = None  # write-only；GET 永不回傳
    email_map: str | None = None
    notify_enabled: str | None = None
    opt_budget_categories: str | None = None
    opt_project_necessity: str | None = None
    opt_project_level: str | None = None
    opt_project_rag: str | None = None
    opt_contract_type: str | None = None
    opt_person_groups: str | None = None
    opt_contract_locations: str | None = None
    opt_wbs_standard_items: str | None = None
    contract_system_url: str | None = None
    pm_system_url: str | None = Field(default=None, max_length=500)
    # 自動備份（2026-11-30）：啟用 1/0、每天幾點（0～23）、保留幾天（1～365）
    auto_backup_enabled: Literal["0", "1"] | None = None
    auto_backup_hour: int | None = Field(default=None, ge=0, le=23)
    auto_backup_keep_days: int | None = Field(default=None, ge=1, le=365)

    @field_validator("auto_backup_hour", "auto_backup_keep_days", "auto_backup_enabled", mode="before")
    @classmethod
    def _blank_is_none(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v


class PmLinkIn(BaseModel):
    pm_code: str = Field(min_length=1, max_length=40)
    project_id: int = Field(ge=1, le=2**31)


class PmImportIn(BaseModel):
    file_b64: str = Field(min_length=1, max_length=21 * 1024 * 1024)
    filename: str = Field(default="", max_length=200)
    links: list[PmLinkIn] = Field(default_factory=list, max_length=3000)
    allow_duplicate: bool = False
    accept_regression: bool = False


class BookImportIn(BaseModel):
    file_b64: str = Field(min_length=1, max_length=21 * 1024 * 1024)
    filename: str = Field(default="", max_length=200)
    allow_duplicate: bool = False
    plan: str = Field(default="", max_length=64)        # 預覽回傳的計畫指紋；確認時要一樣才寫
    skip_dup_budgets: bool = False                       # 系統裡已有同年同名預算的，這次不新增
    accept_total_mismatch: bool = False                  # 表底合計跟逐列加總不一樣，助理確認過


class PmBindIn(BaseModel):
    pm_code: str = Field(min_length=1, max_length=40)
    project_id: int = Field(ge=1, le=2**31)


class UserCreateIn(BaseModel):
    username: str = Field(min_length=1)
    role_code: str = Field(min_length=1)
    display_name: str = ""
    email: str = ""
    password: str = Field(min_length=1)
    group_name: str = ""      # 組長要指派管哪一組；其他角色留空


class UserPatch(BaseModel):
    role_code: str | None = None
    display_name: str | None = None
    email: str | None = None
    disabled: bool | None = None
    password: str | None = None
    group_name: str | None = None


SETTINGS_PUBLIC_KEYS = [
    "smtp_host", "smtp_port", "smtp_user", "smtp_from", "email_map", "notify_enabled",
    "opt_budget_categories", "opt_project_necessity", "opt_project_level", "opt_project_rag",
    "opt_contract_type", "opt_person_groups", "opt_contract_locations",
    "opt_wbs_standard_items", "contract_system_url", "pm_system_url",
    "auto_backup_enabled", "auto_backup_hour", "auto_backup_keep_days",
]

# 主檔選項預設（後台未設定時採用）
OPTION_DEFAULTS = {
    "opt_budget_categories": "基礎建設,工具,資訊安全,電子交易平台,其他",
    "opt_project_necessity": "必要,非必要",
    "opt_project_level": "公司級,處級,部級",
    "opt_project_rag": "如期執行,已完成,未開始,有延遲但不影響,有延遲且可能影響",
    "opt_contract_type": "採購,維護,租賃,軟體授權,服務,其他",
    # 人員歸屬組別：不同單位組織不一樣，所以做成後台可改的選項，不寫死
    "opt_person_groups": "資料庫組,網路組,主機組,專案及流程管理組",
    # 合約地點／機房（助理 0803 給的清單）：機房會增減、也可能改名，同樣做成後台可維護，
    # 不寫死在程式裡——寫死的話多一個機房就要改版
    "opt_contract_locations": "板橋,內湖,敦南,國際大樓,COLO,分公司",
    # 標準採購流程的工作項（助理 0803 附件二＋0807 流程圖，兩份一致）。
    # 助理原話「系統不預先限制工作項名稱，上述僅為建議」，所以放後台可改。
    "opt_wbs_standard_items": ",".join(store.STANDARD_WBS_ITEMS),
}


def _option_list(key: str) -> list[str]:
    raw = store_get_settings([key])[key] or OPTION_DEFAULTS.get(key, "")
    return [x.strip() for x in raw.split(",") if x.strip()]


CSV_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "contracts": [("contract_code", "合約編號"), ("contract_name", "合約名稱"), ("vendor_name", "廠商"), ("contract_type", "合約類型"), ("amount", "金額"), ("status", "狀態"), ("start_date", "起始日"), ("end_date", "到期日"), ("warranty_end_date", "保固到期"), ("maintenance_end_date", "維護到期"), ("relation_type", "與舊約關係"), ("parent_contract_id", "來源合約ID"), ("case_id", "案件ID")],
    "payments": [("item", "核銷項目"), ("settle_no", "核銷編號"), ("ref_no", "參照碼"), ("vendor", "廠商"), ("period", "期別"), ("billing_period", "計費期間"), ("payment_month", "核銷月份"), ("net_amount", "未稅金額"), ("tax_amount", "營業稅"), ("payment_amount", "含稅/核銷金額"), ("approval_level", "簽核層級"), ("settled_by", "核銷者"), ("owner", "窗口"), ("owner_email", "窗口Email"), ("invoice_status", "發票狀態"), ("status", "處理進度"), ("contract_id", "合約ID")],
    "documents": [("file_name", "檔案名稱"), ("document_type", "類型"), ("source_note", "來源說明"), ("status", "狀態"), ("case_id", "案件ID"), ("contract_id", "合約ID")],
    "budgets": [("budget_code", "預算編號"), ("category", "類別"), ("unit_name", "單位"), ("fiscal_year", "年度"), ("amount", "金額"), ("status", "狀態"), ("case_id", "案件ID")],
    "projects": [("project_code", "標號"), ("project_name", "專案名稱"), ("level", "專案分類"), ("necessity", "必要性"), ("vendor_name", "廠商"), ("cross_company", "跨子公司合作"), ("start_date", "開始日"), ("end_date", "結束日"), ("progress_planned", "進度預計%"), ("progress", "進度實際%"), ("rag_status", "燈號"), ("owner", "負責人"), ("source", "來源"), ("status", "狀態"), ("due_date", "預計完成日"), ("case_id", "案件ID")],
    "signoffs": [("signoff_code", "簽呈編號"), ("subject", "主旨"), ("applicant", "申請人"), ("amount", "金額"), ("status", "狀態"), ("sign_date", "簽核日"), ("case_id", "案件ID")],
    "purchases": [("purchase_code", "費用編號"), ("item_name", "費用項目"), ("vendor_name", "廠商"), ("quantity", "數量"), ("amount", "金額"), ("status", "狀態"), ("case_id", "案件ID")],
}

# 後端建置日期／標記（單一來源）：由 /health 回傳，前端徽章拿來跟自己的版本比對。
# 每次改後端就 bump；若前端徽章顯示的後端日期不對，代表 uvicorn 沒重啟。
BACKEND_BUILD = "v0.99.1 · 2026-12-01 · .14 沒外網、沒 Python 3.11 也能裝：跳板機一鍵推送＋複製可攜式 Python"

# 試辦免密碼登入：預設關（測試維持嚴格密碼驗證）；上線試辦的伺服器用環境變數 PILOT_PASSWORDLESS=1 打開。
# 打開後，內建帳號（ap01~ap04/admin）從下拉選單選角色即可登入、不需密碼。僅供 localhost 試辦，勿用於正式環境。
def pilot_passwordless() -> bool:
    return os.getenv("PILOT_PASSWORDLESS", "0") == "1"

AUTH_COOKIE_NAME = "ai_fee_user"
# 誰能做審核決定（核准／退回補件／併案／駁回）：組長、部長、助理都可以（使用者拍板 2026-07-30
# ——助理維持現在就能核）。唯一鐵則是「不能核准自己建立的案件」，所以組長自己送的案
# 由部長或助理來核，不必另外設規則。承辦不在此列。
REVIEWER_ROLES = ("manager_assistant", "group_leader", "department_head")
# 搜尋結果的型別 → 要有哪個模組權限才看得到（對齊前端 SEARCH_NAV 的導向目標）
SEARCH_TYPE_MODULE = {
    "case": "cases-module", "contract": "contracts-module", "payment": "payments-module",
    "document": "data-review", "budget": "budget", "project": "projects",
    "project_item": "projects", "signoff": "signoff", "purchase": "purchases",
}
HANDLER_FORBIDDEN_PREFIXES = ("/api/audit-logs", "/api/import-batches", "/api/dev-console",
                              "/api/settle-schedule",
                              # 2026-11-29：離職交接會把別人的案件／合約整批轉走、跨模組串接會改別人資料的歸戶，承辦不能用
                              "/api/handover", "/api/cross-links", "/api/personnel-workload")  # 承辦不得使用
LOCAL_AUTH_USERS: dict[str, dict[str, Any]] = {
    "ap01": {
        "username": "ap01",
        "role_code": "cio",
        "role_name": "CIO",
        "display_name": "CIO",
        # CIO 極簡：只給「決策總覽」，其他模組連卡片都不顯示（不是灰色，是隱藏）
        "default_module": "cio-overview",
        "allowed_modules": ["cio-overview"],
        "allowed_actions": ["read"],
    },
    "ap02": {
        "username": "ap02",
        "role_code": "manager_assistant",
        "role_name": "主管/助理",
        "display_name": "主管/助理",
        "default_module": "cases-module",
        "allowed_modules": [
            "v2-workbench",  # V2 試用：我的待辦（核銷）
            "v2-fee",        # V2 試用：費用核銷
            "budget",
            "projects",
            "portfolio",
            "signoff",
            "cases-module",
            "data-review",
            "contracts-module",
            "purchases",
            "payments-module",
            "io-center",
            "unit-admin",
            "personnel-admin",
            "data-admin",
            "fee-alloc",
            "name-admin",
        ],
        "allowed_actions": ["read", "edit", "import_preview", "preflight"],
    },
    "ap03": {
        "username": "ap03",
        "role_code": "handler",
        "role_name": "承辦",
        "display_name": "承辦",
        "default_module": "cases-module",
        "allowed_modules": [
            "v2-workbench",  # V2 試用：我的待辦（核銷）
            "v2-fee",        # V2 試用：費用核銷
            "budget", "projects", "signoff", "contracts-module", "portfolio", "cases-module",
            "purchases", "payments-module", "data-review", "data-admin",
        ],
        "allowed_actions": ["read", "edit"],
    },
    # 第二位助理：雙人複核需要「另一位」助理來核，助理自己建的案件不能自己核
    "ap04": {
        "username": "ap04",
        "role_code": "manager_assistant",
        "role_name": "助理B",
        "display_name": "助理B",
        "default_module": "cases-module",
        "allowed_modules": [
            "v2-workbench",  # V2 試用：我的待辦（核銷）
            "v2-fee",        # V2 試用：費用核銷
            "budget",
            "projects",
            "portfolio",
            "signoff",
            "cases-module",
            "data-review",
            "contracts-module",
            "purchases",
            "payments-module",
            "io-center",
            "unit-admin",
            "personnel-admin",
            "data-admin",
            "fee-alloc",
            "name-admin",
        ],
        "allowed_actions": ["read", "edit", "import_preview", "preflight"],
    },
    # 組長（使用者說明 2026-07-30）：組織是 部長 → 組長 → 承辦，助理在中間協助。
    # 組長也是主管，但「很多簽呈其實是組長自己來做」，所以他同時可能是承辦——
    # 因此可見範圍是「本組全部」（含自己送的），不是「只看自己的」，也不是看全公司。
    "ap05": {
        "username": "ap05",
        "role_code": "group_leader",
        "role_name": "組長",
        "display_name": "組長",
        "group_name": "網路組",          # 組長管哪一組；可見範圍＝這一組的案件
        "default_module": "cases-module",
        "allowed_modules": [
            "v2-workbench",  # V2 試用：我的待辦（核銷）
            "v2-fee",        # V2 試用：費用核銷
            "budget", "projects", "portfolio", "signoff", "cases-module", "data-review",
            "contracts-module", "purchases", "payments-module", "data-admin",
        ],
        "allowed_actions": ["read", "edit"],
    },
    # 部長：也是主管，但看全部（不限組別）
    "ap06": {
        "username": "ap06",
        "role_code": "department_head",
        "role_name": "部長",
        "display_name": "部長",
        "default_module": "cases-module",
        "allowed_modules": [
            "v2-workbench",  # V2 試用：我的待辦（核銷）
            "v2-fee",        # V2 試用：費用核銷
            "budget", "projects", "portfolio", "signoff", "cases-module", "data-review",
            "contracts-module", "purchases", "payments-module", "io-center", "data-admin",
        ],
        "allowed_actions": ["read", "edit"],
    },
    # 系統管理員：只進「系統管理」後台（設定/稽核/狀態）。未來改為指定 AD 帳號當 admin。
    "admin": {
        "username": "admin",
        "role_code": "admin",
        "role_name": "系統管理員",
        "display_name": "系統管理員",
        "default_module": "admin-console",
        "allowed_modules": ["admin-console"],
        "allowed_actions": ["read", "edit", "admin"],
    },
}


SESSION_SECRET = os.getenv("SESSION_SECRET") or secrets.token_hex(32)
SESSION_MAX_AGE = int(os.getenv("SESSION_MAX_AGE_SECONDS", "28800"))  # 預設 8 小時後過期


def _sign_session(username: str) -> str:
    payload = f"{username}.{int(time.time())}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session(token: str) -> str | None:
    """驗證簽章 session cookie。回傳可信任的 username，否則 None。
    只認得本服務簽出來、且未過期的 token；偽造或過期一律拒絕。"""
    parts = (token or "").rsplit(".", 2)
    if len(parts) != 3:
        return None
    username, ts, sig = parts
    expected = hmac.new(SESSION_SECRET.encode(), f"{username}.{ts}".encode(), hashlib.sha256).hexdigest()
    # 既有 bug：這裡曾寫死只認 5 個內建帳號，DB 自建帳號（如 admin 建的測試/真人帳號）登入當下
    # 成功、但下一個 API 呼叫就被判定沒登入（因為不在 LOCAL_AUTH_USERS）。改用 get_account 查
    # 內建+DB 帳號都認，帳號管理建的帳號才真的能用。
    if not hmac.compare_digest(sig, expected) or not get_account(username):
        return None
    try:
        age = time.time() - int(ts)
    except ValueError:
        return None
    if age < 0 or age > SESSION_MAX_AGE:
        return None
    return username


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"{salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, hash_hex = stored.split("$", 1)
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(dk.hex(), hash_hex)


def _load_user_password_hashes() -> dict[str, str]:
    """每個帳號密碼由環境變數 {USERNAME}_PASSWORD 提供（例：AP01_PASSWORD），
    啟動時各自加鹽雜湊存記憶體。未設定者無法登入。密碼絕不進原始碼。"""
    hashes: dict[str, str] = {}
    for username in LOCAL_AUTH_USERS:
        pw = os.getenv(f"{username.upper()}_PASSWORD", "")
        if pw:
            hashes[username] = _hash_password(pw)
    return hashes


USER_PASSWORD_HASHES = _load_user_password_hashes()


# 角色範本：由內建帳號自動萃取，供 DB 建立的帳號套用同一套模組/動作權限。
ROLE_TEMPLATES: dict[str, dict[str, Any]] = {}
for _acct in LOCAL_AUTH_USERS.values():
    ROLE_TEMPLATES.setdefault(_acct["role_code"], {
        "role_name": _acct["role_name"],
        "default_module": _acct["default_module"],
        "allowed_modules": list(_acct["allowed_modules"]),
        "allowed_actions": list(_acct["allowed_actions"]),
    })


def get_account(username: str) -> dict[str, Any] | None:
    """解析帳號（內建 or DB 建立）→ 完整權限視圖；找不到回 None。內建帳號永不停用。"""
    if not username:
        return None
    if username in LOCAL_AUTH_USERS:
        return {**LOCAL_AUTH_USERS[username], "disabled": False, "email": "", "builtin": True}
    row = store_get_db_user(username)
    if not row:
        return None
    tmpl = ROLE_TEMPLATES.get(row["role_code"])
    if not tmpl:
        return None
    return {
        "username": row["username"],
        "role_code": row["role_code"],
        "role_name": tmpl["role_name"],
        "display_name": row["display_name"] or row["username"],
        "default_module": tmpl["default_module"],
        "allowed_modules": list(tmpl["allowed_modules"]),
        "allowed_actions": list(tmpl["allowed_actions"]),
        "disabled": bool(row["disabled"]),
        "email": row["email"],
        # 組長管轄的組別（由管理員在後台指派）；非組長角色留空，不影響可見範圍
        "group_name": row["group_name"] if "group_name" in row.keys() else "",
        "builtin": False,
    }


def verify_login(username: str, password: str) -> dict[str, Any] | None:
    """驗證登入。內建帳號用環境變數密碼；DB 帳號用其 password_hash（停用者拒絕）。回帳號視圖或 None。"""
    acct = get_account(username)
    if not acct or acct.get("disabled"):
        return None
    if username in USER_PASSWORD_HASHES:
        return acct if _verify_password(password, USER_PASSWORD_HASHES[username]) else None
    row = store_get_db_user(username)
    if not row or not row["password_hash"] or not _verify_password(password, row["password_hash"]):
        return None
    return acct


def ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def auth_user_payload(username: str) -> dict[str, Any]:
    user = get_account(username)
    if not user or user.get("disabled"):
        raise HTTPException(status_code=401, detail="登入狀態已失效，請重新登入。")
    payload = dict(user)
    payload.pop("builtin", None)
    return payload


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_database()
    auto_backup.start()
    yield
    auto_backup.stop()


async def bind_actor(request: Request) -> None:
    """把已驗證的登入者綁到本請求（async 依賴，確保 contextvar 傳到同步端點）。

    可見範圍三種：承辦＝只看自己負責的；組長＝看本組全部（他自己送的案也在裡面）；
    其餘（部長／助理／CIO／admin）＝看全部。
    """
    username = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, ""))
    set_current_actor(username or "anonymous")
    acct = get_account(username or "") or {}
    role = acct.get("role_code")
    if role == "handler":
        set_owner_scope(username, "owner")
        set_owner_display_name(acct.get("display_name"))
    elif role == "group_leader":
        group = str(acct.get("group_name") or "").strip()
        if group:
            set_owner_scope(group, "group")
            set_owner_display_name(None)
        else:
            # 組長沒設組別（例如後台自建帳號還沒填）→ 退化成「只看自己的」，
            # 不能退回「看全部」：那會讓一個沒設定完的帳號看到全公司的案件。
            set_owner_scope(username, "owner")
            set_owner_display_name(acct.get("display_name"))
    else:
        set_owner_scope(None)
        set_owner_display_name(None)


def create_app() -> FastAPI:
    settings = get_settings()
    web_dir = Path(__file__).resolve().parent / "web"
    app = FastAPI(
        title="Fee Contract Control",
        version="0.2.0-fresh",
        description="Fresh implementation for fee, contract, payment, document, and case tracking.",
        lifespan=lifespan,
        dependencies=[Depends(bind_actor)],
    )
    app.mount("/static", StaticFiles(directory=web_dir), name="static")

    @app.middleware("http")
    async def _auth_gate(request: Request, call_next):
        # 所有 /api/* 都要登入，例外只有 /api/auth/*（登入/登出/查身分）。
        path = request.url.path
        if path.startswith("/api/") and not path.startswith("/api/auth/"):
            username = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, ""))
            if not username:
                return JSONResponse({"detail": "請先登入。"}, status_code=401)
            user = get_account(username)
            if not user or user.get("disabled"):
                return JSONResponse({"detail": "帳號已停用或不存在，請重新登入。"}, status_code=401)
            if user["role_code"] == "handler" and any(path.startswith(p) for p in HANDLER_FORBIDDEN_PREFIXES):
                return JSONResponse({"detail": "權限不足：承辦無權使用此功能。"}, status_code=403)
            if path.startswith("/api/admin/") and user["role_code"] != "admin":
                return JSONResponse({"detail": "權限不足：僅系統管理員可用。"}, status_code=403)
            if request.method in ("POST", "PATCH", "PUT", "DELETE"):
                if "edit" not in user["allowed_actions"]:
                    return JSONResponse({"detail": "權限不足：此帳號僅供檢視。"}, status_code=403)
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    def home() -> FileResponse:
        # index.html 不快取：瀏覽器每次都拿最新 HTML（連帶抓到最新的 ?v= 靜態檔），
        # 徹底避免「後端已更新、使用者卻卡在舊頁面」。靜態檔本身另用 ?v= 破快取。
        return FileResponse(
            web_dir / "index.html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/dev-console", include_in_schema=False)
    def dev_console_home() -> FileResponse:
        return FileResponse(web_dir / "dev-console.html")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": settings.app_name,
            "version": "0.2.0-fresh",
            "build": BACKEND_BUILD,
            "database": {"type": "sqlite", "path": settings.database_path},
            "backup": auto_backup.health(),     # 給監控：上次成功備份時間、最近有沒有失敗
        }

    @app.get("/api/auth/options")
    def auth_options() -> dict[str, Any]:
        # 公開端點：前端登入頁用來決定「下拉選角色 / 是否要密碼」，並取得可選帳號清單。
        # 試辦免密碼模式下，DB 自建帳號（如 admin 建的測試帳號）也一併列出、免密碼登入，
        # 方便切換角色測試；正式機不開 PILOT_PASSWORDLESS，這段不影響安全性。
        accounts = [
            {"username": u, "label": a["role_name"]}
            for u, a in LOCAL_AUTH_USERS.items()
        ]
        # 後台新建的帳號一律列出：原本只有免密碼模式才列，正式（要密碼）模式下新帳號在下拉選不到、等於登不進來（2026-11-29 修）
        if True:
            accounts += [
                {"username": r["username"],
                 "label": f"{r['display_name'] or r['username']}／{ROLE_TEMPLATES.get(r['role_code'], {}).get('role_name', r['role_code'])}"}
                for r in store_list_db_users() if not r["disabled"]
            ]
        return ok({"passwordless": pilot_passwordless(), "accounts": accounts})

    @app.post("/api/auth/login")
    def login(payload: LoginIn, response: Response) -> dict[str, Any]:
        username = payload.username.strip().lower()
        # 試辦免密碼：PILOT_PASSWORDLESS=1 時，內建帳號跟 DB 自建帳號都選了就登入（跳過密碼）；
        # 正式機（8010）不開這個環境變數，一律走正常密碼驗證，不受影響。
        passwordless_ok = pilot_passwordless() and bool(get_account(username))
        if not passwordless_ok and not verify_login(username, payload.password):
            raise HTTPException(status_code=401, detail="帳號或密碼錯誤。")
        response.set_cookie(
            AUTH_COOKIE_NAME,
            _sign_session(username),
            httponly=True,
            samesite="lax",
        )
        return ok(auth_user_payload(username))

    @app.get("/api/auth/me")
    def current_user(request: Request) -> dict[str, Any]:
        username = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, ""))
        if not username:
            raise HTTPException(status_code=401, detail="登入狀態已失效，請重新登入。")
        return ok(auth_user_payload(username))

    @app.post("/api/auth/logout")
    def logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(AUTH_COOKIE_NAME)
        return ok({"logged_out": True})

    @app.get("/api/options")
    def options() -> dict[str, Any]:
        # 給各模組表單的下拉選項（任何登入者可讀），內容由 admin 在後台維護。
        return ok({
            "budget_categories": _option_list("opt_budget_categories"),
            "project_necessity": _option_list("opt_project_necessity"),
            "project_level": _option_list("opt_project_level"),
            "project_rag": _option_list("opt_project_rag"),
            "contract_type": _option_list("opt_contract_type"),
            "person_groups": _option_list("opt_person_groups"),
            "contract_locations": _option_list("opt_contract_locations"),
            "wbs_standard_items": _option_list("opt_wbs_standard_items"),
            # 合約細項不進本系統（使用者拍板 A4：合約都是 PDF，細項在公司合約系統裡），
            # 這裡只存合約編號＋一個「查細項」連結樣板，讓人一鍵跳過去查，不用再輸一次。
            "contract_system_url": store_get_settings(["contract_system_url"])["contract_system_url"],
            # 專案進度系統（Project APP）的連結樣板：{code}＝進度系統的專案編號；空＝不顯示連結
            "pm_system_url": store_get_settings(["pm_system_url"])["pm_system_url"],
        })

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        return ok(dashboard_summary())

    @app.get("/api/reports/monthly-spending")
    def monthly_spending() -> dict[str, Any]:
        return ok(monthly_spending_summary())

    @app.get("/api/reports/manager-focus")
    def manager_focus_report() -> dict[str, Any]:
        # 主管儀表板三張卡：本月新成立、已出事的（合約逾期＋專案延遲）、下月應付
        return ok(manager_focus())

    @app.get("/api/reports/todo-cards")
    def todo_cards_report() -> dict[str, Any]:
        # 待辦事項四張卡：待審核／合約到期／WBS 到期／費用核銷。
        # 資料範圍由 owner scope 收斂（承辦自己、組長本組、部長全部），顯示哪幾張由前端依角色決定。
        return ok(todo_cards())

    @app.get("/api/todo")
    def todo_cases() -> dict[str, Any]:
        return ok(cases_needing_attention())

    @app.get("/api/reports/expiring-contracts")
    def expiring() -> dict[str, Any]:
        return ok(expiring_contracts())

    @app.get("/api/reports/cio-overview")
    def cio_overview_report() -> dict[str, Any]:
        return ok(cio_overview())

    @app.get("/api/reports/cio-changes-since-last-view")
    def cio_changes_report() -> dict[str, Any]:
        # 讀取本身即視為「已讀」，下次查看只顯示這之後的變動（見 store 函式說明）。
        return ok(cio_changes_since_last_view())

    @app.get("/api/reports/unit-budget-vs-actual")
    def unit_budget_vs_actual_report(year: int | None = None) -> dict[str, Any]:
        return ok(unit_budget_vs_actual(year))

    @app.get("/api/reports/vendor-amount-summary")
    def vendor_amount_summary_report() -> dict[str, Any]:
        return ok(vendor_amount_summary())

    @app.get("/api/reports/expense-categories")
    def expense_categories(dimension: str = Query("budget", pattern="^(budget|contract)$")) -> dict[str, Any]:
        # 費用類別分析：dimension=budget 走預算類別、contract 走合約類型，兩種讀法都給
        return ok(store.expense_category_summary(dimension))

    @app.get("/api/reports/cio-overview.xlsx", include_in_schema=False)
    def cio_overview_export_xlsx() -> Response:
        import openpyxl
        from openpyxl.styles import Font

        data = cio_overview()
        wb = openpyxl.Workbook()
        bold = Font(bold=True)

        ws1 = wb.active
        ws1.title = "資金總覽"
        ws1.append(["項目", "數值"])
        ws1["A1"].font = bold
        ws1["B1"].font = bold
        ws1.append(["本月", data["this_month"]])
        ws1.append(["本月應付總額", data["this_month_total"]])
        ws1.append(["下月", data["next_month"]])
        ws1.append(["下月應付總額", data["next_month_total"]])
        ws1.append(["要準備的資金（尚未結案）", data["funds_to_prepare"]])
        ws1.append(["下月預算外金額", data["unplanned_next_month"]])
        ws1.append(["下月超支案件數", data["overspent_count"]])

        ws2 = wb.create_sheet("未來六個月現金流預測")
        ws2.append(["月份", "應付總額"])
        for c in ("A1", "B1"):
            ws2[c].font = bold
        for f in data["forecast"]:
            ws2.append([f["month"], f["total"]])

        ws3 = wb.create_sheet("下月要出的款明細")
        headers = ["案件編號", "案件名稱", "負責人", "合約編號", "核銷月份", "金額", "狀態", "預算外", "超支"]
        ws3.append(headers)
        for c in range(1, len(headers) + 1):
            ws3.cell(row=1, column=c).font = bold
        for r in data["upcoming_next_month"]:
            ws3.append([
                r["case_code"], r["case_title"], r.get("owner", ""), r.get("contract_code", ""),
                r["payment_month"], r["payment_amount"], r["status"],
                "是" if r["unplanned"] else "否", "是" if r["overspent"] else "否",
            ])

        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=cio-overview.xlsx"},
        )

    @app.get("/api/reports/reminders")
    def reminders() -> dict[str, Any]:
        return ok(overdue_reminders())

    @app.get("/api/reports/orphan-payments")
    def orphan_payments_report() -> dict[str, Any]:
        return ok(orphan_payments())

    @app.get("/api/reports/pending-approvals")
    def pending_approvals_report() -> dict[str, Any]:
        return ok(pending_approvals())

    @app.post("/api/reports/reminders/notify")
    def reminders_notify() -> dict[str, Any]:
        return ok(send_digests())

    # ---- 系統管理後台（僅 admin，中介層已擋非 admin）----
    def _settings_view() -> dict[str, Any]:
        vals = store_get_settings(SETTINGS_PUBLIC_KEYS)
        vals["smtp_password_set"] = bool(store_get_settings(["smtp_password"])["smtp_password"])
        vals["allow_db_reset"] = get_settings().allow_db_reset
        cfg = auto_backup.config()      # 沒設過的帶預設值，順便給上次備份結果與位置（唯讀）
        vals["auto_backup_enabled"] = "1" if cfg["enabled"] else "0"
        vals["auto_backup_hour"] = str(cfg["hour"])
        vals["auto_backup_keep_days"] = str(cfg["keep_days"])
        vals["auto_backup_status"] = {k: cfg[k] for k in ("last_at", "last_file", "last_error", "dir", "running")}
        return vals

    @app.get("/api/admin/settings")
    def admin_get_settings() -> dict[str, Any]:
        return ok(_settings_view())

    @app.patch("/api/admin/settings")
    def admin_patch_settings(payload: SettingsPatch) -> dict[str, Any]:
        data = payload.model_dump(exclude_unset=True)
        for k in ("auto_backup_hour", "auto_backup_keep_days", "auto_backup_enabled"):
            if k in data and data[k] is None:
                data.pop(k)                 # 空白＝不改，不要把設定清成空的
        if data.get("smtp_password") == "":
            data.pop("smtp_password")  # 空＝不動密碼（避免誤清）
        url = (data.get("pm_system_url") or "").strip()
        if "pm_system_url" in data:
            # 只收 http/https 而且要有主機名，擋 javascript: 之類被拿來當連結
            from urllib.parse import urlparse
            u = urlparse(url) if url else None
            if url and (u.scheme.lower() not in ("http", "https") or not u.netloc
                        or re.search(r"[\s\"'<>]", url)):
                raise HTTPException(status_code=422, detail="專案進度系統網址要用 http:// 或 https:// 開頭、要有主機名稱，不能有空白或引號。")
            data["pm_system_url"] = url
        store_set_settings(data)
        return ok(_settings_view())

    @app.post("/api/admin/settings/test-email")
    def admin_test_email(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return ok(send_test(str(payload.get("to", "")).strip()))
        except OSError as exc:
            raise HTTPException(status_code=502, detail=f"寄信失敗：{exc}") from exc

    @app.post("/api/admin/backup-now")
    def admin_backup_now() -> dict[str, Any]:
        r = auto_backup.run_backup()
        if r.get("busy"):
            raise HTTPException(status_code=409, detail=r["error"])
        if not r["ok"]:
            raise HTTPException(status_code=500, detail=f"備份失敗：{r['error']}")
        r["status"] = {k: v for k, v in auto_backup.config().items()
                       if k in ("last_at", "last_file", "last_error", "dir", "running")}
        return ok(r)

    @app.get("/api/admin/backup", include_in_schema=False)
    def admin_backup() -> FileResponse:
        import tempfile

        dest = str(Path(tempfile.gettempdir()) / "cl_fee_backup.db")
        backup_database(dest)
        return FileResponse(dest, filename="cl_fee_backup.db", media_type="application/octet-stream")

    # 整個資料庫重置（測試用危險鈕）：預設關閉，要開要在 .env 設 ALLOW_DB_RESET=1。
    # 會自動先備份到 data/reset_backups/ 才清空，清空前後都不用重啟服務。
    @app.post("/api/admin/db-reset", include_in_schema=False)
    def admin_db_reset() -> dict[str, Any]:
        if not get_settings().allow_db_reset:
            raise HTTPException(status_code=403, detail="資料庫重置功能未開啟（.env 設 ALLOW_DB_RESET=1 才能用）。")
        return ok(reset_database())

    # 清空業務資料（單機各自使用，保留部門/人員/帳號/設定）：不需要 .env 開關，
    # 靠打字「ClearALL」（大小寫一致）當確認閘門；/api/admin/ 底下的路徑本來就限 admin 角色。
    @app.post("/api/admin/clear-all")
    def admin_clear_all(payload: ClearAllIn) -> dict[str, Any]:
        try:
            return ok(store.clear_business_data(payload.confirm))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- 帳號與權限管理（內建帳號唯讀，DB 帳號可增/改/停用/刪）----
    @app.get("/api/admin/users")
    def admin_list_users() -> dict[str, Any]:
        builtin = [
            {"username": u, "role_code": a["role_code"], "role_name": a["role_name"],
             "display_name": a["display_name"], "email": "", "disabled": False,
             "group_name": a.get("group_name", ""), "builtin": True}
            for u, a in LOCAL_AUTH_USERS.items()
        ]
        db = [
            {"username": r["username"], "role_code": r["role_code"],
             "role_name": ROLE_TEMPLATES.get(r["role_code"], {}).get("role_name", r["role_code"]),
             "display_name": r["display_name"], "email": r["email"],
             "disabled": bool(r["disabled"]),
             "group_name": r["group_name"] if "group_name" in r.keys() else "", "builtin": False}
            for r in store_list_db_users()
        ]
        roles = [{"code": k, "name": v["role_name"]} for k, v in ROLE_TEMPLATES.items()]
        # 組別選項給後台指派組長用（跟人員主檔同一份可維護清單）
        return ok({"users": builtin + db, "roles": roles, "groups": _option_list("opt_person_groups")})

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(payload: UserCreateIn) -> dict[str, Any]:
        username = payload.username.strip().lower()
        if username in LOCAL_AUTH_USERS:
            raise HTTPException(status_code=409, detail="帳號與內建帳號名稱衝突。")
        if payload.role_code not in ROLE_TEMPLATES:
            raise HTTPException(status_code=422, detail="角色不存在。")
        try:
            store_create_db_user(username, payload.role_code, payload.display_name, payload.email,
                                 _hash_password(payload.password), payload.group_name)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return ok({"username": username})

    @app.patch("/api/admin/users/{username}")
    def admin_update_user(username: str, payload: UserPatch) -> dict[str, Any]:
        if username in LOCAL_AUTH_USERS:
            raise HTTPException(status_code=403, detail="內建帳號不可修改。")
        data = payload.model_dump(exclude_unset=True)
        if "role_code" in data and data["role_code"] not in ROLE_TEMPLATES:
            raise HTTPException(status_code=422, detail="角色不存在。")
        if "password" in data:
            pw = data.pop("password")
            if pw:
                data["password_hash"] = _hash_password(pw)
        if "disabled" in data:
            data["disabled"] = 1 if data["disabled"] else 0
        try:
            store_update_db_user(username, data)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return ok({"username": username})

    @app.delete("/api/admin/users/{username}", status_code=204)
    def admin_delete_user(username: str) -> None:
        if username in LOCAL_AUTH_USERS:
            raise HTTPException(status_code=403, detail="內建帳號不可刪除。")
        try:
            store_delete_db_user(username)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def _require_admin(request: Request) -> dict[str, Any]:
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") != "admin" or who.get("disabled"):
            raise HTTPException(status_code=403, detail="只有系統管理員可以使用維運指令。")
        return who

    # 2026-11-30：維運指令會列出／執行伺服器上的腳本，狀態與執行（含試跑）都只限系統管理員；
    # 正式環境（APP_ENV=production，Red Hat 安裝程式預設）不能真正執行，只能試跑。
    @app.get("/api/dev-console/status")
    def dev_console_status(request: Request) -> dict[str, Any]:
        _require_admin(request)
        return ok(console_status())

    @app.post("/api/dev-console/run")
    def dev_console_run(payload: DevConsoleRunIn, request: Request) -> dict[str, Any]:
        _require_admin(request)
        if not payload.dry_run and get_settings().app_env == "production":
            raise HTTPException(status_code=403, detail="正式環境不能從網頁執行維運指令；請在主機上由系統管理員執行。")
        try:
            return ok(run_console_command(payload.command_id, payload.dry_run))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown control panel command.") from exc
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail=f"Command timed out after {exc.timeout} seconds.") from exc

    # 測試種子資料（demo）：掛在 /api/dev-console 底下 → 承辦被既有前綴擋、CIO 唯讀擋，只有主管/助理可用。
    @app.get("/api/dev-console/demo-data/status")
    def demo_data_status() -> dict[str, Any]:
        return ok(demo_counts())

    @app.post("/api/dev-console/demo-data/load")
    def demo_data_load() -> dict[str, Any]:
        return ok(load_demo_data())

    @app.post("/api/dev-console/demo-data/clear")
    def demo_data_clear() -> dict[str, Any]:
        return ok(clear_demo_data())

    # AI 自測資料（跟示範資料不同批）：AI 自測（cl-fee-selftest）過程建的資料，數量不定、
    # 跨全部模組，一律用 AITEST- 前綴（見 seed_data.TEST_DATA_PREFIXES）。同樣掛 dev-console，
    # 承辦被既有前綴擋、CIO 唯讀擋，只有主管/助理可用。
    @app.get("/api/dev-console/test-data/status")
    def test_data_status() -> dict[str, Any]:
        return ok(test_data_counts())

    @app.post("/api/dev-console/test-data/clear")
    def test_data_clear() -> dict[str, Any]:
        return ok(clear_test_data())

    # Step 3 舊資料補號：只補缺號、冪等；掛 dev-console（承辦擋、CIO 唯讀擋）。
    @app.get("/api/dev-console/backfill/status")
    def backfill_numbers_status() -> dict[str, Any]:
        return ok(backfill_status())

    @app.post("/api/dev-console/backfill/run")
    def backfill_numbers_run() -> dict[str, Any]:
        return ok(backfill_all_numbers())

    # 編號規則清理（主管 2026-08-03：系統配的號只能英數）。先看 plan 再按 run，
    # 換號是對外可見的事，不能按下去才知道動到哪幾件。
    @app.get("/api/dev-console/case-codes/plan")
    def case_codes_plan() -> dict[str, Any]:
        return ok(case_code_cleanup_plan())

    @app.post("/api/dev-console/case-codes/fix")
    def case_codes_fix() -> dict[str, Any]:
        return ok(backfill_case_codes())

    @app.post("/api/dev-console/contract-codes/fix")
    def contract_codes_fix() -> dict[str, Any]:
        # 合約系統識別碼是這次(0803)才加的欄位，既有合約都是空的 → 補發。
        # 只補沒有的、先主約後增購，重跑不會換號。
        return ok(store.backfill_contract_system_codes())

    @app.get("/api/audit-logs")
    def audit_logs(
        limit: int = Query(100, ge=1, le=500),
        table_name: str | None = None,
        row_id: int | None = None,
        action: str | None = None,
    ) -> dict[str, Any]:
        return ok(
            list_audit_logs(
                limit=limit,
                table_name=table_name,
                row_id=row_id,
                action=action,
            )
        )

    @app.post("/api/import-batches", status_code=201)
    def create_import_batch_endpoint(payload: ImportBatchIn) -> dict[str, Any]:
        try:
            return ok(create_import_batch(payload.source_name, payload.status))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/import-batches")
    def import_batches(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        return ok(list_import_batches(limit))

    @app.get("/api/import-batches/{batch_id}")
    def import_batch(batch_id: int) -> dict[str, Any]:
        try:
            return ok(get_import_batch(batch_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/import-batches/{batch_id}/rows", status_code=201)
    def stage_import_batch_rows(batch_id: int, payload: ImportRowsIn) -> dict[str, Any]:
        try:
            return ok(stage_import_rows(batch_id, payload.rows))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/import-batches/{batch_id}/rows")
    def import_batch_rows(
        batch_id: int,
        limit: int = Query(500, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            return ok(list_import_rows(batch_id, limit))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/import-batches/{batch_id}/mapping-preview")
    def import_batch_mapping_preview(batch_id: int) -> dict[str, Any]:
        try:
            return ok(preview_import_mapping(batch_id))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/import-batches/{batch_id}/confirm-preflight")
    def preflight_import_confirm(batch_id: int, payload: ImportConfirmIn) -> dict[str, Any]:
        if payload.target_tables != ["cases"]:
            raise HTTPException(status_code=400, detail='Only target_tables=["cases"] is supported.')
        try:
            return ok(
                preflight_import_batch_confirm(
                    batch_id,
                    [field.model_dump() for field in payload.confirmed_fields],
                    payload.accepted_warning_codes,
                )
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/import-batches/{batch_id}/confirm")
    def confirm_import_batch(batch_id: int, payload: ImportConfirmIn) -> dict[str, Any]:
        # dry_run=true → 試算計畫；dry_run=false → 正式寫入（帶交易/冪等/來源舉證/稽核閘門）。
        if payload.target_tables != ["cases"]:
            raise HTTPException(status_code=400, detail='Only target_tables=["cases"] is supported.')
        fields = [field.model_dump() for field in payload.confirmed_fields]
        try:
            if payload.dry_run:
                return ok(confirm_import_batch_cases_dry_run(batch_id, fields))
            return ok(confirm_import_batch_cases_write(batch_id, fields))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/import-mapping-draft")
    def import_mapping_draft() -> dict[str, Any]:
        return ok(mapping_draft_catalog())

    @app.post("/api/cases", status_code=201)
    def create_case(payload: CaseIn) -> dict[str, Any]:
        if payload.status == "approved":
            raise HTTPException(status_code=422, detail="案件需經雙人複核核准，不能直接建立為『已核准』。")
        return handle_create("cases", payload.model_dump())

    @app.post("/api/case-wizard", status_code=201)
    def case_wizard(payload: CaseWizardIn) -> dict[str, Any]:
        # 單一交易：任一步驟寫入失敗（含案號/合約號撞號），前面已建的一併回滾，什麼都不留下。
        try:
            result = create_case_wizard(
                case=payload.case.model_dump(),
                budget=payload.budget.model_dump() if payload.budget else None,
                signoff=payload.signoff.model_dump() if payload.signoff else None,
                purchase=payload.purchase.model_dump() if payload.purchase else None,
                contract=payload.contract.model_dump() if payload.contract else None,
                payment=payload.payment.model_dump() if payload.payment else None,
                project=payload.project.model_dump() if payload.project else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=422, detail=_friendly_wizard_integrity_error(exc, payload)) from exc
        # 助理 0803：涉及請購或合約 → 建立後自動排標準採購流程的工作項（第三次回饋 8.2/8.3）。
        # 跟 create_project 同一個做法：先建 project 主檔（含在上面的單一交易），
        # 標準 WBS 用另一條連線補排——這條連線必須等上面的交易 commit 完才看得到剛建的 project。
        if result.get("project") and int((payload.project.involves_procurement if payload.project else 0) or 0) == 1:
            applied = store.apply_standard_wbs(result["project"]["id"], result["project"]["owner"])
            result["project"]["standard_wbs"] = applied
        return ok(result)

    @app.get("/api/cases")
    def cases(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("cases", limit))

    @app.get("/api/cases/progress")
    def cases_progress() -> dict[str, Any]:
        # 線性進度圖＋處理優先矩陣：系統自動推導、唯讀
        return ok(case_progress_overview())

    @app.get("/api/cases.csv", include_in_schema=False)
    def export_cases_csv() -> Response:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["案件編號", "案件名稱", "狀態", "金額", "負責人", "風險", "備註", "下一步"])
        for r in list_rows("cases", 500):
            writer.writerow([
                r.get("case_code", ""), r.get("title", ""), r.get("status", ""),
                r.get("amount", 0), r.get("owner", ""), r.get("risk_level", ""),
                r.get("note", ""), r.get("next_step", ""),
            ])
        return Response(
            content="﻿" + buf.getvalue(),  # BOM 讓 Excel 正確辨識 UTF-8
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=cases.csv"},
        )

    @app.patch("/api/cases/{case_id}")
    def update_case(case_id: int, payload: CasePatch) -> dict[str, Any]:
        if payload.status == "approved":
            raise HTTPException(status_code=422, detail="案件需經雙人複核核准，不能直接改為『已核准』。")
        return handle_change("cases", case_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/cases/{case_id}/submit")
    def submit_case_endpoint(case_id: int) -> dict[str, Any]:
        try:
            return ok(submit_case(case_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/approve")
    def approve_case_endpoint(case_id: int, request: Request) -> dict[str, Any]:
        approver = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        if (get_account(approver) or {}).get("role_code") not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="只有組長／部長／助理能複核核准案件。")
        try:
            return ok(approve_case(case_id, approver))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/cancel-review")
    def cancel_case_review_endpoint(case_id: int, request: Request) -> dict[str, Any]:
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        role = (get_account(actor) or {}).get("role_code")
        try:
            return ok(cancel_case_review(case_id, actor, role))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ── 批次審核／批次狀態動作 ──
    # 第一次上線會有幾十筆匯入資料要一起處理，逐筆點按不現實。
    # 刻意不做成單一交易：一筆失敗（最常見的是「不能核准自己建立的案件」）不該讓其他
    # 幾十筆一起回滾。改成逐筆處理並回報每一筆結果，讓使用者看得到哪幾筆沒過、為什麼。
    _BATCH_ACTIONS = ("submit", "approve", "return", "reject", "start", "pause", "resume", "close", "cancel", "reopen")

    # 路徑刻意不用 /api/cases/batch/{action}：那會被前面註冊的 /api/cases/{case_id}/submit
    # 之類的路由先吃掉（"batch" 被當成 case_id，回 422 說無法解析成整數）。
    # 靠註冊順序來避開太脆弱——後人搬動一個端點就會再撞一次，所以換成獨立前綴。
    @app.post("/api/case-batch/{action}")
    def batch_case_action(action: str, payload: BatchCaseIn, request: Request) -> dict[str, Any]:
        if action not in _BATCH_ACTIONS:
            raise HTTPException(status_code=404, detail=f"沒有這個批次動作：{action}")
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        role = (get_account(actor) or {}).get("role_code")
        if action in ("approve", "return", "reject") and role not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="批次審核限組長／部長／助理。")
        if action in ("cancel", "reopen") and role not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="批次取消／重開限組長／部長／助理。")

        done, failed = [], []
        for cid in payload.ids:
            try:
                if action == "submit":
                    submit_case(cid)
                elif action == "approve":
                    approve_case(cid, actor)
                elif action == "return":
                    store.return_case(cid, actor, payload.reason)
                elif action == "reject":
                    store.reject_case(cid, actor, payload.reason)
                else:
                    store.change_case_status(cid, action, actor, payload.reason)
                done.append(cid)
            except (LookupError, ValueError, RuntimeError, PermissionError) as exc:
                failed.append({"id": cid, "reason": str(exc)})
        return ok({"done": done, "done_count": len(done),
                   "failed": failed, "failed_count": len(failed)})

    # ── 需求書 §4 核准之後的生命週期：進行中／暫停／結案／取消／重開 ──
    # 誰能推進：執行類（開始/暫停/復工/結案）承辦對自己的案就能做（他在執行）；
    # 決策類（取消／重開已結案）限組長/部長/助理——撤案與翻案是主管的事。
    # （需求書只規定了狀態與「重開要記錄什麼」，沒寫誰能按，這條分工是本系統的設計。）
    @app.post("/api/cases/{case_id}/status/{action}")
    def change_case_status_endpoint(case_id: int, action: str, payload: ReviewDecisionIn,
                                    request: Request) -> dict[str, Any]:
        if action not in store.CASE_ACTIONS:
            raise HTTPException(status_code=404, detail=f"沒有這個狀態動作：{action}")
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        role = (get_account(actor) or {}).get("role_code")
        if action in ("cancel", "reopen") and role not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="取消案件與重新開啟已結案，限組長／部長／助理。")
        try:
            return ok(store.change_case_status(case_id, action, actor, payload.reason))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ── 需求書 §4：核准以外的三條審核路徑（都不刪資料）──
    @app.post("/api/cases/{case_id}/return")
    def return_case_endpoint(case_id: int, payload: ReviewDecisionIn, request: Request) -> dict[str, Any]:
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        if (get_account(actor) or {}).get("role_code") not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="只有組長／部長／助理能退回補件。")
        try:
            return ok(store.return_case(case_id, actor, payload.reason))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/reject")
    def reject_case_endpoint(case_id: int, payload: ReviewDecisionIn, request: Request) -> dict[str, Any]:
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        if (get_account(actor) or {}).get("role_code") not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="只有組長／部長／助理能駁回案件申請。")
        try:
            return ok(store.reject_case(case_id, actor, payload.reason))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/merge")
    def merge_case_endpoint(case_id: int, payload: MergeCaseIn, request: Request) -> dict[str, Any]:
        actor = _verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or ""
        if (get_account(actor) or {}).get("role_code") not in REVIEWER_ROLES:
            raise HTTPException(status_code=403, detail="只有組長／部長／助理能把申請併入既有案件。")
        try:
            return ok(store.merge_case_into(case_id, payload.target_case_id, actor, payload.reason))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/disable")
    def disable_case(case_id: int) -> dict[str, Any]:
        return handle_disable("cases", case_id)

    @app.delete("/api/cases/{case_id}", status_code=204)
    def delete_case(case_id: int) -> None:
        handle_delete("cases", case_id)

    @app.get("/api/cases/{case_id}/360")
    def case_detail(case_id: int) -> dict[str, Any]:
        try:
            return ok(case_360(case_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/vendors")
    def all_vendors() -> dict[str, Any]:
        # 全域廠商建議清單。新案申請當下還沒有 case_id，只靠「同案用過的廠商」等於清單是空的，
        # 使用者只能自由打字——那正是同一家被打成好幾種寫法的來源（使用者 2026-08-28 指出）。
        return ok(store.list_all_vendors())

    @app.get("/api/cases/{case_id}/vendors")
    def case_vendors(case_id: int) -> dict[str, Any]:
        # 助理第三次回饋 §6：同一 Case 已填過的廠商，其他模組要能選既有的，不強制覆寫——
        # 所以只回清單供前端當 datalist 建議選項，不自動決定要用哪一筆。
        return ok(store.list_case_vendors(case_id))

    @app.post("/api/contracts", status_code=201)
    def create_contract(payload: ContractIn) -> dict[str, Any]:
        return handle_create("contracts", payload.model_dump())

    @app.get("/api/contracts")
    def contracts(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("contracts", limit))

    @app.patch("/api/contracts/{contract_id}")
    def update_contract(contract_id: int, payload: ContractPatch) -> dict[str, Any]:
        return handle_change("contracts", contract_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/contracts/{contract_id}/disable")
    def disable_contract(contract_id: int) -> dict[str, Any]:
        return handle_disable("contracts", contract_id)

    @app.delete("/api/contracts/{contract_id}", status_code=204)
    def delete_contract(contract_id: int) -> None:
        handle_delete("contracts", contract_id)

    # ── §10 合約費用調整（原始案例：機櫃電力費調價）：留歷史，不蓋掉原金額 ──
    @app.get("/api/contracts/{contract_id}/adjustments")
    def list_adjustments(contract_id: int) -> dict[str, Any]:
        return ok(store.contract_adjustment_summary(contract_id))

    @app.post("/api/contracts/{contract_id}/adjustments", status_code=201)
    def add_adjustment(contract_id: int, payload: AdjustmentIn) -> dict[str, Any]:
        try:
            store.add_contract_adjustment(
                contract_id, payload.new_amount, effective_date=payload.effective_date,
                reason=payload.reason, note=payload.note)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return list_adjustments(contract_id)

    @app.get("/api/cases/{case_id}/addon-options")
    def contract_addon_options(case_id: int) -> dict[str, Any]:
        # 增購／附屬能不能建、原合約要不要選（助理 0803）：
        # 同案 0 份合約→停用、1 份→自動帶入、2 份以上→必選。判斷只留在後端一份。
        return ok(store.contract_addon_options(case_id))

    @app.get("/api/contracts/{contract_id}/lineage")
    def contract_lineage(contract_id: int) -> dict[str, Any]:
        # 續約/增購/整併鏈：本約一路往上追的舊約（由近而遠），主管看得出這份約續幾年了
        return ok({"lineage": store.contract_lineage(contract_id)})

    # ── §8 預計付款排程（Payment Schedule）：與實際核銷(payments)分離的預計付款層 ──
    @app.get("/api/contracts/{contract_id}/payment-schedules")
    def list_schedules(contract_id: int) -> dict[str, Any]:
        return ok({
            "schedules": store.list_payment_schedules(contract_id),
            "summary": store.contract_payment_summary(contract_id),
            "locked": store.contract_has_linked_payment(contract_id),  # 已有核銷回填→不准整個重產
        })

    @app.post("/api/contracts/{contract_id}/payment-schedules/generate", status_code=201)
    def gen_schedules(contract_id: int, payload: ScheduleGenerateIn) -> dict[str, Any]:
        try:
            if payload.clear:
                store.clear_payment_schedules(contract_id)
            spec = payload.percents if payload.method == "milestone" else payload.count
            store.generate_payment_schedules(
                contract_id, payload.method, spec,
                remainder_on=payload.remainder_on, start_month=payload.start_month,
                frequency=payload.frequency, base_amount=payload.base_amount,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return list_schedules(contract_id)

    @app.post("/api/payment-schedules", status_code=201)
    def add_schedule(payload: ScheduleRowIn) -> dict[str, Any]:
        # 手動加一列（訂金/加扣款等特殊款項）
        return handle_create("payment_schedules", payload.model_dump(exclude_unset=True))

    @app.patch("/api/payment-schedules/{schedule_id}")
    def patch_schedule(schedule_id: int, payload: ScheduleRowPatch) -> dict[str, Any]:
        return handle_change("payment_schedules", schedule_id, payload.model_dump(exclude_unset=True))

    @app.delete("/api/payment-schedules/{schedule_id}", status_code=204)
    def del_schedule(schedule_id: int) -> None:
        handle_delete("payment_schedules", schedule_id)

    @app.post("/api/settle-schedule/{schedule_id}", status_code=201)
    def settle_schedule(schedule_id: int, payload: SettleIn) -> dict[str, Any]:
        # 標某期「已付」＝建一筆實際核銷(payments, status=closed)回指該排程，並把排程標 paid。
        # 僅主管/助理可用（承辦被 HANDLER_FORBIDDEN_PREFIXES 擋）。
        sched = store.fetch_one("payment_schedules", schedule_id)
        if sched is None:
            raise HTTPException(status_code=404, detail="找不到這期排程。")
        amount = payload.amount if payload.amount is not None else float(sched["planned_amount"] or 0)
        month = payload.payment_month or (sched.get("due_date") or "")
        pay = store.insert_row("payments", {
            "contract_id": sched["contract_id"], "payment_month": month,
            "payment_amount": amount, "status": "closed", "payment_schedule_id": schedule_id,
        })
        store.update_row("payment_schedules", schedule_id, {"status": "paid"})
        return ok({"payment": pay, "summary": store.contract_payment_summary(sched["contract_id"])})

    @app.post("/api/payments", status_code=201)
    def create_payment(payload: PaymentIn) -> dict[str, Any]:
        return handle_create("payments", payload.model_dump())

    @app.get("/api/payments")
    def payments(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("payments", limit))

    @app.patch("/api/payments/{payment_id}")
    def update_payment(payment_id: int, payload: PaymentPatch) -> dict[str, Any]:
        return handle_change("payments", payment_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/payments/{payment_id}/disable")
    def disable_payment(payment_id: int) -> dict[str, Any]:
        return handle_disable("payments", payment_id)

    @app.delete("/api/payments/{payment_id}", status_code=204)
    def delete_payment(payment_id: int) -> None:
        handle_delete("payments", payment_id)

    @app.post("/api/documents", status_code=201)
    def create_document(payload: DocumentIn) -> dict[str, Any]:
        return handle_create("documents", payload.model_dump())

    @app.get("/api/documents")
    def documents(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("documents", limit))

    @app.patch("/api/documents/{document_id}")
    def update_document(document_id: int, payload: DocumentPatch) -> dict[str, Any]:
        return handle_change("documents", document_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/documents/{document_id}/disable")
    def disable_document(document_id: int) -> dict[str, Any]:
        return handle_disable("documents", document_id)

    @app.delete("/api/documents/{document_id}", status_code=204)
    def delete_document(document_id: int) -> None:
        handle_delete("documents", document_id)

    # ---- 預算 budgets ----
    @app.post("/api/budgets", status_code=201)
    def create_budget(payload: BudgetIn) -> dict[str, Any]:
        return handle_create("budgets", payload.model_dump())

    @app.get("/api/budgets")
    def budgets(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("budgets", limit))

    @app.get("/api/budgets/{budget_id}/annual")
    def budget_annual(budget_id: int) -> dict[str, Any]:
        # L3 年度費用比較（唯讀衍生）
        try:
            return ok(budget_annual_comparison(budget_id))
        except LookupError:
            raise HTTPException(status_code=404, detail="預算項目不存在")

    @app.put("/api/budgets/{budget_id}/annual-note")
    def budget_annual_note(budget_id: int, payload: BudgetYearNoteIn) -> dict[str, Any]:
        # 主管/助理寫每年備註
        try:
            return ok(set_budget_year_note(budget_id, payload.fiscal_year, payload.note))
        except LookupError:
            raise HTTPException(status_code=404, detail="預算項目不存在")

    @app.put("/api/budgets/{budget_id}/periods")
    def budget_periods_save(budget_id: int, payload: BudgetPeriodsIn) -> dict[str, Any]:
        # 承辦編輯：整批取代年度費用明細
        try:
            return ok(set_budget_periods(budget_id, [r.model_dump() for r in payload.periods]))
        except LookupError:
            raise HTTPException(status_code=404, detail="預算項目不存在")

    @app.patch("/api/budgets/{budget_id}")
    def update_budget(budget_id: int, payload: BudgetPatch) -> dict[str, Any]:
        return handle_change("budgets", budget_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/budgets/{budget_id}/disable")
    def disable_budget(budget_id: int) -> dict[str, Any]:
        return handle_disable("budgets", budget_id)

    @app.delete("/api/budgets/{budget_id}", status_code=204)
    def delete_budget(budget_id: int) -> None:
        handle_delete("budgets", budget_id)

    # ---- 預算共同費用分攤（查詢呈現）----
    @app.get("/api/budgets/{budget_id}/allocations")
    def budget_allocations(budget_id: int) -> dict[str, Any]:
        # 以費用項目看：這筆共用費用攤給哪些單位、各多少
        return ok(list_budget_allocations(budget_id))

    @app.patch("/api/budget-allocations/{alloc_id}")
    def patch_budget_allocation(alloc_id: int, payload: BudgetAllocationPatch) -> dict[str, Any]:
        # 人工微調單一單位的分攤（談定的分攤常常不是純比例）。給金額或比例其中一個，
        # 另一個系統跟著算；改完分攤方法會鎖回「固定金額」，免得下次重算把人工結果洗掉。
        try:
            return ok(store.update_budget_allocation(alloc_id, payload.amount, payload.share_pct))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這筆分攤。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/budgets/{budget_id}/allocation-check")
    def budget_allocation_check(budget_id: int) -> dict[str, Any]:
        # 分攤合計 vs 費用項目金額，對不上直接講差多少
        try:
            return ok(store.budget_allocation_check(budget_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這筆費用項目。") from exc

    @app.get("/api/budget-units")
    def budget_units(unit_code: str | None = Query(None)) -> dict[str, Any]:
        # 以單位看：各單位在所有項目的分攤合計；帶 unit_code 則回該單位的每筆明細
        return ok(budget_unit_rollup(unit_code))

    # ---- 單位管理 Step 1：撞名偵測（唯讀待確認清單）----
    @app.get("/api/unit-conflicts")
    def get_unit_conflicts() -> dict[str, Any]:
        # 掃描目前資料，挑出「同代號多名 / 同名多代號」給使用者裁決
        return ok(unit_conflicts())

    # ---- 單位管理 Step 2：合併 / 分開 / 主檔（單位主檔＋別名對照，非破壞式）----
    def _require_unit_editor(request: Request) -> dict[str, Any]:
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可裁決單位合併。")
        return who

    @app.get("/api/unit-master")
    def get_unit_master() -> dict[str, Any]:
        return ok(list_unit_master())

    @app.post("/api/unit-master", status_code=201)
    def post_unit_master(payload: UnitCreateIn, request: Request) -> dict[str, Any]:
        # 主動新增乾淨單位（給表單下拉選單用），跟合併機制分開；建立前擋撞名，避免髒資料從源頭重複。
        _require_unit_editor(request)
        try:
            return ok(create_unit_master(payload.canonical_code, payload.canonical_name, payload.note))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/personnel-master")
    def get_personnel_master(include_disabled: bool = False) -> dict[str, Any]:
        # 後台管理要看得到已停用的（才能重新啟用）；表單下拉只拿在職的
        return ok(list_personnel_master(include_disabled))

    @app.post("/api/personnel-master", status_code=201)
    def post_personnel_master(payload: PersonnelCreateIn, request: Request) -> dict[str, Any]:
        # 主動新增乾淨人員（給表單下拉選單用）；建立前擋撞名，避免同一人被打成兩種寫法。
        _require_unit_editor(request)
        try:
            return ok(create_personnel_master(payload.name, payload.note,
                                              payload.group_name, payload.email))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/api/personnel-master/{person_id}")
    def patch_personnel_master(person_id: int, payload: PersonnelPatch, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(store.update_personnel_master(person_id, payload.model_dump(exclude_unset=True)))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/personnel-master/{person_id}", status_code=204)
    def del_personnel_master(person_id: int, request: Request) -> None:
        _require_unit_editor(request)
        try:
            store.delete_personnel_master(person_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/personnel-master/seed-demo", status_code=201)
    def seed_personnel_demo(request: Request) -> dict[str, Any]:
        # 載入示範名單（四組各三人），讓下拉一開始就有東西可選；同名跳過，可重複執行
        _require_unit_editor(request)
        return ok(store.seed_demo_personnel())

    @app.post("/api/unit-impact")
    def post_unit_impact(payload: UnitImpactIn) -> dict[str, Any]:
        # 影響預覽：這些變體現在佔幾筆分攤、金額多少（裁決前先看清後果）
        return ok(unit_merge_impact([v.model_dump() for v in payload.variants]))

    @app.post("/api/unit-merge")
    def post_unit_merge(payload: UnitMergeIn, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        variants = [v.model_dump() for v in payload.variants]
        try:
            return ok(merge_units(variants, payload.canonical_code, payload.canonical_name, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/unit-split")
    def post_unit_split(payload: UnitSplitIn, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        variants = [v.model_dump() for v in payload.variants]
        try:
            return ok(split_units(variants, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/unit-reassign")
    def post_unit_reassign(payload: UnitReassignIn, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(reassign_unit(payload.variant.model_dump(), payload.canonical_code, payload.canonical_name, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/unit-alias/{alias_id}/unlink")
    def post_unit_alias_unlink(alias_id: int, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(unlink_alias(alias_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/unit-decisions")
    def get_unit_decisions() -> dict[str, Any]:
        # 決策紀錄：誰、何時、把什麼合併/分開、為什麼
        return ok(list_unit_decisions())

    @app.post("/api/unit-decisions/{decision_id}/undo")
    def post_unit_decision_undo(decision_id: int, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(undo_decision(decision_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/unit-reset")
    def post_unit_reset(request: Request) -> dict[str, Any]:
        # 一鍵還原：清掉所有裁決，回到剛匯入的原始狀態（原始資料本就沒動過）
        _require_unit_editor(request)
        return ok(reset_unit_decisions())

    @app.get("/api/reports/monthly-status")
    def monthly_spending_status(
        months_back: int = Query(6, ge=1, le=24),
        months_ahead: int = Query(6, ge=0, le=24),
        group_name: str = Query(""),
    ) -> dict[str, Any]:
        # 處長要的每月支出狀態：過去看預估準不準、未來看要準備多少錢
        return ok(store.monthly_spending_status(months_back, months_ahead, group_name))

    # ---- 從既有資料補登記人員（先預覽再建，可疑的不預設勾選）----
    @app.get("/api/personnel-suggest")
    def personnel_suggest() -> dict[str, Any]:
        return ok(store.suggest_personnel_from_data())

    @app.post("/api/personnel-suggest/create")
    def personnel_suggest_create(payload: PersonnelBulkIn) -> dict[str, Any]:
        try:
            return ok(store.create_personnel_from_data(
                payload.names, payload.groups, payload.emails))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- 人員盤點與離職交接 ----
    @app.get("/api/personnel-workload")
    def personnel_workload_overview() -> dict[str, Any]:
        # 全部人員的負擔一覽：誰身上有多少東西（交接前先看這張才知道要找誰接）
        return ok(store.personnel_workload_overview())

    @app.get("/api/personnel-workload/detail")
    def personnel_workload_detail(name: str = Query(""), username: str = Query("")) -> dict[str, Any]:
        return ok(store.personnel_workload(name, username))

    @app.get("/api/handover/preview")
    def handover_preview(from_name: str = Query(...), from_username: str = Query(""),
                         include_closed: bool = Query(False)) -> dict[str, Any]:
        # 先看會動到哪幾筆、哪幾筆不動——按下去才知道動到誰是最糟的設計
        return ok(store.handover_preview(from_name, from_username, include_closed))

    @app.post("/api/handover/apply")
    def handover_apply(payload: HandoverIn) -> dict[str, Any]:
        try:
            return ok(store.handover_apply(
                payload.from_name, payload.to_name, payload.from_username,
                payload.to_username, payload.include_closed, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- 跨模組串接：案件／專案／預算名字不同但在講同一件事 ----
    # 純字串比對（不連網、不用 AI），只提候選，歸不歸戶由人決定。
    @app.get("/api/cross-links")
    def cross_links(limit: int = Query(200, ge=1, le=500)) -> dict[str, Any]:
        return ok(store.cross_kind_link_candidates(limit))

    @app.post("/api/cross-links/apply")
    def apply_cross_link(payload: CrossLinkIn) -> dict[str, Any]:
        try:
            return ok(store.apply_cross_kind_link(payload.kind, payload.id, payload.case_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這筆資料或指定的案件。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- 名稱歸納：案件名/專案名/廠商名 撞名清洗（比照單位主檔）----
    @app.get("/api/name-values")
    def get_name_values(kind: str = Query(...)) -> dict[str, Any]:
        try:
            return ok(list_name_values(kind))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/name-merge")
    def post_name_merge(payload: NameMergeIn, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(merge_names(payload.kind, payload.names, payload.canonical_name, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/name-split")
    def post_name_split(payload: NameSplitIn, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(split_names(payload.kind, payload.names, payload.reason))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/name-decisions")
    def get_name_decisions(kind: str | None = Query(None)) -> dict[str, Any]:
        return ok(list_name_decisions(kind))

    @app.post("/api/name-decisions/{decision_id}/undo")
    def post_name_undo(decision_id: int, request: Request) -> dict[str, Any]:
        _require_unit_editor(request)
        try:
            return ok(undo_name_decision(decision_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/name-reset")
    def post_name_reset(request: Request, kind: str | None = Query(None)) -> dict[str, Any]:
        _require_unit_editor(request)
        return ok(reset_name_decisions(kind))

    # ---- 作業年度：新案件「所屬年度」的預設，避免今年寫明年預算時搞混 ----
    @app.get("/api/working-year")
    def working_year() -> dict[str, Any]:
        return ok({"working_year": get_working_year()})

    @app.post("/api/working-year")
    def set_working_year(request: Request, year: str = Query(...)) -> dict[str, Any]:
        _require_unit_editor(request)
        y = (year or "").strip()
        if not (y.isdigit() and len(y) == 4):
            raise HTTPException(status_code=400, detail="作業年度請填四位數字年份，例如 2027。")
        store_set_settings({"working_year": y})
        return ok({"working_year": y})

    # ---- 按人數分攤：人數基準表 + 重算 ----
    @app.get("/api/budget-headcounts")
    def budget_headcounts() -> dict[str, Any]:
        return ok(list_headcounts())

    @app.post("/api/budget-headcounts/import-xlsx")
    async def import_headcounts_xlsx(request: Request, commit: bool = Query(False), filename: str = Query("")) -> dict[str, Any]:
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入人數表。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            records = parse_headcount_xlsx(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認是人數表格式）：{exc}") from exc
        if not commit:
            return ok({"preview": True, "count": len(records), "sample": records[:10]})
        return ok({"preview": False, **commit_headcounts_import(records, source_file=filename)})

    @app.post("/api/budgets/{budget_id}/recompute")
    def recompute_budget(budget_id: int) -> dict[str, Any]:
        # 依該預算的分攤方法重算分攤（edit 權限；CIO 唯讀由中介層擋）
        try:
            return ok(compute_budget_allocations(budget_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- 按類別分攤：類別基準表（對照表）----
    @app.get("/api/category-shares")
    def category_shares(category: str | None = Query(None)) -> dict[str, Any]:
        # 回類別清單（供分攤方法的類別下拉）；帶 category 則回該類別各單位%
        return ok(list_category_shares(category))

    @app.post("/api/category-shares/import-xlsx")
    async def import_category_shares_xlsx(request: Request, commit: bool = Query(False), filename: str = Query("")) -> dict[str, Any]:
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入類別基準表。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            records = parse_category_shares_xlsx(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認是含『對照』表的費用分攤表）：{exc}") from exc
        if not commit:
            cats = sorted({r["category"] for r in records if r.get("category")})
            return ok({"preview": True, "count": len(records), "categories": cats, "sample": records[:10]})
        return ok({"preview": False, **commit_category_shares_import(records, source_file=filename)})

    # ---- 專案 projects ----
    @app.post("/api/projects", status_code=201)
    def create_project(payload: ProjectIn) -> dict[str, Any]:
        result = handle_create("projects", payload.model_dump())
        # 助理 0803 附件二第三點：勾了「涉及請購或合約」就先把標準採購流程排好，
        # 承辦只要往下填日期與進度，不用每次自己打七個工作項的名字。
        if int(payload.involves_procurement or 0) == 1:
            applied = store.apply_standard_wbs(result["data"]["id"], payload.owner)
            result["data"]["standard_wbs"] = applied
        return result

    @app.post("/api/projects/{project_id}/standard-wbs")
    def apply_standard_wbs(project_id: int) -> dict[str, Any]:
        # 既有專案補排標準流程（0803 之前建的專案沒有這個勾選）。
        # 冪等：同名工作項已經有的跳過，不覆蓋承辦已填的內容。
        try:
            return ok(store.apply_standard_wbs(project_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個專案。") from exc

    @app.get("/api/projects")
    def projects(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_projects(limit))

    @app.patch("/api/projects/{project_id}")
    def update_project(project_id: int, payload: ProjectPatch) -> dict[str, Any]:
        return handle_change("projects", project_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/projects/{project_id}/disable")
    def disable_project(project_id: int) -> dict[str, Any]:
        return handle_disable("projects", project_id)

    @app.delete("/api/projects/{project_id}", status_code=204)
    def delete_project(project_id: int) -> None:
        handle_delete("projects", project_id)

    # ── 費用模組三層（助理 0803 附件一）：主檔 → 費用區段＋排程 → (第三層核銷之後做) ──
    @app.post("/api/expenses", status_code=201)
    def create_expense(payload: ExpenseMasterIn) -> dict[str, Any]:
        return handle_create("expense_masters", payload.model_dump())

    @app.get("/api/expenses")
    def list_expenses(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("expense_masters", limit))

    @app.patch("/api/expenses/{expense_id}")
    def update_expense(expense_id: int, payload: ExpenseMasterPatch) -> dict[str, Any]:
        return handle_change("expense_masters", expense_id, payload.model_dump(exclude_unset=True))

    @app.get("/api/expenses/{expense_id}/check")
    def expense_check(expense_id: int) -> dict[str, Any]:
        # 第一層總費用 vs 各費用區段加總；混合型少建了哪一段也會列出來
        try:
            return ok(store.expense_master_check(expense_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這筆費用主檔。") from exc

    @app.get("/api/expenses/{expense_id}/sections")
    def expense_sections(expense_id: int) -> dict[str, Any]:
        return ok(store.list_expense_sections(expense_id))

    @app.post("/api/expenses/{expense_id}/sections", status_code=201)
    def create_expense_section(expense_id: int, payload: ExpenseSectionIn) -> dict[str, Any]:
        data = payload.model_dump()
        data["expense_id"] = expense_id
        return handle_create("expense_sections", data)

    @app.patch("/api/expense-sections/{section_id}")
    def update_expense_section(section_id: int, payload: ExpenseSectionPatch) -> dict[str, Any]:
        return handle_change("expense_sections", section_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/expense-sections/{section_id}/generate")
    def generate_schedules(section_id: int) -> dict[str, Any]:
        # 里程碑＝依總期數產生 N 筆可編輯明細；定期費用＝依第一期＋頻率推算後續
        try:
            return ok(store.generate_section_schedules(section_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個費用區段。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/expense-sections/{section_id}/preview")
    def preview_schedules(section_id: int) -> dict[str, Any]:
        # 放大檢視用：完整排程＋檢核結果（差多少、差在哪一段都講明白）
        try:
            return ok(store.section_preview(section_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個費用區段。") from exc

    @app.patch("/api/expense-schedules/{schedule_id}")
    def update_schedule(schedule_id: int, payload: ExpenseSchedulePatch) -> dict[str, Any]:
        data = payload.model_dump(exclude_unset=True)
        data["manual_adjusted"] = 1          # 人工調過系統算出來的值，留痕跡
        return handle_change("expense_schedules", schedule_id, data)

    @app.post("/api/expense-sections/{section_id}/confirm")
    def confirm_schedules(section_id: int) -> dict[str, Any]:
        try:
            return ok(store.confirm_section(section_id))   # 確認人取自登入者（bind_actor 已綁）
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個費用區段。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/expense-sections/{section_id}/achievement")
    def commitment_achievement(section_id: int) -> dict[str, Any]:
        # 最低承諾金額：各承諾期的承諾額、實際認列、達成率、未達差額、超額與轉入。
        # 一筆都沒登錄的期別 rate 會是 null（「還不知道」不是「沒達成」）。
        try:
            return ok(store.commitment_achievement(section_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個費用區段。") from exc

    # ── 第三層：實際費用明細與請款／核銷（助理 0803 附件一第六節）──
    @app.post("/api/expense-schedules/{schedule_id}/actuals", status_code=201)
    def add_actual(schedule_id: int, payload: ExpenseActualIn) -> dict[str, Any]:
        try:
            return ok(store.add_expense_actual(schedule_id, payload.model_dump()))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這一期費用排程。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/expense-schedules/{schedule_id}/settlements", status_code=201)
    def add_settlement(schedule_id: int, payload: SettlementIn) -> dict[str, Any]:
        # 一次作業＝一筆排程＋一張發票（助理明訂不得複選），其餘欄位由系統帶
        try:
            return ok(store.create_settlement(schedule_id, payload.model_dump()))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這一期費用排程。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/expenses/{expense_id}/settlements")
    def expense_settlements(expense_id: int) -> dict[str, Any]:
        # 附累計請款與待請款（助理 0803 第七節的自動計算）
        return ok(store.list_settlements(expense_id))

    @app.patch("/api/settlements/{settlement_id}/progress")
    def settlement_progress(settlement_id: int, payload: SettlementProgressIn) -> dict[str, Any]:
        # 推進處理進度／勾確認完成，回傳這一步該通知誰（承辦或核銷者）
        try:
            return ok(store.update_settlement_progress(settlement_id, payload.progress, payload.confirmed))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這筆請款／核銷資料。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/expense-sections/{section_id}/reopen")
    def reopen_schedules(section_id: int) -> dict[str, Any]:
        # 已確認要改：建新版本、保留原版（助理 0803 要求）
        try:
            return ok(store.reopen_section(section_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個費用區段。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ---- 工作項 project_items（進度總表點進去的細節，可由主管/助理/承辦維護；CIO 唯讀）----
    @app.get("/api/projects/{project_id}/items")
    def project_items(project_id: int) -> dict[str, Any]:
        return ok(list_project_items(project_id))

    # WBS 自動彙總（助理文件）：進度%由子項目數算、燈號沒指定就自動判、紅/黃必填關鍵風險點，
    # 寫完一律把專案主檔的完成%/起訖日/總燈號重算一次。
    def _prepare_wbs_fields(data: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
        base = dict(existing or {})
        base.update({k: v for k, v in data.items() if v is not None})
        total, done = base.get("sub_total", 0), base.get("sub_done", 0)
        try:
            if float(done or 0) > float(total or 0):
                raise HTTPException(status_code=422, detail="子項目完成數不能大於總數。")
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="子項目數必須是數字。") from None
        # 執行進度那欄也算數：沒拆子項但寫了「已完成」就是 100%，
        # 不然畫面會出現「執行進度：已完成 / 燈號：已延遲」自相矛盾的一列
        progress = store.wbs_item_progress(total, done, base.get("exec_status"))
        data["progress"] = progress
        # 燈號：這次有明確帶 rag＝人工指定（記 rag_manual=1，之後不被系統覆蓋）；
        # 帶空字串＝把它交回系統自動判；沒帶就沿用原本是人工還是自動的狀態。
        # 不分這三種的話，自動判出來的值會被誤當人工指定，改完子項數燈號就不會跟著變。
        if "rag" in data:
            manual = store.normalize_wbs_rag(data.get("rag"))
            data["rag_manual"] = 1 if manual else 0
            data["rag"] = manual or store.wbs_auto_rag(progress, base.get("start_date"), base.get("end_date"))
        elif int(base.get("rag_manual") or 0) == 1:
            data["rag"] = store.normalize_wbs_rag(base.get("rag"))
        else:
            data["rag"] = store.wbs_auto_rag(progress, base.get("start_date"), base.get("end_date"))
        rag = data["rag"]
        # 助理文件：「如果承辦人將燈號改為紅燈或黃燈，此欄位則為必填」
        if rag in ("red", "yellow") and not str(base.get("risk_note") or "").strip():
            raise HTTPException(
                status_code=422,
                detail=f"燈號是「{store.WBS_RAG_LABEL[rag]}」時，關鍵風險點必填（要寫清楚卡在哪）。")
        return data

    @app.post("/api/projects/{project_id}/items", status_code=201)
    def create_project_item(project_id: int, payload: ProjectItemIn) -> dict[str, Any]:
        data = payload.model_dump()
        data["project_id"] = project_id
        if not data.get("seq"):
            data["seq"] = next_project_item_seq(project_id)  # 標號自動排，不用使用者自己打
        result = handle_create("project_items", _prepare_wbs_fields(data))
        store.recompute_project_rollup(project_id)
        return result

    @app.patch("/api/project-items/{item_id}")
    def update_project_item(item_id: int, payload: ProjectItemPatch) -> dict[str, Any]:
        existing = store.fetch_one("project_items", item_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="找不到這個工作項。")
        data = _prepare_wbs_fields(payload.model_dump(exclude_unset=True), existing)
        result = handle_change("project_items", item_id, data)
        store.recompute_project_rollup(existing["project_id"])
        return result

    # ── WBS 展延（第三次回饋 8.4）：留歷史、不蓋掉原結束日，跟 §10 合約調整同一個做法 ──
    @app.get("/api/project-items/{item_id}/extensions")
    def list_item_extensions(item_id: int) -> dict[str, Any]:
        return ok(store.list_project_item_extensions(item_id))

    @app.post("/api/project-items/{item_id}/extensions", status_code=201)
    def add_item_extension(item_id: int, payload: ProjectItemExtensionIn) -> dict[str, Any]:
        try:
            store.add_project_item_extension(
                item_id, payload.new_end_date, reason=payload.reason, note=payload.note)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return list_item_extensions(item_id)

    @app.post("/api/project-items/{item_id}/disable")
    def disable_project_item(item_id: int) -> dict[str, Any]:
        existing = store.fetch_one("project_items", item_id)
        result = handle_disable("project_items", item_id)
        if existing:
            store.recompute_project_rollup(existing["project_id"])   # 停用一項＝彙總要跟著變
        return result

    @app.delete("/api/project-items/{item_id}", status_code=204)
    def delete_project_item(item_id: int) -> None:
        existing = store.fetch_one("project_items", item_id)
        handle_delete("project_items", item_id)
        if existing:
            store.recompute_project_rollup(existing["project_id"])

    # ---- 子項目：工作項再往下一層（使用者 2026-08-12：子項總數要能繼續追下去）----
    # 拆了子項之後「子項總數／已完成／完成度／燈號」都由子項算，不再手填。
    @app.get("/api/project-items/{item_id}/subitems")
    def project_subitems(item_id: int) -> dict[str, Any]:
        return ok(store.list_project_subitems(item_id))

    @app.post("/api/project-items/{item_id}/subitems", status_code=201)
    def create_project_subitem(item_id: int, payload: ProjectSubitemIn) -> dict[str, Any]:
        try:
            return ok(store.save_project_subitem(item_id, payload.model_dump()))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個工作項。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/project-items/{item_id}/split")
    def split_project_item(item_id: int) -> dict[str, Any]:
        # 舊資料只有數字沒有清單（Excel 帶進來的 3/3），照數字拆成對應筆數的空白子項讓人補內容
        try:
            return ok(store.split_item_into_subitems(item_id))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="找不到這個工作項。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/api/project-subitems/{subitem_id}")
    def update_project_subitem(subitem_id: int, payload: ProjectSubitemPatch) -> dict[str, Any]:
        existing = store.fetch_one("project_subitems", subitem_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="找不到這個子項目。")
        try:
            return ok(store.save_project_subitem(
                existing["item_id"], payload.model_dump(exclude_unset=True), subitem_id))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/project-subitems/{subitem_id}")
    def delete_project_subitem(subitem_id: int) -> dict[str, Any]:
        if store.fetch_one("project_subitems", subitem_id) is None:
            raise HTTPException(status_code=404, detail="找不到這個子項目。")
        return ok(store.delete_project_subitem(subitem_id))

    @app.post("/api/projects/import-xlsx")
    async def import_projects_xlsx(request: Request, commit: bool = Query(False)) -> dict[str, Any]:
        # 上傳『處級專案進度追蹤總表』.xlsx；commit=false 只預覽、true 正式寫入（交易/冪等/稽核）。
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入專案。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            records = parse_projects_xlsx(data)
        except Exception as exc:  # noqa: BLE001 — openpyxl 各種解析錯誤都回同一句
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認是專案總表格式）：{exc}") from exc
        if not commit:
            return ok({"preview": True, "count": len(records), "sample": records[:10]})
        return ok({"preview": False, **commit_projects_import(records)})

    @app.post("/api/contracts/import-xlsx")
    async def import_contracts_xlsx(request: Request, commit: bool = Query(False)) -> dict[str, Any]:
        # 合約盤點表（黃助理 0813）：commit=false 只預覽、true 正式寫入。
        # 以公司內部合約編號為識別鍵，同編號更新不新增——8/19 盤點完會再匯一次。
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入合約。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            parsed = store.parse_contract_inventory_xlsx(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認是合約盤點表）：{exc}") from exc
        rows = parsed["contracts"]
        if not commit:
            unconfirmed = sum(1 for r in rows if not r["confirmed"])
            return ok({
                "preview": True, "count": len(rows), "sample": rows[:10],
                "skipped_sheets": parsed["skipped_sheets"],
                "unconfirmed": unconfirmed,
                "relation_hints": sum(1 for r in rows if r["related_codes"] and r["relation_hint"]),
                "handover_hints": sum(1 for r in rows if r["previous_owner"]),
            })
        return ok({"preview": False, **store.commit_contract_inventory(rows)})

    @app.post("/api/personnel-master/import-xlsx")
    async def import_personnel_xlsx(request: Request, commit: bool = Query(False)) -> dict[str, Any]:
        # 人員名單（姓名/部門/Email）：commit=false 只預覽、true 正式寫入。
        # 以姓名為識別鍵，同姓名更新（空欄不覆蓋既有值）、沒見過的新增，重匯安全。
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入人員名單。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            records = store.parse_personnel_xlsx(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認欄位有「姓名」）：{exc}") from exc
        if not commit:
            missing_email = sum(1 for r in records if not r["email"])
            missing_group = sum(1 for r in records if not r["group_name"])
            return ok({"preview": True, "count": len(records), "sample": records[:10],
                       "missing_email": missing_email, "missing_group": missing_group})
        return ok({"preview": False, **store.commit_personnel_import(records)})

    @app.post("/api/budgets/import-xlsx")
    async def import_budgets_xlsx(request: Request, commit: bool = Query(False), filename: str = Query("")) -> dict[str, Any]:
        # 上傳『預算』.xlsx（表單型：一張工作表＝一筆預算）；commit=false 預覽、true 正式寫入。
        # filename：前端帶上原始檔名，寫進分攤資料，供單位撞名清單指回來源。
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail="只有主管/助理可匯入預算。")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="請選擇要上傳的 Excel 檔。")
        try:
            records = parse_budget_xlsx(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Excel 解析失敗（請確認是預算表格式）：{exc}") from exc
        if not commit:
            return ok({"preview": True, "count": len(records), "sample": records[:10]})
        return ok({"preview": False, **commit_budgets_import(records, source_file=filename)})

    # ---- 專案進度系統清單／預算大表匯入（2026-11-29）----
    def _import_who(request: Request, what: str) -> dict[str, Any]:
        who = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        if who.get("role_code") not in ("manager_assistant", "admin"):
            raise HTTPException(status_code=403, detail=f"只有助理或系統管理員可以{what}。")
        return who

    def _b64file(v: str) -> bytes:
        import base64
        import binascii
        try:
            return base64.b64decode(v or "", validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="檔案內容格式不對，請重新選檔。") from None

    def _legacy_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except legacy_import.LegacyImportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="資料剛被別人改過，請重新按「預覽」再試一次。") from exc
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc):
                raise HTTPException(status_code=503, detail="有人正在匯入，請等幾秒再試。") from exc
            raise

    @app.post("/api/pm-projects/import")
    def import_pm_projects(payload: PmImportIn, request: Request, commit: bool = Query(False)) -> dict[str, Any]:
        who = _import_who(request, "匯入專案進度清單")
        data, name = _b64file(payload.file_b64), legacy_import.im.clean_filename(payload.filename or "")
        if not commit:
            return ok(_legacy_call(legacy_import.pm_preview, data, name))
        return ok(_legacy_call(legacy_import.pm_commit, data, name, [x.model_dump() for x in payload.links],
                               who.get("username") or "", payload.allow_duplicate, payload.accept_regression))

    @app.get("/api/pm-links")
    def pm_links() -> dict[str, Any]:
        return ok(legacy_import.pm_overview())

    @app.post("/api/pm-links")
    def create_pm_link(payload: PmBindIn, request: Request) -> dict[str, Any]:
        who = _import_who(request, "綁定進度系統專案")
        return ok(_legacy_call(legacy_import.pm_bind, payload.pm_code, payload.project_id, who.get("username") or ""))

    @app.delete("/api/pm-links/{link_id}")
    def delete_pm_link(request: Request, link_id: int = FPath(ge=1, le=2**31)) -> dict[str, Any]:
        who = _import_who(request, "解除進度系統綁定")
        return ok(_legacy_call(legacy_import.pm_unlink, link_id, who.get("username") or ""))

    @app.post("/api/budget-book/import")
    def import_budget_book(payload: BookImportIn, request: Request, commit: bool = Query(False)) -> dict[str, Any]:
        who = _import_who(request, "匯入預算／費用項目大表")
        data, name = _b64file(payload.file_b64), legacy_import.im.clean_filename(payload.filename or "")
        if not commit:
            return ok(_legacy_call(legacy_import.book_preview, data, name))
        return ok(_legacy_call(legacy_import.book_commit, data, name, who.get("username") or "", payload.plan,
                               payload.allow_duplicate, payload.skip_dup_budgets, payload.accept_total_mismatch))

    # ---- 簽呈 signoffs ----
    @app.post("/api/signoffs", status_code=201)
    def create_signoff(payload: SignoffIn) -> dict[str, Any]:
        return handle_create("signoffs", payload.model_dump())

    @app.get("/api/signoffs")
    def signoffs(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("signoffs", limit))

    @app.patch("/api/signoffs/{signoff_id}")
    def update_signoff(signoff_id: int, payload: SignoffPatch) -> dict[str, Any]:
        return handle_change("signoffs", signoff_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/signoffs/{signoff_id}/disable")
    def disable_signoff(signoff_id: int) -> dict[str, Any]:
        return handle_disable("signoffs", signoff_id)

    @app.delete("/api/signoffs/{signoff_id}", status_code=204)
    def delete_signoff(signoff_id: int) -> None:
        handle_delete("signoffs", signoff_id)

    # ---- 請購 purchases ----
    @app.post("/api/purchases", status_code=201)
    def create_purchase(payload: PurchaseIn) -> dict[str, Any]:
        return handle_create("purchases", payload.model_dump())

    @app.get("/api/purchases")
    def purchases(limit: int = Query(5000, ge=1, le=5000)) -> dict[str, Any]:
        return ok(list_rows("purchases", limit))

    @app.patch("/api/purchases/{purchase_id}")
    def update_purchase(purchase_id: int, payload: PurchasePatch) -> dict[str, Any]:
        return handle_change("purchases", purchase_id, payload.model_dump(exclude_unset=True))

    @app.post("/api/purchases/{purchase_id}/disable")
    def disable_purchase(purchase_id: int) -> dict[str, Any]:
        return handle_disable("purchases", purchase_id)

    @app.delete("/api/purchases/{purchase_id}", status_code=204)
    def delete_purchase(purchase_id: int) -> None:
        handle_delete("purchases", purchase_id)

    # ---- 各模組 CSV 匯出（Excel 友善，含 UTF-8 BOM；依 owner 範圍匯出）----
    def _module_csv(table: str) -> Response:
        cols = CSV_COLUMNS[table]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([label for _, label in cols])
        for r in list_rows(table, 500):
            writer.writerow([r.get(key, "") for key, _ in cols])
        return Response(
            content="﻿" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={table}.csv"},
        )

    for _table in CSV_COLUMNS:
        app.add_api_route(f"/api/{_table}.csv", (lambda t: lambda: _module_csv(t))(_table), include_in_schema=False)

    @app.get("/api/search")
    def search(request: Request, q: str = Query(min_length=1)) -> dict[str, Any]:
        # 只回這個角色開得起來的型別：CIO 只有「決策總覽」，搜到案件/合約也點不進去
        # （會導向他看不到的模組），列出來只是雜訊。承辦的「只看自己的案件」由 store 的
        # owner scope 另外把關，兩層各管各的：這裡管「哪種模組」，那裡管「誰的資料」。
        acct = get_account(_verify_session(request.cookies.get(AUTH_COOKIE_NAME, "")) or "") or {}
        modules = set(acct.get("allowed_modules") or [])
        rows = [r for r in search_records(q) if SEARCH_TYPE_MODULE.get(r["type"]) in modules]
        return ok(rows)

    @app.get("/api/cmdb")
    def cmdb_placeholder() -> dict[str, Any]:
        return ok(
            {
                "status": "reserved",
                "reserved_fields": ["cmdb_ci_id", "service_owner", "asset_tag"],
                "next_step": "Connect to enterprise CMDB API after credentials and schema are approved.",
            }
        )

    # V2 助理試用版：分攤批次與核銷申請單（/api/v2/*）；登入與權限沿用上面的 _auth_gate／bind_actor
    from app.v2_api import register_v2_routes
    register_v2_routes(app)

    return app


def handle_create(table: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return ok(insert_row(table, payload))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# 精靈撞號時，原始 sqlite3.IntegrityError 訊息（如 "UNIQUE constraint failed: cases.case_code"）
# 對非技術背景的使用者太嚇人；轉成「案件編號「X」已經存在」這類白話訊息，並指出實際打的那個值。
_WIZARD_CODE_LABEL = {
    "cases.case_code": "案件編號",
    "budgets.budget_code": "預算編號",
    "signoffs.signoff_code": "簽呈編號",
    "purchases.purchase_code": "費用編號",
    "contracts.contract_code": "合約編號",
}


def _friendly_wizard_integrity_error(exc: sqlite3.IntegrityError, payload: "CaseWizardIn") -> str:
    match = re.search(r"UNIQUE constraint failed: (\w+)\.(\w+)", str(exc))
    if not match:
        return f"資料衝突，請檢查各步驟填的編號是否跟既有資料重複。（{exc}）"
    key = f"{match.group(1)}.{match.group(2)}"
    label = _WIZARD_CODE_LABEL.get(key)
    if not label:
        return f"資料衝突（{key}），請檢查各步驟填的編號是否跟既有資料重複。"
    value_by_key = {
        "cases.case_code": payload.case.case_code,
        "budgets.budget_code": payload.budget.budget_code if payload.budget else None,
        "signoffs.signoff_code": payload.signoff.signoff_code if payload.signoff else None,
        "purchases.purchase_code": payload.purchase.purchase_code if payload.purchase else None,
        "contracts.contract_code": payload.contract.contract_code if payload.contract else None,
    }
    value = value_by_key.get(key)
    return f"{label}「{value}」已經存在，請換一個編號。" if value else f"{label}重複，請換一個編號。"


def handle_change(table: str, row_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return ok(update_row(table, row_id, payload))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def handle_disable(table: str, row_id: int) -> dict[str, Any]:
    try:
        return ok(disable_row(table, row_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def handle_delete(table: str, row_id: int) -> None:
    try:
        delete_row(table, row_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


app = create_app()
