import { t } from './strings.js';
import { badge, button, displayTime, empty, escape, field, money, plain, quantity, selectField, stateText, table } from './ui.js';

const headers = (...keys) => keys.map((key) => t(key));
const units = (min) => `type="number" min="${min}" max="2147483647" step="1" required`;
const priced = 'inputmode="decimal" pattern="[0-9]+(\\.[0-9]{1,4})?"';
const memo = (key, name, value, required = false) => `<label class="field wide"><span>${escape(t(key))}</span><textarea name="${name}" maxlength="500" ${required ? 'required' : ''}>${escape(value)}</textarea></label>`;
export const signedQuantity = (value) => (Number(value) > 0 ? '+' : '') + quantity(value);
export const warehouseState = (value) => ({ pending: 'warehouse_pending', posted: 'warehouse_posted', stale: 'warehouse_stale' })[value] || value;
export const warehouseBadge = (value) => badge(warehouseState(value), value === 'posted' || value === 'no_change' ? 'ok' : ['pending', 'stale'].includes(value) ? 'warn' : '');
export const warehouseMode = (value) => value === 'direct' ? 'warehouse_direct' : value;

function values(items) {
  return `<dl class="key-details">${items.map(([key, value]) => `<div><dt>${escape(t(key))}</dt><dd>${value}</dd></div>`).join('')}</dl>`;
}

export function warehouseProductPicker(page, selected, change = '', catalog = false) {
  const hint = t(catalog ? 'findReceiptCatalog' : 'findProduct');
  const items = page.items.map((item) => [
    item.id, [item.name, catalog ? item.code : item.local_sku, catalog ? item.specification : null].filter(Boolean).join(' · '),
  ]);
  return `<div class="wide stack" data-product-picker="${catalog ? 'catalog' : 'local'}">
    <div class="tools"><div class="search">
      <input type="search" data-product-search maxlength="128" aria-label="${escape(hint)}"
        placeholder="${escape(hint)}" value="${escape(page.search)}">
      ${button(t('search'), 'warehouse-find-product')}</div>
      <div class="actions">${button(t('previous'), 'warehouse-product-previous', 'link', page.trail.length ? '' : 'disabled')}
      ${button(t('next'), 'warehouse-product-next', 'link', page.next ? '' : 'disabled')}</div></div>
    ${selectField(t(catalog ? 'catalogItems' : 'product'), catalog ? 'catalog_item_id' : 'product_id',
      [['', t(catalog ? 'chooseReceiptCatalog' : 'fieldProduct')], ...items], selected,
      `required${change ? ` data-task-change="${escape(change)}"` : ''}`, true)}
    ${!page.matched ? `<small class="help" role="status">${escape(t('empty'))}</small>` : ''}
  </div>`;
}

export function warehousePicker(mode, page) {
  return `<div class="form-grid">
    ${warehouseProductPicker(page)}
    ${mode === 'adjustment' ? selectField(t('type'), 'kind', [['adjustment_in', stateText('adjustment_in')], ['adjustment_out', stateText('adjustment_out')]], 'adjustment_in', `aria-label="${escape(t('type'))}"`, true) : ''}
  </div>`;
}

function lookupBatch(draft) {
  return `<div class="form-grid">${field(t('lookupStockBatch'), 'lookup_batch', 'maxlength="64"', draft.lookup_batch)}
    <div class="form-field-action">${button(t('addWarehouseBatch'), 'warehouse-add-batch')}</div></div>`;
}

