import { useCallback, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { streamChat, type SseFrame } from '../lib/stream'
import { inferToolKind, resolveHue } from '../lib/kind-hue'
import {
  cleanSocialText,
  normalizeAveragePrice,
  normalizeShopRating,
} from '../lib/food-text'
import {
  getCachedToolApprovalPrefs,
  resolveToolApprovalPolicy,
} from '../components/chat/turn-activity/toolApprovalPrefs'
import { startSearch } from '../api/searchApi'
import { storage } from '../shared/utils/storage'
import type { ToolCall, ToolStatus } from '../components/chat/ToolCard'

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  tools?: ToolCall[]
  recommendations?: any[]
  profiles?: any[]
  evidence?: any[]
  controversies?: any[]
  attachedContext?: { type: 'shop' | 'controversy'; title: string } | null
  isStreaming?: boolean
  error?: string
  createdAt: number
}

const STEP_META: Record<string, { name: string; kind: string; defaultLabel: string }> = {
  step1: { name: 'intent_parser', kind: 'think', defaultLabel: '解析就餐意图与地域约束' },
  step2: { name: 'xhs_mcp_search', kind: 'xhs', defaultLabel: '采集小红书真实笔记与食客评论' },
  step3: { name: 'candidate_extractor', kind: 'candidates', defaultLabel: '抽取并归一化候选门店实体' },
  step4: { name: 'evidence_verifier', kind: 'evidence', defaultLabel: '交叉比对评论证据链与争议焦点' },
  step5: { name: 'dianping_mcp_profile', kind: 'dianping', defaultLabel: '核验大众点评门店事实与人均档案' },
  step6: { name: 'report_synthesizer', kind: 'write', defaultLabel: '综合生成餐饮推荐与避坑报告' },
}

export function buildRecoveredResearchTools(
  summary: string,
  recCount: number,
): ToolCall[] {
  if (recCount <= 0 && !summary.includes('候选店铺') && !summary.includes('依据证据')) {
    return []
  }
  const evMatch = summary.match(/依据证据[:：]\s*(\d+)\s*条/)
  const evCount = evMatch?.[1]
  return [
    {
      id: 'step1',
      name: 'intent_parser',
      kind: 'think',
      hue: resolveHue('think'),
      label: STEP_META.step1!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: '意图解析完成',
    },
    {
      id: 'step2',
      name: 'xhs_mcp_search',
      kind: 'xhs',
      hue: resolveHue('xhs'),
      label: STEP_META.step2!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: evCount ? `采集并核验 ${evCount} 条评论证据` : '已完成笔记与评论采集',
    },
    {
      id: 'step3',
      name: 'candidate_extractor',
      kind: 'candidates',
      hue: resolveHue('candidates'),
      label: STEP_META.step3!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: `识别到 ${recCount} 家候选店铺`,
    },
    {
      id: 'step4',
      name: 'evidence_verifier',
      kind: 'evidence',
      hue: resolveHue('evidence'),
      label: STEP_META.step4!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: evCount ? `已登记 ${evCount} 条评论证据并去重` : '已完成证据登记与去重',
    },
    {
      id: 'step5',
      name: 'dianping_mcp_profile',
      kind: 'dianping',
      hue: resolveHue('dianping'),
      label: STEP_META.step5!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: '已关联门店基础档案',
    },
    {
      id: 'step6',
      name: 'report_synthesizer',
      kind: 'write',
      hue: resolveHue('write'),
      label: STEP_META.step6!.defaultLabel,
      status: 'completed',
      resultStatus: 'succeeded',
      result: `输出 ${recCount} 家核验推荐`,
    },
  ]
}

export function normalizeShopDedupKey(raw: string): string {
  return cleanSocialText(raw || '')
    .replace(/（/g, '(')
    .replace(/）/g, ')')
    .replace(/\(\s*\)/g, '')
    .replace(/[\s·\-_/、，。！!？?]+/g, '')
    .toLowerCase()
    .trim()
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
])

function rotr32(v: number, n: number): number {
  return (v >>> n) | (v << (32 - n))
}

/**
 * 与后端 `models.generate_restaurant_hash(name, tel)` 严格同构的同步 UTF-8 SHA256[:32]，
 * 确保流式阶段尚未携带 `id` 时也能算出与 PostgreSQL `restaurants.id` 完全一致的 32 位哈希。
 */
export function computeRestaurantHash32(name: string, tel?: string | null): string {
  const cleanName = (name || '').trim()
  if (!cleanName) return ''
  const cleanTel = tel && tel.trim() ? tel.trim() : ''
  const raw = cleanTel ? `${cleanName}:${cleanTel}` : cleanName

  const bytes = new TextEncoder().encode(raw)
  const bitLenHi = Math.floor((bytes.length * 8) / 0x100000000)
  const bitLenLo = (bytes.length * 8) >>> 0
  const padLen = ((bytes.length + 9 + 63) & ~63)
  const padded = new Uint8Array(padLen)
  padded.set(bytes)
  padded[bytes.length] = 0x80
  const view = new DataView(padded.buffer)
  view.setUint32(padLen - 8, bitLenHi, false)
  view.setUint32(padLen - 4, bitLenLo, false)

  let h0 = 0x6a09e667
  let h1 = 0xbb67ae85
  let h2 = 0x3c6ef372
  let h3 = 0xa54ff53a
  let h4 = 0x510e527f
  let h5 = 0x9b05688c
  let h6 = 0x1f83d9ab
  let h7 = 0x5be0cd19
  const w = new Uint32Array(64)

  for (let offset = 0; offset < padLen; offset += 64) {
    for (let i = 0; i < 16; i++) {
      w[i] = view.getUint32(offset + i * 4, false)
    }
    for (let i = 16; i < 64; i++) {
      const s0 = rotr32(w[i - 15]!, 7) ^ rotr32(w[i - 15]!, 18) ^ (w[i - 15]! >>> 3)
      const s1 = rotr32(w[i - 2]!, 17) ^ rotr32(w[i - 2]!, 19) ^ (w[i - 2]! >>> 10)
      w[i] = (w[i - 16]! + s0 + w[i - 7]! + s1) >>> 0
    }

    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7
    for (let i = 0; i < 64; i++) {
      const S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25)
      const ch = (e & f) ^ (~e & g)
      const temp1 = (h + S1 + ch + SHA256_K[i]! + w[i]!) >>> 0
      const S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22)
      const maj = (a & b) ^ (a & c) ^ (b & c)
      const temp2 = (S0 + maj) >>> 0

      h = g
      g = f
      f = e
      e = (d + temp1) >>> 0
      d = c
      c = b
      b = a
      a = (temp1 + temp2) >>> 0
    }

    h0 = (h0 + a) >>> 0
    h1 = (h1 + b) >>> 0
    h2 = (h2 + c) >>> 0
    h3 = (h3 + d) >>> 0
    h4 = (h4 + e) >>> 0
    h5 = (h5 + f) >>> 0
    h6 = (h6 + g) >>> 0
    h7 = (h7 + h) >>> 0
  }

  return [h0, h1, h2, h3]
    .map((v) => v.toString(16).padStart(8, '0'))
    .join('')
}

function isRealMerchantId(val: unknown): val is string {
  return typeof val === 'string' && val.trim().length > 0 && !/^rec_\d+$/i.test(val.trim())
}

export function resolveStableRestaurantId(item: any, fallbackIdx = 0): string {
  if (!item) return `rec_${fallbackIdx + 1}`
  const sp = item.shopProfile || item.shop_profile || {}
  const candidates = [
    item.id,
    item.restaurantId,
    item.restaurant_id,
    sp.id,
    item.recommendationId,
    item.profileRef,
  ]
  for (const cand of candidates) {
    if (isRealMerchantId(cand)) {
      return cand.trim()
    }
  }
  const rawName = String(item.name || item.title || sp.name || sp.shop_name || '').trim()
  if (rawName) {
    const hash32 = computeRestaurantHash32(rawName, item.tel)
    if (hash32) return hash32
  }
  return `rec_${fallbackIdx + 1}`
}

