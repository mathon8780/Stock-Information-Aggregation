import { Alert, Button, Empty, Modal, Segmented, Spin, Tag } from 'antd';
import ReactECharts from 'echarts-for-react';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { api, formatCompact, formatNumber, formatTime } from '../../../api/client';
import SignalTag from '../../../components/SignalTag';
import { useBackendEvents } from '../../../hooks/useBackendEvents';
import { useThemeMode } from '../../../theme/ThemeModeContext';
import type { Advice, Snapshot } from '../../../types';
import { briefTime } from '../../news/newsBriefData';
import { candleRows, rowsInRange, type CandleRow, type ChartPeriod } from '../dashboardData';

type ZoomRange = { start: number; end: number };
const fullZoom: ZoomRange = { start: 0, end: 100 };

export default function FocusChart({
  snapshot,
  advice,
  isWatched,
  refreshKey = 0,
}: {
  snapshot: Snapshot;
  advice?: Advice | null;
  isWatched: boolean;
  refreshKey?: number;
}) {
  const isIndex = snapshot.security_type === 'index';
  const { mode } = useThemeMode();
  const [period, setPeriod] = useState<ChartPeriod>('oneMinute');
  const [chartType, setChartType] = useState('candle');
  const [history, setHistory] = useState<Record<ChartPeriod, CandleRow[]>>({ daily: [], oneMinute: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [open, setOpen] = useState(false);
  const [info, setInfo] = useState(false);
  const [range, setRange] = useState<{ from: string; to: string; preset: string } | null>(null);
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [rangeError, setRangeError] = useState('');
  const [readout, setReadout] = useState<CandleRow>();
  const [zoom, setZoom] = useState(fullZoom);
  const chart = useRef<ReactECharts>(null);
  const generation = useRef(0);

  const load = useCallback(async () => {
    const id = ++generation.current;
    const results = await Promise.allSettled([
      api.kline(snapshot.code, 500),
      api.intraday(snapshot.code, 1, 1),
    ] as const);
    if (id !== generation.current) return;
    const [daily, oneMinute] = results;
    const next = {
      daily: daily.status === 'fulfilled' ? candleRows(daily.value.items) : [],
      oneMinute: oneMinute.status === 'fulfilled' ? candleRows(oneMinute.value.items) : [],
    };
    setHistory((previous) => ({
      daily: daily.status === 'fulfilled' ? next.daily : previous.daily,
      oneMinute: oneMinute.status === 'fulfilled' ? next.oneMinute : previous.oneMinute,
    }));
    setError(
      results.some((result) => result.status === 'rejected')
        ? '部分历史读取失败，可刷新重试；已读取的数据仍可查看。'
        : '',
    );
    setLoading(false);
  }, [snapshot.code, isIndex]);
  useEffect(() => {
    void load();
    return () => {
      generation.current++;
    };
  }, [load, refreshKey]);
  useBackendEvents(['kline.updated', 'intraday.updated'], () => load());
  useEffect(() => {
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void load(); }, 60_000);
    return () => window.clearInterval(timer);
  }, [load]);
  const all = history[period];
  const rows = useMemo(() => (range ? rowsInRange(all, range.from, range.to) : all), [all, range]);
  const lastIndex = Math.max(0, rows.length - 1);
  const visibleStart = Math.round((lastIndex * zoom.start) / 100);
  const visibleEnd = Math.round((lastIndex * zoom.end) / 100);
  const readoutIndex = readout ? rows.indexOf(readout) : -1;
  const activeIndex = readoutIndex >= visibleStart && readoutIndex <= visibleEnd ? readoutIndex : visibleEnd;
  const activeBar = rows[activeIndex];
  const first = all[0]?.timeKey || '',
    last = all.at(-1)?.timeKey || '';
  const resetZoom = () => {
    chart.current?.getEchartsInstance()?.dispatchAction({ type: 'dataZoom', dataZoomId: 'time-slider', ...fullZoom });
    setZoom(fullZoom);
    setReadout(undefined);
  };
  const changePeriod = (value: ChartPeriod) => {
    resetZoom();
    setPeriod(value);
    setRange(null);
    setOpen(false);
    setRangeError('');
  };
  const toggleRange = () => {
    setFrom(range?.from || first);
    setTo(range?.to || last);
    setRangeError('');
    setOpen(!open);
  };
  const preset = (size: number) => {
    resetZoom();
    setRange(size ? { from: all[Math.max(0, all.length - size)].timeKey, to: last, preset: `最近 ${size} 根` } : null);
    setOpen(false);
    setRangeError('');
  };
  const apply = (event: FormEvent) => {
    event.preventDefault();
    if (from > to) {
      setRangeError('开始时间不能晚于结束时间。');
      return;
    }
    resetZoom();
    setRange({ from, to, preset: '自定义时段' });
    setOpen(false);
    setRangeError('');
  };
  const palette =
    mode === 'dark'
      ? { text: '#a5afbf', grid: '#384150', accent: '#eac276', up: '#ff8f9b', down: '#62d9b4' }
      : { text: '#65717e', grid: '#dce1e6', accent: '#876017', up: '#c73e50', down: '#168260' };
  const option = useMemo(
    () => ({
      animation: false,
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis',
        renderMode: 'html',
        confine: true,
        transitionDuration: 0,
        axisPointer: { type: 'cross' },
        backgroundColor: mode === 'dark' ? '#202732' : '#ffffff',
        borderColor: palette.grid,
        padding: [8, 10],
        extraCssText: 'will-change: auto;',
        formatter: (params: { dataIndex: number }[]) => {
          const row = rows[params[0]?.dataIndex];
          if (!row) return '';
          const label = row.timeKey.replace('T', ' ').replace(/[&<>"']/g, '');
          return `<div class="focus-tooltip-content">
            <time>${label}</time>
            <dl class="focus-tooltip-quotes">
              <div><dt>开</dt><dd>${formatNumber(row.open)}</dd></div>
              <div><dt>高</dt><dd>${formatNumber(row.high)}</dd></div>
              <div><dt>低</dt><dd>${formatNumber(row.low)}</dd></div>
              <div><dt>收</dt><dd>${formatNumber(row.close)}</dd></div>
              <div class="focus-tooltip-volume"><dt>成交量</dt><dd>${formatNumber(row.volume, 0)}</dd></div>
            </dl>
          </div>`;
        },
      },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [
        { left: 52, right: 16, top: 20, bottom: 100 },
        { left: 52, right: 16, bottom: 52, height: 33 },
      ],
      xAxis: [0, 1].map((index) => ({
        type: 'category',
        gridIndex: index,
        data: rows.map((row) => row.timeKey.replace('T', ' ')),
        boundaryGap: true,
        axisLine: { lineStyle: { color: palette.grid } },
        axisLabel: {
          show: index === 1,
          color: palette.text,
          fontSize: 9,
          hideOverlap: true,
          formatter: (value: string) => (period === 'daily' ? value.slice(5) : value.slice(11, 16)),
        },
        axisTick: { show: false },
      })),
      yAxis: [0, 1].map((index) => ({
        scale: true,
        gridIndex: index,
        splitNumber: index ? 2 : 4,
        axisLabel: { show: index === 0, color: palette.text, fontSize: 9 },
        splitLine: { show: index === 0, lineStyle: { color: palette.grid, type: 'dashed' } },
      })),
      dataZoom: [
        { id: 'time-inside', type: 'inside', xAxisIndex: [0, 1], disabled: rows.length < 2 },
        {
          id: 'time-slider',
          type: 'slider',
          xAxisIndex: [0, 1],
          show: rows.length > 1,
          left: 52,
          right: 16,
          bottom: 10,
          height: 23,
          brushSelect: false,
          backgroundColor: mode === 'dark' ? '#202732' : '#f5f7fa',
          borderColor: palette.grid,
          fillerColor: mode === 'dark' ? 'rgba(234, 194, 118, 0.16)' : 'rgba(135, 96, 23, 0.12)',
          dataBackground: { lineStyle: { color: palette.text, opacity: 0.7 }, areaStyle: { color: palette.grid, opacity: 0.4 } },
          selectedDataBackground: { lineStyle: { color: palette.accent, opacity: 0.8 }, areaStyle: { color: palette.accent, opacity: 0.15 } },
          handleStyle: { color: palette.accent, borderColor: palette.accent },
          emphasis: { handleStyle: { color: palette.accent, borderColor: palette.text } },
          textStyle: { color: palette.text, fontSize: 10 },
          labelFormatter: (_value: number, label: string) => (period === 'daily' ? label : label.slice(11, 16)),
        },
      ],
      series: [
        chartType === 'candle'
          ? {
              id: 'price',
              name: 'K线',
              type: 'candlestick',
              data: rows.map((row) => [row.open, row.close, row.low, row.high]),
              itemStyle: {
                color: palette.up,
                color0: palette.down,
                borderColor: palette.up,
                borderColor0: palette.down,
              },
            }
          : {
              id: 'price',
              name: '收盘',
              type: 'line',
              data: rows.map((row) => row.close),
              symbol: rows.length === 1 ? 'circle' : 'none',
              lineStyle: { color: palette.accent, width: 1.6 },
              itemStyle: { color: palette.accent },
            },
        {
          id: 'volume',
          name: '成交量',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: rows.map((row) => ({
            value: row.volume ?? null,
            itemStyle: { color: row.close >= row.open ? palette.up : palette.down, opacity: 0.55 },
          })),
        },
      ],
    }),
    [rows, chartType, period, mode],
  );
  const direction = (snapshot.change_pct || 0) > 0 ? 'positive' : (snapshot.change_pct || 0) < 0 ? 'negative' : '';
  const metrics = [
    ['今开', formatNumber(snapshot.open)],
    ['最高', formatNumber(snapshot.high)],
    ['最低', formatNumber(snapshot.low)],
    ['成交额', formatCompact(snapshot.amount)],
    [
      isIndex ? '涨跌额' : '换手率',
      isIndex
        ? formatNumber(snapshot.change_amount)
        : snapshot.turnover_rate == null
          ? '—'
          : `${formatNumber(snapshot.turnover_rate)}%`,
    ],
    [isIndex ? '行情时间' : '量比', isIndex ? briefTime(snapshot.snapshot_time) : formatNumber(snapshot.volume_ratio)],
  ];

  return (
    <section className="quant-panel focus-panel" aria-label="标的行情图">
      <div className="focus-quote">
        <div className="focus-quote-top">
          <div className="focus-heading">
            <h2>
              {snapshot.name}
              <small>{snapshot.code}</small>
            </h2>
            <strong className={`focus-price ${direction}`}>{formatNumber(snapshot.price)}</strong>
            <span className={`mono ${direction}`}>
              {snapshot.change_pct == null
                ? '—'
                : `${snapshot.change_pct > 0 ? '+' : ''}${formatNumber(snapshot.change_pct)}%`}
            </span>
          </div>
          {isIndex ? <Tag>指数 / 点</Tag> : <Link to={`/stock/${snapshot.code}`}>详情 ↗</Link>}
        </div>
        <div className="focus-metrics">
          {metrics.map(([label, value]) => (
            <span key={label}>
              {label}
              <b>{value}</b>
            </span>
          ))}
        </div>
      </div>
      <div className="focus-tools">
        <Segmented
          size="small"
          aria-label="图表周期"
          value={period}
          onChange={(value) => changePeriod(value as ChartPeriod)}
          options={[
            { label: '1分钟 K', value: 'oneMinute' },
            { label: '日 K', value: 'daily' },
          ]}
        />
        <div className="focus-tools-right">
          <Segmented
            size="small"
            aria-label="图表类型"
            value={chartType}
            onChange={(value) => setChartType(String(value))}
            options={[
              { label: '走势', value: 'line' },
              { label: '蜡烛', value: 'candle' },
            ]}
          />
          <Button
            size="small"
            className={range ? 'range-active' : ''}
            disabled={!all.length}
            aria-expanded={open}
            aria-controls="chart-range"
            onClick={toggleRange}
          >
            {range?.preset || '时间范围'}
          </Button>
        </div>
      </div>
      {open && (
        <form id="chart-range" className="focus-range" onSubmit={apply}>
          <div className="range-presets">
            <Button size="small" onClick={() => preset(0)}>
              全部
            </Button>
            <Button size="small" onClick={() => preset(20)}>
              最近 20 根
            </Button>
            <Button size="small" onClick={() => preset(60)}>
              最近 60 根
            </Button>
            <small>
              可选 {first.replace('T', ' ')} 至 {last.replace('T', ' ')}
            </small>
          </div>
          <div className="range-fields">
            <label>
              从
              <input
                aria-label="开始时间"
                type={period === 'daily' ? 'date' : 'datetime-local'}
                value={from}
                min={first}
                max={last}
                required
                onChange={(event) => {
                  setFrom(event.target.value);
                  setRangeError('');
                }}
              />
            </label>
            <label>
              至
              <input
                aria-label="结束时间"
                type={period === 'daily' ? 'date' : 'datetime-local'}
                value={to}
                min={first}
                max={last}
                required
                onChange={(event) => {
                  setTo(event.target.value);
                  setRangeError('');
                }}
              />
            </label>
            <Button size="small" type="primary" htmlType="submit">
              应用时段
            </Button>
          </div>
          {rangeError && (
            <p className="positive" role="alert">
              {rangeError}
            </p>
          )}
        </form>
      )}
      {error && (
        <Alert
          type="warning"
          message={error}
          action={
            <Button size="small" onClick={() => void load()}>
              重试
            </Button>
          }
        />
      )}
      <Spin spinning={loading}>
        {rows.length ? (
          <div
            tabIndex={0}
            role="group"
            aria-label="K线图，左右方向键读取行情"
            onKeyDown={(event) => {
              if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
              event.preventDefault();
              setReadout(
                rows[
                  event.key === 'Home'
                    ? visibleStart
                    : event.key === 'End'
                      ? visibleEnd
                      : Math.max(visibleStart, Math.min(visibleEnd, activeIndex + (event.key === 'ArrowRight' ? 1 : -1)))
                ],
              );
            }}
          >
            <ReactECharts
              ref={chart}
              option={option}
              opts={{ renderer: 'svg' }}
              replaceMerge="series"
              className="overview-chart"
              onEvents={{
                datazoom: (event: ZoomRange & { batch?: ZoomRange[] }) => {
                  const { start, end } = event.batch?.[0] ?? event;
                  setZoom({ start, end });
                },
                updateAxisPointer: (event: { axesInfo?: { value: number }[] }) => {
                  const index = Number(event.axesInfo?.[0]?.value);
                  if (Number.isInteger(index) && rows[index]) setReadout(rows[index]);
                },
              }}
            />
          </div>
        ) : (
          <div className="chart-empty">
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={loading ? '读取已采集行情' : range ? '所选时段没有已捕获的行情'
                : period === 'daily' ? (isIndex || isWatched ? '暂无已入库的日 K' : '暂无日 K，加入全局自选后可补采')
                  : '暂无已入库的 1 分钟 K'}
            />
            {range ? (
              <Button size="small" onClick={() => preset(0)}>
                显示全部数据
              </Button>
            ) : period !== 'daily' ? (
              <Button size="small" onClick={() => changePeriod('daily')}>
                查看日 K
              </Button>
            ) : null}
          </div>
        )}
      </Spin>
      <div className="focus-chart-status">
        <span className="chart-readout">
          {activeBar
            ? `${activeBar.timeKey.replace('T', ' ')}　开 ${formatNumber(activeBar.open)}　高 ${formatNumber(activeBar.high)}　低 ${formatNumber(activeBar.low)}　收 ${formatNumber(activeBar.close)}`
            : '暂无可读取的数据'}
        </span>
        <span>
          {rows.length ? visibleEnd - visibleStart + 1 : 0} / {all.length} 根{' '}
          <Button type="link" size="small" onClick={() => setInfo(true)}>
            数据说明
          </Button>
        </span>
      </div>
      {!isIndex && (
        <div className="focus-strategy">
          <SignalTag signal={advice?.signal} />
          <div>
            {advice?.reasoning || '该标的暂无策略记录。'}
            {advice && (
              <small>
                置信度 {formatNumber(advice.confidence, 0)}% · {formatTime(advice.created_at)}
              </small>
            )}
          </div>
        </div>
      )}
      <Modal
        title="图表数据说明"
        open={info}
        onCancel={() => setInfo(false)}
        footer={<Button onClick={() => setInfo(false)}>关闭</Button>}
      >
        <p>{isIndex ? '指数单位为点' : '价格单位为人民币元'}，成交量统一为股，成交额为元。</p>
        <p>
          可用历史：{first.replace('T', ' ')} 至 {last.replace('T', ' ')}，共 {all.length} 根。
        </p>
        <p>
          1 分钟 K 显示最近一个有分钟数据的交易日，时间为北京时间的分钟结束时刻。日 K 每个交易日一根，显示开盘、最高、最低和收盘价。全局自选股的日 K 在收盘后更新。
        </p>
      </Modal>
    </section>
  );
}
