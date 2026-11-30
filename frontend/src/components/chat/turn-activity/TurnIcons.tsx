import type { SVGProps } from 'react'
import { kindBadge, kindText } from '../../../lib/kind-color'

/**
 * 1. 通用工具图标 (`ToolsFilledIcon`)
 */
export function ToolsFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path d="M13.58 2.24a4.25 4.25 0 0 0-3.83 5.93L3.22 14.7a1.75 1.75 0 0 0 2.48 2.48l6.53-6.53a4.25 4.25 0 0 0 5.93-3.83.6.6 0 0 0-1.02-.44l-2.06 2.06a.75.75 0 0 1-1.06 0l-.94-.94a.75.75 0 0 1 0-1.06l2.06-2.06a.6.6 0 0 0-.44-1.02 4.3 4.3 0 0 0-1.12-.12Z" />
    </svg>
  )
}

/**
 * 2. 联网搜索图标 (`GlobeFilledIcon` -> `web` / `web_search`)
 */
export function GlobeFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M10 2a8 8 0 1 0 0 16 8 8 0 0 0 0-16ZM8.95 3.62C8.32 4.7 7.87 6.2 7.72 7.9h4.56c-.15-1.7-.6-3.2-1.23-4.28a5.7 5.7 0 0 0-2.1 0ZM13.68 7.9h2.6a6.52 6.52 0 0 0-3.77-4.1c.57 1.14.98 2.55 1.17 4.1Zm-7.36 0c.19-1.55.6-2.96 1.17-4.1a6.52 6.52 0 0 0-3.77 4.1h2.6Zm-2.82 1.4a6.6 6.6 0 0 0 0 1.4h2.72a19.8 19.8 0 0 1 0-1.4H3.5Zm4.12 0a18.2 18.2 0 0 0 0 1.4h4.76a18.2 18.2 0 0 0 0-1.4H7.62Zm6.16 0a19.8 19.8 0 0 1 0 1.4h2.72a6.6 6.6 0 0 0 0-1.4h-2.72Zm-.1 2.8c-.19 1.55-.6 2.96-1.17 4.1a6.52 6.52 0 0 0 3.77-4.1h-2.6Zm-1.4 0H7.72c.15 1.7.6 3.2 1.23 4.28.68.16 1.42.16 2.1 0 .63-1.08 1.08-2.58 1.23-4.28Zm-5.96 0h-2.6a6.52 6.52 0 0 0 3.77 4.1c-.57-1.14-.98-2.55-1.17-4.1Z"
      />
    </svg>
  )
}

/**
 * 3. AI 意图解析与推理图标 (`SparklesFilledIcon` -> `think` / `intent`)
 */
export function SparklesFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path d="M9.3 2.35a.65.65 0 0 1 1.2 0l1.38 3.55a2.4 2.4 0 0 0 1.37 1.37l3.55 1.38a.65.65 0 0 1 0 1.2l-3.55 1.38a2.4 2.4 0 0 0-1.37 1.37l-1.38 3.55a.65.65 0 0 1-1.2 0L7.92 12.6a2.4 2.4 0 0 0-1.37-1.37L3 9.85a.65.65 0 0 1 0-1.2l3.55-1.38A2.4 2.4 0 0 0 7.92 5.9L9.3 2.35Z" />
      <path d="M15.4 13.1a.45.45 0 0 1 .84 0l.52 1.3a1 1 0 0 0 .57.57l1.3.52a.45.45 0 0 1 0 .84l-1.3.52a1 1 0 0 0-.57.57l-.52 1.3a.45.45 0 0 1-.84 0l-.52-1.3a1 1 0 0 0-.57-.57l-1.3-.52a.45.45 0 0 1 0-.84l1.3-.52a1 1 0 0 0 .57-.57l.52-1.3Z" />
    </svg>
  )
}

/**
 * 4. 小红书探店笔记/书签卡片图标 (`NoteBookmarkFilledIcon` -> `xhs`)
 */
export function NoteBookmarkFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M5.25 2.5A2.25 2.25 0 0 0 3 4.75v10.5A2.25 2.25 0 0 0 5.25 17.5h9.5A2.25 2.25 0 0 0 17 15.25V4.75A2.25 2.25 0 0 0 14.75 2.5H13v5.05a.55.55 0 0 1-.88.44L10.5 6.78l-1.62 1.21A.55.55 0 0 1 8 7.55V2.5H5.25Zm.75 8.75a.75.75 0 0 1 .75-.75h6.5a.75.75 0 0 1 0 1.5h-6.5a.75.75 0 0 1-.75-.75Zm.75 2.25a.75.75 0 0 0 0 1.5h4.25a.75.75 0 0 0 0-1.5H6.75Z"
      />
    </svg>
  )
}

