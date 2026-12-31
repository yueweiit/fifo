import { toggleLines } from './order-rows.js';
import { showBatchCharges } from './inbound-charge-forms.js';
import { setLanguage, t } from './strings.js';
import { ALL_STORES, pageReadError, pages, reportShops, reportTabs, routeAllowed, salesDatePreset, storesAllowed } from './pages.js';
import { ApiError, empty, errorText, escape, plain, request } from './ui.js';
import { brandMark, icon } from './icons.js';
import { buildWorkflows } from './workflows.js';

const root = document.getElementById('workspace');
const notice = document.getElementById('notice');
const routeNames = ['products', 'inventory', 'sales', 'reports', 'settings'];
const getRoute = () => routeNames.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'inventory';
const initialState = () => ({
  route: getRoute(), context: null, timezone: 'Asia/Shanghai', store: '', month: '', search: '', before: 0,
  history: [], next: null, productFilter: null, productStatus: 'all', productTab: 'local', inventoryTab: 'overview',
  salesTab: 'all', settingsTab: 'stores', reportTab: 'store', adjustmentState: 'all', countReviewState: 'all',
  impairmentScope: '', impairmentProduct: null, impairmentView: 'sku', marginView: 'current', financialReportDate: '',
  catalogLinkFilter: 'all', salesDateRanges: {}, merchantReviewStatus: 'pending',
  batchListReturn: null,
});
const state = initialState();
let renderNumber = 0;
let toastTimer;
let authCycle = 0;
let contextRead;
let contextVersion = 0;
// Keep the requested view pending until an access refresh succeeds.
let renderAfterAccess = false;

function notify(message, error = false) {
  clearTimeout(toastTimer);
  notice.textContent = message;
  notice.classList.toggle('error', error);
  notice.hidden = false;
  toastTimer = setTimeout(() => { notice.hidden = true; }, 5500);
}

const storeKey = (context) => `fifo.store.${context.actor.id}`;

function defaultStore(context) {
  const previous = sessionStorage.getItem(storeKey(context));
  return context.stores.find((shop) => shop.id === previous)?.id || ALL_STORES;
}

function selectStore(value) {
  state.store = value;
  sessionStorage.setItem(storeKey(state.context), value);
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
  const actor = state.context.actor.display_name || t('operator');
  const routes = routeNames.filter((name) => routeAllowed(state, name));
  const home = routes.includes('inventory') ? 'inventory' : routes[0] || state.route;
  root.className = 'workspace';
  root.innerHTML = `<aside class="rail">
    <a class="brand" href="#${home}" aria-label="${escape(t('brand') + ' ' + t('workspace'))}">${brandMark}<strong>${escape(t('brand'))}</strong></a>
    <nav class="navigation" aria-label="${escape(t('navigation'))}">
      ${routes.map((name) => `<a href="#${name}" data-route="${name}">${icon(name)}${escape(t(name))}</a>`).join('')}
    </nav>
    <details class="popover account-menu">
      <summary aria-label="${escape(t('operator') + ' ' + actor)}"><span class="avatar" aria-hidden="true">${escape(actor.slice(0, 1))}</span>
        <span class="actor">${plain(actor)}</span>${icon('down')}</summary>
      <div class="menu-items">
        <a href="/docs" target="_blank" rel="noopener">${icon('info')}${escape(t('apiDocs'))}</a>
        <button type="button" class="button" data-action="logout">${icon('logout')}${escape(t('logout'))}</button>
      </div>
    </details>
  </aside><main id="content" tabindex="-1">${empty('loading')}</main>`;
}

function normalizeStoreScope() {
  if (state.route !== 'sales' && state.route !== 'reports') return;
  if (state.route === 'reports') {
    const available = reportTabs(state);
    if (available.length && !available.some(([id]) => id === state.reportTab)) state.reportTab = available[0][0];
  }
  const stores = state.route === 'sales' ? storesAllowed(state, 'sales.orders.read') : reportShops(state, state.reportTab);
  if (stores.length && !stores.some((shop) => shop.id === state.store)) state.store = ALL_STORES;
}

function signedOut(error) {
  authCycle += 1;
  renderNumber += 1;
  contextRead = null;
  renderAfterAccess = false;
  if (state.context) sessionStorage.removeItem(storeKey(state.context));
  Object.assign(state, initialState());
  notice.hidden = true;
  workflows.close();
  document.title = `${t('login')} · ${t('brand')} ${t('workspace')}`;
  root.className = 'login-page';
  root.innerHTML = `<div class="login-art">
      <div class="brand">${brandMark}<strong>${escape(t('brand'))}</strong><span>${escape(t('workspace'))}</span></div>
      <img alt="" src="${new URL('./stockroom.svg', import.meta.url).href}">
    </div>
    <main class="login-panel">
      <form data-form="login" aria-labelledby="login-heading">
        <h1 id="login-heading">${escape(t('loginTitle'))}</h1>
        <label class="field">${escape(t('loginAccount'))}<span class="login-input">${icon('user')}
          <input name="login_name" required maxlength="96" autocomplete="username" autocapitalize="none"
            spellcheck="false" placeholder="${escape(t('loginAccountHint'))}"></span></label>
        <label class="field">${escape(t('password'))}<span class="login-input">${icon('lock')}
          <input name="password" type="password" required maxlength="128" autocomplete="current-password"
            placeholder="${escape(t('loginPasswordHint'))}"></span></label>
        <p class="form-error" role="alert" hidden></p>
        <button type="submit" class="button primary">${escape(t('login'))}</button>
      </form>
    </main>`;
  if (error && error.code !== 'authentication_required') {
    const message = root.querySelector('.form-error');
    message.textContent = errorText(error);
    message.hidden = false;
  }
}

