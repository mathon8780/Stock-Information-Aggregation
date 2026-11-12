# 智能证券市场监视、提醒与策略建议系统

这是一个本地运行的 A 股市场监控、新闻整理、策略分析与模拟交易系统。项目包含 FastAPI 后端、React/Vite Web 前端、本地 PostgreSQL 数据库、AKShare/公开 Web 行情数据源、NewsNow 新闻源，以及可配置的 OpenAI 兼容 LLM 新闻简化能力。

系统定位为课程项目、学习研究和辅助分析工具。后端不会伪造行情数据；真实数据源不可用时，会在 `collection_jobs` 中记录失败状态，并通过 Settings 页面或通知列表展示，方便排查。

## 核心能力

- 行情监控：五大指数默认采集并显示 1 分钟 K，同时更新当天日 K；收藏股先补最近一个交易日的分钟 K，再增量采集。
- 自选股管理：搜索已入库证券，或直接输入完整股票代码收藏；记录精确加入时间，移出后停止采集。新代码名称未确认时明确标记。
- 策略分析：基于 MA、MACD、RSI、BOLL、KDJ、量能、区间位置、新闻情绪和指数环境生成规则策略。
- 新闻资讯：从 NewsNow 获取新闻元数据；配置 LLM 后抓取原文并生成本地简化内容、情绪和重要性信息。
- 通知与推送：记录行情异动、策略变化、新闻摘要、重大事件、模拟交易成交和风控提醒；可输出 Markdown 推送文件。
- 模拟交易：支持用户注册/登录、账户自选股、买卖委托、撮合、T+1 持仓、费用计算、绩效统计和管理员总览。
- 实时刷新：Web 前端通过 SSE 订阅后端事件。

## 技术栈

| 层级 | 技术 |
| --- | --- |
| 后端 | Python 3.11+、FastAPI、SQLAlchemy、Pydantic、psycopg、pytest |
| 前端 | React 18、Vite 5、TypeScript、Ant Design、ECharts |
| 数据库 | PostgreSQL，本地测试使用 SQLite |
| 数据源 | 新浪（指数、分钟、日历）、腾讯（指数备用）、NewsNow；东财停用 |
| LLM | OpenAI 兼容 Chat Completions API，默认配置 DeepSeek |

## 目录结构

```text
Project/
├─ backend/                    # FastAPI 后端
│  ├─ app/
│  │  ├─ api/router.py          # /api/v1 路由
│  │  ├─ analysis/              # 技术指标计算
│  │  ├─ models/entities.py     # SQLAlchemy 数据模型
│  │  ├─ schemas/requests.py    # 请求体模型
│  │  └─ services/              # 采集、新闻、策略、通知、模拟交易服务
│  ├─ tests/                    # pytest 测试
│  └─ pyproject.toml
├─ frontend/                    # React/Vite Web 前端
│  ├─ src/pages/                # Dashboard、Market、News、Advice、Transaction 等页面
│  ├─ src/features/             # 页面内表格、图表和业务组件
│  ├─ src/api/client.ts         # 前端 API client
│  └─ tests/                    # Node test 前端业务逻辑测试
├─ data/migrations/             # PostgreSQL 建表 SQL 参考
├─ docs/superpowers/            # 近期需求设计与计划文档
├─ tools/                       # 运维脚本，例如全市场日 K 导入
├─ .env.example                 # 本地环境变量模板
└─ README.md
```

## 环境要求

- Windows + PowerShell 示例命令已在文档中给出；Linux/macOS 可按等价命令执行。
- Python 3.11 或更高版本。
- Node.js 22 或兼容版本。
- PostgreSQL 16 或兼容版本。默认数据库名为 `market_agent`。

## 本地启动

### 1. 准备 PostgreSQL

如果本机还没有数据库，可用管理员账号进入 `psql` 后执行：

```sql
CREATE USER market WITH PASSWORD 'change_me';
CREATE DATABASE market_agent OWNER market;
GRANT ALL PRIVILEGES ON DATABASE market_agent TO market;
```

