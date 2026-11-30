import React, { useEffect, useMemo, useState } from 'react'
import { Drawer } from 'antd'
import {
  ArrowUpRight,
  Camera,
  ChevronLeft,
  ChevronRight,
  Clock,
  Heart,
  MapPin,
  MessageSquareQuote,
  Phone,
  Send,
  Sparkles,
  Star,
  Store,
  Tag as TagIcon,
  Utensils,
  X,
} from 'lucide-react'
import { cleanSocialText, normalizeAveragePrice, normalizeShopRating } from '../../lib/food-text'
import { kindBadge, kindVars, resolveHue } from '../../lib/kind-color'
import type {
  ResearchProfileViewV1,
  ResearchRecommendationViewV1,
} from '../../shared/contracts/research'

interface ShopProfileDrawerProps {
  isOpen: boolean
  profile: ResearchProfileViewV1 | null
  recommendation?: ResearchRecommendationViewV1 | null
  onClose: () => void
  onFollowUp?: (shopName: string) => void
}

interface GalleryPhoto {
  url: string
  source: string
  sourceLabel: string
  caption: string
  author?: string
  dishName?: string | null
}

interface LinkedDishReview {
  reviewId: string
  source: string
  sourceLabel: string
  author: string
  rating?: number | null
  likes?: number
  snippet: string
  content: string
  images: string[]
  createdAt?: string
}

interface DishDetailView {
  name: string
  imageUrl?: string | null
  mentionCount: number
  summaryQuote: string
  sources: string[]
  matchedReviews: LinkedDishReview[]
}

interface FullReviewItem {
  reviewId: string
  source: 'dianping' | 'xhs' | string
  sourceLabel: string
  author: string
  rating?: number | null
  likes?: number
  scoreBreakdown?: Record<string, number>
  consumption?: string
  content: string
  createdAt?: string
  url?: string
  noteTitle?: string
  dishes: string[]
  images: string[]
}

function formatDateShort(iso?: string): string {
  if (!iso) return ''
  const d = iso.slice(0, 10)
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? d : ''
}

function HighlightedText({
  text,
  keyword,
}: {
  text: string
  keyword?: string | null
}) {
  if (!keyword || !text) return <>{text}</>
  const core = keyword.replace(/^(?:农乐园|每日现熬|招牌|秘制|特色)/, '').trim()
  const target = text.includes(keyword)
    ? keyword
    : core.length >= 2 && text.includes(core)
      ? core
      : ''
  if (!target) return <>{text}</>
  const parts = text.split(target)
  return (
    <>
      {parts.map((part, idx) => (
        <React.Fragment key={idx}>
          {part}
          {idx < parts.length - 1 && (
            <mark className="rounded-[3px] bg-[color-mix(in_oklab,var(--color-wait)_24%,transparent)] px-0.5 text-text font-[540]">
              {target}
            </mark>
          )}
        </React.Fragment>
      ))}
    </>
  )
}

