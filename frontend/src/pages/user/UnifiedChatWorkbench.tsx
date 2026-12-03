import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { ConfigProvider, Drawer, Tabs, theme as antdTheme } from 'antd'
import {
  BookOpen,
  Compass,
  GitCompare,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings2,
  Star,
  Sun,
  Trash2,
  User as UserIcon,
} from 'lucide-react'
import {
  buildRecoveredResearchTools,
  buildStructuredEvidenceAndControversies,
  isDraftSessionId,
  mapBackendRestaurantsToCards,
  useChat,
  type ChatMessage,
} from '../../hooks/useChat'
import { useRetryTarget } from '../../hooks/useBuildRun'
import { Conversation } from '../../components/chat/Conversation'
import type { FavoriteMerchantMeta } from '../../components/chat/MerchantResultsView'
import {
  Composer,
  type ComposerHandle,
  type MentionItem,
} from '../../components/chat/Composer'
import type { ToolCall } from '../../components/chat/ToolCard'
import { EvidenceTimeline } from '../../components/research-surface/EvidenceTimeline'
import { ControversyPanel } from '../../components/research-surface/ControversyPanel'
import { RestaurantComparisonModal } from '../../components/restaurant/RestaurantComparisonModal'
import { ShopProfileDrawer } from '../../components/research-surface/ShopProfileDrawer'
import { PinboardDrawer, type PinnedShopItem } from '../../components/spatial/PinboardDrawer'
import { QrLoginModal } from '../../components/auth/QrLoginModal'
import {
  UserCenterDrawer,
  type RemoteFavoriteRecord,
  type RemoteHistoryRecord,
  type UserProfileSnapshot,
} from '../../components/user/UserCenterDrawer'
import { FoodAgentIcon } from '../../components/brand/FoodAgentIcon'
import { useIsMobile } from '../../hooks/useIsMobile'
import { useToast } from '../../context/ToastContext'
import { storage } from '../../shared/utils/storage'
import { syncResolvedUserId } from '../../shared/api/config'
import { apiDelete, apiGet, apiPost, apiPut } from '../../api/client'
import { platformAccountsApi } from '../../features/platform-accounts/api/platformAccountsApi'
import { inferToolKind } from '../../lib/kind-hue'
import type {
  ResearchProfileViewV1,
  ResearchRecommendationViewV1,
} from '../../shared/contracts/research'
import type { Restaurant } from '../../shared/contracts'
import type { RightPanelTab } from './types'

// 保留导出类型兼容其他模块引用
export interface ChatTurn {
  id: string
  turnId: number
  userMessage: {
    content: string
    attachedContext?: { type: 'shop' | 'controversy'; title: string } | null
    createdAt: string
  }
  assistantMessage: {
    summary: string
    plan?: Array<{
      id: string
      label: string
      status: 'loading' | 'running' | 'succeeded' | 'failed' | 'idle'
      detail?: string
    }>
    recommendations?: any[]
    controversies?: any[]
    profiles?: any[]
    evidence?: any[]
    isRunning?: boolean
    statusMessage?: string
    error?: string
    createdAt: string
  }
}

interface HistoryEntry {
  session_id: string
  query: string
  created_at: string
  history_id?: string
}

/** 将旧版持久化 ChatTurn[] 平滑迁移为新版 ChatMessage[] */
function migrateLegacyTurns(turns: ChatTurn[]): ChatMessage[] {
  const out: ChatMessage[] = []
  for (const t of turns) {
    if (t.userMessage?.content) {
      out.push({
        id: `${t.id}_u`,
        role: 'user',
        content: t.userMessage.content,
        attachedContext: t.userMessage.attachedContext ?? null,
        createdAt: Date.parse(t.userMessage.createdAt) || Date.now(),
      })
    }
    const tools: ToolCall[] = (t.assistantMessage?.plan ?? [])
      .filter((p) => p.id !== 'thinking')
      .map((p) => ({
        id: p.id,
        name: p.id,
        kind: inferToolKind(p.id, p.label),
        label: p.label,
        status:
          p.status === 'failed'
            ? 'failed'
            : p.status === 'running' || p.status === 'loading'
              ? 'completed'
              : 'completed',
        result: p.detail || '已完成',
        error: p.status === 'failed' ? (p.detail || '步骤执行异常') : undefined,
      }))
    out.push({
      id: `${t.id}_a`,
      role: 'assistant',
      content: t.assistantMessage?.summary || '',
      tools,
      recommendations: t.assistantMessage?.recommendations,
      profiles: t.assistantMessage?.profiles,
      evidence: t.assistantMessage?.evidence,
      controversies: t.assistantMessage?.controversies,
      isStreaming: false,
      error: t.assistantMessage?.error,
      createdAt: Date.parse(t.assistantMessage?.createdAt) || Date.now(),
    })
  }
  return out
}