function extractCleanImageUrls(...sources: any[]): string[] {
  const urls: string[] = []
  const seen = new Set<string>()
  const pushOne = (val: any) => {
    if (!val) return
    if (typeof val === 'string') {
      const trimmed = val.trim()
      if (
        (trimmed.startsWith('http://') || trimmed.startsWith('https://')) &&
        !trimmed.includes('travelcube/') &&
        !trimmed.includes('codeman/') &&
        !trimmed.includes('cippiccenter/') &&
        !trimmed.includes('userheadpic') &&
        !trimmed.endsWith('.svg') &&
        !seen.has(trimmed)
      ) {
        seen.add(trimmed)
        urls.push(trimmed)
      }
      return
    }
    if (Array.isArray(val)) {
      for (const item of val) pushOne(item)
      return
    }
    if (typeof val === 'object') {
      const candidate =
        val.large_url || val.url || val.url_default || val.thumbnail_url || val.imageUrl || val.image_url
      if (candidate) pushOne(candidate)
    }
  }
  for (const src of sources) pushOne(src)
  return urls
}

export function mapBackendRestaurantsToCards(recList: any[]) {
  if (!Array.isArray(recList) || recList.length === 0) {
    return { recommendations: [], profiles: [] }
  }
  const dedupedRaw: any[] = []
  const seenKeys = new Set<string>()
  const seenIds = new Set<string>()
  for (const item of recList) {
    if (!item) continue
    const sp = item.shopProfile || item.shop_profile || {}
    const explicitId = isRealMerchantId(item.id)
      ? item.id.trim()
      : isRealMerchantId(item.restaurantId)
        ? item.restaurantId.trim()
        : null
    const key = normalizeShopDedupKey(item.title || item.name || sp.name || sp.shop_name || '')
    if (!key) continue
    if ((explicitId && seenIds.has(explicitId)) || seenKeys.has(key)) continue
    if (explicitId) seenIds.add(explicitId)
    seenKeys.add(key)
    dedupedRaw.push(item)
  }

  const recommendations: any[] = []
  const profiles: any[] = []

  dedupedRaw.forEach((r: any, idx: number) => {
    const sp = r.shopProfile || r.shop_profile || {}
    const stableId = resolveStableRestaurantId(r, idx)
    const rating = normalizeShopRating(sp.rating ?? sp.score ?? r.rating ?? r.score)
    const priceStr = normalizeAveragePrice(
      r.cost_per_person ??
        r.price ??
        r.averagePrice ??
        sp.average_price ??
        sp.averagePrice ??
        sp.cost_per_person,
    )
    const numericPrice = priceStr ? Number(priceStr) : undefined
    const rawTitle =
      cleanSocialText(r.title || r.name || sp.name || sp.shop_name) || `候选餐厅 ${idx + 1}`
    const rawSummary =
      cleanSocialText(
        r.summary ||
          r.one_liner ||
          (Array.isArray(r.pros) && r.pros[0]) ||
          (r.location || sp.address ? `地址：${r.location || sp.address}` : ''),
      ) || '基于多源食客评价交叉核验'

    const dishNames: string[] = Array.from(
      new Set(
        [
          ...(Array.isArray(r.recommendedDishes) ? r.recommendedDishes : []),
          ...(Array.isArray(sp.recommended_dishes) ? sp.recommended_dishes : []),
          ...(Array.isArray(sp.dishRecommendations) ? sp.dishRecommendations : []),
          ...((r.must_try || r.mustTry || []).map((m: any) =>
            typeof m === 'string' ? m : m?.name || '',
          )),
        ]
          .map((d: any) => cleanSocialText(typeof d === 'string' ? d : d?.name || ''))
          .filter(Boolean),
      ),
    )

    const rawDishDetails = Array.isArray(r.dishDetails) && r.dishDetails.length > 0
      ? r.dishDetails
      : Array.isArray(sp.dish_details) && sp.dish_details.length > 0
        ? sp.dish_details
        : (r.must_try || r.mustTry || [])
            .map((m: any) => {
              const name = cleanSocialText(typeof m === 'string' ? m : m?.name || '')
              if (!name) return null
              return {
                name,
                imageUrl: m?.img || m?.imageUrl || null,
                mentionCount: 0,
                summaryQuote: cleanSocialText(m?.reason || '') || '招牌推荐菜品',
                sources: [],
                matchedReviews: [],
              }
            })
            .filter(Boolean)

    const matchedReviews = Array.isArray(r.matchedReviews) && r.matchedReviews.length > 0
      ? r.matchedReviews
      : Array.isArray(sp.matched_reviews)
        ? sp.matched_reviews
        : []

    const photoGallery = Array.isArray(r.photoGallery) && r.photoGallery.length > 0
      ? r.photoGallery
      : Array.isArray(sp.photo_gallery)
        ? sp.photo_gallery
        : []

    const images = extractCleanImageUrls(
      r.imageUrl,
      sp.image_url,
      sp.imageUrl,
      r.images,
      sp.images,
      sp.photos,
      photoGallery,
      matchedReviews.flatMap((rev: any) => rev?.images || []),
    )
    const coverImage = images[0] || undefined

    const scoreBreakdown =
      (r.scoreBreakdown && Object.keys(r.scoreBreakdown).length > 0
        ? r.scoreBreakdown
        : sp.score_breakdown) || {}

    const reviewCountRaw = r.reviewCount ?? sp.review_count ?? sp.reviewCount
    const reviewCount =
      typeof reviewCountRaw === 'number' && Number.isFinite(reviewCountRaw)
        ? reviewCountRaw
        : typeof reviewCountRaw === 'string' && /^\d+$/.test(reviewCountRaw.trim())
          ? Number(reviewCountRaw.trim())
          : undefined

    const category = cleanSocialText(r.category || sp.category || '') || undefined
    const region = cleanSocialText(r.region || sp.region || sp.business_area || '') || undefined
    const address = cleanSocialText(r.location || r.address || sp.address || '') || undefined
    const openingHours =
      r.hours || r.openingHours || sp.opening_hours || sp.business_hours || sp.openingHours || undefined
    const phone = r.phone || sp.phone || undefined
    const url = r.url || sp.url || sp.source_url || undefined
    const promotions = Array.isArray(r.promotions)
      ? r.promotions
      : Array.isArray(sp.promotions)
        ? sp.promotions
        : []

    const rawHighlights = (
      Array.isArray(r.highlights) && r.highlights.length > 0
        ? r.highlights
        : dishNames.length > 0
          ? dishNames
          : Array.isArray(r.features) && r.features.length > 0
            ? r.features
            : Array.isArray(r.pros) && r.pros.length > 1
              ? r.pros.slice(1, 4)
              : []
    )
      .map((item: any) => cleanSocialText(typeof item === 'string' ? item : item?.name || ''))
      .filter((item: string) => Boolean(item) && item !== rawSummary && item !== rawTitle)
      .slice(0, 4)

    const warnings = (
      Array.isArray(r.warnings) && r.warnings.length > 0
        ? r.warnings
        : Array.isArray(r.cons) && r.cons.length > 0
          ? r.cons
          : Array.isArray(r.black_list || r.blackList) && (r.black_list || r.blackList).length > 0
            ? (r.black_list || r.blackList).map((b: any) =>
                typeof b === 'string' ? b : b?.name || '',
              )
            : []
    )
      .map((w: any) => cleanSocialText(String(w || '')))
      .filter(Boolean)

    const profileStatus =
      sp.status === 'complete' || rating || numericPrice || address || images.length > 0
        ? 'complete'
        : 'partial'

    const profileObj = {
      profileId: stableId,
      name: rawTitle,
      status: profileStatus,
      url,
      imageUrl: coverImage,
      images,
      rating,
      reviewCount,
      averagePrice: Number.isFinite(numericPrice) ? numericPrice : priceStr,
      category,
      region,
      address,
      openingHours,
      phone,
      promotions,
      tags: r.tags || sp.tags || [],
      recommendedDishes: dishNames,
      dishRecommendations: dishNames,
      dishDetails: rawDishDetails,
      matchedReviews,
      photoGallery,
      scoreBreakdown,
      domainData: {
        dishDetails: rawDishDetails,
        matchedReviews,
        photoGallery,
        scoreBreakdown,
      },
    }

    recommendations.push({
      id: stableId,
      recommendationId: stableId,
      title: rawTitle,
      rank: idx + 1,
      summary: rawSummary,
      highlights: rawHighlights,
      warnings,
      score: rating,
      rating,
      price: priceStr,
      reviewCount,
      category,
      region,
      address,
      openingHours,
      phone,
      url,
      imageUrl: coverImage,
      images,
      recommendedDishes: dishNames,
      dishDetails: rawDishDetails,
      matchedReviews,
      photoGallery,
      scoreBreakdown,
      confidence:
        r.confidence ?? (typeof r.score === 'number' && r.score <= 1 ? r.score : undefined),
      pros: (r.pros || []).map((p: string) => cleanSocialText(p)).filter(Boolean),
      features: (r.features || []).map((f: string) => cleanSocialText(f)).filter(Boolean),
      profileRef: stableId,
      shopProfile: profileObj,
    })
    profiles.push(profileObj)
  })

  return { recommendations, profiles }
}

