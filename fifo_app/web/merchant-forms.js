import { t } from './strings.js';
import { displayTime, escape, field, plain, selectField, stateText, storeLabel, table, textField } from './ui.js';

const reviewDecisions = {
  same_order: 'merchantReviewSame', independent: 'merchantReviewIndependent', retry: 'merchantReviewRetry',
  record_history: 'merchantReviewRecordHistory', source_verified: 'merchantReviewSourceVerified',
};

export function accountFields(item, stores) {
  const shops = new Map((item.shops || []).map((shop) => [shop.store_id, shop]));
  return `<div class="form-grid">
    ${field(t('merchantUsername'), 'username', item.id ? 'readonly' : 'required maxlength="128" autocomplete="off"', item.username)}
    ${field(t('merchantPassword'), 'password', `type="password" autocomplete="new-password" maxlength="256" ${item.id ? '' : 'required'}`)}
    ${selectField(t('status'), 'active', [['yes', stateText('active')], ['no', stateText('inactive')]], item.active === false ? 'no' : 'yes')}
    ${item.id ? `<p class="help">${escape(t('merchantPasswordOptional'))}</p>` : ''}
    </div><fieldset class="access-group"><legend>${escape(t('merchantStores'))}</legend>
    <p class="help">${escape(t('merchantStoreSourceHelp'))}</p>
    <div class="access-grid">${stores.filter((store) => store.active || shops.has(store.id)).map((store) => {
      const linked = shops.get(store.id);
      return `<div class="assignment" data-source-shop><label class="choice"><input type="checkbox" name="include_shop" value="${escape(store.id)}" ${linked ? 'checked' : ''}>
        <span>${plain(storeLabel(store))}<small>${plain(`${store.platform} · ${store.external_store_id}`)}</small></span></label>
        ${field(t('merchantSourceShopUid'), 'source_shop_uid', `maxlength="128" ${linked ? '' : 'disabled'}`, linked?.source_shop_uid)}</div>`;
    }).join('')}</div></fieldset>
    <details class="details-block"><summary>${escape(t('merchantNewShop'))}</summary><div class="form-grid">
    ${field(t('merchantPlatform'), 'shop_platform', 'maxlength="32"')}
    ${field(t('merchantShopUid'), 'shop_uid', 'maxlength="128"')}
    ${field(t('merchantShopName'), 'shop_name', 'maxlength="192"', '', true)}</div></details>`;
}

export function accountPayload(form, item) {
  const data = new FormData(form);
  const shops = [...form.querySelectorAll('[data-source-shop]')].flatMap((row) => {
    const checkbox = row.querySelector('[name="include_shop"]');
    return checkbox.checked ? [{ store_id: checkbox.value, source_shop_uid: row.querySelector('[name="source_shop_uid"]').value.trim() || null }] : [];
  });
  const password = data.get('password');
  const localShop = { platform: data.get('shop_platform').trim(), uid: data.get('shop_uid').trim(), name: data.get('shop_name').trim() };
  return { ...(item.id ? { revision: item.revision } : { username: data.get('username').trim() }),
    active: data.get('active') === 'yes', shops, ...(password ? { password } : {}),
    ...(Object.values(localShop).some(Boolean) ? { new_store: localShop } : {}) };
}

export function merchantReviewFields(item, stores, timezone) {
  const header = item.payload.orderDto || {};
  const historical = item.reason_code === 'merchant_order_history_conflict';
  const candidates = item.candidates.filter((row) => item.candidates.filter(x => x.order_no === row.order_no).length === 1);
  const heading = `<p class="help">${escape(t(`error.${item.reason_code}`, {}, t('merchantReviewUnknown')))}</p>`;
  const evidence = `<dl class="key-details"><div><dt>${escape(t('merchantAccounts'))}</dt><dd>${plain(item.merchant_username || t('merchantSource', { id: item.account_id }))}</dd></div>
    <div><dt>${escape(t('store'))}</dt><dd>${plain(storeLabel(stores.find(x => x.id === item.store_id)) || header.shopUid || null)}</dd></div>
    <div><dt>${escape(t('orderRefs'))}</dt><dd>${plain(header.orderNo || header.id)} · ${plain(header.shopOrderNo)}</dd></div>
    <div><dt>${escape(t('merchantReviewShipping'))}</dt><dd>${plain(header.logisticsTime)}</dd></div></dl>`;
  const details = historical
    ? table(['orderRefs', 'stockState', 'paidAt'].map(key => t(key)), item.candidates.map(row => [
      plain(row.order_no), plain(row.stock_state ? stateText(row.stock_state) : null), displayTime(row.paid_at, timezone),
    ]))
    : table(['jingzhiSalesSku', 'quantity', 'merchantReviewRefundStatus'].map(key => t(key)), (item.payload.goodDtoList || []).filter(Boolean).map(row => [
      plain(row.skuCode || row.merchantSKuCode), plain(row.goodCount), plain(row.labelRefund),
    ]));
  if (item.resolution) return heading + evidence + details + `<dl class="key-details">
    <div><dt>${escape(t('merchantReviewDecision'))}</dt><dd>${plain(t(reviewDecisions[item.resolution]))}</dd></div>
    <div><dt>${escape(t('merchantReviewTarget'))}</dt><dd>${plain(item.resolved_order_no)}</dd></div>
    <div><dt>${escape(t('merchantReviewDoneAt'))}</dt><dd>${displayTime(item.resolved_at, timezone)}</dd></div></dl>`;
  if (historical) return heading + evidence + details + `<div class="form-grid">
    <input type="hidden" name="decision" value="record_history">
    ${textField(t('merchantReviewReason'), 'reason', t('merchantReviewHistoryEvidence'))}</div>`;
  const choices = [['', t('merchantReviewChoose')]];
  if (candidates.length) choices.push(['same_order', t('merchantReviewSame')]);
  if (['merchant_order_source_review', 'merchant_order_identity_conflict'].includes(item.reason_code)) {
    choices.push(['independent', t('merchantReviewIndependent')]);
  }
  choices.push(['retry', t('merchantReviewRetry')]);
  return heading + evidence + details + `<div class="form-grid">
    ${selectField(t('action'), 'decision', choices, '', 'required')}
    ${selectField(t('merchantReviewTarget'), 'target_order_no', [['', t('merchantReviewChoose')], ...candidates.map(row => [row.order_no,
      `${row.order_no} · ${row.stock_state ? stateText(row.stock_state) : t('merchantReviewUnknown')} · ${row.paid_at ? displayTime(row.paid_at, timezone) : '—'}`])], '', 'disabled')}
    ${textField(t('merchantReviewReason'), 'reason', t('merchantReviewEvidence'))}</div>`;
}
