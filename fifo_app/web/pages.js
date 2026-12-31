import { t } from './strings.js';
import { icon } from './icons.js';
import { orderTable } from './order-rows.js';
import { reviewStateText, reviewTable } from './count-review.js';
import { chargeCategory, chargeMoney, chargeRecordsTable } from './inbound-charge-forms.js';
import { calculationStatus, issueText, percent, profitLossCostDetails, profitLossExpenses, profitLossTotals, profitStatementTable, reportAmount, reportIssues, storeStatementTable } from './profit-loss-forms.js';
import { reportRateEvidence } from './report-rate-forms.js';
import { provisionDetails, provisionHistory } from './provision-forms.js';
import { badge, button, displayTime, empty, errorText, escape, localNow, money, options, plain, quantity, request, stateText, storeLabel, table, translated } from './ui.js';
import { signedQuantity, warehouseBadge, warehouseMode, warehouseState } from './stock-forms.js';

export const has = (state, code) => state.context?.permissions.includes(code);
export const ALL_STORES = 'all';
export const shop = (state, id = state.store) => state.context?.stores.find((item) => item.id === id);
export const allowed = (state, code, id = state.store) => shop(state, id)?.permissions.includes(code);
export const storesAllowed = (state, ...codes) => (state.context?.stores || []).filter(
  ({ permissions }) => codes.every((code) => permissions.includes(code)));
export const skuMappingStores = (state) => storesAllowed(state, 'sales.sku_rule.manage').filter((item) => item.active);
export const canCancelShipment = (state, storeId) => state.context?.auth_kind === 'session' && (
  storeId ? allowed(state, 'inventory.cancel.confirm', storeId) && allowed(state, 'sales.orders.read', storeId) :
    storesAllowed(state, 'inventory.cancel.confirm', 'sales.orders.read').length > 0);
export const canMatchReturn = (state) => storesAllowed(state, 'inventory.return.confirm', 'sales.orders.read').length > 0;
const manageAccess = (state) => has(state, 'settings.manage_access');
const readAudit = (state) => manageAccess(state) && has(state, 'audit.read');
const readSettings = (state) => manageAccess(state) || has(state, 'settings.read');
const manageWarehouse = (state) => has(state, 'settings.warehouse_policy.manage');
const manageProvisionPolicy = (state) => has(state, 'settings.provision_policy.manage');
const canSee = (state, code) => state.context?.stores.some((store) => store.permissions.includes(code));
const manageStoreCurrencies = (state) => canSee(state, 'store.currency.manage');
const manageStoreAliases = (state) => canSee(state, 'store.alias.manage');
const canSeeImpairment = (state) => has(state, 'reports.impairment.company.read') || canSee(state, 'reports.impairment.read');
export const routeAllowed = (state, route) => ({
  products: has(state, 'catalog.read'), inventory: has(state, 'catalog.read') && has(state, 'inventory.read'),
  sales: canSee(state, 'sales.orders.read'), settings: readSettings(state) || manageStoreCurrencies(state) || manageStoreAliases(state) ||
    readAudit(state) || manageWarehouse(state) || manageProvisionPolicy(state),
  reports: canSeeImpairment(state) || canSee(state, 'reports.product_margin.read') || has(state, 'reports.returns.unattributed.read') ||
    state.context?.stores.some(({ permissions }) => permissions.includes('reports.profit_loss.read') && permissions.includes('expenses.payroll')),
}[route]);
const idAttr = (id) => `data-id="${escape(id)}"`;
const headers = (...keys) => keys.map((key) => t(key));

export function impairmentStoreNames(ids, stores) {
  return new Intl.ListFormat(document.documentElement.lang || undefined, { type: 'unit' })
    .format(ids.map((id) => storeLabel(stores.find((item) => item.id === id)) || `#${id}`));
}

export function tabs(items, selected) {
  return `<div class="tabs" role="tablist">${items.map(([value, key]) =>
    `<button type="button" class="tab" role="tab" aria-selected="${selected === value}" data-action="tab" data-value="${value}">${escape(t(key))}</button>`).join('')}</div>`;
}

function filterSearch(state, placeholder, extra = '') {
  return `<form data-form="search" class="tools"><div class="search">${icon('search')}
    <input type="search" name="search" value="${escape(state.search)}" aria-label="${escape(t(placeholder))}" placeholder="${escape(t(placeholder))}">
    <button type="submit">${escape(t('search'))}</button></div>${extra}</form>`;
}

function pager(state, next) {
  state.next = next;
  return `<div class="pagination"><span>${escape(t('page', { number: state.history.length + 1 }))}</span><div class="actions">
    ${button(t('previous'), 'previous', '', state.history.length ? '' : 'disabled')}
    ${button(t('next'), 'next', '', next ? '' : 'disabled')}</div></div>`;
}

function heading(state, actions = '') {
  const scope = { products: 'sharedCatalog', inventory: 'sharedStore' }[state.route];
  return `<header class="page-header"><div class="page-title"><h1>${escape(t(state.route))}</h1>
    ${scope ? `<span class="scope-label">${escape(t(scope))}</span>` : ''}</div>
    <div class="actions">${actions}<button type="button" class="button refresh-button" data-action="refresh"
      title="${escape(t('refresh'))}" aria-label="${escape(t('refresh'))}">${icon('refresh')}</button></div></header>`;
}

function productName(name, sku, alt = false) {
  return `<span class="row-name"><span class="product-mark ${alt ? 'alt' : ''}" aria-hidden="true">${escape(name?.slice(0, 1) || '·')}</span><span>
    <strong>${plain(name)}</strong><small class="mono">${plain(sku)}</small></span></span>`;
}

function salesSkuAction(id, name, sku) {
  const product = { product_id: id, product_name: name, local_sku: sku };
  return button(t('salesSkuSetup'), 'sales-sku-edit', 'link', `data-product="${escape(JSON.stringify(product))}"`);
}

function metrics(items) {
  return `<div class="metrics ${items.length === 4 ? 'four' : items.length === 2 ? 'pair' : ''}">${items.map(([key, value, unit, warn]) =>
    `<div class="metric ${warn ? 'warn' : ''}"><span class="metric-label">${escape(t(key))}</span><strong class="metric-value">${value}${unit ? `<small>${escape(t(unit))}</small>` : ''}</strong></div>`).join('')}</div>`;
}

function productFilters(state) {
  return `<label><select class="select" data-control="productStatus" aria-label="${escape(t('status'))}">${options([
    ['all', t('allStatuses')], ['active', stateText('active')], ['inactive', stateText('inactive')],
  ], state.productStatus)}</select></label>`;
}

function selectedProduct(state) {
  const item = state.productFilter;
  return item ? `<span class="badge selected-product">${plain(item.name)} ${button('×', 'clear-product', 'link', `aria-label="${escape(t('clearProduct'))}"`)}</span>` : '';
}

const readSyncStatus = (stream) => request(`/workspace/jingzhi/${stream}`).catch(() => ({ status: 'unavailable' }));
const orderPostingScheduled = (state) => Date.parse(state.context.business_started_at) > Date.now();

async function readOrderSyncStatus() {
  const sync = await readSyncStatus('orders');
  if (sync.status === 'never') {
    const history = await readSyncStatus('order_history');
    if (history.status !== 'never' && history.status !== 'unavailable') return { ...history, stream: 'order_history' };
  }
  return { ...sync, stream: 'orders' };
}

