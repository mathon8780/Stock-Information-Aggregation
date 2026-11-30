from datetime import date, datetime
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel


T = TypeVar("T")
JsonObject = dict[str, Any]


class Status(BaseModel):
    status: str


class Acknowledgement(Status):
    code: str | None = None


class Enabled(BaseModel):
    enabled: bool


class Error(BaseModel):
    detail: str
    code: str | None = None


class IndexPage(BaseModel):
    name: str
    docs: str
    health: str


class Health(Status):
    time: datetime
    env: str


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int | None = None
    page_size: int | None = None


class WatchPage(Page[T], Generic[T]):
    max_size: int


class Stock(BaseModel):
    id: int
    code: str
    name: str
    market: str
    security_type: Literal["stock", "index"]
    industry: str | None
    is_active: bool


class StockPage(Page[T], Generic[T]):
    stock: Stock


class Prices(BaseModel):
    open: float | None
    high: float | None
    low: float | None
    volume: float | None
    amount: float | None


class Snapshot(Prices):
    id: int
    stock_id: int
    code: str
    name: str
    market: str
    security_type: Literal["stock", "index"]
    industry: str | None = None
    snapshot_time: datetime
    trade_date: date | None = None
    source: str | None = None
    source_time: datetime | None = None
    source_clock: str | None = None
    price: float | None
    change_pct: float | None = None
    change_amount: float | None = None
    amplitude: float | None = None
    turnover_rate: float | None = None
    volume_ratio: float | None = None
    pe: float | None = None
    pb: float | None = None
    total_mv: float | None = None
    circ_mv: float | None = None
    idempotency_key: str | None = None


class Candle(Prices):
    close: float | None
    amplitude: float | None
    change_pct: float | None
    turnover_rate: float | None
    source: str
    updated_at: datetime | None
    is_final: bool


class DailyCandle(Candle):
    trade_date: date
    source_time: datetime | None
    adjustment: str


class MinuteCandle(Candle):
    bar_time: datetime
    bar_start: datetime
    period_minutes: Literal[1]
    change_amount: float | None


class MinutePage(StockPage[MinuteCandle]):
    period_minutes: Literal[1]
    days: int


class News(BaseModel):
    id: int
    stock_id: int | None
    stock: Stock | None = None
    code: str | None = None
    name: str | None = None
    scope: str
    title: str
    original_title: str | None
    summary: str | None
    content: str | None
    source: str
    url: str | None
    sentiment: str | None
    importance: int | None
    published_at: datetime | None
    fetched_at: datetime
    simplification_status: str
    simplified_at: datetime | None
    llm_provider: str | None
    llm_model: str | None
    prompt_name: str | None
    error_message: str | None


class Advice(BaseModel):
    id: int
    stock_id: int
    code: str | None = None
    name: str | None = None
    industry: str | None = None
    stock: Stock | None = None
    signal: str
    confidence: float
    reasoning: str
    strategy: str
    risk_notes: str
    indicators: JsonObject
    news_summary: JsonObject
    market_context: JsonObject
    engine: str
    created_at: datetime


class StockDetails(Stock):
    latest_snapshot: Snapshot | None
    latest_advice: Advice | None
    is_watched: bool


class PaperWatch(BaseModel):
    id: int
    stock: Stock
    display_order: int
    added_at: datetime
    latest_snapshot: Snapshot | None
    latest_advice: Advice | None


class Watch(PaperWatch):
    alert_enabled: bool
    alert_threshold_pct: float
    strategy_push_enabled: bool


class WatchResult(Status):
    item: Stock
    analysis_status: str | None = None
    analysis_error: str | None = None
    latest_advice: Advice | None = None
    sync_status: str | None = None
    sync_job_id: int | None = None


class PaperWatchResult(Status):
    item: PaperWatch
    sync_status: str
    sync_job_id: int | None


class Job(BaseModel):
    id: int
    job_type: str
    status: str
    source: str
    requested_payload: JsonObject | None
    result_summary: JsonObject | None
    error_message: str | None
    started_at: datetime
    finished_at: datetime | None


