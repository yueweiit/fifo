import { toggleLines } from './order-rows.js';
import { showBatchCharges } from './inbound-charge-forms.js';
import { setLanguage, t } from './strings.js';
import { ALL_STORES, pages, reportShops, reportTabs, routeAllowed, salesDatePreset, storesAllowed } from './pages.js';
import { ApiError, button, empty, errorText, escape, field, options, plain, request, saveToken, storeLabel } from './ui.js';
import { buildWorkflows } from './workflows.js';

const root = document.getElementById('workspace');
const notice = document.getElementById('notice');
const icons = { products: '▦', inventory: '◫', sales: '≡', settings: '⚙', reports: '▥' };
const routeNames = Object.keys(icons);
const getRoute = () => routeNames.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'inventory';
const state = {
  route: getRoute(), context: null, timezone: 'Asia/Shanghai', store: '', month: '', search: '', before: 0,
  history: [], next: null, productFilter: null, productStatus: 'all', productTab: 'local', inventoryTab: 'overview',
  salesTab: 'all', settingsTab: 'stores', reportTab: 'store', adjustmentState: 'all', countReviewState: 'all',
  impairmentScope: '', impairmentProduct: null, impairmentView: 'sku', marginView: 'current', financialReportDate: '',
  catalogLinkFilter: 'all', salesDateRanges: {}, merchantReviewStatus: 'pending',
  batchListReturn: null,
};
let renderNumber = 0;
let toastTimer;
let authCycle = 0;
let contextRead;
let contextVersion = 0;

function notify(message, error = false) {
  clearTimeout(toastTimer);
  notice.textContent = message;
  notice.classList.toggle('error', error);
  notice.hidden = false;
  toastTimer = setTimeout(() => { notice.hidden = true; }, 5500);
}

function defaultStore(context) {
  const previous = sessionStorage.getItem('fifo.store');
  return context.stores.find((shop) => shop.id === previous)?.id || ALL_STORES;
}

function resetPaging() {
  state.before = 0;
  state.history = [];
  state.next = null;
}

function resetFilters() {
  resetPaging();
  state.search = '';
  state.productFilter = null;
  state.impairmentProduct = null;
  state.batchListReturn = null;
}

function shell() {
  const actor = state.context?.actor.display_name;
  root.innerHTML = `<aside class="rail"><a class="brand" href="#inventory"><span class="brand-mark" aria-hidden="true"></span>
      <span><strong>${escape(t('brand'))}</strong><small>${escape(t('workspace'))}</small></span></a>
    <p class="rail-label">${escape(t('navigation'))}</p><nav class="navigation" aria-label="${escape(t('navigation'))}">
      ${routeNames.filter((name) => routeAllowed(state, name)).map((name) => `<a href="#${name}" data-route="${name}" ${state.route === name ? 'aria-current="page"' : ''}>
        <span class="nav-icon" aria-hidden="true">${icons[name]}</span><span>${escape(t(name))}</span></a>`).join('')}</nav>
    <div class="rail-footer"><span class="health" data-state="${state.context ? 'connected' : 'disconnected'}">${escape(t(state.context ? 'connected' : 'disconnected'))}</span>
      <a href="/docs" target="_blank" rel="noopener">${escape(t('apiDocs'))}</a></div></aside>
    <div class="body"><header class="topbar"><div class="crumb"><span>${escape(t('workspace'))} /</span><strong id="area-name">${escape(t(state.context ? state.route : 'login'))}</strong></div>
      <div class="top-actions"><div id="store-scope"></div>
      ${actor ? `<div class="user-pill" aria-label="${escape(t('operator'))}"><span class="avatar" aria-hidden="true">${escape(actor.slice(0, 1))}</span><span>${plain(actor)}</span></div>${button(t('logout'), 'logout', 'link')}` : ''}</div>
    </header><main id="content" tabindex="-1">${empty('loading')}</main></div>`;
}

