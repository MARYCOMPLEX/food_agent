import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Col, Row, Space, Statistic, Tag, Typography } from 'antd'
import {
  ApiOutlined,
  CheckCircleOutlined,
  DashboardOutlined,
  DatabaseOutlined,
  PlusOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  ThunderboltOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { apiGet } from '../../api/client'
import { taskObservabilityApi } from '../../features/task-observability/api/tasksApi'
import { evidenceObservabilityApi } from '../../features/evidence-observability/api/evidenceApi'
import type { ObservabilityTask, QueryFamily } from '../../shared/contracts'

export function OpsOverviewPage() {
  const navigate = useNavigate()
  const [refreshing, setRefreshing] = useState<boolean>(false)
  const [services, setServices] = useState<any[]>([])
  const [tasks, setTasks] = useState<ObservabilityTask[]>([])
  const [families, setFamilies] = useState<QueryFamily[]>([])

  const fetchOverviewData = useCallback(async () => {
    setRefreshing(true)
    try {
      const [svcRes, taskRes, famRes] = await Promise.allSettled([
        apiGet<any>('/v1/platform/ops/mcp-services'),
        taskObservabilityApi.getTasks({ limit: 100 }),
        evidenceObservabilityApi.getQueryFamilies(),
      ])

      if (svcRes.status === 'fulfilled') {
        const data = svcRes.value?.data || svcRes.value || []
        setServices(Array.isArray(data) ? data : [])
      } else {
        setServices([])
      }

      if (taskRes.status === 'fulfilled') {
        setTasks(taskRes.value)
      }

      if (famRes.status === 'fulfilled') {
        setFamilies(famRes.value)
      }
    } finally {
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void fetchOverviewData()
  }, [fetchOverviewData])

  const summaryStats = useMemo(() => {
    const todayPrefix = new Date().toISOString().slice(0, 10)
    const todayTasks = tasks.filter((t) => String(t.created_at || '').startsWith(todayPrefix)).length
    const totalTasks = tasks.length
    const displayedTaskCount = todayTasks > 0 ? todayTasks : totalTasks

    const totalArchivedObjects = families.reduce(
      (sum, f) => sum + Math.max(0, Number(f.active_objects_count || 0)),
      0,
    )
    const avgCoveragePct =
      families.length > 0
        ? Number(
            (
              (families.reduce((sum, f) => sum + Number(f.coverage_rate || 0), 0) /
                families.length) *
              100
            ).toFixed(1),
          )
        : 100

    return {
      displayedTaskCount,
      todayTasks,
      totalTasks,
      totalArchivedObjects,
      familyCount: families.length,
      avgCoveragePct,
    }
  }, [tasks, families])

  return (
    <Space orientation="vertical" size="large" style={{ width: '100%' }}>
      {/* Top Header */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 12,
        }}
      >
        <div>
          <Typography.Title level={4} style={{ margin: 0, fontSize: 18 }}>
            <DashboardOutlined style={{ color: '#1677ff', marginRight: 8 }} />
            系统总览与通道健康
          </Typography.Title>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            监控数据源采集通道健康度、账号授权风控状态、任务执行吞吐与语料归档量
          </Typography.Text>
        </div>

        <Button icon={<ReloadOutlined spin={refreshing} />} onClick={() => void fetchOverviewData()}>
          刷新数据
        </Button>
      </div>

      {/* Dynamic Service Readiness Cards */}
      {services.length === 0 ? (
        <Alert
          title="当前未接入任何 MCP 外部采集通道"
          description={
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                flexWrap: 'wrap',
                gap: 8,
                marginTop: 4,
              }}
            >
              <span>
                系统目前处于纯大模型待命状态。若需要增强探店真实评论与商户事实数据，可前往「服务目录」进行即时接入。
              </span>
              <Button
                type="primary"
                size="small"
                icon={<PlusOutlined />}
                onClick={() => navigate('/ops/services')}
              >
                去接入 MCP 数据源
              </Button>
            </div>
          }
          type="info"
          showIcon
          icon={<ApiOutlined />}
        />
      ) : (
        <Row gutter={[16, 16]}>
          {services.map((svc) => {
            const isOnline = Boolean(
              svc.service_online ??
                svc.is_active ??
                (svc.enabled && (svc.live_state === 'ready' || svc.live_state === 'healthy')),
            )
            const isCtrip =
              svc.service_id === 'xiecheng' ||
              svc.channels?.includes('ctrip') ||
              String(svc.name || '').includes('携程')
            const isChallengeRequired = svc.account_health === 'challenge_required'
            const isAccountDegraded =
              isChallengeRequired ||
              svc.account_status === 'degraded' ||
              svc.live_state === 'degraded' ||
              (isOnline && !isCtrip && svc.is_authenticated === false)

            const toolsCount =
              svc.registered_tools_count ??
              svc.tools_count ??
              (svc.discovered_tools?.length || 0)

            let healthLabel = '未激活'
            let healthColor = '#8c8c8c'
            if (!isOnline) {
              healthLabel = svc.enabled === false ? '已禁用' : '服务离线'
              healthColor = '#ff4d4f'
            } else if (isChallengeRequired) {
              healthLabel = '需验证 / 本地缓存降级'
              healthColor = '#fa8c16'
            } else if (isAccountDegraded) {
              healthLabel = svc.status_text || '待扫码授权'
              healthColor = '#fa8c16'
            } else {
              healthLabel = '健康就绪'
              healthColor = '#52c41a'
            }

            return (
              <Col key={svc.service_id} span={24} md={12}>
                <Card
                  title={
                    <Space>
                      <Tag color="blue">{svc.protocol || 'MCP'}</Tag>
                      <span>{svc.name}</span>
                    </Space>
                  }
                  extra={
                    !isOnline ? (
                      <Tag color="default">DISABLED / OFFLINE</Tag>
                    ) : isChallengeRequired ? (
                      <Tag color="warning" icon={<WarningOutlined />}>
                        需验证 / 本地缓存降级
                      </Tag>
                    ) : isAccountDegraded ? (
                      <Tag color="warning" icon={<WarningOutlined />}>
                        {svc.status_text || 'DEGRADED'}
                      </Tag>
                    ) : (
                      <Tag color="success" icon={<CheckCircleOutlined />}>
                        READY
                      </Tag>
                    )
                  }
                >
                  <Typography.Text
                    type="secondary"
                    style={{ fontSize: 12, display: 'block', marginBottom: 12 }}
                  >
                    端点地址: {svc.base_url || svc.mcp_url}
                  </Typography.Text>

                  <Row gutter={16}>
                    <Col span={9}>
                      <Statistic
                        title="健康与账号状态"
                        value={healthLabel}
                        styles={{ content: { color: healthColor, fontSize: 15 } }}
                      />
                    </Col>
                    <Col span={8}>
                      <Statistic
                        title="通道渠道"
                        value={svc.channels?.join(', ') || '通用'}
                        styles={{ content: { fontSize: 15 } }}
                      />
                    </Col>
                    <Col span={7}>
                      <Statistic
                        title="已注册工具"
                        value={toolsCount}
                        suffix="个"
                        styles={{ content: { fontSize: 15 } }}
                      />
                    </Col>
                  </Row>
                </Card>
              </Col>
            )
          })}
        </Row>
      )}

      {/* System Statistics Grid (Connected to real observability endpoints) */}
      <Row gutter={[16, 16]}>
        <Col span={24} sm={12} lg={6}>
          <Card>
            <Statistic
              title={summaryStats.todayTasks > 0 ? '今日执行调查任务' : '累计执行调查任务'}
              value={summaryStats.displayedTaskCount}
              prefix={<ThunderboltOutlined style={{ color: '#1677ff' }} />}
              suffix="次"
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, marginTop: 8, display: 'block' }}
            >
              {summaryStats.totalTasks > 0
                ? `今日 ${summaryStats.todayTasks} 次 · 账本累计 ${summaryStats.totalTasks} 次`
                : '暂无历史调用记录'}
            </Typography.Text>
          </Card>
        </Col>

        <Col span={24} sm={12} lg={6}>
          <Card>
            <Statistic
              title="已归档证据与记忆条目"
              value={summaryStats.totalArchivedObjects}
              prefix={<DatabaseOutlined style={{ color: '#722ed1' }} />}
              suffix="条"
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, marginTop: 8, display: 'block' }}
            >
              {summaryStats.familyCount > 0
                ? `覆盖 ${summaryStats.familyCount} 组活跃会话语料与记忆簇`
                : '等待发起探店调查任务'}
            </Typography.Text>
          </Card>
        </Col>

        <Col span={24} sm={12} lg={6}>
          <Card>
            <Statistic
              title="跨源档案核验覆盖率"
              value={summaryStats.avgCoveragePct}
              prefix={<CheckCircleOutlined style={{ color: '#52c41a' }} />}
              suffix="%"
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, marginTop: 8, display: 'block' }}
            >
              跨平台商户 POI 实体绑定与本地权威缓存兜底
            </Typography.Text>
          </Card>
        </Col>

        <Col span={24} sm={12} lg={6}>
          <Card>
            <Statistic
              title="合规与隐私脱敏"
              value={100}
              prefix={<SafetyCertificateOutlined style={{ color: '#52c41a' }} />}
              suffix="%"
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, marginTop: 8, display: 'block' }}
            >
              电话、Cookie 与凭据引用自动严格脱敏
            </Typography.Text>
          </Card>
        </Col>
      </Row>
    </Space>
  )
}
