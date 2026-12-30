import { t } from './strings.js';
import { allowed, canCancelShipment, canMatchReturn, has, impairmentStoreNames, shop, skuMappingStores } from './pages.js';
import { accessPayload, roleFields, updateAssignment, userFields } from './access-forms.js';
import {
  accountFields, accountPayload, merchantReviewFields, shopSourceFields, shopSourcePayload,
  storeAssignmentFields, storeUsers,
} from './merchant-forms.js';
import { evidenceFields, reviewDetails, reviewTable } from './count-review.js';
import { chargeBreakdown, chargeDifferences, chargeDraft, chargeDraftPayload, chargeHistory, chargeMoney, chargeSummary } from './inbound-charge-forms.js';
import { profitLossCostDetails, profitLossExpenses, profitLossTotals, reportIssues, reportVersionName, versionComparisonTable, versionDetails, versionTable } from './profit-loss-forms.js';
import { displayRate, rateStatus, reportRateEvidence, reportRateTable } from './report-rate-forms.js';
import { provisionDetails, provisionFields, provisionHistory, provisionPayload } from './provision-forms.js';
import { adjustmentDetails, countDetails, warehouseDraft, warehouseMode, warehousePayload, warehousePicker, warehouseProductPicker } from './stock-forms.js';
import { storeCurrencyHistory, storeCurrencyOptions } from './store-currency-forms.js';
import { ApiError, actualTime, badge, button, displayTime, downloadFile, empty, errorText, escape, field, localNow, money, options, plain,
  quantity, request, selectField, stateText, storeLabel, table, textField, translated } from './ui.js';

const dialog = document.getElementById('task');
const cashInput = 'inputmode="decimal" pattern="[0-9]+(\\.[0-9]{1,6})?"';
const unitsInput = 'type="number" min="1" step="1" max="2147483647" required';
const profitLoss = '/reports/store-profit-loss';
const nowDate = (timezone) => localNow(timezone).slice(0, 10);
const headers = (...keys) => keys.map((key) => t(key));

function footer(label) {
  return `<div class="form-footer">${button(t('cancel'), 'close-task')}<button type="submit" class="button primary">${escape(label)}</button></div>`;
}

function form(name, body, label) {
  return `<form data-task-form="${name}" class="stack">${body}<div class="form-error" role="alert" hidden></div>${footer(label)}</form>`;
}

function keyDetails(items) {
  return `<dl class="key-details">${items.map(([key, value]) => `<div><dt>${escape(t(key))}</dt><dd>${value}</dd></div>`).join('')}</dl>`;
}

