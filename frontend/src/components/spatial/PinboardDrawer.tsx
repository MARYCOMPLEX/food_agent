import React from 'react'
import { Drawer } from 'antd'
import {
  Clock,
  Compass,
  MapPin,
  Navigation,
  Sparkles,
  Trash2,
  Users,
  X,
} from 'lucide-react'

export interface PinnedShopItem {
  id: string
  name: string
  address?: string
  location?: string
  city?: string
  longitude?: number
  latitude?: number
  openingHours?: string
  onlineQueueSupported?: boolean
  queueStatus?: string
  rating?: number
  price?: string
  mustTry?: string[]
  pros?: string[]
  cons?: string[]
}

interface PinboardDrawerProps {
  open: boolean
  items: PinnedShopItem[]
  onClose: () => void
  onRemoveItem: (id: string) => void
  onClearAll: () => void
  onPrefillComposer: (promptTemplate: string) => void
  onSendDirect: (prompt: string) => void
}

export function PinboardDrawer({
  open,
  items,
  onClose,
  onRemoveItem,
  onClearAll,
  onPrefillComposer,
  onSendDirect,
}: PinboardDrawerProps) {
  const shopNamesPreview = items
    .slice(0, 3)
    .map((s) => s.name)
    .join('、')

  return (
    <Drawer
      title={
        <div className="flex items-center justify-between pr-2">
          <div className="flex items-center gap-2">
            <Compass className="size-4 text-[#2563EB]" />
            <span>行程备选篮 ({items.length})</span>
          </div>
          {items.length > 0 && (
            <button
              type="button"
              onClick={onClearAll}
              className="inline-flex items-center gap-1 rounded-[6px] bg-transparent border border-line px-2 py-0.5 text-[11.5px] font-normal text-text-muted hover:text-fail cursor-pointer"
            >
              <Trash2 className="size-3" />
              清空
            </button>
          )}
        </div>
      }
      placement="right"
      size={420}
      open={open}
      onClose={onClose}
    >
      <div className="flex flex-col h-full justify-between gap-4">
        <div className="space-y-3 overflow-y-auto pr-0.5">
          <div className="rounded-[10px] border border-line bg-surface-sunk/55 p-3 text-[12px] leading-relaxed text-text-muted">
            将对话中心仪的候选店铺加入备选篮后，Agent 在后续对话中会自动感知这些店铺的
            <strong className="text-text"> 精确坐标、营业时段、排队属性与口碑优缺点</strong>
            ，自由结合高德路网与携程酒旅工具为您推演动态行程、延误备案或多人汇合方案。
          </div>

          {items.length === 0 ? (
            <div className="py-12 text-center space-y-2">
              <MapPin className="size-7 mx-auto text-text-faint opacity-60" />
              <div className="text-[13px] font-[520] text-text">备选篮暂为空</div>
              <p className="text-[12px] text-text-muted max-w-[260px] mx-auto">
                在探店推荐卡片底部点击「+ 备选」，即可将感兴趣的餐厅放入此处参与路线与时间规划。
              </p>
            </div>
          ) : (
            <div className="space-y-2">
              {items.map((shop, idx) => (
                <div
                  key={shop.id}
                  className="surface-card rounded-[10px] p-3 border border-line flex items-start justify-between gap-2.5"
                >
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex items-center gap-1.5">
                      <span className="inline-flex size-4.5 shrink-0 items-center justify-center rounded bg-surface-sunk font-mono text-[10.5px] font-[600] text-text-muted">
                        {idx + 1}
                      </span>
                      <span className="font-[560] text-[13px] text-text truncate">
                        {shop.name}
                      </span>
                      {shop.rating && (
                        <span className="font-mono text-[11px] text-amber-600 shrink-0">
                          ★{shop.rating}
                        </span>
                      )}
                      {shop.price && (
                        <span className="font-mono text-[11px] text-text-muted shrink-0">
                          ¥{String(shop.price).replace(/^[¥￥]/, '')}
                        </span>
                      )}
                    </div>

                    {(shop.address || shop.location) && (
                      <div className="flex items-center gap-1 text-[11.5px] text-text-muted truncate">
                        <MapPin className="size-3 shrink-0 text-text-faint" />
                        <span className="truncate">{shop.address || shop.location}</span>
                      </div>
                    )}

                    <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                      {shop.openingHours && (
                        <span className="rounded bg-surface-sunk px-1.5 py-0.5 text-[10.5px] text-text-muted">
                          营业：{shop.openingHours}
                        </span>
                      )}
                      {shop.onlineQueueSupported && (
                        <span className="rounded bg-emerald-500/12 px-1.5 py-0.5 text-[10.5px] text-emerald-700 dark:text-emerald-400">
                          可线上取号
                        </span>
                      )}
                      {shop.longitude != null && shop.latitude != null && (
                        <span className="rounded bg-blue-500/10 px-1.5 py-0.5 font-mono text-[10px] text-blue-600 dark:text-blue-400">
                          已锚定坐标
                        </span>
                      )}
                    </div>
                  </div>

                  <button
                    type="button"
                    onClick={() => onRemoveItem(shop.id)}
                    title="移出备选篮"
                    className="inline-flex size-6 shrink-0 items-center justify-center rounded-[6px] bg-transparent border-none text-text-faint hover:text-fail hover:bg-surface-sunk cursor-pointer p-0"
                  >
                    <X className="size-3.5" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* 底部场景化快捷灵感模板（填入输入框允许用户微调口述位置，也可一键直发） */}
        {items.length > 0 && (
          <div className="border-t border-line pt-3 space-y-2">
            <div className="text-[11.5px] font-[540] text-text-muted flex items-center gap-1.5">
              <Sparkles className="size-3.5 text-[#2563EB]" />
              <span>基于备选店铺自由发起行程推演（点击填入输入框可改地点）：</span>
            </div>

            <div className="space-y-1.5">
              <button
                type="button"
                onClick={() => {
                  onPrefillComposer(
                    `我现在在高铁站，半小时后到喜来登酒店办理入住并休整 40 分钟，想去备选篮里的店（${shopNamesPreview}）吃饭，请结合路程耗时、排队情况与营业时间帮我规划最优行程`,
                  )
                  onClose()
                }}
                className="w-full text-left rounded-[8px] border border-line bg-surface-card hover:bg-surface-sunk p-2.5 text-[12px] text-text cursor-pointer transition-colors"
              >
                <div className="font-[540] flex items-center gap-1.5">
                  <Navigation className="size-3.5 text-[#2563EB]" />
                  酒店落脚休整 + 备选门店路程与排队规划
                </div>
                <div className="mt-0.5 text-[11px] text-text-muted line-clamp-1">
                  自动串联到店休整、打车/公交路程、线上提前取号与打烊截单校验
                </div>
              </button>

              <button
                type="button"
                onClick={() => {
                  onPrefillComposer(
                    `我前面的行程耽搁了 45 分钟，按顺延后的时间赶去备选篮里的餐厅（${shopNamesPreview}），会不会已经过了营业或截单时间？如果赶不上请直接给我替代调整方案`,
                  )
                  onClose()
                }}
                className="w-full text-left rounded-[8px] border border-line bg-surface-card hover:bg-surface-sunk p-2.5 text-[12px] text-text cursor-pointer transition-colors"
              >
                <div className="font-[540] flex items-center gap-1.5">
                  <Clock className="size-3.5 text-amber-600" />
                  行程节点耽搁 · 营业打烊预警与弹性重排
                </div>
                <div className="mt-0.5 text-[11px] text-text-muted line-clamp-1">
                  推演延误后精确到店时刻，识别收厨/闭店冲突并给出 Plan B
                </div>
              </button>

              <button
                type="button"
                onClick={() => {
                  onPrefillComposer(
                    `我朋友过半小时在另一头（比如老城区中心），我们在备选篮（${shopNamesPreview}）里选哪家聚餐最折中？请算出我们各自几点出发最方便能同时吃上`,
                  )
                  onClose()
                }}
                className="w-full text-left rounded-[8px] border border-line bg-surface-card hover:bg-surface-sunk p-2.5 text-[12px] text-text cursor-pointer transition-colors"
              >
                <div className="font-[540] flex items-center gap-1.5">
                  <Users className="size-3.5 text-[#EA580C]" />
                  朋友异地介入 · 折中选店与错峰出发协同
                </div>
                <div className="mt-0.5 text-[11px] text-text-muted line-clamp-1">
                  基于双起点距离耗时矩阵比选门店，生成双方各自出发时刻与汇合路线图
                </div>
              </button>

              <button
                type="button"
                onClick={() => {
                  onSendDirect(
                    `请直接对比我备选篮里的这几家餐厅（${shopNamesPreview}）各自的空间位置分布、营业时段和排队注意事项，给我一份顺路串联建议`,
                  )
                  onClose()
                }}
                className="w-full text-center rounded-[8px] bg-[#2563EB] hover:bg-[#1D4ED8] border-none py-2 text-[12px] font-[540] text-white cursor-pointer transition-colors"
              >
                一键测算备选篮门店空间分布与串联方案
              </button>
            </div>
          </div>
        )}
      </div>
    </Drawer>
  )
}
