import { useMemo, useState } from 'react'
import {
  ArrowRight,
  Camera,
  Check,
  ChevronDown,
  ChevronUp,
  GitCompare,
  LayoutGrid,
  List,
  MapPin,
  MessageSquareQuote,
  Plus,
  Search,
  Star,
  Store,
  Table2,
  Utensils,
  X,
} from 'lucide-react'
import {
  cleanSocialText,
  normalizeAveragePrice,
  normalizeShopRating,
} from '../../lib/food-text'
import { kindBadge, kindVars, resolveHue } from '../../lib/kind-color'
import type {
  ResearchProfileViewV1,
  ResearchRecommendationViewV1,
} from '../../shared/contracts/research'

export type MerchantViewMode = 'cards' | 'table' | 'list'

const STORAGE_VIEW_KEY = 'food_agent_merchant_view_mode'

export interface FavoriteMerchantMeta {
  id: string
  name: string
  cuisine?: string
  rating?: number
  priceRange?: string
  location?: string
  tags?: string[]
}

export interface MerchantResultsViewProps {
  recommendations: any[]
  profiles?: any[]
  favorites?: string[]
  pinnedIds?: string[]
  onOpenProfile?: (
    profile: ResearchProfileViewV1 | null,
    rec: ResearchRecommendationViewV1,
  ) => void
  onAddToCompare?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
  ) => void
  onTogglePin?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
    fallbackId?: string,
  ) => void
  onToggleFavorite?: (
    recId: string,
    title: string,
    meta?: FavoriteMerchantMeta,
  ) => void
  onFollowUpShop?: (shopTitle: string) => void
}

interface DishChipPreview {
  name: string
  mentionCount: number
  hasPhoto: boolean
}

interface NormalizedItem {
  rawRec: ResearchRecommendationViewV1
  matchedProfile: ResearchProfileViewV1 | null
  id: string
  rank: number
  title: string
  summary: string
  rating?: number
  price?: string
  reviewCount?: number
  category?: string
  region?: string
  address?: string
  coverImage?: string
  photoCount: number
  reviewSampleCount: number
  xhsCommentCount: number
  hasDianpingFacts: boolean
  dishChips: DishChipPreview[]
  highlights: string[]
  warnings: string[]
  isFav: boolean
}

const LEGACY_NOISE_SHOP_RE =
  /^(?:上的|里的|边的|口的|只有|没有|其实|不能算|不算|人推荐|本地人推荐|[一二三四五六七八九十百0-9]+年老店|小饭馆|苍蝇馆)|(?:的一家|上的.*或|红绿灯口|苍蝇馆|人推荐$|推荐$)/

function normalizeMerchantKey(title: string): string {
  return cleanSocialText(title || '')
    .replace(/（/g, '(')
    .replace(/）/g, ')')
    .replace(/\(\s*\)/g, '')
    .replace(/[\s·\-_/、，。！!？?]+/g, '')
    .toLowerCase()
    .trim()
}

function isStableRestaurantId(val: unknown): val is string {
  return typeof val === 'string' && val.trim().length > 0 && !/^rec_\d+$/i.test(val.trim())
}

function formatReviewCount(cnt?: number): string | null {
  if (!cnt || !Number.isFinite(cnt) || cnt <= 0) return null
  if (cnt >= 10000) return `${(cnt / 10000).toFixed(1)}w评`
  return `${cnt}条评价`
}

function SafeShopThumb({
  src,
  alt,
  photoCount = 0,
  size = 'md',
  onClick,
}: {
  src?: string
  alt: string
  photoCount?: number
  size?: 'sm' | 'md'
  onClick?: () => void
}) {
  const [failed, setFailed] = useState(false)
  if (!src || failed) return null
  const dimClass = size === 'sm' ? 'size-8 rounded-[6px]' : 'size-[54px] rounded-[8px]'
  return (
    <button
      type="button"
      onClick={onClick}
      title={`查看 ${alt} 门店与菜品实拍`}
      className={`group/thumb relative ${dimClass} shrink-0 overflow-hidden border border-line/70 bg-surface-sunk p-0 cursor-pointer`}
    >
      <img
        src={src}
        alt={alt}
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
        className="size-full object-cover transition-transform duration-200 group-hover/thumb:scale-105"
      />
      {size === 'md' && photoCount > 1 && (
        <span className="absolute bottom-0.5 right-0.5 inline-flex items-center gap-0.5 rounded-[4px] bg-black/65 px-1 py-0 font-mono text-[9.5px] leading-[14px] text-white backdrop-blur-[2px]">
          <Camera className="size-2.5" />
          {photoCount}
        </span>
      )}
    </button>
  )
}