/**
 * 5. 候选门店招牌遮阳篷图标 (`StorefrontFilledIcon` -> `candidates`)
 */
export function StorefrontFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path d="M3.9 2.75A1.5 1.5 0 0 1 5.3 1.75h9.4a1.5 1.5 0 0 1 1.4 1l1.35 3.7a2.45 2.45 0 0 1-4.57 1.62 2.45 2.45 0 0 1-2.88 1.18 2.45 2.45 0 0 1-2.88-1.18A2.45 2.45 0 0 1 2.55 6.45l1.35-3.7Z" />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M4 10.45V16a1.5 1.5 0 0 0 1.5 1.5h9A1.5 1.5 0 0 0 16 16v-5.55a3.7 3.7 0 0 1-2.88-.47 3.7 3.7 0 0 1-3.12.77 3.7 3.7 0 0 1-3.12-.77 3.7 3.7 0 0 1-2.88.47Zm4.25 2.3a.75.75 0 0 1 .75-.75h2a.75.75 0 0 1 .75.75V16h-3.5v-3.25Z"
      />
    </svg>
  )
}

/**
 * 6. 任务规划勾选清单图标 (`ChecklistFilledIcon` -> `todo`)
 */
export function ChecklistFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M4.75 2.5A2.25 2.25 0 0 0 2.5 4.75v10.5A2.25 2.25 0 0 0 4.75 17.5h10.5a2.25 2.25 0 0 0 2.25-2.25V4.75A2.25 2.25 0 0 0 15.25 2.5H4.75Zm4.08 4.42a.65.65 0 0 0-.96-.88L6.3 7.72l-.62-.6a.65.65 0 1 0-.9.94l1.1 1.07a.65.65 0 0 0 .94-.04l2.01-2.17ZM10.5 7a.75.75 0 0 1 .75-.75h3a.75.75 0 0 1 0 1.5h-3A.75.75 0 0 1 10.5 7Zm-1.67 4.92a.65.65 0 0 0-.96-.88L6.3 12.72l-.62-.6a.65.65 0 1 0-.9.94l1.1 1.07a.65.65 0 0 0 .94-.04l2.01-2.17Zm2.42-.67a.75.75 0 0 0 0 1.5h3a.75.75 0 0 0 0-1.5h-3Z"
      />
    </svg>
  )
}

/**
 * 7. 证据链交叉核验盾徽图标 (`ShieldVerifiedFilledIcon` -> `evidence`)
 */
export function ShieldVerifiedFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M9.66 2.13a1 1 0 0 1 .68 0l5.5 2A1 1 0 0 1 16.5 5.07v4.18c0 3.74-2.52 6.95-6.12 8.15a1.2 1.2 0 0 1-.76 0C6.02 16.2 3.5 13 3.5 9.25V5.07a1 1 0 0 1 .66-.94l5.5-2Zm3.16 5.95a.75.75 0 0 0-1.14-.98L9.1 10.1l-1.26-1.22a.75.75 0 1 0-1.04 1.08l1.84 1.78a.75.75 0 0 0 1.09-.05l3.09-3.61Z"
      />
    </svg>
  )
}

/**
 * 8. 大众点评餐饮刀叉图标 (`DiningUtensilsFilledIcon` -> `dianping`)
 */
export function DiningUtensilsFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path d="M5 2.25a.65.65 0 0 1 .65.65v3.6h1.1V2.9a.65.65 0 1 1 1.3 0v3.6h1.1V2.9a.65.65 0 1 1 1.3 0v4.1a2.65 2.65 0 0 1-2.1 2.6v7.4a.95.95 0 1 1-1.9 0V9.6a2.65 2.65 0 0 1-2.1-2.6V2.9A.65.65 0 0 1 5 2.25Z" />
      <path d="M14.75 2.25c-1.52 0-2.75 1.85-2.75 4.25 0 1.77.7 3.28 1.7 3.92V17a.95.95 0 1 0 1.9 0V3a.75.75 0 0 0-.85-.75Z" />
    </svg>
  )
}