function updatePageTitle() {
  for (const candidate of root.querySelectorAll('[data-route]')) {
    if (candidate.dataset.route === state.route) candidate.setAttribute('aria-current', 'page');
    else candidate.removeAttribute('aria-current');
  }
  document.title = `${t(state.route)} · ${t('brand')} ${t('workspace')}`;
}

function setLoading(content, loading) {
  content.inert = loading;
  if (loading) content.setAttribute('aria-busy', 'true');
  else content.removeAttribute('aria-busy');
}

async function refreshAccess(force = false, { afterLogin = false } = {}) {
  if (force) {
    renderAfterAccess = true;
    const content = document.getElementById('content');
    if (content) {
      renderNumber += 1;
      updatePageTitle();
      setLoading(content, true);
    }
  }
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
      const firstView = state.context?.actor.id !== next.actor.id;
      if (firstView) {
        Object.assign(state, initialState());
        notice.hidden = true;
      }
      workflows.close();
      renderNumber += 1;
      resetFilters();
      state.context = next;
      state.timezone = next.timezone;
      if (state.store !== ALL_STORES && !next.stores.some((store) => store.id === state.store)) {
        selectStore(defaultStore(next));
      }
      if (firstView) state.month = next.current_month;
      setLanguage(next.actor.locale);
      if (!routeAllowed(state, state.route)) {
        state.route = routeAllowed(state, 'inventory') ? 'inventory' :
          routeNames.find((name) => routeAllowed(state, name)) || state.route;
        history.replaceState(null, '', `#${state.route}`);
      }
      shell();
    }
    if (changed || renderAfterAccess) {
      renderAfterAccess = false;
      await render();
    }
  } catch (error) {
    if (cycle !== authCycle || version !== contextVersion) return;
    if (!state.context && afterLogin) {
      renderAfterAccess = false;
      throw error;
    }
    if (!state.context || (error instanceof ApiError && error.status === 401)) signedOut(error);
    else if (force) {
      const content = document.getElementById('content');
      content.innerHTML = pageReadError(state, error);
      setLoading(content, false);
    }
  }
}

async function render() {
  if (!state.context) return;
  const version = ++renderNumber;
  normalizeStoreScope();
  updatePageTitle();
  const content = document.getElementById('content');
  setLoading(content, true);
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
    content.innerHTML = pageReadError(view, error, { keepSalesFilters: true });
  } finally {
    if (version === renderNumber) setLoading(content, false);
  }
}

const workflows = buildWorkflows(state, () => {
  contextRead = null;
  return refreshAccess(true);
}, notify, refreshAccess);

async function login(form, data) {
  const submit = form.querySelector('button[type=submit]');
  if (submit.disabled) return;
  const message = form.querySelector('.form-error');
  message.hidden = true;
  submit.disabled = true;
  submit.textContent = t('signingIn');
  let credentialsAccepted = false;
  try {
    await request('/auth/login', { method: 'POST', data: Object.fromEntries(data) });
    credentialsAccepted = true;
    contextRead = null;
    await refreshAccess(true, { afterLogin: true });
  } catch (error) {
    if (!form.isConnected) return;
    message.textContent = credentialsAccepted && error instanceof ApiError && error.status === 401
      ? t('error.login_session_unavailable') : errorText(error);
    message.hidden = false;
    form.elements.password.value = '';
    form.elements.password.focus();
  } finally {
    submit.disabled = false;
    submit.textContent = t('login');
  }
}

async function logout(control) {
  control.disabled = true;
  try {
    await request('/auth/logout', { method: 'POST' });
    signedOut();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return signedOut();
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

function fitRecentMenu(menu) {
  const bounds = menu.closest('.page-header').getBoundingClientRect();
  const anchor = menu.getBoundingClientRect();
  const panel = menu.querySelector('.menu-items');
  panel.style.maxWidth = `${bounds.width}px`;
  const width = panel.offsetWidth;
  const left = Math.min(Math.max(anchor.right - width, bounds.left), bounds.right - width);
  panel.style.right = `${anchor.right - left - width}px`;
}

root.addEventListener('toggle', (event) => {
  if (event.target.matches('.recent[open]')) fitRecentMenu(event.target);
}, true);

window.addEventListener('resize', () => {
  const menu = root.querySelector('.recent[open]');
  if (menu) fitRecentMenu(menu);
});

document.addEventListener('click', (event) => {
  for (const menu of root.querySelectorAll('.popover[open]')) {
    if (!menu.contains(event.target) || event.target.closest('button, a')) menu.open = false;
  }
});

document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  const menu = root.querySelector('.popover[open]');
  if (menu) {
    menu.open = false;
    menu.querySelector('summary').focus();
  }
});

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
        selectStore(control.dataset.id);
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
    selectStore(event.target.value);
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
  if (name === 'login') {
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
  if (!state.context) return;
  const next = getRoute();
  if (state.route !== next) {
    const product = state.route === 'products' && next === 'inventory' ? state.productFilter : null;
    state.route = next;
    resetFilters();
    state.productFilter = product;
    document.getElementById('content').innerHTML = empty('loading');
    window.scrollTo(0, 0);
    void refreshAccess(true);
  }
});

const checkAccess = () => { if (state.context && !document.hidden) void refreshAccess(); };
window.addEventListener('focus', checkAccess);
document.addEventListener('visibilitychange', checkAccess);
window.setInterval(checkAccess, 3000);
// Retire the previous browser-only service credential before checking the account session.
sessionStorage.removeItem('fifo.access');
sessionStorage.removeItem('fifo.store');
root.innerHTML = empty('loading');
void refreshAccess(true).finally(() => root.removeAttribute('aria-busy'));