function syncStatus(state, sync, stream) {
  const caption = t(stream === 'order_history' ? 'jingzhiOrderHistory' : 'jingzhiSync');
  const tone = sync.status === 'succeeded' ? 'ok' : ['failed', 'stale'].includes(sync.status) ? 'warn' : '';
  const last = sync.last_success_at ? displayTime(sync.last_success_at, state.timezone) : plain(t('noSuccessfulSync'));
  const counters = sync.read_count == null ? '' : `<span>${escape(t(stream === 'catalog' ? 'catalogSyncCounts' : 'orderSyncCounts', {
    read: quantity(sync.read_count), applied: quantity(sync.applied_count),
  }))}</span>`;
  const pending = sync.pending_mappings?.reduce((total, row) => total + row.count, 0) || 0;
  const mappings = pending ? `<span class="badge warn">${escape(t('pendingMappings', { count: pending }))}</span>` : '';
  const outcome = sync.error_code ? t(`jingzhiError.${sync.error_code}`, {}, t('jingzhiError.default')) : '';
  const start = stream !== 'catalog' && orderPostingScheduled(state) ? `<span>${escape(t('orderPostingStartsAt', {
    time: displayTime(state.context.business_started_at, state.timezone),
  }))}</span>` : '';
  return `<div class="sync-status" role="status"><div class="sync-status-main"><strong>${escape(caption)}</strong>
    <span class="badge dot ${tone}">${escape(t(`syncState.${sync.status}`))}</span>${mappings}</div>
    <div class="sync-status-meta"><span>${escape(t('lastSuccessfulSync'))} ${last}</span>${counters}${start}${outcome ? `<span>${escape(outcome)}</span>` : ''}</div></div>`;
}

async function products(state) {
  const title = heading(state);
  if (!has(state, 'catalog.read')) return title + `<section class="panel">${empty('unavailable')}</section>`;
  const types = tabs([['local', 'localProducts'], ...(state.context.merchant_staff ? [] : [['catalog', 'catalogItems']])], state.productTab);
  const params = { before_id: state.before, search: state.search };
  const syncRead = readSyncStatus('catalog');
  const mapping = skuMappingStores(state).length > 0;
  if (state.productTab === 'catalog' && !state.context.merchant_staff) {
    const linking = has(state, 'catalog.link.manage');
    const onlyUnlinked = state.catalogLinkFilter === 'unlinked';
    const [data, sync] = await Promise.all([request('/catalog/items', { params: { ...params, unlinked_only: onlyUnlinked || undefined } }), syncRead]);
    const linkFilter = `<select class="select" data-control="catalogLinkFilter" aria-label="${escape(t('catalogLink'))}">${options([
      ['all', t('catalogAllLinks')], ['unlinked', t('catalogUnlinked')],
    ], state.catalogLinkFilter)}</select>`;
    const preview = linking ? button(t('catalogAutoPreview'), 'catalog-auto-preview', 'subtle') : '';
    return `${title}${syncStatus(state, sync, 'catalog')}<section class="panel catalog-panel">${types}<div class="toolbar">${filterSearch(state, 'findProduct', linkFilter)}${preview}</div>
      ${table(headers('product', 'catalogCode', 'specification', 'catalogLink', 'sourceUpdated', 'status', ...(linking || mapping ? ['actions'] : [])), data.items.map((item) => {
        let action = '';
        const usable = !item.original_sku || item.status === 'active';
        if (usable && !item.product_id && linking) {
          action = button(t('linkCatalogProduct'), 'catalog-link', 'link', `data-catalog="${escape(JSON.stringify(item))}"`);
        } else if (usable && item.product_status === 'active' && mapping) {
          action = salesSkuAction(item.product_id, item.product_name, item.local_sku);
        }
        if (usable && mapping && (item.product_status === 'active' || (!item.product_id && linking))) {
          action = `<div class="actions">${action}${button(t('catalogOrderSku'), 'catalog-order-sku', 'link',
            `data-catalog="${escape(JSON.stringify(item))}"`)}</div>`;
        }
        return [productName(item.name, item.original_sku ? t('merchantSource', { id: item.source_account_id }) : item.code),
          item.original_sku ? `${plain(item.original_sku)} → ${plain(item.code)}` : plain(item.code), plain(item.specification),
          item.product_id ? productName(item.product_name, item.local_sku) : `<span class="badge warn">${escape(t('catalogUnlinked'))}</span>`,
          displayTime(item.source_modified_at, state.timezone), badge(item.status), ...(linking || mapping ? [action] : []),
        ];
      }), [], empty(state.search ? 'empty' : onlyUnlinked ? 'noUnlinkedCatalog' : 'emptyCatalog'))}${pager(state, data.next_before_id)}</section>`;
  }
  const [data, sync] = await Promise.all([request('/products', { params: { ...params, view: 'catalog', status: state.productStatus } }), syncRead]);
  const editSku = has(state, 'catalog.product_sku.manage');
  const actions = editSku || mapping;
  return `${title}${syncStatus(state, sync, 'catalog')}<section class="panel products-panel">${types}<div class="toolbar">${filterSearch(state, 'findProduct', productFilters(state))}</div>
    ${table(headers('product', 'internalSku', 'status', ...(actions ? ['actions'] : [])), data.items.map((item) => [
      `<strong class="item-name">${plain(item.name)}</strong>`, `<span class="mono">${plain(item.local_sku)}</span>`, badge(item.status),
      ...(actions ? [`<div class="actions">
        ${editSku ? button(t('editInternalSku'), 'product-sku-edit', 'link', `${idAttr(item.id)} data-name="${escape(item.name)}" data-sku="${escape(JSON.stringify(item.local_sku))}"`) : ''}
        ${mapping && item.status === 'active' ? salesSkuAction(item.id, item.name, item.local_sku) : ''}
        </div>`] : []),
    ]))}${pager(state, data.next_before_id)}</section>`;
}

function inventoryTabs(state) {
  const counts = has(state, 'inventory.count.submit') || has(state, 'inventory.count.review');
  return [['overview', 'stockOverview'], ['lots', 'lots'],
    ...(counts ? [['counts', 'stockCounts']] : []),
    ...(counts || has(state, 'inventory.adjustment.submit') || has(state, 'inventory.adjustment.review') ? [['adjustments', 'stockAdjustments']] : []),
    ['countReviews', 'countReviewRecords']];
}

async function chargeRecords(state) {
  const data = await request('/inbound-charges', { params: { before_id: state.before, search: state.search } });
  const actions = button(t('backToBatches'), 'tab', '', 'data-value="lots"') + button(t('inboundChargeNew'), 'inbound-charge-new', 'primary');
  return `${heading(state, actions)}<section class="panel">
    ${tabs(inventoryTabs(state), 'lots')}<div class="toolbar"><h2>${escape(t('inboundCharges'))}</h2>${filterSearch(state, 'findInboundCharge')}</div>
    ${chargeRecordsTable(data.items)}${pager(state, data.next_before_id)}</section>`;
}

async function countReviewRecords(state) {
  const data = await request('/count-reviews', { params: { before_id: state.before, search: state.search, state: state.countReviewState } });
  const filter = `<label><select class="select" data-control="countReviewState" aria-label="${escape(t('status'))}">${options([
    ['all', t('allStatuses')], ...['pending_review', 'awaiting_order', 'applied', 'no_change', 'kept', 'superseded'].map((mode) => [mode, reviewStateText(mode)]),
  ], state.countReviewState)}</select></label>`;
  return `${heading(state)}<section class="panel">${tabs(inventoryTabs(state), state.inventoryTab)}<div class="toolbar">${filterSearch(state, 'findCountReview', filter)}</div>
    ${reviewTable(data.items, state.timezone)}${pager(state, data.next_before_id)}</section>`;
}

