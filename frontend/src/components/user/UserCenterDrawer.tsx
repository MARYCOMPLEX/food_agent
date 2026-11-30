import React, { useState } from 'react'
import { Button, Drawer, Empty, Input, Spin, Tabs, Tag } from 'antd'
import {
  Bookmark,
  Clock,
  Compass,
  ExternalLink,
  MapPin,
  MessageSquarePlus,
  RefreshCw,
  Star,
  Trash2,
  User as UserIcon,
} from 'lucide-react'
import { cleanSocialText, normalizeAveragePrice, normalizeShopRating } from '../../lib/food-text'

export interface RemoteFavoriteRecord {
  id: string
  addedAt?: number | string | null
  restaurant?: Record<string, any> | null
}

export interface RemoteHistoryRecord {
  id: string
  sessionId?: string | null
  query: string
  status?: string
  timestamp?: number | string | null
  resultsCount?: number
  location?: string | null
}

export interface UserProfileSnapshot {
  id?: string
  name?: string
  username?: string | null
  location?: string | null
  memberSince?: string | null
  settings?: Record<string, any>
  preferences?: Record<string, any>
  stats?: {
    saved?: number
    saved_count?: number
    visited?: number
    visited_count?: number
    reviews?: number
    reviews_count?: number
  }
}

export interface UserCenterDrawerProps {
  open: boolean
  loading?: boolean
  profile: UserProfileSnapshot | null
  favorites: RemoteFavoriteRecord[]
  historyItems: RemoteHistoryRecord[]
  activeTab?: 'overview' | 'favorites' | 'history'
  onTabChange?: (tab: 'overview' | 'favorites' | 'history') => void
  onClose: () => void
  onRefresh: () => void
  onRemoveFavorite: (restaurantId: string, restaurantName: string) => void
  onFollowUpFavorite?: (restaurantName: string) => void
  onRestoreSession: (sessionId: string | null | undefined, fallbackQuery: string) => void
  onDeleteHistoryItem: (historyId: string, sessionId?: string | null) => void
  onUpdateLocation?: (location: string) => Promise<void>
}

