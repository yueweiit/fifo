"""Render the legacy finance workbook layout from current FIFO reports."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import Decimal, localcontext
from io import BytesIO

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import select

from fifo_app.access import IMPAIRMENT_COMPANY_READ
from fifo_app.costs import ZERO
from fifo_app.expenses import EXPENSE_PAYROLL
from fifo_app.financial_inventory import read_financial_stock
from fifo_app.monthly_report_excel import REPORT_EXPORT, excel_amount
from fifo_app.oa_client import month_start
from fifo_app.operations import (
    BusinessError,
    business_calendar,
    has_permission,
    permission_scopes,
    stores_with_permissions,
    utc_now,
)
from fifo_app.product_margin import PRODUCT_MARGIN_READ
from fifo_app.profit_loss import REPORT_READ, calculate_profit_loss, month_bounds
from fifo_app.provision_ledger import unallocated_accrual
from fifo_app.report_statements import (
    margin_rate,
    margin_statement,
    profit_statement,
    profit_values,
    sum_known,
)


STOCK_SHEET = "07-存货跌价准备明细表"
PROFIT_SHEET = "09-店铺损益表"
STORE_SHEET = "10-各店铺损益汇总表"
MARGIN_SHEET = "12-各产品线毛利分析表"
SKU_SHEET = "07-存货SKU汇总表"

STOCK_COLUMNS = (
    ("owner_name", "店铺"), ("local_sku", "SKU编码"), ("product_name", "商品名称"),
    ("received_on", "入库日期"), ("age_days", "已入库天数"), ("unit_cost", "单件到仓成本(元)"),
    ("original_qty", "原始入库数量"), ("original_cost", "原始入库成本金额(元)"),
    ("sold_qty", "累计销售出库数量"), ("sold_cost", "累计销售出库成本(元)"),
    ("remaining_qty", "现存库存数量"), ("provision_qty", "期末计提数量"),
    ("remaining_cost", "现存库存成本金额(元)"), ("rate", "累计跌价比例"),
    ("closing", "期末累计跌价准备(元)"), ("book_value", "账面价值(元)"),
    ("book_value_difference", "与上月末账面价值差额(元)"),
    ("retained_accrual", "本月计提（现存库存）(元)"), ("status", "状态"), ("note", "备注"),
    ("opening", "期初跌价准备余额(元)"), ("new", "本月计提总额(元)"),
    ("writeoff", "本月销售转销(元)"), ("transfer_in", "本月准备转入(元)"),
    ("transfer_out", "本月准备转出(元)"),
)
SKU_COLUMNS = (
    *STOCK_COLUMNS[:3], ("batch_count", "入库批次数"),
    *STOCK_COLUMNS[6:13], STOCK_COLUMNS[14], STOCK_COLUMNS[17],
    *STOCK_COLUMNS[15:17], ("note", "比较说明"), *STOCK_COLUMNS[20:],
)
STOCK_QUANTITIES = {"batch_count", "age_days", "original_qty", "sold_qty", "remaining_qty", "provision_qty"}
STOCK_TOTALS = {
    "batch_count", "original_qty", "original_cost", "sold_qty", "sold_cost",
    "remaining_qty", "provision_qty", "remaining_cost", "closing", "book_value",
    "book_value_difference", "retained_accrual", "opening", "new", "writeoff",
    "transfer_in", "transfer_out",
}
STOCK_WIDTHS = (18, 18, 28, 13, 12, 18, 14, 22, 18, 24, 15, 12, 23, 16, 25, 23, 25, 24, 18, 62, 24, 24, 24, 24, 24)

# Keep the established rows even where the order feed has no corresponding
# settlement or manual accounting subject.
PROFIT_ROWS = (
    ("一、营业收入", "net_revenue_cny", True, "销售实收减退款，按新版核算"),
    ("  商品销售收入", None, False, None),
    ("  运费收入", None, False, None),
    ("  其他收入（赔付）", None, False, None),
    ("  其他收入（手工）", None, False, None),
    ("减：营业成本（对应）", "net_sales_cost_cny", True, "FIFO 销售成本扣除回库及取消冲回"),
    ("  商品采购成本", None, False, None),
    ("  头程尾程物流成本", None, False, None),
    ("  入库其他成本", None, False, None),
    ("  关税及进口税费（正报）", None, False, None),
    ("  本地物流配送成本", None, False, None),
    ("  代发成本", None, False, None),
    ("  其他直接成本", None, False, None),
    ("毛利", "gross_profit_cny", True, None),
    ("毛利率", "gross_margin", True, None),
    ("减：税金及附加", None, False, None),
    ("减：销售费用（含样品）", "expense_payroll", True, "本表计入的销售费用为新版人员薪资"),
    ("  人员薪资", "expense_payroll", False, "来自新版 OA 或已确认的手工覆盖"),
    ("  广告推广费", None, False, None),
    ("  样品", None, False, None),
    ("  平台月费/年费", None, False, None),
    ("  仓储费用", None, False, None),
    ("  配送费", None, False, None),
    ("  平台罚款/赔偿", None, False, None),
    ("减：管理费用", "expense_management", True, "新版办公场地费用与分摊管理费用"),
    ("  房租+水电+网费", "expense_office_space", False, "取新版办公场地费用"),
    ("  平摊人事+财务管理费用", "expense_shared_admin", False, None),
    ("减：研发费用", None, False, None),
    ("减：财务费用", None, False, None),
    ("减：存货跌价净影响", "inventory_impairment_cny", True, "取新版本期新增跌价"),
    ("  本期存货跌价计提", "inventory_impairment_cny", False, None),
    ("信用减值损失", None, False, None),
    ("二、营业利润", "operating_profit_cny", True, "取新版经营损益"),
    ("加：营业外收入", None, False, None),
    ("减：营业外支出", None, False, None),
    ("减：所得税费用", None, False, None),
    ("三、净利润", None, True, "新版核算至经营损益"),
)

MARGIN_HEADERS = (
    "商品编码 / 名称", "本月出库数量", "本月营业收入", "本月营业成本", "本月毛利",
    "本月毛利率", "上月毛利率", "环比变化", "本年累计收入", "本年累计毛利", "累计毛利率", "备注",
)
AMOUNT = '¥#,##0.00;[Red]-¥#,##0.00;¥0.00'
PERCENT = "0.00%"
QUANTITY = "#,##0"
DATE = "yyyy-mm-dd"
STATUS = {"calculated": "已核算", "provisional": "含待核对或暂估", "pending": "待核算"}
GRID = Side(style="thin", color="D9E1F2")
BORDER = Border(left=GRID, right=GRID, top=GRID, bottom=GRID)


@dataclass
class FormattedSheet:
    sheet: Worksheet
    row: int = 0


def append_cells(sheet: FormattedSheet, values, formats=(), *, fill=None, bold=False):
    sheet.row += 1
    row = sheet.row
    font = Font(name="等线", size=10, bold=bold, color="FFFFFF" if row == 1 else "263746")
    background = PatternFill("solid", fgColor=fill) if fill else None
    for index, value in enumerate(values, 1):
        cell = sheet.sheet.cell(row, index)
        fmt = formats[index - 1] if index <= len(formats) else None
        if isinstance(value, Decimal):
            cell.value = excel_amount(round(value, 10) if fmt == PERCENT else value)
        elif isinstance(value, str):
            cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
        else:
            cell.value = value
        if isinstance(cell.value, str):
            cell.data_type = "s"
        if fmt is not None:
            cell.number_format = fmt
        cell.font = font
        cell.border = BORDER
        cell.alignment = Alignment(
            horizontal="center" if row == 1 else "right" if fmt in {AMOUNT, PERCENT, QUANTITY} else "left",
            vertical="center", wrap_text=fmt is None,
        )
        if background:
            cell.fill = background


def begin_sheet(workbook, title, headers, *, fill="1F4E78"):
    sheet = workbook.create_sheet(title)
    formatted = FormattedSheet(sheet)
    append_cells(formatted, headers, fill=fill, bold=True)
    sheet.row_dimensions[1].height = 30
    sheet.freeze_panes = "B2"
    sheet.sheet_view.showGridLines = False
    return formatted


def finish_sheet(formatted, widths, last_data_row):
    sheet = formatted.sheet
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    end = get_column_letter(len(widths))
    sheet.auto_filter.ref = f"A1:{end}{max(1, last_data_row)}"
    sheet.print_title_rows = "1:1"
    sheet.print_area = f"A1:{end}{formatted.row}"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True


def stock_records(lines):
    for line in lines:
        supported = line.remaining_cost is not None
        yield {
            **line.model_dump(exclude={"amounts"}),
            "provision_qty": None,
            "retained_accrual": None,
            "closing": line.amounts.closing_cny,
            "opening": line.amounts.opening_cny,
            "new": line.amounts.new_cny,
            "writeoff": line.amounts.writeoff_cny,
            "rate": margin_rate(line.amounts.closing_cny, line.remaining_cost) if line.book_value is not None else None,
            "status": "已作废" if line.voided else "待核对" if not supported else "在库" if line.remaining_qty else "已出库",
            "note": f"批次号：{line.batch_no}。",
        }


def stock_sheet(workbook, title, columns, widths, records, report_date, stock_scope):
    sheet = begin_sheet(workbook, title, [label for _, label in columns], fill="C00000")
    formats = tuple(
        QUANTITY if key in STOCK_QUANTITIES else PERCENT if key == "rate" else DATE if key == "received_on"
        else AMOUNT if key in STOCK_TOTALS or key == "unit_cost" else None
        for key, _ in columns
    )
    for item in records:
        append_cells(sheet, [item.get(key) for key, _ in columns], formats)
    last_data = sheet.row
    effective = [item for item in records if not item.get("voided")]
    append_cells(
        sheet,
        ["合计", *[
            sum_known(item.get(key) for item in effective) if key in STOCK_TOTALS else None
            for key, _ in columns[1:]
        ]],
        formats, fill="F2F2F2", bold=True,
    )
    previous = report_date.replace(day=1) - timedelta(days=1)
    append_cells(sheet, ["报告截止日", report_date.isoformat(), "上月末", previous.isoformat()])
    append_cells(sheet, ["存货范围", stock_scope])
    append_cells(sheet, [
        "说明", "实物库存按共享批次核算。单店归属金额不可用来扣减整个共享批次的成本。作废批次仅在批次明细保留。"
    ])
    append_cells(sheet, ["空值", "旧口径无对应事实、缺少读取授权或历史余额待核对时留空。"])
    finish_sheet(sheet, widths, last_data)


def sku_records(records):
    groups = defaultdict(list)
    for record in records:
        if not record["voided"]:
            groups[(record["owner_ids"], record["product_id"])].append(record)
    rows = []
    for group in groups.values():
        rows.append({
            **{key: group[0][key] for key in ("owner_name", "local_sku", "product_name")},
            **{key: sum_known(item.get(key) for item in group) for key in STOCK_TOTALS},
            "batch_count": len(group),
            "note": "按同一归属组合及共享商品汇总",
        })
    return rows


def period_value(statement, key, attr):
    if key == "expense_management":
        return sum_known(
            getattr(statement.amounts[name], attr) for name in ("expense_office_space", "expense_shared_admin")
        )
    return getattr(statement.amounts[key], attr) if key in statement.amounts else None


def profit_sheet(workbook, statement, platform, entity, report_date):
    sheet = begin_sheet(workbook, PROFIT_SHEET, ("项目", "本月金额", "上月金额", "本年累计", "备注"))
    periods = ("current", "previous", "year_to_date")
    for label, key, emphasis, note in PROFIT_ROWS:
        fmt = PERCENT if key == "gross_margin" else AMOUNT
        append_cells(
            sheet,
            (label, *(period_value(statement, key, attr) for attr in periods),
             note or ("新版未单列" if key is None else None)),
            (None, fmt, fmt, fmt, None), fill="EEF3F8" if emphasis else None, bold=emphasis,
        )
    last_data = sheet.row
    append_cells(sheet, ["店铺", statement.report.store_name])
    append_cells(sheet, ["所属平台", platform])
    append_cells(sheet, ["核算期间", statement.report.month])
    append_cells(sheet, ["账套 ID", str(entity)])
    append_cells(sheet, ["存货截止日", report_date.isoformat()])
    append_cells(sheet, ["核算状态", " / ".join([
        STATUS[statement.report.status],
        STATUS[statement.previous_status] if statement.previous_status else "无上月",
        STATUS[statement.year_to_date_status],
    ])])
    finish_sheet(sheet, (28, 16, 16, 16, 42), last_data)


def shop_value(data, key):
    if key == "expense_management":
        return sum_known(data.get(name) for name in ("expense_office_space", "expense_shared_admin"))
    return data.get(key)


def stores_sheet(workbook, shops, month, unassigned):
    show_pending = unassigned is not None and unassigned != ZERO
    names = [name for name, _ in shops]
    headers = ["项目", *names, *(["待分配"] if show_pending else []), "合计", "占比"]
    sheet = begin_sheet(workbook, STORE_SHEET, headers)
    sales = sum_known(data["net_revenue_cny"] for _, data in shops)
    margin = margin_rate(sum_known(data["gross_profit_cny"] for _, data in shops), sales)
    for label, key, emphasis, _ in PROFIT_ROWS:
        values = [shop_value(data, key) for _, data in shops]
        pending = (
            unassigned if key == "inventory_impairment_cny" else
            -unassigned if key == "operating_profit_cny" else None
        ) if show_pending else None
        total = margin if key == "gross_margin" else sum_known([
            *values, *([pending] if pending is not None else []),
        ])
        fmt = PERCENT if key == "gross_margin" else AMOUNT
        append_cells(
            sheet,
            [label, *values, *([pending] if show_pending else []), total,
             margin_rate(total, sales) if key != "gross_margin" else None],
            (None, *([fmt] * (len(headers) - 2)), PERCENT),
            fill="EEF3F8" if emphasis else None, bold=emphasis,
        )
    last_data = sheet.row
    append_cells(sheet, ["店铺数量", len(names)])
    append_cells(sheet, ["核算期间", month.isoformat()[:7]])
    append_cells(sheet, ["汇总范围", "、".join(names)])
    finish_sheet(sheet, (28, *([16] * (len(headers) - 2)), 14), last_data)


def margin_fields(current, previous, year):
    difference = current.rate - previous.rate if current.rate is not None and previous.rate is not None else None
    return (
        current.shipped, current.revenue, current.cost, current.profit,
        current.rate, previous.rate, difference, year.revenue, year.profit, year.rate,
    )


def margin_sheet(workbook, report, shop_names):
    sheet = begin_sheet(workbook, MARGIN_SHEET, MARGIN_HEADERS)
    formats = (None, QUANTITY, AMOUNT, AMOUNT, AMOUNT, PERCENT, PERCENT, PERCENT, AMOUNT, AMOUNT, PERCENT, None)
    for line in report.items:
        identity = " / ".join(part for part in (line.local_sku, line.product_name) if part)
        append_cells(
            sheet,
            (identity, *margin_fields(line.current, line.previous, line.year_to_date),
             "" if line.status == "calculated" else STATUS[line.status]),
            formats,
        )
    if report.unallocated_refunds:
        refund = report.unallocated_refunds
        previous = refund.previous.revenue
        note = "已确认退款的负向收入。上月净影响待核算。" if previous is None else (
            f"已确认退款的负向收入。上月净影响 {previous:,.2f} 元。"
        )
        append_cells(
            sheet,
            ("未归属退款", *margin_fields(refund.current, refund.previous, refund.year_to_date), note),
            formats,
        )
    append_cells(
        sheet, ("合计", *margin_fields(*(report.totals[key] for key in ("current", "previous", "year_to_date"))), ""),
        formats, fill="EEF3F8", bold=True,
    )
    last_data = sheet.row
    append_cells(sheet, ["核算期间", report.month])
    append_cells(sheet, ["店铺范围", "、".join(shop_names)])
    append_cells(sheet, ["核算状态", STATUS[report.status]])
    finish_sheet(sheet, (24, 12, 16, 16, 16, 14, 14, 14, 16, 16, 14, 48), last_data)


def financial_attachment(connection, tables, actor, store_id, month_value, report_date):
    permissions = (REPORT_READ, EXPENSE_PAYROLL, REPORT_EXPORT)
    shops = stores_with_permissions(connection, tables, actor, *permissions)
    selected = next((shop for shop in shops if shop.id == store_id), None)
    margin_access = {shop.id for shop in stores_with_permissions(connection, tables, actor, PRODUCT_MARGIN_READ)}
    if selected is None or store_id not in margin_access:
        raise BusinessError("report_permission_denied", 403)
    entity, _, timezone = business_calendar(connection, tables)
    month = month_start(month_value)
    today = utc_now().replace(tzinfo=UTC).astimezone(timezone).date()
    if month.year < 1000:
        raise BusinessError("report_month_out_of_range", 422)
    if month > today:
        raise BusinessError("financial_attachment_date_in_future", 422)
    _, _, month_end = month_bounds(month, timezone)
    report_date = report_date or min(today, month_end)
    company_stock = has_permission(connection, tables, actor, IMPAIRMENT_COMPANY_READ)
    stock_store_id = None if company_stock else store_id
    company_profit = set(permissions) <= permission_scopes(connection, tables, actor).all_stores
    include_summary = company_profit or len(shops) > 1
    margin_shops = [shop for shop in shops if shop.id in margin_access]
    with localcontext(prec=48):
        lines = read_financial_stock(connection, tables, actor, report_date, stock_store_id)
        statement = profit_statement(connection, tables, entity, store_id, selected.name, month, timezone)
        shop_values = [
            (shop.name, profit_values(
                statement.report if shop.id == store_id else
                calculate_profit_loss(connection, tables, entity, shop.id, shop.name, month, timezone)
            ))
            for shop in shops
        ] if include_summary else []
        unassigned = (
            unallocated_accrual(connection, tables, month, min(month_end, today))
            if company_profit and company_stock else None
        )
        margin = margin_statement(connection, tables, entity, timezone, margin_shops, month)
        store = tables["store"]
        platform = connection.scalar(select(store.c.platform).where(store.c.id == store_id))
        workbook = Workbook()
        workbook.remove(workbook.active)
        records = list(stock_records(lines))
        stock_scope = "账套共享库存" if company_stock else selected.name
        stock_sheet(workbook, STOCK_SHEET, STOCK_COLUMNS, STOCK_WIDTHS, records, report_date, stock_scope)
        profit_sheet(workbook, statement, platform, entity, report_date)
        if include_summary:
            stores_sheet(workbook, shop_values, month, unassigned)
        margin_sheet(workbook, margin, [shop.name for shop in margin_shops])
        stock_sheet(
            workbook, SKU_SHEET, SKU_COLUMNS, tuple(36 if i in (3, 16) else 23 for i in range(1, 22)),
            sku_records(records), report_date, stock_scope,
        )
        with BytesIO() as output:
            workbook.save(output)
            return report_date, output.getvalue()
