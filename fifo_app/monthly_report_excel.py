"""Render an already published store profit and loss snapshot as an Excel workbook."""

from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from fifo_app.monthly_reports import VERSION_AMOUNT_FIELDS, VersionDetail

REPORT_EXPORT = "reports.profit_loss.export"
EXCEL_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
AMOUNT_FORMAT = "#,##0.00####;[Red]-#,##0.00####;0.00"
RATE_FORMAT = "0.0000######"
LABELS = {
    "zh-CN": {
        "report": "店铺损益",
        "expenses": "经营费用",
        "currencies": "原币与汇率",
        "store": "店铺",
        "store_id": "店铺编号",
        "month": "核算月份",
        "version": "版本号",
        "revision_id": "月报版本 ID",
        "reason": "生成原因",
        "published_at": "生成时间",
        "confirmed_at": "确认时间",
        "confirmed_by": "确认人编号",
        "confirmation": "确认状态",
        "confirmed": "已确认",
        "unconfirmed": "待确认",
        "timezone": "业务时区",
        "status": "核算状态",
        "issues": "待核对事项",
        "measure": "项目",
        "amount": "金额（元）",
        "revenue_cny": "整单实收",
        "refunds_cny": "退款金额",
        "net_revenue_cny": "净收入",
        "actual_fifo_cost_cny": "实际 FIFO 销售成本",
        "estimated_fifo_cost_cny": "暂估 FIFO 销售成本",
        "fifo_sales_cost_cny": "FIFO 销售成本",
        "return_cost_reversal_cny": "回库冲回成本",
        "cancel_actual_cost_reversal_cny": "取消冲回实际成本",
        "cancel_estimated_cost_reversal_cny": "取消冲回暂估成本",
        "net_sales_cost_cny": "净销售成本",
        "gross_profit_cny": "毛利",
        "regular_impairment_cny": "常规跌价计提",
        "cancel_impairment_catchup_cny": "未发货取消补提跌价",
        "inventory_impairment_cny": "本月新增跌价",
        "operating_expenses_cny": "经营费用",
        "operating_profit_cny": "经营损益",
        "expense_category": "费用科目",
        "oa_amount": "OA 金额（元）",
        "manual_amount": "手工金额（元）",
        "effective_amount": "计入金额（元）",
        "effective_source": "计入来源",
        "sync_state": "同步状态",
        "kind": "口径",
        "sale": "实收",
        "refund": "退款",
        "currency": "币种",
        "original": "原币金额",
        "converted": "折合人民币金额",
        "rate": "折合人民币汇率",
        "rate_revision": "汇率修订号",
        "rate_quote_date": "汇率报价日",
        "rate_source": "汇率来源",
        "rate_status": "汇率状态",
        "rate_source.manual": "手动录入",
        "rate_status.fixed": "已生效",
        "rate_status.provisional": "月内暂估",
        "state.calculated": "已核算",
        "state.provisional": "暂算",
        "state.pending": "待核对",
        "state.oa": "钉钉 OA",
        "state.override": "手工覆盖",
        "state.current": "已同步",
        "state.empty": "无 OA 费用",
        "state.review": "待复核",
        "state.stale": "数据待更新",
        "expense.office_space": "办公场地费",
        "expense.payroll": "薪资及个税",
        "expense.shared_admin": "其他经营费用",
        "reason.confirmation": "财务确认",
        "reason.purchase_cost": "更正采购成本",
        "reason.inbound_charge": "入库费用分摊入账",
        "reason.inbound_charge_correction": "更正入库费用单",
        "reason.inbound_charge_reversal": "冲销入库费用单",
        "reason.store_expense_input": "调整经营费用",
        "reason.oa_expense_pull": "同步 OA 费用",
        "reason.inventory_daily_provision": "计提库存跌价",
        "reason.batch_allocation": "调整跌价承担店铺",
        "reason.sales_refund": "确认退款",
        "reason.refund_correction": "更正退款金额或日期",
        "reason.refund_reversal": "冲销退款",
        "reason.refund_allocation": "更正退款分摊",
        "reason.inventory_return": "确认回库",
        "reason.inventory_return_attribution": "补归属回库成本",
        "reason.inventory_cancel": "确认未发货取消",
        "reason.inventory_cancel_provision": "未发货取消补提跌价",
        "reason.late_order_fifo": "销售或盘点核对重算",
        "reason.sales_fifo": "重算销售 FIFO 成本",
        "reason.sales_order": "同步销售订单",
        "reason.purchase_receipt_fifo": "采购入库匹配销售缺口",
        "reason.store_fx": "更新店铺月汇率",
        "issue.sale_amount_pending": "整单实收待核对",
        "issue.sale_currency_pending": "销售币种待核对",
        "issue.sale_fx_pending": "销售汇率待补齐",
        "issue.sale_fx_provisional": "销售汇率暂估",
        "issue.refund_fx_pending": "退款汇率待补齐",
        "issue.refund_fx_provisional": "退款汇率暂估",
        "issue.sales_cost_pending": "部分销售成本待核算",
        "issue.sales_cost_estimated": "部分销售成本采用暂估价",
        "issue.sales_pending_review": "有订单等待核对",
        "issue.oa_expenses_pending": "OA 费用待取数",
        "issue.oa_expenses_review": "OA 费用待复核",
        "issue.oa_expenses_stale": "OA 费用取数待更新",
        "issue.return_cost_pending": "部分回库成本待核算",
        "issue.cancel_cost_pending": "部分取消成本待核算",
    },
}


