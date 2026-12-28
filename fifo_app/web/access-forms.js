import { t } from './strings.js';
import { escape, field, selectField, stateText, storeLabel, translated } from './ui.js';

const check = (name, value, checked) => `<input type="checkbox" name="${name}" value="${escape(value)}"${checked ? ' checked' : ''}>`;

function assignmentFields(user, { roles, stores }) {
  return roles.map((role) => {
    const chosen = user.roles?.find((item) => item.role_id === role.id);
    const scope = role.system_admin ? 'all' : chosen?.store_scope || 'selected';
    const enabled = Boolean(chosen);
    return `<div class="assignment" data-assignment>
      <label class="choice assignment-title">${check('enabled', role.id, enabled)}<strong>${escape(role.system_admin ? t('systemAdmin') : role.name)}</strong>${role.status === 'active' ? '' : `<small>${escape(stateText(role.status))}</small>`}</label>
      <div data-assignment-scope ${enabled ? '' : 'hidden'}>
        ${role.system_admin ? `<input type="hidden" name="scope" value="all"><span class="badge ok">${escape(t('allStorePermissions'))}</span>` : `
        ${selectField(t('range'), 'scope', [['all', stateText('all')], ['selected', stateText('selected')]], scope)}
        <div class="access-grid" data-assignment-stores ${scope === 'selected' ? '' : 'hidden'}>
          ${stores.map((shop) => `<label class="choice">${check('store', shop.id, chosen?.store_ids.includes(shop.id))}<span>${escape(storeLabel(shop))}${shop.active ? '' : ` · ${escape(stateText('inactive'))}`}</span></label>`).join('') || `<small>${escape(t('noStore'))}</small>`}
        </div>`}
      </div>
    </div>`;
  }).join('');
}

function merchantFields(user, options) {
  if (!options.merchants) return '';
  const active = user.merchant;
  const profile = active?.profile || (user.id ? 'legacy' : 'staff');
  const account = active?.account_id || options.merchants[0]?.id || 'new';
  const current = options.merchants.find((row) => row.id === account);
  const checked = active?.profile === 'admin' ? current?.store_ids : active?.store_ids;
  const stores = options.stores.filter((shop) => shop.active).map((shop) => ({
    ...shop, accounts: options.merchants.filter((m) => m.store_ids.includes(shop.id)).map((m) => m.id),
  }));
  const choicesFor = (link) => stores.map((shop) => {
    const show = shop.accounts.includes(account) !== link;
    const hint = link ? t(shop.accounts.length ? 'merchantShareShop' : 'merchantLinkShop') : '';
    return `<label class="choice" data-accounts="${escape(shop.accounts.join(','))}" ${show ? '' : 'hidden'}>
      ${check(link ? 'merchant_link_store' : 'merchant_store', shop.id, show && !link && checked?.includes(shop.id))}
      <span>${escape(storeLabel(shop))}<small>${escape(shop.platform)} · ${escape(shop.external_store_id)}</small>
      ${hint ? `<small>${escape(hint)}</small>` : ''}</span></label>`;
  }).join('');
  const legacy = profile === 'legacy';
  const choices = [['staff', t('merchantStaff')], ['admin', t('merchantAdmin')]];
  if (user.id && !active) choices.push(['legacy', t('merchantLegacy')]);
  return `<fieldset class="access-group" data-merchant>
    <legend>${escape(t('merchantAccess'))}</legend>
    <div class="form-grid">
      ${selectField(t('merchantProfile'), 'merchant_profile', choices, profile)}
      ${selectField(t('merchantAccount'), 'merchant_account', [
        ...options.merchants.map((row) => [row.id, `${row.username} · ${t(row.auth_error ? 'merchantInvalid' : 'merchantReady')}`]),
        ['new', t('merchantAdd')]], account, legacy ? 'disabled' : '')}
    </div>
    <div data-merchant-body ${legacy ? 'hidden' : ''}>
      <div class="form-grid">
        ${field(t('merchantUsername'), 'merchant_username', 'maxlength="128" autocapitalize="none" autocomplete="off" ' +
          (legacy || current ? 'disabled' : 'required'))}
        ${field(t('merchantPassword'), 'merchant_password', 'type="password" autocomplete="new-password" maxlength="256" ' +
          (legacy ? 'disabled' : current ? '' : 'required'))}
      </div>
      <p class="help">${escape(t('merchantHelp'))}</p>
      ${!options.merchants.length ? `<p class="help">${escape(t('merchantFirst'))}</p>` : ''}
      ${options.merchants.map((row) => `<p class="help" data-sync-account="${escape(row.id)}" ${account === row.id ? '' : 'hidden'}>
        ${['catalog','orders'].map((kind) => {
          const entry = row.sync[kind];
          return escape(t(kind === 'catalog' ? 'catalogItems' : 'merchantOrderSync') + ' · ' +
            (entry?.error ? t('error.' + entry.error, {}, t('merchantInvalid')) :
            entry?.completed_until ? new Date(entry.completed_until).toLocaleString(document.documentElement.lang) : t('noSuccessfulSync')));
        }).join('　')}
        ${row.pending_count ? escape(t('merchantSyncPending', { count: row.pending_count })) : ''}</p>`).join('')}
      <div data-linked-shops ${stores.some((s) => s.accounts.includes(account)) ? '' : 'hidden'}>
        <strong>${escape(t('merchantStores'))}</strong>
        <div class="access-grid">${choicesFor(false)}</div>
      </div>
      <details class="details-block" data-link-shops ${account === 'new' ? 'open' : ''}
        ${stores.some((s) => !s.accounts.includes(account)) ? '' : 'hidden'}>
        <summary>${escape(t('merchantAssociate'))}</summary>
        <p class="help">${escape(t('merchantAssociateHelp'))}</p>
        <div class="access-grid">${choicesFor(true)}</div>
      </details>
      <p class="help">${escape(t('merchantScopeHelp'))}</p>
      <details class="details-block"><summary>${escape(t('merchantNewShop'))}</summary>
        <div class="form-grid">
          ${field(t('merchantPlatform'), 'shop_platform', 'maxlength="32"')}
          ${field(t('merchantShopUid'), 'shop_uid', 'maxlength="128"')}
          ${field(t('merchantShopName'), 'shop_name', 'maxlength="192"', '', true)}
        </div>
      </details>
    </div></fieldset>`;
}

