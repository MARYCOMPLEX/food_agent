import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  Building2,
  Car,
  Clock,
  CloudSun,
  Compass,
  Footprints,
  LocateFixed,
  MapPin,
  Maximize2,
  Minimize2,
  Navigation,
  Plus,
  Minus,
  Star,
  Train,
  Users,
} from 'lucide-react'

export interface SpatialMarker {
  id: string
  order?: number
  name: string
  kind: 'origin' | 'friend' | 'hotel' | 'station' | 'restaurant' | string
  lng: number
  lat: number
  address?: string | null
  openingHours?: string | null
  rating?: number | null
  price?: string | null
  onlineQueue?: boolean
  queueStatus?: string | null
  badge?: string | null
}

export interface SpatialRoute {
  id: string
  label: string
  mode: string
  color: string
  distanceKm: number
  durationMin: number
  taxiCostYuan?: number | null
  walkingDistanceM?: number | null
  summary: string
  originName: string
  destinationName: string
  polyline: Array<[number, number]>
  approximateGeometry?: boolean
  steps?: string[]
}

export interface SpatialTimelineItem {
  time: string
  title: string
  detail: string
  riskLevel?: 'ok' | 'warn' | 'danger' | 'info' | string
}

export interface SpatialPlanData {
  coordinateSystem?: string
  clock?: {
    display?: string
    clock_hm?: string
    weekday_zh?: string
  }
  markers?: SpatialMarker[]
  routes?: SpatialRoute[]
  matrixCells?: Array<{
    origin_name: string
    destination_name: string
    distance_km: number
    duration_min: number
  }>
  timeline?: SpatialTimelineItem[]
  weather?: {
    city?: string
    weather?: string
    temperatureC?: number
    wind?: string
  } | null
  travelCards?: Array<{
    kind: string
    title: string
    detail: string
  }>
  hotelCandidates?: Array<{
    hotel_id?: number | string
    name: string
    brand?: string
    rating?: number | null
    review_count?: number | null
    price?: number | null
    within_budget?: boolean | null
    year_label?: string | null
    zone?: string | null
    address?: string | null
    longitude?: number | null
    latitude?: number | null
    has_king_bed?: boolean
    has_twin_bed?: boolean
    review_pros?: string[]
    review_caveats?: string[]
  }>
}

interface SpatialItineraryCanvasProps {
  plan: SpatialPlanData
  onSendFollowUp?: (prompt: string) => void
}

const TILE_SIZE = 256
const MIN_ZOOM = 9
const MAX_ZOOM = 17

function lngToWorldX(lng: number, zoom: number): number {
  return ((lng + 180) / 360) * TILE_SIZE * Math.pow(2, zoom)
}

function latToWorldY(lat: number, zoom: number): number {
  const clamped = Math.max(-85.0511, Math.min(85.0511, lat))
  const sinLat = Math.sin((clamped * Math.PI) / 180)
  return (
    (0.5 - Math.log((1 + sinLat) / (1 - sinLat)) / (4 * Math.PI)) *
    TILE_SIZE *
    Math.pow(2, zoom)
  )
}

function worldXToLng(wx: number, zoom: number): number {
  return (wx / (TILE_SIZE * Math.pow(2, zoom))) * 360 - 180
}

function worldYToLat(wy: number, zoom: number): number {
  const n = Math.PI - (2 * Math.PI * wy) / (TILE_SIZE * Math.pow(2, zoom))
  return (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)))
}

