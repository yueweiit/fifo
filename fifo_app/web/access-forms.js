import { t } from './strings.js';
import { escape, field, selectField, stateText, storeLabel, translated } from './ui.js';

const check = (name, value, checked) => `<input type="checkbox" name="${name}" value="${escape(value)}"${checked ? ' checked' : ''}>`;

function assignmentFields(user, { roles, stores }) {
  return roles.map((role) => {
    const chosen = user.roles?.find((item) => item.role_id === role.id);
    const global = role.system_admin;
    const scoped = role.code === '_merchant_stores';
    const defaultScope = ['_merchant_stock', '_merchant_admin'].includes(role.code) ? 'all' : 'selected';
    const scope = global ? 'all' : scoped ? 'selected' : chosen?.store_scope || defaultScope;
    const name = role.system_admin ? t('systemAdmin') : t(role.code, {}, role.name);
    return `<div class="assignment" data-assignment>
      <label class="choice assignment-title">${check('enabled', role.id, !!chosen)}<strong>${escape(name)}</strong>${role.status === 'active' ? '' : `<small>${escape(stateText(role.status))}</small>`}</label>
      <div data-assignment-scope ${chosen ? '' : 'hidden'}>
        ${global || scoped ? `<input type="hidden" name="scope" value="${scope}"><span class="badge">${escape(stateText(scope))}</span>` :
          selectField(t('range'), 'scope', [['all', stateText('all')], ['selected', stateText('selected')]], scope)}
        <div class="access-grid" data-assignment-stores ${scope === 'selected' ? '' : 'hidden'}>
          ${scope === 'selected' || !global ? stores.map((shop) => `<label class="choice">${check('store', shop.id, chosen?.store_ids.includes(shop.id))}<span>${escape(storeLabel(shop))}${shop.active ? '' : ` · ${escape(stateText('inactive'))}`}</span></label>`).join('') || `<small>${escape(t('noStore'))}</small>` : ''}
        </div>
      </div>
    </div>`;
  }).join('');
}

export function userFields(user, options) {
  const exists = Boolean(user.id);
  const bindings = user.merchant_memberships || [];
  const sourcedAccess = bindings.map((binding) => {
    const account = options.merchants?.find(item => item.id === binding.account_id);
    const stores = binding.store_ids.map(id => storeLabel(options.stores.find(store => store.id === id)) || id);
    return `<li><strong>${escape(account?.username || t('merchantSource', { id: binding.account_id }))}</strong>
      · ${escape(stores.length ? stores.join('、') : t('merchantNoAssignedStores'))}</li>`;
  }).join('');
  return `<div class="form-grid">${field(t('account'), 'login_name', exists ? 'readonly' : 'required maxlength="96" autocapitalize="none" autocomplete="off" spellcheck="false"', user.login_name)}
    ${field(t('name'), 'display_name', 'required maxlength="128"', user.display_name)}
    ${field(t('accountLocale'), 'locale', 'required maxlength="32" spellcheck="false"', user.locale || 'zh-CN')}
    ${field(t(exists ? 'newPassword' : 'password'), 'password', `type="password" minlength="12" maxlength="128" autocomplete="new-password" ${exists ? '' : 'required'}`)}
    <p class="help wide">${escape(t(exists ? 'passwordOptional' : 'passwordHint'))}</p></div>
    <fieldset class="access-group"><legend>${escape(t('userRoles'))}</legend><p class="help">${escape(t('assignmentHint'))}</p>
      ${assignmentFields(user, options) || `<p class="help">${escape(t('noRoles'))}</p>`}</fieldset>
    ${sourcedAccess ? `<fieldset class="access-group"><legend>${escape(t('merchantAccess'))}</legend>
      <p class="help">${escape(t('merchantUserAccessHelp'))}</p><ul class="assignment-summary">${sourcedAccess}</ul></fieldset>` : ''}`;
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
  const group = input.closest('[data-assignment]');
  if (!group) return;
  group.querySelector('[data-assignment-scope]').hidden = !group.querySelector('[name=enabled]').checked;
  group.querySelector('[data-assignment-stores]').hidden = group.querySelector('[name=scope]').value !== 'selected';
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
  return { ...revision, ...(item.id ? {} : { login_name: data.get('login_name').trim().toLowerCase() }),
    display_name: data.get('display_name').trim(), locale: data.get('locale').trim(), roles,
    ...(password ? { password } : {}),
  };
}