const NEGATIVE_STANCE_RE =
  /(?:避雷|踩雷|排队久|等位久|偏咸|太咸|偏油|服务差|态度差|涨价|缺斤少两|不新鲜|预制|难吃|不推荐|吵闹|油腻)/

function inferEvidenceStance(
  explicitStance: unknown,
  text: string,
  rating?: number | null,
): 'positive' | 'negative' | 'neutral' | 'mixed' {
  if (
    explicitStance === 'positive' ||
    explicitStance === 'negative' ||
    explicitStance === 'neutral' ||
    explicitStance === 'mixed'
  ) {
    return explicitStance
  }
  if (typeof rating === 'number' && rating > 0 && rating <= 3.2) {
    return 'negative'
  }
  if (NEGATIVE_STANCE_RE.test(text)) {
    return /好吃|推荐|不错|香|入味/.test(text) ? 'mixed' : 'negative'
  }
  return 'positive'
}

export function buildStructuredEvidenceAndControversies(params: {
  rawRestaurants?: any[] | null
  recommendations?: any[] | null
  rawEvidence?: any[] | null
  rawControversies?: any[] | null
  summary?: string
}): { evidence: any[]; controversies: any[] } {
  const {
    rawRestaurants = [],
    recommendations = [],
    rawEvidence,
    rawControversies,
    summary = '',
  } = params

  const evidence: any[] = []
  const seenEvKeys = new Set<string>()

  const pushEvidence = (item: {
    evidenceId: string
    source: string
    excerpt: string
    title?: string | null
    stance?: 'positive' | 'negative' | 'neutral' | 'mixed'
    noteRef?: string | null
    commentRef?: string | null
    capturedAt?: string | null
    confidence?: number | null
  }) => {
    const cleanExcerpt = cleanSocialText(item.excerpt || '')
    if (!cleanExcerpt || cleanExcerpt.length < 3) return
    const dedupKey = `${(item.title || '').trim()}::${cleanExcerpt.slice(0, 80)}`
    if (seenEvKeys.has(dedupKey)) return
    seenEvKeys.add(dedupKey)
    evidence.push({
      ...item,
      excerpt: cleanExcerpt.slice(0, 600),
      title: item.title ? cleanSocialText(item.title) : null,
    })
  }

  // 1. 优先采用后端直接下发的结构化 evidence
  if (Array.isArray(rawEvidence) && rawEvidence.length > 0) {
    rawEvidence.forEach((ev: any, idx: number) => {
      if (!ev) return
      const excerpt = String(
        ev.excerpt || ev.quote || ev.content || ev.text || ev.summary || '',
      )
      const title =
        ev.title || ev.shopName || ev.shop_name || ev.restaurantName || ev.restaurant_name || null
      pushEvidence({
        evidenceId: String(ev.evidenceId || ev.evidence_id || ev.id || `ev_${idx + 1}`),
        source: String(ev.source || ev.platform || 'xhs_pc'),
        excerpt,
        title,
        stance: inferEvidenceStance(ev.stance, excerpt, ev.rating),
        noteRef: ev.noteRef || ev.note_ref || ev.noteId || null,
        commentRef: ev.commentRef || ev.comment_ref || ev.commentId || null,
        capturedAt: ev.capturedAt || ev.captured_at || ev.createdAt || null,
        confidence:
          typeof ev.confidence === 'number' && ev.confidence >= 0 && ev.confidence <= 1
            ? ev.confidence
            : null,
      })
    })
  }

  // 2. 当后端旧快照或兼容流未附带顶层 evidence 时，从当前轮商户卡片提取结构化评论证据
  const sourceCards =
    Array.isArray(rawRestaurants) && rawRestaurants.length > 0
      ? rawRestaurants
      : Array.isArray(recommendations)
        ? recommendations
        : []

  if (evidence.length === 0 && sourceCards.length > 0) {
    sourceCards.forEach((r: any, rIdx: number) => {
      if (!r) return
      const sp = r.shopProfile || r.shop_profile || {}
      const shopTitle = cleanSocialText(r.title || r.name || sp.name || sp.shop_name || '')
      if (!shopTitle) return
      const defaultConfidence =
        typeof r.confidence === 'number' && r.confidence > 0 && r.confidence <= 1
          ? r.confidence
          : 0.82
      const hasDpFacts = Boolean(
        normalizeShopRating(r.rating ?? sp.rating ?? r.score) ||
          r.address ||
          sp.address ||
          sp.provider_id,
      )
      const defaultSource = hasDpFacts && (!Array.isArray(r.source_notes) || r.source_notes.length === 0)
        ? 'dianping'
        : 'xhs_pc'

      // 2a. matchedReviews / comments / quotes
      const reviews = [
        ...(Array.isArray(r.matchedReviews) ? r.matchedReviews : []),
        ...(Array.isArray(sp.matched_reviews) ? sp.matched_reviews : []),
        ...(Array.isArray(r.comments) ? r.comments : []),
        ...(Array.isArray(r.quotes) ? r.quotes : []),
      ]
      reviews.forEach((rev: any, revIdx: number) => {
        const text =
          typeof rev === 'string'
            ? rev
            : String(rev?.content || rev?.snippet || rev?.quote || rev?.text || '')
        const src =
          typeof rev === 'object' && rev?.source
            ? String(rev.source)
            : defaultSource
        pushEvidence({
          evidenceId: `ev_rev_${rIdx + 1}_${revIdx + 1}`,
          source: src,
          title: `${shopTitle} · 食客实测原声`,
          excerpt: text,
          stance: inferEvidenceStance(rev?.stance, text, rev?.rating),
          commentRef: rev?.reviewId || rev?.id || null,
          noteRef: rev?.noteId || rev?.note_id || null,
          capturedAt: rev?.createdAt || rev?.capturedAt || null,
          confidence: defaultConfidence,
        })
      })

      // 2b. dishDetails / dishes / mustTry
      const dishes = [
        ...(Array.isArray(r.dishDetails) ? r.dishDetails : []),
        ...(Array.isArray(sp.dish_details) ? sp.dish_details : []),
        ...(Array.isArray(r.dishes) ? r.dishes : []),
        ...(Array.isArray(r.mustTry || r.must_try) ? (r.mustTry || r.must_try) : []),
      ]
      dishes.forEach((d: any, dIdx: number) => {
        if (!d || typeof d === 'string') return
        const dName = cleanSocialText(d.name || '')
        const dQuote = cleanSocialText(d.summaryQuote || d.reason || d.quote || '')
        if (
          dName &&
          dQuote &&
          dQuote !== '招牌推荐菜品' &&
          dQuote !== '大众点评推荐招牌菜品' &&
          dQuote !== '探店笔记与食客实测提及菜品'
        ) {
          pushEvidence({
            evidenceId: `ev_dish_${rIdx + 1}_${dIdx + 1}`,
            source: Array.isArray(d.sources) && d.sources[0] ? String(d.sources[0]) : defaultSource,
            title: `${shopTitle} · 招牌菜「${dName}」`,
            excerpt: dQuote,
            stance: inferEvidenceStance(undefined, dQuote),
            confidence: defaultConfidence,
          })
        }
        if (Array.isArray(d.matchedReviews)) {
          d.matchedReviews.slice(0, 2).forEach((mr: any, mIdx: number) => {
            const mrText = String(mr?.snippet || mr?.content || '')
            pushEvidence({
              evidenceId: `ev_dish_rev_${rIdx + 1}_${dIdx + 1}_${mIdx + 1}`,
              source: String(mr?.source || defaultSource),
              title: `${shopTitle} · 「${dName || '菜品'}」食客反馈`,
              excerpt: mrText,
              stance: inferEvidenceStance(undefined, mrText, mr?.rating),
              commentRef: mr?.reviewId || null,
              capturedAt: mr?.createdAt || null,
              confidence: defaultConfidence,
            })
          })
        }
      })

      // 2c. recommendReason / highlights / pros / summary
      const reasons = [
        r.recommendReason,
        r.recommend_reason,
        r.one_liner,
        r.oneLiner,
        r.summary,
        ...(Array.isArray(r.pros) ? r.pros : []),
        ...(Array.isArray(r.highlights) ? r.highlights : []),
      ]
      reasons.slice(0, 3).forEach((txt: any, pIdx: number) => {
        const cleanTxt = cleanSocialText(typeof txt === 'string' ? txt : '')
        if (
          cleanTxt &&
          cleanTxt.length >= 6 &&
          cleanTxt !== '基于多源食客评价交叉核验' &&
          cleanTxt !== '基于真实食客笔记与评论交叉核验'
        ) {
          pushEvidence({
            evidenceId: `ev_pro_${rIdx + 1}_${pIdx + 1}`,
            source: defaultSource,
            title: `${shopTitle} · 推荐依据`,
            excerpt: cleanTxt,
            stance: inferEvidenceStance('positive', cleanTxt),
            noteRef:
              Array.isArray(r.source_notes) && r.source_notes[0]
                ? String(r.source_notes[0])
                : null,
            confidence: defaultConfidence,
          })
        }
      })

      // 2d. warnings / cons / blackList / locationNote
      const caveats = [
        ...(Array.isArray(r.warnings) ? r.warnings : []),
        ...(Array.isArray(r.cons) ? r.cons : []),
        ...((Array.isArray(r.blackList || r.black_list) ? (r.blackList || r.black_list) : []).map(
          (b: any) => (typeof b === 'string' ? b : `${b?.name || ''} ${b?.reason || ''}`),
        )),
        r.locationNote,
        r.location_note,
      ]
      caveats.forEach((w: any, wIdx: number) => {
        const cleanW = cleanSocialText(typeof w === 'string' ? w : '')
        if (cleanW && cleanW.length >= 4) {
          pushEvidence({
            evidenceId: `ev_warn_${rIdx + 1}_${wIdx + 1}`,
            source: defaultSource,
            title: `${shopTitle} · 避坑与核验提示`,
            excerpt: cleanW,
            stance: 'negative',
            confidence: defaultConfidence,
          })
        }
      })
    })
  }

  // 3. 整理或派生 controversies
  const controversies: any[] = []
  if (Array.isArray(rawControversies) && rawControversies.length > 0) {
    rawControversies.forEach((c: any, idx: number) => {
      if (!c || !(c.topic || c.title || c.summary)) return
      controversies.push({
        controversyId: String(c.controversyId || c.controversy_id || c.id || `ctr_${idx + 1}`),
        topic: cleanSocialText(c.topic || c.title || '食客口碑分歧'),
        summary: cleanSocialText(c.summary || c.description || ''),
        status:
          c.status === 'resolved' || c.status === 'partially_resolved' || c.status === 'unresolved'
            ? c.status
            : 'unresolved',
        sides: Array.isArray(c.sides)
          ? c.sides.map((s: any, sIdx: number) => ({
              sideId: String(s?.sideId || s?.side_id || `side_${sIdx + 1}`),
              label: cleanSocialText(s?.label || (sIdx === 0 ? '支持方观点' : '审慎方观点')),
              summary: cleanSocialText(s?.summary || s?.text || ''),
              evidenceRefs: Array.isArray(s?.evidenceRefs) ? s.evidenceRefs : [],
            }))
          : [],
      })
    })
  }

  if (controversies.length === 0 && sourceCards.length > 0) {
    const unverifiedShops: string[] = []

    sourceCards.forEach((r: any, rIdx: number) => {
      if (!r) return
      const sp = r.shopProfile || r.shop_profile || {}
      const shopTitle = cleanSocialText(r.title || r.name || sp.name || '')
      if (!shopTitle) return

      const proItems = [
        ...(Array.isArray(r.pros) ? r.pros : []),
        ...(Array.isArray(r.highlights) ? r.highlights : []),
      ]
        .map((x: any) => cleanSocialText(String(x || '')))
        .filter(Boolean)

      const conItems = [
        ...(Array.isArray(r.warnings) ? r.warnings : []),
        ...(Array.isArray(r.cons) ? r.cons : []),
        ...((Array.isArray(r.blackList || r.black_list) ? (r.blackList || r.black_list) : []).map(
          (b: any) => cleanSocialText(typeof b === 'string' ? b : `${b?.name || ''} ${b?.reason || ''}`),
        )),
      ].filter(Boolean)

      if (proItems.length > 0 && conItems.length > 0) {
        controversies.push({
          controversyId: `ctr_tradeoff_${rIdx + 1}`,
          topic: `${shopTitle}：口碑亮点与就餐体验顾虑`,
          summary: `食客普遍认可其菜品特色，同时提醒注意排队或口味细节差异。`,
          status: 'partially_resolved',
          sides: [
            {
              sideId: `ctr_${rIdx + 1}_pro`,
              label: '食客推荐理由',
              summary: proItems.slice(0, 2).join('；'),
            },
            {
              sideId: `ctr_${rIdx + 1}_con`,
              label: '避坑与注意事项',
              summary: conItems.slice(0, 2).join('；'),
            },
          ],
        })
      }

      const locNote = cleanSocialText(r.locationNote || r.location_note || r.filter_reason || '')
      const gaps = Array.isArray(r.sourceGaps || r.source_gaps) ? (r.sourceGaps || r.source_gaps) : []
      if (locNote) {
        controversies.push({
          controversyId: `ctr_loc_${rIdx + 1}`,
          topic: `${shopTitle}：门店位置与商圈核对提示`,
          summary: locNote,
          status: 'unresolved',
          sides: [
            {
              sideId: `ctr_loc_${rIdx + 1}_a`,
              label: '笔记提及线索',
              summary: cleanSocialText(r.summary || shopTitle),
            },
            {
              sideId: `ctr_loc_${rIdx + 1}_b`,
              label: '位置核验提醒',
              summary: locNote,
            },
          ],
        })
      } else if (
        gaps.length > 0 ||
        (!normalizeShopRating(r.rating ?? sp.rating ?? r.score) && !(r.address || sp.address))
      ) {
        unverifiedShops.push(shopTitle)
      }
    })

    if (
      unverifiedShops.length > 0 ||
      /安全验证|待验证|暂未返回评分/.test(summary)
    ) {
      const sampleNames = unverifiedShops.slice(0, 3).join('、')
      controversies.push({
        controversyId: 'ctr_dianping_verification_gap',
        topic: '跨平台档案核验：部分门店待大众点评权威实况补全',
        summary: sampleNames
          ? `${sampleNames}${unverifiedShops.length > 3 ? ` 等 ${unverifiedShops.length} 家候选店` : ''}已有小红书食客评论提名，待大众点评安全验证恢复后补全精确评分、人均与营业时间。`
          : '大众点评当前处于安全验证降级状态，系统仅展示已核验缓存档案与小红书真实评论，绝不编造评分或人均。',
        status: 'unresolved',
        sides: [
          {
            sideId: 'ctr_dp_xhs',
            label: '小红书真实评论线索',
            summary: sampleNames
              ? `食客评论多次实名提及 ${sampleNames} 等门店口碑与必点菜。`
              : '已完成小红书多笔记食客评论交叉比对。',
          },
          {
            sideId: 'ctr_dp_gap',
            label: '大众点评档案状态',
            summary: '未命中本地权威缓存的门店暂缺实时星级与人均，建议出行前二次核对营业状态。',
          },
        ],
      })
    }
  }

  return {
    evidence: evidence.slice(0, 60),
    controversies: controversies.slice(0, 15),
  }
}

