import type { CSSProperties } from 'react'
import { resolveHue, KIND_HUE, inferToolKind } from './kind-hue'

export { resolveHue, KIND_HUE, inferToolKind }

/** 把单色相 hex 注入为组件级 CSS 变量 `--kind` */
export const kindVars = (hue: string): CSSProperties =>
  ({ '--kind': hue }) as CSSProperties

/**
 * 徽章：浅底深字（浅色模式）/ 半透明底浅字（深色模式）
 * 严格使用 `color-mix(in oklab, var(--kind) N%, ...)` 派生，禁止 sRGB 混色或手工多色阶
 */
export const kindBadge =
  'kind-badge ' +
  'bg-[color-mix(in_oklab,var(--kind)_16%,white)] ' +
  'text-[color-mix(in_oklab,var(--kind)_88%,black)] ' +
  'dark:bg-[color-mix(in_oklab,var(--kind)_30%,transparent)] ' +
  'dark:text-[color-mix(in_oklab,var(--kind)_55%,white)]'

/** 实心：纯主色 + 白字 */
export const kindSolid = 'kind-solid bg-[var(--kind)] text-white'

/** 纯文字：主色，深色模式自动提亮 */
export const kindText =
  'kind-text text-[var(--kind)] dark:text-[color-mix(in_oklab,var(--kind)_70%,white)]'

/** 进行中描边：40% 透明度主色 */
export const kindRing =
  'kind-ring border-[color-mix(in_oklab,var(--kind)_40%,transparent)]'