export function userFields(user, options) {
  const exists = Boolean(user.id);
  return `<div class="form-grid">${field(t('account'), 'login_name', exists ? 'readonly' : 'required maxlength="96" autocapitalize="none" autocomplete="off" spellcheck="false"', user.login_name)}
    ${field(t('name'), 'display_name', 'required maxlength="128"', user.display_name)}
    ${field(t('accountLocale'), 'locale', 'required maxlength="32" spellcheck="false"', user.locale || 'zh-CN')}
    ${field(t(exists ? 'newPassword' : 'password'), 'password', `type="password" minlength="12" maxlength="128" autocomplete="new-password" ${exists ? '' : 'required'}`)}
    <p class="help wide">${escape(t(exists ? 'passwordOptional' : 'passwordHint'))}</p></div>
    ${merchantFields(user, options)}
    <fieldset class="access-group" data-legacy-roles ${options.merchants && (!exists || user.merchant) ? 'hidden disabled' : ''}><legend>${escape(t('userRoles'))}</legend><p class="help">${escape(t('assignmentHint'))}</p>
      ${assignmentFields(user, options) || `<p class="help">${escape(t('noRoles'))}</p>`}</fieldset>`;
}

export function roleFields(role, options) {
  const active = new Set(role.permissions?.map((item) => item.code));
  return `<div class="form-grid">${field(t('code'), 'code', role.id ? 'readonly' : 'required maxlength="64" autocapitalize="none" spellcheck="false"', role.code)}
    ${field(t('name'), 'name', 'required maxlength="128"', role.name)}</div>
    ${['store', 'global'].map((scope) => `<fieldset class="access-group"><legend>${escape(t(scope === 'store' ? 'storePermissions' : 'globalPermissions'))}</legend>
      <div class="access-grid">${options.permissions.filter((item) => item.scope_type === scope).map((item) => `<label class="choice">
        ${check('permission', item.code, active.has(item.code))}<span>${escape(translated('permission', item.code))}<small class="mono">${escape(item.code)}</small></span></label>`).join('')}</div></fieldset>`).join('')}`;
}

