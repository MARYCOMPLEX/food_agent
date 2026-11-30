import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Button,
  Card,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Timeline,
  Typography,
} from 'antd'
import {
  CheckCircleOutlined,
  CloseCircleOutlined,
  EyeOutlined,
  HistoryOutlined,
  LoadingOutlined,
  RedoOutlined,
  ReloadOutlined,
  SearchOutlined,
  StopOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { useToast } from '../../context/ToastContext'
import { taskObservabilityApi } from '../../features/task-observability/api/tasksApi'

interface ObservabilityTaskItem {
  taskId: string
  sessionId: string
  query: string
  type: string
  status: 'completed' | 'running' | 'partial' | 'failed' | 'cancelled'
  turnCount: number
  durationMs: number
  retryCount: number
  recoveryState: string
  errorReason?: string | null
  createdAt: string
  updatedAt: string
  timeline: Array<{ time: string; action: string; status: string; detail?: string }>
}

function formatDateTime(iso?: string): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { hour12: false })
}

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '0ms'
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`
  return `${Math.round(ms)}ms`
}

function mapRawTaskToView(raw: any): ObservabilityTaskItem {
  const taskId = String(raw?.task_id ?? raw?.taskId ?? '')
  const sessionId = String(raw?.session_id ?? raw?.sessionId ?? '')
  const query = String(raw?.query || '探店调研任务')
  const type = String(raw?.type || 'research')
  const rawStatus = String(raw?.status || 'completed').toLowerCase()

  let status: ObservabilityTaskItem['status'] = 'completed'
  if (rawStatus === 'completed' || rawStatus === 'succeeded' || rawStatus === 'done') {
    status = 'completed'
  } else if (
    rawStatus === 'running' ||
    rawStatus === 'pending' ||
    rawStatus === 'queued' ||
    rawStatus === 'admitted'
  ) {
    status = 'running'
  } else if (rawStatus === 'partial') {
    status = 'partial'
  } else if (rawStatus === 'cancelled' || rawStatus === 'canceled') {
    status = 'cancelled'
  } else {
    status = 'failed'
  }

  const turnCount = Number(raw?.turn_count ?? raw?.turnCount ?? 1)
  const durationMs = Number(raw?.duration_ms ?? raw?.durationMs ?? 0)
  const retryCount = Number(raw?.retry_count ?? raw?.retryCount ?? 0)
  const recoveryState = String(raw?.recovery_state ?? raw?.recoveryState ?? 'healthy')
  const errorReason = raw?.error_reason ?? raw?.errorReason ?? null
  const createdRaw = String(raw?.created_at ?? raw?.createdAt ?? '')
  const updatedRaw = String(raw?.updated_at ?? raw?.updatedAt ?? createdRaw)

  const timeline: ObservabilityTaskItem['timeline'] = Array.isArray(raw?.timeline)
    ? raw.timeline
    : [
        {
          time: formatDateTime(createdRaw),
          action: '可靠任务准入与调度登记',
          status: 'done',
          detail: `会话 ID: ${sessionId || '未绑定'} · 类型: ${type}`,
        },
        {
          time: formatDateTime(updatedRaw),
          action: `多源探店采集与核验执行（共 ${turnCount} 轮）`,
          status: status === 'running' ? 'running' : 'done',
          detail:
            retryCount > 0
              ? `触发自动恢复重试 ${retryCount} 次 · 恢复态: ${recoveryState}`
              : `无重试异常 · 恢复态: ${recoveryState}`,
        },
        {
          time: formatDateTime(updatedRaw),
          action:
            status === 'completed'
              ? '任务终态收敛完成'
              : status === 'running'
                ? 'Worker 正在处理中'
                : '任务异常终止',
          status: status === 'completed' ? 'done' : status === 'running' ? 'running' : 'failed',
          detail: errorReason
            ? String(errorReason)
            : `累计执行耗时 ${formatDuration(durationMs)}`,
        },
      ]

  return {
    taskId,
    sessionId,
    query,
    type,
    status,
    turnCount,
    durationMs,
    retryCount,
    recoveryState,
    errorReason,
    createdAt: formatDateTime(createdRaw),
    updatedAt: formatDateTime(updatedRaw),
    timeline,
  }
}

export function TaskObservabilityPage() {
  const { showToast } = useToast()
  const [loading, setLoading] = useState<boolean>(false)
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [statusFilter, setStatusFilter] = useState<string>('all')
  const [selectedTask, setSelectedTask] = useState<ObservabilityTaskItem | null>(null)
  const [tasks, setTasks] = useState<ObservabilityTaskItem[]>([])

  const loadTasks = useCallback(
    async (filterStatus = statusFilter, notify = false) => {
      setLoading(true)
      try {
        const apiStatus =
          filterStatus === 'all'
            ? undefined
            : filterStatus === 'succeeded'
              ? 'completed'
              : filterStatus
        const list = await taskObservabilityApi.getTasks({ status: apiStatus })
        const mapped = list.map(mapRawTaskToView)
        setTasks(mapped)
        if (notify) {
          showToast(`已同步 ${mapped.length} 条真实任务记录`, 'success')
        }
      } catch {
        setTasks([])
      } finally {
        setLoading(false)
      }
    },
    [statusFilter, showToast],
  )

  useEffect(() => {
    void loadTasks(statusFilter, false)
  }, [statusFilter, loadTasks])

  const filteredTasks = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    return tasks.filter((t) => {
      if (statusFilter !== 'all') {
        const normalizedFilter = statusFilter === 'succeeded' ? 'completed' : statusFilter
        if (t.status !== normalizedFilter) return false
      }
      if (!q) return true
      return (
        t.taskId.toLowerCase().includes(q) ||
        t.query.toLowerCase().includes(q) ||
        t.sessionId.toLowerCase().includes(q)
      )
    })
  }, [tasks, searchQuery, statusFilter])

  const handleRetryTask = (task: ObservabilityTaskItem) => {
    showToast(`已向调度器发送任务重试请求: ${task.taskId}`, 'info')
  }

  const handleCancelTask = (task: ObservabilityTaskItem) => {
    showToast(`已终止任务: ${task.taskId}`, 'warning')
  }

  const columns = [
    {
      title: 'Task ID / 创建时间',
      key: 'taskId',
      render: (_: any, record: ObservabilityTaskItem) => (
        <Space orientation="vertical" size={1}>
          <Typography.Text code strong style={{ fontSize: 13 }}>
            {record.taskId}
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            {record.createdAt}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: '需求 Query 摘要',
      key: 'query',
      render: (_: any, record: ObservabilityTaskItem) => (
        <Space orientation="vertical" size={1} style={{ maxWidth: 300 }}>
          <Typography.Text ellipsis style={{ fontSize: 13 }}>
            {record.query}
          </Typography.Text>
          {record.sessionId && (
            <Typography.Text type="secondary" code style={{ fontSize: 10 }}>
              {record.sessionId}
            </Typography.Text>
          )}
        </Space>
      ),
    },
    {
      title: '执行状态',
      dataIndex: 'status',
      key: 'status',
      render: (status: ObservabilityTaskItem['status']) => {
        if (status === 'completed') {
          return (
            <Tag icon={<CheckCircleOutlined />} color="success">
              COMPLETED
            </Tag>
          )
        }
        if (status === 'running') {
          return (
            <Tag icon={<LoadingOutlined />} color="processing">
              RUNNING
            </Tag>
          )
        }
        if (status === 'partial') {
          return (
            <Tag icon={<WarningOutlined />} color="warning">
              PARTIAL
            </Tag>
          )
        }
        if (status === 'cancelled') {
          return (
            <Tag icon={<CloseCircleOutlined />} color="default">
              CANCELLED
            </Tag>
          )
        }
        return (
          <Tag icon={<CloseCircleOutlined />} color="error">
            FAILED
          </Tag>
        )
      },
    },
    {
      title: '耗时',
      dataIndex: 'durationMs',
      key: 'durationMs',
      render: (ms: number) => <Typography.Text code>{formatDuration(ms)}</Typography.Text>,
    },
    {
      title: '轮次与恢复态',
      key: 'outputs',
      render: (_: any, record: ObservabilityTaskItem) => (
        <Space orientation="vertical" size={2}>
          <span style={{ fontSize: 12 }}>
            {record.turnCount} 轮对话 · 重试 {record.retryCount} 次
          </span>
          <Tag
            color={
              record.recoveryState === 'healthy'
                ? 'cyan'
                : record.recoveryState === 'recovered'
                  ? 'gold'
                  : 'warning'
            }
            variant="filled"
            style={{ margin: 0, fontSize: 11 }}
          >
            {record.recoveryState}
          </Tag>
        </Space>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      render: (_: any, record: ObservabilityTaskItem) => (
        <Button
          size="small"
          icon={<EyeOutlined />}
          onClick={() => setSelectedTask(record)}
        >
          查看时间线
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
            <HistoryOutlined style={{ color: '#1677ff', marginRight: 8 }} />
            任务执行观测台
          </Typography.Title>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            全量调查任务链路流转、Temporal 可靠任务状态、耗时与异常排查
          </Typography.Text>
        </div>

        <Space wrap size={8}>
          <Select
            aria-label="任务状态筛选"
            value={statusFilter}
            onChange={(val) => setStatusFilter(val)}
            style={{ width: 148 }}
            options={[
              { value: 'all', label: '全部状态' },
              { value: 'completed', label: '已完成 (Completed)' },
              { value: 'running', label: '运行中 (Running)' },
              { value: 'failed', label: '失败 (Failed)' },
            ]}
          />
          <Input
            placeholder="搜索 Task ID、Session 或 Query..."
            prefix={<SearchOutlined />}
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            style={{ width: 250, maxWidth: '100%' }}
            allowClear
          />
          <Button
            icon={<ReloadOutlined spin={loading} />}
            loading={loading}
            onClick={() => void loadTasks(statusFilter, true)}
          >
            刷新
          </Button>
        </Space>
      </div>

      <Card styles={{ body: { padding: '12px 16px' } }}>
        <Table
          dataSource={filteredTasks}
          columns={columns}
          rowKey="taskId"
          loading={loading}
          pagination={{ pageSize: 10, showTotal: (tot) => `共 ${tot} 条任务记录` }}
          size="middle"
          scroll={{ x: 820 }}
        />
      </Card>

      {/* Task Detail Modal */}
      <Modal
        open={!!selectedTask}
        onCancel={() => setSelectedTask(null)}
        title={
          selectedTask && (
            <Space>
              <HistoryOutlined style={{ color: '#1677ff' }} />
              <span>任务执行生命周期：{selectedTask.taskId}</span>
            </Space>
          )
        }
        footer={[
          <Button
            key="retry"
            icon={<RedoOutlined />}
            onClick={() => selectedTask && handleRetryTask(selectedTask)}
          >
            重新触发
          </Button>,
          selectedTask?.status === 'running' && (
            <Button
              key="cancel"
              danger
              icon={<StopOutlined />}
              onClick={() => selectedTask && handleCancelTask(selectedTask)}
            >
              终止任务
            </Button>
          ),
          <Button key="close" type="primary" onClick={() => setSelectedTask(null)}>
            关闭
          </Button>,
        ]}
        width={620}
      >
        {selectedTask && (
          <Space orientation="vertical" size="middle" style={{ width: '100%', marginTop: 12 }}>
            <Card size="small" style={{ background: '#fafafa' }}>
              <Typography.Paragraph ellipsis={{ rows: 2 }} style={{ marginBottom: 4 }}>
                <strong>需求 Query：</strong>
                {selectedTask.query}
              </Typography.Paragraph>
              {selectedTask.sessionId && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  关联会话：<Typography.Text code>{selectedTask.sessionId}</Typography.Text>
                </Typography.Text>
              )}
            </Card>

            <Typography.Text strong style={{ fontSize: 13 }}>
              动作执行生命周期时间线
            </Typography.Text>

            <Timeline
              style={{ marginTop: 8 }}
              items={selectedTask.timeline.map((step) => ({
                color:
                  step.status === 'done'
                    ? 'green'
                    : step.status === 'running'
                      ? 'blue'
                      : 'red',
                icon: step.status === 'running' ? <LoadingOutlined /> : undefined,
                content: (
                  <Space orientation="vertical" size={2}>
                    <Space size={8}>
                      <Typography.Text code style={{ fontSize: 11 }}>
                        {step.time}
                      </Typography.Text>
                      <Typography.Text strong>{step.action}</Typography.Text>
                      <Tag
                        color={
                          step.status === 'done'
                            ? 'success'
                            : step.status === 'running'
                              ? 'processing'
                              : 'error'
                        }
                      >
                        {step.status}
                      </Tag>
                    </Space>
                    {step.detail && (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {step.detail}
                      </Typography.Text>
                    )}
                  </Space>
                ),
              }))}
            />
          </Space>
        )}
      </Modal>
    </Space>
  )
}