/**
 * 9. 携程旅行罗盘图标 (`CompassFilledIcon` -> `ctrip`)
 */
export function CompassFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M10 2a8 8 0 1 0 0 16 8 8 0 0 0 0-16Zm3.44 4.56a.55.55 0 0 1 .13.57l-1.9 4.54a1.2 1.2 0 0 1-.64.64l-4.54 1.9a.55.55 0 0 1-.7-.7l1.9-4.54a1.2 1.2 0 0 1 .64-.64l4.54-1.9a.55.55 0 0 1 .57.13ZM10 11a1 1 0 1 0 0-2 1 1 0 0 0 0 2Z"
      />
    </svg>
  )
}

/**
 * 10. 搜索放大镜图标 (`SearchLoupeFilledIcon` -> `search`)
 */
export function SearchLoupeFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M8.75 2.5a6.25 6.25 0 1 0 3.83 11.19l3.36 3.37a.95.95 0 1 0 1.35-1.35l-3.37-3.36A6.25 6.25 0 0 0 8.75 2.5Zm-4.35 6.25a4.35 4.35 0 1 1 8.7 0 4.35 4.35 0 0 1-8.7 0Z"
      />
    </svg>
  )
}

/**
 * 11. 档案读取折角文档图标 (`DocReadFilledIcon` -> `read` / `profile`)
 */
export function DocReadFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M4.75 2A1.75 1.75 0 0 0 3 3.75v12.5C3 17.22 3.78 18 4.75 18h10.5c.97 0 1.75-.78 1.75-1.75V7.31a1.75 1.75 0 0 0-.51-1.24l-3.56-3.56A1.75 1.75 0 0 0 11.69 2H4.75ZM11.5 3.7v2.8c0 .55.45 1 1 1h2.8L11.5 3.7ZM6.5 10a.75.75 0 0 1 .75-.75h5.5a.75.75 0 0 1 0 1.5h-5.5A.75.75 0 0 1 6.5 10Zm.75 2.5a.75.75 0 0 0 0 1.5h3.75a.75.75 0 0 0 0-1.5H7.25Z"
      />
    </svg>
  )
}

/**
 * 12. 报告成稿/文件写入画笔图标 (`DocEditFilledIcon` -> `write` / `edit` / `synthesize`)
 */
export function DocEditFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path d="M14.95 2.65a1.65 1.65 0 0 1 2.33 2.33l-5.73 5.73a1.5 1.5 0 0 1-.66.38l-2.08.56a.5.5 0 0 1-.61-.61l.56-2.08c.07-.25.2-.48.38-.66l5.81-5.65Z" />
      <path d="M4.75 3A1.75 1.75 0 0 0 3 4.75v10.5C3 16.22 3.78 17 4.75 17h10.5c.97 0 1.75-.78 1.75-1.75V9.9a.75.75 0 0 0-1.5 0v5.35a.25.25 0 0 1-.25.25H4.75a.25.25 0 0 1-.25-.25V4.75c0-.14.11-.25.25-.25h5.35a.75.75 0 0 0 0-1.5H4.75Z" />
    </svg>
  )
}

/**
 * 13. 后台守护任务轨道雷达图标 (`RadarOrbitFilledIcon` -> `Background task`)
 */
export function RadarOrbitFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M10 2.25a7.75 7.75 0 1 0 7.75 7.75.75.75 0 0 0-1.5 0 6.25 6.25 0 1 1-2.22-4.78l-.92.92a4.95 4.95 0 1 0 1.44 3.86.65.65 0 0 0-1.3 0 3.65 3.65 0 1 1-1.08-2.6l-.96.96a2.1 2.1 0 1 0 .69 1.64h-.05l3.7-3.7a.75.75 0 0 0 0-1.06A7.72 7.72 0 0 0 10 2.25Z"
      />
    </svg>
  )
}

/**
 * 14. 命令终端图标 (`TerminalFilledIcon` -> `bash`)
 */
export function TerminalFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M3.75 3A1.75 1.75 0 0 0 2 4.75v10.5C2 16.22 2.78 17 3.75 17h12.5c.97 0 1.75-.78 1.75-1.75V4.75C18 3.78 17.22 3 16.25 3H3.75Zm2.22 4.22a.75.75 0 0 1 1.06 0l2.25 2.25a.75.75 0 0 1 0 1.06l-2.25 2.25a.75.75 0 1 1-1.06-1.06L7.69 10 5.97 8.28a.75.75 0 0 1 0-1.06ZM10 11.75a.75.75 0 0 0 0 1.5h3.75a.75.75 0 0 0 0-1.5H10Z"
      />
    </svg>
  )
}

