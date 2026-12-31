import { t } from './strings.js';

const tokens = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (match) => tokens[match]);
export const plain = (value) => escape(value == null || value === '' ? t('none') : value);
export const storeLabel = (store) => store?.display_alias || store?.name;
export const translated = (prefix, code) => t(`${prefix}.${code}`, {}, code ?? t('none'));
export const stateText = (code) => translated('state', code);
export const money = (value) => value == null ? escape(t('none')) : escape(new Intl.NumberFormat('zh-CN', {
  minimumFractionDigits: 2, maximumFractionDigits: 2,
}).format(value));
export const quantity = (value) => value == null ? escape(t('none')) : escape(new Intl.NumberFormat('zh-CN').format(BigInt(value)));

export function displayTime(value, timezone) {
  return value == null ? escape(t('none')) : escape(new Intl.DateTimeFormat('sv-SE', {
    timeZone: timezone, dateStyle: 'short', timeStyle: 'short',
  }).format(new Date(value)));
}

export function localNow(timezone) {
  return new Intl.DateTimeFormat('sv-SE', { timeZone: timezone, dateStyle: 'short', timeStyle: 'short' })
    .format(new Date()).replace(' ', 'T');
}

export function actualTime(wallClock, timezone) {
  const intended = Date.parse(`${wallClock}Z`);
  const format = new Intl.DateTimeFormat('sv-SE', { timeZone: timezone, dateStyle: 'short', timeStyle: 'medium' });
  const offsetAt = (instant) => Date.parse(`${format.format(new Date(instant)).replace(' ', 'T')}Z`) - instant;
  const approximate = intended - offsetAt(intended);
  return new Date(intended - offsetAt(approximate)).toISOString();
}

export function badge(code, type = '') {
  const tone = type || (['posted', 'active', 'confirmed', 'calculated', 'current', 'actual'].includes(code) ? 'ok' :
    ['pending', 'refunded', 'review', 'stale', 'estimated', 'provisional'].includes(code) ? 'warn' : '');
  return `<span class="badge dot ${tone}">${escape(stateText(code))}</span>`;
}

export function button(label, action, type = '', attributes = '') {
  return `<button type="button" class="button ${type}" data-action="${action}" ${attributes}>${escape(label)}</button>`;
}

export function empty(label = 'empty', note = '') {
  return `<div class="empty"><strong>${escape(t(label))}</strong>${note ? `<p>${escape(t(note))}</p>` : ''}</div>`;
}

// Reveal a newly expanded row inside the list without losing its parent under the sticky header.
export function revealDetail(row) {
  const list = row.closest('.table-scroll');
  const parent = row.previousElementSibling;
  if (!list || !parent) return;
  const { top, bottom } = list.getBoundingClientRect();
  const header = row.closest('table').tHead?.offsetHeight ?? 0;
  const anchor = parent.getBoundingClientRect();
  if (anchor.bottom <= top + header || anchor.top >= bottom) return;
  const overflow = row.getBoundingClientRect().bottom - bottom;
  const available = anchor.top - top - header;
  if (overflow > 0 && available > 0) list.scrollTop += Math.min(overflow, available);
}

export function table(headers, rows, numeric = [], emptyContent = empty()) {
  if (!rows.length) return emptyContent;
  const cells = (tag, row) => row.map((cell, index) => `<${tag}${numeric.includes(index) ? ' class="numeric"' : ''}${tag === 'th' ? ' scope="col"' : ''}>${cell}</${tag}>`).join('');
  return `<div class="table-scroll"><table class="data-table"><thead><tr>${cells('th', headers.map(escape))}</tr></thead>
    <tbody>${rows.map((row) => `<tr>${cells('td', row)}</tr>`).join('')}</tbody></table></div>`;
}

export function options(items, current) {
  return items.map(([value, label]) => `<option value="${escape(value)}" ${String(value) === String(current) ? 'selected' : ''}>${escape(label)}</option>`).join('');
}

export function field(label, name, attrs = '', value = '', wide = false) {
  return `<label class="field ${wide ? 'wide' : ''}"><span>${escape(label)}</span><input name="${name}" ${attrs} value="${escape(value)}"></label>`;
}

export function selectField(label, name, values, current, attrs = '', wide = false) {
  return `<label class="field ${wide ? 'wide' : ''}"><span>${escape(label)}</span><select name="${name}" ${attrs}>${options(values, current)}</select></label>`;
}

export function textField(label, name, hint = '', value = '') {
  return `<label class="field wide"><span>${escape(label)}</span><textarea name="${name}" required maxlength="500">${escape(value)}</textarea>${hint ? `<small>${escape(hint)}</small>` : ''}</label>`;
}

export class ApiError extends Error {
  constructor(status, code, detail) {
    super(code);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

export function errorText(error) {
  if (!(error instanceof ApiError)) return t('error.request_failed');
  const fields = error.detail?.fields?.map(({ loc }) => loc.at(-1)).join(', ');
  const text = t(`error.${error.code}`, {}, (error.status === 403 ? t('unavailable') : t('errorTitle') + ` (${error.code})`));
  if (fields) return `${text} (${fields})`;
  return error.detail?.line ? t('catalogEvidenceErrorLine', { line: error.detail.line, message: text }) : text;
}

export async function request(path, { method = 'GET', params = {}, data, download = false } = {}) {
  const url = new URL('/api/v1' + path, location.origin);
  for (const [key, value] of Object.entries(params)) {
    if (value !== '' && value != null) url.searchParams.set(key, value);
  }
  const headers = { Accept: download ? 'application/octet-stream' : 'application/json' };
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(url, { method, credentials: 'same-origin', headers, body: data === undefined ? undefined : JSON.stringify(data) });
  if (download && response.ok) return response;
  const payload = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(response.status, payload?.code || `HTTP ${response.status}`, payload);
  return payload;
}

export async function downloadFile(path, params) {
  const response = await request(path, { params, download: true });
  const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1];
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename || '';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30_000);
}