export function warehouseDraft(model, timezone) {
  const { basis, mode, draft, kind } = model;
  const current = values([['stockBook', quantity(basis.book_qty)], ['stockPhysical', quantity(basis.batch_remaining_qty)], ['stockShort', quantity(basis.unmatched_qty)]]);
  if (mode === 'count') {
    const rows = basis.batches.map((batch) => [plain(batch.batch_no), displayTime(batch.received_at, timezone), quantity(batch.remaining_qty),
      `<input class="select stock-qty" name="count_${escape(batch.id)}" ${units(0)} aria-label="${escape(t('countBatchLabel', { batch: batch.batch_no }))}" value="${escape(draft[`count_${batch.id}`])}">`]);
    return `${current}<p class="help">${escape(t('countSellableNote'))}</p>
      ${table(headers('batch', 'receivedAt', 'remaining', 'actualSellable'), rows, [2, 3])}${lookupBatch(draft)}
      <details class="details-block" ${Number(draft.untraced_qty) > 0 ? 'open' : ''}><summary>${escape(t('untracedGain'))}</summary>
        <div class="form-grid">${field(t('quantity'), 'untraced_qty', units(0), draft.untraced_qty || '0')}
        ${field(t('adjustmentUnitCost'), 'unit_cost', priced, draft.unit_cost)}
        ${memo('adjustmentCostEvidence', 'cost_reference', draft.cost_reference)}</div></details>
      ${memo('adjustmentReason', 'reason', draft.reason)}`;
  }
  const increase = kind === 'adjustment_in';
  const batchOptions = basis.batches.filter((batch) => increase || Number(batch.remaining_qty) > 0).map((batch) => [batch.id, `${batch.batch_no} · ${t('remaining')} ${batch.remaining_qty}`]);
  if (increase) batchOptions.unshift(['', t('untracedGain')]);
  else batchOptions.unshift(['', t('selectAdjustmentBatch')]);
  const known = Boolean(draft.batch_id);
  const batchLabel = t(increase ? 'originBatch' : 'batch');
  return `${current}${increase ? lookupBatch(draft) : ''}<div class="form-grid">
    ${selectField(batchLabel, 'batch_id', batchOptions, draft.batch_id, `data-task-change="warehouse-source" aria-label="${escape(batchLabel)}" ${increase ? '' : 'required'}`, true)}
    ${field(t('quantity'), 'quantity', units(1), draft.quantity)}
    ${increase ? (known ? field(t('legacyAge'), 'prior_stock_days', units(0), draft.prior_stock_days) :
      field(t('adjustmentUnitCost'), 'unit_cost', `${priced} required`, draft.unit_cost)) : ''}
    ${increase ? memo('adjustmentCostEvidence', 'cost_reference', draft.cost_reference, true) : ''}
    ${memo('adjustmentReason', 'reason', draft.reason, true)}</div>`;
}

export function warehousePayload(formNode, model) {
  const data = new FormData(formNode);
  const common = { product_id: model.product.id, basis_version: model.basis.basis_version, request_key: model.key };
  const reason = data.get('reason').trim();
  if (model.mode === 'count') {
    const count = Number(data.get('untraced_qty'));
    const payload = { ...common, batches: model.basis.batches.map((batch) => ({
      batch_id: batch.id, actual_qty: Number(data.get(`count_${batch.id}`)),
    })), untraced_qty: count, reason: reason || null };
    if (count) {
      payload.unit_cost = data.get('unit_cost').trim();
      payload.cost_reference = data.get('cost_reference').trim();
    }
    return payload;
  }
  const selected = data.get('batch_id');
  const payload = { ...common, kind: model.kind, quantity: Number(data.get('quantity')), reason };
  if (model.kind === 'adjustment_out') return { ...payload, batch_id: selected };
  payload.cost_reference = data.get('cost_reference').trim();
  return selected ? { ...payload, origin_batch_id: selected, prior_stock_days: Number(data.get('prior_stock_days')) } :
    { ...payload, unit_cost: data.get('unit_cost').trim() };
}