export function MerchantResultsView({
  recommendations,
  profiles = [],
  favorites = [],
  pinnedIds = [],
  onOpenProfile,
  onAddToCompare,
  onTogglePin,
  onToggleFavorite,
  onFollowUpShop,
}: MerchantResultsViewProps) {
  const [viewMode, setViewMode] = useState<MerchantViewMode>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_VIEW_KEY)
      if (saved === 'cards' || saved === 'table' || saved === 'list') {
        return saved
      }
    } catch {
      // ignore
    }
    return 'cards'
  })
  const [filterText, setFilterText] = useState('')
  const [expandedAll, setExpandedAll] = useState(false)

  const handleChangeView = (next: MerchantViewMode) => {
    setViewMode(next)
    try {
      localStorage.setItem(STORAGE_VIEW_KEY, next)
    } catch {
      // ignore
    }
  }

  const normalizedItems = useMemo<NormalizedItem[]>(() => {
    const seenKeys = new Set<string>()
    const seenIds = new Set<string>()
    const items: NormalizedItem[] = []

    for (let idx = 0; idx < recommendations.length; idx++) {
      const rec: any = recommendations[idx]
      if (!rec) continue
      const sp: any = rec.shopProfile || rec.shop_profile || {}
      const title = cleanSocialText(rec.title || rec.name || sp.name || '')
      if (!title || LEGACY_NOISE_SHOP_RE.test(title)) continue

      const explicitId = isStableRestaurantId(rec.id)
        ? rec.id.trim()
        : isStableRestaurantId(rec.recommendationId)
          ? rec.recommendationId.trim()
          : null

      const dedupKey = normalizeMerchantKey(title)
      if (!dedupKey) continue
      if ((explicitId && seenIds.has(explicitId)) || seenKeys.has(dedupKey)) continue
      if (explicitId) seenIds.add(explicitId)
      seenKeys.add(dedupKey)

      const matchedProfile: any =
        profiles.find(
          (p: any) =>
            normalizeMerchantKey(p.name || '') === dedupKey ||
            p.profileId === rec.profileRef ||
            (explicitId && p.profileId === explicitId),
        ) ||
        (Object.keys(sp).length > 0
          ? {
              profileId: explicitId || rec.recommendationId || `rec_${items.length + 1}`,
              name: title,
              ...sp,
            }
          : null)

      const rank = items.length + 1
      const id = explicitId || rec.recommendationId || `rec_${rank}`
      const summary =
        cleanSocialText(rec.summary) || '基于真实食客笔记与评论交叉核验'
      const rating = normalizeShopRating(
        matchedProfile?.rating ?? rec.score ?? rec.rating ?? sp.rating,
      )
      const price = normalizeAveragePrice(
        matchedProfile?.averagePrice ??
          rec.price ??
          rec.cost_per_person ??
          sp.average_price,
      )
      const reviewCountRaw =
        matchedProfile?.reviewCount ?? rec.reviewCount ?? sp.review_count
      const reviewCount =
        typeof reviewCountRaw === 'number' && reviewCountRaw > 0
          ? reviewCountRaw
          : undefined
      const category = cleanSocialText(
        matchedProfile?.category || rec.category || sp.category || '',
      )
      const region = cleanSocialText(
        matchedProfile?.region || rec.region || sp.region || '',
      )
      const address = cleanSocialText(
        matchedProfile?.address || rec.location || rec.address || sp.address || '',
      )

      const rawImages: string[] = Array.from(
        new Set(
          [
            matchedProfile?.imageUrl,
            rec.imageUrl,
            sp.image_url,
            ...(Array.isArray(matchedProfile?.images) ? matchedProfile.images : []),
            ...(Array.isArray(rec.images) ? rec.images : []),
            ...(Array.isArray(sp.images) ? sp.images : []),
          ]
            .map((img: any) => (typeof img === 'string' ? img : img?.url || ''))
            .filter(
              (u: string) =>
                Boolean(u) && (u.startsWith('http://') || u.startsWith('https://')),
            ),
        ),
      )

      const dishDetailsRaw: any[] =
        matchedProfile?.dishDetails ||
        matchedProfile?.domainData?.dishDetails ||
        rec.dishDetails ||
        sp.dish_details ||
        []

      const matchedReviewsRaw: any[] =
        matchedProfile?.matchedReviews ||
        matchedProfile?.domainData?.matchedReviews ||
        rec.matchedReviews ||
        sp.matched_reviews ||
        []

      const dishChips: DishChipPreview[] = []
      const seenDishNames = new Set<string>()
      for (const dd of dishDetailsRaw) {
        const dName = cleanSocialText(typeof dd === 'string' ? dd : dd?.name || '')
        if (!dName || seenDishNames.has(dName) || dName.length > 16) continue
        seenDishNames.add(dName)
        dishChips.push({
          name: dName,
          mentionCount: Number(dd?.mentionCount || dd?.matchedReviews?.length || 0),
          hasPhoto: Boolean(dd?.imageUrl),
        })
        if (dishChips.length >= 3) break
      }
      if (dishChips.length === 0) {
        const fallbackDishes =
          matchedProfile?.recommendedDishes ||
          matchedProfile?.dishRecommendations ||
          rec.recommendedDishes ||
          sp.recommended_dishes ||
          []
        for (const fd of fallbackDishes) {
          const dName = cleanSocialText(typeof fd === 'string' ? fd : fd?.name || '')
          if (!dName || seenDishNames.has(dName) || dName.length > 16) continue
          seenDishNames.add(dName)
          dishChips.push({ name: dName, mentionCount: 0, hasPhoto: false })
          if (dishChips.length >= 3) break
        }
      }

      const highlights = (Array.isArray(rec.highlights) ? rec.highlights : [])
        .map((h: string) => cleanSocialText(h))
        .filter(
          (h: string) =>
            Boolean(h) &&
            h !== summary &&
            h !== title &&
            !seenDishNames.has(h) &&
            h.length <= 24,
        )
        .slice(0, dishChips.length > 0 ? 1 : 2)

      const warnings = (Array.isArray(rec.warnings) ? rec.warnings : [])
        .map((w: string) => cleanSocialText(w))
        .filter((w: string) => Boolean(w) && w.length <= 24)
        .slice(0, 1)

      const xhsCommentCount = Math.max(
        Number(rec.evidenceSummary?.claimCount || rec.evidence_summary?.claimCount || 0),
        matchedReviewsRaw.filter((r: any) => r?.source === 'xhs').length,
      )
      const hasDianpingFacts = Boolean(
        rating ||
          price ||
          address ||
          rawImages.length > 0 ||
          matchedProfile?.providerId ||
          sp.provider_id ||
          matchedProfile?.source === 'dianping' ||
          sp.source === 'dianping',
      )

      items.push({
        rawRec: {
          ...rec,
          recommendationId: id,
          rank,
          title,
          summary,
          highlights,
          warnings,
        },
        matchedProfile,
        id,
        rank,
        title,
        summary,
        rating,
        price,
        reviewCount,
        category: category || undefined,
        region: region || undefined,
        address: address || undefined,
        coverImage: rawImages[0] || undefined,
        photoCount: rawImages.length,
        reviewSampleCount: matchedReviewsRaw.length,
        xhsCommentCount,
        hasDianpingFacts,
        dishChips,
        highlights,
        warnings,
        isFav: favorites.includes(id),
      })
    }

    return items
  }, [recommendations, profiles, favorites])

  const filteredItems = useMemo(() => {
    const q = filterText.trim().toLowerCase()
    if (!q) return normalizedItems
    return normalizedItems.filter(
      (item) =>
        item.title.toLowerCase().includes(q) ||
        item.summary.toLowerCase().includes(q) ||
        item.dishChips.some((d) => d.name.toLowerCase().includes(q)) ||
        item.highlights.some((h) => h.toLowerCase().includes(q)) ||
        (item.category && item.category.toLowerCase().includes(q)) ||
        (item.region && item.region.toLowerCase().includes(q)) ||
        (item.address && item.address.toLowerCase().includes(q)),
    )
  }, [normalizedItems, filterText])

  const initialLimit = viewMode === 'cards' ? 8 : 10
  const isFiltering = filterText.trim().length > 0
  const visibleItems =
    expandedAll || isFiltering
      ? filteredItems
      : filteredItems.slice(0, initialLimit)
  const hiddenCount = Math.max(0, filteredItems.length - visibleItems.length)

  if (normalizedItems.length === 0) return null

  const openDetailWithDish = (item: NormalizedItem, dishName?: string) => {
    const recPayload = dishName
      ? ({ ...(item.rawRec as any), _focusDish: dishName } as ResearchRecommendationViewV1)
      : item.rawRec
    onOpenProfile?.(item.matchedProfile, recPayload)
  }

  return (
    <div className="pt-1 space-y-2">
      {/* 顶部控制栏：商户计数 + 实时速筛 + 视图切换 */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-[12px] font-[520] text-text">精选核验商户</span>
          <span className="rounded-full bg-surface-sunk px-2 py-0.5 font-mono text-[11px] text-text-muted">
            {isFiltering
              ? `${filteredItems.length}/${normalizedItems.length}`
              : normalizedItems.length}
          </span>

          {normalizedItems.length > 4 && (
            <div className="relative flex items-center">
              <Search className="pointer-events-none absolute left-2 size-3 text-text-faint" />
              <input
                type="text"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="筛选店名、菜品或商圈…"
                className="h-6 w-36 sm:w-44 rounded-[7px] border border-line bg-surface-card pl-6 pr-6 text-[11.5px] text-text placeholder:text-text-faint focus:outline-none focus:border-[color-mix(in_oklab,var(--color-run)_45%,transparent)]"
              />
              {filterText && (
                <button
                  type="button"
                  onClick={() => setFilterText('')}
                  aria-label="清空筛选"
                  className="absolute right-1.5 inline-flex size-4 items-center justify-center rounded bg-transparent border-none text-text-faint hover:text-text cursor-pointer p-0"
                >
                  <X className="size-2.5" />
                </button>
              )}
            </div>
          )}
        </div>

        <div
          role="tablist"
          aria-label="商户呈现视图"
          className="inline-flex items-center rounded-[8px] border border-line bg-surface-sunk p-0.5"
        >
          <ViewTabButton
            active={viewMode === 'cards'}
            onClick={() => handleChangeView('cards')}
            icon={<LayoutGrid className="size-3" />}
            label="紧凑卡片"
          />
          <ViewTabButton
            active={viewMode === 'table'}
            onClick={() => handleChangeView('table')}
            icon={<Table2 className="size-3" />}
            label="对比表格"
          />
          <ViewTabButton
            active={viewMode === 'list'}
            onClick={() => handleChangeView('list')}
            icon={<List className="size-3" />}
            label="精简列表"
          />
        </div>
      </div>

      {filteredItems.length === 0 ? (
        <div className="surface-card rounded-[var(--radius-card)] px-4 py-5 text-center text-[12px] text-text-muted">
          未找到包含「{filterText}」的候选商户，
          <button
            type="button"
            onClick={() => setFilterText('')}
            className="ml-1 bg-transparent border-none p-0 text-text underline cursor-pointer"
          >
            重置筛选
          </button>
        </div>
      ) : viewMode === 'cards' ? (
        /* 视图 1：双列高密度实景+招牌菜商户卡 */
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {visibleItems.map((item) => {
            const revCountLabel = formatReviewCount(item.reviewCount)
            const hasRichDetail =
              item.photoCount > 0 ||
              item.dishChips.length > 0 ||
              item.reviewSampleCount > 0

            return (
              <div
                key={item.id}
                className="surface-card hover-glow rounded-[var(--radius-card)] px-3 py-2.5 flex flex-col justify-between gap-1.5 min-w-0"
              >
                <div className="space-y-1.5 min-w-0">
                  <div className="flex items-start gap-2.5 min-w-0">
                    <SafeShopThumb
                      src={item.coverImage}
                      alt={item.title}
                      photoCount={item.photoCount}
                      size="md"
                      onClick={() => openDetailWithDish(item)}
                    />

                    <div className="flex-1 min-w-0 space-y-1">
                      {/* 第一行：排名 + 店名 + 收藏 */}
                      <div className="flex items-center justify-between gap-1 min-w-0">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="inline-flex size-[18px] shrink-0 items-center justify-center rounded-[5px] bg-surface-sunk font-mono text-[10.5px] font-[520] text-text-muted">
                            {item.rank}
                          </span>
                          <button
                            type="button"
                            onClick={() => openDetailWithDish(item)}
                            title={item.title}
                            className="truncate text-[13px] font-[560] text-text bg-transparent border-none p-0 cursor-pointer hover:underline text-left"
                          >
                            {item.title}
                          </button>
                        </div>

                        <button
                          type="button"
                          onClick={() =>
                            onToggleFavorite?.(item.id, item.title, {
                              id: item.id,
                              name: item.title,
                              cuisine: item.category,
                              rating: item.rating,
                              priceRange: item.price ? `¥${item.price}/人` : undefined,
                              location: item.address || item.region,
                              tags: [
                                ...item.dishChips.map((d) => d.name),
                                ...item.highlights,
                              ].slice(0, 5),
                            })
                          }
                          title={item.isFav ? '取消收藏' : '收藏商户'}
                          className="inline-flex size-5 shrink-0 items-center justify-center rounded-[5px] bg-transparent border-none text-text-faint hover:text-text cursor-pointer p-0"
                        >
                          <Star
                            className={`size-3 ${
                              item.isFav
                                ? 'fill-[var(--color-wait)] text-[var(--color-wait)]'
                                : ''
                            }`}
                          />
                        </button>
                      </div>

                      {/* 第二行：大众点评权威评分/价格/地理位置 vs 小红书评论筛店来源 */}
                      {item.hasDianpingFacts ? (
                        <div className="space-y-0.5 min-w-0">
                          {(item.rating || item.price || revCountLabel || item.category) && (
                            <div className="flex flex-wrap items-center gap-1 text-[10.5px] min-w-0">
                              {item.rating && (
                                <span className="shrink-0 rounded-[4px] bg-[color-mix(in_oklab,var(--color-wait)_14%,white)] dark:bg-[color-mix(in_oklab,var(--color-wait)_26%,transparent)] px-1 py-0 font-mono text-[color-mix(in_oklab,var(--color-wait)_82%,black)] dark:text-[var(--color-wait)]">
                                  ★ {item.rating.toFixed(1)}
                                </span>
                              )}
                              {item.price && (
                                <span className="shrink-0 rounded-[4px] bg-surface-sunk px-1 py-0 font-mono text-text-muted">
                                  ¥{item.price}/人
                                </span>
                              )}
                              {revCountLabel && (
                                <span className="shrink-0 font-mono text-[10px] text-text-faint">
                                  {revCountLabel}
                                </span>
                              )}
                              {item.category && (
                                <span className="truncate text-[10.5px] text-text-faint">
                                  {item.category}
                                </span>
                              )}
                              {item.xhsCommentCount > 0 && (
                                <span
                                  style={kindVars(resolveHue('xhs'))}
                                  className={`shrink-0 rounded-[4px] px-1 py-0 text-[9.5px] leading-[15px] ${kindBadge}`}
                                >
                                  小红书评论×{item.xhsCommentCount}
                                </span>
                              )}
                            </div>
                          )}
                          {(item.address || item.region) && (
                            <div
                              title={item.address || item.region}
                              className="flex items-center gap-1 text-[10.5px] text-text-faint min-w-0"
                            >
                              <MapPin className="size-2.5 shrink-0" />
                              <span className="truncate">
                                {item.region && item.address && !item.address.includes(item.region)
                                  ? `${item.region} · ${item.address}`
                                  : item.address || item.region}
                              </span>
                            </div>
                          )}
                        </div>
                      ) : (
                        <div className="flex flex-wrap items-center gap-1 text-[10px]">
                          <span
                            style={kindVars(resolveHue('xhs'))}
                            className={`rounded-[4px] px-1.5 py-0 leading-[16px] ${kindBadge}`}
                          >
                            小红书评论提名{item.xhsCommentCount > 0 ? ` · ${item.xhsCommentCount}条` : ''}
                          </span>
                          <span className="rounded-[4px] bg-surface-sunk px-1.5 py-0 leading-[16px] text-text-faint">
                            待点评补全价格·评分·地址·实拍
                          </span>
                        </div>
                      )}

                      {/* 第三行：清洗后的真实食客口碑摘录 */}
                      <p
                        title={item.summary}
                        className="m-0 text-[11.5px] leading-[1.42] text-text-muted line-clamp-2"
                      >
                        {item.summary}
                      </p>
                    </div>
                  </div>

                  {/* 招牌菜品胶囊（点击可直达抽屉并定位对应菜品与食客评论） */}
                  {(item.dishChips.length > 0 ||
                    item.highlights.length > 0 ||
                    item.warnings.length > 0) && (
                    <div className="flex flex-wrap gap-1 pt-0.5">
                      {item.dishChips.map((dish, i) => (
                        <button
                          key={`d_${i}`}
                          type="button"
                          onClick={() => openDetailWithDish(item, dish.name)}
                          title={`查看「${dish.name}」菜品实拍与对应食客评价`}
                          style={kindVars(resolveHue('dianping'))}
                          className={`inline-flex max-w-full items-center gap-1 truncate rounded-[5px] border-none px-1.5 py-0 text-[10.5px] leading-[19px] cursor-pointer hover:opacity-85 transition-opacity ${kindBadge}`}
                        >
                          <Utensils className="size-2.5 shrink-0" />
                          <span className="truncate">{dish.name}</span>
                          {dish.mentionCount > 0 && (
                            <span className="shrink-0 opacity-75 font-mono text-[9.5px]">
                              ·{dish.mentionCount}评
                            </span>
                          )}
                        </button>
                      ))}
                      {item.highlights.map((h, i) => (
                        <span
                          key={`h_${i}`}
                          style={kindVars(resolveHue('web'))}
                          className={`max-w-full truncate rounded-[4px] px-1.5 py-0 text-[10.5px] leading-[18px] ${kindBadge}`}
                        >
                          {h}
                        </span>
                      ))}
                      {item.warnings.map((w, i) => (
                        <span
                          key={`w_${i}`}
                          style={kindVars(resolveHue('search'))}
                          className={`max-w-full truncate rounded-[4px] px-1.5 py-0 text-[10.5px] leading-[18px] ${kindBadge}`}
                        >
                          注意：{w}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                {/* 底部极简操作条：凸显实拍·菜品·评论对位入口 */}
                <div className="pt-1.5 border-t border-line/55 flex items-center justify-between gap-1">
                  <div className="flex items-center gap-1 min-w-0">
                    <button
                      type="button"
                      onClick={() => openDetailWithDish(item)}
                      className="inline-flex items-center gap-1 rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer transition-colors"
                    >
                      {hasRichDetail ? (
                        <>
                          <MessageSquareQuote className="size-3 text-[var(--color-wait)]" />
                          <span>
                            实拍·菜品
                            {item.photoCount > 0 || item.dishChips.length > 0
                              ? ` (${item.photoCount || item.dishChips.length})`
                              : ''}
                          </span>
                        </>
                      ) : (
                        <>
                          <Store className="size-3" />
                          <span>门店档案</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => onAddToCompare?.(item.rawRec, item.matchedProfile)}
                      className="inline-flex items-center gap-1 rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer transition-colors"
                    >
                      <GitCompare className="size-3" />
                      <span>对比</span>
                    </button>
                    {onTogglePin && (
                      <button
                        type="button"
                        onClick={() => onTogglePin(item.rawRec, item.matchedProfile, item.id)}
                        title="加入或移出行程备选篮，用于动态路线、营业时间窗与多人汇合推演"
                        className={`inline-flex items-center gap-0.5 rounded-[5px] border-none px-1.5 py-0.5 text-[11px] cursor-pointer transition-colors ${
                          pinnedIds.includes(item.id)
                            ? 'bg-blue-500/12 text-[#2563EB] font-[540]'
                            : 'bg-transparent hover:bg-surface-sunk text-text-muted hover:text-text'
                        }`}
                      >
                        {pinnedIds.includes(item.id) ? (
                          <>
                            <Check className="size-3" />
                            <span>已备选</span>
                          </>
                        ) : (
                          <>
                            <Plus className="size-3" />
                            <span>备选</span>
                          </>
                        )}
                      </button>
                    )}
                  </div>

                  <button
                    type="button"
                    onClick={() => onFollowUpShop?.(item.title)}
                    className="inline-flex items-center gap-0.5 rounded-[5px] bg-surface-sunk hover:bg-[var(--color-text)] text-text hover:text-[var(--color-surface-card)] border-none px-2 py-0.5 text-[11px] font-[500] cursor-pointer transition-colors"
                  >
                    <span>追问</span>
                    <ArrowRight className="size-2.5" />
                  </button>
                </div>
              </div>
            )
          })}
        </div>
      ) : viewMode === 'table' ? (
        /* 视图 2：结构化对比表格 */
        <div className="surface-card rounded-[var(--radius-card)] overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-[12px]">
              <thead>
                <tr className="border-b border-line bg-surface-sunk/65 text-[11px] font-[520] text-text-muted">
                  <th className="w-9 py-2 pl-3 pr-1.5 font-mono">#</th>
                  <th className="w-[196px] py-2 px-2">商户名称</th>
                  <th className="py-2 px-2">招牌菜品与食客口碑</th>
                  <th className="w-[96px] py-2 px-2 whitespace-nowrap">评分·人均</th>
                  <th className="w-[122px] py-2 pl-2 pr-3 text-right whitespace-nowrap">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line/55">
                {visibleItems.map((item) => (
                  <tr
                    key={item.id}
                    className="group/row hover:bg-surface-sunk/45 transition-colors"
                  >
                    <td className="py-2 pl-3 pr-1.5 font-mono text-[11px] text-text-faint align-middle">
                      {item.rank}
                    </td>
                    <td className="py-2 px-2 align-middle max-w-[200px]">
                      <div className="flex items-center gap-2 min-w-0">
                        <SafeShopThumb
                          src={item.coverImage}
                          alt={item.title}
                          size="sm"
                          onClick={() => openDetailWithDish(item)}
                        />
                        <div className="flex items-center gap-1 min-w-0">
                          <button
                            type="button"
                            onClick={() => openDetailWithDish(item)}
                            title={item.title}
                            className="truncate text-[12.5px] font-[550] text-text bg-transparent border-none p-0 cursor-pointer hover:underline text-left"
                          >
                            {item.title}
                          </button>
                          <button
                            type="button"
                            onClick={() =>
                              onToggleFavorite?.(item.id, item.title, {
                                id: item.id,
                                name: item.title,
                                cuisine: item.category,
                                rating: item.rating,
                                priceRange: item.price ? `¥${item.price}/人` : undefined,
                                location: item.address || item.region,
                                tags: [
                                  ...item.dishChips.map((d) => d.name),
                                  ...item.highlights,
                                ].slice(0, 5),
                              })
                            }
                            title={item.isFav ? '取消收藏' : '收藏'}
                            className="shrink-0 inline-flex size-4 items-center justify-center bg-transparent border-none p-0 text-text-faint hover:text-text cursor-pointer"
                          >
                            <Star
                              className={`size-2.5 ${
                                item.isFav
                                  ? 'fill-[var(--color-wait)] text-[var(--color-wait)]'
                                  : 'opacity-45 group-hover/row:opacity-100'
                              }`}
                            />
                          </button>
                        </div>
                      </div>
                    </td>
                    <td className="py-2 px-2 align-middle">
                      <div className="line-clamp-1 text-[12px] text-text-muted" title={item.summary}>
                        {item.dishChips.length > 0
                          ? `招牌：${item.dishChips.map((d) => d.name).join('、')} · ${item.summary}`
                          : item.summary}
                      </div>
                    </td>
                    <td className="py-2 px-2 align-middle whitespace-nowrap font-mono text-[11px] text-text-muted">
                      {item.rating || item.price ? (
                        <span>
                          {item.rating ? `★${item.rating.toFixed(1)}` : ''}
                          {item.rating && item.price ? ' · ' : ''}
                          {item.price ? `¥${item.price}` : ''}
                        </span>
                      ) : (
                        <span className="font-sans text-[11px] text-text-faint">评论实证</span>
                      )}
                    </td>
                    <td className="py-2 pl-2 pr-3 align-middle text-right whitespace-nowrap">
                      <div className="inline-flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={() => openDetailWithDish(item)}
                          className="rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
                        >
                          详情
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            onAddToCompare?.(item.rawRec, item.matchedProfile)
                          }
                          className="rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
                        >
                          对比
                        </button>
                        {onTogglePin && (
                          <button
                            type="button"
                            onClick={() => onTogglePin(item.rawRec, item.matchedProfile, item.id)}
                            className={`rounded-[5px] border-none px-1.5 py-0.5 text-[11px] cursor-pointer ${
                              pinnedIds.includes(item.id)
                                ? 'bg-blue-500/12 text-[#2563EB] font-[540]'
                                : 'bg-transparent hover:bg-surface-sunk text-text-muted hover:text-text'
                            }`}
                          >
                            {pinnedIds.includes(item.id) ? '已备选' : '+备选'}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => onFollowUpShop?.(item.title)}
                          className="rounded-[5px] bg-surface-sunk hover:bg-[var(--color-text)] text-text hover:text-[var(--color-surface-card)] border-none px-1.5 py-0.5 text-[11px] font-[500] cursor-pointer transition-colors"
                        >
                          追问
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        /* 视图 3：单行高密列表 */
        <div className="surface-card rounded-[var(--radius-card)] divide-y divide-line/60 overflow-hidden">
          {visibleItems.map((item) => (
            <div
              key={item.id}
              className="group/list flex items-center gap-2.5 px-3 py-2 hover:bg-surface-sunk/45 transition-colors min-w-0"
            >
              <span className="w-5 shrink-0 text-center font-mono text-[11px] text-text-faint">
                {item.rank}
              </span>

              <SafeShopThumb
                src={item.coverImage}
                alt={item.title}
                size="sm"
                onClick={() => openDetailWithDish(item)}
              />

              <button
                type="button"
                onClick={() => openDetailWithDish(item)}
                className="shrink-0 max-w-[165px] truncate text-[12.5px] font-[550] text-text bg-transparent border-none p-0 cursor-pointer hover:underline text-left"
              >
                {item.title}
              </button>

              {item.rating && (
                <span className="shrink-0 rounded-[4px] bg-[color-mix(in_oklab,var(--color-wait)_14%,white)] px-1 py-0 font-mono text-[10.5px] text-[color-mix(in_oklab,var(--color-wait)_82%,black)]">
                  ★{item.rating.toFixed(1)}
                </span>
              )}

              {item.price && (
                <span className="shrink-0 rounded-[4px] bg-surface-sunk px-1 py-0 font-mono text-[10.5px] text-text-muted">
                  ¥{item.price}
                </span>
              )}

              <span className="min-w-0 flex-1 truncate text-[12px] text-text-muted">
                {item.summary}
              </span>

              <div className="shrink-0 flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => openDetailWithDish(item)}
                  className="rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
                >
                  详情
                </button>
                <button
                  type="button"
                  onClick={() => onAddToCompare?.(item.rawRec, item.matchedProfile)}
                  className="rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
                >
                  对比
                </button>
                {onTogglePin && (
                  <button
                    type="button"
                    onClick={() => onTogglePin(item.rawRec, item.matchedProfile, item.id)}
                    className={`rounded-[5px] border-none px-1.5 py-0.5 text-[11px] cursor-pointer ${
                      pinnedIds.includes(item.id)
                        ? 'bg-blue-500/12 text-[#2563EB] font-[540]'
                        : 'bg-transparent hover:bg-surface-sunk text-text-muted hover:text-text'
                    }`}
                  >
                    {pinnedIds.includes(item.id) ? '已备选' : '+备选'}
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => onFollowUpShop?.(item.title)}
                  className="inline-flex items-center gap-0.5 rounded-[5px] bg-surface-sunk hover:bg-[var(--color-text)] text-text hover:text-[var(--color-surface-card)] border-none px-1.5 py-0.5 text-[11px] font-[500] cursor-pointer transition-colors"
                >
                  <span>追问</span>
                  <ArrowRight className="size-2.5" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* 渐进展开控制条 */}
      {!isFiltering && filteredItems.length > initialLimit && (
        <button
          type="button"
          onClick={() => setExpandedAll((prev) => !prev)}
          className="flex w-full items-center justify-center gap-1.5 rounded-[8px] border border-line/80 bg-surface-sunk/45 hover:bg-surface-sunk py-1.5 text-[11.5px] font-[480] text-text-muted hover:text-text cursor-pointer transition-colors"
        >
          {expandedAll ? (
            <>
              <span>收起其余商户（仅显示前 {initialLimit} 家）</span>
              <ChevronUp className="size-3.5" />
            </>
          ) : (
            <>
              <span>
                展开其余 {hiddenCount} 家候选商户（共 {filteredItems.length} 家）
              </span>
              <ChevronDown className="size-3.5" />
            </>
          )}
        </button>
      )}
    </div>
  )
}

function ViewTabButton({
  active,
  onClick,
  icon,
  label,
}: {
  active: boolean
  onClick: () => void
  icon: React.ReactNode
  label: string
}) {
  return (
    <button
      type="button"
      role="tab"
      aria-selected={active}
      onClick={onClick}
      className={`inline-flex items-center gap-1 rounded-[6px] border-none px-2 py-1 text-[11px] font-[480] cursor-pointer transition-all ${
        active
          ? 'bg-surface-card text-text shadow-[0_1px_2px_oklch(0%_0_0_/.06)]'
          : 'bg-transparent text-text-muted hover:text-text'
      }`}
    >
      {icon}
      <span>{label}</span>
    </button>
  )
}