export function isDraftSessionId(id?: string | null): boolean {
  return !id || id.startsWith('draft_')
}

export interface UseChatOptions {
  threadId: string
  selectedModel?: string
  onSessionResolved?: (
    newSessionId: string,
    firstUserQuery: string,
    runId?: string,
    previousThreadId?: string,
  ) => void
  onRunStarted?: (sessionId: string, runId: string) => void
}

/**
 * 对话流状态管理（基于 TanStack Query `['messages', threadId]`）
 *
 * 性能铁律：流式帧到达时，仅克隆并替换最后一条 assistant 消息对象的引用，
 * 绝不重建历史消息引用，保证 100 字/秒流式输出与 50+ 轮长对话丝滑不掉帧。
 */
export function useChat({
  threadId,
  selectedModel,
  onSessionResolved,
  onRunStarted,
}: UseChatOptions) {
  const qc = useQueryClient()
  const abortRef = useRef<AbortController | null>(null)
  const spawningTimersRef = useRef<number[]>([])
  const approvalResolverRef = useRef<Map<string, (approved: boolean) => void>>(new Map())
  const runEpochRef = useRef(0)

  const queryKey = ['messages', threadId || 'draft'] as const

  const { data: messages = [] } = useQuery<ChatMessage[]>({
    queryKey,
    queryFn: () => {
      if (!threadId) return []
      return storage.get<ChatMessage[]>(`food_agent_chat_v2_${threadId}`, [])
    },
    staleTime: Infinity,
  })

  const isStreaming = messages.some((m) => m.role === 'assistant' && m.isStreaming)

  const updateMessages = useCallback(
    (targetThreadId: string, updater: (old: ChatMessage[]) => ChatMessage[], persist = false) => {
      const key = ['messages', targetThreadId || 'draft'] as const
      qc.setQueryData<ChatMessage[]>(key, (old = []) => {
        const next = updater(old)
        if (persist && targetThreadId && !isDraftSessionId(targetThreadId)) {
          if (next.length > 0) {
            storage.set(`food_agent_chat_v2_${targetThreadId}`, next)
          } else {
            storage.remove(`food_agent_chat_v2_${targetThreadId}`)
          }
        }
        return next
      })
    },
    [qc],
  )

  /** 只更新最后一条 assistant 消息引用（避免整列表重渲染） */
  const mutateLastAssistant = useCallback(
    (
      targetThreadId: string,
      assistantId: string,
      mutator: (draft: ChatMessage) => void,
      persist = false,
    ) => {
      updateMessages(
        targetThreadId,
        (old) => {
          if (old.length === 0) return old
          let idx = old.length - 1
          if (old[idx]?.id !== assistantId) {
            idx = old.findIndex((m) => m.id === assistantId)
          }
          if (idx < 0 || !old[idx]) return old
          const next = old.slice()
          const cloned: ChatMessage = { ...next[idx]! }
          mutator(cloned)
          next[idx] = cloned
          return next
        },
        persist,
      )
    },
    [updateMessages],
  )

  const stop = useCallback(() => {
    runEpochRef.current += 1
    for (const timer of spawningTimersRef.current) {
      window.clearTimeout(timer)
    }
    spawningTimersRef.current = []

    if (abortRef.current) {
      abortRef.current.abort()
      abortRef.current = null
    }

    for (const [, resolver] of approvalResolverRef.current) {
      resolver(false)
    }
    approvalResolverRef.current.clear()

    const activeKey = threadId || 'draft'
    updateMessages(
      activeKey,
      (old) =>
        old.map((m) =>
          m.role === 'assistant' && m.isStreaming
            ? {
                ...m,
                isStreaming: false,
                tools: m.tools?.map((t) =>
                  t.status === 'running' || t.status === 'spawning'
                    ? { ...t, status: 'completed', completedAt: Date.now() }
                    : t,
                ),
              }
            : m,
        ),
      !isDraftSessionId(threadId),
    )
  }, [threadId, updateMessages])

  const resetThread = useCallback(
    (targetThreadId?: string) => {
      qc.setQueryData<ChatMessage[]>(['messages', 'draft'], [])
      if (targetThreadId) {
        qc.setQueryData<ChatMessage[]>(['messages', targetThreadId], [])
        if (isDraftSessionId(targetThreadId)) {
          storage.remove(`food_agent_chat_v2_${targetThreadId}`)
        }
      }
    },
    [qc],
  )

  /** 审批 HITL 工具调用（支持允许 / 拒绝 / 永不允许拦截 `Blocked`） */
  const resolveToolApproval = useCallback(
    (toolId: string, approved: boolean, markBlocked = false) => {
      const activeKey = threadId || 'draft'
      updateMessages(
        activeKey,
        (old) =>
          old.map((m) => {
            if (!m.tools?.some((t) => t.id === toolId)) return m
            return {
              ...m,
              tools: m.tools.map((t) =>
                t.id === toolId
                  ? markBlocked
                    ? {
                        ...t,
                        approval: 'never',
                        approvalStatus: 'blocked',
                        status: 'completed',
                        resultStatus: 'cancelled',
                        completedAt: Date.now(),
                      }
                    : {
                        ...t,
                        approvalStatus: approved ? 'approved' : 'rejected',
                        status: approved ? 'running' : 'failed',
                        resultStatus: approved ? 'responding' : 'cancelled',
                        error: approved ? undefined : '用户已拒绝执行该高风险操作',
                        completedAt: approved ? undefined : Date.now(),
                      }
                  : t,
              ),
            }
          }),
        Boolean(threadId),
      )

      const resolver = approvalResolverRef.current.get(toolId)
      if (resolver) {
        approvalResolverRef.current.delete(toolId)
        resolver(approved)
      }
    },
    [threadId, updateMessages],
  )

  /** Lovable 无卡片内联回合活动流 + 四态 + Background task + TasksList + HITL 三档审批演示 (`/approval-demo`) */
  const runApprovalDemo = useCallback(async () => {
    const myEpoch = ++runEpochRef.current
    const activeKey = threadId || 'draft'
    const demoRunId = `run_${Date.now().toString(36)}`
    const userMsgId = crypto.randomUUID()
    const assistantId = crypto.randomUUID()

    updateMessages(activeKey, (old) => [
      ...old,
      {
        id: userMsgId,
        role: 'user',
        content: '/approval-demo 演示无卡片内联工具流（四态 · Background task · TasksList · HITL 审批）',
        createdAt: Date.now(),
      },
      {
        id: assistantId,
        role: 'assistant',
        content: '',
        tools: [],
        isStreaming: true,
        createdAt: Date.now(),
      },
    ])

    const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
    const toolWebId = `tool_web_${Date.now()}`
    const toolBgId = `tool_bg_${Date.now()}`
    const toolTodoId = `tool_todo_${Date.now()}`
    const toolHitlId = `tool_hitl_${Date.now()}`

    // 1. 挂载 `web_search`（GlobeFilledIcon · spawning 虚线圆 -> running shimmer -> completed --kind 实心勾）与 `Background task`（专属图标分支）
    mutateLastAssistant(activeKey, assistantId, (last) => {
      last.tools = [
        {
          id: toolWebId,
          name: 'web_search',
          kind: 'web',
          hue: resolveHue('web'),
          label: '联网检索静安寺商圈近期食客实测评价',
          target: '静安寺 · 本帮菜',
          status: 'spawning',
          run_id: demoRunId,
          args: { keyword: '静安寺 本帮菜 本地人', limit: 20 },
          startedAt: Date.now(),
        },
        {
          id: toolBgId,
          name: 'Background task',
          kind: 'bash',
          hue: resolveHue('bash'),
          label: '后台反水军样本比对守护任务',
          target: 'anti-spam-worker',
          status: 'spawning',
          run_id: demoRunId,
          startedAt: Date.now(),
        },
      ]
    })

    await sleep(320)
    if (runEpochRef.current !== myEpoch) return
    mutateLastAssistant(activeKey, assistantId, (last) => {
      last.tools = last.tools?.map((t) =>
        t.id === toolWebId || t.id === toolBgId
          ? { ...t, status: 'running', resultStatus: 'responding' }
          : t,
      )
    })

    await sleep(720)
    if (runEpochRef.current !== myEpoch) return
    mutateLastAssistant(activeKey, assistantId, (last) => {
      last.tools = [
        ...(last.tools ?? []).map((t) =>
          t.id === toolWebId
            ? {
                ...t,
                status: 'completed' as const,
                resultStatus: 'succeeded' as const,
                completedAt: Date.now(),
                result: '命中 18 篇笔记、142 条评论',
              }
            : t,
        ),
        {
          id: toolTodoId,
          name: 'todo',
          kind: 'todo',
          hue: resolveHue('todo'),
          label: '整理候选门店交叉核验清单',
          status: 'running',
          run_id: demoRunId,
          startedAt: Date.now(),
          tasks: [
            { id: 'tk_1', title: '剔除软广探店账号 4 篇', done: true },
            { id: 'tk_2', title: '核对大众点评包厢低消与排队时长', active: true },
            { id: 'tk_3', title: '归档高分共识候选餐厅 5 家', done: false },
          ],
        },
      ]
    })

    await sleep(650)
    if (runEpochRef.current !== myEpoch) return

    // 查询用户针对 `export_audit_bundle` 的三档偏好 (`always | ask | never`)
    const prefs =
      qc.getQueryData<any[]>(['user-tool-approval-prefs']) ?? getCachedToolApprovalPrefs()
    const policy = resolveToolApprovalPolicy(prefs, 'export_audit_bundle', 'ask')

    mutateLastAssistant(activeKey, assistantId, (last) => {
      last.tools = [
        ...(last.tools ?? []).map((t) => {
          if (t.id === toolBgId) {
            return {
              ...t,
              status: 'completed' as const,
              resultStatus: 'succeeded' as const,
              completedAt: Date.now(),
              result: '筛除 4 篇异常推广贴',
            }
          }
          if (t.id === toolTodoId) {
            return {
              ...t,
              status: 'completed' as const,
              resultStatus: 'succeeded' as const,
              completedAt: Date.now(),
              result: '3/3 清单核对完毕',
              tasks: t.tasks?.map((tk) => ({ ...tk, done: true, active: false })),
            }
          }
          return t
        }),
        {
          id: toolHitlId,
          name: 'export_audit_bundle',
          kind: 'write',
          hue: resolveHue('write'),
          label: '写入探店核验证据包至工作区报告',
          target: 'reports/jingan-bistro-audit.md',
          status: policy === 'never' ? 'completed' : 'running',
          run_id: demoRunId,
          approval: policy,
          requiresApproval: policy === 'ask',
          approvalStatus:
            policy === 'never'
              ? 'blocked'
              : policy === 'always'
                ? 'approved'
                : 'pending',
          hitlCategory: 'hitl-project-edit',
          riskReason: '将向工作区写入 Markdown 核验报告文件，支持单次允许、始终自动放行或拦截。',
          args: { path: 'reports/jingan-bistro-audit.md', includeRawComments: true },
          startedAt: Date.now(),
          completedAt: policy === 'never' ? Date.now() : undefined,
        },
      ]
    })

    let approved = policy === 'always'
    if (policy === 'ask') {
      approved = await new Promise<boolean>((resolve) => {
        approvalResolverRef.current.set(toolHitlId, resolve)
      })
    }
    if (runEpochRef.current !== myEpoch) return

    let replyText: string
    if (policy === 'never') {
      replyText =
        '根据你的工具偏好策略（`never`），高风险文件写入已被自动拦截并标记为 `Blocked`，其余只读检索已完成。'
    } else if (approved) {
      await sleep(550)
      if (runEpochRef.current !== myEpoch) return
      mutateLastAssistant(activeKey, assistantId, (last) => {
        last.tools = last.tools?.map((t) =>
          t.id === toolHitlId
            ? {
                ...t,
                status: 'completed',
                resultStatus: 'succeeded',
                completedAt: Date.now(),
                result: '已写入 4.8 KB 核验报告',
              }
            : t,
        )
      })
      replyText =
        '已完成全部回合工具调用并写入证据报告。上方内联活动流已在完成后自动收拢为无框单行摘要，点击可展开查看各自 `--kind` 派生色状态、任务清单与耗时总结条。'
    } else {
      replyText =
        '已按你的选择中止高风险写入操作，未改动任何工作区文件。你可以随时继续探店问答。'
    }

    // 发丝级增量逐字流式输出正文
    for (const ch of Array.from(replyText)) {
      if (runEpochRef.current !== myEpoch) return
      mutateLastAssistant(activeKey, assistantId, (last) => {
        last.content += ch
      })
      await sleep(14)
    }

    mutateLastAssistant(
      activeKey,
      assistantId,
      (last) => {
        last.isStreaming = false
      },
      !isDraftSessionId(threadId),
    )
  }, [threadId, qc, updateMessages, mutateLastAssistant])

  /** 发送对话消息并建立 GET SSE 流式增量更新 */
  const send = useCallback(
    async (
      text: string,
      options?: {
        attachedContext?: { type: 'shop' | 'controversy'; title: string } | null
      },
    ) => {
      const trimmed = text.trim()
      if (!trimmed || isStreaming) return

      const myEpoch = ++runEpochRef.current
      const isNewBackendSession = isDraftSessionId(threadId)
      const backendSessionId = isNewBackendSession ? undefined : threadId
      const initialKey = threadId || 'draft'
      const userMsgId = crypto.randomUUID()
      const assistantId = crypto.randomUUID()

      const historyPayload = (qc.getQueryData<ChatMessage[]>(['messages', initialKey]) ?? [])
        .filter((m) => m.content.trim().length > 0)
        .map((m) => ({
          role: m.role,
          content: m.content,
        }))

      const fullPrompt = options?.attachedContext
        ? `[针对: ${options.attachedContext.title}] ${trimmed}`
        : trimmed

      // ① 立刻本地插入右侧用户气泡 + 左侧空 assistant 流式占位（零等待反馈）
      const userMessage: ChatMessage = {
        id: userMsgId,
        role: 'user',
        content: trimmed,
        attachedContext: options?.attachedContext ?? null,
        createdAt: Date.now(),
      }
      const assistantPlaceholder: ChatMessage = {
        id: assistantId,
        role: 'assistant',
        content: '',
        tools: [],
        isStreaming: true,
        createdAt: Date.now(),
      }

      updateMessages(
        initialKey,
        (old) => [...old, userMessage, assistantPlaceholder],
        !isNewBackendSession,
      )

      const controller = new AbortController()
      abortRef.current = controller

      let activeSessionId = backendSessionId || ''

      try {
        const res: any = await startSearch(
          fullPrompt,
          backendSessionId,
          selectedModel || undefined,
          historyPayload.length > 0 ? historyPayload : undefined,
        )
        if (controller.signal.aborted || runEpochRef.current !== myEpoch) {
          return
        }

        const payload = res?.data ?? res
        const resolvedSessionId: string = backendSessionId || payload?.sessionId || res?.sessionId
        const resolvedRunId: string | undefined = payload?.taskId || payload?.runId || undefined

        if (resolvedSessionId && resolvedSessionId !== threadId) {
          activeSessionId = resolvedSessionId
          const draftMsgs = qc.getQueryData<ChatMessage[]>(['messages', initialKey]) ?? [
            userMessage,
            assistantPlaceholder,
          ]
          qc.setQueryData<ChatMessage[]>(['messages', resolvedSessionId], draftMsgs)
          qc.setQueryData<ChatMessage[]>(['messages', initialKey], [])
          if (initialKey !== 'draft') {
            qc.setQueryData<ChatMessage[]>(['messages', 'draft'], [])
          }
          storage.set(`food_agent_chat_v2_${resolvedSessionId}`, draftMsgs)
          onSessionResolved?.(resolvedSessionId, trimmed, resolvedRunId, threadId)
        } else if (resolvedSessionId && resolvedRunId) {
          onRunStarted?.(resolvedSessionId, resolvedRunId)
        }

        const targetKey = activeSessionId || initialKey

        const handleFrame = (frame: SseFrame) => {
          const { event, data } = frame

          if (event === 'chunk' || event === 'text_chunk' || event === 'text_delta') {
            const delta =
              typeof data === 'string'
                ? data
                : (data?.delta ?? data?.text ?? data?.chunk ?? data?.content ?? '')
            if (delta) {
              mutateLastAssistant(targetKey, assistantId, (last) => {
                last.content += String(delta)
              })
            }
            return
          }

          if (event === 'step_start' || event === 'tool_start' || event === 'tool_call_start') {
            const stepId: string = data?.step || data?.id || `tool_${Date.now()}`
            const meta = STEP_META[stepId]
            const label: string = meta?.defaultLabel || data?.label || data?.message || '执行调研工具'
            const name: string = data?.name || meta?.name || stepId
            const kind: string = data?.kind || meta?.kind || inferToolKind(stepId, label)
            const hue: string = data?.hue || resolveHue(kind)
            const target: string | undefined = data?.target || trimmed.slice(0, 28)
            const frameStatus: ToolStatus =
              data?.status === 'spawning' ||
              data?.status === 'running' ||
              data?.status === 'completed' ||
              data?.status === 'failed'
                ? data.status
                : 'running'

            mutateLastAssistant(targetKey, assistantId, (last) => {
              const tools = (last.tools ?? []).slice()

              // 若后端携带了完整 6 步规划清单 (`data.steps`)，预挂载全部待执行子任务为 spawning 状态
              if (Array.isArray(data?.steps) && data.steps.length > 0) {
                for (const rawStep of data.steps) {
                  const sid = String(rawStep?.id || '')
                  if (!sid) continue
                  const smeta = STEP_META[sid]
                  const existing = tools.find((t) => t.id === sid)
                  if (!existing) {
                    const skind = smeta?.kind || inferToolKind(sid, rawStep.label || '')
                    const st: ToolStatus =
                      rawStep.status === 'done'
                        ? 'completed'
                        : rawStep.status === 'error'
                          ? 'failed'
                          : rawStep.status === 'loading' || sid === stepId
                            ? 'running'
                            : 'spawning'
                    tools.push({
                      id: sid,
                      name: smeta?.name || sid,
                      kind: skind,
                      hue: resolveHue(skind),
                      label: smeta?.defaultLabel || rawStep.label || sid,
                      target,
                      status: st,
                      resultStatus:
                        st === 'completed'
                          ? 'succeeded'
                          : st === 'failed'
                            ? 'failed'
                            : st === 'running'
                              ? 'responding'
                              : undefined,
                      startedAt: st === 'running' ? Date.now() : undefined,
                      completedAt: st === 'completed' ? Date.now() : undefined,
                      runId: resolvedRunId,
                      run_id: resolvedRunId,
                    })
                  }
                }
              }

              const existingIdx = tools.findIndex((t) => t.id === stepId)
              if (existingIdx >= 0 && tools[existingIdx]) {
                tools[existingIdx] = {
                  ...tools[existingIdx]!,
                  label: tools[existingIdx]!.label || label,
                  hue: tools[existingIdx]!.hue || hue,
                  status: frameStatus,
                  resultStatus: frameStatus === 'running' ? 'responding' : tools[existingIdx]!.resultStatus,
                  startedAt: tools[existingIdx]!.startedAt ?? Date.now(),
                  args: data?.args ?? tools[existingIdx]!.args,
                  tasks: data?.tasks ?? tools[existingIdx]!.tasks,
                  media: data?.media ?? tools[existingIdx]!.media,
                }
              } else {
                tools.push({
                  id: stepId,
                  name,
                  kind,
                  hue,
                  label,
                  target,
                  status: frameStatus,
                  resultStatus: frameStatus === 'running' ? 'responding' : undefined,
                  args: data?.args,
                  tasks: data?.tasks,
                  media: data?.media,
                  startedAt: Date.now(),
                  runId: data?.run_id || resolvedRunId,
                  run_id: data?.run_id || resolvedRunId,
                })
              }
              last.tools = tools
            })
            return
          }

          if (event === 'progress' || event === 'tool_update' || event === 'tool_call_update') {
            const msg = data?.message || data?.detail || data?.output
            const targetStep = data?.step || data?.stepId || data?.id
            const isToolItem = data?.kind === 'tool_item' || Boolean(data?.item_id)
            mutateLastAssistant(targetKey, assistantId, (last) => {
              if (!last.tools || last.tools.length === 0) return
              const hasOtherRunning = last.tools.some(
                (x) => x.status === 'running' && x.id !== targetStep,
              )
              last.tools = last.tools.map((t) => {
                const isMatch = targetStep
                  ? t.id === targetStep
                  : t.status === 'running'
                if (!isMatch) return t

                let nextTasks = data?.tasks ?? t.tasks
                if (isToolItem && data?.title) {
                  const itemId = String(
                    data.item_id || data.note_id || data.shop_name || `item_${Date.now()}`,
                  )
                  const existingTasks = Array.isArray(t.tasks) ? t.tasks.slice() : []
                  const foundIdx = existingTasks.findIndex((item) => item.id === itemId)
                  const nextEntry = {
                    id: itemId,
                    title: String(data.title),
                    done: Boolean(data.done),
                    active: Boolean(data.active),
                  }
                  if (foundIdx >= 0) {
                    existingTasks[foundIdx] = nextEntry
                  } else {
                    existingTasks.push(nextEntry)
                  }
                  nextTasks = existingTasks
                }

                // 若 step2 仍在运行而提前旁路捕获到 step3 的候选线索，保持 step3 为 spawning 但实时挂载线索列表
                const keepSpawning =
                  isToolItem && t.status === 'spawning' && hasOtherRunning && !data?.status
                const nextStatus: ToolStatus = keepSpawning
                  ? 'spawning'
                  : (data?.status || (t.status === 'completed' ? 'completed' : 'running'))

                return {
                  ...t,
                  status: nextStatus,
                  resultStatus:
                    data?.resultStatus ??
                    (nextStatus === 'completed'
                      ? 'succeeded'
                      : nextStatus === 'failed'
                        ? 'failed'
                        : 'responding'),
                  result: msg || t.result,
                  tasks: nextTasks,
                  media: data?.media ?? t.media,
                }
              })
            })
            return
          }

          if (event === 'step_done' || event === 'tool_result') {
            const stepId = data?.step || data?.id
            const ok = data?.ok !== false
            mutateLastAssistant(targetKey, assistantId, (last) => {
              if (!last.tools) return
              last.tools = last.tools.map((t) => {
                if (t.id !== stepId) return t
                const rawTasks = data?.tasks ?? t.tasks
                const finalizedTasks = Array.isArray(rawTasks)
                  ? (() => {
                      const hasFinishedNote = rawTasks.some(
                        (tk) => tk.done && !String(tk.title || '').includes('正在深挖评论'),
                      )
                      return hasFinishedNote
                        ? rawTasks.filter(
                            (tk) => !String(tk.title || '').includes('正在深挖评论'),
                          )
                        : rawTasks.map((tk) =>
                            tk.active || !tk.done
                              ? {
                                  ...tk,
                                  done: true,
                                  active: false,
                                  title: String(tk.title || '').replace(
                                    /·\s*正在深挖评论[….]*$/,
                                    '· 已检索笔记正文',
                                  ),
                                }
                              : tk,
                          )
                    })()
                  : rawTasks
                return {
                  ...t,
                  status: ok ? 'completed' : 'failed',
                  resultStatus:
                    data?.resultStatus ?? (ok ? 'succeeded' : 'failed'),
                  startedAt: t.startedAt ?? Date.now(),
                  completedAt: Date.now(),
                  result: data?.result ?? data?.message ?? t.result ?? '执行完成',
                  error: ok ? undefined : (data?.error || data?.message || '工具执行失败'),
                  tasks: finalizedTasks,
                  media: data?.media ?? t.media,
                }
              })
            })
            return
          }

          if (event === 'step_error') {
            const stepId = data?.step || data?.id
            mutateLastAssistant(targetKey, assistantId, (last) => {
              const errMsg = data?.error || data?.message || '工具调用异常'
              const resSt = String(errMsg).includes('超时') || String(errMsg).includes('timeout')
                ? 'timed_out'
                : 'failed'
              if (last.tools && last.tools.some((t) => t.id === stepId)) {
                last.tools = last.tools.map((t) =>
                  t.id === stepId
                    ? {
                        ...t,
                        status: 'failed',
                        resultStatus: resSt,
                        completedAt: Date.now(),
                        error: errMsg,
                      }
                    : t,
                )
              } else {
                const smeta = stepId ? STEP_META[stepId] : undefined
                const skind = smeta?.kind || inferToolKind(stepId, errMsg)
                last.tools = [
                  ...(last.tools ?? []),
                  {
                    id: stepId || `err_${Date.now()}`,
                    name: smeta?.name || stepId || 'research_step',
                    kind: skind,
                    hue: resolveHue(skind),
                    label: smeta?.defaultLabel || '步骤执行遇到异常',
                    status: 'failed',
                    resultStatus: resSt,
                    error: errMsg,
                    startedAt: Date.now(),
                    completedAt: Date.now(),
                    runId: resolvedRunId,
                    run_id: resolvedRunId,
                  },
                ]
              }
            })
            return
          }

          if (event === 'restaurant') {
            const item = data?.restaurant ?? data
            if (!item || !(item.name || item.title)) return
            mutateLastAssistant(targetKey, assistantId, (last) => {
              const currentRecs = (last.recommendations ?? []).slice()
              const currentProfiles = (last.profiles ?? []).slice()
              const incomingKey = normalizeShopDedupKey(item.name || item.title || '')
              if (!incomingKey) return
              const mapped = mapBackendRestaurantsToCards([item])
              const nextRec = mapped.recommendations[0]
              const nextProf = mapped.profiles[0]
              if (!nextRec) return

              const existingIdx = currentRecs.findIndex(
                (r) => normalizeShopDedupKey(r.title) === incomingKey,
              )
              if (existingIdx < 0) {
                const nextRank = currentRecs.length + 1
                const stableId = resolveStableRestaurantId(item, nextRank - 1)
                nextRec.id = stableId
                nextRec.rank = nextRank
                nextRec.recommendationId = stableId
                nextRec.profileRef = stableId
                currentRecs.push(nextRec)
                if (nextProf) {
                  nextProf.profileId = stableId
                  currentProfiles.push(nextProf)
                }
              } else {
                const prevRec: any = currentRecs[existingIdx]
                const stableId = isRealMerchantId(item?.id)
                  ? item.id.trim()
                  : isRealMerchantId(prevRec?.id)
                    ? prevRec.id
                    : isRealMerchantId(prevRec?.recommendationId)
                      ? prevRec.recommendationId
                      : resolveStableRestaurantId(item, existingIdx)
                nextRec.id = stableId
                nextRec.rank = prevRec.rank || existingIdx + 1
                nextRec.recommendationId = stableId
                nextRec.profileRef = stableId
                currentRecs[existingIdx] = { ...prevRec, ...nextRec }
                if (nextProf) {
                  nextProf.profileId = stableId
                  const pIdx = currentProfiles.findIndex(
                    (p) =>
                      p.profileId === stableId ||
                      normalizeShopDedupKey(p.name || '') === incomingKey,
                  )
                  if (pIdx >= 0) {
                    currentProfiles[pIdx] = { ...currentProfiles[pIdx], ...nextProf }
                  } else {
                    currentProfiles.push(nextProf)
                  }
                }
              }
              last.recommendations = currentRecs
              last.profiles = currentProfiles
              const derived = buildStructuredEvidenceAndControversies({
                recommendations: currentRecs,
                rawEvidence: last.evidence,
                rawControversies: last.controversies,
                summary: last.content,
              })
              last.evidence = derived.evidence
              last.controversies = derived.controversies
            })
            return
          }

          if (event === 'result') {
            mutateLastAssistant(
              targetKey,
              assistantId,
              (last) => {
                // 若此前已通过 chunk 逐字流式输出了正文，仅在为空、流截断（括号未闭合）或终态 Markdown 更完整时同步替换
                if (data?.summary) {
                  const nextSummary = String(data.summary)
                  const openParens = (last.content.match(/[（(]/g) || []).length
                  const closeParens = (last.content.match(/[）)]/g) || []).length
                  const isStreamTruncated =
                    openParens > closeParens ||
                    /[（(\-*｜：]$/.test(last.content.trim()) ||
                    (nextSummary.includes('\n- ') && !last.content.includes('\n- '))
                  if (!last.content || isStreamTruncated || nextSummary.length >= last.content.trim().length) {
                    last.content = nextSummary
                  }
                }
                const recList =
                  Array.isArray(data?.restaurants) && data.restaurants.length > 0
                    ? data.restaurants
                    : Array.isArray(data?.recommendations) && data.recommendations.length > 0
                      ? data.recommendations
                      : null
                if (recList) {
                  const mapped = mapBackendRestaurantsToCards(recList)
                  last.recommendations = mapped.recommendations
                  last.profiles = mapped.profiles
                }
                const derived = buildStructuredEvidenceAndControversies({
                  rawRestaurants: recList,
                  recommendations: last.recommendations,
                  rawEvidence: Array.isArray(data?.evidence) ? data.evidence : last.evidence,
                  rawControversies: Array.isArray(data?.controversies)
                    ? data.controversies
                    : last.controversies,
                  summary: last.content,
                })
                last.evidence = derived.evidence
                last.controversies = derived.controversies
              },
              true,
            )
            return
          }

          if (event === 'done') {
            mutateLastAssistant(
              targetKey,
              assistantId,
              (last) => {
                last.isStreaming = false
                last.tools = last.tools?.map((t) =>
                  t.status === 'running' || t.status === 'spawning'
                    ? { ...t, status: 'completed', completedAt: Date.now() }
                    : t,
                )
              },
              true,
            )
            return
          }

          if (event === 'error') {
            const errMsg =
              typeof data?.error === 'object'
                ? data.error.message
                : (data?.error || data?.message || '探店调研任务异常中断')
            mutateLastAssistant(
              targetKey,
              assistantId,
              (last) => {
                last.isStreaming = false
                last.error = String(errMsg)
                last.tools = last.tools?.map((t) =>
                  t.status === 'running' || t.status === 'spawning'
                    ? { ...t, status: 'failed', completedAt: Date.now(), error: String(errMsg) }
                    : t,
                )
              },
              true,
            )
          }
        }

        // ② 建立 GET SSE 流（含首帧计数重置与指数退避自动重连）
        await streamChat({
          url: `/v1/search/stream/${encodeURIComponent(activeSessionId)}`,
          onMessage: handleFrame,
          signal: controller.signal,
        })

        // 兜底确保流结束后收口状态并持久化
        mutateLastAssistant(
          targetKey,
          assistantId,
          (last) => {
            last.isStreaming = false
            last.tools = last.tools?.map((t) =>
              t.status === 'running' || t.status === 'spawning'
                ? { ...t, status: 'completed', completedAt: Date.now() }
                : t,
            )
          },
          true,
        )
      } catch (err: any) {
        if (err?.name === 'AbortError' || controller.signal.aborted) return
        const targetKey = activeSessionId || initialKey
        mutateLastAssistant(
          targetKey,
          assistantId,
          (last) => {
            last.isStreaming = false
            last.error = err?.message || '网络连接或服务异常，请点击重试'
            last.tools = last.tools?.map((t) =>
              t.status === 'running' || t.status === 'spawning'
                ? { ...t, status: 'failed', completedAt: Date.now(), error: err?.message || '连接中断' }
                : t,
            )
          },
          Boolean(activeSessionId),
        )
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null
        }
      }
    },
    [
      threadId,
      isStreaming,
      qc,
      selectedModel,
      updateMessages,
      mutateLastAssistant,
      onSessionResolved,
      onRunStarted,
    ],
  )

  const setHydratedMessages = useCallback(
    (targetThreadId: string, hydrated: ChatMessage[]) => {
      if (!targetThreadId) return
      qc.setQueryData<ChatMessage[]>(['messages', targetThreadId], hydrated)
      storage.set(`food_agent_chat_v2_${targetThreadId}`, hydrated)
    },
    [qc],
  )

  return {
    messages,
    isStreaming,
    send,
    stop,
    resetThread,
    runApprovalDemo,
    resolveToolApproval,
    setHydratedMessages,
    updateMessages,
  }
}
