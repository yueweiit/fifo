import { t } from './strings.js';
import { button, displayTime, empty, errorText, escape, field, plain, quantity, request, revealDetail, selectField, table, textField } from './ui.js';

const bases = ['quantity', 'weight', 'volume', 'value'];
const manualBasis = (basis) => basis === 'weight' || basis === 'volume';
const cash = 'inputmode="decimal" pattern="[0-9]+([.][0-9]{1,6})?" required';
const measure = 'inputmode="decimal" pattern="[0-9]+([.][0-9]{1,8})?" required';

const number = (value, minimumFractionDigits, maximumFractionDigits) => escape(new Intl.NumberFormat(
  document.documentElement.lang || undefined, { minimumFractionDigits, maximumFractionDigits },
).format(value));
export const chargeMoney = (value) => number(value, 2, 6);
export const chargeCategory = (code) => t(`chargeCategory.${code}`);
export const chargeBasis = (code) => t(`chargeBasis.${code}`);
export const chargeState = (code) => t(`chargeState.${code}`);
const headers = (...keys) => keys.map((key) => t(key));

export function chargeRecordsTable(items, forBatch = false) {
  const amounts = forBatch ? ['chargeAllocatedAmount'] : ['chargeAllocationBasis', 'chargeAmount'];
  return table(headers('chargeSourceRef', 'chargeDocumentDate', 'chargeCategory', ...amounts, 'status', 'actions'), items.map((item) => [
    `<strong>${plain(item.source_ref)}</strong>`, plain(item.document_date), plain(chargeCategory(item.category)),
    ...(forBatch ? [chargeMoney(item.allocated_amount)] : [plain(chargeBasis(item.allocation_basis)), chargeMoney(item.amount)]),
    plain(chargeState(item.state)), button(t('details'), 'inbound-charge-detail', 'link', `data-id="${escape(item.id)}"`),
  ]), [forBatch ? 3 : 4], empty(forBatch ? 'batchChargesEmpty' : 'empty'));
}

export async function showBatchCharges(control, isCurrent, checkAccess) {
  const toggle = control.dataset.action === 'batch-charge-toggle';
  let panel = control.closest('.batch-charge-panel');
  if (toggle) {
    const key = control.getAttribute('aria-controls');
    if (key) {
      document.getElementById(key)?.closest('tr').remove();
      control.removeAttribute('aria-controls');
      control.setAttribute('aria-expanded', 'false');
      return;
    }
    const row = control.closest('tr');
    const detail = document.createElement('tr');
    detail.className = 'batch-charge-row';
    const cell = detail.insertCell();
    cell.colSpan = row.cells.length;
    panel = document.createElement('div');
    panel.className = 'batch-charge-panel stack';
    panel.id = `batch-charges-${control.dataset.id}`;
    panel.dataset.batchId = control.dataset.id;
    panel.tabIndex = -1;
    panel.setAttribute('aria-live', 'polite');
    cell.append(panel);
    row.after(detail);
    control.setAttribute('aria-controls', panel.id);
    control.setAttribute('aria-expanded', 'true');
  }

  const before = control.dataset.before || '';
  panel.innerHTML = empty('loading');
  const marker = panel.firstElementChild;
  const current = () => marker.isConnected && isCurrent();
  try {
    const data = await request('/inbound-charges', { params: { batch_id: panel.dataset.batchId, before_id: before } });
    if (!current()) return;
    await checkAccess();
    if (!current()) return;
    const results = chargeRecordsTable(data.items, true);
    const first = before ? button(t('chargeFirstPage'), 'batch-charge-page', 'link') : '';
    const next = data.next_before_id ? button(t('next'), 'batch-charge-page', 'link', `data-before="${escape(data.next_before_id)}"`) : '';
    panel.innerHTML = results + (first || next ? `<div class="actions">${first}${next}</div>` : '');
  } catch (error) {
    if (!current()) return;
    if ([401, 403].includes(error.status)) await checkAccess(true);
    if (!current()) return;
    panel.innerHTML = `<p role="alert">${escape(errorText(error))}</p>${button(t('retry'), 'batch-charge-page', 'link', `data-before="${escape(before)}"`)}`;
  }
  if (!toggle) panel.focus({ preventScroll: true });
  revealDetail(panel.closest('tr'));
}

const batchValue = (row) => `<strong>${plain(row.batch_no)}</strong><br>${plain(row.product_name)}${row.local_sku ? ` · <span class="mono">${plain(row.local_sku)}</span>` : ''}`;
const basisName = (row, basis) => `${basis}_${row.id}`;
const batchAction = (row, action, label, disabled = false) => button(t(label), action, 'link',
  `data-id="${escape(row.id)}" aria-label="${escape(t('chargeBatchAction', { action: t(label), batch: row.batch_no }))}" ${disabled ? 'disabled' : ''}`);

