import { t } from './strings.js';
import { badge, button, displayTime, empty, escape, money, plain, quantity, request, revealDetail } from './ui.js';

function status(item) {
  if (item.stock_state === 'posted' && item.shipped_qty) {
    return `<span class="badge ok">${escape(t('deductedUnits', { count: quantity(item.shipped_qty) }))}</span>`;
  }
  if (item.order_scope === 'refund_reference') return badge('refund_reference');
  if (['merchant_closed', 'merchant_waiting_pack'].includes(item.merchant_attention)) return badge(item.merchant_attention);
  if (item.merchant_attention === 'sku_unmapped') return badge('sku_unmapped', 'warn');
  if (item.merchant_attention === 'opening_required') return badge('opening_required', 'warn');
  return badge(item.stock_state);
}

function refundStatus(item) {
  if (item.refund_incomplete) {
    const label = item.refund_qty ? t('countedRefundPending', { count: quantity(item.refund_qty) }) : t('state.refund_unverified');
    return `<span class="badge warn">${escape(label)}</span>`;
  }
  if (item.refund_qty) return `<span class="badge ok">${escape(t('creditedUnits', { count: quantity(item.refund_qty) }))}</span>`;
  if (item.refund_basis === 'before_start') return badge('refund_before_start');
  if (item.merchant_cancelled) return badge('merchant_cancelled');
  if (item.merchant_status) return badge(item.merchant_refund_status === '0' ? 'none' : 'unknown');
  return badge(item.refund_review_state === 'reversed' ? 'refund_reversed' :
    item.refund_review_state === 'confirmed' ? 'confirmed' : item.refund_state);
}

export function orderTable(items, timezone) {
  const keys = ['orderRefs', 'store', 'paidAt', 'receipts', 'stockState', 'refundState'];
  return `<table class="data-table order-list">
    <thead><tr>${keys.map((key, i) => `<th scope="col" class="${i === 3 ? 'numeric' : ''}">${escape(t(key))}</th>`).join('')}</tr></thead>
    ${items.map((item) => `<tbody>
      <tr class="order-head" data-action="toggle-lines" data-id="${escape(item.id)}">
        <td><button class="order-toggle" type="button" aria-expanded="false" aria-controls="items-${escape(item.id)}">
          <span><strong>${plain(item.external_order_no)}</strong>
          ${item.platform_order_no ? `<small>${plain(item.platform_order_no)}</small>` : ''}</span></button></td>
        <td>${plain(item.store_display_alias || item.store_name)}</td>
        <td>${displayTime(item.paid_at, timezone)}</td>
        <td class="numeric">${item.order_amount == null ? plain(null) :
          `<span class="amount">${money(item.order_amount)} ${escape(item.currency || t('unknownCurrency'))}</span>`}</td>
        <td>${status(item)}</td><td>${refundStatus(item)}</td>
      </tr>
      <tr class="order-sub" hidden><td colspan="6"><div id="items-${escape(item.id)}" aria-live="polite"></div></td></tr>
    </tbody>`).join('')}</table>`;
}

function detailMarkup(item, timezone) {
  const columns = ['product', 'jingzhiSalesSku', 'orderedPacks', 'packSize', 'shippedUnits', 'creditedQty'];
  const reason = item.attention && !['merchant_waiting_pack', 'merchant_closed', 'refund_review_pending'].includes(item.attention)
    ? `<span class="negative">${escape(t('error.' + item.attention, {}, t('merchantReview')))}</span>` : '';
  return `<div class="line-meta"><span>${escape(t('merchantShipped'))} <b>${displayTime(item.shipping_at, timezone)}</b></span>
    ${item.refund_at ? `<span>${escape(t('successAt'))} <b>${displayTime(item.refund_at, timezone)}</b></span>` : ''}
    ${reason}${item.refund_incomplete ? `<span>${escape(t('refundIncomplete'))}</span>` : ''}</div>
    ${item.lines.length ? `<table class="data-table line-grid"><thead><tr>
      ${columns.map((key, i) => `<th scope="col" class="${i > 1 ? 'numeric' : ''}">${escape(t(key))}</th>`).join('')}
      </tr></thead><tbody>${item.lines.map((line) => `<tr>
        <td>${plain(line.name)}${line.local_sku ? `<small>${plain(line.local_sku)}</small>` : ''}</td>
        <td>${plain(line.sales_sku)}</td>
        ${[line.packs, line.units_per_pack, line.shipped, line.refunded].map((value, i) =>
          `<td class="numeric" data-label="${escape(t(columns[i+2]))}">${quantity(value)}</td>`).join('')}
      </tr>`).join('')}</tbody></table>` : empty('noSourceLines')}`;
}

export async function toggleLines(control, timezone, isCurrent, checkAccess) {
  const retry = control.dataset.action === 'retry-lines';
  const row = retry ? control.closest('tbody').querySelector('.order-head') : control;
  const toggle = row.querySelector('.order-toggle');
  const detail = row.nextElementSibling;
  const target = detail.querySelector('div');
  const expand = detail.hidden || retry;
  toggle.setAttribute('aria-expanded', String(expand));
  detail.hidden = !expand;
  target.replaceChildren();
  if (!expand) return;
  const marker = document.createElement('span');
  marker.textContent = t('loading');
  target.append(marker);
  const current = () => marker.isConnected && isCurrent();
  try {
    const lines = await request(`/workspace/orders/${row.dataset.id}/lines`);
    if (!current()) return;
    await checkAccess();
    if (!current()) return;
    target.innerHTML = detailMarkup(lines, timezone);
  } catch (error) {
    if (!current()) return;
    if ([401, 403].includes(error.status)) {
      target.replaceChildren();
      await checkAccess(true);
      return;
    }
    target.innerHTML = `${escape(t('linesFailed'))} ${button(t('retry'), 'retry-lines', 'link')}`;
  }
  revealDetail(detail);
}