function renderStoreScope() {
  const scope = document.getElementById('store-scope');
  let markup = '';
  if (state.route === 'products' || state.route === 'inventory') {
    markup = `<span class="scope-label"><span aria-hidden="true"></span>${escape(t(state.route === 'products' ? 'sharedCatalog' : 'sharedStore'))}</span>`;
  } else if (state.route === 'sales' || state.route === 'reports') {
    if (state.route === 'reports') {
      const available = reportTabs(state);
      if (available.length && !available.some(([id]) => id === state.reportTab)) state.reportTab = available[0][0];
    }
    const stores = state.route === 'sales' ? storesAllowed(state, 'sales.orders.read') : reportShops(state, state.reportTab);
    if (stores.length) {
      if (!stores.some((shop) => shop.id === state.store)) state.store = ALL_STORES;
      if (state.route === 'sales') {
        const choices = [[ALL_STORES, t('allStores')], ...stores.map((shop) => [shop.id, storeLabel(shop)])];
        markup = `<select class="select" data-control="store" aria-label="${escape(t('store'))}">${options(choices, state.store)}</select>`;
      }
    }
  }
  if (scope.dataset.markup !== markup) {
    const hadFocus = scope.contains(document.activeElement);
    scope.innerHTML = markup;
    scope.dataset.markup = markup;
    if (hadFocus) scope.querySelector('select')?.focus();
  }
  scope.hidden = !markup;
}

function connectPage(error = null) {
  const content = document.getElementById('content');
  content.inert = false;
  content.removeAttribute('aria-busy');
  document.title = `${t('login')} · ${t('brand')} ${t('workspace')}`;
  content.innerHTML = `<section class="panel login"><div class="section-pad stack"><header><h1>${escape(t('connectTitle'))}</h1></header>
    <form data-form="login" class="stack">${field(t('account'), 'login_name', 'required maxlength="96" autocomplete="username" autocapitalize="none"')}
    ${field(t('password'), 'password', 'type="password" required maxlength="128" autocomplete="current-password"')}
    ${error && error.code !== 'authentication_required' ? `<p class="form-error" role="alert">${escape(errorText(error))}</p>` : ''}
    <button type="submit" class="button primary">${escape(t('login'))}</button></form>
    <details class="details-block"><summary>${escape(t('serviceLogin'))}</summary>
    <form data-form="connect" class="stack">${field(t('token'), 'token', 'type="password" required autocomplete="off" spellcheck="false"')}
    <button type="submit" class="button">${escape(t('connect'))}</button></form></details></div></section>`;
}

function signedOut(error) {
  authCycle += 1;
  renderNumber += 1;
  contextRead = null;
  state.context = null;
  state.store = '';
  state.month = '';
  state.financialReportDate = '';
  state.salesDateRanges = {};
  resetFilters();
  saveToken('');
  workflows.close();
  shell();
  connectPage(error);
}

async function refreshAccess(force = false) {
  const cycle = authCycle;
  if (!contextRead) {
    contextVersion += 1;
    const pending = request('/workspace').finally(() => {
      if (contextRead === pending) contextRead = null;
    });
    contextRead = pending;
  }
  const version = contextVersion;
  try {
    const next = await contextRead;
    if (cycle !== authCycle || version !== contextVersion) return;
    const changed = JSON.stringify(state.context) !== JSON.stringify(next);
    if (changed) {
      const firstView = !state.context;
      workflows.close();
      renderNumber += 1;
      resetFilters();
      state.context = next;
      state.timezone = next.timezone;
      if (state.store !== ALL_STORES && !next.stores.some((store) => store.id === state.store)) {
        state.store = defaultStore(next);
        if (state.store) sessionStorage.setItem('fifo.store', state.store);
        else sessionStorage.removeItem('fifo.store');
      }
      if (firstView) state.month = next.current_month;
      setLanguage(next.actor.locale);
      if (firstView && !location.hash && !routeAllowed(state, state.route)) {
        state.route = routeNames.find((name) => routeAllowed(state, name)) || state.route;
        history.replaceState(null, '', `#${state.route}`);
      }
      shell();
    }
    if (changed || force) await render();
  } catch (error) {
    if (cycle !== authCycle || version !== contextVersion) return;
    if (!state.context || (error instanceof ApiError && error.status === 401)) signedOut(error);
    else if (force) notify(errorText(error), true);
  }
}

