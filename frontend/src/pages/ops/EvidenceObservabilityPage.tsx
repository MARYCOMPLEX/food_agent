import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Button,
  Card,
  Col,
  Input,
  Row,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
} from 'antd'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  DatabaseOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import type { QueryFamily } from '../../shared/contracts'
import { evidenceObservabilityApi } from '../../features/evidence-observability/api/evidenceApi'
import { useToast } from '../../context/ToastContext'

function formatWatermark(iso?: string): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { hour12: false })
}

export function EvidenceObservabilityPage() {
  const { showToast } = useToast()
  const [loading, setLoading] = useState<boolean>(false)
  const [refreshingId, setRefreshingId] = useState<string | null>(null)
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [families, setFamilies] = useState<QueryFamily[]>([])

  const loadFamilies = useCallback(
    async (notify = false) => {
      setLoading(true)
      try {
        const data = await evidenceObservabilityApi.getQueryFamilies()
        setFamilies(data)
        if (notify) {
          showToast(`已同步 ${data.length} 组真实查询家族与语料统计`, 'success')
        }
      } catch {
        setFamilies([])
      } finally {
        setLoading(false)
      }
    },
    [showToast],
  )

  useEffect(() => {
    void loadFamilies(false)
  }, [loadFamilies])

  const handleTriggerRowRefresh = async (record: QueryFamily) => {
    setRefreshingId(record.family_id)
    try {
      const res = await evidenceObservabilityApi.triggerRefresh(record.family_id)
      if (res.success) {
        const nowIso = new Date().toISOString()
        setFamilies((prev) =>
          prev.map((f) =>
            f.family_id === record.family_id
              ? {
                  ...f,
                  bundle_version: res.newVersion,
                  watermark_updated_at: nowIso,
                }
              : f,
          ),
        )
        showToast(
          `已刷新「${record.family_id}」，当前版本: ${res.newVersion}`,
          'success',
        )
      } else {
        showToast(`刷新「${record.family_id}」未生效`, 'warning')
      }
    } catch {
      showToast('触发刷新请求失败', 'error')
    } finally {
      setRefreshingId(null)
    }
  }

  const kpiMetrics = useMemo(() => {
    const totalCount = families.length
    const totalActive = families.reduce(
      (acc, item) => acc + Math.max(0, Number(item.active_objects_count || 0)),
      0,
    )
    const totalStale = families.reduce(
      (acc, item) => acc + Math.max(0, Number(item.stale_objects_count || 0)),
      0,
    )
    const totalObjects = totalActive + totalStale
    const activeFreshnessPct =
      totalObjects > 0
        ? Number(((totalActive / totalObjects) * 100).toFixed(1))
        : totalCount > 0
          ? 100
          : 0

    const supportedCount = families.filter(
      (f) => Number(f.coverage_rate || 0) > 0 || Number(f.active_objects_count || 0) > 0,
    ).length
    const evidenceSupportedPct =
      totalCount > 0 ? Number(((supportedCount / totalCount) * 100).toFixed(1)) : 0

    const avgCoveragePct =
      totalCount > 0
        ? Number(
            (
              (families.reduce((acc, f) => acc + Number(f.coverage_rate || 0), 0) /
                totalCount) *
              100
            ).toFixed(1),
          )
        : 0

    return {
      totalCount,
      totalActive,
      activeFreshnessPct,
      evidenceSupportedPct,
      avgCoveragePct,
    }
  }, [families])

  const filteredFamilies = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    if (!q) return families
    return families.filter(
      (f) =>
        f.family_id.toLowerCase().includes(q) ||
        f.pattern.toLowerCase().includes(q) ||
        f.bundle_version.toLowerCase().includes(q),
    )
  }, [families, searchQuery])

  const columns = [
    {
      title: '查询家族 (Family ID) / 版本',
      key: 'family_id',
      render: (_: any, record: QueryFamily) => (
        <Space orientation="vertical" size={2}>
          <Typography.Text code strong style={{ fontSize: 13 }}>
            {record.family_id}
          </Typography.Text>
          <Tag color="blue" style={{ fontSize: 11, margin: 0 }}>
            {record.bundle_version}
          </Tag>
        </Space>
      ),
    },
    {
      title: '语料与记忆摘要 (Pattern)',
      dataIndex: 'pattern',
      key: 'pattern',
      render: (val: string) => <span style={{ fontSize: 13 }}>{val}</span>,
    },
    {
      title: '活跃 / 待补全对象',
      key: 'objects',
      render: (_: any, record: QueryFamily) => (
        <Space orientation="vertical" size={2}>
          <Typography.Text strong>{record.active_objects_count} 条活跃对象</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            待刷新/补全: {record.stale_objects_count} 条
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: '时效窗口',
      dataIndex: 'freshness_window_hours',
      key: 'freshness_window_hours',
      render: (hours: number) => (
        <Space size={6}>
          <ClockCircleOutlined style={{ color: '#8c8c8c' }} />
          <span>{hours}h 窗口</span>
        </Space>
      ),
    },
    {
      title: '证据覆盖率',
      dataIndex: 'coverage_rate',
      key: 'coverage_rate',
      render: (rate: number) => {
        const pct = Math.round(Number(rate || 0) * 100)
        return (
          <Typography.Text
            strong
            style={{ color: pct >= 70 ? '#52c41a' : pct >= 40 ? '#fa8c16' : '#8c8c8c' }}
          >
            {pct}%
          </Typography.Text>
        )
      },
    },
    {
      title: '水位更新时间',
      dataIndex: 'watermark_updated_at',
      key: 'watermark_updated_at',
      render: (val: string) => (
        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
          {formatWatermark(val)}
        </Typography.Text>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      render: (_: any, record: QueryFamily) => (
        <Button
          size="small"
          icon={<ReloadOutlined spin={refreshingId === record.family_id} />}
          loading={refreshingId === record.family_id}
          onClick={() => void handleTriggerRowRefresh(record)}
        >
          刷新版本
        </Button>
      ),
    },
  ]

  return (
    <Space orientation="vertical" size="large" style={{ width: '100%' }}>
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
            <DatabaseOutlined style={{ color: '#1677ff', marginRight: 8 }} />
            证据数据质量与语料簇观测
          </Typography.Title>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            实时监控长期记忆池、大众点评权威缓存库与会话情景语料库覆盖率及新鲜度
          </Typography.Text>
        </div>

        <Space wrap size={8}>
          <Input
            placeholder="搜索 Family ID 或语料关键词..."
            prefix={<SearchOutlined />}
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            style={{ width: 250, maxWidth: '100%' }}
            allowClear
          />
          <Button
            icon={<ReloadOutlined spin={loading} />}
            loading={loading}
            onClick={() => void loadFamilies(true)}
          >
            刷新统计
          </Button>
        </Space>
      </div>

      <Row gutter={[12, 12]}>
        <Col span={24} sm={8}>
          <Card>
            <Statistic
              title="查询家族与语料簇总数"
              value={kpiMetrics.totalCount}
              suffix="组"
              prefix={<DatabaseOutlined style={{ color: '#1677ff' }} />}
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, display: 'block', marginTop: 4 }}
            >
              累计纳管活跃评论与记忆对象 {kpiMetrics.totalActive} 条
            </Typography.Text>
          </Card>
        </Col>
        <Col span={24} sm={8}>
          <Card>
            <Statistic
              title="活跃对象新鲜度占比"
              value={kpiMetrics.activeFreshnessPct}
              suffix="%"
              prefix={<CheckCircleOutlined style={{ color: '#52c41a' }} />}
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, display: 'block', marginTop: 4 }}
            >
              基于真实活跃对象与待补全对象动态计算
            </Typography.Text>
          </Card>
        </Col>
        <Col span={24} sm={8}>
          <Card>
            <Statistic
              title="有证据支撑簇占比"
              value={kpiMetrics.evidenceSupportedPct}
              suffix="%"
              prefix={<SafetyCertificateOutlined style={{ color: '#52c41a' }} />}
            />
            <Typography.Text
              type="secondary"
              style={{ fontSize: 11, display: 'block', marginTop: 4 }}
            >
              平均档案覆盖率 {kpiMetrics.avgCoveragePct}% · 敏感字段已脱敏
            </Typography.Text>
          </Card>
        </Col>
      </Row>

      <Card styles={{ body: { padding: '12px 16px' } }}>
        <Table
          dataSource={filteredFamilies}
          columns={columns}
          rowKey="family_id"
          loading={loading}
          pagination={{ pageSize: 12, showTotal: (tot) => `共 ${tot} 组语料簇` }}
          size="middle"
          scroll={{ x: 860 }}
        />
      </Card>
    </Space>
  )
}
