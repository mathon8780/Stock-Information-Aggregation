import type { Advice, CollectionJob, IntradayKline, Kline, NewsItem, NewsLlmConfig, NewsLlmConfigPayload, NewsLlmKeyStatus, NotificationItem, Paged, PaperAccount, PaperAccountCaptcha, PaperAdminOverview, PaperAdminSession, PaperCashFlow, PaperEquityPoint, PaperOrder, PaperPerformanceCalendarDay, PaperPerformanceSummary, PaperPosition, PaperQuote, PaperStockPerformance, PaperSummary, PaperTrade, PaperWatchItem, Snapshot, Stock, WatchItem } from '../types';

import type { BoardKind, BoardResult, MarketBoard } from '../types';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8000/api/v1';
export const PAPER_ADMIN_TOKEN_KEY = 'market-agent.paper-admin.token';

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  });
  if (!response.ok) {
    const text = await response.text();
    let message = text || `HTTP ${response.status}`;
    try {
      const body = JSON.parse(text) as { detail?: unknown; message?: unknown };
      const detail = body.detail ?? body.message;
      if (typeof detail === 'string') message = detail;
      else if (Array.isArray(detail)) message = detail.map((item) => item?.msg).filter(Boolean).join('；') || message;
    } catch {
      // Keep the response text when it is not JSON.
    }
    throw new ApiError(message, response.status);
  }
  return (await response.json()) as T;
}