async function warehouseRecords(state) {
  const counts = state.inventoryTab === 'counts';
  const canCreate = has(state, counts ? 'inventory.count.submit' : 'inventory.adjustment.submit');
  const action = canCreate ? button(t(counts ? 'newCount' : 'newAdjustment'), counts ? 'warehouse-count-create' : 'warehouse-adjustment-create', 'primary') : '';
  const params = { before_id: state.before, search: state.search, ...(counts ? {} : { state: state.adjustmentState }) };
  const data = await request(counts ? '/stock-counts' : '/inventory/adjustments', { params });
  const status = counts ? '' : `<label><select class="select" data-control="adjustmentState" aria-label="${escape(t('status'))}">${options([
    ['all', t('allStatuses')], ...['pending', 'stale', 'posted', 'rejected'].map((mode) => [mode, stateText(warehouseState(mode))]),
  ], state.adjustmentState)}</select></label>`;
  const columns = counts ? headers('documentNumber', 'product', 'countedAt', 'stockPhysical', 'actualSellable', 'stockDelta', 'stockShort', 'status', 'actions') :
    headers('documentNumber', 'product', 'type', 'submittedAt', 'stockDelta', 'maker', 'reviewer', 'status', 'actions');
  const rows = data.items.map((item) => {
    const common = [`<span class="mono">#${plain(item.id)}</span>`, productName(item.product_name, item.local_sku)];
    const values = counts ? [displayTime(item.counted_at, state.timezone), quantity(item.batch_remaining_qty), quantity(item.actual_qty),
      signedQuantity(item.qty_delta), quantity(item.unmatched_qty)] : [plain(stateText(item.kind)), displayTime(item.recorded_at, state.timezone),
      signedQuantity(item.qty_delta), plain(item.maker_name), plain(item.reviewer_name)];
    return [...common, ...values, warehouseBadge(item.state),
      button(t('details'), counts ? 'warehouse-count-detail' : 'warehouse-adjustment-detail', 'link', idAttr(item.id))];
  });
  return `${heading(state, action)}<section class="panel">${tabs(inventoryTabs(state), state.inventoryTab)}
    <div class="toolbar">${filterSearch(state, 'findProduct', status)}</div>${table(columns, rows, counts ? [3, 4, 5, 6] : [4])}${pager(state, data.next_before_id)}</section>`;
}

function stockSummary(data, filtered) {
  const summary = data.summary || {};
  const scope = filtered ? 'filteredStockTotal' : 'warehouseStockTotal';
  return `<div class="stock-summary">
    <span class="scope-label">${escape(t(scope))}</span>
    <span>${escape(t('stockCurrent'))} <strong class="${Number(summary.book_qty) < 0 ? 'negative' : ''}">${quantity(summary.book_qty ?? 0)}</strong> ${escape(t('units'))}</span>
    <span>${escape(t('refundStockScope'))} <strong>${quantity(summary.refund_qty ?? 0)}</strong> ${escape(t('units'))}</span>
    <details class="popover stock-help"><summary aria-label="${escape(t('stockHelp'))}">${icon('info')}</summary>
      <p class="menu-items">${escape(t('refundStockHelp'))}</p></details>
    ${filtered && data.filtered_refund_incomplete ? `<span class="badge warn">${escape(t('filteredRefundIncomplete'))}</span>` : ''}
  </div>`;
}

function recentMovements(activity, timezone) {
  if (!activity) return '';
  const recent = activity.length ? `<ol class="activity">${activity.map((item) => {
    const out = Number(item.qty_delta) < 0;
    return `<li><span class="activity-dot ${out ? 'out' : ''}"></span><div><strong>${plain(item.product_name)}</strong>
      <p>${escape(stateText(item.action))} · ${displayTime(item.effective_at, timezone)}</p></div>
      <span class="amount ${out ? 'negative' : 'positive'}">${out ? '' : '+'}${quantity(item.qty_delta)}</span></li>`;
  }).join('')}</ol>` : empty('emptyMovement');
  return `<details class="popover recent"><summary class="button">${escape(t('recentMovement'))}${icon('down')}</summary>
    <div class="menu-items">${recent}</div></details>`;
}

async function inventory(state) {
  const permitted = has(state, 'inventory.read') && has(state, 'catalog.read');
  if (!permitted) return heading(state) + `<section class="panel">${empty('unavailable')}</section>`;
  const manageCost = has(state, 'inventory.batch_cost.manage');
  if (state.inventoryTab === 'charges' && manageCost) return chargeRecords(state);
  const available = inventoryTabs(state);
  if (!available.some(([id]) => id === state.inventoryTab)) state.inventoryTab = 'overview';
  if (['counts', 'adjustments'].includes(state.inventoryTab)) return warehouseRecords(state);
  if (state.inventoryTab === 'countReviews') return countReviewRecords(state);
  const lots = state.inventoryTab === 'lots';
  const canOpen = state.context.opening_enabled && has(state, 'inventory.receipt.post');
  const secondary = [
    canOpen ? button(t('opening'), 'opening-dialog') : '',
    state.context.opening_enabled && has(state, 'settings.manage_access') && has(state, 'settings.warehouse_policy.manage')
      ? button(t('openingFinish'), 'opening-finish-dialog') : '',
    canCancelShipment(state) ? button(t('shipmentCancellation'), 'cancel-shipment-dialog') : '',
  ].join('');
  const controls = [
    lots && manageCost ? button(t('viewInboundCharges'), 'tab', '', 'data-value="charges"') + button(t('inboundChargeNew'), 'inbound-charge-new') : '',
    has(state, 'inventory.return.manual.confirm') || canMatchReturn(state) ? button(t('returnIn'), 'return-dialog') : '',
    has(state, 'inventory.receipt.post') ? `<button type="button" class="button primary" data-action="receipt-dialog">${icon('plus')}${escape(t('purchase'))}</button>` : '',
    secondary ? `<details class="popover"><summary class="button" aria-label="${escape(t('moreActions'))}" title="${escape(t('moreActions'))}">•••</summary>
      <div class="menu-items">${secondary}</div></details>` : '',
  ].join('');
  const params = { before_id: state.before, search: state.search };
  const [data, overview, activity] = await Promise.all([
    request(lots ? '/inventory/batches' : '/products', { params: lots ? { ...params, product_id: state.productFilter?.id } : { ...params, view: 'stock' } }),
    lots ? request('/products', { params: { limit: 1, view: 'stock' } }) : Promise.resolve(null),
    readAudit(state) ? request('/inventory/activity') : Promise.resolve(null),
  ]);
  const cost = has(state, 'inventory.cost.read');
  const manageAllocation = has(state, 'inventory.batch_allocation.manage');
  const workspace = lots ? table(headers('batch', 'product', 'type', 'receivedAt', 'receivedQuantity', 'remaining',
    ...(cost ? ['unitCost', 'batchRemainingCost'] : []), ...(manageAllocation ? ['impairmentStore'] : []),
    ...(manageAllocation || manageCost ? ['actions'] : [])), data.items.map((item) => [
    `<span class="mono">${plain(item.batch_no)}</span>`, productName(item.product_name, item.local_sku), badge(item.voided_at ? 'voided' : item.is_opening ? 'opening' : item.receipt_type),
    displayTime(item.received_at, state.timezone), quantity(item.quantity), quantity(item.remaining_qty),
    ...(cost ? item.cost_pending ? [t('costMissing'), t('costMissing')] : [money(item.unit_cost), money(item.remaining_cost)] : []),
    ...(manageAllocation ? [plain(impairmentStoreNames(item.impairment_store_ids || [], state.context.stores) || t('impairmentUnallocated'))] : []),
    ...(manageAllocation || manageCost ? [item.voided_at && !manageCost ? plain(null) : `<div class="actions">
      ${manageCost ? button(t('batchChargeDetails'), 'batch-charge-toggle', 'link', `${idAttr(item.id)} aria-expanded="false"
        aria-label="${escape(t('chargeBatchAction', { action: t('batchChargeDetails'), batch: item.batch_no }))}"`) : ''}
      ${manageAllocation && !item.voided_at ? button(t('configureBatchAllocation'), 'batch-allocation-dialog', 'link', idAttr(item.id)) : ''}
      ${manageCost && !item.voided_at && !item.is_opening && item.receipt_type === 'purchase' && item.currency === 'CNY' ?
        button(t('purchaseCostEdit'), 'purchase-cost-dialog', 'link', idAttr(item.id)) : ''}</div>`] : []),
  ]), cost ? [4, 5, 6, 7] : [4, 5]) : table(headers('product', 'internalSku', 'stockCurrent', 'refundStock', 'actions'), data.items.map((item) => [
    `<strong class="item-name">${plain(item.name)}</strong>`, `<span class="mono">${plain(item.local_sku)}</span>`,
    `<span class="compact-label">${escape(t('stockCurrent'))}</span><strong class="${Number(item.book_qty) < 0 ? 'negative' : ''}">${quantity(item.book_qty ?? 0)}</strong>`,
    `<span class="compact-label">${escape(t('refundStock'))}</span>${quantity(item.refund_qty ?? 0)}`,
    `<div class="actions">${button(t('lots'), 'product-batches', 'link', `${idAttr(item.id)} data-name="${escape(item.name)}"`)}
      ${canOpen && item.opening_qty == null && item.local_sku && item.status === 'active' ?
        button(t('opening'), 'opening-dialog', 'link', `data-sku="${escape(item.local_sku)}"`) : ''}
      ${item.opening_pending && data.can_price_opening ? button(t('openingPrice'), 'opening-price-dialog', 'link',
        `${idAttr(item.id)} data-name="${escape(item.name)}"`) : ''}</div>`,
  ]), [2, 3]);
  const stock = overview || data;
  return `${heading(state, recentMovements(activity, state.timezone) + controls)}
    <section class="panel inventory-panel ${lots ? 'lots-panel' : 'stock-panel'}">${tabs(inventoryTabs(state), state.inventoryTab)}
      <div class="toolbar"><div class="tools">${filterSearch(state, lots ? 'findBatch' : 'findProduct')}${selectedProduct(state)}</div>
        ${stockSummary(stock, !lots && state.search)}</div>
      ${stock.refund_incomplete ? `<p class="stock-refund-note">${escape(t('storeRefundIncomplete'))}</p>` : ''}
      ${workspace}${pager(state, data.next_before_id)}</section>`;
}