export function countDetails(item, state) {
  const timezone = state.timezone;
  const canVerify = state.context.permissions.includes('inventory.count.review') && item.actor_id !== state.context.actor.id &&
    item.state === 'posted' && item.batches.some((batch) => Number(batch.qty_delta) < 0);
  const rows = item.batches.map((batch) => [plain(batch.batch_no), quantity(batch.batch_remaining_qty), quantity(batch.actual_qty), signedQuantity(batch.qty_delta)]);
  if (item.untraced_qty) rows.push([plain(t('untracedGain')), quantity(0), quantity(item.untraced_qty), signedQuantity(item.untraced_qty)]);
  return `${values([['product', plain(item.product_name)], ['countedAt', displayTime(item.counted_at, timezone)], ['status', warehouseBadge(item.state)],
    ['stockBook', quantity(item.book_qty)], ['stockPhysical', quantity(item.batch_remaining_qty)], ['stockShort', quantity(item.unmatched_qty)],
    ['actualSellable', quantity(item.actual_qty)], ['stockDelta', signedQuantity(item.qty_delta)], ['operator', plain(item.maker_name)]])}
    ${item.reason ? `<p>${plain(item.reason)}</p>` : ''}${table(headers('batch', 'remaining', 'actualSellable', 'stockDelta'), rows, [1, 2, 3], empty('countNoBatches'))}
    <div class="form-footer">${item.adjustment_id ? button(t('relatedAdjustment'), 'warehouse-adjustment-detail', '', `data-id="${escape(item.adjustment_id)}"`) : ''}
    ${button(t('countReviewRecords'), 'count-review-list', '', `data-id="${escape(item.id)}"`)}
    ${canVerify ? button(t('recordCountEvidence'), 'count-enter-evidence', 'primary', `data-id="${escape(item.id)}"`) : ''}</div>`;
}

export function adjustmentDetails(item, state) {
  const timezone = state.timezone;
  const reviewer = state.context.permissions.includes(item.kind === 'count_delta' ? 'inventory.count.review' : 'inventory.adjustment.review');
  const someoneElse = state.context.actor.id !== item.actor_id;
  const reviewable = reviewer && someoneElse && ['pending', 'stale'].includes(item.state);
  const approve = reviewable && item.state === 'pending' ? button(t('postReview'), 'warehouse-approve', 'primary', `data-id="${escape(item.id)}"`) : '';
  const reject = reviewable ? button(t('rejectReview'), 'warehouse-reject-dialog', '', `data-id="${escape(item.id)}"`) : '';
  const costVisible = item.lines.some((line) => line.unit_cost !== undefined);
  return `${values([['product', plain(item.product_name)], ['type', plain(stateText(item.kind))], ['status', warehouseBadge(item.state)],
    ['policyMode', badge(warehouseMode(item.approval_mode))], ['stockDelta', signedQuantity(item.qty_delta)], ['maker', plain(item.maker_name)], ['reviewer', plain(item.reviewer_name)],
    ['submittedAt', displayTime(item.recorded_at, timezone)], ['reviewedAt', displayTime(item.confirmed_at || item.rejected_at, timezone)]])}
    ${values([['adjustmentReason', plain(item.reason === 'stock_count' ? t('stockCounts') : item.reason)],
      ...(item.cost_reference ? [['adjustmentCostEvidence', plain(item.cost_reference)]] : []), ...(item.rejection_reason ? [['rejectNote', plain(item.rejection_reason)]] : [])])}
    ${table(headers('batch', 'originBatch', 'stockDelta', ...(costVisible ? ['unitCost'] : [])), item.lines.map((line) => [
      plain(line.qty_delta > 0 && item.state !== 'posted' ? t('newAdjustmentBatch') : line.batch_no),
      plain(line.source_batch_no || (line.qty_delta > 0 && item.state !== 'posted' ? line.batch_no : null)), signedQuantity(line.qty_delta),
      ...(costVisible ? [money(line.unit_cost)] : []),
    ]), [2, 3])}
    ${item.state === 'stale' ? `<p class="help">${escape(t('error.warehouse_basis_changed'))}</p>` : ''}
    ${!someoneElse && item.state === 'pending' ? `<p class="help">${escape(t('awaitOtherReviewer'))}</p>` : ''}
    ${approve || reject ? `<div class="form-footer">${reject}${approve}</div>` : ''}`;
}
