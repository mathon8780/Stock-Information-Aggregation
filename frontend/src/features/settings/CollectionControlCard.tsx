import { PlayCircleOutlined } from '@ant-design/icons';
import { Alert, Button, Card, Descriptions, Space, Switch, Table, Tag, Typography, message } from 'antd';
import { useCallback, useEffect, useRef, useState } from 'react';
import { api, formatTime } from '../../api/client';
import { useBackendEvents } from '../../hooks/useBackendEvents';
import type { CollectionRuntime, CollectionStatus, CollectionTask, MarketSource } from '../../types';

const names: Record<CollectionTask, string> = { indices: '五大指数 1 分钟 K / 日 K', watchlist: '收藏股 1 分钟 K', closing_snapshot: '全市场收盘快照', news: '新闻采集' };
const sourceNames: Record<MarketSource, string> = { sina: '新浪', tencent: '腾讯', eastmoney: '东方财富' };
const statuses: Record<string, string> = { idle: '尚未采集', running: '采集中', success: '成功', partial_failed: '部分异常', failed: '失败', cooldown: '风控冷却中', skipped: '休市跳过' };
const stamp = (value?: string | null) => value ? formatTime(value) : '—';

export default function CollectionControlCard({ token, onChanged, onAdminError }: {
  token: string;
  onChanged: () => void;
  onAdminError: (error: unknown) => void;
}) {
  const [status, setStatus] = useState<CollectionStatus | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const generation = useRef(0);
  const load = useCallback(async () => {
    const id = ++generation.current;
    try {
      const result = await api.collectionStatus();
      if (id !== generation.current) return;
      setStatus(result);
      setError('');
    } catch (reason) {
      if (id === generation.current) setError(reason instanceof Error ? reason.message : '采集状态读取失败');
    }
  }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void load(); }, 5000);
    return () => { window.clearInterval(timer); generation.current++; };
  }, [load]);
  useBackendEvents(['settings.updated', 'collection.updated', 'jobs.updated'], () => load());

  const toggle = async (name: string, enabled: boolean) => {
    setBusy(name);
    try {
      if (name === 'enabled') await api.setDataCollection(enabled, token);
      else await api.updateCollection({ [name]: enabled }, token);
      await load();
      onChanged();
      message.success('采集设置已保存');
    } catch (reason) { onAdminError(reason); message.error(reason instanceof Error ? reason.message : '保存失败'); }
    finally { setBusy(''); }
  };
  const run = async (task: 'all' | 'indices' | 'watchlist' | 'closing_snapshot') => {
    setBusy('run:' + task);
    try {
      await api.runCollection(task, token);
      message.success(task === 'closing_snapshot' ? '已提交收盘快照；当天成功后不会重复采集，可在下方查看结果' : '已提交今日同步，支持盘后获取当天数据；可在下方查看结果');
      await load();
    } catch (reason) { onAdminError(reason); message.error(reason instanceof Error ? reason.message : '提交失败'); }
    finally { setBusy(''); }
  };
  const effective = (item: CollectionRuntime) => !status?.controls.enabled ? '总开关已关闭'
    : !item.enabled ? '已关闭' : item.status === 'running' ? '采集中'
      : status.session !== 'trading' ? '等待交易时段' : statuses[item.status] || item.status;

  return <Card title="数据采集" className="section-gap" extra={<Button onClick={() => load()}>刷新状态</Button>}>
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      {error && <Alert showIcon type="warning" message={error} description="当前显示的是上次读取的状态。" />}
      <Space wrap>
        <Typography.Text strong>数据采集总开关</Typography.Text>
        <Switch aria-label="数据采集总开关" checked={status?.controls.enabled === true} loading={busy === 'enabled'}
          disabled={!token || !status || Boolean(busy)} checkedChildren="开启" unCheckedChildren="关闭" onChange={(value) => void toggle('enabled', value)} />
        <Tag color={status?.running ? 'processing' : 'default'}>{status?.market_running ? '行情采集中' : status?.running ? '新闻采集中' : !status?.controls.enabled ? '已停止' : status.session === 'trading' ? '等待下一轮' : '行情等待交易时段'}</Tag>
        <Button type="primary" icon={<PlayCircleOutlined />} disabled={!token || !status?.controls.enabled || status.market_running || !(status.controls.indices || status.controls.watchlist) || Boolean(busy)}
          loading={busy === 'run:all'} onClick={() => void run('all')}>同步今日行情</Button>
      </Space>
      <Typography.Text type="secondary">开关保存到后端，重启后保留。总开关关闭后停止后续请求；在途行情会再次校验开关。新收藏先补最近一个交易日的 1 分钟 K，之后增量采集。</Typography.Text>
      <Descriptions size="small" column={{ xs: 1, md: 3 }}>
        <Descriptions.Item label="行情刷新">每 60 秒调度，指数和收藏股每根代表 1 分钟</Descriptions.Item>
        <Descriptions.Item label="调度器">{status?.scheduler_running ? '运行中' : '未运行'}</Descriptions.Item>
        <Descriptions.Item label="下次调度">{stamp(status?.next_run_at)}</Descriptions.Item>
        <Descriptions.Item label="收藏股票">{status?.watch_stock_count ?? '—'} 只（合并去重）</Descriptions.Item>
        <Descriptions.Item label="交易日历">{status?.calendar_ready ? '已覆盖今天' : '待校验，缺失时暂停行情采集'}</Descriptions.Item>
        <Descriptions.Item label="全市场收盘快照">交易日北京时间 15:35 执行一次；当天晚启动补执行，失败后可手动重试</Descriptions.Item>
      </Descriptions>
      <Table pagination={false} size="small" rowKey="key" scroll={{ x: 850 }}
        dataSource={status ? (Object.keys(names) as CollectionTask[]).map((key) => ({ key, ...status.tasks[key] })) : []}
        columns={[
          { title: '任务', dataIndex: 'key', render: (key: CollectionTask) => <><strong>{names[key]}</strong><div className="muted">{key === 'indices' ? '默认 1 分钟 K，同时更新当天日 K' : key === 'watchlist' ? '先补最近交易日，再逐分钟增量采集' : key === 'closing_snapshot' ? '沪深京 A 股，交易日 15:35 后一次' : '按新闻间隔执行'}</div></> },
          { title: '开关', render: (_, item) => <Switch aria-label={names[item.key] + '开关'} checked={item.enabled} disabled={!token || Boolean(busy)} loading={busy === item.key} onChange={(value) => void toggle(item.key, value)} /> },
          { title: '当前状态', render: (_, item) => <><Tag>{item.key === 'closing_snapshot' && status?.controls.enabled && item.enabled ? item.status === 'running' ? '采集中' : '每日收盘后执行' : item.key === 'news' && status?.controls.enabled && item.enabled ? statuses[item.status] || item.status : effective(item)}</Tag><div className="muted">最近结果：{statuses[item.status] || item.status}</div></> },
          { title: '最近成功 / 完成', render: (_, item) => <>{stamp(item.last_success_at)}<div className="muted">{stamp(item.finished_at)}</div></> },
          { title: '数据时间', render: (_, item) => {
            const bars = Object.values(item.summary?.latest_bars || {}).sort();
            return bars.length ? stamp(bars[0]) : item.summary?.trade_date || '—';
          } },
          { title: '收藏初始化', render: (_, item) => item.initialization ? <><div>待处理 {item.initialization.pending + item.initialization.running} / 完成 {item.initialization.success} / 部分异常 {item.initialization.partial_failed} / 失败 {item.initialization.failed}</div>{item.initialization.errors.slice(0, 2).map((entry, index) => <div key={index}><Typography.Text type="danger">{entry.error}</Typography.Text></div>)}</> : '—' },
          { title: '结果', render: (_, item) => <>{item.key === 'closing_snapshot' && item.summary ? <><div>写入 {item.summary.saved ?? 0} / 预期 {item.summary.expected ?? '—'} 只</div>{item.status === 'running' && <div>已读取 {item.summary.received ?? 0} 只，第 {item.summary.page ?? 0} / {item.summary.pages ?? '—'} 页</div>}{Boolean(item.summary.rejected_count) && <div>无效 {item.summary.rejected_count} 只</div>}</> : item.summary?.minute_saved != null ? <div>本轮分钟 K {item.summary.minute_saved} 根 / 日 K {item.summary.daily_saved ?? 0} 根</div> : item.summary?.saved != null ? <div>本轮写入 {item.summary.saved} 根</div> : null}{item.error_message ? <Typography.Text type="danger">{item.error_message}</Typography.Text> : item.summary?.saved == null ? '—' : null}</> },
          { title: '操作', render: (_, item) => item.key === 'news' ? '见下方新闻操作' : <Button size="small" disabled={!token || !status?.controls.enabled || !item.enabled || status.market_running || Boolean(busy)} onClick={() => void run(item.key as 'indices' | 'watchlist' | 'closing_snapshot')}>{item.key === 'closing_snapshot' ? '补采 / 重试' : '采集一次'}</Button> },
        ]} />
      <Typography.Text strong>行情渠道与风控</Typography.Text>
      <Typography.Text type="secondary">渠道独立限速，请求至少间隔 5 秒并增加随机等待；每 50 次暂停至少 60 秒。遇到限流或验证进入至少 45 分钟冷却，重启不清除冷却。股票较多时一轮可能超过一分钟，不重叠启动。</Typography.Text>
      <Table pagination={false} size="small" rowKey="key" scroll={{ x: 800 }}
        dataSource={status ? (Object.keys(sourceNames) as MarketSource[]).map((key) => ({ key, ...status.sources[key] })) : []}
        columns={[
          { title: '渠道', dataIndex: 'key', render: (key: MarketSource) => sourceNames[key] },
          { title: '开关', render: (_, item) => <Switch aria-label={sourceNames[item.key] + '渠道开关'} checked={item.enabled} disabled={!token || item.key === 'eastmoney' || Boolean(busy)} onChange={(value) => void toggle(item.key, value)} /> },
          { title: '已接入能力', render: (_, item) => item.key === 'sina' ? '指数报价、指数/股票 1 分钟 K、全市场收盘快照、交易日历' : item.key === 'tencent' ? '指数报价备用；不提供本系统的分钟 K' : '已停用；不自动探测或重试' },
          { title: '最近请求状态', render: (_, item) => <><Tag>{item.enabled ? statuses[item.status] || item.status : '已关闭'}</Tag><div className="muted">成功 {stamp(item.last_success_at)}</div></> },
          { title: '错误 / 冷却截止', render: (_, item) => <><Typography.Text type="danger">{item.error_message || '—'}</Typography.Text>{item.summary?.cooldown_until && <div>{stamp(item.summary.cooldown_until)}</div>}</> },
        ]} />
    </Space>
  </Card>;
}