export function salesDatePreset(timezone, preset) {
  if (preset === 'all') return { date_from: '', date_to: '' };
  const today = localNow(timezone).slice(0, 10);
  const day = new Date(`${today}T00:00:00Z`);
  if (preset === 'month') {
    const last = new Date(Date.UTC(day.getUTCFullYear(), day.getUTCMonth() + 1, 0));
    return { date_from: `${today.slice(0, 7)}-01`, date_to: last.toISOString().slice(0, 10) };
  }
  day.setUTCDate(day.getUTCDate() - Number(preset) + 1);
  return { date_from: day.toISOString().slice(0, 10), date_to: today };
}

function orderDateFilter(dateKey, refund, range) {
  const basis = t(refund ? 'actualRefundDate' : 'paymentDate');
  const presets = [['7', 'lastSevenDays'], ['30', 'lastThirtyDays'], ['month', 'currentMonth'], ['all', 'allDates']];
  return `<form data-form="sales-dates" data-date-key="${escape(dateKey)}" class="tools order-dates" aria-label="${escape(basis)}">
    <span>${escape(basis)}</span>
    <input type="date" name="date_from" class="select" aria-label="${escape(t('dateFrom'))}" value="${escape(range.date_from)}">
    <span aria-hidden="true">–</span>
    <input type="date" name="date_to" class="select" aria-label="${escape(t('dateTo'))}" value="${escape(range.date_to)}">
    <button type="submit" class="button">${escape(t('applyDates'))}</button>
    <div class="actions">${presets.map(([value, label]) => button(t(label), 'sales-date-preset', 'link',
      `data-value="${value}"`)).join('')}</div></form>`;
}

function salesControls(state) {
  const across = state.store === ALL_STORES;
  const stores = storesAllowed(state, 'sales.orders.read');
  const storeFilter = `<select class="select store-filter" data-control="store" aria-label="${escape(t('store'))}">
    ${options([[ALL_STORES, t('allStores')], ...stores.map((item) => [item.id, storeLabel(item)])], state.store)}</select>`;
  const canReview = state.context.merchant_manage || (across ? canSee(state, 'sales.sync_issue.resolve') : allowed(state, 'sales.sync_issue.resolve'));
  const sections = [['all', 'allOrders'], ['refunded', 'refundedOrders'], ...(canReview ? [['sync-issues', 'merchantOrderReviews']] : [])];
  if (state.salesTab === 'sync-issues' && canReview) {
    const status = `<div class="toolbar">${storeFilter}<select class="select" data-control="merchantReviewStatus" aria-label="${escape(t('merchantReviewStatus'))}">
      ${options([['pending', t('state.pending')], ['resolved', t('merchantReviewed')]], state.merchantReviewStatus)}</select></div>`;
    return { salesTab: 'sync-issues', markup: tabs(sections, 'sync-issues') + status };
  }
  const salesTab = state.salesTab === 'refunded' ? 'refunded' : 'all';
  const dateKey = `${salesTab}:payment`;
  const range = state.salesDateRanges[dateKey] || salesDatePreset(state.timezone, 'all');
  const markup = `${tabs(sections, salesTab)}
    <div class="toolbar sales-filters"><div class="tools">${storeFilter}${filterSearch(state, 'findOrder')}</div>
      ${orderDateFilter(dateKey, false, range)}</div>`;
  return { salesTab, range, markup };
}

export function pageReadError(state, error, { keepSalesFilters = false } = {}) {
  const message = `<div class="empty" role="alert"><strong>${escape(t('errorTitle'))}</strong>
    <p>${escape(errorText(error))}</p>${button(t('retry'), 'refresh')}</div>`;
  if (keepSalesFilters && state.route === 'sales' && canSee(state, 'sales.orders.read')) {
    return `${heading(state)}<section class="panel orders-panel">${salesControls(state).markup}${message}</section>`;
  }
  return `${heading(state)}<section class="panel">${message}</section>`;
}

async function sales(state) {
  const title = heading(state);
  const across = state.store === ALL_STORES;
  if (!(across ? canSee(state, 'sales.orders.read') : allowed(state, 'sales.orders.read'))) return title + `<section class="panel">${empty(state.store ? 'unavailable' : 'noStore')}</section>`;
  const { salesTab, range, markup } = salesControls(state);
  if (salesTab === 'sync-issues') {
    const data = await request('/workspace/merchant-order-reviews', { params: {
      before_id: state.before, store_id: across ? undefined : state.store, status: state.merchantReviewStatus,
    } });
    return `${title}<section class="panel">${markup}${table(headers('store', 'merchantAccount', 'orderRefs', 'merchantReviewReason', 'time', 'actions'), data.items.map(row => [
      plain(row.store_display_alias || row.store_name), plain(row.merchant_username || t('merchantSource', { id: row.account_id })),
      `${plain(row.order_no)} · ${plain(row.platform_order_no)}`, plain(t(`error.${row.reason_code}`, {}, row.reason_code)),
      displayTime(row.updated_at, state.timezone), button(t(row.resolution ? 'merchantReviewResult' : 'merchantReviewOpen'), 'merchant-review-open', 'link', idAttr(row.id)),
    ]))}${pager(state, data.next_before_id)}</section>`;
  }
  const path = across ? '/workspace/orders' : `/stores/${state.store}/orders`;
  const [data, sync] = await Promise.all([request(path, { params: { before_id: state.before, search: state.search,
    ...range, merchant_refunds: salesTab === 'refunded' || undefined } }), readOrderSyncStatus()]);
  const message = !state.search && salesTab === 'all' && sync.status === 'never' && !orderPostingScheduled(state)
    ? empty('noSyncedOrders', 'syncWaitingTip') : empty();
  return `${title}${syncStatus(state, sync, sync.stream)}<section class="panel orders-panel">${markup}
    ${data.items.length ? `<div class="table-scroll">${orderTable(data.items, state.timezone)}</div>` : message}${pager(state, data.next_before_id)}</section>`;
}

function keyDetails(items) {
  return `<dl class="key-details">${items.map(([key, value]) => `<div><dt>${escape(t(key))}</dt><dd>${value}</dd></div>`).join('')}</dl>`;
}

function assignedRoles(roles, stores) {
  return roles.map((role) => {
    const names = role.store_scope === 'all' ? t('state.all') : role.store_ids.map((id) => storeLabel(stores.find((shop) => shop.id === id)) || `#${id}`).join('、');
    return `<li><strong>${plain(role.system_admin ? t('systemAdmin') : role.name.startsWith('_merchant_') ? t(role.name) : role.name)}</strong><small>${plain(names)}</small></li>`;
  }).join('');
}