async function render() {
  if (!state.context) return;
  const version = ++renderNumber;
  renderStoreScope();
  for (const candidate of root.querySelectorAll('[data-route]')) {
    if (candidate.dataset.route === state.route) candidate.setAttribute('aria-current', 'page');
    else candidate.removeAttribute('aria-current');
  }
  document.getElementById('area-name').textContent = t(state.route);
  document.title = `${t(state.route)} · ${t('brand')} ${t('workspace')}`;
  const content = document.getElementById('content');
  content.setAttribute('aria-busy', 'true');
  content.inert = true;
  content.querySelectorAll('.order-sub').forEach((row) => row.remove());
  // Each navigation keeps a consistent filter snapshot until the requests finish.
  const view = { ...state };
  try {
    const markup = await pages[view.route](view);
    if (version !== renderNumber) return;
    state.next = view.next;
    state.inventoryTab = view.inventoryTab;
    state.settingsTab = view.settingsTab;
    state.reportTab = view.reportTab;
    state.impairmentScope = view.impairmentScope;
    content.innerHTML = markup;
  } catch (error) {
    if (version !== renderNumber) return;
    if (error instanceof ApiError && error.status === 401) {
      signedOut(error);
      return;
    }
    if (error instanceof ApiError && error.status === 403) void refreshAccess();
    content.innerHTML = `<section class="panel"><div class="empty"><strong>${escape(t('errorTitle'))}</strong>
      <p>${escape(errorText(error))}</p>${button(t('retry'), 'refresh')}</div></section>`;
  } finally {
    if (version === renderNumber) {
      content.inert = false;
      content.removeAttribute('aria-busy');
    }
  }
}

const workflows = buildWorkflows(state, () => {
  contextRead = null;
  return refreshAccess(true);
}, notify, refreshAccess);

async function login(form, data) {
  const submit = form.querySelector('button[type=submit]');
  submit.disabled = true;
  saveToken('');
  try {
    await request('/auth/login', { method: 'POST', data: Object.fromEntries(data) });
    await refreshAccess(true);
  } catch (error) {
    const previousError = form.querySelector('.form-error');
    if (previousError) previousError.remove();
    const message = document.createElement('p');
    message.className = 'form-error';
    message.setAttribute('role', 'alert');
    message.textContent = errorText(error);
    submit.before(message);
    form.elements.password.value = '';
    form.elements.password.focus();
  } finally {
    submit.disabled = false;
  }
}

async function logout(control) {
  control.disabled = true;
  try {
    await request('/auth/logout', { method: 'POST' });
    signedOut();
  } catch (error) {
    notify(errorText(error), true);
  } finally {
    control.disabled = false;
  }
}

function selectTab(value) {
  const key = { products: 'productTab', inventory: 'inventoryTab', sales: 'salesTab', settings: 'settingsTab', reports: 'reportTab' }[state.route];
  const previous = state[key];
  if (previous === value) return;
  state[key] = value;
  if (key === 'salesTab') {
    resetPaging();
  } else {
    const { search, productFilter, before, history, batchListReturn } = state;
    resetFilters();
    if (key === 'inventoryTab' && previous === 'lots' && value === 'charges') {
      state.batchListReturn = { search, productFilter, before, history };
    } else if (key === 'inventoryTab' && previous === 'charges' && value === 'lots' && batchListReturn) {
      Object.assign(state, batchListReturn);
    }
  }
  void render();
}

function setSalesDates(dateKey, range) {
  state.salesDateRanges[dateKey] = range;
  resetPaging();
  void render();
}