export const api = {
  boards: (kind: BoardKind = 'industry') => request<BoardResult<MarketBoard>>(`/market/boards?kind=${kind}`),
  boardConstituents: (code: string, page = 1, sortOrder = 'desc') => request<BoardResult<Snapshot>>(`/market/boards/${encodeURIComponent(code)}/constituents?page=${page}&page_size=20&sort_order=${sortOrder}`),
  settings: () => request<Record<string, any>>('/settings'),
  setDataCollection: (enabled: boolean, token: string) => request<{ enabled: boolean }>('/settings/data-collection', { method: 'PUT', headers: paperAuth(token), body: JSON.stringify({ enabled }) }),
  collectionStatus: () => request<import('../types').CollectionStatus>('/settings/collection'),
  updateCollection: (payload: Partial<Record<import('../types').CollectionTask | 'sina' | 'tencent', boolean>>, token: string) => request<import('../types').CollectionStatus>('/settings/collection', { method: 'PUT', headers: paperAuth(token), body: JSON.stringify(payload) }),
  runCollection: (task: 'all' | 'indices' | 'watchlist' | 'closing_snapshot', token: string) => request<{ status: 'scheduled' }>('/settings/collection/run?task=' + task, { method: 'POST', headers: paperAuth(token) }),
  paperIntraday: (code: string, token: string) => request<Paged<IntradayKline>>(`/paper/stocks/${encodeURIComponent(code)}/intraday`, { headers: paperAuth(token) }),
  newsLlmConfig: () => request<NewsLlmConfig>('/news-llm-config'),
  updateNewsLlmConfig: (payload: NewsLlmConfigPayload, token: string) => request<NewsLlmConfig>('/news-llm-config', { method: 'PUT', headers: paperAuth(token), body: JSON.stringify(payload) }),
  validateNewsLlmConfig: (token: string) => request<NewsLlmKeyStatus>('/news-llm-config/validate', { method: 'POST', headers: paperAuth(token) }),
  stocks: (q: string, securityType = 'stock') => {
    const params = new URLSearchParams();
    if (q.trim()) params.set('q', q.trim());
    if (securityType) params.set('security_type', securityType);
    return request<Paged<Stock>>(`/stocks?${params.toString()}`);
  },
  stock: (code: string) => request<Stock & { latest_snapshot?: Snapshot | null; latest_advice?: Advice | null; is_watched: boolean }>(`/stocks/${code}`),
  kline: (code: string, limit = 90) => request<Paged<Kline>>(`/stocks/${code}/kline?limit=${limit}`),
  intraday: (code: string, period = 1, days = 30) => request<Paged<IntradayKline>>(`/stocks/${code}/intraday?period=${period}&days=${days}`),
  stockSnapshots: (code: string, limit = 120) => request<Paged<Snapshot>>(`/stocks/${code}/snapshots?limit=${limit}`),
  stockNews: (code: string, limit = 20) => request<Paged<NewsItem>>(`/stocks/${code}/news?limit=${limit}`),
  market: (params: URLSearchParams) => request<Paged<Snapshot>>(`/market/snapshot?${params.toString()}`),
  news: (params: URLSearchParams) => request<Paged<NewsItem>>(`/news?${params.toString()}`),
  advice: (signal?: string) => request<Paged<Advice>>(`/advice${signal ? `?signal=${encodeURIComponent(signal)}` : ''}`),
  adviceHistory: (code: string, limit = 20) => request<Paged<Advice>>(`/advice/${code}/history?limit=${limit}`),
  analyze: (code: string) => request<Advice>(`/analysis/${code}`, { method: 'POST' }),
  analyzeWatchlist: () => request<Paged<Advice>>('/analysis/watchlist', { method: 'POST' }),
  watchlist: () => request<Paged<WatchItem> & { max_size: number }>('/watchlist'),
  addWatch: (code: string) => request('/watchlist', { method: 'POST', body: JSON.stringify({ code }) }),
  updateWatch: (code: string, payload: Partial<Pick<WatchItem, 'alert_enabled' | 'alert_threshold_pct' | 'strategy_push_enabled' | 'display_order'>>) =>
    request(`/watchlist/${code}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  removeWatch: (code: string) => request(`/watchlist/${code}`, { method: 'DELETE' }),
  collectNews: (token: string) => request('/collector/real/news', { method: 'POST', headers: paperAuth(token) }),
  simplifyPendingNews: (limit: number, token: string) => request(`/news/simplify-pending?limit=${limit}`, { method: 'POST', headers: paperAuth(token) }),
  jobs: (limit = 50) => request<Paged<CollectionJob>>(`/collection-jobs?limit=${limit}`),
  notifications: (notificationType?: string, token?: string) =>
    request<Paged<NotificationItem>>(`/notifications?limit=100${notificationType ? `&notification_type=${encodeURIComponent(notificationType)}` : ''}`,
      token ? { headers: paperAuth(token) } : undefined),
  paperAccounts: () => request<Paged<Pick<PaperAccount, 'id' | 'owner_name'>>>('/paper/accounts'),
  createPaperAccountCaptcha: (payload: { phone: string }) => request<PaperAccountCaptcha>('/paper/account-captchas', { method: 'POST', body: JSON.stringify(payload) }),
  createPaperAccount: (payload: { owner_name: string; password: string; phone: string; captcha_id: string; captcha_code: string }) => request<PaperAccount>('/paper/accounts', { method: 'POST', body: JSON.stringify(payload) }),
  loginPaperAccount: (payload: { owner_name: string; password: string }) => request<{ token: string; account: PaperAccount }>('/paper/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  logoutPaperAccount: (token: string) => request<{ status: string }>('/paper/sessions/current', { method: 'DELETE', headers: paperAuth(token) }),
  loginPaperAdmin: (payload: { username: string; password: string }) => request<PaperAdminSession>('/paper/admin/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  logoutPaperAdmin: (token: string) => request<{ status: string }>('/paper/admin/sessions/current', { method: 'DELETE', headers: paperAuth(token) }),
  paperAdminOverview: (token: string, filters: { account_id?: number; flow_type?: string; page?: number; page_size?: number } = {}) => {
    const params = new URLSearchParams({ page: String(filters.page ?? 1), page_size: String(filters.page_size ?? 100) });
    if (filters.account_id) params.set('account_id', String(filters.account_id));
    if (filters.flow_type) params.set('flow_type', filters.flow_type);
    return request<PaperAdminOverview>(`/paper/admin/overview?${params.toString()}`, { headers: paperAuth(token) });
  },
  updatePaperAdminAccount: (token: string, accountId: number, payload: { status: 'active' | 'suspended' }) =>
    request<PaperAccount>(`/paper/admin/accounts/${accountId}`, { method: 'PATCH', headers: paperAuth(token), body: JSON.stringify(payload) }),
  resetPaperAdminAccount: (token: string, accountId: number) =>
    request<PaperSummary>(`/paper/admin/accounts/${accountId}/reset`, { method: 'POST', headers: paperAuth(token) }),
  clearPaperAdminAccounts: (token: string) => request<{ status: string; deleted: Record<string, number> }>('/paper/admin/accounts', { method: 'DELETE', headers: paperAuth(token) }),
  paperAccount: (token: string) => request<PaperAccount>('/paper/account', { headers: paperAuth(token) }),
  paperSummary: (token: string) => request<PaperSummary>('/paper/summary', { headers: paperAuth(token) }),
  paperPerformanceSummary: (token: string) => request<PaperPerformanceSummary>('/paper/performance/summary', { headers: paperAuth(token) }),
  paperPerformanceByStock: (token: string) => request<Paged<PaperStockPerformance>>('/paper/performance/by-stock', { headers: paperAuth(token) }),
  paperPerformanceCalendar: (token: string, limit = 30) => request<Paged<PaperPerformanceCalendarDay>>(`/paper/performance/calendar?limit=${limit}`, { headers: paperAuth(token) }),
  paperEquity: (token: string) => request<Paged<PaperEquityPoint>>('/paper/equity', { headers: paperAuth(token) }),
  paperQuote: (token: string, code: string) => request<PaperQuote>(`/paper/quote?code=${encodeURIComponent(code)}`, { headers: paperAuth(token) }),
  paperWatchlist: (token: string) => request<Paged<PaperWatchItem> & { max_size: number }>('/paper/watchlist', { headers: paperAuth(token) }),
  addPaperWatch: (token: string, code: string) => request<{ status: 'created' | 'exists'; item: PaperWatchItem }>('/paper/watchlist', { method: 'POST', headers: paperAuth(token), body: JSON.stringify({ code }) }),
  removePaperWatch: (token: string, code: string) => request<{ status: string; code: string }>(`/paper/watchlist/${encodeURIComponent(code)}`, { method: 'DELETE', headers: paperAuth(token) }),
  resetPaperAccount: (token: string) => request<PaperSummary>('/paper/account/reset', { method: 'POST', headers: paperAuth(token) }),
  paperPositions: (token: string) => request<Paged<PaperPosition>>('/paper/positions', { headers: paperAuth(token) }),
  paperOrders: (token: string, filters: { code?: string; side?: string; order_type?: string; status?: string } = {}) => {
    const params = new URLSearchParams({ page_size: '50' });
    Object.entries(filters).forEach(([key, value]) => {
      if (value) params.set(key, value);
    });
    return request<Paged<PaperOrder>>(`/paper/orders?${params.toString()}`, { headers: paperAuth(token) });
  },
  createPaperOrder: (token: string, payload: { code: string; side: 'buy' | 'sell'; order_type: string; quantity: number; limit_price?: number | null; trigger_price?: number | null }) =>
    request<PaperOrder>('/paper/orders', { method: 'POST', headers: paperAuth(token), body: JSON.stringify(payload) }),
  cancelPaperOrder: (token: string, orderId: number) => request<PaperOrder>(`/paper/orders/${orderId}/cancel`, { method: 'POST', headers: paperAuth(token) }),
  runPaperMatching: (token: string) => request<{ checked: number; triggered: number; filled: number }>('/paper/match/run', { method: 'POST', headers: paperAuth(token) }),
  paperTrades: (token: string) => request<Paged<PaperTrade>>('/paper/trades', { headers: paperAuth(token) }),
  paperCashFlows: (token: string, filters: { flow_type?: string; date_from?: string; date_to?: string } = {}) => {
    const params = new URLSearchParams({ page_size: '50' });
    Object.entries(filters).forEach(([key, value]) => {
      if (value) params.set(key, value);
    });
    return request<Paged<PaperCashFlow>>(`/paper/cash-flows?${params.toString()}`, { headers: paperAuth(token) });
  },
};

function paperAuth(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}

export function eventsUrl(): string {
  return `${API_BASE_URL}/events`;
}

export function formatNumber(value?: number | null, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '-';
  return value.toLocaleString('zh-CN', { maximumFractionDigits: digits, minimumFractionDigits: digits });
}
export function formatCompact(value?: number | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '-';
  if (Math.abs(value) >= 100000000) return `${formatNumber(value / 100000000, 2)} 亿`;
  if (Math.abs(value) >= 10000) return `${formatNumber(value / 10000, 2)} 万`;
  return formatNumber(value, 0);
}
export function formatTime(value?: string | null, timeZone?: string): string {
  if (!value) return '-';
  return new Date(value).toLocaleString('zh-CN', { hour12: false, timeZone });
}
export function changeColor(value?: number | null): string {
  if (value === null || value === undefined) return '#57606a';
  if (value > 0) return '#cf222e';
  if (value < 0) return '#1a7f37';
  return '#57606a';
}