function roleSummary(roles, stores) {
  if (!roles.length) return plain(null);
  const system = roles.find((role) => role.system_admin);
  if (roles.length === 1) return `<ul class="assignment-summary">${assignedRoles(roles, stores)}</ul>`;
  return `<details class="role-summary"><summary>${system ? `<span class="badge ok">${escape(t('systemAdmin'))}</span>` : ''}
    <span>${escape(t('assignedRoleCount', { count: roles.length }))}</span></summary>
    <ul class="assignment-summary">${assignedRoles(roles, stores)}</ul></details>`;
}
function accessSnapshot(snapshot, state) {
  if (!snapshot) return `<small>${plain(null)}</small>`;
  const title = snapshot.display_name || snapshot.name;
  const reason = snapshot.reason || snapshot.review?.reason;
  return `${title ? `<strong>${plain(title)}</strong>` : ''}
    ${snapshot.credentials_changed ? `<small>${escape(t('merchantCredentialChange'))}</small>` : ''}
    ${snapshot.linked_stores?.length ? `<small>${escape(t('merchantLinkedShops'))} · ${plain(snapshot.linked_stores.map((id) => storeLabel(state.context.stores.find((shop) => String(id) === shop.id)) || id).join('、'))}</small>` : ''}
    ${snapshot.profile ? `<small>${escape(t(snapshot.profile === 'admin' ? 'merchantAdmin' : 'merchantStaff'))}</small>` : ''}
    ${snapshot.stores?.length ? `<small>${plain(snapshot.stores.map((id) => storeLabel(state.context.stores.find((shop) => String(id) === shop.id)) || id).join('、'))}</small>` : ''}
    ${snapshot.batch_no || snapshot.return_reference || snapshot.order_no ? `<small>${plain(snapshot.batch_no || snapshot.return_reference || snapshot.order_no)}</small>` : ''}
    ${'local_sku' in snapshot ? `<small>${escape(t('internalSku'))} · ${plain(snapshot.local_sku)}</small>` : ''}
    ${'display_alias' in snapshot ? `<small>${escape(t('storeAlias'))} · ${plain(snapshot.display_alias)}</small>` : ''}
    ${snapshot.kind && snapshot.approval_mode && snapshot.revision !== undefined ? `<strong>${plain(stateText(snapshot.kind))}</strong> ${badge(snapshot.approval_mode)}` : ''}
    ${[
      ['actualSellable', snapshot.actual_qty], ['stockPhysical', snapshot.batch_remaining_qty], ['stockShort', snapshot.unmatched_qty],
      ['stockBook', snapshot.book_qty], ['stockDelta', snapshot.qty_delta],
      ['refundStock', snapshot.refund_qty],
    ].filter(([, value]) => value != null).map(([label, value]) => `<small>${escape(t(label))} · ${quantity(value)}</small>`).join('')}
    ${snapshot.currency && snapshot.effective_from ? `<small>${escape(t('currency'))} · ${plain(snapshot.currency)}<br>${escape(t('currencyEffectiveFrom'))} · ${plain(snapshot.effective_from)}</small>` : ''}
    ${'order_amount' in snapshot ? `<small>${escape(t('receipts'))} · ${money(snapshot.order_amount)} ${plain(snapshot.order_currency)}</small>` : ''}
    ${snapshot.refunded_on ? `<small>${escape(t('refundDate'))} · ${plain(snapshot.refunded_on)}<br>${escape(t('refundAmount'))} · ${money(snapshot.refund_amount)} ${plain(snapshot.currency)}</small>` : ''}
    ${snapshot.paid_at ? `<small>${escape(t('paidAt'))} · ${displayTime(snapshot.paid_at, state.timezone)}</small>` : ''}
    ${reason ? `<small>${plain(reason)}</small>` : ''}
    ${snapshot.effective_on && snapshot.store_ids ? `<small>${escape(t('allocationEffectiveDate'))} · ${plain(snapshot.effective_on)}<br>${plain(impairmentStoreNames(snapshot.store_ids, state.context.stores))}</small>` : ''}
    ${snapshot.product_type || snapshot.stable_rate != null ? provisionDetails(snapshot).map(([label, value]) =>
      `<small>${escape(t(label))} · ${value}</small>`).join('') : ''}
    ${snapshot.purchase_price != null ? [['purchasePrice', snapshot.purchase_price], ['shipping', snapshot.shipping_cost],
      ['otherCost', snapshot.other_cost], ['batchTotalCost', snapshot.total_cost], ['batchRemainingCost', snapshot.remaining_cost]]
      .map(([label, value]) => `<small>${escape(t(label))} · ${money(value)}</small>`).join('') : ''}
    ${snapshot.source_ref && snapshot.category && snapshot.amount != null ? `<small>${plain(snapshot.source_ref)} · ${plain(chargeCategory(snapshot.category))} · ${chargeMoney(snapshot.amount)}</small>` : ''}
    ${snapshot.status ? badge(snapshot.status) : ''}
    ${snapshot.locale ? `<small>${escape(t('accountLocale'))} · ${plain(snapshot.locale)}</small>` : ''}
    ${snapshot.roles?.length ? `<ul class="assignment-summary">${assignedRoles(snapshot.roles, state.context.stores)}</ul>` : ''}
    ${snapshot.permissions?.length ? `<ul class="assignment-summary">${snapshot.permissions.map(({ code }) => `<li>${plain(translated('permission', code))}</li>`).join('')}</ul>` : ''}
    ${snapshot.password_changed ? `<small>${escape(t('passwordChanged'))}</small>` : ''}
    ${typeof snapshot.bound === 'boolean' && snapshot.account_id ? `<small>${escape(t('merchantSource', { id: snapshot.account_id }))}
      · ${escape(t(snapshot.bound ? 'merchantReady' : 'merchantUnbound'))}</small>
      <small>${escape(t('merchantStores'))} · ${plain((snapshot.store_ids || []).map(id =>
        storeLabel(state.context.stores.find(store => store.id === id)) || id).join('、') || t('merchantNoAssignedStores'))}</small>` : ''}
    ${snapshot.role_id ? `<small>${escape(t('role'))} #${plain(snapshot.role_id)} · ${escape(stateText(snapshot.store_scope))}</small>` : ''}`;
}

function accessChanges(item, state) {
  if (!item.before_values && !item.after_values) return '';
  return `<details class="audit-changes"><summary>${escape(t('showChanges'))}</summary><div class="audit-grid">
    <div><h3>${escape(t('beforeChange'))}</h3>${accessSnapshot(item.before_values, state)}</div>
    <div><h3>${escape(t('afterChange'))}</h3>${accessSnapshot(item.after_values, state)}</div></div></details>`;
}

