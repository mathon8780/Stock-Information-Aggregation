import { DatabaseOutlined, SafetyOutlined } from '@ant-design/icons';
import { Card, Descriptions, Space } from 'antd';

export default function SettingsCards({ settings }: { settings: Record<string, any> | null }) {
  return <div className="settings-grid section-gap">
    <Card title={<Space><DatabaseOutlined />运行环境</Space>}>
      <Descriptions column={1} size="small">
        <Descriptions.Item label="环境">{settings?.app_env ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="数据库">{settings?.database ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="行情模式">五大指数 1 分钟 K 与日 K / 收藏后 1 分钟 K</Descriptions.Item>
        <Descriptions.Item label="历史导入">关闭，数据随运行逐日积累</Descriptions.Item>
        <Descriptions.Item label="分析引擎">{settings?.analysis_engine ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="新闻整理">{settings?.news?.llm_provider ?? '—'} / {settings?.news?.model ?? '—'}</Descriptions.Item>
      </Descriptions>
    </Card>
    <Card title={<Space><SafetyOutlined />采集规则</Space>}>
      <Descriptions column={1} size="small">
        <Descriptions.Item label="行情调度">每分钟一次，交易日开市期间执行</Descriptions.Item>
        <Descriptions.Item label="分钟边界">收藏时间精确到秒，仅保存此后完整分钟</Descriptions.Item>
        <Descriptions.Item label="移出收藏">停止采集，保留已记录的数据</Descriptions.Item>
        <Descriptions.Item label="新闻间隔">{settings?.news?.auto_sync_interval_seconds ?? '—'} 秒</Descriptions.Item>
        <Descriptions.Item label="自选上限">{settings?.risk_control?.max_watchlist_size ?? '—'} 只 / 收藏列表</Descriptions.Item>
        <Descriptions.Item label="故障处理">渠道独立限速与冷却；不伪造缺失数据</Descriptions.Item>
      </Descriptions>
    </Card>
  </div>;
}