def excel_amount(amount: Decimal):
    value = format(amount, "f")
    whole, _, fraction = value.removeprefix("-").partition(".")
    digits = (whole + fraction.rstrip("0")).lstrip("0")
    # Preserve the archived value as text when it exceeds Excel's numeric precision.
    return value if len(digits) > 15 else amount


def write_rows(sheet, rows, widths, *, headers=(1,), rate_column=None):
    header_fill = PatternFill("solid", fgColor="145867")
    header_font = Font(color="FFFFFF", bold=True)
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for number, row in enumerate(rows, 1):
        for column, value in enumerate(row, 1):
            cell = sheet.cell(row=number, column=column)
            if isinstance(value, Decimal):
                cell.value = excel_amount(value)
                cell.number_format = (
                    RATE_FORMAT if column == rate_column else AMOUNT_FORMAT
                )
            elif isinstance(value, str):
                cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
                cell.data_type = "s"
            else:
                cell.value = value
            if number in headers:
                cell.fill = header_fill
                cell.font = header_font


def workbook_bytes(detail: VersionDetail, timezone, locale: str) -> bytes:
    report, version = detail.report, detail.version
    labels = LABELS[locale]

    def translated(group, code):
        return labels.get(f"{group}.{code}", code)

    workbook = Workbook()
    summary = workbook.active
    summary.title = labels["report"]
    metadata = [
        (labels["report"], None),
        (labels["store"], report.store_name),
        (labels["store_id"], report.store_id),
        (labels["month"], report.month),
        (labels["version"], version.version_no),
        (labels["revision_id"], version.revision_id),
        (labels["timezone"], timezone.key),
        (labels["reason"], translated("reason", version.reason_code)),
        (
            labels["published_at"],
            version.created_at.astimezone(timezone).isoformat(
                sep=" ", timespec="seconds"
            ),
        ),
        (
            labels["confirmation"],
            labels["confirmed" if version.confirmed_at else "unconfirmed"],
        ),
        (
            labels["confirmed_at"],
            version.confirmed_at.astimezone(timezone).isoformat(
                sep=" ", timespec="seconds"
            )
            if version.confirmed_at
            else None,
        ),
        (labels["confirmed_by"], version.confirmed_by),
        (labels["status"], translated("state", report.status)),
        (
            labels["issues"],
            "、".join(translated("issue", issue) for issue in report.issues) or None,
        ),
    ]
    measures = [
        (labels[field], getattr(report, field)) for field in VERSION_AMOUNT_FIELDS
    ]
    write_rows(
        summary,
        [*metadata, (), (labels["measure"], labels["amount"]), *measures],
        (30, 47),
        headers=(1, len(metadata) + 2),
    )

    expenses = workbook.create_sheet(labels["expenses"])
    expense_headers = (
        "expense_category",
        "oa_amount",
        "manual_amount",
        "effective_amount",
        "effective_source",
        "sync_state",
    )
    expense_rows = [
        (
            translated("expense", item.category),
            item.oa_amount,
            item.manual_amount,
            item.effective_amount,
            translated("state", item.effective_source),
            translated("state", item.sync_state),
        )
        for item in report.expense_items
    ]
    write_rows(
        expenses,
        [tuple(labels[key] for key in expense_headers), *expense_rows],
        (24, 18, 18, 18, 16, 16),
    )
    expenses.freeze_panes = "A2"

    if report.revenue_by_currency or report.refunds_by_currency:
        currencies = workbook.create_sheet(labels["currencies"])
        currency_headers = (
            "kind",
            "currency",
            "original",
            "converted",
            "rate",
            "rate_revision",
            "rate_quote_date",
            "rate_source",
            "rate_status",
        )

        def evidence(item):
            return (
                item.rate_to_cny,
                item.rate_revision,
                item.rate_quote_date.isoformat() if item.rate_quote_date else None,
                translated("rate_source", item.rate_source)
                if item.rate_source
                else None,
                labels[
                    "rate_status.provisional"
                    if item.rate_is_provisional
                    else "rate_status.fixed"
                ]
                if item.rate_is_provisional is not None
                else None,
            )

        currency_rows = [
            (
                labels["sale"],
                item.currency,
                item.known_original_amount,
                item.amount_cny,
                *evidence(item),
            )
            for item in report.revenue_by_currency
        ] + [
            (
                labels["refund"],
                item.currency,
                item.original_amount,
                item.amount_cny,
                *evidence(item),
            )
            for item in report.refunds_by_currency
        ]
        write_rows(
            currencies,
            [tuple(labels[key] for key in currency_headers), *currency_rows],
            (14, 12, 20, 22, 20, 16, 16, 20, 16),
            rate_column=5,
        )
        currencies.freeze_panes = "A2"

    with BytesIO() as output:
        workbook.save(output)
        return output.getvalue()