async function settings(state) {
  const available = [...(readSettings(state) || manageStoreCurrencies(state) || manageStoreAliases(state) ? [['stores', 'storeProfile']] : []),
    ...(state.context.merchant_manage ? [['merchant-accounts', 'merchantAccounts']] : []),
    ...(readSettings(state) ? [['users', 'users'], ['roles', 'permissions']] : []),
    ...(manageWarehouse(state) ? [['warehouse', 'warehousePolicies']] : []),
    ...(manageProvisionPolicy(state) ? [['provision', 'provisionPolicy']] : []),
    ...(readAudit(state) ? [['audit', 'audit']] : [])];
  if (!available.length) return `${heading(state)}<section class="panel">${empty('unavailable')}</section>`;
  if (!available.some(([tab]) => tab === state.settingsTab)) state.settingsTab = available[0][0];
  const selected = state.settingsTab;
  const editable = manageAccess(state);
  const action = editable && selected === 'users' ? button(t('user-create'), 'user-create', 'primary') :
    selected === 'merchant-accounts' ? button(t('merchantAdd'), 'merchant-account-create', 'primary') :
    editable && selected === 'roles' ? button(t('role-create'), 'role-create', 'primary') :
    selected === 'provision' ? button(t('provisionPolicyEdit'), 'provision-policy-edit', 'primary') : '';
  const tabbar = tabs(available, selected);
  let body;
  if (selected === 'audit') {
    const data = await request('/workspace/audit-logs', { params: { before_id: state.before, search: state.search } });
    body = `<div class="toolbar">${filterSearch(state, 'findAudit')}</div>` + table(headers('time', 'action', 'operator', 'object'), data.items.map((item) => [
      displayTime(item.recorded_at, state.timezone), plain(translated('audit', item.action)) + accessChanges(item, state),
      plain(item.actor_name || item.actor_id),
      `<span class="mono">${plain(item.entity_type)} · ${plain(item.entity_id)}</span>`,
    ]), [], empty('noLogs')) + pager(state, data.next_before_id);
  } else if (selected === 'merchant-accounts') {
    const data = await request('/admin/merchant-accounts');
    const syncCell = (entry, error) => {
      const code = error || entry?.error;
      if (code) return plain(t(`error.${code}`, {}, t('merchantInvalid')));
      const completed = entry?.status === 'succeeded' ? entry.finished_at || entry.completed_until : entry?.completed_until;
      return completed ? displayTime(completed, state.timezone) : plain(t('noSuccessfulSync'));
    };
    body = table(headers('merchantAccount', 'status', 'merchantStores', 'merchantMemberCount',
      'merchantOrderSync', 'catalogItems', 'actions'), data.items.map(row => {
      const assigned = new Set(row.store_assignments.map(item => item.store_id));
      const unassigned = row.store_ids.filter(id => !assigned.has(id)).length;
      return [
        plain(row.username), badge(row.active ? 'active' : 'inactive'),
        row.store_ids.length ? plain(t('merchantShopCounts', { found: row.store_ids.length, unassigned }))
          : plain(t(row.active ? 'merchantWaitingFirstOrder' : 'noStore')),
        quantity(row.user_ids.length),
        syncCell(row.sync.orders, row.auth_error), syncCell(row.sync.catalog, row.auth_error),
        `<div class="actions">${button(t('edit'), 'merchant-account-edit', 'link', idAttr(row.id))}
          ${row.store_ids.length || row.store_assignments.length ?
          button(t('merchantAssignStores'), 'merchant-assign', 'link', idAttr(row.id)) : ''}
          ${row.pending_count ? button(t('merchantConfirmSource'), 'merchant-source', 'link', idAttr(row.id)) : ''}</div>`,
      ];
    }));
  } else if (selected === 'warehouse') {
    const policies = await request('/admin/warehouse-policies');
    body = `<div class="section-pad"><p class="help">${escape(t('warehousePolicyNote'))}</p></div>` + table(headers('type', 'policyMode', 'policySince', 'actions'), policies.map((item) => [
      plain(stateText(item.kind)), badge(warehouseMode(item.approval_mode)), item.effective_at ? displayTime(item.effective_at, state.timezone) : plain(t('policyDefault')),
      button(t('edit'), 'warehouse-policy-edit', 'link', idAttr(item.kind)),
    ]));
  } else if (selected === 'provision') {
    const schedule = await request('/admin/provision-policy');
    body = `<div class="section-pad stack"><h2>${escape(t('provisionCurrent'))}</h2>${keyDetails(provisionDetails(schedule.current))}</div>` +
      provisionHistory(schedule, true);
  } else if (selected === 'users' || selected === 'roles') {
    const details = await request('/workspace/settings', { params: { section: selected, before_id: state.before, search: state.search } });
    const search = `<div class="toolbar">${filterSearch(state, selected === 'users' ? 'findUser' : 'findRole')}</div>`;
    if (selected === 'users') {
      body = search + table(headers('name', 'account', 'status', 'userRoles', 'accountLocale', ...(editable ? ['actions'] : [])), details.users.map((user) => {
        const canEdit = state.context.system_admin || !user.roles.some((role) => role.system_admin);
        return [plain(user.display_name), `<span class="mono">${plain(user.login_name)}</span>`, badge(user.status),
          roleSummary(user.roles, state.context.stores), plain(user.locale),
          ...(editable ? [canEdit ? `<div class="actions">${button(t('edit'), 'user-edit', 'link', idAttr(user.id))}
            ${user.id === state.context.actor.id ? '' : button(t(user.status === 'active' ? 'disableUser' : 'enableUser'), 'user-status', 'link', `${idAttr(user.id)} data-value="${user.status === 'active' ? 'disabled' : 'active'}"`)}</div>` : plain(null)] : []),
        ];
      }));
    } else {
      body = search + `<div class="section-pad stack">${details.roles.map((role) => role.system_admin ?
        `<div class="role-card"><div class="details-block"><strong>${escape(t('systemAdmin'))}</strong> <span class="badge ok">${escape(t('allStorePermissions'))}</span></div></div>` :
        `<div class="role-card"><details class="details-block"><summary><strong>${plain(role.name)}</strong> · <span class="mono">${plain(role.code)}</span> · ${escape(t('permissionCount', { count: role.permissions.length }))}</summary>
          ${table(headers('permissionName', 'code', 'range'), role.permissions.map((permission) => [plain(translated('permission', permission.code)), plain(permission.code), plain(stateText(permission.scope_type))]))}</details>
          ${editable ? button(t('configurePermissions'), 'role-edit', 'link', idAttr(role.id)) : ''}</div>`).join('') || empty()}</div>`;
    }
    body += pager(state, details.next_before_id);
  } else {
    const all = readSettings(state);
    const stores = all ? state.context.stores : state.context.stores.filter((item) =>
      item.permissions.includes('store.currency.manage') || item.permissions.includes('store.alias.manage'));
    const profile = [['timezone', plain(state.timezone)], ['startedAt', displayTime(state.context.business_started_at, state.timezone)]];
    if (all) {
      const details = await request('/workspace/settings', { params: { section: 'profile' } });
      profile.push(['policy', details.return_policy ? badge(details.return_policy.approval_mode) : plain(t('noPolicy'))]);
    }
    body = `<div class="section-pad">${keyDetails(profile)}</div>
      ${table(headers('sourceStoreName', 'storeAlias', 'platform', 'currency', 'currencyEffectiveFrom', 'status', 'actions'), stores.map((item) => {
        const currency = item.permissions.includes('store.currency.manage');
        const alias = item.permissions.includes('store.alias.manage');
        return [plain(item.name), plain(item.display_alias), plain(stateText(item.platform)), plain(item.currency), plain(item.currency_effective_from),
          badge(item.active ? 'active' : 'inactive'), `<div class="actions">
            ${alias ? button(t('editStoreAlias'), 'store-alias-edit', 'link', idAttr(item.id)) : ''}
            ${all || currency ? button(t(currency ? 'manageStoreCurrency' : 'storeCurrencyHistory'), 'store-currency', 'link', idAttr(item.id)) : ''}</div>`];
      }), [], empty('noStore'))}`;
  }
  return `${heading(state, action)}<section class="panel settings-panel">${tabbar}${body}</section>`;
}

export function reportShops(state, tab) {
  if (tab === 'store') return storesAllowed(state, 'reports.profit_loss.read', 'expenses.payroll');
  if (tab === 'margin') return storesAllowed(state, 'reports.product_margin.read');
  return [];
}

export function reportTabs(state) {
  return [...(reportShops(state, 'store').length ? [['store', 'storeProfit']] : []),
    ...(reportShops(state, 'margin').length ? [['margin', 'productMargin']] : []),
    ...(canSeeImpairment(state) ? [['impairment', 'impairmentReport']] : []),
    ...(has(state, 'reports.returns.unattributed.read') ? [['unattributed', 'unattributedReturns']] : [])];
}

const impairmentColumns = ['impairmentOpening', 'impairmentRegular', 'impairmentCatchup', 'impairmentWriteoff',
  'impairmentRestore', 'impairmentOther', 'impairmentClosing'];
const impairmentAmounts = (amounts) => ['opening_cny', 'regular_cny', 'catchup_cny', 'writeoff_cny',
  'restored_cny', 'other_cny', 'closing_cny'].map((name) => money(amounts[name]));

function reportBreakdown(state, stores, columns, cells, numeric) {
  if (!stores.length) return '';
  return `<details class="report-breakdown report-table"><summary><strong>${escape(t('shopBreakdown'))}</strong>
    <span class="scope-label">${escape(t('storesCovered', { count: stores.length }))}</span></summary>
    ${table(headers('store', ...columns, 'details'), stores.map((row) => [plain(storeLabel(shop(state, row.store_id)) || row.store_name), ...cells(row),
      button(t('view'), 'report-select-store', 'link', idAttr(row.store_id)),
    ]), numeric)}</details>`;
}