快速检查连接：

```powershell
$env:PGPASSWORD='change_me'
& 'C:\Program Files\PostgreSQL\16\bin\psql.exe' -U market -h localhost -p 5432 -d market_agent -c 'select current_database();'
```

### 2. 启动后端

```powershell
Copy-Item .env.example .env

python -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip
.\.venv\Scripts\python -m pip install -e ".\backend[test]"

.\.venv\Scripts\python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
```

后端启动执行 `init_db()` 创建缺失表并补齐行情、订阅初始化、新闻和账户字段；只预置五大指数基础信息，不创建默认收藏。随后按保存的开关启动采集任务，收藏初始化与收盘快照规则见采集配置。

### 3. 启动 Web 前端

```powershell
Set-Location .\frontend
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

访问地址：

- Web 前端：`http://127.0.0.1:5173`
- 后端 API：`http://127.0.0.1:8000/api/v1`
- Swagger 文档：`http://127.0.0.1:8000/docs`
- 健康检查：`http://127.0.0.1:8000/api/v1/health`

## 关键配置

`.env.example` 是本地配置模板，复制成 `.env` 后按需修改。实际环境配置和本地运行日志均已在 `.gitignore` 中忽略。

### 数据库

```env
DATABASE_URL=postgresql+psycopg://market:change_me@localhost:5432/market_agent
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=market_agent
POSTGRES_USER=market
POSTGRES_PASSWORD=change_me
```

### 采集配置

行情任务、渠道开关与总开关由系统设置管理，保存在 `data/runtime/data_collection_control.json`，重启后保留。文件不存在时总开关由 `DATA_COLLECTION_ENABLED` 决定；指数与收藏股任务、新浪和腾讯默认开启，东财固定停用。新闻沿用既有 `NEWS_AUTO_SYNC_ENABLED` 的首次默认值，之后由设置中的新闻开关控制。

```env
DATA_COLLECTION_ENABLED=true
NEWS_AUTO_SYNC_ENABLED=true
NEWS_AUTO_SYNC_INTERVAL_SECONDS=60
NEWS_AUTO_SYNC_LIMIT=30
NEWS_AUTO_SIMPLIFY_LIMIT=50
```

自动行情调度每分钟执行，交易时段以北京时间和交易日历为准，午休、周末及休市日不执行常规增量轮询；新收藏初始化可在非交易时段执行。手动“同步今日行情”支持交易日盘后执行；收藏初始化规则见下方“收藏股”。11:30 和 15:00 后保留短暂收尾窗口以接收最后一根分钟线。日历缺失或超出覆盖范围时暂停并显示错误。旧 `STARTUP_SYNC_*` 历史初始化流程不再由应用启动。

全市场收盘快照默认开启，在交易日北京时间 **15:35** 执行一次，留出盘后固定价格交易和渠道刷新时间。服务当天稍晚启动时补执行，只采当天，不回补停机期间历史快照；服务须保持运行。新浪列表每页80只，沿用行情渠道限速和冷却，整轮可能耗时数分钟。分页数量变化、重复代码或请求中断时整轮不入库；个别无效数据过滤后入库并报告“部分异常”。停牌或无成交股票保留有效最新价/昨收，OHLC为空，不产生K线。失败或中断后当天不自动重复请求，可在系统设置中“补采 / 重试”；已成功的日期不重复采集。

快照按交易日和股票代码去重，写入 `market_snapshot`；`snapshot_time` 为实际采集时间，另存 `trade_date` 和 `source`。新浪列表仅提供时分秒，保存在 `source_clock`，不虚构完整的 `source_time`；先用带日期的当日指数报价确认市场已更新，但这不能证明每只停牌股票的最后成交日期。任务开关、预期数量、分页进度、入库数量和错误均在系统设置中查看，东财仍停用。

### 新闻 LLM