/**
 * 15. 高风险权限锁盾图标 (`LockShieldFilledIcon` -> `approval`)
 */
export function LockShieldFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M10 2a3.5 3.5 0 0 0-3.5 3.5V8H5.75A1.75 1.75 0 0 0 4 9.75v6.5C4 17.22 4.78 18 5.75 18h8.5c.97 0 1.75-.78 1.75-1.75v-6.5C16 8.78 15.22 8 14.25 8h-.75V5.5A3.5 3.5 0 0 0 10 2Zm2 6V5.5a2 2 0 1 0-4 0V8h4Zm-2 3.25a1.25 1.25 0 0 0-.65 2.32v1.18a.65.65 0 1 0 1.3 0v-1.18A1.25 1.25 0 0 0 10 11.25Z"
      />
    </svg>
  )
}

/**
 * 16. 证据截图画框图标 (`ImageFrameFilledIcon` -> `screenshot` / `media`)
 */
export function ImageFrameFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M4.5 3A1.5 1.5 0 0 0 3 4.5v11A1.5 1.5 0 0 0 4.5 17h11a1.5 1.5 0 0 0 1.5-1.5v-11A1.5 1.5 0 0 0 15.5 3h-11Zm2.75 4.5a1.25 1.25 0 1 0 0-2.5 1.25 1.25 0 0 0 0 2.5Zm6.05 2.02a.75.75 0 0 0-1.15-.04L9.2 12.7l-1.38-1.2a.75.75 0 0 0-1.02.04L4.7 13.8V15c0 .28.22.5.5.5h9.6a.5.5 0 0 0 .5-.5v-2.45l-2-3.03Z"
      />
    </svg>
  )
}

/**
 * 17. 移除清理图标 (`TrashFilledIcon` -> `delete`)
 */
export function TrashFilledIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 20 20" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M8 2.5a1.25 1.25 0 0 0-1.25 1.25V4.5H4a.75.75 0 0 0 0 1.5h.65l.68 9.6A1.75 1.75 0 0 0 7.07 17.2h5.86a1.75 1.75 0 0 0 1.74-1.6l.68-9.6H16a.75.75 0 0 0 0-1.5h-2.75v-.75A1.25 1.25 0 0 0 12 2.5H8Zm1.5 5.25a.65.65 0 0 0-1.3 0v5.5a.65.65 0 1 0 1.3 0v-5.5Zm2.3 0a.65.65 0 1 0-1.3 0v5.5a.65.65 0 1 0 1.3 0v-5.5Z"
      />
    </svg>
  )
}

export function resolveEffectiveKind(kind?: string, name?: string, id?: string): string {
  if (name === 'Background task') return 'background'
  if (id === 'step1' || name === 'intent_parser') return 'think'
  if (id === 'step2' || name === 'xhs_mcp_search') return 'xhs'
  if (id === 'step3' || name === 'candidate_extractor') return 'candidates'
  if (id === 'step4' || name === 'evidence_verifier') return 'evidence'
  if (id === 'step5' || name === 'dianping_mcp_profile') return 'dianping'
  if (id === 'step6' || name === 'report_synthesizer') return 'write'
  return (kind || 'web').toLowerCase()
}

/**
 * 按工具 `kind`、`name` 与 `id` 分发专属类型图标 (`KindFilledIcon`)
 */
export function KindFilledIcon({
  kind,
  name,
  id,
  className = 'size-3.5',
}: {
  kind?: string
  name?: string
  id?: string
  className?: string
}) {
  const k = resolveEffectiveKind(kind, name, id)
  if (k === 'background') {
    return <RadarOrbitFilledIcon className={className} />
  }
  switch (k) {
    case 'think':
    case 'intent':
      return <SparklesFilledIcon className={className} />
    case 'xhs':
      return <NoteBookmarkFilledIcon className={className} />
    case 'web':
    case 'website':
      return <GlobeFilledIcon className={className} />
    case 'search':
      return <SearchLoupeFilledIcon className={className} />
    case 'candidates':
    case 'dashboard':
      return <StorefrontFilledIcon className={className} />
    case 'todo':
      return <ChecklistFilledIcon className={className} />
    case 'evidence':
      return <ShieldVerifiedFilledIcon className={className} />
    case 'dianping':
      return <DiningUtensilsFilledIcon className={className} />
    case 'ctrip':
      return <CompassFilledIcon className={className} />
    case 'read':
    case 'profile':
      return <DocReadFilledIcon className={className} />
    case 'write':
    case 'edit':
    case 'synthesize':
    case 'app':
      return <DocEditFilledIcon className={className} />
    case 'bash':
      return <TerminalFilledIcon className={className} />
    case 'approval':
      return <LockShieldFilledIcon className={className} />
    case 'screenshot':
      return <ImageFrameFilledIcon className={className} />
    case 'delete':
      return <TrashFilledIcon className={className} />
    default:
      if (name === 'web_search') return <GlobeFilledIcon className={className} />
      return <ToolsFilledIcon className={className} />
  }
}

