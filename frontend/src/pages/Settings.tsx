import { ReloadOutlined } from '@ant-design/icons';
import { Alert, Button, Card, Table, message } from 'antd';
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';
import PageHeader from '../components/PageHeader';
import NewsLlmConfigCard from '../features/settings/NewsLlmConfigCard';
import SettingsCards from '../features/settings/SettingsCards';
import TaskActions from '../features/settings/TaskActions';
import CollectionControlCard from '../features/settings/CollectionControlCard';
import { jobColumns } from '../features/settings/jobColumns';
import { useBackendEvents } from '../hooks/useBackendEvents';
import type { CollectionJob, NewsLlmConfig, NewsLlmConfigPayload, NewsLlmKeyStatus } from '../types';

export default function Settings() {
  const [settings, setSettings] = useState<Record<string, any> | null>(null);
  const [newsLlmConfig, setNewsLlmConfig] = useState<NewsLlmConfig | null>(null);
  const [newsLlmKeyStatus, setNewsLlmKeyStatus] = useState<NewsLlmKeyStatus | null>(null);
  const [jobs, setJobs] = useState<CollectionJob[]>([]);
  const [loading, setLoading] = useState(false);
  const [validatingKey, setValidatingKey] = useState(false);

  const load = useCallback(async (showSpinner = true) => {
    if (showSpinner) setLoading(true);
    try {
      const [s, j, c] = await Promise.all([api.settings(), api.jobs(20), api.newsLlmConfig()]);
      setSettings(s);
      setJobs(j.items);
      setNewsLlmConfig(c);
      if (!c.api_key_configured) {
        setNewsLlmKeyStatus({
          provider: c.provider,
          model: c.model,
          api_base_url: c.api_base_url,
          api_key_configured: false,
          ok: false,
          status: 'missing',
          message: 'API Key 未配置',
        });
      } else {
        setNewsLlmKeyStatus((current) => (current?.api_key_configured ? current : null));
      }
    } catch (error) {
      if (showSpinner) message.error(error instanceof Error ? error.message : '加载失败');
    } finally {
      if (showSpinner) setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);
  useBackendEvents(['settings.updated', 'jobs.updated'], () => load(false));

  const runTask = async (task: 'news' | 'simplifyNews') => {
    setLoading(true);
    try {
      if (task === 'news') await api.collectNews();
      else await api.simplifyPendingNews(50);
      await load(false);
    } catch (error) {
      message.error(error instanceof Error ? error.message : 'Request failed');
    } finally { setLoading(false); }
  };

  const saveNewsLlmConfig = async (payload: NewsLlmConfigPayload) => {
    setLoading(true);
    try {
      const next = await api.updateNewsLlmConfig(payload);
      setNewsLlmConfig(next);
      message.success('LLM 配置已保存');
      if (next.api_key_configured) {
        try {
          const status = await api.validateNewsLlmConfig();
          setNewsLlmKeyStatus(status);
        } catch (error) {
          message.warning(error instanceof Error ? error.message : 'Key 检测失败');
        }
      } else {
        setNewsLlmKeyStatus({
          provider: next.provider,
          model: next.model,
          api_base_url: next.api_base_url,
          api_key_configured: false,
          ok: false,
          status: 'missing',
          message: 'API Key 未配置',
        });
      }
      await load(true);
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败');
    } finally {
      setLoading(false);
    }
  };

  const validateNewsLlmKey = useCallback(async () => {
    setValidatingKey(true);
    try {
      const status = await api.validateNewsLlmConfig();
      setNewsLlmKeyStatus(status);
      if (status.ok) message.success(status.message);
      else message.warning(status.message);
    } catch (error) {
      message.error(error instanceof Error ? error.message : '检测失败');
    } finally {
      setValidatingKey(false);
    }
  }, []);

  return (
    <>
      <PageHeader
        title="系统设置"
        description="采集开关、运行状态、独立渠道风控与新闻配置"
        extra={<Button icon={<ReloadOutlined />} onClick={() => load(true)}>刷新</Button>}
      />
      <CollectionControlCard onChanged={() => void load(false)} />
      <Alert className="section-gap" type="info" showIcon message="采集控制统一在此设置；其他页面只读取已入库行情。五大指数默认采集 1 分钟 K，同时更新当天日 K；收藏股仅采集收藏后的完整分钟数据，不自动补往日历史。" />
      <SettingsCards settings={settings} />
      <NewsLlmConfigCard
        config={newsLlmConfig}
        keyStatus={newsLlmKeyStatus}
        loading={loading}
        validating={validatingKey}
        onSave={saveNewsLlmConfig}
        onValidate={validateNewsLlmKey}
      />
      <TaskActions loading={loading} disabled={settings?.data_collection_enabled !== true || settings?.collection?.controls?.news !== true} runTask={runTask} />
      <Card title="任务记录" className="table-card section-gap">
        <Table<CollectionJob> rowKey="id" loading={loading} dataSource={jobs} columns={jobColumns} scroll={{ x: 800 }} pagination={{ pageSize: 8 }} />
      </Card>
    </>
  );
}
