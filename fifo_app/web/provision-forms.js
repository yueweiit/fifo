import { t } from './strings.js';
import { button, empty, escape, field, plain, quantity, selectField, table } from './ui.js';

const rates = [['stable_rate', 'provisionStableRate'], ['new_rate', 'provisionNewRate'], ['cap_rate', 'provisionCapRate']];
const types = ['stable', 'new', 'exempt'];
const percentInput = 'inputmode="decimal" pattern="(?:[0-9]{1,2}(\\.[0-9]{1,6})?|100(\\.0{1,6})?)" required';

const percent = (value) => new Intl.NumberFormat(document.documentElement.lang || undefined,
  { style: 'percent', maximumFractionDigits: 6 }).format(value);
const percentValue = (rate) => (Number(rate) * 100).toFixed(6).replace(/\.?0+$/, '');
const rateValue = (percentText) => {
  const [units, fraction = ''] = percentText.split('.');
  const digits = units.padStart(3, '0');
  return `${digits[0]}.${digits.slice(1)}${fraction}`;
};

export function provisionDetails(item) {
  const values = item.product_type ? [
    ['provisionProductType', plain(t(`provisionType.${item.product_type}`))], ['provisionSafeQty', quantity(item.safe_qty)],
  ] : rates.map(([name, label]) => [label, plain(percent(item[name]))]);
  return [['provisionEffectiveDate', plain(item.effective_on || t('provisionDefault'))], ...values];
}

export function provisionHistory(schedule, edit = false) {
  const dates = new Set();
  const labels = provisionDetails(schedule.current).map(([label]) => label);
  const rows = schedule.history.map((item) => {
    const replaced = dates.has(item.effective_on);
    dates.add(item.effective_on);
    const state = replaced ? 'provisionReplaced' : item.id === schedule.current.id ? 'provisionActive' :
      item.effective_on > schedule.business_date ? 'provisionScheduled' : 'provisionPast';
    const change = edit && !replaced && item.effective_on >= schedule.earliest_on ?
      button(t('edit'), 'provision-policy-edit', 'link', `data-value="${escape(item.effective_on)}"`) : '';
    return [...provisionDetails(item).map(([, value]) => value), plain(t(state)), plain(item.reason), ...(edit ? [change] : [])];
  });
  const headers = [...labels, 'status', 'provisionReason', ...(edit ? ['actions'] : [])].map((key) => t(key));
  return table(headers, rows, [], empty('provisionNoHistory')) + (schedule.has_more_history ?
    `<p class="section-pad help">${escape(t('provisionMoreHistory'))}</p>` : '');
}

export function provisionFields(schedule, date) {
  const basis = schedule.history.find((item) => item.effective_on <= date) || schedule.current;
  const values = schedule.product ? `
    ${selectField(t('provisionProductType'), 'product_type', types.map((type) => [type, t(`provisionType.${type}`)]), basis.product_type)}
    ${field(t('provisionSafeQty'), 'safe_qty', 'type="number" min="0" max="2147483647" step="1" required', basis.safe_qty)}
    <p class="help wide">${escape(t('provisionSafetyHint'))}</p>` :
    rates.map(([name, label]) => field(t('provisionPercentInput', { label: t(label) }), name, percentInput, percentValue(basis[name]))).join('');
  return `<div class="form-grid">${values}
    ${field(t('provisionEffectiveDate'), 'effective_on', `type="date" min="${escape(schedule.earliest_on)}" required`, date, true)}
    <p class="help wide">${escape(t('provisionEarliest', { date: schedule.earliest_on }))}</p></div>`;
}

export function provisionPayload(schedule, data) {
  const values = schedule.product ? { product_type: data.product_type, safe_qty: Number(data.safe_qty) } :
    Object.fromEntries(rates.map(([name]) => [name, rateValue(data[name])]));
  return { ...values, expected_version: schedule.latest_version, effective_on: data.effective_on, reason: data.reason };
}