export function ShopProfileDrawer({
  isOpen,
  profile,
  recommendation,
  onClose,
  onFollowUp,
}: ShopProfileDrawerProps) {
  const [brokenUrls, setBrokenUrls] = useState<Record<string, boolean>>({})
  const [selectedDishFilter, setSelectedDishFilter] = useState<string | null>(null)
  const [sourceFilter, setSourceFilter] = useState<'all' | 'dianping' | 'xhs'>('all')
  const [expandedDishes, setExpandedDishes] = useState<Record<string, boolean>>({})
  const [lightboxIdx, setLightboxIdx] = useState<number | null>(null)

  const focusDishFromCard = (recommendation as any)?._focusDish as string | undefined

  useEffect(() => {
    if (isOpen) {
      setSelectedDishFilter(focusDishFromCard || null)
      setSourceFilter('all')
      setLightboxIdx(null)
      if (focusDishFromCard) {
        setExpandedDishes({ [focusDishFromCard]: true })
      } else {
        setExpandedDishes({})
      }
    }
  }, [isOpen, profile?.profileId, recommendation?.recommendationId, focusDishFromCard])

  const markBroken = (url: string) => {
    setBrokenUrls((prev) => (prev[url] ? prev : { ...prev, [url]: true }))
  }

  const pAny: any = profile || (recommendation as any)?.shopProfile || {}
  const rAny: any = recommendation || {}
  const spAny: any = rAny.shopProfile || rAny.shop_profile || {}

  const shopName =
    cleanSocialText(profile?.name || recommendation?.title || spAny.name) || '店铺详情档案'
  const rating = normalizeShopRating(
    profile?.rating ?? rAny.rating ?? rAny.score ?? spAny.rating,
  )
  const price = normalizeAveragePrice(
    profile?.averagePrice ?? rAny.price ?? spAny.average_price,
  )
  const reviewCount: number | undefined =
    pAny.reviewCount ?? rAny.reviewCount ?? spAny.review_count
  const category = cleanSocialText(pAny.category || rAny.category || spAny.category || '')
  const region = cleanSocialText(pAny.region || rAny.region || spAny.region || '')
  const address = cleanSocialText(
    profile?.address || rAny.address || rAny.location || spAny.address || '',
  )
  const openingHours =
    profile?.openingHours ||
    rAny.openingHours ||
    spAny.opening_hours ||
    spAny.business_hours ||
    ''
  const phone = profile?.phone || rAny.phone || spAny.phone || ''
  const shopUrl = profile?.url || rAny.url || spAny.url || ''

  const scoreBreakdown: Record<string, number> = useMemo(() => {
    const raw =
      pAny.scoreBreakdown ||
      pAny.domainData?.scoreBreakdown ||
      rAny.scoreBreakdown ||
      spAny.score_breakdown ||
      {}
    return typeof raw === 'object' && raw !== null ? raw : {}
  }, [pAny, rAny, spAny])

  const promotions: Array<{ title?: string; url?: string }> = useMemo(() => {
    const raw = pAny.promotions || rAny.promotions || spAny.promotions || []
    return Array.isArray(raw)
      ? raw.filter((item: any) => item && (typeof item === 'string' || item.title))
      : []
  }, [pAny, rAny, spAny])

  const hasDianping = Boolean(
    pAny.providerId ||
      spAny.provider_id ||
      pAny.source === 'dianping' ||
      spAny.source === 'dianping',
  )

  const galleryPhotos = useMemo<GalleryPhoto[]>(() => {
    const canonKey = (u: string) =>
      u
        .trim()
        .replace(/^https?:\/\//i, '')
        .replace(/[?#].*$/, '')
        .replace(/[!@].*$/, '')
        .toLowerCase()

    const rawGallery: any[] =
      pAny.photoGallery ||
      pAny.domainData?.photoGallery ||
      rAny.photoGallery ||
      spAny.photo_gallery ||
      []
    const list: GalleryPhoto[] = []
    const seen = new Set<string>()

    for (const g of rawGallery) {
      const url = typeof g === 'string' ? g : g?.url
      if (!url || typeof url !== 'string' || brokenUrls[url]) continue
      const key = canonKey(url)
      if (seen.has(key)) continue
      seen.add(key)
      list.push({
        url,
        source: g?.source || (hasDianping ? 'dianping' : 'xhs'),
        sourceLabel:
          g?.sourceLabel ||
          (g?.source === 'xhs' || (!g?.source && !hasDianping) ? '小红书' : '大众点评'),
        caption: cleanSocialText(g?.caption || '') || '门店与菜品实拍',
        author: g?.author || '',
        dishName: g?.dishName || null,
      })
    }

    const fallbackUrls: any[] = [
      pAny.imageUrl,
      rAny.imageUrl,
      ...(Array.isArray(profile?.images) ? profile.images : []),
      ...(Array.isArray(rAny.images) ? rAny.images : []),
      ...(Array.isArray(spAny.images) ? spAny.images : []),
    ]
    for (const item of fallbackUrls) {
      const url = typeof item === 'string' ? item : item?.url
      if (!url || typeof url !== 'string' || brokenUrls[url]) continue
      const key = canonKey(url)
      if (seen.has(key)) continue
      seen.add(key)
      list.push({
        url,
        source: hasDianping ? 'dianping' : 'xhs',
        sourceLabel: hasDianping ? '大众点评' : '小红书',
        caption: list.length === 0 ? '门店封面实拍' : '门店实景与菜品',
      })
    }

    return list
  }, [pAny, rAny, spAny, profile?.images, brokenUrls, hasDianping])

  const dishDetails = useMemo<DishDetailView[]>(() => {
    const raw: any[] =
      pAny.dishDetails ||
      pAny.domainData?.dishDetails ||
      rAny.dishDetails ||
      spAny.dish_details ||
      []
    if (Array.isArray(raw) && raw.length > 0) {
      return raw
        .map((d: any) => {
          const name = cleanSocialText(typeof d === 'string' ? d : d?.name || '')
          if (!name) return null
          const img = d?.imageUrl && !brokenUrls[d.imageUrl] ? String(d.imageUrl) : null
          const matched: LinkedDishReview[] = Array.isArray(d?.matchedReviews)
            ? d.matchedReviews.map((mr: any, idx: number) => ({
                reviewId: String(mr?.reviewId || `mr_${idx}`),
                source: String(mr?.source || 'dianping'),
                sourceLabel:
                  mr?.sourceLabel || (mr?.source === 'xhs' ? '小红书' : '大众点评'),
                author: String(mr?.author || '食客'),
                rating: typeof mr?.rating === 'number' ? mr.rating : null,
                likes: typeof mr?.likes === 'number' ? mr.likes : undefined,
                snippet: cleanSocialText(mr?.snippet || mr?.content || ''),
                content: cleanSocialText(mr?.content || mr?.snippet || ''),
                images: (Array.isArray(mr?.images) ? mr.images : []).filter(
                  (u: string) => u && !brokenUrls[u],
                ),
                createdAt: mr?.createdAt || '',
              }))
            : []
          return {
            name,
            imageUrl: img,
            mentionCount: Number(d?.mentionCount ?? matched.length),
            summaryQuote:
              cleanSocialText(d?.summaryQuote || '') ||
              (hasDianping ? '大众点评推荐招牌菜品' : '探店笔记与食客实测提及菜品'),
            sources: Array.isArray(d?.sources) ? d.sources : [],
            matchedReviews: matched,
          }
        })
        .filter(Boolean) as DishDetailView[]
    }

    const fallbackNames: any[] =
      profile?.recommendedDishes ||
      pAny.dishRecommendations ||
      rAny.recommendedDishes ||
      spAny.recommended_dishes ||
      []
    return fallbackNames
      .map((item: any) => {
        const name = cleanSocialText(typeof item === 'string' ? item : item?.name || '')
        if (!name) return null
        return {
          name,
          imageUrl: null,
          mentionCount: 0,
          summaryQuote: hasDianping ? '大众点评食客推荐菜品' : '探店笔记与食客实测提及菜品',
          sources: hasDianping ? ['dianping'] : [],
          matchedReviews: [],
        }
      })
      .filter(Boolean) as DishDetailView[]
  }, [pAny, rAny, spAny, profile?.recommendedDishes, brokenUrls, hasDianping])

  const allReviews = useMemo<FullReviewItem[]>(() => {
    const raw: any[] =
      pAny.matchedReviews ||
      pAny.domainData?.matchedReviews ||
      rAny.matchedReviews ||
      spAny.matched_reviews ||
      []
    if (!Array.isArray(raw)) return []
    return raw
      .map((rev: any, idx: number) => {
        const content = cleanSocialText(rev?.content || '')
        const imgs = (Array.isArray(rev?.images) ? rev.images : []).filter(
          (u: string) => typeof u === 'string' && u && !brokenUrls[u],
        )
        if (!content && imgs.length === 0) return null
        return {
          reviewId: String(rev?.reviewId || `rev_${idx}`),
          source: String(rev?.source || 'dianping'),
          sourceLabel:
            rev?.sourceLabel || (rev?.source === 'xhs' ? '小红书' : '大众点评'),
          author: String(rev?.author || '食客'),
          rating: typeof rev?.rating === 'number' ? rev.rating : null,
          likes: typeof rev?.likes === 'number' ? rev.likes : undefined,
          scoreBreakdown:
            rev?.scoreBreakdown && typeof rev.scoreBreakdown === 'object'
              ? rev.scoreBreakdown
              : undefined,
          consumption: rev?.consumption || '',
          content,
          createdAt: rev?.createdAt || '',
          url: rev?.url || '',
          noteTitle: rev?.noteTitle || '',
          dishes: Array.isArray(rev?.dishes)
            ? rev.dishes.map((d: any) => cleanSocialText(String(d))).filter(Boolean)
            : [],
          images: imgs,
        }
      })
      .filter(Boolean) as FullReviewItem[]
  }, [pAny, rAny, spAny, brokenUrls])

  const filteredReviews = useMemo(() => {
    return allReviews.filter((rev) => {
      if (sourceFilter !== 'all' && rev.source !== sourceFilter) return false
      if (selectedDishFilter) {
        const core = selectedDishFilter
          .replace(/^(?:农乐园|每日现熬|招牌|秘制|特色)/, '')
          .trim()
        const hitTag = rev.dishes.includes(selectedDishFilter)
        const hitText =
          rev.content.includes(selectedDishFilter) ||
          (core.length >= 2 && rev.content.includes(core))
        if (!hitTag && !hitText) return false
      }
      return true
    })
  }, [allReviews, sourceFilter, selectedDishFilter])

  const dpReviewCountInFeed = useMemo(
    () => allReviews.filter((r) => r.source === 'dianping').length,
    [allReviews],
  )
  const xhsReviewCountInFeed = useMemo(
    () => allReviews.filter((r) => r.source === 'xhs').length,
    [allReviews],
  )

  const openPhotoLightbox = (targetUrl: string) => {
    const idx = galleryPhotos.findIndex((p) => p.url === targetUrl)
    if (idx >= 0) {
      setLightboxIdx(idx)
    }
  }

  if (!isOpen || (!profile && !recommendation)) return null

  const activeLightboxPhoto =
    lightboxIdx !== null && galleryPhotos[lightboxIdx] ? galleryPhotos[lightboxIdx] : null

  return (
    <>
      <Drawer
        open={isOpen}
        onClose={onClose}
        closable={false}
        size={540}
        styles={{
          header: { display: 'none' },
          body: { padding: 0, background: 'var(--color-surface)' },
        }}
      >
        <div className="flex h-full flex-col bg-surface text-text">
          {/* 1. 固定抽屉顶栏 */}
          <div className="shrink-0 border-b border-line bg-surface-card px-4 py-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-[8px] bg-[color-mix(in_oklab,var(--color-wait)_16%,white)] dark:bg-[color-mix(in_oklab,var(--color-wait)_26%,transparent)] text-[var(--color-wait)]">
                <Store className="size-4" />
              </span>
              <div className="min-w-0">
                <h2 className="m-0 truncate text-[14.5px] font-[600] text-text leading-tight">
                  {shopName}
                </h2>
                <div className="flex items-center gap-1.5 text-[11px] text-text-faint">
                  {category && <span>{category}</span>}
                  {category && region && <span>·</span>}
                  {region && <span>{region}</span>}
                  {!category && !region && <span>多源交叉核验门店档案</span>}
                </div>
              </div>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              {shopUrl && (
                <a
                  href={shopUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="btn-reject inline-flex items-center gap-1 rounded-[7px] px-2 py-1 text-[11.5px] text-text-muted hover:text-text no-underline"
                >
                  <span>大众点评</span>
                  <ArrowUpRight className="size-3" />
                </a>
              )}
              {onFollowUp && (
                <button
                  type="button"
                  onClick={() => {
                    onFollowUp(shopName)
                    onClose()
                  }}
                  className="inline-flex items-center gap-1 rounded-[7px] bg-[var(--color-text)] text-[var(--color-surface-card)] border-none px-2.5 py-1 text-[11.5px] font-[520] cursor-pointer hover:opacity-90 transition-opacity"
                >
                  <Send className="size-3" />
                  <span>追问此店</span>
                </button>
              )}
              <button
                type="button"
                onClick={onClose}
                aria-label="关闭门店档案"
                className="inline-flex size-7 items-center justify-center rounded-[7px] bg-transparent hover:bg-surface-sunk border-none text-text-muted hover:text-text cursor-pointer"
              >
                <X className="size-4" />
              </button>
            </div>
          </div>

          {/* 2. 可滚动主体内容区 */}
          <div className="flex-1 overflow-y-auto px-4 py-3.5 space-y-4">
            {/* A. 核心评分、分项打分与基础营业信息卡（大众点评权威门店档案 + 小红书评论筛店溯源） */}
            <section className="surface-card rounded-[12px] p-3 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
                  {xhsReviewCountInFeed > 0 && (
                    <span
                      style={kindVars(resolveHue('xhs'))}
                      className={`rounded-[4px] px-1.5 py-0.5 ${kindBadge}`}
                    >
                      小红书评论筛店 ({xhsReviewCountInFeed}条口碑)
                    </span>
                  )}
                  {hasDianping || Boolean(rating) || Boolean(price) ? (
                    <span
                      style={kindVars(resolveHue('dianping'))}
                      className={`rounded-[4px] px-1.5 py-0.5 ${kindBadge}`}
                    >
                      大众点评权威门店详情
                    </span>
                  ) : (
                    <span className="rounded-[4px] bg-surface-sunk px-1.5 py-0.5 text-text-faint">
                      仅小红书食客评论提名（大众点评未命中同城同店）
                    </span>
                  )}
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  {rating ? (
                    <div className="inline-flex items-baseline gap-1 rounded-[8px] bg-[color-mix(in_oklab,var(--color-wait)_15%,white)] dark:bg-[color-mix(in_oklab,var(--color-wait)_26%,transparent)] px-2.5 py-1">
                      <Star className="size-3.5 fill-[var(--color-wait)] text-[var(--color-wait)] self-center" />
                      <span className="font-mono text-[16px] font-[650] text-[color-mix(in_oklab,var(--color-wait)_85%,black)] dark:text-[var(--color-wait)]">
                        {rating.toFixed(1)}
                      </span>
                      <span className="text-[10.5px] text-text-muted">点评评分</span>
                    </div>
                  ) : (
                    <span className="rounded-[6px] bg-surface-sunk px-2 py-1 text-[11.5px] text-text-muted">
                      小红书评论口碑提名候选
                    </span>
                  )}

                  {price && (
                    <div className="rounded-[8px] bg-surface-sunk px-2.5 py-1 font-mono text-[13px] font-[560] text-text">
                      ¥{price}
                      <span className="ml-0.5 font-sans text-[10.5px] font-normal text-text-muted">
                        /人
                      </span>
                    </div>
                  )}

                  {typeof reviewCount === 'number' && reviewCount > 0 && (
                    <span className="font-mono text-[11.5px] text-text-muted">
                      {reviewCount.toLocaleString()} 条点评
                    </span>
                  )}
                </div>

                {/* 口味 / 环境 / 服务分项 */}
                {Object.keys(scoreBreakdown).length > 0 && (
                  <div className="flex items-center gap-2 rounded-[7px] bg-surface-sunk/80 px-2.5 py-1 text-[11px]">
                    {Object.entries(scoreBreakdown)
                      .slice(0, 3)
                      .map(([k, v]) => (
                        <span key={k} className="text-text-muted">
                          {k}{' '}
                          <strong className="font-mono font-[580] text-text">
                            {Number(v).toFixed(1)}
                          </strong>
                        </span>
                      ))}
                  </div>
                )}
              </div>

              {/* 地址 / 营业时间 / 电话 / 优惠 */}
              <div className="space-y-1.5 pt-1 border-t border-line/60 text-[12px]">
                {address && (
                  <div className="flex items-start gap-2 text-text-muted">
                    <MapPin className="size-3.5 shrink-0 mt-0.5 text-text-faint" />
                    <span className="text-text leading-snug">{address}</span>
                  </div>
                )}
                {openingHours && (
                  <div className="flex items-start gap-2 text-text-muted">
                    <Clock className="size-3.5 shrink-0 mt-0.5 text-text-faint" />
                    <span>营业时间：{openingHours}</span>
                  </div>
                )}
                {phone && (
                  <div className="flex items-center gap-2 text-text-muted">
                    <Phone className="size-3.5 shrink-0 text-text-faint" />
                    <span className="font-mono">{phone}</span>
                  </div>
                )}
                {promotions.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    <TagIcon className="size-3.5 shrink-0 text-[var(--color-wait)]" />
                    {promotions.slice(0, 2).map((promo: any, idx: number) => (
                      <span
                        key={idx}
                        style={kindVars(resolveHue('dianping'))}
                        className={`rounded-[4px] px-1.5 py-0.5 text-[10.5px] ${kindBadge}`}
                      >
                        {typeof promo === 'string' ? promo : promo.title}
                      </span>
                    ))}
                  </div>
                )}
                {!address && !openingHours && recommendation?.summary && (
                  <p className="m-0 text-[12px] text-text-muted leading-relaxed">
                    {cleanSocialText(recommendation.summary)}
                  </p>
                )}
              </div>
            </section>

            {/* B. 大众点评门店环境与菜品实拍图集（带来源角标与大图预览） */}
            {galleryPhotos.length > 0 && (
              <section className="space-y-2">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-1.5">
                    <Camera className="size-3.5 text-text-muted" />
                    <h3 className="m-0 text-[12.5px] font-[580] text-text">
                      大众点评门店与菜品实拍
                    </h3>
                    <span className="rounded-full bg-surface-sunk px-1.5 py-0 font-mono text-[10.5px] text-text-muted">
                      {galleryPhotos.length}
                    </span>
                  </div>
                  <span className="text-[10.5px] text-text-faint">点击图片可放大查看</span>
                </div>

                <div className="grid grid-cols-3 sm:grid-cols-4 gap-1.5">
                  {galleryPhotos.slice(0, 8).map((photo, idx) => {
                    const isLastOverlay = idx === 7 && galleryPhotos.length > 8
                    return (
                      <button
                        key={photo.url}
                        type="button"
                        onClick={() => setLightboxIdx(idx)}
                        className="group relative aspect-[4/3] w-full overflow-hidden rounded-[8px] border border-line/70 bg-surface-sunk p-0 cursor-pointer"
                      >
                        <img
                          src={photo.url}
                          alt={photo.caption}
                          loading="lazy"
                          referrerPolicy="no-referrer"
                          onError={() => markBroken(photo.url)}
                          className="size-full object-cover transition-transform duration-200 group-hover:scale-105"
                        />
                        <span className="absolute top-1 left-1 rounded-[4px] bg-black/60 px-1 py-0 text-[9.5px] leading-[15px] text-white backdrop-blur-[2px]">
                          {photo.sourceLabel}
                        </span>
                        {photo.dishName && (
                          <span className="absolute bottom-0 inset-x-0 truncate bg-gradient-to-t from-black/75 via-black/40 to-transparent px-1.5 pt-2 pb-0.5 text-left text-[10px] text-white">
                            {photo.dishName}
                          </span>
                        )}
                        {isLastOverlay && (
                          <div className="absolute inset-0 flex items-center justify-center bg-black/55 font-mono text-[13px] font-[600] text-white">
                            +{galleryPhotos.length - 8}
                          </div>
                        )}
                      </button>
                    )
                  })}
                </div>
              </section>
            )}

            {/* C. 招牌菜品 × 对应食客评价对位（核心体验：看这道菜长什么样 + 食客怎么评价它） */}
            {dishDetails.length > 0 && (
              <section className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <Utensils className="size-3.5 text-[var(--color-wait)]" />
                    <h3 className="m-0 text-[12.5px] font-[580] text-text">
                      招牌必点菜品 · 食客评论对位
                    </h3>
                    <span className="rounded-full bg-surface-sunk px-1.5 py-0 font-mono text-[10.5px] text-text-muted">
                      {dishDetails.length}
                    </span>
                  </div>
                  {selectedDishFilter && (
                    <button
                      type="button"
                      onClick={() => setSelectedDishFilter(null)}
                      className="bg-transparent border-none p-0 text-[11px] text-run hover:underline cursor-pointer"
                    >
                      显示全部菜品评价
                    </button>
                  )}
                </div>

                <div className="space-y-2">
                  {dishDetails.map((dish) => {
                    const isFocused = selectedDishFilter === dish.name
                    const isExpanded = Boolean(expandedDishes[dish.name])
                    const reviewsToShow = isExpanded
                      ? dish.matchedReviews
                      : dish.matchedReviews.slice(0, 2)

                    return (
                      <div
                        key={dish.name}
                        className={`surface-card rounded-[10px] p-2.5 transition-all ${
                          isFocused
                            ? 'ring-1 ring-[var(--color-wait)] bg-[color-mix(in_oklab,var(--color-wait)_5%,var(--color-surface-card))]'
                            : ''
                        }`}
                      >
                        <div className="flex items-start gap-2.5">
                          {/* 菜品实拍图（若有） */}
                          {dish.imageUrl ? (
                            <button
                              type="button"
                              onClick={() => openPhotoLightbox(dish.imageUrl!)}
                              title={`放大查看「${dish.name}」实拍`}
                              className="group relative size-[64px] shrink-0 overflow-hidden rounded-[8px] border border-line/70 bg-surface-sunk p-0 cursor-pointer"
                            >
                              <img
                                src={dish.imageUrl}
                                alt={dish.name}
                                loading="lazy"
                                referrerPolicy="no-referrer"
                                onError={() => markBroken(dish.imageUrl!)}
                                className="size-full object-cover transition-transform duration-200 group-hover:scale-105"
                              />
                            </button>
                          ) : (
                            <div className="flex size-[46px] shrink-0 items-center justify-center rounded-[8px] bg-surface-sunk text-text-faint">
                              <Utensils className="size-4" />
                            </div>
                          )}

                          <div className="flex-1 min-w-0 space-y-1">
                            <div className="flex items-center justify-between gap-1.5">
                              <div className="flex items-center gap-1.5 min-w-0">
                                <span className="truncate text-[13px] font-[580] text-text">
                                  {dish.name}
                                </span>
                                {dish.mentionCount > 0 && (
                                  <span
                                    style={kindVars(resolveHue('dianping'))}
                                    className={`shrink-0 rounded-[4px] px-1.5 py-0 text-[10px] leading-[17px] ${kindBadge}`}
                                  >
                                    {dish.mentionCount} 条评论提及
                                  </span>
                                )}
                              </div>

                              {dish.matchedReviews.length > 0 && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    setSelectedDishFilter(isFocused ? null : dish.name)
                                  }
                                  className={`shrink-0 rounded-[5px] border-none px-1.5 py-0.5 text-[10.5px] cursor-pointer transition-colors ${
                                    isFocused
                                      ? 'bg-[var(--color-wait)] text-white'
                                      : 'bg-surface-sunk text-text-muted hover:text-text'
                                  }`}
                                >
                                  {isFocused ? '已筛选' : '只看此菜'}
                                </button>
                              )}
                            </div>

                            {dish.matchedReviews.length === 0 ? (
                              <p className="m-0 text-[11.5px] text-text-muted">
                                {dish.summaryQuote}
                              </p>
                            ) : (
                              /* 直接展示与该菜品一一对应的真实食客评论摘录 */
                              <div className="space-y-1.5 pt-0.5">
                                {reviewsToShow.map((mr) => (
                                  <div
                                    key={mr.reviewId}
                                    className="rounded-[7px] bg-surface-sunk/70 px-2.5 py-1.5 space-y-1"
                                  >
                                    <div className="flex items-center justify-between gap-1 text-[10.5px]">
                                      <div className="flex items-center gap-1.5 min-w-0">
                                        <span
                                          style={kindVars(
                                            resolveHue(
                                              mr.source === 'xhs' ? 'xhs' : 'dianping',
                                            ),
                                          )}
                                          className={`shrink-0 rounded-[3px] px-1 py-0 text-[9.5px] leading-[15px] ${kindBadge}`}
                                        >
                                          {mr.sourceLabel}
                                        </span>
                                        <span className="truncate font-[500] text-text-muted">
                                          {mr.author}
                                        </span>
                                      </div>
                                      <div className="flex items-center gap-1.5 shrink-0 font-mono text-[10px] text-text-faint">
                                        {typeof mr.rating === 'number' && (
                                          <span className="text-[var(--color-wait)]">
                                            ★{mr.rating.toFixed(1)}
                                          </span>
                                        )}
                                        {typeof mr.likes === 'number' && mr.likes > 0 && (
                                          <span>♥ {mr.likes}</span>
                                        )}
                                      </div>
                                    </div>

                                    <p className="m-0 text-[11.5px] leading-[1.48] text-text">
                                      <HighlightedText
                                        text={mr.snippet || mr.content}
                                        keyword={dish.name}
                                      />
                                    </p>

                                    {mr.images.length > 0 && (
                                      <div className="flex items-center gap-1 pt-0.5">
                                        {mr.images.slice(0, 3).map((u) => (
                                          <button
                                            key={u}
                                            type="button"
                                            onClick={() => openPhotoLightbox(u)}
                                            className="size-9 overflow-hidden rounded-[5px] border border-line/60 bg-surface-card p-0 cursor-pointer"
                                          >
                                            <img
                                              src={u}
                                              alt={dish.name}
                                              loading="lazy"
                                              referrerPolicy="no-referrer"
                                              onError={() => markBroken(u)}
                                              className="size-full object-cover"
                                            />
                                          </button>
                                        ))}
                                      </div>
                                    )}
                                  </div>
                                ))}

                                {dish.matchedReviews.length > 2 && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setExpandedDishes((prev) => ({
                                        ...prev,
                                        [dish.name]: !isExpanded,
                                      }))
                                    }
                                    className="bg-transparent border-none p-0 text-[11px] text-text-muted hover:text-text cursor-pointer"
                                  >
                                    {isExpanded
                                      ? '收起部分评论'
                                      : `查看其余 ${dish.matchedReviews.length - 2} 条关于「${dish.name}」的食客评论`}
                                  </button>
                                )}
                              </div>
                            )}
                          </div>
                        </div>
                      </div>
                    )
                  })}
                </div>
              </section>
            )}

            {/* D. 跨平台真实食客评价全流（支持按平台与菜品联动过滤） */}
            {allReviews.length > 0 && (
              <section className="space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <MessageSquareQuote className="size-3.5 text-text-muted" />
                    <h3 className="m-0 text-[12.5px] font-[580] text-text">
                      食客实测评价原声
                    </h3>
                    <span className="rounded-full bg-surface-sunk px-1.5 py-0 font-mono text-[10.5px] text-text-muted">
                      {filteredReviews.length}/{allReviews.length}
                    </span>
                  </div>

                  {/* 平台过滤胶囊 */}
                  <div className="inline-flex items-center rounded-[7px] border border-line bg-surface-sunk p-0.5 text-[10.5px]">
                    <button
                      type="button"
                      onClick={() => setSourceFilter('all')}
                      className={`rounded-[5px] border-none px-2 py-0.5 cursor-pointer ${
                        sourceFilter === 'all'
                          ? 'bg-surface-card text-text font-[520]'
                          : 'bg-transparent text-text-muted hover:text-text'
                      }`}
                    >
                      全部 ({allReviews.length})
                    </button>
                    {dpReviewCountInFeed > 0 && (
                      <button
                        type="button"
                        onClick={() => setSourceFilter('dianping')}
                        className={`rounded-[5px] border-none px-2 py-0.5 cursor-pointer ${
                          sourceFilter === 'dianping'
                            ? 'bg-surface-card text-text font-[520]'
                            : 'bg-transparent text-text-muted hover:text-text'
                        }`}
                      >
                        大众点评 ({dpReviewCountInFeed})
                      </button>
                    )}
                    {xhsReviewCountInFeed > 0 && (
                      <button
                        type="button"
                        onClick={() => setSourceFilter('xhs')}
                        className={`rounded-[5px] border-none px-2 py-0.5 cursor-pointer ${
                          sourceFilter === 'xhs'
                            ? 'bg-surface-card text-text font-[520]'
                            : 'bg-transparent text-text-muted hover:text-text'
                        }`}
                      >
                        小红书 ({xhsReviewCountInFeed})
                      </button>
                    )}
                  </div>
                </div>

                {/* 菜品快捷筛选条 */}
                {dishDetails.some((d) => d.mentionCount > 0) && (
                  <div className="flex flex-wrap items-center gap-1">
                    <button
                      type="button"
                      onClick={() => setSelectedDishFilter(null)}
                      className={`rounded-full border px-2 py-0.5 text-[10.5px] cursor-pointer ${
                        !selectedDishFilter
                          ? 'border-[var(--color-text)] bg-[var(--color-text)] text-[var(--color-surface-card)]'
                          : 'border-line bg-surface-card text-text-muted hover:text-text'
                      }`}
                    >
                      全部评价
                    </button>
                    {dishDetails
                      .filter((d) => d.mentionCount > 0)
                      .map((d) => {
                        const active = selectedDishFilter === d.name
                        return (
                          <button
                            key={d.name}
                            type="button"
                            onClick={() =>
                              setSelectedDishFilter(active ? null : d.name)
                            }
                            className={`rounded-full border px-2 py-0.5 text-[10.5px] cursor-pointer ${
                              active
                                ? 'border-[var(--color-wait)] bg-[var(--color-wait)] text-white'
                                : 'border-line bg-surface-card text-text-muted hover:text-text'
                            }`}
                          >
                            #{d.name} ({d.mentionCount})
                          </button>
                        )
                      })}
                  </div>
                )}

                {/* 评价卡片列表 */}
                <div className="space-y-2">
                  {filteredReviews.map((rev) => (
                    <div
                      key={rev.reviewId}
                      className="surface-card rounded-[10px] p-3 space-y-2"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span
                            style={kindVars(
                              resolveHue(rev.source === 'xhs' ? 'xhs' : 'dianping'),
                            )}
                            className={`shrink-0 rounded-[4px] px-1.5 py-0 text-[10px] leading-[17px] ${kindBadge}`}
                          >
                            {rev.sourceLabel}
                          </span>
                          <span className="truncate text-[12px] font-[550] text-text">
                            {rev.author}
                          </span>
                          {rev.consumption && (
                            <span className="shrink-0 font-mono text-[10.5px] text-text-faint">
                              {rev.consumption}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-2 shrink-0 font-mono text-[11px]">
                          {typeof rev.rating === 'number' && (
                            <span className="text-[var(--color-wait)] font-[600]">
                              ★ {rev.rating.toFixed(1)}
                            </span>
                          )}
                          {typeof rev.likes === 'number' && rev.likes > 0 && (
                            <span className="inline-flex items-center gap-0.5 text-text-muted">
                              <Heart className="size-3" />
                              {rev.likes}
                            </span>
                          )}
                          {formatDateShort(rev.createdAt) && (
                            <span className="text-[10px] text-text-faint">
                              {formatDateShort(rev.createdAt)}
                            </span>
                          )}
                        </div>
                      </div>

                      {/* 该条评价提及的菜品标签 */}
                      {rev.dishes.length > 0 && (
                        <div className="flex flex-wrap gap-1">
                          {rev.dishes.map((dName) => (
                            <button
                              key={dName}
                              type="button"
                              onClick={() =>
                                setSelectedDishFilter(
                                  selectedDishFilter === dName ? null : dName,
                                )
                              }
                              className="inline-flex items-center gap-0.5 rounded-[4px] border border-line/70 bg-surface-sunk px-1.5 py-0 text-[10px] leading-[17px] text-text-muted hover:text-text cursor-pointer"
                            >
                              <Sparkles className="size-2.5 text-[var(--color-wait)]" />
                              {dName}
                            </button>
                          ))}
                        </div>
                      )}

                      <p className="m-0 whitespace-pre-line text-[12px] leading-[1.58] text-text">
                        <HighlightedText
                          text={rev.content}
                          keyword={selectedDishFilter}
                        />
                      </p>

                      {/* 评价附图 */}
                      {rev.images.length > 0 && (
                        <div className="flex flex-wrap gap-1.5 pt-0.5">
                          {rev.images.slice(0, 4).map((imgUrl) => (
                            <button
                              key={imgUrl}
                              type="button"
                              onClick={() => openPhotoLightbox(imgUrl)}
                              className="size-16 overflow-hidden rounded-[7px] border border-line/70 bg-surface-sunk p-0 cursor-pointer hover:opacity-90 transition-opacity"
                            >
                              <img
                                src={imgUrl}
                                alt="食客评价实拍"
                                loading="lazy"
                                referrerPolicy="no-referrer"
                                onError={() => markBroken(imgUrl)}
                                className="size-full object-cover"
                              />
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        </div>
      </Drawer>

      {/* 全屏高清实拍图预览 Lightbox */}
      {activeLightboxPhoto && lightboxIdx !== null && (
        <div
          role="dialog"
          aria-modal="true"
          onClick={() => setLightboxIdx(null)}
          className="fixed inset-0 z-[2000] flex flex-col items-center justify-center bg-black/85 p-4 backdrop-blur-[3px]"
        >
          <div
            onClick={(e) => e.stopPropagation()}
            className="relative flex max-h-[88vh] max-w-[90vw] flex-col items-center gap-2.5"
          >
            <div className="flex w-full items-center justify-between gap-3 text-white/90 text-[12px]">
              <div className="flex items-center gap-2 min-w-0">
                <span className="rounded bg-white/15 px-1.5 py-0.5 text-[11px]">
                  {activeLightboxPhoto.sourceLabel}
                </span>
                {activeLightboxPhoto.dishName && (
                  <span className="font-[560] text-amber-300">
                    #{activeLightboxPhoto.dishName}
                  </span>
                )}
                <span className="truncate text-white/80">
                  {activeLightboxPhoto.caption}
                </span>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <span className="font-mono text-[11px] text-white/70">
                  {lightboxIdx + 1} / {galleryPhotos.length}
                </span>
                <button
                  type="button"
                  onClick={() => setLightboxIdx(null)}
                  className="inline-flex size-7 items-center justify-center rounded-full bg-white/15 hover:bg-white/25 border-none text-white cursor-pointer"
                >
                  <X className="size-4" />
                </button>
              </div>
            </div>

            <div className="relative flex items-center justify-center">
              {galleryPhotos.length > 1 && (
                <button
                  type="button"
                  onClick={() =>
                    setLightboxIdx(
                      (lightboxIdx - 1 + galleryPhotos.length) % galleryPhotos.length,
                    )
                  }
                  className="absolute left-2 z-10 inline-flex size-9 items-center justify-center rounded-full bg-black/55 hover:bg-black/80 border-none text-white cursor-pointer"
                >
                  <ChevronLeft className="size-5" />
                </button>
              )}

              <img
                src={activeLightboxPhoto.url}
                alt={activeLightboxPhoto.caption}
                referrerPolicy="no-referrer"
                className="max-h-[76vh] max-w-[86vw] rounded-[10px] object-contain shadow-2xl"
              />

              {galleryPhotos.length > 1 && (
                <button
                  type="button"
                  onClick={() =>
                    setLightboxIdx((lightboxIdx + 1) % galleryPhotos.length)
                  }
                  className="absolute right-2 z-10 inline-flex size-9 items-center justify-center rounded-full bg-black/55 hover:bg-black/80 border-none text-white cursor-pointer"
                >
                  <ChevronRight className="size-5" />
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  )
}
