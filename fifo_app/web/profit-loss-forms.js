import { t } from './strings.js';
import { badge, button, displayTime, empty, escape, money, plain, table, translated } from './ui.js';

const headers = (...keys) => keys.map((key) => t(key));
const amountLabels = {
  revenue_cny: 'receipts', refunds_cny: 'refundAmount', net_revenue_cny: 'netRevenue',
  actual_fifo_cost_cny: 'reportActualFifoCost', estimated_fifo_cost_cny: 'reportEstimatedFifoCost', fifo_sales_cost_cny: 'salesCost',
  return_cost_reversal_cny: 'reportReturnCostReversal', cancel_actual_cost_reversal_cny: 'cancelActualReversal',
  cancel_estimated_cost_reversal_cny: 'cancelEstimatedReversal', net_sales_cost_cny: 'netCost', gross_profit_cny: 'grossProfit',
  regular_impairment_cny: 'regularImpairment', cancel_impairment_catchup_cny: 'cancelImpairmentCatchup',
  inventory_impairment_cny: 'inventoryImpairment', operating_expenses_cny: 'expenses', operating_profit_cny: 'operatingProfit',
};

export function calculationStatus(status) {
  return status === 'pending' ? `<span class="badge warn dot">${escape(t('calculationPending'))}</span>` : badge(status);
}

export const reportAmount = (value) => value == null ? `<span class="muted">${escape(t('calculationPending'))}</span>` : money(value);

const percentFormat = new Intl.NumberFormat('zh-CN', {
  style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2,
});
export const percent = (value) => value == null ? plain(null) : escape(percentFormat.format(value));

const statementSubjects = [
  ['net_revenue_cny', 'netRevenue', 'reportRevenueBasis'],
  ['net_sales_cost_cny', 'netCost', 'reportCostBasis'],
  ['gross_profit_cny', 'grossProfit'],
  ['gross_margin', 'reportGrossRate'],
  ['operating_expenses_cny', 'expenses', 'reportExpenseBasis'],
  ['inventory_impairment_cny', 'inventoryImpairment'],
  ['operating_profit_cny', 'operatingProfit'],
];

export function profitStatementTable(statement) {
  const rows = statementSubjects.map(([key, label, note]) => {
    const values = statement.amounts[key];
    const format = key === 'gross_margin' ? percent : reportAmount;
    return [key === 'gross_profit_cny' || key === 'operating_profit_cny'
      ? `<strong class="report-total">${escape(t(label))}</strong>` : escape(t(label)),
    format(values.current), format(values.previous), format(values.year_to_date), note ? escape(t(note)) : plain(null)];
  });
  return `<div class="report-table">${table(
    headers('reportSubject', 'reportCurrentPeriod', 'reportPreviousPeriod', 'reportYearToDate', 'reportRemark'),
    rows, [1, 2, 3])}</div>`;
}

export function storeStatementTable(report, storeLabels) {
  const pending = report.totals_including_unallocated;
  const pendingAmount = report.unallocated_impairment_cny;
  const columns = [...storeLabels, ...(pending ? [t('unallocated')] : []), t('reportTotal'), t('reportShare')];
  const totals = pending || report.totals;
  const rows = statementSubjects.map(([key, label]) => {
    const value = (amounts) => key === 'gross_margin'
      ? (amounts.gross_profit_cny == null || !Number(amounts.net_revenue_cny)
        ? null : Number(amounts.gross_profit_cny) / Number(amounts.net_revenue_cny))
      : amounts[key];
    const format = key === 'gross_margin' ? percent : reportAmount;
    const allocation = pending && key === 'inventory_impairment_cny' ? reportAmount(pendingAmount) :
      pending && key === 'operating_profit_cny' ? reportAmount(-Number(pendingAmount)) : plain(null);
    const total = value(totals);
    const share = total == null || key === 'gross_margin' || !Number(totals.net_revenue_cny)
      ? null : Number(total) / Number(totals.net_revenue_cny);
    return [key === 'operating_profit_cny' ? `<strong class="report-total">${escape(t(label))}</strong>` : escape(t(label)),
      ...report.stores.map(({ amounts }) => format(value(amounts))), ...(pending ? [allocation] : []),
      format(total), percent(share)];
  });
  return `<div class="report-table">${table(
    [t('reportSubject'), ...columns], rows, Array.from({ length: columns.length }, (_, index) => index + 1),
  )}</div>`;
}