```env
NEWS_LLM_PROVIDER=deepseek
NEWS_LLM_API_KEY=
NEWS_LLM_API_BASE_URL=https://api.deepseek.com
NEWS_LLM_MODEL=deepseek-v4-flash
NEWS_LLM_TIMEOUT_SECONDS=40
NEWS_LLM_MAX_CONCURRENCY=50
NEWSNOW_API_BASE_URL=https://newsnow.busiyi.world/api
```

也可以在 Web `Settings` 页面配置 LLM provider、base URL、model、API Key、prompt preset 或自定义 prompt。数据库中的 `news_llm_config` 优先级高于环境变量。

### 推送输出

```env
PUSH_MESSAGE_ENABLED=true
PUSH_MESSAGE_DIR=C:\File\PushMessage
QQBOT_DRY_RUN=true
QQBOT_ENABLE_PRICE_ALERT=true
QQBOT_ENABLE_STRATEGY_ALERT=true
QQBOT_ENABLE_NEWS_DIGEST=true
QQBOT_ENABLE_JOB_FAILED_ALERT=true
```

启用后，通知和策略建议会写入本地 Markdown 文件。`PUSH_MESSAGE_DIR` 应改成自己机器上的路径，不要提交私人路径或真实 webhook。

### 前端 API 地址

Web 前端使用：

```env
VITE_API_BASE_URL=http://localhost:8000/api/v1
```

## 数据采集与渠道整合

系统设置是采集操作的唯一页面入口，显示总开关、任务开关、当前状态、最近成功/完成时间、行情数据时间和错误；每五秒刷新状态。其他页面只读数据库，刷新页面不会发起外部行情请求。

- 五大指数：上证指数、深证成指、创业板指、沪深300、中证500。默认采集当天完整 1 分钟 K，无须加入收藏；同时获取当天累计 OHLC 更新同一条日 K，不以分钟抽样价格推算当天最高最低。前端默认分钟 K，可切换日 K。分钟和日线分别报告写入数量，数据逐日积累。按当日交易分钟核验缺口，缺口写入任务结果；来源未返回的区间不伪造。
- 收藏股：全局与模拟账户加入收藏后立即排队获取最近一个交易日的 1 分钟 K；盘中取当天已结束的分钟，09:31之前、周末或休市日根据交易日历取最近开市日，盘后取当天。每次收藏区间初始化一次，之后只增量采集当前交易日已结束的分钟。初始化失败至少间隔5分钟重试，重启后继续待处理任务；总开关、收藏股任务和新浪渠道开关均生效，设置中的“采集一次”可提前重试失败任务。源缺口保留为部分异常，不制造K线。每个订阅保存初始化日期、状态、尝试时间和错误；系统设置展示初始化统计。移出后不写在途初始化结果，再收藏建立新订阅。查询允许自身初始化日及有效收藏区间，保留其他账户的范围隔离。时间标签是北京时间的分钟结束时刻。
- 默认不回补往日行情。重启可以重读当天有效区间，最多请求 240 根；停牌、源延迟或无法覆盖的缺口不会用假数据补齐。
- `market_sources.py` 适配各渠道并校验代码、时间、OHLC、成交量额：不复权，价格为元/指数点位、成交量为股、成交额为元。指数盘中日 K 带 `is_final=false`，源时间达到收盘后确认最终值。
- 新浪支持指数报价、指数/股票 1 分钟 K、收盘全市场快照和交易日历；腾讯仅作为指数报价备用，不伪造分钟 OHLC。分钟数据按初始化交易日或订阅与当日范围过滤。东财当前不接入自动采集，也不自动探测封禁是否解除。
- 两个行情渠道独立限速：每次请求完成后至少等待 5 秒并随机增加 0—3 秒，每 50 次暂停至少 60 秒；403/412/429 或验证触发至少 45 分钟冷却，连续三次普通请求失败从 5 分钟退避。冷却时间持久化，重启不绕过。HTTP 成功不代表数据完整，质量异常显示在对应任务中。
- 一轮请求串行执行，PostgreSQL advisory lock 防止多进程行情轮次重叠。股票较多或渠道较慢时可能超过一分钟，因此 60 秒是目标调度频率，不是逐股延迟保证；查看任务错误和行情时间判断新鲜度。
- 数据总开关与任务、渠道开关在请求前及入库前检查。在途 HTTP 可能完成，但关闭后不接纳新的行情结果。

