import { useState } from 'react'
import { Check, ChevronDown } from 'lucide-react'
import { kindBadge, kindText } from '../../../lib/kind-color'

export interface TaskListItem {
  id: string
  title: string
  done?: boolean
  active?: boolean
}

/**
 * 对应 `TasksList`：在无卡片内联树下实时流式渲染工具子条目（如逐篇命中的小红书笔记、实时提取的候选店名、逐家大众点评核验结果及 Todo 任务清单）
 */
export function TasksList({
  items,
  isRunning = false,
}: {
  items: TaskListItem[]
  isRunning?: boolean
}) {
  const [expanded, setExpanded] = useState(false)

  if (!Array.isArray(items) || items.length === 0) return null

  const maxCollapsed = isRunning ? 6 : 4
  const shouldCollapse = !expanded && items.length > maxCollapsed
  // 运行中默认优先展示最新到达与正在拉取的条目，便于用户肉眼看到逐条滚动刷新的实时流
  const visibleItems = shouldCollapse
    ? isRunning
      ? items.slice(-maxCollapsed)
      : items.slice(0, maxCollapsed)
    : items
  const hiddenCount = items.length - visibleItems.length

  return (
    <div className="ml-6 mt-1 space-y-1">
      {shouldCollapse && isRunning && hiddenCount > 0 && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            setExpanded(true)
          }}
          className="inline-flex items-center gap-1 rounded-[4px] bg-transparent hover:bg-surface-sunk border-none px-1 py-0 text-[11px] text-text-faint hover:text-text cursor-pointer"
        >
          <ChevronDown className="size-3" />
          <span>查看更早采集的 {hiddenCount} 条记录</span>
        </button>
      )}

      <ul className="m-0 list-none p-0 space-y-1">
        {visibleItems.map((item) => (
          <li
            key={item.id}
            className="starting-enter flex items-center gap-2 text-[11.5px] leading-snug min-w-0"
          >
            {item.done ? (
              <span
                className={`inline-flex size-3.5 shrink-0 items-center justify-center rounded-[4px] ${kindBadge}`}
              >
                <Check className="size-2.5 stroke-[2.6]" />
              </span>
            ) : item.active ? (
              <span
                className={`inline-flex size-3.5 shrink-0 items-center justify-center rounded-[4px] border border-current ${kindText}`}
              >
                <span className="size-1.5 rounded-full bg-current animate-pulse-dot" />
              </span>
            ) : (
              <span className="inline-flex size-3.5 shrink-0 rounded-[4px] border border-line" />
            )}

            <span
              className={`truncate ${
                item.done
                  ? 'text-text-muted'
                  : item.active
                    ? 'font-[480] text-text'
                    : 'text-text-faint'
              }`}
            >
              {item.title}
            </span>
          </li>
        ))}
      </ul>

      {(!isRunning || expanded) && items.length > maxCollapsed && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            setExpanded((prev) => !prev)
          }}
          className="inline-flex items-center gap-1 rounded-[4px] bg-transparent hover:bg-surface-sunk border-none px-1 py-0 text-[11px] text-text-faint hover:text-text cursor-pointer"
        >
          <ChevronDown
            className={`size-3 transition-transform ${expanded ? 'rotate-180' : ''}`}
          />
          <span>
            {expanded ? '收起明细' : `展开全部 ${items.length} 条记录`}
          </span>
        </button>
      )}
    </div>
  )
}