/**
 * `spawning` 状态：虚线圆 + 轻微脉冲 (`fe`)
 */
export function DashedCircleIcon({ className = 'size-4', ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox="0 0 16 16"
      fill="none"
      className={`${className} animate-pulse-dot`}
      {...props}
    >
      <circle
        cx="8"
        cy="8"
        r="6"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeDasharray="2.4 2.4"
      />
    </svg>
  )
}

/**
 * `Background task` 专属 `spawning` 图标 (`oe`)：双环后台待命态
 */
export function BackgroundSpawningIcon({
  className = 'size-4',
  ...props
}: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 16 16" fill="none" className={className} {...props}>
      <circle
        cx="8"
        cy="8"
        r="6.2"
        stroke="currentColor"
        strokeOpacity="0.45"
        strokeWidth="1.35"
        strokeDasharray="2 2"
      />
      <path
        d="M8 5.2v2.9l1.9 1.1"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

/**
 * `Background task` 专属 `running` 图标 (`ye`)：外环慢旋 + 后台时钟核
 */
export function BackgroundRunningIcon({
  className = 'size-4',
}: SVGProps<SVGSVGElement>) {
  return (
    <span className={`relative inline-flex items-center justify-center ${className}`}>
      <svg
        viewBox="0 0 16 16"
        fill="none"
        className="absolute inset-0 size-full animate-spin-slow"
      >
        <circle
          cx="8"
          cy="8"
          r="6.2"
          stroke="currentColor"
          strokeOpacity="0.28"
          strokeWidth="1.4"
        />
        <path
          d="M8 1.8a6.2 6.2 0 0 1 5.6 3.5"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
        />
      </svg>
      <span className="size-1.5 rounded-full bg-current animate-pulse-dot" />
    </span>
  )
}

/**
 * 普通工具 `running` 图标 (`me`)：干净圆弧旋转
 */
export function RunningSpinnerIcon({
  className = 'size-4',
  ...props
}: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox="0 0 16 16"
      fill="none"
      className={`${className} animate-spin`}
      {...props}
    >
      <circle
        cx="8"
        cy="8"
        r="6"
        stroke="currentColor"
        strokeOpacity="0.22"
        strokeWidth="1.65"
      />
      <path
        d="M14 8a6 6 0 0 0-6-6"
        stroke="currentColor"
        strokeWidth="1.65"
        strokeLinecap="round"
      />
    </svg>
  )
}

/**
 * `completed` 实心勾图标 (`xe`)：自动继承 `text-[var(--kind)]` 主色
 */
export function CompletedCheckFilledIcon({
  className = 'size-4',
  ...props
}: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 16 16" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13Zm2.88 4.82a.65.65 0 0 0-.96-.88L7.2 8.4l-1.12-1.1a.65.65 0 1 0-.91.93l1.62 1.6a.65.65 0 0 0 .94-.03l3.15-3.48Z"
      />
    </svg>
  )
}

/**
 * `failed` 实心红叉图标 (`ve`)
 */
export function FailedXFilledIcon({
  className = 'size-4',
  ...props
}: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 16 16" fill="currentColor" className={className} {...props}>
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM6.28 5.22a.75.75 0 0 0-1.06 1.06L6.94 8 5.22 9.72a.75.75 0 1 0 1.06 1.06L8 9.06l1.72 1.72a.75.75 0 1 0 1.06-1.06L9.06 8l1.72-1.72a.75.75 0 0 0-1.06-1.06L8 6.94 6.28 5.22Z"
      />
    </svg>
  )
}

/**
 * `Blocked`（HITL `never` 策略被拦截）斜杠禁行图标
 */
