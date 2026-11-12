import { PlayCircleOutlined } from '@ant-design/icons';
import { Button, Card, Space } from 'antd';

export default function TaskActions({ loading, disabled = false, runTask }: { loading: boolean; disabled?: boolean; runTask: (task: 'news' | 'simplifyNews') => void }) {
  return (
    <Card title="新闻操作" className="section-gap">
      <fieldset disabled={disabled} style={{ border: 0, padding: 0, margin: 0 }}>
      <Space wrap>
        <Button icon={<PlayCircleOutlined />} loading={loading} onClick={() => runTask('news')}>同步新闻元数据</Button>
        <Button icon={<PlayCircleOutlined />} loading={loading} onClick={() => runTask('simplifyNews')}>简化未处理新闻</Button>
      </Space>
      </fieldset>
    </Card>
  );
}
