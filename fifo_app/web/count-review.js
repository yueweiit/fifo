import { t } from './strings.js';
import { button, displayTime, empty, escape, field, plain, quantity, selectField, table, translated } from './ui.js';
import { signedQuantity } from './stock-forms.js';

const headers = (...keys) => keys.map((key) => t(key));
export const reviewStateText = (value) => translated('countReviewState', value);
export const reviewStateBadge = (value) => `<span class="badge dot ${['pending_review', 'awaiting_order'].includes(value) ? 'warn' : 'ok'}">${escape(reviewStateText(value))}</span>`;
const reasonText = (code) => translated('countReviewReason', code);
const tentative = (item) => item.state === 'pending_review' && item.correction_qty != null;

export function reviewTable(rows, timezone) {
  return table(headers('orderNumber', 'product', 'countDocument', 'countedAt', 'countCorrectionQty', 'status', 'actions'), rows.map((item) => [
    plain(item.external_order_no), `<strong>${plain(item.product_name)}</strong><br><small>${plain(item.local_sku)}</small>`,
    `#${plain(item.count_id)}`, displayTime(item.counted_at, timezone), tentative(item) ? escape(t('tentativeCountValue', { quantity: signedQuantity(item.correction_qty) })) : signedQuantity(item.correction_qty), reviewStateBadge(item.state),
    button(t('details'), 'count-review-detail', 'link', `data-id="${escape(item.id)}"`),
  ]), [4], empty('countReviewEmpty'));
}

const block = (items) => `<dl class="key-details">${items.map(([label, value]) => `<div><dt>${escape(t(label))}</dt><dd>${value}</dd></div>`).join('')}</dl>`;

export function reviewDetails(item, state) {
  const canReview = state.context.permissions.includes('inventory.count.review') && state.context.actor.id !== item.count_actor_id;
  const active = ['pending_review', 'awaiting_order'].includes(item.state);
  const pending = canReview && active;
  const keep = pending && item.order_stock_state === 'posted' ? button(t('keepCountDifference'), 'count-review-keep') : '';
  const voucher = pending ? button(t('recordCountEvidence'), 'count-review-enter-evidence', 'primary') : '';
  const info = block([['product', plain(item.product_name)], ['orderNumber', plain(item.external_order_no)],
    ['countDocument', `#${plain(item.count_id)}`], ['status', reviewStateBadge(item.state)],
    ['countedAt', displayTime(item.counted_at, state.timezone)], ['actualSellable', quantity(item.actual_qty)],
    ['originalCountBalance', quantity(item.batch_remaining_qty)], ['replayedCountBalance', quantity(item.replayed_batch_qty)],
    ['stockShort', quantity(item.replayed_unmatched_qty)], ['priorCountDelta', signedQuantity(item.prior_delta)],
    ['targetCountDelta', signedQuantity(item.target_delta)], [tentative(item) ? 'tentativeCountCorrection' : 'countCorrectionQty', signedQuantity(item.correction_qty)],
    ...(item.correction_id ? [['countCorrectionDocument', `#${plain(item.correction_id)}`]] : []),
    ...(item.reviewer ? [['reviewer', plain(item.reviewer)]] : [])]);
  const proof = item.evidence ? `<h3>${escape(t('countEvidence'))}</h3>${block([['countEvidenceKind', plain(translated('countEvidenceKind', item.evidence.type))],
    ['countEvidenceReference', plain(item.evidence.reference)], ['excludedAt', displayTime(item.evidence.excluded_at, state.timezone)]])}
    ${table(headers('batch', 'quantity'), item.evidence.batches.map((batch) => [plain(batch.batch_no), quantity(batch.quantity)]), [1])}` : '';
  const impact = item.batch_effect.length ? `<h3>${escape(t('countBatchAffected'))}</h3>${table(headers('batch', 'quantity'),
    item.batch_effect.map((batch) => [plain(batch.batch_no), signedQuantity(batch.quantity)]), [1])}` : '';
  return `<div class="stack">${info}<p class="help">${plain(reasonText(item.reason_code))}${item.decision_reason ? ` · ${plain(item.decision_reason)}` : ''}</p>
    ${item.order_stock_state === 'pending' ? `<p class="help">${escape(t('countReviewPendingPosting'))}</p>` : ''}
    ${impact}${proof}${keep || voucher ? `<div class="form-footer">${keep}${voucher}</div>` : ''}</div>`;
}

export function evidenceFields(options, item, timezone) {
  return `<p class="help">${escape(t('countEvidenceHint'))}</p><div class="form-grid">
    ${selectField(t('jingzhiAccount'), 'source_account_id', [['', t('chooseJingzhiAccount')], ...options.accounts.map((entry) => [entry.id, entry.name])], item?.source_account_id,
    `required aria-label="${escape(t('jingzhiAccount'))}"`)}
    ${field(t('orderNumber'), 'external_order_no', 'required maxlength="160"', item?.external_order_no)}
    ${selectField(t('countEvidenceKind'), 'evidence_type', ['dispatch', 'picked_out'].map((code) => [code, translated('countEvidenceKind', code)]), item?.evidence?.type,
    `required aria-label="${escape(t('countEvidenceKind'))}"`)}
    ${field(t('excludedAt'), 'excluded_at', 'type="datetime-local" required', item?.evidence ? new Intl.DateTimeFormat('sv-SE', {
      timeZone: timezone, dateStyle: 'short', timeStyle: 'short',
    }).format(new Date(item.evidence.excluded_at)).replace(' ', 'T') : '')}
    ${field(t('countEvidenceReference'), 'reference', 'required maxlength="128"', item?.evidence?.reference, true)}</div>
    ${table(headers('batch', 'originalBatchLoss', 'verifiedQuantity'), options.batches.map((batch) => [plain(batch.batch_no), quantity(batch.quantity),
      `<input class="select stock-qty" type="number" name="evidence_${escape(batch.id)}" min="0" max="${escape(batch.quantity)}" step="1"
      aria-label="${escape(t('verifiedBatchQuantity', { batch: batch.batch_no }))}" value="${escape(item?.evidence?.batches.find((entry) => entry.batch_id === batch.id)?.quantity || '')}">`,
    ]), [1, 2], empty('noCountLossForEvidence'))}`;
}
