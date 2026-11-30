import type { CSSProperties } from 'react'

export type FoodAgentIconSize = 'xs' | 'sm' | 'md' | 'lg' | 'xl' | number

export type FoodAgentIconVariant =
  | 'brand'    // 暖墨实心圆角徽章 + 琥珀橙 AI 星芒（侧栏主品牌标识）
  | 'tinted'   // oklab 暖调浅底浮起徽章（空状态 Hero 徽标 / 扫码授权弹窗标识）
  | 'outline'  // 极简线性描边（工具栏 / 次级入口）
  | 'mono'     // 纯 currentColor 单色剪影（流式推理呼吸指示器 / 行内嵌入）
  | 'ops'      // 钴蓝工程版徽章（/ops 运维管控中台专属标识）

export interface FoodAgentIconProps {
  /** 预设光学尺寸档位或自定义像素值 */
  size?: FoodAgentIconSize
  /** 视觉样式变体 */
  variant?: FoodAgentIconVariant
  /** 是否开启星芒呼吸动效（用于推理流等待态） */
  animated?: boolean
  className?: string
  style?: CSSProperties
  title?: string
}

const PRESET_PX: Record<Exclude<FoodAgentIconSize, number>, number> = {
  xs: 16,
  sm: 22,
  md: 28,
  lg: 48,
  xl: 64,
}

/**
 * Food Agent 多尺寸光学分级 SVG 品牌图标系统
 *
 * 设计语义：法式餐盖 / 暖碗弧面（餐饮场景） + 四芒星探针与核验脉冲环（多源口碑真伪交叉核验）。
 * 光学分级（Optical Sizing）：
 * - `< 20px` (Micro Cut)：加粗笔画、去除细碎装饰线，保证小尺寸清晰锐利不糊边
 * - `20px – 35px` (UI Cut)：标准圆角矩阵底板 + 餐盖主体 + 托盘底座 + 星芒
 * - `>= 36px` (Hero Cut)：增加虚线核验雷达环、高光弧面与双星芒细节
 */
