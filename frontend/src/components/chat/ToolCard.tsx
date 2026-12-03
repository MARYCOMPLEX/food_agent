import { useEffect, useMemo, useRef, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { kindVars, resolveHue } from '../../lib/kind-color'
import { resolveEffectiveKind } from './turn-activity/TurnIcons'
import { ActivityLabel, type ActivityToolItem, type ToolStatus } from './turn-activity/ActivityLabel'
import { ProjectResultBar, TurnCardHeader } from './turn-activity/TurnSubparts'
import { useToolApprovalPreferences } from './turn-activity/toolApprovalPrefs'

export type { ToolStatus }
export type ToolCall = ActivityToolItem

export interface ActionCardProps {
  tools: ToolCall[]
  isStreaming?: boolean
  onRetry?: (toolId: string, target?: string, runId?: string) => void
  onRegenerate?: () => void
  onApprove?: (toolId: string) => void
  onReject?: (toolId: string, markBlocked?: boolean) => void
}

export interface ToolCardProps {
  tool: ToolCall
  onRetry?: (toolId: string, target?: string, runId?: string) => void
  onApprove?: (toolId: string) => void
  onReject?: (toolId: string, markBlocked?: boolean) => void
}

function cleanPhrase(text: string): string {
  return text.replace(/\.{2,}$/, '').replace(/…+$/, '').trim()
}

/**
 * Lovable 风格无卡片内联回合活动流（TurnCard / ActionStream）：
 * - 上方不包任何白底外框卡片（无 border / drop-shadow 外壳），直接贴合对话画布排布
 * - 头部 `TurnCardHeader`：按当前主工具 `hue` 注入 `--kind` 变量，配 `GlobeFilledIcon` / `ToolsFilledIcon` + 布尔 `chevron`
 * - 展开区：细竖引导线串联 `ActivityLabel × N`（4 态 + `Background task` 独立图标分支 + `scale: 0.88 -> 1` 入场 + `--kind` 实心勾 + `TasksList` + HITL 三档审批 + `ProjectResultBar`）
 * - 默认展开 `running` 回合，跑完自动收起（若用户未手动点开过）
 */
export function ActionCard({
  tools,
  isStreaming = false,
  onRetry,
  onRegenerate,
  onApprove,
  onReject,
}: ActionCardProps) {
  const { setPreference } = useToolApprovalPreferences()

  const pendingAskTool = tools.find(
    (t) =>
      t.approval !== 'never' &&
      t.approvalStatus !== 'blocked' &&
      (t.approval === 'ask' || t.requiresApproval) &&
      t.approvalStatus === 'pending',
  )
  const researchReportCompleted = tools.some(
    (t) => t.id === 'step6' && t.status === 'completed',
  )
  const failedTool = tools.find(
    (t) =>
      t.status === 'failed' && !(researchReportCompleted && t.id === 'step5'),
  )
  const runningTool =
    tools.find((t) => t.status === 'running') ||
    (isStreaming ? tools.find((t) => t.status === 'spawning') : undefined)

  const waitingAsk = Boolean(pendingAskTool)
  const hasFailure = Boolean(failedTool)
  const isActive = Boolean(
    waitingAsk ||
      runningTool ||
      (isStreaming && tools.some((t) => t.status === 'running' || t.status === 'spawning')),
  )

  // 简单布尔控制折叠，默认展开正在运行/待确认/失败项，跑完自动收起（未手动点过时）
  const [open, setOpen] = useState<boolean>(() => isActive || hasFailure)
  const [userToggled, setUserToggled] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const wasActiveRef = useRef<boolean>(isActive)

  useEffect(() => {
    if (waitingAsk || hasFailure) {
      setOpen(true)
      wasActiveRef.current = isActive
      return
    }
    if (isActive) {
      if (!userToggled) setOpen(true)
      wasActiveRef.current = true
      return
    }
    if (wasActiveRef.current && !userToggled) {
      setOpen(false)
    }
    wasActiveRef.current = false
  }, [isActive, waitingAsk, hasFailure, userToggled])

  useEffect(() => {
    if (!isActive) return
    const timer = window.setInterval(() => setNow(Date.now()), 200)
    return () => window.clearInterval(timer)
  }, [isActive])

  const completedCount = useMemo(
    () => tools.filter((t) => t.status === 'completed').length,
    [tools],
  )

  const totalElapsed = useMemo(() => {
    const starts = tools
      .map((t) => t.startedAt)
      .filter((v): v is number => typeof v === 'number')
    if (starts.length === 0) return null
    const minStart = Math.min(...starts)
    const maxEnd = isActive
      ? now
      : Math.max(...tools.map((t) => t.completedAt ?? 0), minStart)
    const sec = (maxEnd - minStart) / 1000
    if (sec < 0.25) return null
    return sec >= 60
      ? `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`
      : `${sec.toFixed(1)}s`
  }, [tools, isActive, now])

  // 决定头部主色 `--kind` 与按类型区分的工具图标组
  const primaryTool =
    pendingAskTool ||
    failedTool ||
    runningTool ||
    tools.find((t) => t.kind === 'xhs' || t.kind === 'web' || t.name === 'web_search') ||
    tools[tools.length - 1]

  const headerHue = primaryTool?.hue || resolveHue(primaryTool?.kind || 'web')

  const distinctTools = useMemo(() => {
    const seen = new Set<string>()
    const list: Array<{ kind: string; name?: string; hue: string }> = []
    for (const t of tools) {
      const effKind = resolveEffectiveKind(t.kind, t.name, t.id)
      if (!seen.has(effKind)) {
        seen.add(effKind)
        list.push({
          kind: effKind,
          name: t.name,
          hue: resolveHue(effKind === 'background' ? 'bash' : effKind),
        })
      }
    }
    return list
  }, [tools])

  const headerTitle = useMemo(() => {
    if (pendingAskTool) {
      return `等待确认：${cleanPhrase(pendingAskTool.label)}`
    }
    if (failedTool) {
      return `执行异常：${cleanPhrase(failedTool.label)}`
    }
    if (runningTool) {
      const p = cleanPhrase(runningTool.label)
      const baseTitle = p.startsWith('正在') ? p : `正在${p}`
      const liveNote =
        typeof runningTool.result === 'string' &&
        runningTool.result.trim() &&
        runningTool.result !== '执行完成'
          ? runningTool.result.trim()
          : ''
      return liveNote ? `${baseTitle} · ${liveNote}` : `${baseTitle}…`
    }
    const hasCtripStep = tools.some((t) => t.id === 'step_ctrip' || t.kind === 'ctrip')
    const hasGeoStep = tools.some((t) => t.id === 'step_geo')
    const hasCorpusStep = tools.some((t) => t.id === 'step_corpus')
    if (hasCtripStep && hasGeoStep) {
      return '已完成餐饮选址、携程酒店口碑与高德通勤测算'
    }
    if (hasCtripStep) {
      return '已完成携程酒店价格年份与真实评价核验'
    }
    if (hasGeoStep) {
      return '已完成高德实时路网与行程时间窗推演'
    }
    if (hasCorpusStep && !tools.some((t) => t.id === 'step2')) {
      return '已基于会话记忆完成候选筛选与分析'
    }
    const isResearchSteps = tools.some((t) => /^step\d+$/.test(t.id))
    if (isResearchSteps) {
      const s2 = typeof tools.find((t) => t.id === 'step2')?.result === 'string'
        ? String(tools.find((t) => t.id === 'step2')!.result)
        : ''
      const s3 = typeof tools.find((t) => t.id === 'step3')?.result === 'string'
        ? String(tools.find((t) => t.id === 'step3')!.result)
        : ''
      if (s2.includes('笔记') && s3 && !s3.includes('0 家')) {
        return `已完成多源探店核验 · ${s2}，${s3}`
      }
      return `已完成多源探店口碑核验`
    }
    if (tools.length === 1 && tools[0]) {
      return tools[0].approval === 'never' || tools[0].approvalStatus === 'blocked'
        ? `已拦截高风险工具：${cleanPhrase(tools[0].label)}`
        : `已执行：${cleanPhrase(tools[0].label)}`
    }
    return `已执行 ${completedCount} 项工具调用`
  }, [pendingAskTool, failedTool, runningTool, tools, completedCount])

  const metaText = useMemo(() => {
    const parts: string[] = []
    if (tools.length > 1) {
      parts.push(isActive ? `${completedCount}/${tools.length}` : `${tools.length} 项`)
    }
    if (totalElapsed) {
      parts.push(totalElapsed)
    }
    return parts.length > 0 ? parts.join(' · ') : null
  }, [tools.length, isActive, completedCount, totalElapsed])

  // 提取回合完成后的横向总结条 (`ProjectResultBar`)
  const resultBarInfo = useMemo(() => {
    if (isActive || hasFailure || tools.length < 2) return null
    const isResearchSteps = tools.some((t) => /^step\d+$/.test(t.id))
    if (isResearchSteps) {
      const metrics = ['step2', 'step3', 'step4']
        .map((id) => tools.find((t) => t.id === id)?.result)
        .filter((r): r is string => typeof r === 'string' && r.length > 0 && r !== '执行完成')
      return metrics.length > 0
        ? { summary: '多源交叉核验就绪', metrics }
        : null
    }
    const blockedCount = tools.filter(
      (t) => t.approval === 'never' || t.approvalStatus === 'blocked',
    ).length
    return {
      summary: `${completedCount} 项完成${blockedCount > 0 ? ` · ${blockedCount} 项拦截` : ''}`,
      metrics: totalElapsed ? [`耗时 ${totalElapsed}`] : [],
    }
  }, [isActive, hasFailure, tools, completedCount, totalElapsed])

  return (
    <div style={kindVars(headerHue)} className="min-w-0">
      <TurnCardHeader
        open={open}
        onToggle={() => {
          setUserToggled(true)
          setOpen((prev) => !prev)
        }}
        onRegenerate={onRegenerate}
        activeKind={primaryTool?.kind || 'web'}
        activeName={primaryTool?.name}
        distinctTools={distinctTools}
        isRunning={isActive && !waitingAsk}
        isWaitingAsk={waitingAsk}
        hasFailure={hasFailure}
        title={headerTitle}
        metaText={metaText}
      />

      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.16, ease: [0.16, 1, 0.3, 1] }}
            className="overflow-hidden"
          >
            {/* 无外框纯内联竖线树：对齐 20px 类型图标瓷砖中心 */}
            <div className="ml-[9.5px] mt-1 pl-3.5 border-l border-line space-y-1.5 py-0.5">
              {tools.map((tool) => (
                <ActivityLabel
                  key={tool.id}
                  tool={tool}
                  onRetryTarget={onRetry}
                  onApprove={onApprove}
                  onAlwaysApprove={(targetTool) => {
                    setPreference({
                      integration_name: targetTool.kind,
                      tool_name: targetTool.name,
                      approval_preference: 'always',
                      config: targetTool.hitlCategory
                        ? { hitl_category: targetTool.hitlCategory }
                        : {},
                    })
                    onApprove?.(targetTool.id)
                  }}
                  onReject={(id) => onReject?.(id, false)}
                  onNeverApprove={(targetTool) => {
                    setPreference({
                      integration_name: targetTool.kind,
                      tool_name: targetTool.name,
                      approval_preference: 'never',
                      config: targetTool.hitlCategory
                        ? { hitl_category: targetTool.hitlCategory }
                        : {},
                    })
                    onReject?.(targetTool.id, true)
                  }}
                />
              ))}

              {resultBarInfo && (
                <ProjectResultBar
                  summary={resultBarInfo.summary}
                  metrics={resultBarInfo.metrics}
                />
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

export function ToolCard({ tool, onRetry, onApprove, onReject }: ToolCardProps) {
  return (
    <ActionCard
      tools={[tool]}
      isStreaming={tool.status === 'running' || tool.status === 'spawning'}
      onRetry={onRetry}
      onApprove={onApprove}
      onReject={onReject}
    />
  )
}