接口均以 `/api/v1` 为前缀：

| 接口 | 用途 |
| --- | --- |
| `GET /settings/collection` | 任务、渠道、日历与调度状态 |
| `PUT /settings/data-collection` | `{ "enabled": false }` 总开关 |
| `PUT /settings/collection` | `indices`、`watchlist`、`news`、`sina`、`tencent` 独立布尔开关 |
| `POST /settings/collection/run?task=all` | 同步今天的行情，可选 `indices`、`watchlist`；支持盘后执行，仍遵守交易日、日期范围和开关 |
| `GET /stocks/{code}/intraday` | 指数公开 1 分钟 K，或全局收藏初始化日及订阅区间内的股票 1 分钟 K |
| `GET /paper/stocks/{code}/intraday` | 当前账户读取指数公开 1 分钟 K，或自身初始化日及收藏区间内的股票 1 分钟 K |
| `POST /collector/real/news?limit=30` | 手动采集新闻 |
| `POST /news/simplify-pending?limit=50` | 整理未处理新闻 |

旧初始化、历史、全市场快照和手动分钟采集 HTTP 入口返回 410，避免绕过上述规则。总开关关闭时采集请求返回 503。

### 独立历史工具（不属于默认采集）

仓库保留的命令行历史工具不会被应用启动、收藏动作或设置页面调用。其旧数据单位和默认行情调度不同，不应与当前序列混用。以下说明仅适用于显式运行这些工具的场景。


```powershell
.\.venv\Scripts\python .\tools\import_full_market_history.py --days 365

# 使用已有名单断点，仅从腾讯续采，首次异常即停止
.\.venv\Scripts\python .\tools\import_full_market_history.py --source tencent --stop-on-error --interval 10

# 查询本地进度，不访问数据源
.\.venv\Scripts\python .\tools\import_full_market_history.py --status
```

脚本获取沪市主板、科创板、深市及北交所当前上市 A 股名单；名单任一来源失败时停止，不把部分名单当成全市场。范围不包含已退市股票；上市不足一年或停牌的股票按实际返回的交易日保存，空响应记为失败。