function computeFitView(
  coords: Array<[number, number]>,
  width: number,
  height: number,
): { centerLng: number; centerLat: number; zoom: number } {
  if (coords.length === 0) {
    return { centerLng: 120.095, centerLat: 30.87, zoom: 13 }
  }
  let minLng = Infinity
  let maxLng = -Infinity
  let minLat = Infinity
  let maxLat = -Infinity
  for (const [lng, lat] of coords) {
    if (!Number.isFinite(lng) || !Number.isFinite(lat)) continue
    if (lng < minLng) minLng = lng
    if (lng > maxLng) maxLng = lng
    if (lat < minLat) minLat = lat
    if (lat > maxLat) maxLat = lat
  }
  const centerLng = (minLng + maxLng) / 2
  const centerLat = (minLat + maxLat) / 2
  if (Math.abs(maxLng - minLng) < 1e-4 && Math.abs(maxLat - minLat) < 1e-4) {
    return { centerLng, centerLat, zoom: 15 }
  }
  const padW = Math.max(120, width - 96)
  const padH = Math.max(120, height - 96)
  for (let z = 16; z >= MIN_ZOOM; z--) {
    const dx = Math.abs(lngToWorldX(maxLng, z) - lngToWorldX(minLng, z))
    const dy = Math.abs(latToWorldY(minLat, z) - latToWorldY(maxLat, z))
    if (dx <= padW && dy <= padH) {
      return { centerLng, centerLat, zoom: z }
    }
  }
  return { centerLng, centerLat, zoom: MIN_ZOOM }
}

function modeLabel(mode: string): string {
  switch (mode) {
    case 'taxi':
      return '打车'
    case 'driving':
      return '驾车'
    case 'transit':
      return '公交/地铁'
    case 'walking':
      return '步行'
    case 'bicycling':
      return '骑行'
    default:
      return '路线'
  }
}

function markerAccent(kind: string): { bg: string; text: string; tag: string } {
  switch (kind) {
    case 'origin':
      return { bg: '#2563EB', text: '#FFFFFF', tag: '起' }
    case 'friend':
      return { bg: '#EA580C', text: '#FFFFFF', tag: '友' }
    case 'hotel':
      return { bg: '#7C3AED', text: '#FFFFFF', tag: '住' }
    case 'station':
      return { bg: '#0284C7', text: '#FFFFFF', tag: '站' }
    default:
      return { bg: '#DC2626', text: '#FFFFFF', tag: '食' }
  }
}

