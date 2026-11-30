import type { Advice, IntradayKline, Kline, Signal, Snapshot } from '../../types';

export type ChartPeriod = 'oneMinute' | 'daily';
type CandlePrices = { open: number; close: number; high: number; low: number };
export type CandleRow = (Kline | IntradayKline) & CandlePrices & { timeKey: string };
export const dashboardIndexCodes = ['000001.SH', '399001.SZ', '399006.SZ', '000300.SH', '000905.SH'];

export function marketBreadth(indexRows: Snapshot[], watchRows: Snapshot[]) {
  const byCode = new Map([...watchRows, ...indexRows.filter((row) => dashboardIndexCodes.includes(row.code))]
    .map((row) => [row.code, row]));
  const dated = [...byCode.values()].map((row) => ({
    date: row.trade_date ?? marketTimeKey(row.source_time || row.snapshot_time).slice(0, 10),
    change: row.change_pct,
  }));
  const date = dated.map((row) => row.date).sort().at(-1) || '';
  const current = dated.filter((row) => date && row.date === date);
  return {
    breadthDate: date,
    upTotal: current.filter((row) => row.change != null && row.change >= 0.01).length,
    downTotal: current.filter((row) => row.change != null && row.change <= -0.01).length,
  };
}
export const signalOrder: Signal[] = ['重点关注', '谨慎买入', '持有', '减仓', '回避'];
export function signalCounts(items: Advice[]) {
  return Object.fromEntries(
    signalOrder.map((signal) => [signal, items.filter((item) => item.signal === signal).length]),
  ) as Record<Signal, number>;
}
export function marketTimeKey(value: string): string {
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value) ? value : `${value}+08:00`;
  const date = new Date(normalized);
  if (!Number.isFinite(date.getTime())) return '';
  const parts = new Intl.DateTimeFormat('sv-SE', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date);
  const part = (name: string) => parts.find((item) => item.type === name)?.value || '';
  return `${part('year')}-${part('month')}-${part('day')}T${part('hour')}:${part('minute')}`;
}
export function candleRows(items: (Kline | IntradayKline)[]): CandleRow[] {
  return items
    .filter((row): row is (Kline | IntradayKline) & CandlePrices =>
      [row.open, row.close, row.high, row.low].every((value) => value != null && Number.isFinite(value)))
    .map((row) => ({
      ...row,
      timeKey: 'trade_date' in row ? row.trade_date.slice(0, 10) : marketTimeKey(row.bar_time),
    }))
    .filter((row) => row.timeKey)
    .sort((a, b) => a.timeKey.localeCompare(b.timeKey));
}
export function rowsInRange(rows: CandleRow[], from: string, to: string): CandleRow[] {
  return rows.filter((row) => (!from || row.timeKey >= from) && (!to || row.timeKey <= to));
}