采集使用 AKShare 1.20.37+ 的统一 HTTP 入口：同一进程内串行请求，脚本默认在每次请求完成后等待 5–8 秒，每 50 次请求至少暂停 60 秒，含接口内部的分页与重试。普通失败按 60、180 秒退避；识别到限流、HTTP 403/412/429 或东财风控断连时立即停止，不切换接口继续请求。连续 3 只失败也停止，断点保存 45 分钟的最早重试时间。该频率是保守配置，**不保证免于风控**；AKShare 的[官方行情文档](https://akshare.akfamily.xyz/data/stock/stock_quote.html)提示新浪日线多次获取容易封禁 IP，因此批量采集优先东财，普通接口故障时才尝试腾讯。

每只股票成功入库后原子写入 `data/runtime/full_market_history.json`；重新执行同一命令会沿用原日期区间和名单，仅跳过已提交且数据库行数、首尾日期仍匹配的股票。不会凭“已有 180 条”判断一年数据完整。`--limit 3` 可先采集 3 只，之后去掉限制继续；`--interval 10` 可进一步降速。切换日期区间或数据库时，使用新的 `--state data/runtime/另一文件名.json`。脚本只允许串行请求，按股票提交，不提供未提交批量缓存或按固定行数跳过选项。

`--source tencent` 只请求腾讯日线，必须复用已有股票名单断点，不会访问其他来源获取名单或补取行情；入库来源标记为 `akshare_tencent`。切换来源保留原故障和对应冷却时间，已完成股票继续跳过。`--stop-on-error` 遇到第一次连接、响应或数据校验异常即停止，保存股票代码和错误类型，不退避重试，也不自动恢复；状态通过 `--status`、日志和采集任务记录查看。

历史 CLI 使用自己的跨进程任务锁；旧工具的请求限速器与风控冷却在进程内共享，不使用当前行情渠道整合器。采集期间应避免另启独立行情进程叠加访问频率。旧历史工具将日线成交量保存为“手”，成交额为“元”，换手率为百分比；腾讯/新浪返回的“股”和比例值在入库前转换。旧数据库和备份可能保留此前未统一单位的数据，见下方导入说明。前复权历史价格会随除权除息变化，新日期区间应重新采集整段历史。

### 从 SQL 备份补入历史 K 线

`tools/restore_kline_backup.py` 仅支持 PostgreSQL，读取备份中 `stocks`、`kline_daily`、`kline_intraday` 的 COPY 数据块，不执行备份 SQL，不导入账户、新闻或其他业务表。先审计，再用不同报告路径执行导入：

```powershell
.\.venv\Scripts\python .\tools\restore_kline_backup.py .\backup.sql --report .\data\runtime\backup-audit.json
.\.venv\Scripts\python .\tools\restore_kline_backup.py .\backup.sql --report .\data\runtime\backup-import.json --apply
```

可用 `--sha256` 指定预期摘要。工具按证券代码重新映射备份 ID，仅补充 K 线引用的缺失证券；日线按证券与日期、分钟线按证券与周期和时间去重，已有记录保持原值。所有写入在一个事务中完成，错误则回滚；使用采集任务锁和表写锁，读取仍可继续。

JSON 报告包含导入前后数量、缺失记录及逐字段差异计数；同目录 `*-differences.jsonl.gz` 保存每条冲突的备份值和当前值。对比不含 `created_at`，来源标记单独计数；导入后必须验证备份键全部存在、冲突数不变及新增数量准确。备份价格、成交量、来源和时间戳原样保留，不凭推测修正旧单位或前复权差异。存在冲突时，报告成功只表示缺失数据已补入，不能解释为全部行情一致。

## 后端 API 概览

所有业务接口默认挂载在 `/api/v1`。

### 系统与实时事件

- `GET /health`：健康检查。
- `GET /settings`：运行配置、启动同步状态、LLM 状态、推送配置和风险参数。
- `GET /events`：SSE 事件流。Web 前端订阅 `watchlist.updated`、`jobs.updated`、`news.updated`、`paper_order.updated`、`paper_trade.filled` 等事件。

### 股票、行情与 K 线

- `GET /stocks?q=中际&security_type=stock`：搜索股票或指数。
- `GET /stocks/{code}`：股票详情、最新快照、最新策略和是否在系统自选中。
- `GET /stocks/{code}/kline?limit=90`：日 K。
- `GET /stocks/{code}/intraday?period=5&days=10`：分钟 K。
- `GET /stocks/{code}/snapshot`：最新快照。
- `GET /stocks/{code}/snapshots?limit=120`：快照历史。
- `GET /market/snapshot?page=1&page_size=50&sort_by=change_pct&sort_order=desc`：全市场快照，支持 `q`、`market`、`industry`、`change_min`、`change_max`。

### 新闻与策略

- `GET /news?scope=market&sentiment=positive&limit=50`：新闻列表。
- `GET /news/{news_id}`：新闻详情。
- `GET /stocks/{code}/news?limit=20`：个股相关新闻。
- `GET /news-llm-config` / `PUT /news-llm-config`：读取或保存新闻 LLM 配置。
- `POST /news-llm-config/validate`：验证当前 LLM Key。
- `GET /advice?signal=持有`：最新策略汇总。
- `GET /advice/{code}`：获取或即时生成指定股票策略。
- `GET /advice/{code}/history?limit=20`：策略历史。
- `POST /analysis/{code}`：手动触发个股策略分析。
- `POST /analysis/watchlist`：批量分析系统自选股。

### 系统自选、任务与通知

- `GET /watchlist`：系统自选股列表。
- `POST /watchlist`：加入自选股，请求体示例 `{"code":"300308.SZ"}`。
- `PATCH /watchlist/{code}`：更新预警、阈值、策略推送和排序。
- `DELETE /watchlist/{code}`：移出自选股。
- `GET /collection-jobs?limit=50`：采集任务记录。
- `GET /notifications?notification_type=paper_trade&limit=100`：通知记录。

## Web 前端页面

- `Dashboard`：五大指数与收藏股默认 1 分钟 K、已采集标的涨跌 和最新新闻；采集管理链接指向系统设置。
- `Market`：已入库行情表，支持搜索、筛选、排序和收藏；全市场收盘快照规则见采集配置。
- `StockDetail`：个股快照、日 K、分钟 K、技术指标、策略摘要、相关新闻和策略历史。
- `News`：新闻列表、简化状态、情绪、重要性、来源和原文 URL。
- `Advice`：最新策略列表，支持按策略信号筛选和批量分析自选股。
- `Transaction`：模拟交易用户端和管理员入口。
- `Notifications`：行情、策略、新闻、任务、模拟交易和风控通知。
- `Settings`：采集任务、运行配置、新闻 LLM 配置、Key 验证和任务记录。

Web 前端请求封装在 `frontend/src/api/client.ts`，页面状态使用普通 React state 和 Ant Design 组件组织。`frontend/src/hooks/useBackendEvents.ts` 负责 SSE 订阅。

## 模拟交易说明

模拟交易功能位于后端 `paper_trading_service.py` 和 Web 页面 `PaperTrading.tsx`。用户接口需要 `Authorization: Bearer <token>`。

### 账户与登录

用户创建账号需要先请求手机号验证码：

```powershell
$captcha = Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/paper/account-captchas `
  -ContentType 'application/json' `
  -Body '{"phone":"13900000001"}'

Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/paper/accounts `
  -ContentType 'application/json' `
  -Body (@{
    owner_name = 'demo'
    password = 'secret123'
    phone = $captcha.phone
    captcha_id = $captcha.captcha_id
    captcha_code = $captcha.captcha_code
  } | ConvertTo-Json)
```

登录后获得 token：

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/paper/sessions `
  -ContentType 'application/json' `
  -Body '{"owner_name":"demo","password":"secret123"}'
```

本地演示管理员接口使用 `POST /paper/admin/sessions`。当前测试用默认账号为 `admin`，密码为 `admin...`；公开部署前应改造成环境变量或外部密钥，不要保留硬编码演示凭据。

### 交易规则

- 初始资金：`500000.0000`。
- 支持订单：`market` 市价单、`limit` 限价单、`take_profit` 止盈单、`stop_loss` 止损单。
- 买卖数量必须大于 0；前端默认按 100 股步进。
- 市价单仅允许在 A 股交易时间 `09:30-11:30`、`13:00-15:00` 执行。
- 买入执行 T+1 规则：当日买入形成 `today_buy_quantity`，下一个交易日才转为可卖数量。
- 限价买入冻结资金，限价卖出冻结可卖持仓；撤单释放冻结。
- 止盈/止损单进入 `monitoring` 状态，调用 `/paper/match/run` 后按最新价检查触发和成交。
- 费用：佣金 `0.00025`，过户费 `0.00001`，卖出印花税 `0.001`。
- 涨跌停：普通股票 10%，ST 5%，创业板/科创板 20%，北交所 30%。

常用接口：

- `GET /paper/summary`：账户资产摘要。
- `GET /paper/quote?code=300308.SZ`：下单报价、涨跌停和策略信号。
- `GET /paper/watchlist` / `POST /paper/watchlist`：账户级自选股。
- `POST /paper/orders`：提交委托。
- `POST /paper/orders/{order_id}/cancel`：撤单。
- `POST /paper/match/run`：运行撮合。
- `GET /paper/positions`、`/paper/orders`、`/paper/trades`、`/paper/cash-flows`：持仓、委托、成交和资金流水。
- `GET /paper/performance/summary`、`/paper/performance/by-stock`、`/paper/performance/calendar`、`/paper/equity`：绩效、个股盈亏、交易日历和净值曲线。
- `GET /paper/admin/overview`：管理员查看账户汇总和资金流水。

## 数据库表

核心行情与策略表：

- `stocks`：股票和指数基础信息。
- `market_snapshot` / `watch_snapshot`：已采集报价及既有自选快照。
- `kline_daily` / `kline_intraday`：日 K 和分钟 K。
- `watchlist`：当前系统收藏配置。
- `market_subscriptions`：全局/账户收藏的起止区间及分钟初始化状态，移出后保留。
- `trading_calendar`：交易日历缓存。
- `collection_state`：任务状态和渠道冷却、错误与最近行情时间。
- `news`：新闻元数据、简化内容、情绪、重要性和 LLM 状态。
- `news_llm_config`：新闻 LLM 配置。
- `trading_advice`：策略分析结果。
- `collection_jobs`：采集任务记录。
- `notifications`：通知记录和推送状态。

模拟交易表：

- `paper_accounts`、`paper_sessions`：模拟账户和登录会话。
- `paper_watchlist`：账户级自选股。
- `paper_orders`、`paper_trades`：委托和成交。
- `paper_positions`：账户持仓。
- `paper_cash_flows`：资金流水。
- `paper_equity_snapshots`：资产净值快照。

`data/migrations/001_init.sql` 是完整建表参考，`002_news_llm_config.sql` 用于旧库补充新闻 LLM 字段。当前应用启动时以 SQLAlchemy `create_all` 和轻量 schema upgrade 为主，没有接入 Alembic。

## 测试与校验

后端测试：

```powershell
.\.venv\Scripts\python -m pytest .\backend\tests
```

前端构建：

```powershell
Set-Location .\frontend
npm run build
```

前端业务逻辑测试：

```powershell
Set-Location .\frontend
node --test .\tests\paperTradingData.test.mjs
```

建议在提交前至少运行后端 pytest、前端 build，以及本次改动相关的前端 Node 测试。

## 运行与安全注意事项

- 不要提交 `.env`、真实 API Key、数据库文件、运行日志或本机私有路径。
- `backend/backend-dev.log`、`frontend/frontend-dev.log`、`logs/`、`data/runtime/` 等运行产物应保持本地化。
- 免费数据源可能限流或字段变化；采集失败应先查看 `collection_jobs.error_message` 和 Settings 页面任务记录。
- 当前网页不提供重建库或历史补抓操作；旧采集入口已停用。
- 新闻简化会调用外部 LLM 服务，注意 API Key 费用、并发限制和原文内容隐私。
- 交易建议、新闻摘要和模拟交易结果仅用于学习研究，不构成投资建议。

## 常见问题

### 前端提示接口不可用

确认后端在 `8000` 端口运行，并检查 `frontend/.env` 或根目录 `.env` 中的 `VITE_API_BASE_URL`。默认应指向 `http://localhost:8000/api/v1`。

### 新闻一直是 pending

检查 `NEWS_LLM_API_KEY` 或 Settings 页面中的 LLM Key 是否配置，并调用 `POST /api/v1/news-llm-config/validate` 验证。未配置 Key 时新闻元数据仍可保存，但不会完成 LLM 简化。

### 模拟交易下单失败

常见原因包括：未登录或 token 过期、无最新价格、非交易时间提交市价单、委托价格超出涨跌停、买入现金不足、卖出可用持仓不足，或当日买入数量受 T+1 限制。

### 全市场日 K 很慢

当前应用不自动获取全市场历史。若只是查看工作概览，请在系统设置管理当天行情；独立历史工具的说明见上文。