export function FoodAgentIcon({
  size = 'sm',
  variant = 'brand',
  animated = false,
  className = '',
  style,
  title = 'Food Agent',
}: FoodAgentIconProps) {
  const px = typeof size === 'number' ? size : PRESET_PX[size]
  const tier: 'micro' | 'ui' | 'hero' = px < 20 ? 'micro' : px < 36 ? 'ui' : 'hero'

  // 1. 纯无底框矢量字标版 (mono / outline)
  if (variant === 'mono' || variant === 'outline') {
    return (
      <svg
        width={px}
        height={px}
        viewBox="0 0 24 24"
        fill="none"
        role="img"
        aria-label={title}
        style={style}
        className={`shrink-0 inline-block ${className}`}
      >
        <path
          d="M12 2.4C12.34 4.75 13.25 5.66 15.6 6C13.25 6.34 12.34 7.25 12 9.6C11.66 7.25 10.75 6.34 8.4 6C10.75 5.66 11.66 4.75 12 2.4Z"
          fill={variant === 'mono' ? '#F97316' : 'currentColor'}
          className={animated ? 'animate-pulse-dot origin-center' : undefined}
        />
        {variant === 'mono' ? (
          <path
            d="M4.8 17C4.8 12.95 8.02 9.7 12 9.7C15.98 9.7 19.2 12.95 19.2 17H4.8Z"
            fill="currentColor"
            fillOpacity={0.88}
          />
        ) : (
          <path
            d="M5 16.8C5 12.88 8.13 9.7 12 9.7C15.87 9.7 19 12.88 19 16.8H5Z"
            stroke="currentColor"
            strokeWidth={tier === 'micro' ? 2 : 1.7}
            strokeLinejoin="round"
          />
        )}
        <path
          d="M3.6 19.6H20.4"
          stroke="currentColor"
          strokeWidth={tier === 'micro' ? 2.1 : 1.75}
          strokeLinecap="round"
        />
      </svg>
    )
  }

  // 2. 带 Squircle 圆角底板的徽章版 (brand / tinted / ops)
  const palette =
    variant === 'ops'
      ? {
          bg: '#1E293B',
          border: 'rgba(148, 163, 184, 0.28)',
          dome: '#F8FAFC',
          tray: '#CBD5E1',
          spark: '#38BDF8',
          subSpark: '#93C5FD',
          radar: 'rgba(56, 189, 248, 0.35)',
          shadow: '0 1px 3px rgba(15, 23, 42, 0.18)',
        }
      : variant === 'tinted'
        ? {
            bg: 'color-mix(in oklab, #F59E0B 13%, var(--color-surface-card))',
            border: 'color-mix(in oklab, #F59E0B 30%, var(--color-line))',
            dome: 'var(--color-text)',
            tray: 'var(--color-text)',
            spark: '#EA580C',
            subSpark: '#F59E0B',
            radar: 'color-mix(in oklab, #F97316 38%, transparent)',
            shadow: '0 1px 2px oklch(0% 0 0 / .04), 0 6px 16px oklch(0% 0 0 / .04)',
          }
        : {
            // brand: 暖墨主标（深色模式下自动切换暖陶底以保持高对比度）
            bg: 'var(--color-text)',
            border: 'color-mix(in oklab, var(--color-surface-card) 18%, transparent)',
            dome: 'var(--color-surface-card)',
            tray: 'var(--color-surface-card)',
            spark: '#F97316',
            subSpark: '#FDBA74',
            radar: 'rgba(249, 115, 22, 0.38)',
            shadow: '0 1px 2px oklch(0% 0 0 / .08)',
          }

  return (
    <svg
      width={px}
      height={px}
      viewBox="0 0 48 48"
      fill="none"
      role="img"
      aria-label={title}
      style={{
        filter: tier === 'hero' ? `drop-shadow(${palette.shadow})` : undefined,
        ...style,
      }}
      className={`shrink-0 inline-block select-none ${className}`}
    >
      {/* Squircle 容器底板 + 顶部微高光内描边 */}
      <rect x="2" y="2" width="44" height="44" rx="12" fill={palette.bg} />
      <rect
        x="2.75"
        y="2.75"
        width="42.5"
        height="42.5"
        rx="11.25"
        stroke={palette.border}
        strokeWidth="1.2"
      />

      {/* Hero 大尺寸专属：外圈口碑核验脉冲虚线环 + 副星芒 */}
      {tier === 'hero' && (
        <>
          <path
            d="M10.5 29.5C10.5 21.77 16.77 15.5 24.5 15.5C32.23 15.5 38.5 21.77 38.5 29.5"
            stroke={palette.radar}
            strokeWidth="1.2"
            strokeLinecap="round"
            strokeDasharray="2 2.6"
          />
          <path
            d="M33.2 11.2C33.42 12.6 33.98 13.18 35.4 13.4C33.98 13.62 33.42 14.2 33.2 15.6C32.98 14.2 32.42 13.62 31 13.4C32.42 13.18 32.98 12.6 33.2 11.2Z"
            fill={palette.subSpark}
          />
        </>
      )}

      {/* 核心四芒星探针（AI 甄别真伪） */}
      <path
        d={
          tier === 'micro'
            ? 'M24 6.5C24.6 10.6 26.2 12.2 30.3 12.8C26.2 13.4 24.6 15 24 19.1C23.4 15 21.8 13.4 17.7 12.8C21.8 12.2 23.4 10.6 24 6.5Z'
            : 'M24 7.2C24.55 11.05 26.15 12.65 30 13.2C26.15 13.75 24.55 15.35 24 19.2C23.45 15.35 21.85 13.75 18 13.2C21.85 12.65 23.45 11.05 24 7.2Z'
        }
        fill={palette.spark}
        className={animated ? 'animate-pulse-dot origin-center' : undefined}
      />

      {/* 餐盖 / 暖碗半球主体 */}
      <path
        d="M11.6 32.2C11.6 25.35 17.15 19.8 24 19.8C30.85 19.8 36.4 25.35 36.4 32.2H11.6Z"
        fill={palette.dome}
      />

      {/* Hero 大尺寸专属：餐盖反光弧线 */}
      {tier === 'hero' && (
        <path
          d="M15.8 29.2C16.9 25.3 20.1 22.6 24 22.6"
          stroke={variant === 'tinted' ? 'var(--color-surface-card)' : palette.bg}
          strokeOpacity="0.45"
          strokeWidth="1.6"
          strokeLinecap="round"
        />
      )}

      {/* 餐盘托底线 */}
      <path
        d="M9.6 35.8H38.4"
        stroke={palette.tray}
        strokeWidth={tier === 'micro' ? '3.4' : '2.8'}
        strokeLinecap="round"
      />
    </svg>
  )
}
