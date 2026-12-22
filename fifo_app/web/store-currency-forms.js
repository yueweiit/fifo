import { t } from './strings.js';
import { displayTime, empty, plain, table } from './ui.js';

export function storeCurrencyOptions(codes) {
  const names = new Intl.DisplayNames(document.documentElement.lang || undefined, { type: 'currency' });
  return codes.map((code) => {
    const name = names.of(code);
    return [code, name && name !== code ? `${code} · ${name}` : code];
  });
}

export function storeCurrencyHistory(settings, timezone) {
  return table(['storeCurrencyRevision', 'currency', 'currencyEffectiveFrom', 'operator', 'time', 'status'].map((key) => t(key)),
    settings.history.map((version) => [
      plain(version.revision), plain(version.currency), plain(version.effective_from),
      plain(version.operator_name || version.recorded_by), displayTime(version.recorded_at, timezone),
      plain(version.id === settings.current?.id ? t('storeCurrencyInEffect') : null),
    ]), [], empty('storeCurrencyNoHistory'));
}
