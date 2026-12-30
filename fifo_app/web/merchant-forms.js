import { t } from './strings.js';
import { ApiError, displayTime, escape, field, plain, selectField, stateText, storeLabel, table, textField } from './ui.js';

const reviewDecisions = {
  same_order: 'merchantReviewSame', independent: 'merchantReviewIndependent', retry: 'merchantReviewRetry',
  record_history: 'merchantReviewRecordHistory', source_verified: 'merchantReviewSourceVerified',
};

function userChoices(users, chosen) {
  const selected = new Set(chosen);
  return users.map((user) => `<label class="choice">
    <input type="checkbox" name="merchant_user" value="${escape(user.id)}" ${selected.has(user.id) ? 'checked' : ''}>
    <span>${plain(user.display_name)}<small>${plain(user.login_name)}${user.status === 'active' ? '' : ` · ${escape(stateText(user.status))}`}</small></span>
  </label>`).join('') || `<p class="help">${escape(t('merchantNoUsers'))}</p>`;
}

export function accountFields(item, users) {
  const current = item.user_ids || [];
  return `<div class="form-grid">
    ${field(t('merchantUsername'), 'username', item.id ? 'readonly' : 'required maxlength="128" autocomplete="off"', item.username)}
    ${field(t('merchantPassword'), 'password', `type="password" autocomplete="new-password" maxlength="256" ${item.id ? '' : 'required'}`)}
    ${selectField(t('status'), 'active', [['yes', stateText('active')], ['no', stateText('inactive')]], item.active === false ? 'no' : 'yes')}
    ${selectField(t('merchantDiscoverShops'), 'discover_shops', [['yes', stateText('active')], ['no', stateText('inactive')]], item.discover_shops === false ? 'no' : 'yes')}
    ${item.id ? `<p class="help">${escape(t('merchantPasswordOptional'))}</p>` : ''}
    </div><fieldset class="access-group"><legend>${escape(t('merchantMembers'))}</legend>
    <p class="help">${escape(t(item.id ? 'merchantMembersEditHelp' : 'merchantMembersCreateHelp'))}</p>
    <div class="access-grid">${userChoices(users.filter(user => user.status === 'active' || current.includes(user.id)), current)}</div>
    </fieldset>`;
}

export function accountPayload(form, item) {
  const data = new FormData(form);
  const password = data.get('password');
  return { ...(item.id ? { revision: item.revision } : { username: data.get('username').trim() }),
    active: data.get('active') === 'yes', discover_shops: data.get('discover_shops') === 'yes',
    user_ids: data.getAll('merchant_user'), ...(password ? { password } : {}) };
}

export function storeUsers(item, users, storeId) {
  if (!storeId) return '';
  const assigned = item.store_assignments.find(row => row.store_id === storeId)?.user_ids || [];
  const eligible = users.filter(user => item.user_ids.includes(user.id)
    && (user.status === 'active' || assigned.includes(user.id)));
  return userChoices(eligible, assigned);
}

export function storeAssignmentFields(item, stores, users) {
  const shops = stores.filter(store => item.store_ids.includes(store.id)
    || item.store_assignments.some(row => row.store_id === store.id));
  const selected = shops[0]?.id || '';
  return `<div class="form-grid">
    ${selectField(t('store'), 'merchant_store', [['', t('merchantReviewChoose')], ...shops.map(store =>
    [store.id, `${storeLabel(store)} · ${stateText(store.platform)} · ${store.external_store_id}`])], selected, 'required', true)}
    </div><fieldset class="access-group"><legend>${escape(t('merchantStoreUsers'))}</legend>
    <p class="help">${escape(t('merchantStoreUsersHelp'))}</p>
    <div class="access-grid" data-merchant-store-users>${storeUsers(item, users, selected)}</div></fieldset>`;
}

export function shopSourceFields(stores) {
  return `<p class="help">${escape(t('merchantConfirmSourceHelp'))}</p><div class="form-grid">
    ${selectField(t('store'), 'existing_shop', [['', t('merchantReviewChoose')], ...stores.filter(store => store.active)
      .map(store => [store.id, `${storeLabel(store)} · ${stateText(store.platform)} · ${store.external_store_id}`])], '')}
    ${field(t('merchantSourceShopUid'), 'source_shop_uid', 'maxlength="128"')}
    </div><details class="details-block"><summary>${escape(t('merchantNewShop'))}</summary><div class="form-grid">
    ${field(t('merchantPlatform'), 'shop_platform', 'maxlength="32"')}
    ${field(t('merchantShopUid'), 'shop_uid', 'maxlength="128"')}
    ${field(t('merchantShopName'), 'shop_name', 'maxlength="192"', '', true)}</div></details>`;
}

export function shopSourcePayload(data) {
  const shop = { platform: data.shop_platform.trim(), uid: data.shop_uid.trim(), name: data.shop_name.trim() };
  const newShop = Object.values(shop).some(Boolean);
  if (newShop && (data.existing_shop || !Object.values(shop).every(Boolean)) || !newShop && !data.existing_shop) {
    throw new ApiError(422, 'invalid_store_selection');
  }
  return newShop ? { new_store: shop }
    : { shop_link: { store_id: data.existing_shop, source_shop_uid: data.source_shop_uid.trim() || null } };
}

export function merchantReviewFields(item, stores, timezone) {
  const header = item.payload.orderDto || {};
  const historical = item.reason_code === 'merchant_order_history_conflict';
  const shop = ['shop_unmapped', 'merchant_identity_missing', 'merchant_identity_conflict',
    'merchant_shop_reassignment_conflict', 'merchant_shop_overlap_unverified'].includes(item.reason_code);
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
  if (!shop && candidates.length) choices.push(['same_order', t('merchantReviewSame')]);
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