function formatTs(ts?: number | string | null): string {
  if (!ts) return ''
  const d =
    typeof ts === 'number'
      ? new Date(ts > 1e12 ? ts : ts * 1000)
      : new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function UserCenterDrawer({
  open,
  loading = false,
  profile,
  favorites,
  historyItems,
  activeTab = 'favorites',
  onTabChange,
  onClose,
  onRefresh,
  onRemoveFavorite,
  onFollowUpFavorite,
  onRestoreSession,
  onDeleteHistoryItem,
  onUpdateLocation,
}: UserCenterDrawerProps) {
  const [editingCity, setEditingCity] = useState(false)
  const [cityDraft, setCityDraft] = useState('')
  const [savingCity, setSavingCity] = useState(false)

  const savedCount =
    profile?.stats?.saved ?? profile?.stats?.saved_count ?? favorites.length
  const visitedCount =
    profile?.stats?.visited ?? profile?.stats?.visited_count ?? historyItems.length
  const reviewsCount =
    profile?.stats?.reviews ?? profile?.stats?.reviews_count ?? 0

  const prefs = profile?.settings?.preferences || profile?.preferences || {}
  const homeCity =
    profile?.location || prefs?.defaultCity || prefs?.home_city || ''
  const dietaryList: string[] = Array.isArray(prefs?.dietaryRestrictions)
    ? prefs.dietaryRestrictions
    : []
  const tasteList: string[] = Array.isArray(prefs?.tastes) ? prefs.tastes : []

  const handleSaveCity = async () => {
    if (!onUpdateLocation) {
      setEditingCity(false)
      return
    }
    setSavingCity(true)
    try {
      await onUpdateLocation(cityDraft.trim())
      setEditingCity(false)
    } finally {
      setSavingCity(false)
    }
  }

  return (
    <Drawer
      title={
        <div className="flex items-center justify-between pr-2">
          <div className="flex items-center gap-2">
            <span className="inline-flex size-6 items-center justify-center rounded-[7px] bg-surface-sunk text-text">
              <UserIcon className="size-3.5" />
            </span>
            <span className="text-[14px] font-[580]">个人中心 · 收藏与探索统计</span>
          </div>
          <Button
            size="small"
            type="text"
            icon={<RefreshCw className={`size-3.5 ${loading ? 'animate-spin' : ''}`} />}
            onClick={onRefresh}
            title="同步最新云端收藏与历史"
          >
            同步
          </Button>
        </div>
      }
      placement="right"
      size={460}
      open={open}
      onClose={onClose}
    >
      <div className="space-y-4">
        {/* 顶部核心统计卡片（对接 GET /v1/user/profile） */}
        <div className="rounded-[12px] border border-line bg-surface-sunk/55 p-3.5 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="min-w-0">
              <div className="text-[13.5px] font-[600] text-text truncate">
                {profile?.name && profile.name !== 'Guest' ? profile.name : '美食探索家'}
              </div>
              <div className="text-[11px] text-text-faint font-mono truncate">
                UID: {profile?.id ? `${profile.id.slice(0, 8)}…${profile.id.slice(-4)}` : '同步中'}
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              {editingCity ? (
                <div className="flex items-center gap-1">
                  <Input
                    size="small"
                    value={cityDraft}
                    onChange={(e) => setCityDraft(e.target.value)}
                    placeholder="常驻城市，如苏州"
                    style={{ width: 112 }}
                    onPressEnter={handleSaveCity}
                  />
                  <Button size="small" type="primary" loading={savingCity} onClick={handleSaveCity}>
                    保存
                  </Button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setCityDraft(homeCity)
                    setEditingCity(true)
                  }}
                  className="inline-flex items-center gap-1 rounded-full border border-line bg-surface-card px-2.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
                  title="点击设置常驻探店城市"
                >
                  <MapPin className="size-3" />
                  <span>{homeCity ? `常驻：${homeCity}` : '设置常驻地'}</span>
                </button>
              )}
            </div>
          </div>

          <div className="grid grid-cols-3 gap-2">
            <button
              type="button"
              onClick={() => onTabChange?.('favorites')}
              className="surface-card rounded-[9px] p-2.5 text-left border border-line cursor-pointer hover:border-[var(--color-wait)] transition-colors"
            >
              <div className="flex items-center gap-1 text-[11px] text-text-muted">
                <Star className="size-3 text-[var(--color-wait)]" />
                <span>已收藏商户</span>
              </div>
              <div className="mt-1 font-mono text-[18px] font-[650] text-text">
                {savedCount}
              </div>
            </button>

            <button
              type="button"
              onClick={() => onTabChange?.('history')}
              className="surface-card rounded-[9px] p-2.5 text-left border border-line cursor-pointer hover:border-[var(--color-run)] transition-colors"
            >
              <div className="flex items-center gap-1 text-[11px] text-text-muted">
                <Compass className="size-3 text-run" />
                <span>探索会话数</span>
              </div>
              <div className="mt-1 font-mono text-[18px] font-[650] text-text">
                {visitedCount}
              </div>
            </button>

            <div className="surface-card rounded-[9px] p-2.5 text-left border border-line">
              <div className="flex items-center gap-1 text-[11px] text-text-muted">
                <Bookmark className="size-3 text-ok" />
                <span>核验评价数</span>
              </div>
              <div className="mt-1 font-mono text-[18px] font-[650] text-text">
                {reviewsCount}
              </div>
            </div>
          </div>

          {(dietaryList.length > 0 || tasteList.length > 0 || prefs?.budgetLevel) && (
            <div className="flex flex-wrap items-center gap-1 pt-1 border-t border-line/60">
              <span className="text-[11px] text-text-faint mr-1">饮食偏好：</span>
              {dietaryList.map((d) => (
                <Tag key={`diet_${d}`} color="red" variant="filled" style={{ margin: 0, fontSize: 11 }}>
                  忌口：{d}
                </Tag>
              ))}
              {tasteList.map((t) => (
                <Tag key={`taste_${t}`} color="blue" variant="filled" style={{ margin: 0, fontSize: 11 }}>
                  {t}
                </Tag>
              ))}
              {prefs?.budgetLevel && (
                <Tag color="gold" variant="filled" style={{ margin: 0, fontSize: 11 }}>
                  预算：{prefs.budgetLevel}
                </Tag>
              )}
            </div>
          )}
        </div>

        {/* 主体标签页：我的收藏 / 探索历史 */}
        {loading && favorites.length === 0 && historyItems.length === 0 ? (
          <div className="py-12 flex flex-col items-center justify-center gap-2">
            <Spin />
            <span className="text-[12px] text-text-muted">正在加载云端个人数据…</span>
          </div>
        ) : (
          <Tabs
            activeKey={activeTab === 'overview' ? 'favorites' : activeTab}
            onChange={(k) => onTabChange?.(k as 'favorites' | 'history')}
            items={[
              {
                key: 'favorites',
                label: `我的收藏 (${favorites.length})`,
                children:
                  favorites.length === 0 ? (
                    <Empty
                      image={Empty.PRESENTED_IMAGE_SIMPLE}
                      description="暂无收藏餐厅，在推荐卡片右上角点击星标即可同步收藏"
                    />
                  ) : (
                    <div className="space-y-2.5">
                      {favorites.map((fav) => {
                        const r = fav.restaurant || {}
                        const restId = String(fav.id || r.id || '')
                        const name = cleanSocialText(r.name || r.chnName || '') || `商户 ${restId.slice(0, 6)}`
                        const rating = normalizeShopRating(r.rating)
                        const price = normalizeAveragePrice(r.averagePrice ?? r.cost ?? r.price)
                        const addr = cleanSocialText(
                          r.address || r.region || r.businessArea || r.city || '',
                        )
                        const category = cleanSocialText(r.category || '')
                        const oneLiner = cleanSocialText(
                          r.oneLiner || (Array.isArray(r.pros) && r.pros[0]) || '',
                        )
                        const tags: string[] = Array.isArray(r.recommendedDishes) && r.recommendedDishes.length > 0
                          ? r.recommendedDishes.slice(0, 3)
                          : Array.isArray(r.tags)
                            ? r.tags.slice(0, 3)
                            : []

                        return (
                          <div
                            key={restId}
                            className="surface-card rounded-[10px] border border-line p-3 space-y-2"
                          >
                            <div className="flex items-start justify-between gap-2">
                              <div className="min-w-0 space-y-0.5">
                                <div className="flex items-center gap-1.5 flex-wrap">
                                  <span className="text-[13.5px] font-[580] text-text truncate">
                                    {name}
                                  </span>
                                  {rating && (
                                    <Tag color="gold" variant="filled" style={{ margin: 0, fontSize: 11 }}>
                                      ★ {rating.toFixed(1)}
                                    </Tag>
                                  )}
                                  {price && (
                                    <Tag variant="filled" style={{ margin: 0, fontSize: 11 }}>
                                      ¥{price}/人
                                    </Tag>
                                  )}
                                  {category && (
                                    <span className="text-[11px] text-text-faint">{category}</span>
                                  )}
                                </div>
                                {addr && (
                                  <div className="flex items-center gap-1 text-[11px] text-text-faint truncate">
                                    <MapPin className="size-3 shrink-0" />
                                    <span className="truncate">{addr}</span>
                                  </div>
                                )}
                              </div>

                              <Button
                                size="small"
                                danger
                                type="text"
                                icon={<Trash2 className="size-3.5" />}
                                onClick={() => onRemoveFavorite(restId, name)}
                                title="取消收藏"
                              >
                                取消收藏
                              </Button>
                            </div>

                            {oneLiner && (
                              <p className="m-0 text-[12px] text-text-muted line-clamp-2">
                                {oneLiner}
                              </p>
                            )}

                            <div className="flex items-center justify-between gap-2 pt-1 border-t border-line/50">
                              <div className="flex flex-wrap gap-1 min-w-0">
                                {tags.map((t, idx) => (
                                  <Tag key={idx} color="blue" variant="filled" style={{ margin: 0, fontSize: 10.5 }}>
                                    {cleanSocialText(String(t))}
                                  </Tag>
                                ))}
                                {fav.addedAt && (
                                  <span className="text-[10.5px] text-text-faint">
                                    收藏于 {formatTs(fav.addedAt)}
                                  </span>
                                )}
                              </div>

                              {onFollowUpFavorite && (
                                <Button
                                  size="small"
                                  type="link"
                                  style={{ padding: 0, height: 'auto', fontSize: 12 }}
                                  icon={<MessageSquarePlus className="size-3" />}
                                  onClick={() => {
                                    onFollowUpFavorite(name)
                                    onClose()
                                  }}
                                >
                                  追问此店
                                </Button>
                              )}
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  ),
              },
              {
                key: 'history',
                label: `探索历史 (${historyItems.length})`,
                children:
                  historyItems.length === 0 ? (
                    <Empty
                      image={Empty.PRESENTED_IMAGE_SIMPLE}
                      description="暂无历史探店记录"
                    />
                  ) : (
                    <div className="space-y-2">
                      {historyItems.map((item) => (
                        <div
                          key={item.id}
                          className="surface-card rounded-[10px] border border-line p-2.5 flex items-center justify-between gap-2 hover:border-[var(--color-run)] transition-colors"
                        >
                          <button
                            type="button"
                            onClick={() => {
                              onRestoreSession(item.sessionId, item.query)
                              onClose()
                            }}
                            className="flex-1 min-w-0 text-left bg-transparent border-none p-0 cursor-pointer space-y-1"
                          >
                            <div className="flex items-center gap-1.5 min-w-0">
                              <span className="truncate text-[13px] font-[540] text-text">
                                {item.query}
                              </span>
                              <ExternalLink className="size-3 shrink-0 text-text-faint" />
                            </div>
                            <div className="flex flex-wrap items-center gap-2 text-[11px] text-text-faint">
                              {item.timestamp && (
                                <span className="inline-flex items-center gap-0.5">
                                  <Clock className="size-2.5" />
                                  {formatTs(item.timestamp)}
                                </span>
                              )}
                              {typeof item.resultsCount === 'number' && (
                                <span>推荐 {item.resultsCount} 家</span>
                              )}
                              {item.location && <span>· {item.location}</span>}
                            </div>
                          </button>

                          <Button
                            size="small"
                            danger
                            type="text"
                            icon={<Trash2 className="size-3.5" />}
                            onClick={(e) => {
                              e.stopPropagation()
                              onDeleteHistoryItem(item.id, item.sessionId)
                            }}
                            title="删除此条历史"
                          />
                        </div>
                      ))}
                    </div>
                  ),
              },
            ]}
          />
        )}
      </div>
    </Drawer>
  )
}
