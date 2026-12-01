import { ReloadOutlined } from '@ant-design/icons';
import { Alert, Button, Card, Form, Input, Modal, Table, message } from 'antd';
import { useCallback, useEffect, useState } from 'react';
import { ApiError, api, PAPER_ADMIN_TOKEN_KEY } from '../api/client';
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
  const [token, setToken] = useState(() => localStorage.getItem(PAPER_ADMIN_TOKEN_KEY) ?? '');
  const [loginOpen, setLoginOpen] = useState(false);
  const [loggingIn, setLoggingIn] = useState(false);

  const adminError = useCallback((error: unknown) => {
    if (error instanceof ApiError && error.status === 401) {
      localStorage.removeItem(PAPER_ADMIN_TOKEN_KEY);
      setToken('');
      setLoginOpen(true);
    }
  }, []);

  const login = async (values: { username: string; password: string }) => {
    setLoggingIn(true);
    try {
      const session = await api.loginPaperAdmin(values);
      localStorage.setItem(PAPER_ADMIN_TOKEN_KEY, session.token);
      setToken(session.token);
      setLoginOpen(false);
    } catch (error) {
      message.error(error instanceof Error ? error.message : '管理员登录失败');
    } finally { setLoggingIn(false); }
  };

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
      if (task === 'news') await api.collectNews(token);
      else await api.simplifyPendingNews(50, token);
      await load(false);
    } catch (error) {
      adminError(error);
      message.error(error instanceof Error ? error.message : 'Request failed');
    } finally { setLoading(false); }
  };

  const saveNewsLlmConfig = async (payload: NewsLlmConfigPayload) => {
    setLoading(true);
    try {
      const next = await api.updateNewsLlmConfig(payload, token);
      setNewsLlmConfig(next);
      message.success('LLM 配置已保存');
      if (next.api_key_configured) {
        try {
          const status = await api.validateNewsLlmConfig(token);
          setNewsLlmKeyStatus(status);
        } catch (error) {
          adminError(error);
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
      adminError(error);
      message.error(error instanceof Error ? error.message : '保存失败');
    } finally {
      setLoading(false);
    }
  };

  const validateNewsLlmKey = useCallback(async () => {
    setValidatingKey(true);
    try {
      const status = await api.validateNewsLlmConfig(token);
      setNewsLlmKeyStatus(status);
      if (status.ok) message.success(status.message);
      else message.warning(status.message);
    } catch (error) {
      adminError(error);
      message.error(error instanceof Error ? error.message : '检测失败');
    } finally {
      setValidatingKey(false);
    }
  }, [adminError, token]);

  return (
    <>
      <PageHeader
        title="系统设置"
        description="采集开关、运行状态、独立渠道风控与新闻配置"
        extra={<Button icon={<ReloadOutlined />} onClick={() => load(true)}>刷新</Button>}
      />
      {!token && <Alert className="section-gap" type="info" showIcon message="使用管理员账号登录后可修改采集和新闻配置。"
        action={<Button onClick={() => setLoginOpen(true)}>管理员登录</Button>} />}
      {loginOpen && <Modal title="管理员登录" open onCancel={() => setLoginOpen(false)} footer={null}>
        <Form layout="vertical" onFinish={login}>
          <Form.Item name="username" label="账号" rules={[{ required: true }]}><Input autoComplete="username" /></Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true }]}><Input.Password autoComplete="current-password" /></Form.Item>
          <Button type="primary" htmlType="submit" loading={loggingIn}>登录</Button>
        </Form>
      </Modal>}
      <CollectionControlCard token={token} onAdminError={adminError} onChanged={() => void load(false)} />
      <Alert className="section-gap" type="info" showIcon message="加入全局自选后，补采最多 500 根已收盘日 K 和最近一个交易日的分钟 K。分钟 K 随交易时段更新，日 K 收盘后更新。" />
      <SettingsCards settings={settings} />
      <NewsLlmConfigCard
        config={newsLlmConfig}
        keyStatus={newsLlmKeyStatus}
        loading={loading}
        validating={validatingKey}
        readOnly={!token}
        onSave={saveNewsLlmConfig}
        onValidate={validateNewsLlmKey}
      />
      <TaskActions loading={loading} disabled={!token || settings?.data_collection_enabled !== true || settings?.collection?.controls?.news !== true} runTask={runTask} />
      <Card title="任务记录" className="table-card section-gap">
        <Table<CollectionJob> rowKey="id" loading={loading} dataSource={jobs} columns={jobColumns} scroll={{ x: 800 }} pagination={{ pageSize: 8 }} />
      </Card>
    </>
  );
}