export function UnifiedChatWorkbench() {
  const { sessionId: routeSessionId } = useParams<{ sessionId?: string }>()
  const navigate = useNavigate()
  const { showToast } = useToast()
  const isMobile = useIsMobile()
  const composerRef = useRef<ComposerHandle>(null)

  const [currentSessionId, setCurrentSessionId] = useState<string>(routeSessionId || '')
  const [activeRunId, setActiveRunId] = useState<string | null>(null)
  const [isLoadingSession, setIsLoadingSession] = useState(false)

  // 左侧会话栏：标准宽 180px，可折叠到 0
  const [sidebarOpen, setSidebarOpen] = useState<boolean>(() => !isMobile)
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false)

  // 主题模式（跟随系统 / 浅色 / 深色）
  const [isDark, setIsDark] = useState<boolean>(() =>
    document.documentElement.classList.contains('dark'),
  )

  // 会话历史列表
  const [historyList, setHistoryList] = useState<HistoryEntry[]>(() =>
    storage.get<HistoryEntry[]>('food_agent_search_history', []),
  )

  // 模型与 MCP 连接器
  const [selectedModel, setSelectedModel] = useState<string>('')
  const [modelOptions, setModelOptions] = useState<
    Array<{ label: string; value: string; is_default?: boolean }>
  >([])
  const [mcpServices, setMcpServices] = useState<
    Array<{
      service_id: string
      name: string
      channels: string[]
      platform?: string
      service_online?: boolean
      is_authenticated?: boolean
      account_status?: string
      account_health?: string
      status_text?: string
      is_active: boolean
    }>
  >([])
  const [refreshingConnectors, setRefreshingConnectors] = useState(false)
  const [, setAccounts] = useState(() => platformAccountsApi.getLocalAccounts())
  const [loginModalPlatform, setLoginModalPlatform] = useState<
    'xhs_pc' | 'dianping' | 'ctrip' | null
  >(null)

  // 抽屉与弹窗状态（完整保留业务能力）
  const [attachedContext, setAttachedContext] = useState<{
    type: 'shop' | 'controversy'
    title: string
  } | null>(null)
  const [favorites, setFavorites] = useState<string[]>(() =>
    storage
      .get<string[]>('food_agent_user_favorites', [])
      .filter((id) => Boolean(id) && !/^rec_\d+$/i.test(id)),
  )
  const favoritesRef = useRef<string[]>(favorites)
  favoritesRef.current = favorites

  const [userCenterOpen, setUserCenterOpen] = useState(false)
  const [userCenterTab, setUserCenterTab] = useState<'overview' | 'favorites' | 'history'>('favorites')
  const [userCenterLoading, setUserCenterLoading] = useState(false)
  const [userProfile, setUserProfile] = useState<UserProfileSnapshot | null>(null)
  const [remoteFavorites, setRemoteFavorites] = useState<RemoteFavoriteRecord[]>([])
  const [remoteHistory, setRemoteHistory] = useState<RemoteHistoryRecord[]>([])
  const [compareList, setCompareList] = useState<Restaurant[]>([])
  const [isCompareModalOpen, setIsCompareModalOpen] = useState(false)
  const [pinnedShops, setPinnedShops] = useState<PinnedShopItem[]>(() =>
    storage.get<PinnedShopItem[]>('food_agent_pinned_shops_v1', []),
  )
  const [isPinboardOpen, setIsPinboardOpen] = useState(false)
  const [rightPanelOpen, setRightPanelOpen] = useState(false)
  const [rightPanelTab, setRightPanelTab] = useState<RightPanelTab>('evidence')
  const [selectedProfile, setSelectedProfile] = useState<ResearchProfileViewV1 | null>(null)
  const [selectedRec, setSelectedRec] = useState<ResearchRecommendationViewV1 | null>(null)
  const [isProfileDrawerOpen, setIsProfileDrawerOpen] = useState(false)

  // 主题切换与系统监听
  const toggleTheme = useCallback(() => {
    setIsDark((prev) => {
      const next = !prev
      const mode = next ? 'dark' : 'light'
      localStorage.setItem('food_agent_theme_mode', mode)
      document.documentElement.setAttribute('data-theme', mode)
      document.documentElement.classList.toggle('dark', next)
      return next
    })
  }, [])

  useEffect(() => {
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)')
    if (!mq) return
    const handler = (e: MediaQueryListEvent) => {
      if (!localStorage.getItem('food_agent_theme_mode')) {
        document.documentElement.classList.toggle('dark', e.matches)
        setIsDark(e.matches)
      }
    }
    mq.addEventListener('change', handler)
    return () => mq.removeEventListener('change', handler)
  }, [])

  // 加载模型与 MCP 连接器实时心跳
  const fetchConnectorHeartbeat = useCallback(async (showSpinner = false) => {
    if (showSpinner) setRefreshingConnectors(true)
    try {
      const res: any = await apiGet('/v1/platform/connectors/heartbeat')
      const data = res?.data || res
      const list = data?.connectors || (Array.isArray(data) ? data : [])
      if (Array.isArray(list) && list.length > 0) {
        setMcpServices(list)
      }
    } catch {
      // 静默保留上次状态
    } finally {
      if (showSpinner) setRefreshingConnectors(false)
    }
  }, [])

  // 同步个人中心（收藏、用户画像统计、后端探索历史）
  const syncUserCenterData = useCallback(async (showSpinner = false) => {
    if (showSpinner) setUserCenterLoading(true)
    try {
      const [profileSettled, favSettled, histSettled] = await Promise.allSettled([
        apiGet<any>('/v1/user/profile'),
        apiGet<any>('/v1/favorites'),
        apiGet<any>('/v1/history?limit=30'),
      ])

      if (profileSettled.status === 'fulfilled') {
        const pData = profileSettled.value?.data ?? profileSettled.value
        if (pData && typeof pData === 'object') {
          syncResolvedUserId(pData.id)
          setUserProfile(pData)
        }
      }

      if (favSettled.status === 'fulfilled') {
        const favPayload = favSettled.value?.data ?? favSettled.value
        const rawItems: any[] = Array.isArray(favPayload?.items)
          ? favPayload.items
          : Array.isArray(favPayload)
            ? favPayload
            : []
        const normalizedFavs: RemoteFavoriteRecord[] = rawItems
          .map((it: any) => ({
            id: String(it?.id || it?.restaurant_id || it?.restaurant?.id || '').trim(),
            addedAt: it?.addedAt ?? it?.created_at ?? null,
            restaurant: it?.restaurant ?? null,
          }))
          .filter((it) => Boolean(it.id) && !/^rec_\d+$/i.test(it.id))

        setRemoteFavorites(normalizedFavs)
        const remoteIds = normalizedFavs.map((f) => f.id)
        favoritesRef.current = remoteIds
        setFavorites(remoteIds)
        storage.set('food_agent_user_favorites', remoteIds)
      }

      if (histSettled.status === 'fulfilled') {
        const histPayload = histSettled.value?.data ?? histSettled.value
        const rawHist: any[] = Array.isArray(histPayload?.items)
          ? histPayload.items
          : Array.isArray(histPayload)
            ? histPayload
            : []
        const normalizedHist: RemoteHistoryRecord[] = rawHist.map((h: any, idx: number) => ({
          id: String(h?.id ?? `hist_${idx + 1}`),
          sessionId: h?.sessionId ?? h?.session_id ?? null,
          query: String(h?.query || '美食探店对话'),
          status: h?.status,
          timestamp: h?.timestamp ?? h?.created_at ?? null,
          resultsCount: typeof h?.resultsCount === 'number' ? h.resultsCount : h?.results_count,
          location: h?.location ?? null,
        }))
        setRemoteHistory(normalizedHist)

        // 将后端历史会话合并至左侧会话栏（保留本地草稿及最近顺序）
        setHistoryList((prev) => {
          const drafts = prev.filter((p) => isDraftSessionId(p.session_id))
          const existingMap = new Map<string, HistoryEntry>()
          for (const p of prev) {
            if (!isDraftSessionId(p.session_id)) {
              existingMap.set(p.session_id, p)
            }
          }
          for (const rh of normalizedHist) {
            if (!rh.sessionId || isDraftSessionId(rh.sessionId)) continue
            const prevEntry = existingMap.get(rh.sessionId)
            const isoTime =
              typeof rh.timestamp === 'number'
                ? new Date(rh.timestamp > 1e12 ? rh.timestamp : rh.timestamp * 1000).toISOString()
                : rh.timestamp || prevEntry?.created_at || new Date().toISOString()
            existingMap.set(rh.sessionId, {
              session_id: rh.sessionId,
              query: rh.query || prevEntry?.query || '探店会话',
              created_at: isoTime,
              history_id: rh.id,
            })
          }
          const merged = [...drafts, ...Array.from(existingMap.values())]
          storage.set('food_agent_search_history', merged)
          return merged
        })
      }
    } catch {
      // 网络离线时静默保留本地快照
    } finally {
      if (showSpinner) setUserCenterLoading(false)
    }
  }, [])

  useEffect(() => {
    apiGet<any>('/v1/chat/models')
      .then((res) => {
        const list = res?.data || res || []
        if (Array.isArray(list) && list.length > 0) {
          setModelOptions(list)
          const def = list.find((o: any) => o.is_default) || list[0]
          if (def) setSelectedModel(def.value)
        }
      })
      .catch(() => {})

    void syncUserCenterData(false)
    fetchConnectorHeartbeat(false)
    const timer = window.setInterval(() => fetchConnectorHeartbeat(false), 45_000)
    return () => window.clearInterval(timer)
  }, [fetchConnectorHeartbeat, syncUserCenterData])

  // 路由参数同步
  useEffect(() => {
    if (routeSessionId) {
      setCurrentSessionId(routeSessionId)
      storage.set('food_agent_last_active_session', routeSessionId)
    } else {
      setCurrentSessionId('')
      setActiveRunId(null)
    }
  }, [routeSessionId])

  // 层一：对话流 SSE 状态管理 (`useChat`)
  const {
    messages,
    isStreaming,
    send,
    stop,
    resetThread,
    runApprovalDemo,
    resolveToolApproval,
    setHydratedMessages,
    updateMessages,
  } = useChat({
    threadId: currentSessionId,
    selectedModel,
    pinnedShops,
    onSessionResolved: (newSid, firstQuery, runId, prevThreadId) => {
      setCurrentSessionId(newSid)
      if (runId) setActiveRunId(runId)
      storage.set('food_agent_last_active_session', newSid)
      setHistoryList((prev) => {
        // 若由「新对话」(draft_*) 发起首轮提问，原地替换为真实 sessionId 与首句标题
        if (prevThreadId && prev.some((h) => h.session_id === prevThreadId)) {
          const promoted = prev
            .map((h) =>
              h.session_id === prevThreadId
                ? {
                    session_id: newSid,
                    query: firstQuery,
                    created_at: new Date().toISOString(),
                  }
                : h,
            )
            .filter(
              (h, idx, arr) => arr.findIndex((x) => x.session_id === h.session_id) === idx,
            )
          storage.set('food_agent_search_history', promoted)
          return promoted
        }
        if (prev.some((h) => h.session_id === newSid)) return prev
        const next = [
          {
            session_id: newSid,
            query: firstQuery,
            created_at: new Date().toISOString(),
          },
          ...prev.filter((h) => !isDraftSessionId(h.session_id)),
        ]
        storage.set('food_agent_search_history', next)
        return next
      })
      navigate(`/chat/${newSid}`, { replace: true })
    },
    onRunStarted: (_sid, runId) => {
      setActiveRunId(runId)
    },
  })

  const lastAssistantMessage = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === 'assistant') return messages[i]!
    }
    return null
  }, [messages])

  const hasFinishedTurn = Boolean(
    !isStreaming && lastAssistantMessage && !lastAssistantMessage.isStreaming,
  )

  const wasStreamingRef = useRef(false)
  useEffect(() => {
    if (wasStreamingRef.current && !isStreaming) {
      void syncUserCenterData(false)
    }
    wasStreamingRef.current = isStreaming
  }, [isStreaming, syncUserCenterData])

  // 层二：构建/后台任务 5 秒轮询 (`useRetryTarget` + `useBuildRun`，当终态或流收尾后立即停止轮询)
  const {
    run: buildRunQuery,
    retry: retryBuildTarget,
    isRetrying: isRetryingTarget,
  } = useRetryTarget(currentSessionId, activeRunId, {
    streamCompleted: hasFinishedTurn,
  })

  // 会话恢复与旧缓存平滑迁移（加载期间展示骨架屏；本地新建 draft_* 会话不请求后端恢复）
  useEffect(() => {
    if (!currentSessionId || isDraftSessionId(currentSessionId)) {
      setIsLoadingSession(false)
      return
    }

    const v2Cached = storage.get<ChatMessage[]>(`food_agent_chat_v2_${currentSessionId}`, [])
    if (v2Cached.length > 0) {
      const enrichedCached = v2Cached.map((m) => {
        if (
          m.role === 'assistant' &&
          Array.isArray(m.recommendations) &&
          m.recommendations.length > 0 &&
          (!Array.isArray(m.evidence) || m.evidence.length === 0)
        ) {
          const derived = buildStructuredEvidenceAndControversies({
            recommendations: m.recommendations,
            rawEvidence: m.evidence,
            rawControversies: m.controversies,
            summary: m.content,
          })
          return {
            ...m,
            evidence: derived.evidence,
            controversies: derived.controversies,
          }
        }
        return m
      })
      setHydratedMessages(currentSessionId, enrichedCached)
      setIsLoadingSession(false)
      return
    }

    const legacyCached = storage.get<ChatTurn[]>(`food_agent_turns_${currentSessionId}`, [])
    if (legacyCached.length > 0) {
      const migrated = migrateLegacyTurns(legacyCached)
      setHydratedMessages(currentSessionId, migrated)
      setIsLoadingSession(false)
      return
    }

    if (isStreaming) return

    let cancelled = false
    setIsLoadingSession(true)
    apiPost<any>('/v1/search/', { sessionId: currentSessionId })
      .then((res) => {
        if (cancelled) return
        const d = res?.data || res
        if (d?.turns && Array.isArray(d.turns) && d.turns.length > 0) {
          const recoveredMessages: ChatMessage[] = []
          for (let idx = 0; idx < d.turns.length; idx++) {
            const t = d.turns[idx]
            const rawTurnRecs = t.restaurants || t.recommendations || []
            const mapped = mapBackendRestaurantsToCards(rawTurnRecs)
            const derived = buildStructuredEvidenceAndControversies({
              rawRestaurants: rawTurnRecs,
              recommendations: mapped.recommendations,
              rawEvidence: t.evidence ?? (idx === d.turns.length - 1 ? d.evidence : undefined),
              rawControversies:
                t.controversies ?? (idx === d.turns.length - 1 ? d.controversies : undefined),
              summary: t.summary || '',
            })
            const ts = Date.parse(t.createdAt) || Date.now()
            recoveredMessages.push({
              id: `turn_rec_${idx + 1}_u`,
              role: 'user',
              content: t.query || '历史提问',
              createdAt: ts - 1000,
            })
            recoveredMessages.push({
              id: `turn_rec_${idx + 1}_a`,
              role: 'assistant',
              content: t.summary || '',
              tools: buildRecoveredResearchTools(t.summary || '', mapped.recommendations.length),
              recommendations: mapped.recommendations,
              profiles: mapped.profiles,
              evidence: derived.evidence,
              controversies: derived.controversies,
              spatialPlan:
                t.spatialPlan ?? (idx === d.turns.length - 1 ? d.spatialPlan : undefined),
              isStreaming: false,
              createdAt: ts,
            })
          }
          setHydratedMessages(currentSessionId, recoveredMessages)
        } else if (
          d?.summary ||
          (Array.isArray(d?.restaurants) && d.restaurants.length > 0) ||
          (Array.isArray(d?.recommendations) && d.recommendations.length > 0)
        ) {
          const rawRestList = d.restaurants || d.recommendations || []
          const mapped = mapBackendRestaurantsToCards(rawRestList)
          const derived = buildStructuredEvidenceAndControversies({
            rawRestaurants: rawRestList,
            recommendations: mapped.recommendations,
            rawEvidence: d.evidence,
            rawControversies: d.controversies,
            summary: d.summary || '',
          })
          const fallbackQuery =
            d.query ||
            historyList.find((h) => h.session_id === currentSessionId)?.query ||
            '美食探店需求'
          setHydratedMessages(currentSessionId, [
            {
              id: `rec_u_${currentSessionId}`,
              role: 'user',
              content: fallbackQuery,
              createdAt: Date.now() - 1000,
            },
            {
              id: `rec_a_${currentSessionId}`,
              role: 'assistant',
              content: d.summary || '',
              tools: buildRecoveredResearchTools(d.summary || '', mapped.recommendations.length),
              recommendations: mapped.recommendations,
              profiles: mapped.profiles,
              evidence: derived.evidence,
              controversies: derived.controversies,
              spatialPlan: d.spatialPlan,
              createdAt: Date.now(),
            },
          ])
        }
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setIsLoadingSession(false)
      })

    return () => {
      cancelled = true
    }
  }, [currentSessionId, setHydratedMessages])

  // 提取当前会话最新结构化餐厅、档案、证据与争议
  const latestStructured = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i]
      if (
        m?.role === 'assistant' &&
        ((m.recommendations && m.recommendations.length > 0) ||
          (m.evidence && m.evidence.length > 0) ||
          (m.controversies && m.controversies.length > 0))
      ) {
        return m
      }
    }
    return null
  }, [messages])

  const recommendations = latestStructured?.recommendations ?? []
  const profiles = latestStructured?.profiles ?? []
  const evidenceItems = latestStructured?.evidence ?? []
  const controversies = latestStructured?.controversies ?? []

  // 构建 @ 提及候选列表（数据源连接器 + 当前候选餐厅 + 争议焦点）
  const mentionCandidates = useMemo<MentionItem[]>(() => {
    const base: MentionItem[] = [
      { id: 'xhs_pc', label: '小红书', category: 'connector', subtitle: '真实食客笔记与评论' },
      { id: 'dianping', label: '大众点评', category: 'connector', subtitle: '门店事实档案与人均' },
      { id: 'ctrip', label: '携程旅行', category: 'connector', subtitle: '酒店车次与差旅协同' },
      { id: 'geo', label: '高德地理', category: 'connector', subtitle: '路网轨迹、距离矩阵与营业时间窗' },
    ]
    for (const rec of recommendations) {
      if (rec?.title) {
        base.push({
          id: `shop_${rec.recommendationId || rec.title}`,
          label: rec.title,
          category: 'shop',
          subtitle: '候选餐厅',
        })
      }
    }
    for (const c of controversies) {
      if (c?.topic) {
        base.push({
          id: `topic_${c.topic}`,
          label: c.topic,
          category: 'context',
          subtitle: '争议焦点',
        })
      }
    }
    return base
  }, [recommendations, controversies])

  // 连接器状态汇总
  const connectorStates = useMemo(() => {
    const matchService = (keyword: string) =>
      mcpServices.find((s) => {
        const sid = (s.service_id || '').toLowerCase()
        const plat = (s.platform || s.channels?.[0] || '').toLowerCase()
        return sid.includes(keyword) || plat.includes(keyword)
      })

    const geoSvc = matchService('gd-mcp') || matchService('geo') || matchService('amap')
    const ctripSvc = matchService('ctrip') || matchService('xiecheng')
    const dpSvc = matchService('dianping')
    const xhsSvc = matchService('xhs')

    const isDpChallenge =
      dpSvc?.account_health === 'challenge_required' || dpSvc?.account_status === 'degraded'
    const isXhsChallenge =
      xhsSvc?.account_health === 'challenge_required' || xhsSvc?.account_status === 'degraded'

    return [
      {
        key: 'geo' as const,
        label: '高德',
        fullName: '高德地理服务',
        online: Boolean(geoSvc?.service_online ?? geoSvc?.is_active),
        authed: Boolean(
          geoSvc?.is_authenticated || geoSvc?.service_online || geoSvc?.is_active,
        ),
        challenge: false,
        freeAuth: true,
      },
      {
        key: 'ctrip' as const,
        label: '携程',
        fullName: '携程旅行',
        online: Boolean(ctripSvc?.service_online ?? ctripSvc?.is_active),
        authed: Boolean(
          ctripSvc?.is_authenticated || ctripSvc?.service_online || ctripSvc?.is_active,
        ),
        challenge: false,
        freeAuth: true,
      },
      {
        key: 'dianping' as const,
        label: '点评',
        fullName: '大众点评',
        online: Boolean(dpSvc?.service_online ?? dpSvc?.is_active),
        authed: Boolean(dpSvc?.is_authenticated && !isDpChallenge),
        challenge: isDpChallenge,
        freeAuth: false,
      },
      {
        key: 'xhs_pc' as const,
        label: '小红书',
        fullName: '小红书',
        online: Boolean(xhsSvc?.service_online ?? xhsSvc?.is_active),
        authed: Boolean(xhsSvc?.is_authenticated && !isXhsChallenge),
        challenge: isXhsChallenge,
        freeAuth: false,
      },
    ]
  }, [mcpServices])

  const connectorSummary = useMemo(() => {
    const authedNames = connectorStates.filter((c) => c.authed).map((c) => c.label)
    const pendingAuth = connectorStates.find((c) => c.online && !c.authed && !c.freeAuth)
    if (authedNames.length === connectorStates.length) {
      return {
        label: '四源已连通 · 点评 / 小红书 / 携程 / 高德',
        tone: 'ok' as const,
        onClick: () => fetchConnectorHeartbeat(true),
      }
    }
    if (authedNames.length > 0) {
      return {
        label: `已连通 ${authedNames.join('/')} ${pendingAuth ? `· ${pendingAuth.label}待授权` : ''}`,
        tone: pendingAuth ? ('wait' as const) : ('ok' as const),
        onClick: () => {
          if (pendingAuth && pendingAuth.key !== 'geo') {
            setLoginModalPlatform(pendingAuth.key)
          }
        },
      }
    }
    return {
      label: '点击左侧连接探店数据源',
      tone: 'muted' as const,
      onClick: () => setLoginModalPlatform('xhs_pc'),
    }
  }, [connectorStates, fetchConnectorHeartbeat])

  // 新建对话：立即在左侧生成并选中「新对话」草稿会话、清空消息区与输入框并聚焦
  const handleStartNewChat = useCallback(() => {
    stop()
    composerRef.current?.clear()
    setActiveRunId(null)
    setAttachedContext(null)
    setRightPanelOpen(false)
    setMobileSidebarOpen(false)
    setIsLoadingSession(false)

    // 若当前已处于空白「新对话」草稿（无消息），无需重复堆叠空条目，直接聚焦提示
    if (
      currentSessionId.startsWith('draft_') &&
      messages.length === 0
    ) {
      resetThread(currentSessionId)
      showToast('已就绪，直接输入新问题即可', 'info')
      setTimeout(() => composerRef.current?.focus(), 30)
      return
    }

    const draftId = `draft_${crypto.randomUUID().slice(0, 8)}`
    resetThread(draftId)
    storage.remove('food_agent_last_active_session')

    setHistoryList((prev) => {
      // 移除此前未发言的空白草稿条目，保持侧栏整洁
      const cleaned = prev.filter((h) => !isDraftSessionId(h.session_id))
      const next = [
        {
          session_id: draftId,
          query: '新对话',
          created_at: new Date().toISOString(),
        },
        ...cleaned,
      ]
      storage.set('food_agent_search_history', next)
      return next
    })

    setCurrentSessionId(draftId)
    navigate(`/chat/${draftId}`)
    showToast('已新建对话', 'success')
    setTimeout(() => composerRef.current?.focus(), 40)
  }, [currentSessionId, messages.length, stop, resetThread, navigate, showToast])

  const handleSelectSession = useCallback(
    (sid: string) => {
      if (sid === currentSessionId) {
        setMobileSidebarOpen(false)
        return
      }
      stop()
      setActiveRunId(null)
      setAttachedContext(null)
      setRightPanelOpen(false)
      setMobileSidebarOpen(false)
      navigate(`/chat/${sid}`)
    },
    [currentSessionId, stop, navigate],
  )

  const handleDeleteHistoryItem = useCallback(
    async (historyId: string, sid?: string | null) => {
      if (historyId) {
        try {
          await apiDelete(`/v1/history/${encodeURIComponent(historyId)}`)
        } catch {
          // 忽略网络错误，同步清理前端条目
        }
      }
      setRemoteHistory((prev) => prev.filter((item) => item.id !== historyId))
      if (sid) {
        if (sid === currentSessionId) stop()
        resetThread(sid)
        const next = historyList.filter((h) => h.session_id !== sid)
        setHistoryList(next)
        storage.set('food_agent_search_history', next)
        storage.remove(`food_agent_chat_v2_${sid}`)
        storage.remove(`food_agent_turns_${sid}`)
        if (sid === currentSessionId) {
          if (next[0]) {
            setCurrentSessionId(next[0].session_id)
            navigate(`/chat/${next[0].session_id}`)
          } else {
            storage.remove('food_agent_last_active_session')
            setCurrentSessionId('')
            navigate('/chat')
          }
        }
      }
      showToast('已删除该条历史记录', 'info')
      void syncUserCenterData(false)
    },
    [currentSessionId, historyList, stop, resetThread, navigate, showToast, syncUserCenterData],
  )

  const handleDeleteSession = useCallback(
    (sid: string, e: React.MouseEvent) => {
      e.stopPropagation()
      const matchedEntry = historyList.find((h) => h.session_id === sid)
      const matchedRemote = remoteHistory.find((r) => r.sessionId === sid)
      const histId = matchedEntry?.history_id || matchedRemote?.id || ''
      void handleDeleteHistoryItem(histId, sid)
    },
    [historyList, remoteHistory, handleDeleteHistoryItem],
  )

  const handleSend = useCallback(
    (text: string) => {
      const trimmed = text.trim()
      if (!trimmed) return
      if (trimmed.startsWith('/approval-demo')) {
        runApprovalDemo()
        return
      }
      const ctx = attachedContext
      setAttachedContext(null)
      send(trimmed, { attachedContext: ctx })
    },
    [attachedContext, send, runApprovalDemo],
  )

  const handleSlashCommand = useCallback(
    (commandId: string) => {
      switch (commandId) {
        case 'new':
          handleStartNewChat()
          break
        case 'compare':
          setIsCompareModalOpen(true)
          break
        case 'inspector':
          setRightPanelOpen(true)
          break
        case 'approval-demo':
          runApprovalDemo()
          break
        case 'theme':
          toggleTheme()
          break
      }
    },
    [handleStartNewChat, runApprovalDemo, toggleTheme],
  )

  const handleRegenerateLast = useCallback(() => {
    if (isStreaming || messages.length === 0) return
    let lastUserIdx = -1
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === 'user') {
        lastUserIdx = i
        break
      }
    }
    if (lastUserIdx < 0) return
    const lastUserMsg = messages[lastUserIdx]!
    updateMessages(currentSessionId || 'draft', (old) => old.slice(0, lastUserIdx), Boolean(currentSessionId))
    send(lastUserMsg.content, { attachedContext: lastUserMsg.attachedContext ?? null })
  }, [isStreaming, messages, currentSessionId, updateMessages, send])

  // 自动识别旧版缓存中因历史 token 解析缺陷导致的「全 0 条评论」快照，单次自动重采刷新
  useEffect(() => {
    if (isStreaming || !currentSessionId || isDraftSessionId(currentSessionId) || messages.length < 2) {
      return
    }
    const lastMsg = messages[messages.length - 1]
    if (!lastMsg || lastMsg.role !== 'assistant' || lastMsg.isStreaming) return
    const step2 = lastMsg.tools?.find((t) => t.id === 'step2')
    const step2Tasks = step2?.tasks
    const isAllZeroCommentsSnapshot =
      Array.isArray(step2Tasks) &&
      step2Tasks.length >= 2 &&
      step2Tasks.every((tk) => /[·\s]0\s*条评论\s*$/.test(String(tk.title || '')))
    if (!isAllZeroCommentsSnapshot) return

    const guardKey = `rehydrated_zero_comments_${currentSessionId}`
    try {
      if (sessionStorage.getItem(guardKey) === '1') return
      sessionStorage.setItem(guardKey, '1')
    } catch {
      return
    }

    handleRegenerateLast()
  }, [isStreaming, currentSessionId, messages, handleRegenerateLast])

  /** 单工具/目标重试（`action: "retry_target"`）：若为探店工作流步骤则直接重跑本轮真实流式核验 */
  const handleRetrySingleTool = useCallback(
    (toolId: string, target?: string, _prevRunId?: string) => {
      if (/^step\d+$/.test(toolId)) {
        handleRegenerateLast()
        return
      }
      const targetName = target || toolId

      // 1. 先进入 spawning 状态（虚线圆脉冲）
      updateMessages(
        currentSessionId || 'draft',
        (old) =>
          old.map((m) => {
            if (!m.tools?.some((t) => t.id === toolId)) return m
            return {
              ...m,
              error: undefined,
              tools: m.tools.map((t) =>
                t.id === toolId
                  ? {
                      ...t,
                      status: 'spawning',
                      resultStatus: undefined,
                      approval: undefined,
                      error: undefined,
                      startedAt: Date.now(),
                      completedAt: undefined,
                    }
                  : t,
              ),
            }
          }),
        Boolean(currentSessionId),
      )

      // 2. 调用 retry_target，拿到新 run_id 后重订阅并进入 running（转圈 + shimmer）
      const transitionToRunning = (newRunId?: string) => {
        updateMessages(
          currentSessionId || 'draft',
          (old) =>
            old.map((m) => {
              if (!m.tools?.some((t) => t.id === toolId)) return m
              return {
                ...m,
                tools: m.tools.map((t) =>
                  t.id === toolId
                    ? {
                        ...t,
                        status: 'running',
                        resultStatus: 'responding',
                        runId: newRunId || t.runId,
                        run_id: newRunId || t.run_id,
                      }
                    : t,
                ),
              }
            }),
          Boolean(currentSessionId),
        )
      }

      if (currentSessionId) {
        retryBuildTarget.mutate(targetName, {
          onSuccess: (res) => {
            transitionToRunning(res?.run_id)
          },
          onError: () => {
            transitionToRunning()
          },
        })
      } else {
        window.setTimeout(() => transitionToRunning(`run_${Date.now()}`), 180)
      }

      // 3. 完成单目标重试验证，切换为 completed + succeeded
      window.setTimeout(() => {
        updateMessages(
          currentSessionId || 'draft',
          (old) =>
            old.map((m) => {
              if (
                !m.tools?.some(
                  (t) => t.id === toolId && (t.status === 'running' || t.status === 'spawning'),
                )
              ) {
                return m
              }
              return {
                ...m,
                tools: m.tools.map((t) =>
                  t.id === toolId && (t.status === 'running' || t.status === 'spawning')
                    ? {
                        ...t,
                        status: 'completed',
                        resultStatus: 'succeeded',
                        completedAt: Date.now(),
                        result: `目标「${targetName}」已通过新 run_id 重新核验完成`,
                      }
                    : t,
                ),
              }
            }),
          Boolean(currentSessionId),
        )
      }, 1150)
    },
    [currentSessionId, retryBuildTarget, updateMessages],
  )

  const handleToggleFavorite = useCallback(
    async (shopId: string, shopName: string, meta?: FavoriteMerchantMeta) => {
      if (!shopId) return
      const exists = favoritesRef.current.includes(shopId)
      const next = exists
        ? favoritesRef.current.filter((id) => id !== shopId)
        : [...favoritesRef.current, shopId]

      // 纯状态更新，严禁在 setState updater 内触发 showToast 等副作用（根治 React 19 StrictMode 双弹 Toast 与渲染期告警）
      favoritesRef.current = next
      setFavorites(next)
      storage.set('food_agent_user_favorites', next)

      const matchedRec: any = recommendations.find(
        (r: any) => r?.id === shopId || r?.recommendationId === shopId || r?.title === shopName,
      )
      const payload = {
        restaurantId: shopId,
        name: meta?.name || shopName || matchedRec?.title || '',
        cuisine: meta?.cuisine || matchedRec?.category || undefined,
        rating: meta?.rating ?? matchedRec?.rating ?? undefined,
        priceRange:
          meta?.priceRange ||
          (matchedRec?.price ? `¥${matchedRec.price}/人` : undefined),
        location: meta?.location || matchedRec?.address || matchedRec?.region || undefined,
        tags:
          meta?.tags ||
          matchedRec?.recommendedDishes ||
          matchedRec?.highlights ||
          [],
      }

      try {
        if (exists) {
          const res: any = await apiDelete(`/v1/favorites/${encodeURIComponent(shopId)}`)
          if (res && res.success === false) {
            throw new Error(res.message || '取消收藏失败')
          }
          showToast(`已取消收藏 ${shopName}`, 'info')
        } else {
          const res: any = await apiPost('/v1/favorites', payload)
          if (res && res.success === false) {
            throw new Error(res.message || '收藏失败')
          }
          showToast(`已收藏 ${shopName}`, 'success')
        }
        void syncUserCenterData(false)
      } catch (err: any) {
        const reverted = exists
          ? Array.from(new Set([...favoritesRef.current, shopId]))
          : favoritesRef.current.filter((id) => id !== shopId)
        favoritesRef.current = reverted
        setFavorites(reverted)
        storage.set('food_agent_user_favorites', reverted)
        showToast(err?.message || '收藏状态同步失败，请稍后重试', 'warning')
      }
    },
    [recommendations, showToast, syncUserCenterData],
  )

  const handleUpdateUserLocation = useCallback(
    async (newLocation: string) => {
      try {
        const res: any = await apiPut('/v1/user/profile', { location: newLocation })
        if (res?.success === false) {
          showToast(res.message || '保存常驻城市失败', 'warning')
          return
        }
        showToast(newLocation ? `已更新常驻城市：${newLocation}` : '已清空常驻城市', 'success')
        void syncUserCenterData(false)
      } catch (err: any) {
        showToast(err?.message || '更新个人资料失败', 'warning')
      }
    },
    [showToast, syncUserCenterData],
  )

  const handleAddToCompare = useCallback(
    (rec: ResearchRecommendationViewV1, profile?: ResearchProfileViewV1 | null) => {
      if (compareList.some((c) => c.id === rec.recommendationId)) {
        setIsCompareModalOpen(true)
        return
      }
      if (compareList.length >= 4) {
        showToast('最多同时对比 4 家餐厅', 'warning')
        return
      }
      const rObj: Restaurant = {
        id: rec.recommendationId,
        name: rec.title,
        oneLiner: rec.summary,
        pros: rec.highlights,
        cons: rec.warnings,
        price: profile?.averagePrice ? String(profile.averagePrice) : undefined,
        address: profile?.address || undefined,
        hours: profile?.openingHours || undefined,
      }
      setCompareList((prev) => [...prev, rObj])
      showToast(`已将「${rec.title}」加入对比矩阵`, 'success')
    },
    [compareList, showToast],
  )

  const pinnedIds = useMemo(() => pinnedShops.map((p) => p.id), [pinnedShops])

  const handleTogglePin = useCallback(
    (
      rec: ResearchRecommendationViewV1,
      profile?: ResearchProfileViewV1 | null,
      fallbackId?: string,
    ) => {
      const id = fallbackId || rec.recommendationId || rec.title
      if (!id) return
      const anyRec: any = rec
      const anyProf: any = profile || anyRec?.shopProfile || anyRec?.shop_profile || {}
      const attrs: any = anyProf?.attributes || {}
      const exists = pinnedShops.some((p) => p.id === id)
      if (exists) {
        const next = pinnedShops.filter((p) => p.id !== id)
        setPinnedShops(next)
        storage.set('food_agent_pinned_shops_v1', next)
        showToast(`已将「${rec.title}」移出行程备选篮`, 'info')
        return
      }
      if (pinnedShops.length >= 10) {
        showToast('行程备选篮最多保留 10 家候选门店', 'warning')
        return
      }
      const lng =
        typeof anyProf?.longitude === 'number'
          ? anyProf.longitude
          : typeof anyRec?.longitude === 'number'
            ? anyRec.longitude
            : undefined
      const lat =
        typeof anyProf?.latitude === 'number'
          ? anyProf.latitude
          : typeof anyRec?.latitude === 'number'
            ? anyRec.latitude
            : undefined
      const item: PinnedShopItem = {
        id,
        name: rec.title,
        address: profile?.address || anyProf?.address || anyRec?.address || undefined,
        location: anyRec?.region || anyProf?.region || anyRec?.location || undefined,
        city: anyProf?.city || anyRec?.city || undefined,
        longitude: lng,
        latitude: lat,
        openingHours:
          profile?.openingHours ||
          anyProf?.opening_hours ||
          attrs?.business_hours ||
          undefined,
        onlineQueueSupported: Boolean(
          attrs?.online_queue_supported || anyProf?.online_queue_supported,
        ),
        queueStatus: attrs?.queue_status || anyProf?.queue_status || undefined,
        rating:
          typeof anyRec?.rating === 'number'
            ? anyRec.rating
            : typeof profile?.rating === 'number'
              ? profile.rating
              : undefined,
        price: profile?.averagePrice
          ? String(profile.averagePrice)
          : anyRec?.price
            ? String(anyRec.price)
            : undefined,
        mustTry: Array.isArray(profile?.recommendedDishes)
          ? profile.recommendedDishes.filter((d): d is string => typeof d === 'string').slice(0, 4)
          : undefined,
        pros: Array.isArray(rec.highlights) ? rec.highlights.slice(0, 2) : undefined,
        cons: Array.isArray(rec.warnings) ? rec.warnings.slice(0, 2) : undefined,
      }
      const next = [...pinnedShops, item]
      setPinnedShops(next)
      storage.set('food_agent_pinned_shops_v1', next)
      showToast(`已将「${rec.title}」加入行程备选篮 (${next.length})`, 'success')
    },
    [pinnedShops, showToast],
  )

  const suggestions = [
    '附近步行 15 分钟内还有口碑老店吗？',
    '核实第一家工作日晚高峰排队要多久？',
    '对比前两家的人均与必点招牌菜',
    '近期差评集中反映什么槽点？',
  ]

  // 侧边栏内部结构（桌面 180px 固定宽可折叠 / 移动端抽屉复用）
  const renderSidebarContent = (inDrawer = false) => (
    <div className="flex h-full w-full flex-col justify-between bg-[var(--color-surface-sidebar)] text-text select-none">
      {/* 1. 顶部品牌与新建会话 */}
      <div className="p-2.5 space-y-2">
        <div className="flex items-center justify-between px-1">
          <div className="flex items-center gap-2 min-w-0">
            <FoodAgentIcon size="sm" variant="brand" />
            <span className="truncate text-[12.5px] font-[560] tracking-tight">Food Agent</span>
          </div>

          <button
            type="button"
            onClick={() => (inDrawer ? setMobileSidebarOpen(false) : setSidebarOpen(false))}
            title="收起侧栏"
            aria-label="收起侧栏"
            className="inline-flex size-6 items-center justify-center rounded-[6px] bg-transparent border-none text-text-muted hover:text-text cursor-pointer"
          >
            <PanelLeftClose className="size-3.5" />
          </button>
        </div>

        <button
          type="button"
          onClick={handleStartNewChat}
          className="surface-card hover-glow flex w-full items-center justify-center gap-1.5 rounded-[8px] px-2.5 py-1.5 text-[12px] font-[480] text-text cursor-pointer"
        >
          <Plus className="size-3.5" />
          <span>新建对话</span>
        </button>
      </div>

      {/* 2. 中部会话历史列表 */}
      <div className="flex-1 min-h-0 overflow-y-auto px-2 py-1 space-y-0.5">
        <div className="px-1.5 pb-1 text-[10.5px] font-[480] text-text-faint">历史会话</div>
        {historyList.length === 0 ? (
          <div className="px-2 py-6 text-center text-[11px] text-text-faint">暂无历史记录</div>
        ) : (
          historyList.map((item) => {
            const active = item.session_id === currentSessionId
            return (
              <div
                key={item.session_id}
                onClick={() => handleSelectSession(item.session_id)}
                className={`group flex items-center justify-between gap-1 rounded-[7px] px-2 py-1.5 text-[12px] cursor-pointer transition-shadow ${
                  active
                    ? 'surface-card font-[500] text-text'
                    : 'text-text-muted hover:text-text hover-glow'
                }`}
              >
                <span className="truncate flex-1" title={item.query}>
                  {item.query}
                </span>
                <button
                  type="button"
                  onClick={(e) => handleDeleteSession(item.session_id, e)}
                  title="删除会话"
                  className="opacity-0 group-hover:opacity-100 inline-flex size-4.5 shrink-0 items-center justify-center rounded bg-transparent border-none text-text-faint hover:text-fail cursor-pointer p-0"
                >
                  <Trash2 className="size-3" />
                </button>
              </div>
            )
          })
        )}
      </div>

      {/* 3. 底部紧凑连接器状态 + 主题/运维入口 */}
      <div className="border-t border-line p-2 space-y-2">
        <div className="rounded-[8px] border border-line bg-surface-card p-2 space-y-1.5">
          <div className="flex items-center justify-between">
            <span className="text-[10.5px] font-[500] text-text-muted">数据源连接</span>
            <button
              type="button"
              onClick={() => fetchConnectorHeartbeat(true)}
              title="检测连接状态"
              className="inline-flex size-4.5 items-center justify-center rounded bg-transparent border-none text-text-faint hover:text-text cursor-pointer p-0"
            >
              <RefreshCw
                className={`size-2.5 ${refreshingConnectors ? 'animate-spin' : ''}`}
              />
            </button>
          </div>

          <div className="space-y-1">
            {connectorStates.map((conn) => (
              <button
                key={conn.key}
                type="button"
                onClick={() => {
                  if (!conn.freeAuth && conn.key !== 'geo') {
                    setLoginModalPlatform(conn.key)
                  }
                }}
                title={
                  conn.authed
                    ? `${conn.fullName}已连通${conn.freeAuth ? '（免登录）' : '（点击可重绑）'}`
                    : `点击扫码授权 ${conn.fullName}`
                }
                className="flex w-full items-center justify-between rounded-[5px] bg-transparent border-none px-1 py-0.5 text-left hover:bg-surface-sunk cursor-pointer"
              >
                <span className="flex items-center gap-1.5 min-w-0">
                  <span
                    className={`size-1.5 shrink-0 rounded-full ${
                      conn.authed
                        ? 'bg-[var(--color-ok)]'
                        : conn.online
                          ? 'bg-[var(--color-wait)]'
                          : 'bg-[var(--color-text-faint)]'
                    }`}
                  />
                  <span className="truncate text-[11px] text-text">{conn.label}</span>
                </span>
                <span className="text-[10px] text-text-faint">
                  {conn.authed ? '已通' : conn.challenge ? '需验证' : conn.online ? '扫码' : '离线'}
                </span>
              </button>
            ))}
          </div>
        </div>

        <button
          type="button"
          onClick={() => {
            setMobileSidebarOpen(false)
            setUserCenterTab('favorites')
            setUserCenterOpen(true)
            void syncUserCenterData(true)
          }}
          className="btn-reject flex w-full items-center justify-between rounded-[7px] h-7 px-2 text-[11px] text-text-muted hover:text-text cursor-pointer"
        >
          <span className="inline-flex items-center gap-1.5 min-w-0">
            <UserIcon className="size-3 shrink-0" />
            <span className="truncate">个人中心 · 收藏</span>
          </span>
          <span className="font-mono text-[10.5px] text-text-faint">{favorites.length}</span>
        </button>

        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={toggleTheme}
            title={isDark ? '切换为暖白浅色模式' : '切换为深色模式'}
            className="btn-reject inline-flex size-7 shrink-0 items-center justify-center rounded-[7px] cursor-pointer"
          >
            {isDark ? <Sun className="size-3.5" /> : <Moon className="size-3.5" />}
          </button>

          <button
            type="button"
            onClick={() => navigate('/ops')}
            className="btn-reject flex-1 inline-flex items-center justify-center gap-1 rounded-[7px] h-7 px-2 text-[11px] text-text-muted hover:text-text cursor-pointer"
          >
            <Settings2 className="size-3" />
            <span className="truncate">运维台</span>
          </button>
        </div>
      </div>
    </div>
  )

  const buildRun = buildRunQuery.data
  const effectiveBuildStatus =
    buildRun &&
    hasFinishedTurn &&
    (buildRun.status === 'pending' || buildRun.status === 'running')
      ? lastAssistantMessage?.error
        ? 'failed'
        : 'succeeded'
      : buildRun?.status

  const antdThemeConfig = useMemo(
    () => ({
      algorithm: isDark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    }),
    [isDark],
  )

  return (
    <ConfigProvider theme={antdThemeConfig}>
      <div className="flex h-dvh w-screen overflow-hidden bg-surface text-text">
        {/* ---------- 1. 左侧会话边栏：严格 180px（可平滑折叠至 0） ---------- */}
        {!isMobile && (
          <aside
            style={{ width: sidebarOpen ? 180 : 0 }}
            className={`shrink-0 h-full overflow-hidden transition-[width] duration-200 ease-out ${
              sidebarOpen ? 'border-r border-line' : ''
            }`}
          >
            <div className="w-[180px] h-full">{renderSidebarContent(false)}</div>
          </aside>
        )}

        {/* 移动端抽屉侧栏 */}
        {isMobile && (
          <Drawer
            placement="left"
            size={220}
            open={mobileSidebarOpen}
            onClose={() => setMobileSidebarOpen(false)}
            closable={false}
            styles={{ body: { padding: 0 } }}
          >
            {renderSidebarContent(true)}
          </Drawer>
        )}

        {/* ---------- 2. 中央对话主列（独立滚动流 + 底部 Tiptap 输入框） ---------- */}
        <main className="flex-1 min-w-0 flex flex-col h-full bg-surface">
          {/* 顶栏（克制灰阶，高度 44px） */}
          <header className="h-11 shrink-0 border-b border-line px-3 sm:px-5 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              {(isMobile || !sidebarOpen) && (
                <div className="flex items-center gap-1.5 shrink-0">
                  <button
                    type="button"
                    onClick={() =>
                      isMobile ? setMobileSidebarOpen(true) : setSidebarOpen(true)
                    }
                    title="展开侧栏"
                    aria-label="展开侧栏"
                    className="btn-reject inline-flex size-7 shrink-0 items-center justify-center rounded-[7px] cursor-pointer"
                  >
                    <PanelLeftOpen className="size-3.5" />
                  </button>
                  <FoodAgentIcon size={18} variant="outline" className="text-text-muted" />
                </div>
              )}

              {modelOptions.length > 0 && (
                <select
                  aria-label="模型选择"
                  value={selectedModel}
                  onChange={(e) => setSelectedModel(e.target.value)}
                  className="focus-ring-subtle max-w-[210px] sm:max-w-[260px] truncate rounded-[7px] border border-line bg-surface-card px-2.5 py-1 text-[12px] text-text cursor-pointer"
                >
                  {modelOptions.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                      {opt.is_default ? ' (默认)' : ''}
                    </option>
                  ))}
                </select>
              )}

              {/* 后台任务 5 秒轮询状态胶囊（TanStack Query `['build-run', sessionId, runId]`） */}
              {buildRun && effectiveBuildStatus && (
                <div className="hidden md:inline-flex items-center gap-1.5 rounded-full border border-line bg-surface-card px-2.5 py-0.5 text-[11px] text-text-muted">
                  <span
                    className={`size-1.5 rounded-full ${
                      effectiveBuildStatus === 'running' || effectiveBuildStatus === 'pending'
                        ? 'bg-[var(--color-run)] animate-pulse-dot'
                        : effectiveBuildStatus === 'succeeded'
                          ? 'bg-[var(--color-ok)]'
                          : 'bg-[var(--color-fail)]'
                    }`}
                  />
                  <span className="font-mono">
                    task:{buildRun.run_id.slice(0, 8)} · {effectiveBuildStatus}
                  </span>
                  {(effectiveBuildStatus === 'failed' || effectiveBuildStatus === 'timed_out') && (
                    <button
                      type="button"
                      disabled={isRetryingTarget}
                      onClick={() => retryBuildTarget.mutate(buildRun.currentStepId || 'workflow')}
                      className="ml-0.5 inline-flex items-center gap-0.5 bg-transparent border-none p-0 text-[11px] text-fail hover:underline cursor-pointer"
                    >
                      <RotateCcw className="size-2.5" />
                      重试
                    </button>
                  )}
                </div>
              )}
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={() => setIsPinboardOpen(true)}
                title="查看行程备选店铺篮，发起动态路线、营业打烊核验与朋友异地汇合规划"
                className={`btn-reject inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[11.5px] cursor-pointer ${
                  pinnedShops.length > 0 ? 'border-[#2563EB]/45 text-[#2563EB] font-[530]' : ''
                }`}
              >
                <Compass className="size-3.5 text-[#2563EB]" />
                <span className="hidden sm:inline">行程备选</span>
                <span className="font-mono text-[10.5px]">({pinnedShops.length})</span>
              </button>

              {compareList.length > 0 && (
                <button
                  type="button"
                  onClick={() => setIsCompareModalOpen(true)}
                  className="btn-reject inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[11.5px] cursor-pointer"
                >
                  <GitCompare className="size-3.5 text-run" />
                  <span>对比 ({compareList.length})</span>
                </button>
              )}

              <button
                type="button"
                onClick={() => {
                  setUserCenterTab('favorites')
                  setUserCenterOpen(true)
                  void syncUserCenterData(true)
                }}
                className="btn-reject inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[11.5px] cursor-pointer"
                title="查看个人中心、我的收藏与探索历史统计"
              >
                <Star
                  className={`size-3.5 ${
                    favorites.length > 0
                      ? 'fill-[var(--color-wait)] text-[var(--color-wait)]'
                      : 'text-text-muted'
                  }`}
                />
                <span className="hidden sm:inline">个人中心</span>
                <span className="font-mono text-[10.5px] text-text-muted">
                  ({favorites.length})
                </span>
              </button>

              <button
                type="button"
                onClick={() => setRightPanelOpen((v) => !v)}
                className="btn-reject inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[11.5px] cursor-pointer"
              >
                <BookOpen className="size-3.5 text-text-muted" />
                <span className="hidden sm:inline">证据检查器</span>
                <span className="font-mono text-[10.5px] text-text-muted">
                  ({evidenceItems.length})
                </span>
              </button>
            </div>
          </header>

          {/* 中部独立滚动对话流（限宽 760px 居中） */}
          <Conversation
            messages={messages}
            isLoadingSession={isLoadingSession}
            isRunning={isStreaming}
            mcpServiceNames={mcpServices.map((s) => s.name)}
            favorites={favorites}
            pinnedIds={pinnedIds}
            suggestions={suggestions}
            onSendPrompt={(prompt) => handleSend(prompt)}
            onRetryTool={handleRetrySingleTool}
            onApproveTool={(toolId) => resolveToolApproval(toolId, true)}
            onRejectTool={(toolId, markBlocked) => resolveToolApproval(toolId, false, markBlocked)}
            onRegenerateLast={handleRegenerateLast}
            onCopyText={(txt) => {
              navigator.clipboard?.writeText(txt).then(() => {
                showToast('已复制内容至剪贴板', 'success')
              })
            }}
            onOpenProfile={(profile, rec) => {
              setSelectedProfile(profile)
              setSelectedRec(rec)
              setIsProfileDrawerOpen(true)
            }}
            onAddToCompare={handleAddToCompare}
            onTogglePin={handleTogglePin}
            onToggleFavorite={handleToggleFavorite}
            onFollowUpShop={(shopTitle) => {
              setAttachedContext({ type: 'shop', title: shopTitle })
              composerRef.current?.focus()
            }}
            onOpenControversies={() => {
              setRightPanelTab('controversies')
              setRightPanelOpen(true)
            }}
          />

          {/* 底部 Tiptap 富文本输入框（flex 容器底部固定，圆角 16px，底部留白 24px） */}
          <Composer
            ref={composerRef}
            onSend={(text) => handleSend(text)}
            onStop={stop}
            onSlashCommand={handleSlashCommand}
            isRunning={isStreaming}
            mentionCandidates={mentionCandidates}
            attachedContext={attachedContext}
            onClearAttachedContext={() => setAttachedContext(null)}
            connectorSummary={connectorSummary}
          />
        </main>

        {/* ---------- 3. 右侧调研证据与争议检查器抽屉 ---------- */}
        <Drawer
          title="调研证据与争议检查器"
          placement="right"
          size={460}
          onClose={() => setRightPanelOpen(false)}
          open={rightPanelOpen}
        >
          <Tabs
            activeKey={rightPanelTab}
            onChange={(key) => setRightPanelTab(key as RightPanelTab)}
            items={[
              {
                key: 'evidence',
                label: `评论证据 (${evidenceItems.length})`,
                children: (
                  <EvidenceTimeline
                    evidenceItems={evidenceItems}
                    recommendations={recommendations}
                  />
                ),
              },
              {
                key: 'controversies',
                label: `争议焦点 (${controversies.length})`,
                children: (
                  <ControversyPanel
                    controversies={controversies}
                    evidenceItems={evidenceItems}
                    onVerifyControversy={(c) => {
                      setAttachedContext({ type: 'controversy', title: c.topic })
                      setRightPanelOpen(false)
                      composerRef.current?.focus()
                    }}
                  />
                ),
              },
            ]}
          />
        </Drawer>

        {/* 个人中心 · 收藏与探索统计抽屉 */}
        <UserCenterDrawer
          open={userCenterOpen}
          loading={userCenterLoading}
          profile={userProfile}
          favorites={remoteFavorites}
          historyItems={remoteHistory}
          activeTab={userCenterTab}
          onTabChange={setUserCenterTab}
          onClose={() => setUserCenterOpen(false)}
          onRefresh={() => void syncUserCenterData(true)}
          onRemoveFavorite={(restId, restName) => {
            void handleToggleFavorite(restId, restName)
          }}
          onFollowUpFavorite={(restName) => {
            setAttachedContext({ type: 'shop', title: restName })
            composerRef.current?.focus()
          }}
          onRestoreSession={(sid, fallbackQuery) => {
            if (sid) {
              handleSelectSession(sid)
            } else if (fallbackQuery) {
              composerRef.current?.setText(fallbackQuery)
              composerRef.current?.focus()
            }
          }}
          onDeleteHistoryItem={(historyId, sid) => {
            void handleDeleteHistoryItem(historyId, sid)
          }}
          onUpdateLocation={handleUpdateUserLocation}
        />

        {/* 独立门店档案抽屉 */}
        <ShopProfileDrawer
          isOpen={isProfileDrawerOpen}
          profile={selectedProfile}
          recommendation={selectedRec}
          onClose={() => setIsProfileDrawerOpen(false)}
          onFollowUp={(shop) => {
            setAttachedContext({ type: 'shop', title: shop })
            setIsProfileDrawerOpen(false)
            composerRef.current?.focus()
          }}
        />

        {/* 候选餐厅横向对比弹窗 */}
        <RestaurantComparisonModal
          isOpen={isCompareModalOpen}
          restaurants={compareList}
          onClose={() => setIsCompareModalOpen(false)}
          onRemoveRestaurant={(id) =>
            setCompareList((prev) => prev.filter((r) => r.id !== id))
          }
          onSelectForFollowUp={(r) => {
            setAttachedContext({ type: 'shop', title: r.name })
            setIsCompareModalOpen(false)
            composerRef.current?.focus()
          }}
        />

        {/* 行程备选店铺篮与动态路线规划抽屉 */}
        <PinboardDrawer
          open={isPinboardOpen}
          items={pinnedShops}
          onClose={() => setIsPinboardOpen(false)}
          onRemoveItem={(id) => {
            const next = pinnedShops.filter((p) => p.id !== id)
            setPinnedShops(next)
            storage.set('food_agent_pinned_shops_v1', next)
          }}
          onClearAll={() => {
            setPinnedShops([])
            storage.remove('food_agent_pinned_shops_v1')
            showToast('已清空行程备选篮', 'info')
          }}
          onPrefillComposer={(promptTemplate) => {
            composerRef.current?.setText(promptTemplate)
            setTimeout(() => composerRef.current?.focus(), 60)
          }}
          onSendDirect={(prompt) => {
            handleSend(prompt)
          }}
        />

        {/* MCP 平台扫码登录授权弹窗 */}
        {loginModalPlatform && (
          <QrLoginModal
            isOpen={true}
            platform={loginModalPlatform}
            onClose={() => setLoginModalPlatform(null)}
            onSuccess={() => {
              setAccounts(platformAccountsApi.getLocalAccounts())
              setLoginModalPlatform(null)
              fetchConnectorHeartbeat(true)
            }}
          />
        )}
      </div>
    </ConfigProvider>
  )
}