export function buildWorkflows(state, onCommit, notify, refreshAccess) {
  let model;
  let operation = 0;
  let productSearch = 0;
  const busy = new WeakSet();
  const show = (title, body, wide = false) => {
    dialog.classList.toggle('wide', wide);
    dialog.innerHTML = `<header class="dialog-head"><h2 id="task-title">${escape(title)}</h2>
      ${button('×', 'close-task', 'square', `aria-label="${escape(t('close'))}"`)}</header><div class="dialog-body">${body}</div>`;
    if (!dialog.open) dialog.showModal();
  };
  const clearDialog = () => { operation += 1; model = null; dialog.replaceChildren(); };
  const close = () => { dialog.close(); clearDialog(); };
  dialog.addEventListener('close', () => { if (!dialog.open && dialog.firstChild) clearDialog(); });
  dialog.addEventListener('cancel', (event) => {
    if (busy.has(dialog.querySelector('[data-task-form="inbound-charge-post"]'))) event.preventDefault();
  });

  async function warehouseProducts(search = '', before = 0, trail = []) {
    const data = await request('/products', { params: { status: 'active', limit: 100, search, before_id: before } });
    return { items: data.items, matched: data.items.length, search, before, trail, next: data.next_before_id };
  }

  async function receiptCatalog(search = '', before = 0, trail = []) {
    const data = await request('/catalog/items', { params: {
      limit: 100, search, before_id: before, linked_only: !has(state, 'catalog.link.manage') || undefined,
    } });
    const items = data.items.filter((item) => !item.product_id || item.product_status === 'active');
    return { items, matched: items.length, search, before, trail, next: data.next_before_id };
  }

  async function moveWarehouseProducts(control, command) {
    const picker = control.closest('[data-product-picker]');
    const current = model;
    const catalog = picker.dataset.productPicker === 'catalog';
    const pageKey = catalog ? 'catalogPage' : 'productPage';
    const page = current[pageKey];
    const search = command === 'warehouse-find-product' ? picker.querySelector('[data-product-search]').value.trim() : page.search;
    let before = 0;
    let trail = [];
    if (command === 'warehouse-product-next') {
      before = page.next;
      trail = [...page.trail, page.before];
    } else if (command === 'warehouse-product-previous') {
      before = page.trail.at(-1);
      trail = page.trail.slice(0, -1);
    }
    const turn = ++productSearch;
    const next = await (catalog ? receiptCatalog : warehouseProducts)(search, before, trail);
    if (turn !== productSearch || model !== current || !picker.isConnected) return;
    const select = picker.querySelector('select');
    const chosen = current[pageKey].items.find((item) => item.id === select.value);
    if (chosen && !next.items.some((item) => item.id === chosen.id)) next.items.unshift(chosen);
    current[pageKey] = next;
    const focused = picker.contains(document.activeElement);
    picker.outerHTML = warehouseProductPicker(next, select.value, select.dataset.taskChange, catalog);
    if (focused) dialog.querySelector(`[name="${select.name}"]`).focus();
  }
  async function orders(action) {
    if (!(action === 'return' ? canMatchReturn(state) : canCancelShipment(state))) return [];
    return (await request('/workspace/orders', { params: { limit: 100, stock_action: action } })).items;
  }
  const orderChoices = () => [['', t('noOrder')], ...model.orders.map((item) => [item.id, `${item.external_order_no} · ${item.store_display_alias || item.store_name}`])];
  const productLabel = (item) => item.local_sku ? `${item.product_name} · ${item.local_sku}` : item.product_name || item.product_id;

  function impairmentStoreFields(selected, hint) {
    const active = state.context.stores.filter((shop) => shop.active);
    return `<fieldset class="access-group"><legend>${escape(t('impairmentStore'))}</legend><p class="help">${escape(t(hint))}</p>
      ${active.length ? `<div class="access-grid">${active.map((shop) => `<label class="choice">
        <input type="checkbox" name="impairment_store" value="${escape(shop.id)}" ${selected.includes(shop.id) ? 'checked' : ''}>
        <span>${plain(storeLabel(shop))}</span></label>`).join('')}</div>` : `<p class="help">${escape(t('allocationNoActiveStores'))}</p>`}</fieldset>`;
  }

  async function receiptDialog() {
    const turn = ++operation;
    show(t('purchase'), empty('loading'));
    const productPage = await warehouseProducts();
    if (turn !== operation) return;
    model = { type: 'receipt', productPage, catalogPage: null, draft: { receipt_source: 'local' } };
    const batch = `RC-${localNow(state.timezone).slice(0, 10).replaceAll('-', '')}-${crypto.randomUUID().slice(0, 6).toUpperCase()}`;
    show(t('purchase'), form('receipt', `<div class="form-grid">
      ${has(state, 'catalog.read') && !state.context.merchant_staff ? selectField(t('receiptProductSource'), 'receipt_source', [
        ['local', t('localProducts')], ['catalog', t('catalogItems')],
      ], 'local', 'data-task-change="receipt-source"', true) : ''}
      <div class="wide stack" data-receipt-product-fields>${warehouseProductPicker(productPage)}</div>
      ${field(t('batch'), 'batch_no', 'required maxlength="64"', batch)}
      ${field(t('receivedAt'), 'received_at', 'type="datetime-local" required', localNow(state.timezone))}
      ${field(t('quantity'), 'quantity', unitsInput, '1')}
      ${field(t('purchasePrice'), 'purchase_price', `${cashInput} required`)}
      ${field(t('shipping'), 'shipping_cost', cashInput, '0')}${field(t('otherCost'), 'other_cost', cashInput, '0')}
      </div>${has(state, 'inventory.batch_allocation.manage') ? impairmentStoreFields([], 'allocationReceiptHint') : ''}`, t('purchase')));
  }

  function receiptProductFields(focus = '') {
    const section = dialog.querySelector('[data-receipt-product-fields]');
    const { draft, catalogPage, productPage } = model;
    if (draft.receipt_source === 'local') {
      section.innerHTML = warehouseProductPicker(productPage, draft.product_id);
      return;
    }
    const item = catalogPage.items.find(({ id }) => id === draft.catalog_item_id);
    let controls = '';
    if (item?.product_id) {
      controls = `<p class="help">${escape(t('receiptUseLinkedProduct', { name: productLabel(item) }))}</p>`;
    } else if (item) {
      controls = selectField(t('catalogLinkMode'), 'receipt_link_mode', [
        ['', t('chooseReceiptLink')], ['existing', t('linkExistingProduct')], ['new', t('receiptConfirmNew')],
      ], draft.receipt_link_mode, 'required data-task-change="receipt-link-mode"', true);
      if (draft.receipt_link_mode === 'existing') {
        controls += warehouseProductPicker(productPage, draft.product_id);
      }
    }
    section.innerHTML = warehouseProductPicker(catalogPage, draft.catalog_item_id, 'receipt-catalog-item', true) + controls;
    if (focus) section.querySelector(`[name="${focus}"]`)?.focus();
  }

  async function changeReceiptSource() {
    const current = model;
    const selector = dialog.querySelector('[name=receipt_source]');
    if (current.draft.receipt_source === 'catalog' && !current.catalogPage) {
      const submitButton = selector.form.querySelector('[type=submit]');
      const section = dialog.querySelector('[data-receipt-product-fields]');
      selector.disabled = true;
      submitButton.disabled = true;
      section.innerHTML = empty('loading');
      try {
        const page = await receiptCatalog();
        if (model !== current) return;
        current.catalogPage = page;
      } catch (error) {
        if (model !== current) return;
        selector.value = current.draft.receipt_source = 'local';
        notify(errorText(error), true);
      } finally {
        selector.disabled = false;
        submitButton.disabled = false;
      }
    }
    receiptProductFields();
  }

  async function batchAllocationDialog(id) {
    const turn = ++operation;
    show(t('configureBatchAllocation'), empty('loading'));
    const details = await request(`/inventory/batches/${id}/allocation`);
    if (turn !== operation) return;
    const { arrived_on: arrival, business_date: today, first_assignment: first, history } = details;
    model = { batchAllocation: details, key: crypto.randomUUID() };
    const dateChoice = first ? `<p class="help">${escape(t('allocationFirstDate', { date: arrival }))}</p>` :
      selectField(t('allocationEffectiveDate'), 'mode', [
        ['from_change_date', t('allocationChangeDate', { date: today > arrival ? today : arrival })],
        ['from_arrival', t('allocationArrivalDate', { date: arrival })],
      ], 'from_change_date', '', true);
    const historyTable = history.length ? `<details class="audit-changes"><summary>${escape(t('allocationHistory'))}</summary>
      ${table(headers('allocationEffectiveDate', 'impairmentStore', 'allocationReason'), history.map((item) => [
        plain(item.effective_on), plain(impairmentStoreNames(item.store_ids, state.context.stores) || t('impairmentUnallocated')),
        plain(item.revision === 1 ? translated('allocationReason', item.reason) : item.reason),
      ]))}</details>` : '';
    show(t('configureBatchAllocation'), form('batch-allocation', `${keyDetails([['batch', plain(details.batch_no)]])}
      ${impairmentStoreFields(history[0]?.store_ids || [], 'allocationEqualHint')}${dateChoice}
      ${textField(t('allocationReason'), 'reason')}${historyTable}`, t('save')));
  }

  async function purchaseCostDialog(id) {
    const turn = ++operation;
    show(t('purchaseCostEdit'), empty('loading'));
    const path = `/inventory/batches/${id}/cost`;
    const details = await request(path);
    if (turn !== operation) return;
    const item = details.current;
    const allocated = details.allocated_fees;
    model = { path, revision: details.latest_revision, key: crypto.randomUUID() };
    const history = details.history.length ? `<details class="details-block"><summary>${escape(t('purchaseCostHistory'))}</summary>
      ${table(headers('time', 'purchaseCostPrevious', 'batchTotalCost', 'purchaseCostReason'), details.history.map((version) => [
        displayTime(version.recorded_at, state.timezone), money(version.before.total_cost), money(version.after.total_cost), plain(version.reason),
      ]), [1, 2])}</details>` : '';
    show(t('purchaseCostEdit'), form('purchase-cost', `${keyDetails([['batch', plain(details.batch_no)], ['receivedQuantity', quantity(item.quantity)],
      ['batchTotalCost', money(item.total_cost)], ['batchRemainingCost', money(item.remaining_cost)],
      ['allocatedShippingCost', chargeMoney(allocated.shipping_cost)], ['allocatedOtherCost', chargeMoney(allocated.other_cost)]])}
      <div class="form-grid">${field(t('purchasePrice'), 'purchase_price', `${cashInput} required`, item.purchase_price)}
      ${field(t('purchaseTotalShipping'), 'shipping_cost', `${cashInput} required`, item.shipping_cost)}
      ${field(t('purchaseTotalOther'), 'other_cost', `${cashInput} required`, item.other_cost)}
      </div>${textField(t('purchaseCostReason'), 'reason', t('purchaseCostNote'))}${history}`, t('save')), true);
  }

  function drawChargeDraft() {
    const title = model.charge ? 'chargeCorrect' : 'inboundChargeNew';
    const current = model.charge ? keyDetails(chargeSummary(model.charge)) : '';
    show(t(title), form('inbound-charge-draft', current + chargeDraft(model), t('chargePreview')), true);
  }

  function drawChargeReversal() {
    show(t('chargeReverse'), form('inbound-charge-reverse', `${keyDetails(chargeSummary(model.charge))}
      ${textField(t('chargeChangeReason'), 'reason', t('chargeReverseHint'), model.draft.reason)}`, t('chargeReviewReversal')), true);
  }

  async function chargeCandidates(before, trail) {
    const edit = model;
    const source = dialog.querySelector('form[data-task-form="inbound-charge-draft"]');
    retainDraft(source);
    const turn = ++operation;
    const result = await request('/inventory/batches', { params: { purchase_only: true, search: edit.draft.batch_search, before_id: before, limit: 8 } });
    if (turn !== operation || (source && !source.isConnected)) return;
    retainDraft(source);
    Object.assign(edit, { candidates: result.items, before, next: result.next_before_id, trail });
    drawChargeDraft();
  }

  async function newInboundCharge() {
    show(t('inboundChargeNew'), empty('loading'), true);
    model = { key: crypto.randomUUID(), selected: new Map(), draft: {
      category: 'shipping', allocation_basis: 'quantity', document_date: nowDate(state.timezone), batch_search: '',
    } };
    await chargeCandidates(0, []);
  }

  async function inboundChargeDetails(id, revision) {
    const turn = ++operation;
    show(t('inboundChargeDetails'), empty('loading'), true);
    const item = await request(`/inbound-charges/${id}`, { params: { revision_id: revision } });
    if (turn !== operation) return;
    const chargeAttr = `data-id="${escape(id)}"`;
    const actions = revision ? button(t('chargeCurrentVersion'), 'inbound-charge-detail', '', chargeAttr) : item.state === 'reversed' ? '' :
      `${button(t('chargeCorrect'), 'inbound-charge-correct', 'primary', chargeAttr)}${button(t('chargeReverse'), 'inbound-charge-reverse', '', chargeAttr)}`;
    const changes = item.changes.length ? `<h3>${escape(t('chargeDifferenceTitle'))}</h3>${chargeDifferences(item)}` : '';
    show(t(revision ? 'chargeHistoricalVersion' : 'inboundChargeDetails'), `<div class="stack">${keyDetails(chargeSummary(item))}
      ${item.reason ? `<p class="help">${plain(item.reason)}</p>` : ''}
      ${item.lines.length ? chargeBreakdown(item) : ''}${changes}
      <details class="details-block"><summary>${escape(t('chargeVersions'))}</summary>${chargeHistory(item, state.timezone)}</details>
      <div class="form-footer">${button(t('close'), 'close-task')}${actions}</div></div>`, true);
  }

  async function startChargeChange(id, reverse) {
    const turn = ++operation;
    show(t(reverse ? 'chargeReverse' : 'chargeCorrect'), empty('loading'), true);
    const charge = await request(`/inbound-charges/${id}`);
    if (turn !== operation) return;
    if (charge.state === 'reversed') throw new ApiError(409, 'inbound_charge_already_reversed');
    model = { key: crypto.randomUUID(), charge, reverse, selected: new Map(), draft: {
      amount: charge.amount, allocation_basis: charge.allocation_basis, batch_search: '', reason: '',
    } };
    if (reverse) {
      drawChargeReversal();
      return;
    }
    for (const row of charge.lines) {
      model.selected.set(row.batch_id, { ...row, id: row.batch_id, quantity: row.receipt_qty });
      model.draft[`${charge.allocation_basis}_${row.batch_id}`] = row.basis_value;
    }
    await chargeCandidates(0, []);
  }

  async function reviewCharge(formNode, command) {
    const active = model;
    const turn = ++operation;
    const path = active.charge ? `/inbound-charges/${active.charge.id}/changes` : '/inbound-charges';
    const preview = await request(`${path}/preview`, { method: 'POST', data: command });
    if (turn !== operation || !formNode.isConnected) return;
    active.path = path;
    active.confirmation = { ...command, preview_version: preview.preview_version, request_key: active.key };
    const title = active.reverse ? 'chargeReviewReversal' : active.charge ? 'chargeReviewCorrection' : 'chargePreview';
    const confirmation = active.reverse ? 'chargeConfirmReverse' : active.charge ? 'chargeConfirmCorrection' : 'chargePost';
    show(t(title), form('inbound-charge-post', `${keyDetails(chargeSummary(preview))}
      ${active.charge ? chargeDifferences(preview) : chargeBreakdown(preview)}
      <div class="actions">${button(t('chargeEditDraft'), 'charge-edit-draft', 'link')}</div>`, t(confirmation)), true);
  }

  function retainDraft(formNode) {
    if (model?.draft && formNode) Object.assign(model.draft, Object.fromEntries(new FormData(formNode)));
  }

  const reportScope = () => ({ store_id: state.store, month: state.month });
  const reportIdentity = (report) => [['store', plain(report.store_name)], ['month', plain(report.month)]];
  const ratePath = (scope) => `/stores/${scope.store_id}/report-rates/${scope.month}`;

  async function reportRates(scope = reportScope()) {
    const turn = ++operation;
    show(t('fxReportRates'), empty('loading'), true);
    const rates = await request(ratePath(scope));
    if (turn !== operation) return;
    model = { scope };
    const store = state.context.stores.find((item) => item.id === scope.store_id);
    const editable = allowed(state, 'reports.fx.manage');
    const choose = editable ? `<details class="details-block"><summary>${escape(t('fxChooseOther'))}</summary>${
      form('report-rate-pick', field(t('currency'), 'currency', 'required maxlength="3" pattern="[A-Za-z]{3}" autocapitalize="characters"'), t('fxEdit'))}</details>` : '';
    show(t('fxReportRates'), `<div class="stack">${keyDetails(reportIdentity({store_name: store?.name, month: scope.month}))}
      ${reportRateTable(rates, editable)}${choose}</div>`, true);
  }

  function drawReportRate(mode, rateValue) {
    const { scope, rate } = model;
    model.mode = mode;
    const store = state.context.stores.find((item) => item.id === scope.store_id);
    const choices = `<div class="actions">
      ${button(t('fxManual'), 'report-rate-mode', mode === 'manual' ? 'primary' : '', 'data-value="manual"')}
      ${button(t('fxRestoreAuto'), 'report-rate-mode', mode === 'auto' ? 'primary' : '', 'data-value="auto"')}
      ${button(t('backToFxRates'), 'report-rates-back')}</div>`;
    const fields = mode === 'manual' ? field(t('fxRateValue'), 'manual_rate',
      'inputmode="decimal" pattern="([0-9]+([.][0-9]{1,8})?|[.][0-9]{1,8})" required', rateValue) :
      `<p class="help">${escape(t('fxAutoHint'))}</p>`;
    show(t('fxEdit'), form('report-rate-save', `${keyDetails([
      ...reportIdentity({store_name: store?.name, month: scope.month}), ['currency', plain(rate.currency)],
      ['fxCurrentRate', displayRate(rate.rate_to_cny)], ['status', rateStatus(rate)],
    ])}${choices}${fields}${field(t('fxNote'), 'note', 'maxlength="500"', model.note)}`, t('save')), true);
  }

  async function editReportRate(scope, currency) {
    if (currency === 'CNY') throw new ApiError(422, 'report_fx_cny_fixed');
    const turn = ++operation;
    show(t('fxEdit'), empty('loading'), true);
    const rate = await request(`${ratePath(scope)}/${currency}`);
    if (turn !== operation) return;
    model = { scope, rate, key: crypto.randomUUID(), note: rate.note, manual: rate.manual_rate ?? rate.rate_to_cny ?? '' };
    drawReportRate('manual', model.manual);
  }

  async function reportVersions(scope = reportScope(), before = 0, trail = [], selected = new Map()) {
    const turn = ++operation;
    show(t('reportVersions'), empty('loading'), true);
    const result = await request(`${profitLoss}/versions`, { params: { ...scope, before_id: before } });
    if (turn !== operation) return;
    model = { scope, before, next: result.next_before_id, trail, selected, versions: result.items };
    const store = state.context.stores.find((item) => item.id === scope.store_id);
    const controls = trail.length || result.next_before_id ? `<div class="actions">
      ${button(t('previous'), 'report-versions-previous', '', trail.length ? '' : 'disabled')}
      ${button(t('next'), 'report-versions-next', '', result.next_before_id ? '' : 'disabled')}</div>` : '';
    show(t('reportVersions'), `<div class="stack">${keyDetails(reportIdentity({store_name: store?.name, month: scope.month}))}
      ${versionTable(result.items, state.timezone, selected)}${controls}
      ${result.items.length ? `<div class="form-footer"><span class="help" data-report-selection aria-live="polite"></span>
        ${button(t('reportCompareVersions'), 'report-compare-versions', 'primary')}</div>` : ''}</div>`, true);
    if (result.items.length) refreshReportSelection();
  }

  function refreshReportSelection() {
    const [base, comparison] = model.selected.values();
    const summary = dialog.querySelector('[data-report-selection]');
    summary.textContent = comparison ? t('reportSelectionPair', { base: reportVersionName(base), comparison: reportVersionName(comparison) }) :
      base ? t('reportSelectionBase', { version: reportVersionName(base) }) : t('reportSelectTwo');
    dialog.querySelector('[data-action="report-compare-versions"]').disabled = !comparison;
    for (const input of dialog.querySelectorAll('[data-task-change="report-version-selection"]')) {
      input.disabled = Boolean(comparison) && !input.checked;
    }
  }

  async function reportComparison() {
    const [base, comparison] = model.selected.values();
    if (!comparison) return;
    const turn = ++operation;
    show(t('reportCompareVersions'), empty('loading'), true);
    const result = await request(`${profitLoss}/comparison`, { params: {
      ...model.scope, base_id: base.revision_id, comparison_id: comparison.revision_id,
    } });
    if (turn !== operation) return;
    show(t('reportCompareVersions'), `<div class="stack">${keyDetails(reportIdentity(result))}
      <div class="actions form-footer">${button(t('reportBackToVersions'), 'report-back-to-versions')}
      ${reportExportButton(result.base)}${reportExportButton(result.comparison)}</div>
      <div class="report-compare-table">${versionComparisonTable(result)}</div></div>`, true);
  }

  function reportExportButton(version) {
    if (!allowed(state, 'reports.profit_loss.export')) return '';
    return button(t('reportExportVersion', { version: reportVersionName(version) }), 'report-version-export', 'primary',
      `data-id="${escape(version.revision_id)}"`);
  }

  async function reportVersionDetail(id) {
    const scope = model.scope;
    const turn = ++operation;
    show(t('reportViewVersion'), empty('loading'), true);
    const { version, report } = await request(`${profitLoss}/versions/${id}`, { params: scope });
    if (turn !== operation) return;
    const rates = reportRateEvidence(report);
    show(reportVersionName(version), `<div class="stack">
      ${keyDetails([...reportIdentity(report), ...versionDetails(version, state.timezone)])}
      ${keyDetails([...profitLossTotals(report), ...profitLossCostDetails(report)])}${reportIssues(report)}
      ${rates ? `<section><h3>${escape(t('fxRateEvidence'))}</h3>${rates}</section>` : ''}
      <section><h3>${escape(t('expenses'))}</h3>${profitLossExpenses(report)}</section>
      <div class="form-footer">${button(t('reportBackToVersions'), 'report-back-to-versions')}${reportExportButton(version)}</div></div>`, true);
  }

  async function reportConfirmationPreview() {
    const scope = reportScope();
    const turn = ++operation;
    show(t('reportConfirm'), empty('loading'), true);
    const { report, version, preview_version } = await request(`${profitLoss}/confirmation`, { params: scope });
    if (turn !== operation) return;
    const totals = profitLossTotals(report);
    const facts = profitLossCostDetails(report).filter(([key]) => ['netCost', 'inventoryImpairment', 'status'].includes(key));
    const body = `${keyDetails([...reportIdentity(report), ...totals, ...facts])}${reportIssues(report)}`;
    if (version?.confirmed_at) {
      show(t('reportConfirm'), `<div class="stack">${body}<p class="help">${escape(t('reportAlreadyConfirmed', { version: reportVersionName(version) }))}</p>
        <div class="form-footer">${button(t('reportVersions'), 'report-versions')}</div></div>`, true);
      return;
    }
    model = { scope, confirmation: { request_key: crypto.randomUUID(), preview_version } };
    show(t('reportConfirm'), form('report-confirmation', `${body}<p class="help">${escape(t('reportConfirmationHint'))}</p>`, t('reportConfirmSave')), true);
  }

  function componentChoices() {
    return (model.detail?.components || []).filter((item) => model.draft.product_id === item.product_id).map((item) => [
      item.component_id, `${productLabel(item)} · ${t(item.component_role)} · ${item.quantity} ${t('units')}`,
    ]);
  }

  function returnTabs() {
    const choices = [
      ...(canMatchReturn(state) ? [['matched', 'matchedReturn']] : []),
      ...(has(state, 'inventory.return.manual.confirm') ? [['manual', 'manualReturn']] : []),
    ];
    return `<div class="tabs dialog-tabs" role="tablist">${choices.map(([mode, label]) =>
      `<button type="button" class="tab" role="tab" aria-selected="${model.mode === mode}" data-action="return-mode" data-value="${mode}">${escape(t(label))}</button>`).join('')}</div>`;
  }

  async function returnDialog() {
    const turn = ++operation;
    show(t('returnIn'), empty('loading'));
    const [productPage, sales] = await Promise.all([
      has(state, 'inventory.return.manual.confirm') ? warehouseProducts() : null, orders('return'),
    ]);
    if (turn !== operation) return;
    model = { type: 'return', mode: canMatchReturn(state) ? 'matched' : 'manual',
      productPage, orders: sales, key: crypto.randomUUID(),
      draft: { order_id: '', product_id: '', origin_batch_id: '', component_id: '', quantity: '1', received_at: localNow(state.timezone),
        return_reference: `RT-${crypto.randomUUID().slice(0, 8).toUpperCase()}`, restored_provision: '0', prior_stock_days: '0' } };
    drawReturn();
  }

  function drawReturn() {
    const draft = model.draft;
    const manual = model.mode === 'manual';
    const waiting = Boolean(draft.order_id && model.detail?.order_id !== draft.order_id);
    const searchInput = manual ? dialog.querySelector('[data-product-search]') : null;
    const searchFocused = searchInput && searchInput === document.activeElement;
    const orderParts = model.detail?.components || [];
    const components = orderParts.filter((item) => item.product_id === draft.product_id);
    const candidates = Array.from(new Map(orderParts.map((item) => [item.product_id, productLabel(item)])));
    const origins = Array.from(new Map(components.flatMap((item) => (item.allocations || []).map((allocation) => [allocation.batch_id, allocation.batch_no]))));
    const body = `<div class="form-grid">
      ${!manual || model.orders.length ? selectField(t('originalSale'), 'order_id', orderChoices(), draft.order_id, `data-task-change="order" ${!manual ? 'required' : ''}`, true) : ''}
      ${waiting ? `<p class="help wide" role="status">${escape(t(model.orderLoading ? 'loading' : 'returnOrderReload'))}</p>` : ''}
      ${manual ? warehouseProductPicker(model.productPage, draft.product_id, 'product') :
        selectField(t('product'), 'product_id', [['', t('fieldProduct')], ...candidates], draft.product_id, 'required data-task-change="product"', true)}
      ${manual && model.detail ? selectField(t('verifiedPart'), 'component_id', [['', t('noProvenSale')], ...componentChoices()], draft.component_id, '', true) : ''}
      ${origins.length ? selectField(t('originBatch'), 'origin_batch_id', [['', t('autoMatch')], ...origins], draft.origin_batch_id, '', true) : ''}
      ${field(t('backQuantity'), 'quantity', unitsInput, draft.quantity)}
      ${field(t('returnAt'), 'received_at', 'type="datetime-local" required', draft.received_at)}
      ${field(t('returnReference'), 'return_reference', 'required maxlength="96"', draft.return_reference, true)}
      ${manual ? `${field(t('originalUnitCost'), 'original_unit_cost', `${cashInput} required`, draft.original_unit_cost)}
        ${field(t('legacyAge'), 'prior_stock_days', 'type="number" min="0" step="1" max="2147483647" required', draft.prior_stock_days)}
        ${field(t('restoredProvision'), 'restored_provision', `${cashInput} required`, draft.restored_provision, true)}${textField(t('evidence'), 'evidence', t('manualEvidence'))}` : ''}
      </div>`;
    show(t('returnIn'), returnTabs() + form(manual ? 'manual-return' : 'preview-return', body, t(manual ? 'confirmReturn' : 'previewSources')));
    dialog.querySelector('[type=submit]').disabled = waiting;
    if (searchInput) {
      const replacement = dialog.querySelector('[data-product-search]');
      replacement.value = searchInput.value;
      if (searchFocused) replacement.focus();
    }
    if (manual && draft.evidence) dialog.querySelector('[name=evidence]').value = draft.evidence;
  }

  async function cancellationDialog(orderId) {
    const turn = ++operation;
    show(t('shipmentCancellation'), empty('loading'));
    const [sales, detail] = await Promise.all([
      orderId ? Promise.resolve([]) : orders('cancel'),
      orderId ? request(`/sales-orders/${orderId}`) : Promise.resolve(null),
    ]);
    if (turn !== operation) return;
    model = { type: 'cancellation', orders: sales, detail, fixedOrder: Boolean(orderId), key: crypto.randomUUID(),
      draft: { order_id: orderId || '', component_id: detail?.components[0]?.component_id || '', quantity: '1', warehouse_reference: '', not_shipped: false } };
    drawCancellation();
  }

  function drawCancellation() {
    const draft = model.draft;
    const choices = (model.detail?.components || []).map((item) => [
      item.component_id, `${item.source_line_key} · ${productLabel(item)} · ${t(item.component_role)} · ${item.quantity} ${t('units')}`,
    ]);
    const orderPicker = model.fixedOrder ? keyDetails([['orderNumber', plain(model.detail.external_order_no)]]) :
      selectField(t('originalSale'), 'order_id', orderChoices(), draft.order_id, 'data-task-change="order" required', true);
    show(t('shipmentCancellation'), form('preview-cancellation', `<div class="form-grid">${orderPicker}
      ${selectField(t('verifiedPart'), 'component_id', [['', t('selectPart')], ...choices], draft.component_id, 'required data-task-change="cancel-component"', true)}
      ${field(t('cancelQuantity'), 'quantity', unitsInput, draft.quantity)}
      ${field(t('returnReference'), 'warehouse_reference', 'required maxlength="96"', draft.warehouse_reference)}
      ${textField(t('evidence'), 'evidence', t('cancelEvidenceHint'))}
      <label class="wide"><input name="not_shipped" type="checkbox" required${draft.not_shipped ? ' checked' : ''}> ${escape(t('cancelUnshippedCheck'))}</label>
      </div>`, t('previewCancellation')));
    if (draft.evidence) dialog.querySelector('[name=evidence]').value = draft.evidence;
  }

  async function selectOrder(orderId) {
    const turn = ++operation;
    const current = model;
    const returning = current.type === 'return';
    current.draft.order_id = orderId;
    current.draft.component_id = '';
    current.draft.origin_batch_id = '';
    if (returning) {
      current.detail = null;
      current.orderLoading = Boolean(orderId);
      if (current.mode === 'matched') current.draft.product_id = '';
      drawReturn();
      if (!orderId) return;
    }
    try {
      const detail = orderId ? await request(`/sales-orders/${orderId}`) : null;
      if (model !== current || turn !== operation) return;
      current.detail = detail;
      if (current.type === 'cancellation') {
        current.draft.component_id = detail?.components[0]?.component_id || '';
        current.draft.not_shipped = false;
        drawCancellation();
      } else if (current.type === 'attribution') {
        current.draft.component_id = componentChoices()[0]?.[0] ?? '';
        drawAttribution();
      }
    } catch (error) {
      if (model === current && turn === operation) throw error;
    } finally {
      if (returning && model === current && turn === operation) {
        retainDraft(dialog.querySelector('form'));
        current.orderLoading = false;
        if (current.mode === 'matched') current.draft.product_id = current.detail?.components[0]?.product_id || '';
        drawReturn();
      }
    }
  }

  async function orderDetail(orderId) {
    const turn = ++operation;
    show(t('details'), empty('loading'), true);
    const detail = await request(`/sales-orders/${orderId}`);
    if (turn !== operation) return;
    const finance = allowed(state, 'sales.refund.confirm', detail.store_id);
    const [context, paymentHistory, detailHistory, withdrawal, amountReviews] = await Promise.all([
      finance ? request(`/sales-orders/${orderId}/refunds`) : Promise.resolve(null),
      request(`/sales-orders/${orderId}/payment-time-changes`),
      request(`/sales-orders/${orderId}/detail-changes`),
      finance ? request(`/sales-orders/${orderId}/refund-withdrawals`) : Promise.resolve(null),
      finance ? request(`/sales-orders/${orderId}/amount-refund-reviews`) : Promise.resolve(null),
    ]);
    if (turn !== operation) return;
    const pendingWithdrawal = withdrawal?.items.find((item) => item.state === 'pending');
    model = { type: 'order', detail, context, paymentHistory, detailHistory, withdrawal, pendingWithdrawal,
      amountReviews, key: crypto.randomUUID() };
    const parts = detail.components.map((part) => `<details class="details-block"><summary>${plain(productLabel(part))} · ${escape(t(part.component_role))} · ${quantity(part.quantity)} ${escape(t('units'))}</summary>
      ${table(headers('sourceBatch', 'quantity', 'unitCost', 'salesCost'), (part.allocations || []).map((allocation) => [plain(allocation.batch_no),
        quantity(allocation.quantity), money(allocation.unit_cost), money(allocation.cost_amount)]), [1, 2, 3], empty('noCostParts'))}</details>`).join('');
    const refunds = context ? `<h3>${escape(t('refunds'))}</h3>${table(headers('refundDate', 'refundAmount', 'refundComponents', 'refundUnassigned', 'status', 'actions'),
      context.refunds.map((item) => {
        const id = `data-id="${escape(item.refund_id)}"`;
        const reversed = item.state === 'reversed';
        const actions = reversed ? '' : button(t('refundCorrect'), 'refund-edit', 'link', id)
          + (pendingWithdrawal ? '' : button(t('refundReverse'), 'refund-reverse', 'link', id));
        return [`${plain(item.refunded_on)}<small class="refund-row-id">${plain(item.refund_no)}</small>`, `${money(item.amount)} ${plain(item.currency)}`,
          money(item.allocated_amount), money(item.unallocated_amount), badge(reversed ? 'refund_reversed' : 'confirmed'),
          `<div class="refund-row-actions">${actions}${button(t('refundHistory'), 'refund-history', 'link', id)}
            ${!reversed && Number(item.unallocated_amount) ? button(t('refundAllocate'), 'refund-backfill', 'link', id) : ''}</div>`];
      }), [1, 2, 3], empty('noRefunds'))}` : '';
    const action = [
      detail.stock_state === 'posted' && detail.components.length && canCancelShipment(state, detail.store_id)
        ? button(t('shipmentCancellation'), 'cancel-shipment-dialog', '', `data-id="${escape(detail.order_id)}"`) : '',
      context && context.refund_state === 'refunded' && context.order_revision_no && context.currency ? button(t('refund'), 'refund-dialog', 'primary') : '',
    ].join('');
    const payments = paymentHistory.items.length ? `<h3>${escape(t('paymentTimeChanges'))}</h3>
      ${table(headers('paymentPrevious', 'paymentProposed', 'status', 'actions'), paymentHistory.items.map((item) => [
        displayTime(item.old_paid_at, state.timezone), displayTime(item.new_paid_at, state.timezone),
        `${plain(translated('paymentTimeState', item.state))}${item.reason_code && item.reason_code !== 'payment_time_review_pending' && item.state === 'pending_finance'
          ? `<br><small>${escape(t(`error.${item.reason_code}`, {}, t('paymentInventoryDetail')))}</small>` : ''}`,
        paymentHistory.can_review && item.state === 'pending_finance'
          ? button(t('paymentTimeReview'), 'payment-time-review', 'link', `data-id="${item.revision}"`) : plain(null),
      ]))}` : '';
    const changes = detailHistory.items.length ? `<h3>${escape(t('saleDetailChanges'))}</h3>
      ${table(headers('saleDetailOld', 'saleDetailNew', 'saleDetailFulfillment', 'status', 'actions'),
        detailHistory.items.map((item) => [
          detailLines(item.old_lines), detailLines(item.new_lines), plain(translated('saleFulfillment', item.fulfillment_state)),
          `${plain(translated('saleDetailState', item.state))}${item.reason_code && item.state === 'detail_pending'
            ? `<br><small>${escape(t(`error.${item.reason_code}`, {}, t('saleDetailReviewHint')))}</small>` : ''}`,
          detailHistory.can_review && item.state === 'detail_pending'
            ? button(t('saleDetailReview'), 'sale-detail-review', 'link', `data-id="${item.revision}"`) : plain(null),
        ]))}` : '';
    const withdrawalReviews = withdrawal?.items.length ? `<h3>${escape(t('refundWithdrawalHistory'))}</h3>
      ${table(headers('refundWithdrawalObservedAt', 'status', 'paymentDecision', 'refundWithdrawalReason', 'actions'),
        withdrawal.items.map((item) => {
          const keep = item.decisions.filter((choice) => choice.action === 'keep').length;
          return [displayTime(item.observed_at, state.timezone), plain(translated('refundWithdrawalState', item.state)),
            item.state === 'reviewed' ? plain(t('refundWithdrawalTotals', { keep, reversed: item.decisions.length - keep })) : plain(null),
            plain(item.reason), item.state === 'pending' ? button(t('refundWithdrawalReview'), 'refund-withdrawal-review', 'link') : plain(null)];
        }))}` : '';
    const amountHistory = amountReviews?.items.length ? `<h3>${escape(t('amountReviewHistory'))}</h3>
      ${table(headers('amountReviewOld', 'amountReviewNew', 'amountReviewObservedTotal', 'status', 'paymentDecision', 'amountReviewReason', 'actions'),
        amountReviews.items.map((item) => [
          money(item.old_amount), `${money(item.proposed_amount)} ${plain(item.currency)}`, money(item.observed_refund_total),
          plain(translated('amountReviewState', item.state)), item.action ? plain(translated('amountReviewDecision', item.action)) : plain(null),
          plain(item.reason), item.state === 'pending' ? button(t('amountReviewOpen'), 'amount-refund-review', 'link') : plain(null),
        ]), [0, 1, 2])}` : '';
    const pendingReason = detail.stock_state === 'pending' && detail.reason_code ?
      [['pendingOrderReason', plain(t(`error.${detail.reason_code}`, {}, detail.reason_code))]] : [];
    const sourceLines = detail.source_lines?.length ? `<h3>${escape(t('sourceOrderLines'))}</h3>${table(
      headers('jingzhiSalesSku', 'orderedPacks'), detail.source_lines.map((line) => [plain(line.sales_sku), quantity(line.packs)]), [1])}` : '';
    show(detail.external_order_no, `<div class="stack">${keyDetails([['store', plain(shop(state, detail.store_id)?.name)], ['paidAt', displayTime(detail.paid_at, state.timezone)],
      ...(detail.merchant_status ? [['merchantOrderStatus', plain(detail.stock_state === 'posted' && detail.merchant_status === '30'
        ? t('merchantPacked') : translated('merchantStatus', detail.merchant_status))],
        ['merchantShipped', displayTime(detail.logistics_at, state.timezone)]] : []),
      ['receipts', `${money(detail.order_amount)} ${plain(detail.order_currency)}`], ['actual', money(detail.actual_cost)], ['estimated', money(detail.estimated_cost)],
      ['salesCost', money(detail.total_cost)], ['stockState', badge(detail.stock_state)], ...pendingReason])}${sourceLines}${payments}${changes}<h3>${escape(t('fifoBatches'))}</h3>
      ${parts || empty('noCostParts')}${amountHistory}${withdrawalReviews}${refunds}${action ? `<div class="form-footer">${action}</div>` : ''}</div>`, true);
  }

  function detailLines(lines) {
    return lines.map((line) => `${plain(line.sales_sku)} × ${quantity(line.packs)}`).join('<br>') || plain(null);
  }

  function saleDetailReview(revision) {
    const item = model.detailHistory.items.find((entry) => entry.revision === Number(revision));
    if (!item) return;
    model.detailRevision = item.revision;
    const actions = [['', t('paymentChoose')], ['keep_original', t('saleDetailKeep')]];
    if (item.can_confirm_unshipped) actions.push(['confirm_unshipped', t('saleDetailConfirm')]);
    const hint = item.reason_code ? t(`error.${item.reason_code}`, {}, t('saleDetailReviewHint')) : t('saleDetailReviewHint');
    show(t('saleDetailReview'), form('sale-detail-review', `${keyDetails([
      ['saleDetailOld', detailLines(item.old_lines)], ['saleDetailNew', detailLines(item.new_lines)],
      ['saleDetailFulfillment', plain(translated('saleFulfillment', item.fulfillment_state))],
    ])}<p class="help">${escape(hint)}</p>
    ${selectField(t('paymentDecision'), 'action', actions, '', 'required', true)}
    ${textField(t('paymentReviewReason'), 'reason')}`, t('save')));
  }

  function paymentReview(revision) {
    const item = model.paymentHistory.items.find((entry) => entry.revision === Number(revision));
    if (!item) return;
    model.paymentRevision = item.revision;
    show(t('paymentTimeReview'), form('payment-time-review', `${keyDetails([
      ['paymentPrevious', displayTime(item.old_paid_at, state.timezone)],
      ['paymentProposed', displayTime(item.new_paid_at, state.timezone)],
      ['paymentMonths', plain([...new Set([item.old_month.slice(0, 7), item.new_month.slice(0, 7)])].join(' / '))],
    ])}<p class="help">${escape(t('paymentReviewHint'))}</p>
    ${selectField(t('paymentDecision'), 'action', [['', t('paymentChoose')], ['approve', t('paymentApprove')], ['reject', t('paymentReject')]], '', 'required', true)}
    ${textField(t('paymentReviewReason'), 'reason')}`, t('save')));
  }

  function refundDialog() {
    const context = model.context;
    show(t('refund'), form('refund', `${keyDetails([['orderNumber', plain(context.external_order_no)],
      ['receipts', `${money(context.original_amount)} ${plain(context.currency)}`], ['confirmedAmount', money(context.confirmed_amount)]])}
      <div class="form-grid">${field(`${t('refundAmount')} (${context.currency})`, 'amount', `${cashInput} required`)}
      ${field(t('refundDate'), 'refunded_on', 'type="date" required', nowDate(state.timezone))}</div>`, t('refund')));
  }

  function refundCorrectionDialog(id) {
    const item = model.context.refunds.find((refund) => refund.refund_id === id && refund.state === 'confirmed');
    if (!item) return;
    model.refundRevision = item;
    model.key = crypto.randomUUID();
    show(t('refundCorrect'), form('refund-edit', `${keyDetails([
      ['refundNumber', plain(item.refund_no)],
    ])}<div class="form-grid">
      ${field(`${t('refundAmount')} (${item.currency})`, 'amount', `${cashInput} required`, item.amount)}
      ${field(t('refundDate'), 'refunded_on', 'type="date" required', item.refunded_on)}
    </div>${textField(t('refundCorrectionReason'), 'reason')}`, t('save')));
  }

  function refundReversalDialog(id) {
    const item = model.context.refunds.find((refund) => refund.refund_id === id && refund.state === 'confirmed');
    if (!item) return;
    model.refundRevision = item;
    model.key = crypto.randomUUID();
    show(t('refundReverse'), form('refund-reverse', `${keyDetails([
      ['refundNumber', plain(item.refund_no)], ['refundDate', plain(item.refunded_on)],
      ['refundAmount', `${money(item.amount)} ${plain(item.currency)}`],
    ])}<p class="help">${escape(t('refundReverseNote', { month: item.refund_month }))}</p>
    ${textField(t('refundReverseReason'), 'reason')}`, t('refundReverseConfirm')));
  }

  function refundWithdrawalDialog() {
    const review = model.pendingWithdrawal;
    if (!review) return;
    model.key = crypto.randomUUID();
    const actions = [['', t('paymentChoose')], ['keep', t('refundWithdrawalKeep')], ['reverse', t('refundReverse')]];
    show(t('refundWithdrawalReview'), form('refund-withdrawal-review', `<p class="help">${escape(t('refundWithdrawalHint'))}</p>
      ${table(headers('refundDate', 'refundAmount', 'paymentDecision'), model.withdrawal.refunds.map((item) => [
        plain(item.refunded_on), `${money(item.amount)} ${plain(item.currency)}`,
        selectField(item.refund_no, `decision_${item.refund_id}`, actions, '', 'required', true),
      ]), [1])}${textField(t('refundWithdrawalReason'), 'reason')}`, t('refundWithdrawalSubmit')), true);
  }

  function amountReviewDialog() {
    const { items, refunds, can_adopt: canAdopt, confirmed_refund_total: total } = model.amountReviews;
    const review = items.find((item) => item.state === 'pending');
    if (!review) return;
    model.key = crypto.randomUUID();
    model.amountReview = review;
    const actions = [['', t('paymentChoose')], ['keep', t('amountReviewDecision.keep')]];
    if (canAdopt) actions.push(['adopt', t('amountReviewDecision.adopt')]);
    show(t('amountReviewOpen'), form('amount-refund-review', `${keyDetails([
      ['amountReviewOld', `${money(review.old_amount)} ${plain(review.currency)}`],
      ['amountReviewNew', `${money(review.proposed_amount)} ${plain(review.currency)}`],
      ['confirmedAmount', `${money(total)} ${plain(review.currency)}`],
    ])}<p class="help">${escape(t(canAdopt ? 'amountReviewApplyHint' : 'amountReviewBlockedHint'))}</p>
      ${refunds.length ? table(headers('refundNumber', 'refundDate', 'refundAmount'), refunds.map((item) => [
        plain(item.refund_no), plain(item.refunded_on), `${money(item.amount)} ${plain(item.currency)}`,
      ]), [2]) : ''}
      ${selectField(t('paymentDecision'), 'action', actions, '', 'required', true)}
      ${textField(t('amountReviewReason'), 'reason')}`, t('refundWithdrawalSubmit')), true);
  }

  async function refundHistoryDialog(orderId, refundId, before = 0, trail = []) {
    const turn = ++operation;
    show(t('refundHistory'), empty('loading'), true);
    const history = await request(`/sales-orders/${orderId}/refunds/${refundId}/versions`, {
      params: { before_revision: before },
    });
    if (turn !== operation) return;
    model = { orderId, refundId, before, trail, next: history.next_before_revision };
    const controls = trail.length || model.next ? `<div class="actions">
      ${button(t('previous'), 'refund-history-previous', '', trail.length ? '' : 'disabled')}
      ${button(t('next'), 'refund-history-next', '', model.next ? '' : 'disabled')}</div>` : '';
    show(t('refundHistory'), `<div class="stack">${keyDetails([['refundNumber', plain(history.current.refund_no)]])}
      ${table(headers('reportVersion', 'refundDate', 'refundAmount', 'refundComponents', 'status', 'refundVersionReason', 'time'),
        history.items.map((item) => [
          plain(t('reportVersionNumber', { number: item.revision })), plain(item.refunded_on),
          `${money(item.amount)} ${plain(item.currency)}`, money(item.allocated_amount),
          plain(translated('refundVersionState', item.state)),
          `<span class="refund-version-reason">${plain(item.correction_reason)}</span>`, displayTime(item.confirmed_at, state.timezone),
        ]), [2, 3])}${controls}</div>`, true);
  }

  async function attributionDialog(id, product) {
    const turn = ++operation;
    show(t('attribute'), empty('loading'));
    const sales = await orders('return');
    if (turn !== operation) return;
    model = { type: 'attribution', orders: sales, id, draft: { product_id: product, order_id: '', component_id: '' } };
    drawAttribution();
  }

  function drawAttribution() {
    const draft = model.draft;
    show(t('attribute'), form('attribution', `<div class="form-grid">${selectField(t('originalSale'), 'order_id', orderChoices(), draft.order_id,
      'required data-task-change="order"', true)}${selectField(t('verifiedPart'), 'component_id', [['', t('selectPart')], ...componentChoices()], draft.component_id, 'required', true)}
      ${textField(t('evidence'), 'evidence')}</div>`, t('attribute')));
    if (draft.evidence) dialog.querySelector('[name=evidence]').value = draft.evidence;
  }

  async function expenseDialog(category, clear) {
    const turn = ++operation;
    const title = t(clear ? 'expenseClear' : 'expenseEdit');
    show(title, empty('loading'));
    const path = `/stores/${state.store}/expenses`;
    const expenses = await request(path, { params: { month: state.month } });
    if (turn !== operation) return;
    const item = expenses.items.find((row) => row.category === category);
    model = { type: 'expense', item, path: `${path}/${state.month}/${category}`, clear, key: crypto.randomUUID() };
    show(title, form('expense', `<h3>${escape(translated('expense', category))} · ${plain(state.month)}</h3>
      ${keyDetails([['oaAmount', money(item.oa_amount)], ['effectiveAmount', money(item.effective_amount)]])}
      ${clear ? `<p class="muted">${escape(t('expenseClearNote'))}</p>` : field(t('expenseAmount'), 'amount', `${cashInput} required`, item.effective_amount ?? '')}
      ${textField(t('expenseReason'), 'reason')}`, t(clear ? 'expenseClear' : 'save')));
  }

  async function committed(message, formDuringRefresh = null) {
    if (!formDuringRefresh) close();
    notify(message);
    await onCommit();
    if (formDuringRefresh?.isConnected) close();
  }

  async function storeCurrencyDialog(id, before = 0, trail = []) {
    const turn = ++operation;
    show(t('storeCurrencyHistory'), empty('loading'), true);
    const path = `/stores/${id}/currency`;
    const data = await request(path, { params: { before_revision: before } });
    if (turn !== operation) return;
    model = { id, path, data, before, trail, key: crypto.randomUUID() };
    const current = keyDetails([
      ['store', plain(data.store_name)], ['storeCurrencyCurrent', plain(data.current?.currency)],
      ['currencyEffectiveFrom', plain(data.current?.effective_from)],
    ]);
    const edit = data.can_manage ? form('store-currency-save', `<div class="form-grid">
      ${selectField(t('currency'), 'currency', [['', t('storeCurrencyChoose')], ...storeCurrencyOptions(data.allowed_currencies)],
      data.current?.currency || '', 'required', true)}
      ${field(t('currencyEffectiveFrom'), 'effective_from', 'type="date" min="1000-01-01" required', data.business_date)}
      </div><p class="help">${escape(t('storeCurrencyEffectiveHint'))}</p>`, t('storeCurrencySave')) : '';
    const controls = trail.length || data.next_before_revision ? `<div class="actions">
      ${button(t('previous'), 'store-currency-previous', '', trail.length ? '' : 'disabled')}
      ${button(t('next'), 'store-currency-next', '', data.next_before_revision ? '' : 'disabled')}</div>` : '';
    show(t(data.can_manage ? 'manageStoreCurrency' : 'storeCurrencyHistory'), `<div class="stack">${current}${edit}
      <section><h3>${escape(t('storeCurrencyHistory'))}</h3>${storeCurrencyHistory(data, state.timezone)}${controls}</section></div>`, true);
  }

  function storeAliasDialog(id) {
    const store = shop(state, id);
    if (!store || !allowed(state, 'store.alias.manage', id)) throw new ApiError(403, 'workspace_permission_denied');
    operation += 1;
    model = { path: `/stores/${id}/display-alias`, alias: store.display_alias };
    show(t('editStoreAlias'), form('store-alias', `${keyDetails([['sourceStoreName', plain(store.name)]])}
      ${field(t('storeAlias'), 'display_alias', 'maxlength="192"', store.display_alias)}
      <p class="help">${escape(t('storeAliasHint'))}</p>`, t('save')));
  }

  function productSkuDialog(control) {
    operation += 1;
    const { id, name, sku } = control.dataset;
    const current = JSON.parse(sku);
    model = { path: `/products/${id}/local-sku`, sku: current };
    show(t('editInternalSku'), form('product-sku', `${keyDetails([['product', plain(name)]])}
      ${field(t('internalSku'), 'local_sku', 'required maxlength="128" autocomplete="off"', current)}`, t('save')));
  }

  async function catalogLinkDialog(item) {
    const turn = ++operation;
    const reviewing = Boolean(item.review_version);
    show(t(reviewing ? 'catalogLinkReview' : 'linkCatalogProduct'), empty('loading'));
    const productPage = await warehouseProducts();
    if (turn !== operation) return;
    if (reviewing) {
      const currentProduct = item.product_status === 'active' ? item.product_id : '';
      if (currentProduct && !productPage.items.some(({ id }) => id === currentProduct)) {
        productPage.items.unshift({ id: currentProduct, name: item.product_name, local_sku: item.local_sku });
      }
      model = { item, productPage };
      const fields = [
        ['catalogItems', plain(item.name)],
        ['catalogCode', plain(item.code)],
        ['catalogSourceSpecification', catalogSpecification(item.source_fields)],
        ['catalogCurrentProduct', plain(productLabel(item))],
        ['catalogLocalSpecification', catalogSpecification(item.product_fields)],
        ['catalogMatchBasis', plain(t(`catalogMatch.${item.reason}`))],
      ];
      if (item.source_conflict?.name) {
        fields.push(['catalogConflictingObservation', `${plain(item.source_conflict.name)}<br>${catalogSpecification(item.source_conflict.fields)}`]);
      }
      if (item.evidence) {
        fields.push(['catalogMatchEvidence', plain(`${t(`catalogEvidenceSource.${item.evidence.source}`)} · ${item.evidence.reference}`)]);
      }
      show(t('catalogLinkReview'), form('catalog-link-review', `${keyDetails(fields)}
        <p class="help">${escape(t('catalogLinkReviewHint'))}</p>
        ${warehouseProductPicker(productPage, currentProduct)}
        ${textField(t('catalogLinkReviewReason'), 'reason')}`, t('catalogLinkReviewSave')));
      return;
    }
    model = { item, productPage, draft: {
      link_mode: productPage.items.length ? 'existing' : 'new', product_id: '', name: item.name, local_sku: '',
    } };
    drawCatalogLink();
  }

  function catalogSpecification(fields) {
    const known = ['model', 'color', 'texture'].map((key) => [key, fields?.[key]]).filter(([, value]) => value);
    return known.length ? plain(known.map(([key, value]) => `${t(`catalogSpec.${key}`)} ${value}`).join(' · ')) : plain(null);
  }

  function drawCatalogLink() {
    const { item, productPage, draft } = model;
    const choice = selectField(t('catalogLinkMode'), 'link_mode', [
      ['existing', t('linkExistingProduct')], ['new', t('createLinkedProduct')],
    ], draft.link_mode, 'data-task-change="catalog-link-mode"', true);
    const target = draft.link_mode === 'existing' ? warehouseProductPicker(productPage, draft.product_id) :
      `${field(t('name'), 'name', 'required maxlength="255"', draft.name)}
        ${field(t('internalSku'), 'local_sku', 'required maxlength="128" autocomplete="off"', draft.local_sku)}`;
    show(t('linkCatalogProduct'), form('catalog-link', `${keyDetails([
      ['catalogItems', plain(item.name)], ['catalogCode', plain(item.code)], ['specification', plain(item.specification)],
    ])}<div class="form-grid">${choice}${target}</div>`, t('save')));
  }

  async function catalogAutoPreview(offset = 0) {
    const turn = ++operation;
    show(t('catalogAutoPreview'), empty('loading'), true);
    const preview = await request('/catalog/auto-links/preview', { params: { offset } });
    if (turn !== operation) return;
    model = { preview, offset, key: crypto.randomUUID() };
    const counts = keyDetails([
      ['catalogAutoReady', quantity(preview.counts.auto)], ['catalogAutoPending', quantity(preview.counts.pending)],
      ['catalogAutoConflict', quantity(preview.counts.conflict)], ['catalogAutoLinked', quantity(preview.counts.linked)],
    ]);
    const rows = preview.items.map((item) => [
      `${plain(item.name)}<small class="mono"> ${plain(item.code)}</small>`,
      plain(item.specification),
      item.product_name ? `${plain(item.product_name)}<small class="mono"> ${plain(item.local_sku)}</small>` :
        item.candidates > 1 ? plain(t('catalogAutoCandidateCount', { count: item.candidates })) : plain(null),
      `${badge(`catalog_auto_${item.status}`)}<br>${plain(t(`catalogMatch.${item.reason}`))}
      ${item.evidence ? `<br><small>${plain(t(`catalogEvidenceSource.${item.evidence.source}`))} · ${plain(item.evidence.reference)}</small>` : ''}`,
      item.review_version || (item.status !== 'auto' && !item.linked) ?
        button(t(item.review_version ? 'catalogLinkReview' : 'linkCatalogProduct'), 'catalog-link', 'link',
          `data-catalog="${escape(JSON.stringify(item))}"`) : '',
    ]);
    const navigation = offset || preview.next_offset != null ? `<div class="actions">
      ${button(t('previous'), 'catalog-auto-page', 'link', offset ? `data-value="${Math.max(0, offset - 40)}"` : 'disabled')}
      ${button(t('next'), 'catalog-auto-page', 'link', preview.next_offset != null ? `data-value="${preview.next_offset}"` : 'disabled')}
    </div>` : '';
    const confirm = preview.counts.auto || !preview.enabled ? form('catalog-auto-confirm',
      `<p class="help">${escape(t(preview.enabled ? 'catalogAutoApplyHint' : 'catalogAutoEnableHint',
        { count: preview.counts.auto }))}</p>`,
      t(preview.enabled ? 'catalogAutoApply' : 'catalogAutoEnable')) : '';
    show(t('catalogAutoPreview'), `<div class="stack">${counts}
      <div class="actions">${button(t('catalogAddEvidence'), 'catalog-evidence', 'subtle')}
      ${button(t('refresh'), 'catalog-auto-preview', 'link')}
      ${preview.enabled ? `<span class="badge ok">${escape(t('catalogAutoEnabled'))}</span>` : ''}</div>
      ${table(headers('catalogItems', 'specification', 'localProducts', 'catalogMatchBasis', 'actions'),
        rows, [], empty('catalogAutoNoRows'))}${navigation}${confirm}</div>`, true);
  }

  function catalogEvidenceDialog() {
    operation += 1;
    model = {};
    const headings = escape(t('catalogEvidenceHeader'));
    show(t('catalogAddEvidence'), form('catalog-evidence', `
      <p class="help">${escape(t('catalogEvidenceHint'))}</p>
      <details class="details-block"><summary>${escape(t('catalogEvidenceColumns'))}</summary>
        <pre class="table-scroll">${headings}</pre><p class="help">${escape(t('catalogEvidenceOriginHint'))}</p>
      </details>
      <label class="field"><span>${escape(t('catalogEvidenceTable'))}</span>
        <textarea name="evidence" required maxlength="262144" rows="8" spellcheck="false"></textarea>
      </label>
      <div class="actions">${button(t('catalogAutoPreview'), 'catalog-auto-preview', 'link')}</div>`,
      t('catalogSaveEvidence')), true);
  }

  function salesSkuDialog(product) {
    const stores = skuMappingStores(state);
    if (!stores.length) throw new ApiError(403, 'workspace_permission_denied');
    operation += 1;
    model = { product, unitsEdited: false };
    const choices = [['', t('chooseSalesSkuStore')], ...stores.map((item) => [item.id, storeLabel(item)])];
    show(t('salesSkuSetup'), form('sales-sku', `${keyDetails([
      ['product', plain(product.product_name)], ['internalSku', plain(product.local_sku)],
    ])}<div class="form-grid">
      ${selectField(t('store'), 'store_id', choices, stores.length === 1 ? stores[0].id : '', 'required data-sales-sku-key', true)}
      ${field(t('jingzhiSalesSku'), 'sales_sku', 'required maxlength="128" autocomplete="off" data-sales-sku-key')}
      ${field(t('unitsPerSale'), 'units_per_pack', unitsInput, '1')}
      <p class="help wide">${escape(t('salesSkuHint'))}</p>
      <div class="actions wide">${button(t('salesSkuInspect'), 'sales-sku-inspect', 'subtle')}</div>
      <div class="wide" aria-live="polite" data-sales-sku-inspection></div>
    </div>`, t('save')));
  }

  function catalogOrderSkuDialog(item) {
    const stores = skuMappingStores(state);
    if (!stores.length) throw new ApiError(403, 'workspace_permission_denied');
    operation += 1;
    model = { item };
    const choices = [['', t('chooseSalesSkuStore')], ...stores.map((shop) => [shop.id, storeLabel(shop)])];
    show(t('catalogOrderSku'), form('catalog-order-sku', `${keyDetails([
      ['catalogItems', plain(item.name)], ['catalogCode', plain(item.code)],
    ])}<div class="form-grid">
      ${selectField(t('store'), 'store_id', choices, stores.length === 1 ? stores[0].id : '', 'required', true)}
      ${field(t('jingzhiSalesSku'), 'sales_sku', 'required maxlength="128" autocomplete="off"')}
      <p class="help wide">${escape(t('catalogOrderSkuHint'))}</p>
      ${item.product_id ? '' : `<label class="choice wide"><input name="confirm_new" type="checkbox">
        <span>${escape(t('catalogOrderSkuConfirmNew'))}</span></label>`}
    </div>`, t('save')));
  }

  function matchingSkuLookup(storeId, salesSku) {
    const lookup = model?.lookup;
    return lookup && lookup.storeId === storeId && lookup.salesSku === salesSku;
  }

  async function inspectSalesSku(control) {
    const formNode = control.form;
    const current = model;
    const storeId = formNode.elements.store_id.value;
    const salesSku = formNode.elements.sales_sku.value.trim();
    if (!storeId || !salesSku) throw new ApiError(422, 'sales_sku_lookup_required');
    control.disabled = true;
    const preview = formNode.querySelector('[data-sales-sku-inspection]');
    try {
      const { rule } = await request(`/stores/${storeId}/sales-sku`, { params: { sales_sku: salesSku } });
      if (!dialog.open || model !== current || !formNode.isConnected ||
          storeId !== formNode.elements.store_id.value || salesSku !== formNode.elements.sales_sku.value.trim()) return;
      model.lookup = { storeId, salesSku, rule };
      if (!rule) {
        preview.innerHTML = `<p class="help">${escape(t('salesSkuNoRule'))}</p>`;
        return;
      }
      if (rule.editable && !current.unitsEdited) {
        formNode.elements.units_per_pack.value = String(rule.components[0].units_per_pack);
      }
      const parts = rule.components.map((item) =>
        `${plain(item.name || item.product_id)} ${item.local_sku ? `· ${plain(item.local_sku)}` : ''} × ${quantity(item.units_per_pack)}`).join('<br>');
      preview.innerHTML = `${keyDetails([
        ['salesSkuCurrent', parts], ['salesSkuEffectiveAt', displayTime(rule.effective_at, state.timezone)],
      ])}<p class="help">${escape(t(!rule.editable ? 'salesSkuReadOnly' : rule.used ? 'salesSkuUsedHint' : 'salesSkuUnusedHint'))}</p>`;
    } catch (error) {
      if (dialog.open && model === current && formNode.isConnected) throw error;
    } finally {
      control.disabled = false;
    }
  }

  async function catalogSaved(formNode, message, nextProduct = null) {
    let continuation;
    if (dialog.open && formNode.isConnected) {
      close();
      continuation = operation;
    }
    notify(message);
    await onCommit();
    if (nextProduct && continuation === operation && state.route === 'products' &&
        !dialog.open && skuMappingStores(state).length) salesSkuDialog(nextProduct);
  }

  async function accessDialog(command, id, value) {
    const type = command.startsWith('role') ? 'role-form' : command === 'user-status' ? 'user-status' : 'user-form';
    const group = type === 'role-form' ? 'roles' : 'users';
    const path = `/admin/${group}${id ? `/${id}` : ''}`;
    const title = command === 'user-status' ? (value === 'disabled' ? 'disableUser' : 'enableUser') : command;
    const turn = ++operation;
    show(t(title), empty('loading'));
    const [item, options] = await Promise.all([
      id ? request(path) : {}, command === 'user-status' ? null : request('/admin/access-options'),
    ]);
    if (turn !== operation) return;
    model = { type, item, value, path: type === 'user-status' ? `${path}/status` : path };
    const body = type === 'user-status' ? `<p>${escape(t(value === 'disabled' ? 'disableUserNote' : 'enableUserNote', { name: item.display_name }))}</p>` :
      type === 'role-form' ? roleFields(item, options) : userFields(item, options);
    show(t(title), form(type, body, type === 'user-status' ? t(title) : t('save')), type !== 'user-status');
  }

  async function merchantAccountDialog(id, type = 'merchant-account') {
    const turn = ++operation;
    const title = t(type === 'merchant-assign' ? 'merchantAssignStores' :
      type === 'merchant-source' ? 'merchantConfirmSource' : id ? 'merchantAccountEdit' : 'merchantAdd');
    show(title, empty('loading'));
    const data = await request('/admin/merchant-accounts');
    if (turn !== operation) return;
    const item = id ? data.items.find(row => row.id === id) : {};
    if (!item) throw new ApiError(404, 'source_account_unavailable');
    model = { type, item, users: data.users, path: `/admin/merchant-accounts${id ? `/${id}` : ''}` };
    const body = type === 'merchant-assign' ? storeAssignmentFields(item, data.stores, data.users) :
      type === 'merchant-source' ? shopSourceFields(data.stores) : accountFields(item, data.users);
    show(title, form(type, body, t('save')), true);
  }

  async function merchantReviewDialog(id) {
    const turn = ++operation;
    const title = t('merchantReviewOpen');
    show(title, empty('loading'));
    const path = `/workspace/merchant-order-reviews/${id}`;
    const item = await request(path);
    if (turn !== operation) return;
    model = { type: 'merchant-review', item, path: `${path}/resolve` };
    const body = merchantReviewFields(item, state.context.stores, state.timezone);
    show(item.resolution ? t('merchantReviewResult') : title, item.resolution ? body : form(model.type, body, title), true);
  }

  const warehouseTitle = (mode) => t(mode === 'count' ? 'newCount' : 'newAdjustment');
  const warehousePath = (id) => `/inventory/adjustments/${id}`;

  async function chooseWarehouseProduct(mode) {
    const turn = ++operation;
    show(warehouseTitle(mode), empty('loading'));
    const productPage = await warehouseProducts();
    if (turn !== operation) return;
    model = { type: 'warehouse-picker', mode, productPage };
    show(warehouseTitle(mode), form('warehouse-picker', warehousePicker(mode, productPage), t('readWarehouseBasis')));
  }

  function drawWarehouseDraft() {
    show(`${warehouseTitle(model.mode)} · ${model.product.name}`, form('warehouse-submit', warehouseDraft(model, state.timezone), t('submitWarehouse')), true);
  }

  async function openWarehouseDraft(data, formNode) {
    const choice = model;
    const product = choice.productPage.items.find((item) => item.id === data.product_id);
    if (!product) throw new ApiError(422, 'warehouse_choose_product');
    const basis = await request(`/inventory/products/${product.id}/stock-basis`);
    if (model !== choice || !formNode.isConnected) return;
    model = { type: 'warehouse-draft', mode: choice.mode, kind: data.kind, product, basis, draft: {}, key: crypto.randomUUID() };
    drawWarehouseDraft();
  }

  async function addWarehouseBatch() {
    const active = model;
    retainDraft(dialog.querySelector('form'));
    const code = active.draft.lookup_batch.trim();
    if (!code) throw new ApiError(422, 'warehouse_enter_batch');
    const result = await request(`/inventory/products/${active.product.id}/stock-basis`, { params: { batch_no: code } });
    if (model !== active) return;
    if (result.basis_version !== active.basis.basis_version) throw new ApiError(409, 'warehouse_basis_changed');
    active.basis.batches = [...new Map([...active.basis.batches, ...result.batches].map((item) => [item.id, item])).values()];
    if (active.mode === 'adjustment') active.draft.batch_id = result.batches.find((item) => item.batch_no === code)?.id;
    active.draft.lookup_batch = '';
    drawWarehouseDraft();
  }

  async function warehouseDetail(id, count = false) {
    const turn = ++operation;
    show(t(count ? 'stockCounts' : 'stockAdjustments'), empty('loading'), true);
    const item = await request(count ? `/stock-counts/${id}` : warehousePath(id));
    if (turn !== operation) return;
    model = { type: 'warehouse-detail', item };
    show(`${t(count ? 'stockCounts' : 'stockAdjustments')} #${item.id}`, `<div class="stack">${count ? countDetails(item, state) : adjustmentDetails(item, state)}</div>`, true);
  }

  async function openCountReview(id) {
    const turn = ++operation;
    show(t('countReviewRecords'), empty('loading'), true);
    const item = await request(`/count-reviews/${id}`);
    if (turn !== operation) return;
    model = { type: 'count-review', item };
    show(`${t('countReviewRecords')} #${item.id}`, reviewDetails(item, state), true);
  }

  async function showCountReviews(countId) {
    const turn = ++operation;
    show(t('countReviewRecords'), empty('loading'), true);
    const records = await request(`/stock-counts/${countId}/reviews`);
    if (turn !== operation) return;
    show(t('countReviewRecords'), reviewTable(records.items, state.timezone), true);
  }

  async function countEvidenceDialog(countId, item = null) {
    const turn = ++operation;
    show(t('recordCountEvidence'), empty('loading'), true);
    const options = await request(`/stock-counts/${countId}/evidence-options`);
    if (turn !== operation) return;
    model = { type: 'count-evidence', countId, options, item };
    show(t('recordCountEvidence'), options.batches.length ?
      form('count-evidence', evidenceFields(options, item, state.timezone), t('saveCountEvidence')) : empty('noCountLossForEvidence'), true);
  }

  async function policyDialog(kind) {
    const turn = ++operation;
    show(t('configureWarehousePolicy'), empty('loading'));
    const list = await request('/admin/warehouse-policies');
    if (turn !== operation) return;
    const item = list.find((entry) => entry.kind === kind);
    model = { type: 'warehouse-policy', item };
    show(t('configureWarehousePolicy'), form('warehouse-policy', `<p>${plain(stateText(item.kind))}</p>
      ${selectField(t('policyMode'), 'approval_mode', ['dual', 'direct'].map((value) => [value, stateText(warehouseMode(value))]), item.approval_mode, `aria-label="${escape(t('policyMode'))}"`)}
      ${textField(t('policyReason'), 'reason')}`, t('save')));
  }

  async function provisionDialog(productId, selectedDate) {
    const title = t(productId ? 'productProvisionEdit' : 'provisionPolicyEdit');
    const turn = ++operation;
    show(title, empty('loading'));
    const path = productId ? `/products/${productId}/impairment-rule` : '/admin/provision-policy';
    const schedule = await request(path);
    if (turn !== operation) return;
    model = { path, schedule };
    const date = selectedDate && selectedDate >= schedule.earliest_on ? selectedDate : schedule.earliest_on;
    const history = schedule.history.length ? `<details class="details-block"><summary>${escape(t('provisionHistory'))}</summary>
      ${provisionHistory(schedule)}</details>` : '';
    show(schedule.product ? `${title} · ${schedule.product.name}` : title,
      form('provision-rule', `<h3>${escape(t('provisionCurrent'))}</h3>${keyDetails(provisionDetails(schedule.current))}
      ${provisionFields(schedule, date)}${textField(t('provisionReason'), 'reason')}${history}`, t('save')), true);
  }

  function matchedPayload(values) {
    return {
      order_id: values.order_id, product_id: values.product_id, quantity: Number(values.quantity),
      received_at: actualTime(values.received_at, state.timezone), origin_batch_id: values.origin_batch_id || null,
    };
  }

  function openingRow(row = {}) {
    return `<div data-opening-row>
      ${field(t('internalSku'), 'sku', 'required maxlength="128" autocomplete="off"', row.sku)}
      ${field(t('openingQuantity'), 'quantity', 'required inputmode="numeric" maxlength="12"', row.quantity)}
      ${field(t('openingCost'), 'cost', cashInput, row.cost)}
      ${button('×', 'opening-remove', 'square', `aria-label="${escape(t('openingRemove'))}"`)}</div>`;
  }

  function openingDialog(upload = false) {
    const at = displayTime(state.context.business_started_at, state.timezone);
    const fields = upload ? `<p>${escape(t('openingGuide'))}</p>
        <div>${button(t('openingTemplate'), 'opening-template', 'link')}</div>
        ${field(t('openingFile'), 'workbook', 'type="file" accept=".xlsx" required')}` :
      `<div class="stack" data-opening-rows>${model.rows.map(openingRow).join('')}</div>
        <div>${button(t('openingAdd'), 'opening-add')}</div>`;
    show(t('opening'), form('opening-preview', `<div class="tools">
        ${button(t('openingManual'), 'opening-manual', upload ? '' : 'primary')}
        ${button(t('openingUpload'), 'opening-upload', upload ? 'primary' : '')}</div>
        <p>${escape(t('openingHelp'))}</p><p class="muted">${escape(t('openingTime'))} · ${at}</p>${fields}
        <div data-opening-errors role="alert"></div>`, t('openingPreview')), true);
  }

  function manualRows(formNode) {
    return Array.from(formNode.querySelectorAll('[data-opening-row]'), (row) =>
      Object.fromEntries(Array.from(row.querySelectorAll('input'), (input) => [input.name, input.value])));
  }

  async function previewOpening(formNode, file) {
    const current = model;
    let payload;
    if (file) {
      if (file.size > 3000000) throw new ApiError(422, 'opening_sheet_invalid');
      const workbook = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(',')[1]);
        reader.onerror = () => reject(new ApiError(422, 'opening_sheet_invalid'));
        reader.readAsDataURL(file);
      });
      payload = { workbook };
    } else {
      current.rows = manualRows(formNode);
      payload = { rows: current.rows };
    }
    if (current !== model || !formNode.isConnected) return;
    const data = await request('/inventory/opening/preview', { method: 'POST', data: payload });
    if (current !== model || !formNode.isConnected) return;
    if (data.errors.length) {
      formNode.querySelector('[data-opening-errors]').innerHTML = `<p class="negative">${escape(t('openingError'))}</p>
        ${table(headers('openingRow', 'internalSku', 'openingCheck'), data.errors.map((row) =>
          [quantity(row.row), plain(row.sku), row.issues.map((key) => escape(t('error.' + key))).join('<br>')]))}`;
      return;
    }
    model.opening = { ...payload, preview: data.preview };
    show(t('openingCheck'), form('opening-confirm', `<div class="tools">
      ${button(t('openingBack'), 'opening-back', 'link')}
      <span>${escape(t('openingTime'))} · ${displayTime(data.effective_at, state.timezone)}</span></div>
      ${table(headers('openingRow', 'product', 'internalSku', 'openingQuantity', 'openingCost'), data.items.map((row) =>
        [quantity(row.row), plain(row.name), plain(row.sku), quantity(row.quantity),
          row.unit_cost == null ? escape(t('costMissing')) : plain(row.unit_cost)]), [3,4])}`, t('openingConfirm')), true);
  }

  async function submit(formNode) {
    const submitButton = formNode.querySelector('[type=submit]');
    if (busy.has(formNode) || submitButton.disabled) return;
    const error = formNode.querySelector('.form-error');
    error.hidden = true;
    busy.add(formNode);
    const controls = formNode.dataset.taskForm === 'inbound-charge-post'
      ? dialog.querySelectorAll('button:not([disabled])') : [submitButton];
    for (const control of controls) control.disabled = true;
    const values = new FormData(formNode);
    const data = Object.fromEntries(values);
    try {
      switch (formNode.dataset.taskForm) {
        case 'opening-preview': await previewOpening(formNode, data.workbook); break;
        case 'opening-confirm':
          await request('/inventory/opening/confirm', { method: 'POST', data: model.opening });
          if (formNode.isConnected) await committed(t('openingDone'));
          break;
        case 'opening-finish':
          await request('/inventory/opening/finish', { method: 'POST' });
          if (formNode.isConnected) await committed(t('openingFinished'));
          break;
        case 'opening-price':
          await request('/inventory/opening/price', { method: 'POST', data: { product_id: model.id, unit_cost: data.unit_cost } });
          if (formNode.isConnected) await committed(t('openingPriced'));
          break;
        case 'count-evidence': {
          const count = model.countId;
          const batches = model.options.batches.flatMap((batch) => Number(data[`evidence_${batch.id}`]) > 0 ?
            [{ batch_id: batch.id, quantity: Number(data[`evidence_${batch.id}`]) }] : []);
          if (!batches.length) throw new ApiError(422, 'count_evidence_quantity_required');
          const result = await request(`/stock-counts/${count}/evidence`, { method: 'POST', data: {
            source_account_id: data.source_account_id, external_order_no: data.external_order_no,
            evidence_type: data.evidence_type, reference: data.reference, excluded_at: actualTime(data.excluded_at, state.timezone), batches,
          } });
          await committed(t({ applied: 'countEvidenceApplied', awaiting_order: 'countEvidenceWaiting', pending_review: 'countEvidencePending' }[result.state] || 'countEvidenceSaved'));
          break;
        }
        case 'count-review-keep':
          await request(`/count-reviews/${model.item.id}/keep`, { method: 'POST', data: { reason: data.reason } });
          await committed(t('countDifferenceKept'));
          break;
        case 'warehouse-picker': await openWarehouseDraft(data, formNode); break;
        case 'warehouse-submit': {
          const payload = warehousePayload(formNode, model);
          if (payload.untraced_qty && (!payload.unit_cost || !payload.cost_reference)) {
            throw new ApiError(422, 'warehouse_gain_cost_required');
          }
          const result = await request(model.mode === 'count' ? '/stock-counts' : '/inventory/adjustments', { method: 'POST', data: payload });
          await committed(t({ no_change: 'countSavedNoChange', pending: 'warehouseWaitingReview', posted: 'warehousePosted' }[result.state] || 'savedWarehouse'));
          break;
        }
        case 'warehouse-reject':
          await request(`${warehousePath(model.item.id)}/reject`, { method: 'POST', data: { reason: data.reason } });
          await committed(t('warehouseRejected'));
          break;
        case 'warehouse-policy':
          await request(`/admin/warehouse-policies/${model.item.kind}`, { method: 'PUT', data: { revision: model.item.revision, approval_mode: data.approval_mode, reason: data.reason } });
          await committed(t('accessSaved'));
          break;
        case 'product-sku':
          await request(model.path, { method: 'PUT', data: { local_sku: data.local_sku, expected_sku: model.sku } });
          await committed(t('internalSkuSaved'));
          break;
        case 'catalog-link': {
          const body = data.link_mode === 'existing' ? { product_id: data.product_id } :
            { new_product: { name: data.name, local_sku: data.local_sku } };
          const linked = await request(`/catalog/items/${model.item.id}/link`, { method: 'PUT', data: body });
          await catalogSaved(formNode, t('catalogLinkSaved'), linked);
          break;
        }
        case 'catalog-link-review': {
          const { item } = model;
          await request(`/catalog/items/${item.id}/link-review`, { method: 'PUT', data: {
            product_id: data.product_id, expected_link_id: item.link_id, review_version: item.review_version,
            reason: data.reason,
          } });
          await catalogSaved(formNode, t('catalogLinkReviewed'));
          break;
        }
        case 'catalog-evidence': {
          const saved = await request('/catalog/auto-links/evidence', { method: 'POST', data: { text: data.evidence } });
          notify(t('catalogEvidenceSaved', { specs: saved.specifications_updated, origins: saved.origins_added }));
          if (dialog.open && formNode.isConnected) await catalogAutoPreview();
          break;
        }
        case 'catalog-order-sku':
          await request(`/catalog/items/${model.item.id}/order-sku`, { method: 'PUT', data: {
            store_id: data.store_id, sales_sku: data.sales_sku.trim(), confirm_new: values.has('confirm_new'),
          } });
          await committed(t('catalogOrderSkuSaved'));
          break;
        case 'catalog-auto-confirm': {
          const result = await request('/catalog/auto-links/confirm', { method: 'POST', data: {
            preview_version: model.preview.preview_version, request_key: model.key,
          } });
          await catalogSaved(formNode, t('catalogAutoSaved', { count: result.linked_count }));
          break;
        }
        case 'sales-sku': {
          const salesSku = data.sales_sku.trim();
          const rule = matchingSkuLookup(data.store_id, salesSku) ? model.lookup.rule : null;
          const result = await request(`/products/${model.product.product_id}/sales-sku`, { method: 'PUT', data: {
            store_id: data.store_id, sales_sku: salesSku, units_per_pack: Number(data.units_per_pack),
            ...(rule && { expected_rule_id: rule.rule_id }),
          } });
          const notice = result.changed ? (result.revision > 1 ? 'salesSkuRevised' : 'salesSkuSaved') : 'salesSkuAlreadySet';
          await catalogSaved(formNode, t(notice));
          break;
        }
        case 'store-alias':
          await request(model.path, { method: 'PUT', data: { display_alias: data.display_alias, expected_alias: model.alias } });
          await committed(t('storeAliasSaved'));
          break;
        case 'provision-rule': {
          const result = await request(model.path, { method: 'PUT', data: provisionPayload(model.schedule, data) });
          await committed(t('provisionSaved', { date: result.effective_on }));
          break;
        }
        case 'user-form':
        case 'role-form':
        case 'user-status': {
          const { item, path, type, value } = model;
          const payload = accessPayload(formNode, model);
          if (payload.roles?.some((assignment) => assignment.store_scope === 'selected' && !assignment.store_ids.length)) {
            error.textContent = t('selectAssignmentStores');
            error.hidden = false;
            break;
          }
          await request(path, { method: item.id ? 'PUT' : 'POST', data: payload });
          await committed(t(type === 'user-status' ? (value === 'disabled' ? 'userDisabled' : 'userEnabled') : 'accessSaved'));
          break;
        }
        case 'merchant-account':
          await request(model.path, { method: model.item.id ? 'PUT' : 'POST', data: accountPayload(formNode, model.item) });
          await committed(t('merchantAccountSaved'));
          break;
        case 'merchant-assign': {
          const users = new FormData(formNode).getAll('merchant_user');
          await request(model.path, { method: 'PUT', data: { revision: model.item.revision,
            store_assignments: [{ store_id: data.merchant_store, user_ids: users }] } });
          await committed(t('merchantStoreAssignmentSaved'));
          break;
        }
        case 'merchant-source':
          await request(model.path, { method: 'PUT', data: { revision: model.item.revision, ...shopSourcePayload(data) } });
          await committed(t('merchantSourceSaved'));
          break;
        case 'merchant-review': {
          const reply = await request(model.path, { method: 'POST', data: { revision: model.item.revision,
            decision: data.decision, reason: data.reason, ...(data.target_order_no && { target_order_no: data.target_order_no }) } });
          await committed(t(reply.queued ? 'merchantReviewQueued' : 'merchantReviewSaved'));
          break;
        }
        case 'receipt': {
          const payload = {
            batch_no: data.batch_no, purchase_price: data.purchase_price,
            quantity: Number(data.quantity), received_at: actualTime(data.received_at, state.timezone),
            shipping_cost: data.shipping_cost || '0', other_cost: data.other_cost || '0',
          };
          if (has(state, 'inventory.batch_allocation.manage')) payload.impairment_store_ids = values.getAll('impairment_store');
          let path = '/inventory/receipts';
          if (data.receipt_source === 'catalog') {
            const item = model.catalogPage.items.find(({ id }) => id === data.catalog_item_id);
            path = '/inventory/catalog-receipts';
            payload.catalog_item_id = item.id;
            payload.expected_link_id = item.link_id;
            if (!item.product_id && data.receipt_link_mode === 'existing') payload.existing_product_id = data.product_id;
            if (!item.product_id && data.receipt_link_mode === 'new') payload.confirm_new = true;
          } else {
            payload.product_id = data.product_id;
          }
          const result = await request(path, { method: 'POST', data: payload });
          await committed(t(result.duplicate ? 'purchaseDuplicate' : 'purchaseSaved', { number: result.batch_no }));
          break;
        }
        case 'batch-allocation': {
          const storeIds = values.getAll('impairment_store');
          if (!storeIds.length) throw new ApiError(422, 'batch_allocation_stores_required');
          const { batch_id: id, revision } = model.batchAllocation;
          const result = await request(`/inventory/batches/${id}/allocation`, { method: 'PUT', data: {
            store_ids: storeIds, reason: data.reason, mode: data.mode || 'from_arrival', revision, request_key: model.key,
          } });
          await committed(t(result.changed ? 'allocationSaved' : 'allocationAlreadyCurrent', { date: result.effective_on }));
          break;
        }
        case 'purchase-cost': {
          const result = await request(model.path, { method: 'PUT', data: {
            ...data, expected_revision: model.revision, request_key: model.key,
          } });
          await committed(t(result.changed ? 'purchaseCostSaved' : 'purchaseCostSame'));
          break;
        }
        case 'inbound-charge-draft': {
          if (!model.selected.size) throw new ApiError(422, 'inbound_charge_no_batches');
          retainDraft(formNode);
          await reviewCharge(formNode, chargeDraftPayload(model));
          break;
        }
        case 'inbound-charge-reverse': {
          retainDraft(formNode);
          await reviewCharge(formNode, { action: 'reverse', expected_revision: model.charge.revision_id, reason: data.reason });
          break;
        }
        case 'inbound-charge-post': {
          const result = await request(model.path, { method: 'POST', data: model.confirmation });
          const message = { corrected: 'chargeCorrectedSaved', reversed: 'chargeReversedSaved', posted: 'chargePosted' }[result.state];
          await committed(t(result.duplicate ? 'chargeAlreadyApplied' : message, { reference: result.source_ref }), formNode);
          break;
        }
        case 'report-confirmation': {
          const result = await request(`${profitLoss}/confirmation`, { method: 'POST', params: model.scope, data: model.confirmation });
          await committed(t('reportConfirmationSaved', { version: reportVersionName(result.version) }));
          break;
        }
        case 'report-rate-pick': await editReportRate(model.scope, data.currency.toUpperCase()); break;
        case 'report-rate-save': {
          const { scope, rate, mode, key } = model;
          await request(`${ratePath(scope)}/${rate.currency}`, { method: 'PUT', data: {
            mode, expected_revision: rate.revision, request_key: key, note: data.note,
            manual_rate: mode === 'manual' ? data.manual_rate : null,
          } });
          await committed(t('fxSaveDone'));
          break;
        }
        case 'store-currency-save': {
          await request(model.path, { method: 'PUT', data: {
            ...data, expected_revision: model.data.latest_revision, request_key: model.key,
          } });
          await committed(t('storeCurrencySaved'));
          break;
        }
        case 'preview-return': {
          retainDraft(formNode);
          const payload = matchedPayload(data);
          const result = await request('/inventory/returns/preview', { method: 'POST', data: payload });
          if (!dialog.open || !formNode.isConnected) break;
          model.confirmation = { ...payload, preview_version: result.preview_version, request_key: model.key, return_reference: data.return_reference };
          show(t('previewSources'), form('confirm-return', `<div class="actions">${button(t('changeReturn'), 'return-edit')}</div>
            ${table(headers('originBatch', 'matchQuantity', 'backQuantity', 'backCost'), result.parts.map((part) => [
              plain(part.origin_batch_no), quantity(part.available_quantity), quantity(part.quantity), money(part.reversed_cost),
            ]), [1, 2, 3])}`, t('confirmReturn')));
          break;
        }
        case 'confirm-return': {
          const result = await request('/inventory/returns/confirm', { method: 'POST', data: model.confirmation });
          await committed(t(result.duplicate ? 'returnedDuplicate' : 'returnSaved', { quantity: result.quantity }));
          break;
        }
        case 'preview-cancellation': {
          retainDraft(formNode);
          const payload = {
            order_id: model.draft.order_id, component_id: data.component_id, quantity: Number(data.quantity),
            warehouse_reference: data.warehouse_reference, evidence: data.evidence, not_shipped: data.not_shipped === 'on',
          };
          const result = await request('/inventory/cancellations/preview', { method: 'POST', data: payload });
          if (!dialog.open || !formNode.isConnected) break;
          model.confirmation = { ...payload, preview_version: result.preview_version, request_key: model.key };
          show(t('previewCancellation'), form('confirm-cancellation', `<div class="actions">${button(t('changeReturn'), 'edit-cancellation')}</div>
            ${table(headers('type', 'originBatch', 'quantity', 'backCost'), result.parts.map((part) => [
              plain(t(part.batch_id ? 'cancelRestoreBatch' : 'cancelShortage')), plain(part.batch_no), quantity(part.quantity),
              part.cost_state === 'pending' ? badge(part.cost_state) : money(part.reversed_cost),
            ]), [2, 3])}<p>${escape(t('cancelConfirmationHint'))}</p>`, t('confirmCancellation')));
          break;
        }
        case 'confirm-cancellation': {
          const result = await request('/inventory/cancellations/confirm', { method: 'POST', data: model.confirmation });
          const message = [t(result.duplicate ? 'cancellationDuplicate' : 'cancellationSaved', { month: result.confirmation_month })];
          if (!result.duplicate && Number(result.impairment_catchup_cny) > 0) {
            message.push(t('cancellationCatchupSaved', { amount: money(result.impairment_catchup_cny) }));
            if (Number(result.unallocated_catchup_cny) > 0) {
              message.push(t('cancellationCatchupUnallocated', { amount: money(result.unallocated_catchup_cny) }));
            }
          }
          await committed(message.join(' '));
          break;
        }
        case 'manual-return': {
          const result = await request('/inventory/returns/manual/confirm', { method: 'POST', data: {
            product_id: data.product_id, quantity: Number(data.quantity), received_at: actualTime(data.received_at, state.timezone),
            original_unit_cost: data.original_unit_cost, prior_stock_days: Number(data.prior_stock_days), restored_provision: data.restored_provision,
            return_reference: data.return_reference, evidence: data.evidence, request_key: model.key, component_id: data.component_id || null,
            order_id: data.component_id ? data.order_id : null, origin_batch_id: data.origin_batch_id || null,
          } });
          await committed(t(result.duplicate ? 'returnedDuplicate' : result.attribution_state === 'unattributed' ? 'returnUnassigned' : 'returnSaved', { quantity: result.quantity }));
          break;
        }
        case 'refund': {
          const context = model.context;
          const result = await request(`/sales-orders/${context.order_id}/refunds`, { method: 'POST', data: {
            ...data, order_revision_no: context.order_revision_no, expected_refund_count: context.expected_refund_count, request_key: model.key,
          } });
          await committed(t(result.duplicate ? 'refundDuplicate' : 'refundSaved', { month: result.refund_month }));
          break;
        }
        case 'refund-edit': {
          const item = model.refundRevision;
          const result = await request(`/sales-orders/${item.order_id}/refunds/${item.refund_id}`, { method: 'PUT', data: {
            ...data, expected_revision: item.revision, request_key: model.key,
          } });
          await committed(t(result.duplicate ? 'refundCorrectionDuplicate' : 'refundCorrected', { month: result.refund_month }));
          break;
        }
        case 'refund-reverse': {
          const item = model.refundRevision;
          const result = await request(`/sales-orders/${item.order_id}/refunds/${item.refund_id}/reversal`, { method: 'POST', data: {
            ...data, expected_revision: item.revision, request_key: model.key,
          } });
          await committed(t(result.duplicate ? 'refundReverseDuplicate' : 'refundReverseSaved', { month: result.refund_month }));
          break;
        }
        case 'refund-withdrawal-review': {
          const review = model.pendingWithdrawal;
          const result = await request(`/sales-orders/${model.detail.order_id}/refund-withdrawals/${review.revision}/review`, {
            method: 'POST', data: { reason: data.reason, request_key: model.key,
              choices: model.withdrawal.refunds.map((item) => ({
                refund_id: item.refund_id, expected_revision: item.revision, action: data[`decision_${item.refund_id}`],
              })) },
          });
          await committed(t(result.duplicate ? 'refundWithdrawalDuplicate' : 'refundWithdrawalSaved'));
          break;
        }
        case 'amount-refund-review': {
          const review = model.amountReview;
          const result = await request(`/sales-orders/${model.detail.order_id}/amount-refund-reviews/${review.revision}/review`, {
            method: 'POST', data: { ...data, request_key: model.key,
              refunds: model.amountReviews.refunds.map((item) => ({ refund_id: item.refund_id, revision: item.revision })) },
          });
          await committed(t(result.duplicate ? 'refundWithdrawalDuplicate' : 'refundWithdrawalSaved'));
          break;
        }
        case 'payment-time-review': {
          const result = await request(`/sales-orders/${model.detail.order_id}/payment-time-changes/${model.paymentRevision}/review`, { method: 'POST', data });
          await committed(t(result.state === 'approved' ? 'paymentApproved' : 'paymentRejected'));
          break;
        }
        case 'sale-detail-review': {
          const result = await request(`/sales-orders/${model.detail.order_id}/detail-changes/${model.detailRevision}/review`, { method: 'POST', data });
          await committed(t(result.state === 'detail_amended' ? 'saleDetailApplied' : 'saleDetailKept'));
          break;
        }
        case 'attribution': {
          const result = await request(`/inventory/returns/${model.id}/attribution`, { method: 'POST', data: { component_id: data.component_id, evidence: data.evidence } });
          await committed(t('attributed', { month: result.return_month }));
          break;
        }
        case 'expense': {
          await request(model.path, { method: 'PUT', data: { action: model.clear ? 'clear' : 'override',
            ...(model.clear ? {} : { amount: data.amount }), revision: model.item.revision, oa_revision: model.item.oa_revision,
            request_key: model.key, reason: data.reason,
          } });
          await committed(t(model.clear ? 'expenseReset' : 'expenseSaved'));
          break;
        }
      }
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refreshAccess();
      error.textContent = errorText(failure);
      error.hidden = false;
    } finally {
      busy.delete(formNode);
      for (const control of controls) control.disabled = false;
    }
  }

  async function action(control) {
    const { action: command, id, value, product } = control.dataset;
    try {
      switch (command) {
        case 'close-task': close(); break;
        case 'user-create':
        case 'user-edit':
        case 'user-status':
        case 'role-create':
        case 'role-edit': await accessDialog(command, id, value); break;
        case 'merchant-account-create':
        case 'merchant-account-edit': await merchantAccountDialog(id); break;
        case 'merchant-assign':
        case 'merchant-source': await merchantAccountDialog(id, command); break;
        case 'merchant-review-open': await merchantReviewDialog(id); break;
        case 'store-currency': await storeCurrencyDialog(id); break;
        case 'store-alias-edit': storeAliasDialog(id); break;
        case 'store-currency-next': await storeCurrencyDialog(model.id, model.data.next_before_revision, [...model.trail, model.before]); break;
        case 'store-currency-previous': await storeCurrencyDialog(model.id, model.trail.at(-1), model.trail.slice(0, -1)); break;
        case 'opening-dialog':
          model = { rows: [{ sku: control.dataset.sku || '' }] };
          openingDialog();
          break;
        case 'opening-finish-dialog':
          show(t('openingFinish'), form('opening-finish', `<p>${escape(t('openingFinishHelp'))}</p>`, t('openingFinish')));
          break;
        case 'opening-upload':
          if (dialog.querySelector('[data-opening-rows]')) model.rows = manualRows(dialog);
          openingDialog(true);
          break;
        case 'opening-manual':
          if (!dialog.querySelector('[data-opening-rows]')) openingDialog();
          break;
        case 'opening-back': openingDialog(Boolean(model.opening.workbook)); break;
        case 'opening-template': await downloadFile('/inventory/opening/template'); break;
        case 'opening-add': {
          const rows = dialog.querySelector('[data-opening-rows]');
          if (rows.children.length < 1000) {
            rows.insertAdjacentHTML('beforeend', openingRow());
            rows.lastElementChild.querySelector('input').focus();
          }
          break;
        }
        case 'opening-remove': {
          const row = control.closest('[data-opening-row]');
          if (row.parentElement.children.length > 1) row.remove();
          else row.querySelectorAll('input').forEach((input) => { input.value = ''; });
          break;
        }
        case 'opening-price-dialog':
          model = { id };
          show(t('openingPriceTitle'), form('opening-price', `<strong>${plain(control.dataset.name)}</strong>
            <p>${escape(t('openingPriceHelp'))}</p>${field(t('unitCost'), 'unit_cost', cashInput + ' required')}`, t('openingSubmitPrice')));
          break;
        case 'receipt-dialog': await receiptDialog(); break;
        case 'batch-allocation-dialog': await batchAllocationDialog(id); break;
        case 'purchase-cost-dialog': await purchaseCostDialog(id); break;
        case 'inbound-charge-new': await newInboundCharge(); break;
        case 'inbound-charge-detail': await inboundChargeDetails(id); break;
        case 'inbound-charge-version': await inboundChargeDetails(id, value); break;
        case 'inbound-charge-correct': await startChargeChange(id, false); break;
        case 'inbound-charge-reverse': await startChargeChange(id, true); break;
        case 'charge-find-batch': await chargeCandidates(0, []); break;
        case 'charge-next-batches': await chargeCandidates(model.next, [...model.trail, model.before]); break;
        case 'charge-previous-batches': await chargeCandidates(model.trail.at(-1), model.trail.slice(0, -1)); break;
        case 'charge-add-batch':
          retainDraft(dialog.querySelector('form'));
          model.selected.set(id, model.candidates.find((item) => item.id === id));
          drawChargeDraft();
          break;
        case 'charge-remove-batch':
          retainDraft(dialog.querySelector('form'));
          model.selected.delete(id);
          drawChargeDraft();
          break;
        case 'charge-edit-draft':
          if (model.reverse) drawChargeReversal();
          else drawChargeDraft();
          break;
        case 'report-versions': await reportVersions(); break;
        case 'report-versions-next': await reportVersions(model.scope, model.next, [...model.trail, model.before], model.selected); break;
        case 'report-versions-previous': await reportVersions(model.scope, model.trail.at(-1), model.trail.slice(0, -1), model.selected); break;
        case 'report-back-to-versions': await reportVersions(model.scope, model.before, model.trail, model.selected); break;
        case 'report-compare-versions': await reportComparison(); break;
        case 'report-version-detail': await reportVersionDetail(id); break;
        case 'financial-attachment-export': {
          control.disabled = true;
          try {
            await downloadFile('/reports/financial-attachments/export', {
              store_id: control.dataset.store, month: control.dataset.month, report_date: control.dataset.cutoff,
            });
          } finally { control.disabled = false; }
          break;
        }
        case 'report-version-export': {
          control.disabled = true;
          try {
            await downloadFile(`${profitLoss}/versions/${id}/export`, { ...model.scope, locale: document.documentElement.lang });
          } finally { control.disabled = false; }
          break;
        }
        case 'report-confirmation-preview': await reportConfirmationPreview(); break;
        case 'report-rates': await reportRates(); break;
        case 'report-rates-back': await reportRates(model.scope); break;
        case 'report-rate-edit': await editReportRate(model.scope, id); break;
        case 'report-rate-mode': {
          const inputs = dialog.querySelector('form').elements;
          model.note = inputs.note.value;
          if (inputs.manual_rate) model.manual = inputs.manual_rate.value;
          drawReportRate(value, model.manual);
          break;
        }
        case 'warehouse-count-create': await chooseWarehouseProduct('count'); break;
        case 'warehouse-adjustment-create': await chooseWarehouseProduct('adjustment'); break;
        case 'warehouse-find-product':
        case 'warehouse-product-previous':
        case 'warehouse-product-next': await moveWarehouseProducts(control, command); break;
        case 'warehouse-add-batch': await addWarehouseBatch(); break;
        case 'warehouse-count-detail': await warehouseDetail(id, true); break;
        case 'count-review-list': await showCountReviews(id); break;
        case 'count-review-detail': await openCountReview(id); break;
        case 'count-enter-evidence': await countEvidenceDialog(id); break;
        case 'count-review-enter-evidence': await countEvidenceDialog(model.item.count_id, model.item); break;
        case 'count-review-keep':
          show(t('keepCountDifference'), form('count-review-keep', textField(t('keepCountReason'), 'reason'), t('keepCountDifference')));
          break;
        case 'warehouse-adjustment-detail': await warehouseDetail(id); break;
        case 'warehouse-approve': {
          control.disabled = true;
          try {
            await request(`${warehousePath(id)}/confirm`, { method: 'POST' });
            await committed(t('warehousePosted'));
          } finally { control.disabled = false; }
          break;
        }
        case 'warehouse-reject-dialog':
          show(t('rejectReview'), form('warehouse-reject', textField(t('rejectNote'), 'reason'), t('rejectReview')));
          break;
        case 'warehouse-policy-edit': await policyDialog(id); break;
        case 'provision-policy-edit': await provisionDialog(null, value); break;
        case 'product-provision-edit': await provisionDialog(id); break;
        case 'product-sku-edit': productSkuDialog(control); break;
        case 'catalog-link': await catalogLinkDialog(JSON.parse(control.dataset.catalog)); break;
        case 'catalog-order-sku': catalogOrderSkuDialog(JSON.parse(control.dataset.catalog)); break;
        case 'catalog-auto-preview': await catalogAutoPreview(); break;
        case 'catalog-auto-page': await catalogAutoPreview(Number(value)); break;
        case 'catalog-evidence': catalogEvidenceDialog(); break;
        case 'sales-sku-edit': salesSkuDialog(JSON.parse(product)); break;
        case 'sales-sku-inspect': await inspectSalesSku(control); break;
        case 'return-dialog': await returnDialog(); break;
        case 'return-mode':
          retainDraft(dialog.querySelector('form'));
          model.mode = value;
          drawReturn();
          break;
        case 'return-edit': drawReturn(); break;
        case 'cancel-shipment-dialog': await cancellationDialog(id); break;
        case 'edit-cancellation': drawCancellation(); break;
        case 'order-detail': await orderDetail(id); break;
        case 'payment-time-review': paymentReview(id); break;
        case 'sale-detail-review': saleDetailReview(id); break;
        case 'refund-dialog': refundDialog(); break;
        case 'refund-edit': refundCorrectionDialog(id); break;
        case 'refund-reverse': refundReversalDialog(id); break;
        case 'refund-withdrawal-review': refundWithdrawalDialog(); break;
        case 'amount-refund-review': amountReviewDialog(); break;
        case 'refund-history': await refundHistoryDialog(model.context.order_id, id); break;
        case 'refund-history-previous':
          await refundHistoryDialog(model.orderId, model.refundId, model.trail.at(-1), model.trail.slice(0, -1));
          break;
        case 'refund-history-next':
          await refundHistoryDialog(model.orderId, model.refundId, model.next, [...model.trail, model.before]);
          break;
        case 'refund-backfill': {
          control.disabled = true;
          try {
            const orderId = model.context.order_id;
            await request(`/sales-orders/${orderId}/refunds/${id}/allocations`, { method: 'POST' });
            notify(t('refundAllocated'));
            await onCommit();
            if (dialog.open) await orderDetail(orderId);
          } finally { control.disabled = false; }
          break;
        }
        case 'expense-edit': await expenseDialog(id, false); break;
        case 'expense-clear': await expenseDialog(id, true); break;
        case 'attribute-return': await attributionDialog(id, product); break;
      }
    } catch (error) {
      if (error instanceof ApiError && [401, 403].includes(error.status)) void refreshAccess();
      if (dialog.open && dialog.querySelector('.dialog-body .empty')) {
        show(t('errorTitle'), `<div class="empty"><p>${escape(errorText(error))}</p>${button(t('close'), 'close-task')}</div>`);
      } else notify(errorText(error), true);
    }
  }

  dialog.addEventListener('submit', (event) => {
    if (!event.target.matches('[data-task-form]')) return;
    event.preventDefault();
    void submit(event.target);
  });
  dialog.addEventListener('click', (event) => {
    const control = event.target.closest('[data-action]');
    if (control) void action(control);
  });
  dialog.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing && event.target.matches('input[name="batch_search"], input[data-product-search]')) {
      event.preventDefault();
      const control = event.target.name === 'batch_search' ? dialog.querySelector('[data-action="charge-find-batch"]') :
        event.target.closest('[data-product-picker]').querySelector('[data-action="warehouse-find-product"]');
      void action(control);
    }
  });
  dialog.addEventListener('input', (event) => {
    const formNode = event.target.form;
    if (formNode?.dataset.taskForm !== 'sales-sku' || !model) return;
    if (event.target.name === 'units_per_pack') model.unitsEdited = true;
    if (!event.target.matches('[data-sales-sku-key]') || !model.lookup) return;
    if (!matchingSkuLookup(formNode.elements.store_id.value, formNode.elements.sales_sku.value.trim())) {
      model.lookup = null;
      if (!model.unitsEdited) formNode.elements.units_per_pack.value = '1';
      formNode.querySelector('[data-sales-sku-inspection]').replaceChildren();
    }
  });
  dialog.addEventListener('change', (event) => {
    updateAssignment(event.target);
    if (event.target.name === 'merchant_store' && model?.type === 'merchant-assign') {
      event.target.form.querySelector('[data-merchant-store-users]').innerHTML =
        storeUsers(model.item, model.users, event.target.value);
    }
    if (event.target.name === 'decision' && model?.type === 'merchant-review') {
      const target = event.target.form.elements.target_order_no;
      target.required = event.target.value === 'same_order';
      target.disabled = !target.required;
      if (target.disabled) target.value = '';
    }
    const change = event.target.dataset.taskChange;
    if (!change || !model) return;
    retainDraft(event.target.form);
    if (change === 'report-version-selection') {
      const id = event.target.value;
      if (event.target.checked) model.selected.set(id, model.versions.find((version) => version.revision_id === id));
      else model.selected.delete(id);
      refreshReportSelection();
    } else if (change === 'receipt-source') {
      void changeReceiptSource();
    } else if (change === 'receipt-catalog-item') {
      model.draft.receipt_link_mode = '';
      receiptProductFields(event.target.name);
    } else if (change === 'receipt-link-mode') {
      receiptProductFields(event.target.name);
    } else if (change === 'warehouse-source') {
      drawWarehouseDraft();
    } else if (change === 'charge-basis') {
      drawChargeDraft();
    } else if (change === 'catalog-link-mode') {
      drawCatalogLink();
    } else if (change === 'product') {
      model.draft.component_id = '';
      model.draft.origin_batch_id = '';
      drawReturn();
    } else if (change === 'cancel-component') {
      event.target.form.elements.not_shipped.checked = false;
      model.draft.not_shipped = false;
    } else if (change === 'order') {
      void selectOrder(event.target.value)
        .catch((error) => notify(errorText(error), true));
    }
  });
  return { action, close };
}