export function profitLossTotals(report) {
  return [
    ['netRevenue', reportAmount(report.net_revenue_cny)], ['grossProfit', reportAmount(report.gross_profit_cny)],
    ['expenses', reportAmount(report.operating_expenses_cny)], ['operatingProfit', reportAmount(report.operating_profit_cny)],
  ];
}

export function profitLossCostDetails(report) {
  return [
    ['receipts', reportAmount(report.revenue_cny)], ['refundAmount', reportAmount(report.refunds_cny)],
    ['salesCost', reportAmount(report.fifo_sales_cost_cny)], ['backCost', reportAmount(report.return_cost_reversal_cny)],
    ['cancelActualReversal', reportAmount(report.cancel_actual_cost_reversal_cny)], ['cancelEstimatedReversal', reportAmount(report.cancel_estimated_cost_reversal_cny)],
    ['netCost', reportAmount(report.net_sales_cost_cny)], ['inventoryImpairment', reportAmount(report.inventory_impairment_cny)],
    ['regularImpairment', reportAmount(report.regular_impairment_cny)], ['cancelImpairmentCatchup', reportAmount(report.cancel_impairment_catchup_cny)],
    ['status', calculationStatus(report.status)],
  ];
}

export const issueText = (issues = []) => issues.map((code) => escape(t(`issue.${code}`, {}, t('unknownReportIssue', { code })))).join(' · ');

export function reportIssues(report) {
  if (!report.issues?.length) return '';
  return `<div class="report-note">${escape(t('reportIssues'))} · ${issueText(report.issues)}</div>`;
}

export function profitLossExpenses(report, actions) {
  const columns = headers('expenseCategory', 'oaAmount', 'manualAmount', 'effectiveAmount', 'effectiveSource');
  if (actions) columns.push(t('actions'));
  return table(columns, report.expense_items.map((item) => [
    plain(translated('expense', item.category)), money(item.oa_amount), money(item.manual_amount), money(item.effective_amount),
    item.effective_source === 'pending' ? badge(item.sync_state) : badge(item.effective_source),
    ...(actions ? [actions(item)] : []),
  ]), [1, 2, 3]);
}

export const reportVersionName = (version) => t('reportVersionNumber', { number: version.version_no });

export function versionDetails(version, timezone) {
  return [
    ['reportVersion', plain(reportVersionName(version))], ['reportPublishedAt', displayTime(version.created_at, timezone)],
    ['reportChangeReason', plain(translated('reportReason', version.reason_code))],
    ['reportConfirmationState', plain(t(version.confirmed_at ? 'reportConfirmed' : 'reportUnconfirmed'))],
    ...(version.confirmed_at ? [['reportConfirmedAt', displayTime(version.confirmed_at, timezone)]] : []),
  ];
}

export function versionTable(rows, timezone, selected) {
  return table(headers('reportVersionSelect', 'reportVersion', 'reportPublishedAt', 'reportChangeReason', 'netCost', 'inventoryImpairment',
    'operatingProfit', 'reportConfirmationState', 'actions'), rows.map((version) => [
    `<input type="checkbox" data-task-change="report-version-selection" value="${escape(version.revision_id)}"
      aria-label="${escape(t('reportSelectVersion', { version: reportVersionName(version) }))}" ${selected.has(version.revision_id) ? 'checked' : ''}>`,
    plain(reportVersionName(version)), displayTime(version.created_at, timezone), plain(translated('reportReason', version.reason_code)),
    money(version.net_sales_cost_cny), money(version.inventory_impairment_cny), money(version.operating_profit_cny),
    plain(t(version.confirmed_at ? 'reportConfirmed' : 'reportUnconfirmed')),
    button(t('reportViewVersion'), 'report-version-detail', 'link', `data-id="${escape(version.revision_id)}"`),
  ]), [4, 5, 6], empty('reportNoVersions'));
}

export function versionComparisonTable(result) {
  const locale = document.documentElement.lang || undefined;
  const format = new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 6 });
  const signed = new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 6, signDisplay: 'exceptZero' });
  const value = (formatter, amount) => amount == null ? plain(null) : escape(formatter.format(amount));
  return table([
    t('reportComparisonItem'), t('reportBaseVersion', { version: reportVersionName(result.base) }),
    t('reportComparisonVersion', { version: reportVersionName(result.comparison) }), t('reportDifference'),
  ], result.items.map((row) => [
    plain(t(amountLabels[row.field] || row.field)), value(format, row.base_amount), value(format, row.comparison_amount), value(signed, row.difference),
  ]), [1, 2, 3]);
}
