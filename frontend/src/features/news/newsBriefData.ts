import type { NewsItem, Stock } from '../../types';

export function briefTime(value?: string | null): string {
  if (!value) return '—';
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value) ? value : `${value}+08:00`;
  const date = new Date(normalized);
  if (!Number.isFinite(date.getTime())) return '—';
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(date);
  const part = (type: string) => parts.find((item) => item.type === type)?.value || '';
  return `${part('month')}/${part('day')} ${part('hour')}:${part('minute')}`;
}

export function briefStockCodes(news: NewsItem, stocks: Pick<Stock, 'code' | 'name'>[] = []): string[] {
  const codes = new Set<string>();
  const add = (code?: string) => {
    const normalized = code?.trim().toUpperCase();
    if (normalized && /^\d{6}\.(SH|SZ|BJ)$/.test(normalized)) codes.add(normalized);
  };
  add(news.code);
  add(news.stock?.code);
  const text = [news.title, news.original_title, news.summary, news.content].filter(Boolean).join(' ');
  for (const match of text.matchAll(/\b(\d{6})\.(SH|SZ|BJ)\b/gi)) add(`${match[1]}.${match[2]}`);
  for (const match of text.matchAll(/\b(SH|SZ|BJ)[.\s]?(\d{6})\b/gi)) add(`${match[2]}.${match[1]}`);
  for (const stock of stocks) {
    if (stock.name.length >= 3 && text.includes(stock.name)) add(stock.code);
  }
  return [...codes];
}