function reportScopeNote(summary, name = 'authorizedStoresTotals') {
  return `<div class="report-scope"><strong>${escape(t(name))}</strong>
    ${calculationStatus(summary.status)}
    ${summary.status === 'pending' ? `<span>${escape(t('summaryAmountsPending'))}</span>` : ''}</div>`;
}

async function impairmentReport(state, title) {
  const company = has(state, 'reports.impairment.company.read');
  const stores = state.context.stores.filter((item) => company || item.permissions.includes('reports.impairment.read'));
  const choices = [...(stores.length ? [['authorized', t('allStores')]] : []),
    ...(company ? [['all', t('impairmentAll')], ['unallocated', t('impairmentUnallocated')]] : []),
    ...stores.map((item) => [`store:${item.id}`, storeLabel(item)])];
  if (!choices.some(([value]) => value === state.impairmentScope)) {
    const current = `store:${state.store}`;
    state.impairmentScope = choices.some(([value]) => value === current) ? current : choices[0][0];
  }
  const [scope, storeId] = state.impairmentScope.split(':');
  const product = state.impairmentProduct;
  const batches = !!product || state.impairmentView === 'batch';
  const valuations = ['all', 'store'].includes(scope) && has(state, 'inventory.read') && has(state, 'inventory.cost.read');
  const valueHeaders = valuations ? (scope === 'all'
    ? ['reportStockCost', 'reportStockBookValue'] : ['reportSharedStockCost']) : [];
  const stockValues = (item) => valuations ? [reportAmount(item.remaining_cost_cny),
    ...(scope === 'all' ? [reportAmount(item.book_value_cny)] : [])] : [];
  const report = await request('/reports/impairment', { params: { month: state.month, scope, store_id: storeId,
    product_id: product?.id, search: state.search, after_id: state.before, by_batch: batches, valuations } });
  const totals = report.totals;
  const cards = [['inventoryImpairment', money(totals.new_cny), 'cash'], ['impairmentClosing', money(totals.closing_cny), 'cash']];
  if (report.unallocated_totals) {
    cards.push(['impairmentUnallocatedNew', money(report.unallocated_totals.new_cny), 'cash'],
      ['impairmentUnallocatedClosing', money(report.unallocated_totals.closing_cny), 'cash']);
  }
  const scopeControl = `<label class="tools">${escape(t('impairmentStore'))}<select class="select" data-control="impairmentScope"
    aria-label="${escape(t('impairmentStore'))}">${options(choices, state.impairmentScope)}</select></label>`;
  const detailControl = `<label class="tools">${escape(t('reportStockView'))}<select class="select" data-control="impairmentView">
    ${options([['sku', t('reportStockSku')], ['batch', t('reportStockBatch')]], state.impairmentView || 'sku')}</select></label>`;
  const cutoff = `<small>${escape(t('impairmentAsOf', { date: report.as_of }))}</small>`;
  const tools = product ? `<div class="tools">${button(t('impairmentBack'), 'impairment-products')}
    <strong>${plain(product.name)}</strong>${scopeControl}</div>` : filterSearch(state, 'findProduct', scopeControl + detailControl);
  const content = batches ? table(headers('batch', 'product', 'impairmentArrival', 'impairmentAge',
    'remaining', ...valueHeaders, ...impairmentColumns),
    report.items.map((item) => [plain(item.batch_no), productName(item.product_name, item.local_sku),
      plain(item.received_on), quantity(item.age_days), quantity(item.remaining_qty), ...stockValues(item),
      ...impairmentAmounts(item.amounts)]),
    Array.from({ length: valueHeaders.length + impairmentColumns.length + 2 }, (_, index) => index + 3), empty('noDataForMonth')) :
    table(headers('product', 'impairmentAge', 'remaining', ...valueHeaders, ...impairmentColumns, 'actions'), report.items.map((item) => [
      productName(item.product_name, item.local_sku), item.youngest_days === item.oldest_days ? quantity(item.oldest_days) :
        `${quantity(item.youngest_days)}–${quantity(item.oldest_days)}`, quantity(item.remaining_qty),
      ...stockValues(item), ...impairmentAmounts(item.amounts),
      button(t('impairmentBatches', { quantity: item.batch_count }), 'impairment-batches', 'link',
        `${idAttr(item.product_id)} data-name="${escape(item.product_name)}"`),
    ]), Array.from({ length: valueHeaders.length + impairmentColumns.length + 2 }, (_, index) => index + 1), empty('noDataForMonth'));
  const detail = reportBreakdown(state, report.stores || [], impairmentColumns, (row) => impairmentAmounts(row.amounts), [1, 2, 3, 4, 5, 6, 7]);
  return `${title}${metrics(cards)}<section class="panel"><div class="toolbar">${tools}${cutoff}</div>
    ${detail}<div class="report-table">${content}</div>${pager(state, report.next_after_id)}</section>`;
}

function reportCutoff(month, today) {
  if (!month) return today;
  const end = new Date(`${month}-01T00:00:00Z`);
  end.setUTCMonth(end.getUTCMonth() + 1, 0);
  const monthEnd = end.toISOString().slice(0, 10);
  return monthEnd < today ? monthEnd : today;
}

function attachmentAllowed(state, storeId) {
  return ['reports.profit_loss.export', 'reports.product_margin.read', 'expenses.payroll']
    .every((code) => allowed(state, code, storeId)) &&
    (has(state, 'reports.impairment.company.read') || allowed(state, 'reports.impairment.read', storeId));
}

function reportHeader(state, available) {
  const today = localNow(state.timezone).slice(0, 10);
  const month = `<label class="report-filter">${escape(t('month'))}<input class="select" data-control="month"
    type="month" max="${today.slice(0, 7)}" value="${escape(state.month)}"></label>`;
  const shops = reportShops(state, state.reportTab);
  const scope = shops.length ? `<label class="report-filter">${escape(t('store'))}<select class="select" data-control="store">
    ${options([[ALL_STORES, t('allStores')], ...shops.map((item) => [item.id, storeLabel(item)])], state.store)}</select></label>` : '';
  const single = state.reportTab === 'store' && state.store !== ALL_STORES && shops.length > 0;
  const canExport = single && attachmentAllowed(state, state.store);
  const cutoff = state.financialReportDate || reportCutoff(state.month, today);
  const date = canExport ? `<label class="report-filter">${escape(t('reportStockCutoff'))}<input class="select"
    type="date" data-control="financialReportDate" max="${today}" value="${escape(cutoff)}"></label>` : '';
  const exportAction = canExport ? button(t('reportExportAttachment'), 'financial-attachment-export', 'primary',
    `data-store="${escape(state.store)}" data-month="${escape(state.month)}" data-cutoff="${escape(cutoff)}"`) : '';
  const actions = single ? `${button(t('fxReportRates'), 'report-rates')}${button(t('reportVersions'), 'report-versions')}
    ${allowed(state, 'reports.profit_loss.confirm') ? button(t('reportConfirm'), 'report-confirmation-preview') : ''}
    ${exportAction}` : '';
  return `${heading(state)}<section class="panel report-filters">${tabs(available, state.reportTab)}
    <div class="toolbar"><div class="tools">${month}${scope}${date}</div><div class="actions">${actions}</div></div></section>`;
}

function marginViewControl(state) {
  return `<div class="toolbar"><label class="tools">${escape(t('reportMarginView'))}
    <select class="select" data-control="marginView">${options([
      ['current', t('reportMarginDetail')], ['periods', t('reportMarginPeriods')],
    ], state.marginView || 'current')}</select></label></div>`;
}

