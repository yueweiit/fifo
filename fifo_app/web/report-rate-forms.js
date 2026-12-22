import { t } from './strings.js';
import { badge, button, escape, money, plain, table, translated } from './ui.js';

const headers = (...keys) => keys.map((key) => t(key));

export function displayRate(amount) {
  return amount == null ? plain(null) : escape(new Intl.NumberFormat(document.documentElement.lang || undefined,
    { maximumFractionDigits: 8, useGrouping: false }).format(amount));
}

export function rateStatus(rate) {
  const status = rate.is_provisional ? 'provisional' : rate.status;
  return plain(translated('fxStatus', status));
}

export function reportRateTable(items, editable) {
  return table(headers('currency', 'fxMode', 'fxRateValue', 'fxQuoteDate', 'fxSource', 'status', 'actions'), items.map((rate) => [
    plain(rate.currency), plain(translated('fxMode', rate.mode)), displayRate(rate.rate_to_cny), plain(rate.quote_date),
    plain(translated('fxSource', rate.source)), rateStatus(rate),
    editable && rate.mode !== 'fixed' ? button(t('fxEdit'), 'report-rate-edit', 'link', `data-id="${escape(rate.currency)}"`) : plain(null),
  ]), [2]);
}

export function reportRateEvidence(report) {
  const sales = (report.revenue_by_currency || []).map((item) => ['receipts', item, item.known_original_amount]);
  const refunds = (report.refunds_by_currency || []).map((item) => ['refundAmount', item, item.original_amount]);
  const rows = [...sales, ...refunds].filter(([, item]) => item.currency !== 'CNY');
  if (!rows.length) return '';
  return table(headers('fxEvidenceKind', 'currency', 'fxOriginalAmount', 'fxRateValue', 'fxQuoteDate', 'fxSource', 'amountCny'),
    rows.map(([kind, item, original]) => [
      plain(t(kind)), plain(item.currency), money(original), displayRate(item.rate_to_cny), plain(item.rate_quote_date),
      item.rate_is_provisional ? badge('provisional') : plain(translated('fxSource', item.rate_source)), money(item.amount_cny),
    ]), [2, 3, 6]);
}