root.addEventListener('click', (event) => {
  const control = event.target.closest('[data-action]');
  if (!control) return;
  switch (control.dataset.action) {
    case 'batch-charge-toggle':
    case 'batch-charge-page': {
      const version = renderNumber;
      void showBatchCharges(control, () => version === renderNumber, refreshAccess);
      break;
    }
    case 'toggle-lines':
    case 'retry-lines': {
      const version = renderNumber;
      void toggleLines(control, state.timezone, () => version === renderNumber, refreshAccess);
      break;
    }
    case 'logout': void logout(control); break;
    case 'refresh': void refreshAccess(true); break;
    case 'tab': selectTab(control.dataset.value); break;
    case 'sales-date-preset': setSalesDates(control.form.dataset.dateKey, salesDatePreset(state.timezone, control.dataset.value)); break;
    case 'report-select-store':
      if (state.reportTab === 'impairment') {
        state.impairmentScope = `store:${control.dataset.id}`;
      } else {
        state.store = control.dataset.id;
        sessionStorage.setItem('fifo.store', state.store);
      }
      resetPaging();
      void render();
      break;
    case 'inventory-pending':
      resetFilters();
      state.inventoryTab = control.dataset.value;
      if (state.inventoryTab === 'adjustments') state.adjustmentState = 'pending';
      else state.countReviewState = 'pending_review';
      void render();
      break;
    case 'next':
      if (state.next) {
        state.history.push(state.before);
        state.before = state.next;
        state.next = null;
        void render();
      }
      break;
    case 'previous':
      if (state.history.length) {
        state.before = state.history.pop();
        void render();
      }
      break;
    case 'product-batches':
      resetFilters();
      state.inventoryTab = 'lots';
      state.productFilter = { id: control.dataset.id, name: control.dataset.name };
      if (state.route === 'inventory') void render();
      else location.hash = 'inventory';
      break;
    case 'clear-product':
      state.productFilter = null;
      resetPaging();
      void render();
      break;
    case 'impairment-batches':
      state.impairmentProduct = { id: control.dataset.id, name: control.dataset.name };
      resetPaging();
      void render();
      break;
    case 'impairment-products':
      state.impairmentProduct = null;
      resetPaging();
      void render();
      break;
    default: void workflows.action(control);
  }
});

root.addEventListener('change', (event) => {
  const name = event.target.dataset.control;
  if (!name || (!event.target.value && name !== 'financialReportDate')) return;
  if (name === 'store') {
    state.store = event.target.value;
    sessionStorage.setItem('fifo.store', state.store);
  } else if (name === 'month') {
    state.month = event.target.value;
    state.financialReportDate = '';
  } else if (name === 'financialReportDate') state.financialReportDate = event.target.value;
  else if (name === 'marginView') state.marginView = event.target.value;
  else if (name === 'impairmentView') {
    state.impairmentView = event.target.value;
    state.impairmentProduct = null;
  }
  else if (name === 'productStatus') state.productStatus = event.target.value;
  else if (name === 'catalogLinkFilter') state.catalogLinkFilter = event.target.value;
  else if (name === 'merchantReviewStatus') state.merchantReviewStatus = event.target.value;
  else if (name === 'adjustmentState') state.adjustmentState = event.target.value;
  else if (name === 'countReviewState') state.countReviewState = event.target.value;
  else if (name === 'impairmentScope') state.impairmentScope = event.target.value;
  resetPaging();
  void render();
});

root.addEventListener('keydown', (event) => {
  if (!event.target.matches('[role="tab"]') || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const choices = [...event.target.closest('[role="tablist"]').querySelectorAll('[role="tab"]')];
  const position = choices.indexOf(event.target);
  const index = event.key === 'Home' ? 0 : event.key === 'End' ? choices.length - 1 :
    (position + (event.key === 'ArrowLeft' ? -1 : 1) + choices.length) % choices.length;
  event.preventDefault();
  choices[index].focus();
});

root.addEventListener('submit', (event) => {
  const name = event.target.dataset.form;
  if (!name) return;
  event.preventDefault();
  const data = new FormData(event.target);
  if (name === 'connect') {
    saveToken(data.get('token').trim());
    void refreshAccess(true);
  } else if (name === 'login') {
    void login(event.target, data);
  } else if (name === 'sales-dates') {
    const from = data.get('date_from');
    const to = data.get('date_to');
    if (from && to && from > to) {
      notify(t('error.order_date_range_invalid'), true);
      event.target.elements.date_to.focus();
      return;
    }
    setSalesDates(event.target.dataset.dateKey, { date_from: from, date_to: to });
  } else {
    state.search = data.get('search').trim();
    resetPaging();
    void refreshAccess(true);
  }
});

window.addEventListener('hashchange', () => {
  const next = getRoute();
  if (state.route !== next) {
    const product = state.route === 'products' && next === 'inventory' ? state.productFilter : null;
    state.route = next;
    resetFilters();
    state.productFilter = product;
    window.scrollTo(0, 0);
    void refreshAccess(true);
  }
});

const checkAccess = () => { if (state.context && !document.hidden) void refreshAccess(); };
window.addEventListener('focus', checkAccess);
document.addEventListener('visibilitychange', checkAccess);
window.setInterval(checkAccess, 3000);
shell();
void refreshAccess(true);