class Notification(BaseModel):
    id: int
    notification_type: str
    target_channel: str
    title: str
    content: str
    payload: JsonObject | None
    status: str
    retry_count: int
    error_message: str | None
    created_at: datetime
    sent_at: datetime | None


class CollectionControls(BaseModel):
    enabled: bool
    indices: bool
    watchlist: bool
    closing_snapshot: bool
    news: bool
    sina: bool
    tencent: bool
    eastmoney: bool


class WatchInitialization(BaseModel):
    pending: int
    running: int
    failed: int
    success: int
    partial_failed: int
    errors: list[dict[str, str]]


class CollectionRuntime(Status):
    enabled: bool
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_success_at: datetime | None
    error_message: str | None
    summary: JsonObject | None
    initialization: WatchInitialization | None = None
    capabilities: list[str] | None = None
    min_interval_seconds: int | None = None
    cooldown_seconds: int | None = None


class IndexIdentity(BaseModel):
    code: str
    symbol: str
    name: str
    market: str
    security_type: Literal["index"]
    industry: str | None


class Collection(BaseModel):
    controls: CollectionControls
    tasks: dict[str, CollectionRuntime]
    sources: dict[str, CollectionRuntime]
    running: bool
    market_running: bool
    scheduler_running: bool
    next_run_at: datetime | None
    session: Literal["trading", "waiting_session"]
    calendar_ready: bool
    interval_seconds: int
    period_minutes: Literal[1]
    watch_stock_count: int
    indices: list[IndexIdentity]


class NewsLlmStatus(BaseModel):
    provider: str
    model: str
    api_base_url: str
    api_key_configured: bool


class NewsLlmConfig(NewsLlmStatus):
    prompt_preset: str
    custom_prompt: str | None
    custom_prompt_configured: bool
    default_prompt: str
    effective_prompt: str
    updated_at: datetime | None
    simplification_triggered: bool | None = None


class NewsLlmValidation(NewsLlmStatus):
    checked_at: datetime
    ok: bool
    status: Literal["valid", "invalid", "missing"]
    message: str


class NewsSimplification(BaseModel):
    processed: int
    simplified: int
    failed: int
    skipped: int
    reason: str | None = None


class NewsCollection(BaseModel):
    inserted: int
    skipped: int
    failed: int
    failed_items: list[JsonObject] | None = None
    simplify: NewsSimplification | None = None


class Settings(BaseModel):
    app_env: str
    data_collection_enabled: bool
    database: Literal["sqlite", "postgresql"]
    collection: Collection
    auto_seed_demo_data: bool
    market_data_primary: str
    default_watchlist: list[str]
    collector_intervals: dict[str, int]
    risk_control: dict[str, int | float]
    news: JsonObject
    qqbot: JsonObject
    push_message: dict[str, bool | str]
    analysis_engine: str


class Board(BaseModel):
    code: str
    name: str
    kind: Literal["industry", "concept"]
    price: float | None
    change_pct: float | None
    amount: float | None
    up_count: int | None
    down_count: int | None
    quote_time: datetime | None


class BoardPage(Page[T], Generic[T]):
    source: str
    fetched_at: datetime | None
    stale: bool
    error: str | None
    scope: str | None = None
    kind: str | None = None
    board_code: str | None = None


class AccountEntry(BaseModel):
    id: int
    owner_name: str


class Balances(BaseModel):
    cash_balance: float
    cash_available: float
    cash_frozen: float


class Account(AccountEntry, Balances):
    phone: str | None
    masked_phone: str | None
    initial_cash: float
    status: str
    created_at: datetime | None
    last_login_at: datetime | None
    reset_at: datetime | None


class Captcha(BaseModel):
    captcha_id: str
    phone: str
    captcha_code: str
    expires_in: int


class AccountSession(BaseModel):
    token: str
    account: Account


class Admin(BaseModel):
    username: str


class AdminSession(BaseModel):
    token: str
    admin: Admin


class Portfolio(Balances):
    position_market_value: float
    total_assets: float
    position_count: int
    open_order_count: int
    trade_count: int


class AccountSummary(Portfolio):
    account: Account


class AdminAccount(Portfolio):
    account_id: int
    owner_name: str
    status: str
    initial_cash: float
    flow_in: float
    flow_out: float
    net_flow: float
    flow_count: int
    last_flow_at: datetime | None
    created_at: datetime | None
    last_login_at: datetime | None