export function chargeDraft(model) {
  const { draft, selected, candidates, next, trail, charge } = model;
  const basis = draft.allocation_basis;
  const manual = manualBasis(basis);
  const measureLabel = t(basis === 'weight' ? 'chargeBatchWeight' : 'chargeBatchVolume');
  const listed = table(headers('batch', 'receivedQuantity', 'actions'), candidates.map((row) => [
    batchValue(row), quantity(row.quantity), batchAction(row, 'charge-add-batch', selected.has(row.id) ? 'chargeBatchSelected' : 'chargeAddBatch', selected.has(row.id)),
  ]), [1], empty('chargeNoBatches'));
  const picked = table([...headers('batch', 'receivedQuantity'), ...(manual ? [measureLabel] : []), ...headers('actions')],
    [...selected.values()].map((row) => [batchValue(row), quantity(row.quantity), ...(manual ? [
      `<input class="select" name="${escape(basisName(row, basis))}" ${measure} value="${escape(draft[basisName(row, basis)])}"
        aria-label="${escape(t('chargeBatchAction', { action: measureLabel, batch: row.batch_no }))}">`,
    ] : []), batchAction(row, 'charge-remove-batch', 'chargeRemoveBatch')]), [1], empty('chargeChooseBatches'));
  const sourceFields = charge ? '' : `
    ${field(t('chargeSourceRef'), 'source_ref', 'required maxlength="128"', draft.source_ref)}
    ${field(t('chargeDocumentDate'), 'document_date', 'type="date" required', draft.document_date)}
    ${selectField(t('chargeCategory'), 'category', ['shipping', 'other'].map((value) => [value, chargeCategory(value)]), draft.category)}`;
  return `<div class="form-grid">${sourceFields}
    ${field(t('chargeAmount'), 'amount', cash, draft.amount)}
    ${selectField(t('chargeAllocationBasis'), 'allocation_basis', bases.map((value) => [value, chargeBasis(value)]), basis, 'data-task-change="charge-basis"', true)}
    <p class="help wide">${escape(t(`chargeBasisHelp.${basis}`))}</p>
    ${charge ? textField(t('chargeChangeReason'), 'reason', '', draft.reason) : ''}</div>
    <section class="stack"><h3>${escape(t('chargePickedBatches'))}</h3>${picked}</section>
    <section class="stack"><h3>${escape(t('chargePickBatches'))}</h3><div class="tools"><div class="search">
      <input type="search" name="batch_search" maxlength="128" aria-label="${escape(t('findBatch'))}" value="${escape(draft.batch_search)}">
      ${button(t('search'), 'charge-find-batch')}</div></div>${listed}
      ${trail.length || next ? `<div class="actions">${button(t('previous'), 'charge-previous-batches', '', trail.length ? '' : 'disabled')}
        ${button(t('next'), 'charge-next-batches', '', next ? '' : 'disabled')}</div>` : ''}</section>`;
}

export function chargeDraftPayload(model) {
  const { source_ref, document_date, category, amount, allocation_basis, reason } = model.draft;
  const invoice = model.charge ? { action: 'correct', expected_revision: model.charge.revision_id, reason } : { source_ref, document_date, category };
  return { ...invoice, amount, allocation_basis, allocations: [...model.selected.values()].map((row) => ({ batch_id: row.id,
      ...(manualBasis(allocation_basis) ? { basis_value: model.draft[basisName(row, allocation_basis)] } : {}),
    })),
  };
}

export function chargeSummary(item) {
  return [
    ['chargeSourceRef', plain(item.source_ref)], ['chargeDocumentDate', plain(item.document_date)],
    ['chargeCategory', plain(chargeCategory(item.category))], ['chargeAllocationBasis', plain(chargeBasis(item.allocation_basis))],
    ['chargeAmount', chargeMoney(item.amount)], ['chargeAllocatedTotal', chargeMoney(item.allocated_total)],
    ...(item.state ? [['status', plain(chargeState(item.state))]] : []),
    ...(item.previous_amount != null ? [['chargePreviousTotal', chargeMoney(item.previous_amount)]] : []),
    ...(item.affected_months?.length ? [['chargeAffectedMonths', plain(item.affected_months.join('、'))]] : []),
  ];
}

export function chargeBreakdown(item) {
  return table(headers('batch', 'receivedQuantity', 'chargeBasisValue', 'chargeAllocatedAmount', 'chargeUnitFee', 'unitCost', 'chargeNewUnitCost'),
    item.lines.map((row) => [batchValue(row), quantity(row.receipt_qty),
      `${number(row.basis_value, 0, 8)} ${escape(t(`chargeUnit.${row.basis_unit}`))}`,
      chargeMoney(row.allocated_amount), chargeMoney(row.unit_fee), chargeMoney(row.old_unit_cost), chargeMoney(row.new_unit_cost),
    ]), [1, 2, 3, 4, 5, 6]);
}

export function chargeDifferences(item) {
  return table(headers('batch', 'chargeBasisValue', 'chargePriorShare', 'chargeNewShare', 'chargeDifference', 'chargeNewUnitCost'),
    item.changes.map((row) => [batchValue(row), row.included ? `${number(row.basis_value, 0, 8)} ${escape(t(`chargeUnit.${row.basis_unit}`))}` : plain(null),
      chargeMoney(row.previous_amount), chargeMoney(row.allocated_amount), chargeMoney(row.difference), chargeMoney(row.new_unit_cost),
    ]), [1, 2, 3, 4, 5]);
}

export function chargeHistory(item, timezone) {
  return table(headers('time', 'status', 'chargeAmount', 'chargeChangeReason', 'actions'), item.history.map((row) => [
    displayTime(row.recorded_at, timezone), plain(chargeState(row.state)), chargeMoney(row.amount), plain(row.reason),
    row.revision_id === item.revision_id ? '' : button(t('chargeViewVersion'), 'inbound-charge-version', 'link',
      `data-id="${escape(item.id)}" data-value="${escape(row.revision_id)}"`),
  ]), [2]);
}