export function BlockedSlashIcon({
  className = 'size-4',
  ...props
}: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 16 16" fill="none" className={className} {...props}>
      <circle cx="8" cy="8" r="6" stroke="currentColor" strokeWidth="1.5" />
      <path d="M4.2 11.8 11.8 4.2" stroke="currentColor" strokeWidth="1.5" />
    </svg>
  )
}

/**
 * 组合「工具类型专属图标 + 四态角标/动画环」瓷砖组件 (`KindStatusTile`)：
 * - 主体展示当前工具类型语义图标（`Sparkles` / `NoteBookmark` / `Storefront` / `ShieldVerified` / `DiningUtensils` / `DocEdit` / `Globe` / `RadarOrbit` / `Checklist` 等）
 * - 同时保留 Lovable 四态与 `Background task` 独立分支：
 *   * `spawning`：虚线脉冲边 + 半透明类型图标（`Background task` 叠加后台待命角标）
 *   * `running`：外圈旋转 `--kind` 弧线（`Background task` 走专属慢旋双环）
 *   * `completed`：`kindBadge` 浅底瓷砖 + 右下角 `--kind` 实心微勾角标
 *   * `failed`：红底类型图标 + 右下角实心红叉角标
 */
export function KindStatusTile({
  kind,
  name,
  id,
  status,
  isBlocked = false,
  isWaitingAsk = false,
}: {
  kind: string
  name?: string
  id?: string
  status: 'spawning' | 'running' | 'completed' | 'failed'
  isBlocked?: boolean
  isWaitingAsk?: boolean
}) {
  const isBg = name === 'Background task'

  if (isBlocked) {
    return (
      <span className="relative inline-flex size-[20px] shrink-0 items-center justify-center rounded-[6px] bg-surface-sunk text-text-faint">
        <KindFilledIcon kind={kind} name={name} id={id} className="size-3" />
        <span className="absolute -bottom-0.5 -right-0.5 flex size-[10px] items-center justify-center rounded-full bg-surface text-text-faint">
          <BlockedSlashIcon className="size-[9px]" />
        </span>
      </span>
    )
  }

  if (status === 'spawning') {
    return (
      <span className="relative inline-flex size-[20px] shrink-0 items-center justify-center rounded-[6px] border border-dashed border-text-faint/60 text-text-faint animate-pulse-dot">
        {isBg ? (
          <BackgroundSpawningIcon className="size-3.5" />
        ) : (
          <KindFilledIcon kind={kind} name={name} id={id} className="size-3 opacity-75" />
        )}
      </span>
    )
  }

  if (status === 'running') {
    return (
      <span
        className={`relative inline-flex size-[20px] shrink-0 items-center justify-center rounded-[6px] ${kindBadge}`}
      >
        <KindFilledIcon
          kind={isWaitingAsk ? 'approval' : kind}
          name={isWaitingAsk ? undefined : name}
          id={isWaitingAsk ? undefined : id}
          className="size-3"
        />
        {!isWaitingAsk && (
          <span className={`pointer-events-none absolute -inset-[2px] ${kindText}`}>
            {isBg ? (
              <BackgroundRunningIcon className="size-[24px]" />
            ) : (
              <RunningSpinnerIcon className="size-[24px]" />
            )}
          </span>
        )}
      </span>
    )
  }

  if (status === 'failed') {
    return (
      <span className="relative inline-flex size-[20px] shrink-0 items-center justify-center rounded-[6px] bg-fail/12 text-fail">
        <KindFilledIcon kind={kind} name={name} id={id} className="size-3" />
        <span className="absolute -bottom-[2px] -right-[2px] flex size-[10px] items-center justify-center rounded-full bg-surface text-fail">
          <FailedXFilledIcon className="size-[9.5px]" />
        </span>
      </span>
    )
  }

  // completed：展示 `--kind` 派生浅底类型瓷砖 + 右下角 `--kind` 实心勾微徽标
  return (
    <span
      className={`relative inline-flex size-[20px] shrink-0 items-center justify-center rounded-[6px] ${kindBadge}`}
    >
      <KindFilledIcon kind={kind} name={name} id={id} className="size-3" />
      <span
        className={`absolute -bottom-[2px] -right-[2px] flex size-[10px] items-center justify-center rounded-full bg-surface ${kindText}`}
      >
        <CompletedCheckFilledIcon className="size-[9.5px]" />
      </span>
    </span>
  )
}