class AdminTotals(Balances):
    account_count: int
    initial_cash: float
    position_market_value: float
    total_assets: float
    flow_in: float
    flow_out: float
    net_flow: float
    flow_count: int
    trade_count: int
    open_order_count: int


class CashFlow(BaseModel):
    id: int
    order_id: int | None
    trade_id: int | None
    flow_type: str
    amount: float
    cash_balance_after: float
    remark: str | None
    created_at: datetime | None


class AdminFlow(CashFlow):
    account_id: int
    owner_name: str
    code: str | None
    name: str | None


class AdminOverview(BaseModel):
    admin: Admin
    accounts: list[AdminAccount]
    totals: AdminTotals
    flows: Page[AdminFlow]
    flow_types: list[str]


class ClearedAccounts(Status):
    deleted: dict[str, int]


class Performance(BaseModel):
    initial_cash: float
    current_total_assets: float
    total_return_pct: float
    total_trades: int
    closed_trade_count: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    realized_pnl: float
    average_pnl: float
    average_profit: float
    average_loss: float
    profit_loss_ratio: float
    max_single_profit: float
    max_single_loss: float
    max_drawdown_pct: float
    annualized_return_pct: float


class StockPerformance(BaseModel):
    stock_id: int
    code: str
    name: str
    buy_quantity: int
    sell_quantity: int
    current_quantity: int
    buy_amount: float
    sell_amount: float
    fee_total: float
    realized_pnl: float
    floating_pnl: float
    total_pnl: float
    trade_count: int


class Quote(BaseModel):
    stock_id: int
    code: str
    name: str
    market: str
    price: float
    price_source: str
    is_realtime: bool
    price_time: datetime | None
    price_date: date
    limit_up: float | None
    limit_down: float | None
    previous_close: float | None
    limit_rate_pct: float | None
    strategy_signal: str | None
    strategy_confidence: float | None


class Position(BaseModel):
    stock_id: int
    code: str
    name: str
    market: str
    total_quantity: int
    available_quantity: int
    today_buy_quantity: int
    frozen_quantity: int
    avg_cost: float
    market_price: float
    price_source: str
    market_value: float
    floating_pnl: float
    floating_pnl_pct: float
    asset_ratio_pct: float
    strategy_signal: str | None
    strategy_confidence: float | None


class Order(BaseModel):
    id: int
    stock_id: int
    code: str
    name: str
    market: str
    side: Literal["buy", "sell"]
    order_type: Literal["market", "limit", "take_profit", "stop_loss"]
    status: str
    quantity: int
    filled_quantity: int
    limit_price: float | None
    trigger_price: float | None
    avg_fill_price: float | None
    frozen_cash: float
    frozen_quantity: int
    fee_total: float
    reject_reason: str | None
    created_at: datetime | None
    filled_at: datetime | None


class Trade(BaseModel):
    id: int
    order_id: int
    stock_id: int
    code: str
    name: str
    side: Literal["buy", "sell"]
    quantity: int
    price: float
    amount: float
    commission: float
    stamp_tax: float
    transfer_fee: float
    fee_total: float
    realized_pnl: float | None
    trade_time: datetime | None
    price_source: str


class PerformanceDay(BaseModel):
    trade_date: date
    realized_pnl: float
    buy_amount: float
    sell_amount: float
    fee_total: float
    trade_count: int
    order_count: int
    cash_flow_count: int
    trades: list[Trade]
    orders: list[Order]
    cash_flows: list[CashFlow]


class Equity(BaseModel):
    id: int
    snapshot_time: datetime
    cash_balance: float
    cash_frozen: float
    position_market_value: float
    total_assets: float
    net_value: float
    daily_return_pct: float | None
    benchmark_code: str | None
    benchmark_value: float | None


class Matching(BaseModel):
    checked: int
    triggered: int
    filled: int


def contract(model: type[BaseModel], *error_codes: int) -> dict[int, dict[str, Any]]:
    """Describe the wire format without changing the serializers' output."""
    return {200: {"model": model}, **{code: {"model": Error} for code in error_codes}}