async function marginPeriodComparison(state, title) {
  const report = await request('/reports/product-margin/statement', { params: { month: state.month,
    store_id: state.store === ALL_STORES ? undefined : state.store, after_product_id: state.before } });
  const values = ({ current, previous, year_to_date }) => [
    quantity(current.shipped), reportAmount(current.revenue), reportAmount(current.cost),
    reportAmount(current.profit), percent(current.rate), percent(previous.rate),
    percent(current.rate == null || previous.rate == null ? null : Number(current.rate) - Number(previous.rate)),
    reportAmount(year_to_date.revenue), reportAmount(year_to_date.profit), percent(year_to_date.rate),
  ];
  const rows = [
    ...report.items.map((item) => [productName(item.product_name, item.local_sku), ...values(item), calculationStatus(item.status)]),
    ...(report.unallocated_refunds ? [[plain(t('reportUnallocatedRefund')), ...values(report.unallocated_refunds),
      `${escape(t('reportPreviousRefundImpact'))} ${reportAmount(report.unallocated_refunds.previous.revenue)}`]] : []),
    [`<strong class="report-total">${escape(t('reportTotal'))}</strong>`, ...values(report.totals), calculationStatus(report.status)],
  ];
  return `${title}${reportIssues(report)}<section class="panel">${marginViewControl(state)}
    <div class="report-table">${table(headers('product', 'reportShippedUnits', 'netRevenue', 'netCost', 'grossProfit',
      'reportGrossRate', 'reportPreviousGrossRate', 'reportMarginChange', 'reportYtdRevenue',
      'reportYtdProfit', 'reportYtdGrossRate', 'status'), rows, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])}</div>
    ${pager(state, report.next_after_product_id)}</section>`;
}

async function reports(state) {
  const available = reportTabs(state);
  if (!available.length) return heading(state) + `<section class="panel">${empty('unavailable')}</section>`;
  if (!available.some(([value]) => value === state.reportTab)) state.reportTab = available[0][0];
  const across = state.store === ALL_STORES;
  const title = reportHeader(state, available);
  const params = { month: state.month, store_id: state.store };
  if (state.reportTab === 'impairment') return impairmentReport(state, title);
  if (state.reportTab === 'unattributed') {
    const report = await request('/reports/unattributed-returns', { params: { month: state.month, after_adjustment_id: state.before } });
    return `${title}${metrics([['totalPending', money(report.pending_cost_cny), 'cash'], ['pendingQty', quantity(report.pending_quantity), 'units'], ['pendingRecords', quantity(report.pending_count)]])}
      <section class="panel report-table">${table(headers('returnReference', 'product', 'returnAt', 'quantity', 'totalPending', 'restoredProvision', 'actions'), report.items.map((item) => [
        plain(item.return_reference), productName(item.product_name, item.local_sku), displayTime(item.received_at, state.timezone), quantity(item.quantity),
        money(item.inventory_cost_cny), money(item.restored_provision),
        has(state, 'inventory.return.manual.confirm') && canMatchReturn(state)
          ? button(t('attribute'), 'attribute-return', 'link', `${idAttr(item.adjustment_id)} data-product="${escape(item.product_id)}"`) : plain(null),
      ]), [3, 4, 5], empty('noPending'))}${pager(state, report.next_after_adjustment_id)}</section>`;
  }
  if (state.reportTab === 'margin') {
    if (state.marginView === 'periods') return marginPeriodComparison(state, title);
    const path = across ? '/reports/product-margin/summary' : '/reports/product-margin';
    const report = await request(path, { params: { ...(across ? { month: state.month } : params), after_product_id: state.before } });
    const aggregate = across ? `${reportScopeNote(report, 'allocatedProductTotals')}${metrics([
      ['netRevenue', reportAmount(report.totals.net_revenue_cny), 'cash'], ['salesCost', reportAmount(report.totals.fifo_sales_cost_cny), 'cash'],
      ['grossProfit', reportAmount(report.totals.gross_profit_cny), 'cash'],
    ])}` : '';
    const unallocated = across ? report.totals : report;
    const detail = across ? reportBreakdown(state, report.stores,
      ['netRevenue', 'netCost', 'grossProfit', 'unallocatedRevenue', 'unallocatedRefunds', 'status', 'reportIssues'],
      ({ amounts, status, issues }) => [reportAmount(amounts.net_revenue_cny), reportAmount(amounts.net_sales_cost_cny),
        reportAmount(amounts.gross_profit_cny), reportAmount(amounts.unallocated_revenue_cny), reportAmount(amounts.unallocated_refunds_cny),
        calculationStatus(status), issueText(issues) || plain(null)], [1, 2, 3, 4, 5]) : '';
    const pending = `<div class="section-pad">${keyDetails([
      ['unallocatedRevenue', reportAmount(unallocated.unallocated_revenue_cny)],
      ['unallocatedRefunds', reportAmount(unallocated.unallocated_refunds_cny)],
    ])}</div>`;
    return `${title}${aggregate}${reportIssues(report)}<section class="panel report-table">${marginViewControl(state)}${pending}${detail}${table(headers('product', 'saleUnits', 'giftUnits', 'receivedRevenue', 'refundAmount', 'salesCost', 'backCost', 'cancelActualReversal', 'cancelEstimatedReversal', 'grossProfit', 'status'), report.items.map((item) => [
      productName(item.product_name, item.local_sku), quantity(item.sale_units), quantity(item.gift_units), reportAmount(item.revenue_cny),
      reportAmount(item.refunds_cny), reportAmount(item.fifo_sales_cost_cny), reportAmount(item.return_cost_reversal_cny),
      reportAmount(item.cancel_actual_cost_reversal_cny), reportAmount(item.cancel_estimated_cost_reversal_cny), reportAmount(item.gross_profit_cny), calculationStatus(item.status),
    ]), [1, 2, 3, 4, 5, 6, 7, 8, 9], empty('noDataForMonth'))}${pager(state, report.next_after_product_id)}</section>`;
  }
  if (across) {
    const report = await request('/reports/store-profit-loss/summary', { params: { month: state.month } });
    const details = profitLossCostDetails({ ...report.totals, status: report.status });
    const breakdown = reportBreakdown(state, report.stores, ['netRevenue', 'netCost', 'inventoryImpairment', 'expenses', 'operatingProfit', 'status', 'reportIssues'], ({ amounts, status, issues }) => [
      reportAmount(amounts.net_revenue_cny), reportAmount(amounts.net_sales_cost_cny), reportAmount(amounts.inventory_impairment_cny),
      reportAmount(amounts.operating_expenses_cny), reportAmount(amounts.operating_profit_cny), calculationStatus(status), issueText(issues) || plain(null),
    ], [1, 2, 3, 4, 5]);
    const labels = report.stores.map((item) => storeLabel(shop(state, item.store_id)) || item.store_name);
    return `${title}${reportScopeNote(report)}${metrics(profitLossTotals(report.totals).map(([key, value]) => [key, value, 'cash']))}${reportIssues(report)}
      <section class="panel"><div class="panel-head"><h2>${escape(t('reportStoreComparison'))}</h2></div>
      ${storeStatementTable(report, labels)}${breakdown}<details class="report-cost-details"><summary>${escape(t('summaryCostDetail'))}</summary>
      <div class="section-pad">${keyDetails(details)}</div></details></section>`;
  }
  const statement = await request('/reports/store-profit-loss/statement', { params });
  const report = statement.report;
  const writable = allowed(state, 'expenses.read') && allowed(state, 'expenses.write');
  const expenseActions = writable ? (item) => button(t('expenseOverride'), 'expense-edit', 'link', idAttr(item.category)) +
    (item.effective_source === 'override' ? button(t('expenseClear'), 'expense-clear', 'link', idAttr(item.category)) : '') : null;
  const rates = reportRateEvidence(report);
  return `${title}${metrics(profitLossTotals(report).map(([key, value]) => [key, value, 'cash']))}${reportIssues(report)}
    <section class="panel"><div class="panel-head"><h2>${escape(t('reportProfitStatement'))}</h2>${calculationStatus(report.status)}</div>
      ${profitStatementTable(statement)}
      <details class="report-cost-details"><summary>${escape(t('summaryCostDetail'))}</summary>
        <div class="section-pad">${keyDetails(profitLossCostDetails(report))}</div></details>
      ${rates ? `<details class="report-cost-details"><summary>${escape(t('fxRateEvidence'))}</summary>${rates}</details>` : ''}
      <details class="report-cost-details"><summary>${escape(t('expenses'))}</summary>${profitLossExpenses(report, expenseActions)}</details>
    </section>`;
}

export const pages = { products, inventory, sales, settings, reports };