export function SpatialItineraryCanvas({
  plan,
  onSendFollowUp,
}: SpatialItineraryCanvasProps) {
  const markers = plan.markers ?? []
  const routes = plan.routes ?? []
  const timeline = plan.timeline ?? []
  const mapBoxRef = useRef<HTMLDivElement>(null)

  const [expanded, setExpanded] = useState(false)
  const [mapSize, setMapSize] = useState<{ w: number; h: number }>({ w: 460, h: 310 })
  const [activeRouteId, setActiveRouteId] = useState<string | null>(null)
  const [selectedMarkerId, setSelectedMarkerId] = useState<string | null>(null)
  const [tileErrorCount, setTileErrorCount] = useState(0)

  const allCoords = useMemo<Array<[number, number]>>(() => {
    const pts: Array<[number, number]> = []
    for (const m of markers) {
      if (Number.isFinite(m.lng) && Number.isFinite(m.lat)) {
        pts.push([m.lng, m.lat])
      }
    }
    for (const r of routes) {
      for (const pt of r.polyline ?? []) {
        if (Array.isArray(pt) && pt.length >= 2 && Number.isFinite(pt[0]) && Number.isFinite(pt[1])) {
          pts.push([pt[0], pt[1]])
        }
      }
    }
    return pts
  }, [markers, routes])

  const initialView = useMemo(
    () => computeFitView(allCoords, mapSize.w, mapSize.h),
    [allCoords, mapSize.w, mapSize.h],
  )

  const [view, setView] = useState(initialView)
  const dragStateRef = useRef<{
    dragging: boolean
    startX: number
    startY: number
    startWorldX: number
    startWorldY: number
  } | null>(null)

  useEffect(() => {
    setView(computeFitView(allCoords, mapSize.w, mapSize.h))
  }, [allCoords, mapSize.w, mapSize.h])

  useEffect(() => {
    const el = mapBoxRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect
      if (rect && rect.width > 80 && rect.height > 80) {
        setMapSize({ w: Math.round(rect.width), h: Math.round(rect.height) })
      }
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [expanded])

  const handleFitBounds = useCallback(() => {
    setSelectedMarkerId(null)
    setActiveRouteId(null)
    setView(computeFitView(allCoords, mapSize.w, mapSize.h))
  }, [allCoords, mapSize.w, mapSize.h])

  const handleZoom = useCallback((delta: number) => {
    setView((prev) => ({
      ...prev,
      zoom: Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, prev.zoom + delta)),
    }))
  }, [])

  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest('button')) return
    e.currentTarget.setPointerCapture(e.pointerId)
    dragStateRef.current = {
      dragging: true,
      startX: e.clientX,
      startY: e.clientY,
      startWorldX: lngToWorldX(view.centerLng, view.zoom),
      startWorldY: latToWorldY(view.centerLat, view.zoom),
    }
  }

  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const st = dragStateRef.current
    if (!st || !st.dragging) return
    const dx = e.clientX - st.startX
    const dy = e.clientY - st.startY
    const nextWx = st.startWorldX - dx
    const nextWy = st.startWorldY - dy
    setView((prev) => ({
      ...prev,
      centerLng: worldXToLng(nextWx, prev.zoom),
      centerLat: worldYToLat(nextWy, prev.zoom),
    }))
  }

  const onPointerUp = () => {
    dragStateRef.current = null
  }

  const centerWx = lngToWorldX(view.centerLng, view.zoom)
  const centerWy = latToWorldY(view.centerLat, view.zoom)
  const topLeftWx = centerWx - mapSize.w / 2
  const topLeftWy = centerWy - mapSize.h / 2

  const projectPoint = useCallback(
    (lng: number, lat: number): [number, number] => [
      lngToWorldX(lng, view.zoom) - topLeftWx,
      latToWorldY(lat, view.zoom) - topLeftWy,
    ],
    [view.zoom, topLeftWx, topLeftWy],
  )

  const visibleTiles = useMemo(() => {
    if (tileErrorCount > 6) return []
    const maxTileIdx = Math.pow(2, view.zoom)
    const startTileX = Math.floor(topLeftWx / TILE_SIZE)
    const endTileX = Math.floor((topLeftWx + mapSize.w) / TILE_SIZE)
    const startTileY = Math.max(0, Math.floor(topLeftWy / TILE_SIZE))
    const endTileY = Math.min(maxTileIdx - 1, Math.floor((topLeftWy + mapSize.h) / TILE_SIZE))
    const tiles: Array<{ key: string; url: string; left: number; top: number }> = []
    for (let tx = startTileX; tx <= endTileX; tx++) {
      const wrappedX = ((tx % maxTileIdx) + maxTileIdx) % maxTileIdx
      for (let ty = startTileY; ty <= endTileY; ty++) {
        const sub = ((wrappedX + ty) % 4) + 1
        tiles.push({
          key: `${view.zoom}_${tx}_${ty}`,
          url: `https://webrd0${sub}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=2&style=8&x=${wrappedX}&y=${ty}&z=${view.zoom}`,
          left: tx * TILE_SIZE - topLeftWx,
          top: ty * TILE_SIZE - topLeftWy,
        })
      }
    }
    return tiles
  }, [view.zoom, topLeftWx, topLeftWy, mapSize.w, mapSize.h, tileErrorCount])

  const selectedMarker = useMemo(
    () => markers.find((m) => m.id === selectedMarkerId) ?? null,
    [markers, selectedMarkerId],
  )

  const hasDangerRisk = timeline.some((t) => t.riskLevel === 'danger')
  const hasWarnRisk = timeline.some((t) => t.riskLevel === 'warn')

  return (
    <section
      aria-label="空间行程与路线沙盘"
      className="surface-card rounded-[var(--radius-card)] overflow-hidden border border-line"
    >
      {/* 1. 顶栏：实时时钟、天气、风险状态与展开控制 */}
      <div className="px-3.5 py-2.5 border-b border-line/70 bg-surface-sunk/40 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span className="inline-flex size-6 items-center justify-center rounded-[6px] bg-[#2563EB]/12 text-[#2563EB]">
            <Compass className="size-3.5" />
          </span>
          <span className="text-[12.5px] font-[560] text-text">空间路网与时间窗沙盘</span>
          {plan.clock?.display && (
            <span className="hidden sm:inline-flex items-center gap-1 rounded-full border border-line bg-surface-card px-2 py-0.5 font-mono text-[10.5px] text-text-muted">
              <Clock className="size-2.5" />
              {plan.clock.display}
            </span>
          )}
          {plan.weather?.weather && (
            <span className="hidden md:inline-flex items-center gap-1 rounded-full border border-line bg-surface-card px-2 py-0.5 text-[10.5px] text-text-muted">
              <CloudSun className="size-3 text-amber-500" />
              {plan.weather.city ? `${plan.weather.city} ` : ''}
              {plan.weather.weather}
              {plan.weather.temperatureC != null ? ` ${plan.weather.temperatureC}°C` : ''}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          {hasDangerRisk && (
            <span className="inline-flex items-center gap-1 rounded-full bg-red-500/12 px-2 py-0.5 text-[10.5px] font-[520] text-red-600 dark:text-red-400">
              <AlertTriangle className="size-3" />
              存在打烊冲突
            </span>
          )}
          {!hasDangerRisk && hasWarnRisk && (
            <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[10.5px] font-[520] text-amber-700 dark:text-amber-400">
              <AlertTriangle className="size-3" />
              临近截单窗口
            </span>
          )}
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            title={expanded ? '恢复紧凑分栏' : '展开大图模式'}
            className="btn-reject inline-flex items-center gap-1 rounded-[6px] px-2 py-0.5 text-[11px] cursor-pointer"
          >
            {expanded ? <Minimize2 className="size-3" /> : <Maximize2 className="size-3" />}
            <span>{expanded ? '分栏' : '大图'}</span>
          </button>
        </div>
      </div>

      {/* 2. 路线图例切换条（支持单人多段或双人汇合高亮） */}
      {routes.length > 0 && (
        <div className="px-3 py-2 border-b border-line/55 flex flex-wrap items-center gap-1.5 bg-surface-card">
          {routes.map((rt) => {
            const isSelected = activeRouteId === rt.id
            return (
              <button
                key={rt.id}
                type="button"
                onClick={() => {
                  setActiveRouteId((prev) => (prev === rt.id ? null : rt.id))
                  if (rt.polyline?.length >= 2) {
                    setView(computeFitView(rt.polyline, mapSize.w, mapSize.h))
                  }
                }}
                className={`inline-flex items-center gap-1.5 rounded-[7px] border px-2.5 py-1 text-[11px] cursor-pointer transition-all ${
                  isSelected
                    ? 'border-text bg-surface-sunk font-[540] text-text'
                    : 'border-line bg-surface-card text-text-muted hover:text-text'
                }`}
              >
                <span
                  className="size-2 rounded-full shrink-0"
                  style={{ backgroundColor: rt.color }}
                />
                <span className="truncate max-w-[180px]">{rt.label}</span>
                <span className="font-mono text-[10.5px] text-text">
                  {modeLabel(rt.mode)} {rt.durationMin}m
                </span>
                <span className="font-mono text-[10px] text-text-faint">
                  ({rt.distanceKm}km{rt.taxiCostYuan ? ` · ¥${rt.taxiCostYuan}` : ''})
                </span>
              </button>
            )
          })}
        </div>
      )}

      {/* 3. 主体：左 GCJ-02 交互式街区路网画布 + 右 动态时间轴与排队/营业提醒 */}
      <div
        className={`grid ${
          expanded || timeline.length === 0
            ? 'grid-cols-1'
            : 'grid-cols-1 md:grid-cols-12'
        }`}
      >
        {/* 地图视口 */}
        <div
          ref={mapBoxRef}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          onWheel={(e) => {
            e.preventDefault()
            handleZoom(e.deltaY < 0 ? 1 : -1)
          }}
          style={{ height: expanded ? 420 : 300, touchAction: 'none' }}
          className={`${
            expanded || timeline.length === 0 ? '' : 'md:col-span-7'
          } relative overflow-hidden bg-[#F3F5F8] dark:bg-[#141922] select-none cursor-grab active:cursor-grabbing`}
        >
          {/* GCJ-02 道路瓦片底图 */}
          <div className="absolute inset-0 pointer-events-none">
            {visibleTiles.map((tile) => (
              <img
                key={tile.key}
                src={tile.url}
                alt=""
                draggable={false}
                referrerPolicy="no-referrer"
                onError={() => setTileErrorCount((c) => c + 1)}
                style={{
                  position: 'absolute',
                  left: Math.round(tile.left),
                  top: Math.round(tile.top),
                  width: TILE_SIZE,
                  height: TILE_SIZE,
                }}
                className="max-w-none select-none dark:brightness-[0.82] dark:contrast-[1.08]"
              />
            ))}
          </div>

          {/* 离线/防火墙回退网格参考线 */}
          {visibleTiles.length === 0 && (
            <div
              className="absolute inset-0 opacity-40 pointer-events-none"
              style={{
                backgroundImage:
                  'linear-gradient(to right, rgba(148,163,184,0.22) 1px, transparent 1px), linear-gradient(to bottom, rgba(148,163,184,0.22) 1px, transparent 1px)',
                backgroundSize: '36px 36px',
              }}
            />
          )}

          {/* SVG 真实路网多色折线轨迹层 */}
          <svg
            width={mapSize.w}
            height={mapSize.h}
            className="absolute inset-0 pointer-events-none"
          >
            {routes.map((rt) => {
              if (!rt.polyline || rt.polyline.length < 2) return null
              const pts = rt.polyline
                .map(([lng, lat]) => {
                  const [x, y] = projectPoint(lng, lat)
                  return `${x.toFixed(1)},${y.toFixed(1)}`
                })
                .join(' ')
              const dimmed = activeRouteId !== null && activeRouteId !== rt.id
              return (
                <g key={rt.id} opacity={dimmed ? 0.28 : 0.96}>
                  <polyline
                    points={pts}
                    fill="none"
                    stroke="#FFFFFF"
                    strokeWidth={activeRouteId === rt.id ? 8 : 6.5}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                  <polyline
                    points={pts}
                    fill="none"
                    stroke={rt.color}
                    strokeWidth={activeRouteId === rt.id ? 5 : 3.8}
                    strokeDasharray={
                      rt.mode === 'walking' || rt.approximateGeometry ? '6 5' : undefined
                    }
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </g>
              )
            })}
          </svg>

          {/* 空间锚点图钉层 */}
          {markers.map((mk, idx) => {
            const [x, y] = projectPoint(mk.lng, mk.lat)
            if (x < -40 || x > mapSize.w + 40 || y < -40 || y > mapSize.h + 40) {
              return null
            }
            const accent = markerAccent(mk.kind)
            const isSelected = selectedMarkerId === mk.id
            return (
              <div
                key={mk.id}
                style={{
                  position: 'absolute',
                  left: Math.round(x),
                  top: Math.round(y),
                  transform: 'translate(-50%, -100%)',
                  zIndex: isSelected ? 30 : 10 + idx,
                }}
              >
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    setSelectedMarkerId((prev) => (prev === mk.id ? null : mk.id))
                  }}
                  className="group flex flex-col items-center bg-transparent border-none p-0 cursor-pointer"
                >
                  <span className="mb-0.5 max-w-[132px] truncate rounded-[5px] bg-white/92 dark:bg-slate-900/90 px-1.5 py-0.5 text-[10.5px] font-[550] text-slate-800 dark:text-slate-100 shadow-sm border border-black/10">
                    {mk.name}
                  </span>
                  <span
                    style={{ backgroundColor: accent.bg, color: accent.text }}
                    className={`inline-flex size-6 items-center justify-center rounded-full text-[10.5px] font-[600] shadow-md ring-2 ring-white transition-transform ${
                      isSelected ? 'scale-125' : 'group-hover:scale-110'
                    }`}
                  >
                    {mk.badge ? mk.badge.slice(0, 1) : accent.tag}
                  </span>
                </button>
              </div>
            )
          })}

          {/* 选中锚点浮层卡片 */}
          {selectedMarker && (
            <div className="absolute left-2.5 bottom-2.5 right-12 z-30 rounded-[8px] border border-line bg-surface-card/95 backdrop-blur-sm p-2.5 shadow-md text-[11.5px]">
              <div className="flex items-center justify-between gap-2">
                <span className="font-[560] text-text truncate">{selectedMarker.name}</span>
                {selectedMarker.rating && (
                  <span className="font-mono text-[11px] text-amber-600">
                    ★ {selectedMarker.rating}
                  </span>
                )}
              </div>
              {selectedMarker.address && (
                <div className="mt-0.5 text-text-muted truncate">{selectedMarker.address}</div>
              )}
              <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10.5px]">
                {selectedMarker.openingHours && (
                  <span className="rounded bg-surface-sunk px-1.5 py-0.5 text-text-muted">
                    营业：{selectedMarker.openingHours}
                  </span>
                )}
                {selectedMarker.onlineQueue && (
                  <span className="rounded bg-emerald-500/12 px-1.5 py-0.5 text-emerald-700 dark:text-emerald-400 font-[500]">
                    支持线上排号{selectedMarker.queueStatus ? ` · ${selectedMarker.queueStatus}` : ''}
                  </span>
                )}
              </div>
            </div>
          )}

          {/* 右下角地图缩放与复位控件 */}
          <div className="absolute right-2.5 bottom-2.5 z-20 flex flex-col gap-1">
            <button
              type="button"
              onClick={handleFitBounds}
              title="自适应全局视野"
              className="inline-flex size-7 items-center justify-center rounded-[6px] border border-line bg-surface-card/95 text-text shadow-sm hover:bg-surface-sunk cursor-pointer"
            >
              <LocateFixed className="size-3.5" />
            </button>
            <button
              type="button"
              onClick={() => handleZoom(1)}
              title="放大地图"
              className="inline-flex size-7 items-center justify-center rounded-[6px] border border-line bg-surface-card/95 text-text shadow-sm hover:bg-surface-sunk cursor-pointer"
            >
              <Plus className="size-3.5" />
            </button>
            <button
              type="button"
              onClick={() => handleZoom(-1)}
              title="缩小地图"
              className="inline-flex size-7 items-center justify-center rounded-[6px] border border-line bg-surface-card/95 text-text shadow-sm hover:bg-surface-sunk cursor-pointer"
            >
              <Minus className="size-3.5" />
            </button>
          </div>

          <div className="absolute left-2 top-2 z-10 rounded bg-white/80 dark:bg-slate-900/75 px-1.5 py-0.5 text-[9.5px] text-slate-600 dark:text-slate-300 pointer-events-none">
            GCJ-02 实测路网 · 拖拽/滚轮缩放
          </div>
        </div>

        {/* 右侧：时间轴节点、营业窗口校验与携程出行卡片 */}
        {timeline.length > 0 && (
          <div
            className={`${
              expanded ? 'border-t' : 'border-t md:border-t-0 md:border-l md:col-span-5'
            } border-line/70 p-3 bg-surface-card overflow-y-auto max-h-[300px] space-y-2.5`}
          >
            <div className="flex items-center justify-between">
              <span className="text-[11.5px] font-[550] text-text-muted">行程节点与营业时间窗</span>
              <span className="font-mono text-[10.5px] text-text-faint">{timeline.length} 节点</span>
            </div>

            <div className="space-y-2">
              {timeline.map((item, idx) => {
                const dotColor =
                  item.riskLevel === 'danger'
                    ? 'bg-red-500 ring-red-500/20'
                    : item.riskLevel === 'warn'
                      ? 'bg-amber-500 ring-amber-500/20'
                      : item.riskLevel === 'ok'
                        ? 'bg-emerald-500 ring-emerald-500/20'
                        : 'bg-blue-500 ring-blue-500/20'
                return (
                  <div
                    key={`${item.time}_${idx}`}
                    className={`rounded-[7px] border p-2 text-[11.5px] ${
                      item.riskLevel === 'danger'
                        ? 'border-red-500/35 bg-red-500/6'
                        : item.riskLevel === 'warn'
                          ? 'border-amber-500/35 bg-amber-500/6'
                          : 'border-line/65 bg-surface-sunk/35'
                    }`}
                  >
                    <div className="flex items-center gap-1.5">
                      <span className={`size-2 rounded-full ring-3 shrink-0 ${dotColor}`} />
                      {item.time && (
                        <span className="font-mono text-[11px] font-[600] text-text">
                          {item.time}
                        </span>
                      )}
                      <span className="font-[540] text-text truncate">{item.title}</span>
                    </div>
                    {item.detail && (
                      <p className="m-0 mt-1 pl-3.5 text-[11px] leading-relaxed text-text-muted">
                        {item.detail}
                      </p>
                    )}
                  </div>
                )
              })}
            </div>

            {plan.travelCards && plan.travelCards.length > 0 && (
              <div className="pt-1 border-t border-line/55 space-y-1">
                <span className="text-[10.5px] text-text-faint">协同出行参考（携程）</span>
                {plan.travelCards.map((tc, i) => (
                  <div
                    key={i}
                    className="flex items-center justify-between gap-2 rounded-[6px] bg-surface-sunk/55 px-2 py-1 text-[11px]"
                  >
                    <span className="inline-flex items-center gap-1 truncate text-text">
                      <Train className="size-3 text-text-muted shrink-0" />
                      {tc.title}
                    </span>
                    <span className="text-[10.5px] text-text-muted shrink-0">{tc.detail}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 3.5 携程候选酒店与真实住客评价对比栏（点击可在地图居中高亮） */}
      {Array.isArray(plan.hotelCandidates) && plan.hotelCandidates.length > 0 && (
        <div className="px-3.5 py-3 border-t border-line/65 bg-surface-card space-y-2">
          <div className="flex items-center justify-between">
            <span className="inline-flex items-center gap-1.5 text-[11.5px] font-[560] text-text">
              <Building2 className="size-3.5 text-[#7C3AED]" />
              携程候选酒店对比（含实时房价、开业/装修年份与住客口碑）
            </span>
            <span className="text-[10.5px] text-text-faint">点击卡片定位地图</span>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
            {plan.hotelCandidates.slice(0, 4).map((hc, idx) => {
              const bedLabel = [
                hc.has_king_bed ? '大床' : '',
                hc.has_twin_bed ? '双床' : '',
              ]
                .filter(Boolean)
                .join('/')
              return (
                <button
                  key={`${hc.hotel_id ?? idx}`}
                  type="button"
                  onClick={() => {
                    if (typeof hc.longitude === 'number' && typeof hc.latitude === 'number') {
                      const matchedMk = markers.find(
                        (m) =>
                          m.kind === 'hotel' &&
                          (m.name === hc.name ||
                            (Math.abs(m.lng - hc.longitude!) < 0.002 &&
                              Math.abs(m.lat - hc.latitude!) < 0.002)),
                      )
                      if (matchedMk) setSelectedMarkerId(matchedMk.id)
                      setView({ centerLng: hc.longitude, centerLat: hc.latitude, zoom: 15 })
                    }
                  }}
                  className="text-left rounded-[8px] border border-line/80 bg-surface-sunk/30 hover:bg-surface-sunk/60 hover:border-[#7C3AED]/45 p-2.5 transition-all cursor-pointer space-y-1.5"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="text-[12px] font-[580] text-text truncate">{hc.name}</div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1 text-[10.5px] text-text-muted">
                        {hc.brand && (
                          <span className="rounded bg-[#7C3AED]/10 text-[#7C3AED] px-1.5 py-0.2 font-[520]">
                            {hc.brand}
                          </span>
                        )}
                        {hc.year_label && (
                          <span className="rounded bg-surface-card border border-line/70 px-1.5 py-0.2">
                            {hc.year_label}
                          </span>
                        )}
                        {bedLabel && <span>{bedLabel}</span>}
                      </div>
                    </div>
                    {hc.price != null && (
                      <div className="shrink-0 text-right">
                        <div className="font-mono text-[13px] font-[650] text-[#0EA5E9]">
                          ¥{hc.price}
                          <span className="text-[10px] font-normal text-text-faint">/晚</span>
                        </div>
                        {hc.within_budget === true && (
                          <span className="inline-block rounded-full bg-emerald-500/12 px-1.5 text-[9.5px] text-emerald-600 dark:text-emerald-400">
                            预算内
                          </span>
                        )}
                      </div>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
                    {hc.rating != null && (
                      <span className="inline-flex items-center gap-0.5 font-[550] text-amber-600 dark:text-amber-400">
                        <Star className="size-2.5 fill-current" />
                        {hc.rating}分
                        {hc.review_count ? ` (${hc.review_count}评)` : ''}
                      </span>
                    )}
                    {(hc.review_pros ?? []).slice(0, 2).map((pro, pi) => (
                      <span
                        key={`p_${pi}`}
                        className="rounded bg-emerald-500/10 px-1.5 py-0.2 text-[10px] text-emerald-700 dark:text-emerald-300"
                      >
                        +{pro}
                      </span>
                    ))}
                    {(hc.review_caveats ?? []).slice(0, 2).map((con, ci) => (
                      <span
                        key={`c_${ci}`}
                        className="rounded bg-amber-500/12 px-1.5 py-0.2 text-[10px] text-amber-700 dark:text-amber-300"
                      >
                        !{con}
                      </span>
                    ))}
                  </div>
                </button>
              )
            })}
          </div>
        </div>
      )}

      {/* 4. 底部开放式情境动态重排触发栏 */}
      {onSendFollowUp && (
        <div className="px-3 py-2 border-t border-line/60 bg-surface-sunk/30 flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-text-faint mr-0.5 inline-flex items-center gap-1">
            <Navigation className="size-3" />
            动态推演：
          </span>
          <button
            type="button"
            onClick={() =>
              onSendFollowUp('假如当前节点临时耽搁 45 分钟，按顺延后的到店时间还能赶上营业吗？若赶不上请帮我调整备选方案')
            }
            className="rounded-full border border-line bg-surface-card px-2.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
          >
            <Clock className="size-2.5 inline mr-1" />
            模拟耽搁 45 分钟重排
          </button>
          <button
            type="button"
            onClick={() =>
              onSendFollowUp('我有朋友半小时后从附近高铁站过来汇合一起吃，帮我算一下选哪家最折中、我们各自几点出发合适')
            }
            className="rounded-full border border-line bg-surface-card px-2.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
          >
            <Users className="size-2.5 inline mr-1" />
            朋友异地汇合协同出发
          </button>
          <button
            type="button"
            onClick={() =>
              onSendFollowUp('对比打车和公共交通/步行的耗时差别，如果支持线上排号请告诉我几点提前取号最省时间')
            }
            className="rounded-full border border-line bg-surface-card px-2.5 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
          >
            <Car className="size-2.5 inline mr-1" />
            对比交通方式与提前排号时机
          </button>
        </div>
      )}
    </section>
  )
}