export function updateAssignment(input) {
  if (['merchant_profile', 'merchant_account'].includes(input.name)) {
    const form = input.form;
    const legacy = form.elements.merchant_profile.value === 'legacy';
    const account = form.elements.merchant_account;
    const creating = account.value === 'new';
    const roles = form.querySelector('[data-legacy-roles]');
    roles.hidden = roles.disabled = !legacy;
    form.querySelector('[data-merchant-body]').hidden = legacy;
    account.disabled = legacy;
    form.elements.merchant_username.disabled = legacy || !creating;
    form.elements.merchant_username.required = creating && !legacy;
    form.elements.merchant_password.disabled = legacy;
    form.elements.merchant_password.required = creating && !legacy;
    if (input === account) {
      form.elements.merchant_password.value = '';
      for (const row of form.querySelectorAll('[data-accounts]')) {
        const box = row.querySelector('input');
        box.checked = false;
        row.hidden = row.dataset.accounts.split(',').includes(account.value) === (box.name === 'merchant_link_store');
      }
      const linked = form.querySelector('[data-linked-shops]');
      const extra = form.querySelector('[data-link-shops]');
      for (const group of [linked, extra]) group.hidden = !group.querySelector('[data-accounts]:not([hidden])');
      extra.open = account.value === 'new';
      for (const key of ['shop_uid', 'shop_name', 'shop_platform']) form.elements[key].value = '';
      form.querySelectorAll('[data-sync-account]').forEach((el) => { el.hidden = el.dataset.syncAccount !== account.value; });
    }
    return;
  }
  const group = input.closest('[data-assignment]');
  if (!group) return;
  group.querySelector('[data-assignment-scope]').hidden = !group.querySelector('[name=enabled]').checked;
  const stores = group.querySelector('[data-assignment-stores]');
  if (stores) stores.hidden = group.querySelector('[name=scope]').value !== 'selected';
}

export function accessPayload(form, model) {
  const { item, type, value } = model;
  const data = new FormData(form);
  if (type === 'user-status') return { revision: item.revision, status: value };
  const revision = item.id ? { revision: item.revision } : {};
  if (type === 'role-form') return { ...revision,
    ...(item.id ? {} : { code: data.get('code').trim() }), name: data.get('name').trim(), permissions: data.getAll('permission'),
  };
  const roles = [...form.querySelectorAll('[data-assignment]')].flatMap((row) => {
    const role = row.querySelector('[name=enabled]');
    if (!role.checked) return [];
    const scope = row.querySelector('[name=scope]').value;
    const stores = scope === 'selected' ? [...row.querySelectorAll('[name=store]:checked')].map((input) => input.value) : [];
    return [{ role_id: role.value, store_scope: scope, store_ids: stores }];
  });
  const password = data.get('password');
  const profile = data.get('merchant_profile');
  const account = data.get('merchant_account');
  const linkStores = data.getAll('merchant_link_store');
  const shop = { platform: data.get('shop_platform')?.trim(), uid: data.get('shop_uid')?.trim(), name: data.get('shop_name')?.trim() };
  const merchant = profile && profile !== 'legacy' ? {
    profile, store_ids: [...data.getAll('merchant_store'), ...linkStores], link_store_ids: linkStores,
    ...(Object.values(shop).some(Boolean) ? { new_store: shop } : {}),
    ...(account === 'new' ? { username: data.get('merchant_username').trim() } : { account_id: account }),
    ...(data.get('merchant_password') ? { password: data.get('merchant_password') } : {}),
  } : null;
  return { ...revision, ...(item.id ? {} : { login_name: data.get('login_name').trim().toLowerCase() }),
    display_name: data.get('display_name').trim(), locale: data.get('locale').trim(),
    ...(merchant ? { merchant, roles: [] } : { roles }), ...(password ? { password } : {}),
  };
}
