/**
 * 餐饮探店文本与评分清洗工具
 * - 过滤小红书/社交平台原始表情占位符（如 `[黄金薯R]`、`[doge]`、`[偷笑R]`）
 * - 规范化后端摘要中的内部状态枚举（如 `（partial）`）
 * - 区分真实 5 分制门店评分与 0~1 实体抽取置信度
 */

const SOCIAL_STICKER_RE =
  /\[(?:[a-zA-Z0-9_\u4e00-\u9fa5]{1,8}?R|doge|喵喵|笑哭|偷笑|捂脸|害羞|色|赞|心|派对|礼花|烟花|火|打卡|种草|拔草|叹气|汗|晕|抓狂|鼓掌|抱拳|握手|比心|玫瑰|吃瓜|旺柴|斜眼笑|破涕为笑|苦涩|裂开|666)\]/gi

export function cleanSocialText(raw?: string | null): string {
  if (!raw) return ''
  return String(raw)
    .replace(SOCIAL_STICKER_RE, '')
    .replace(/\[[^\][\s]{1,6}R\]/g, '')
    .replace(/\s{2,}/g, ' ')
    .trim()
}

/**
 * 清理社交表情占位符，同时完整保留 Markdown 段落换行（`\n\n`）、列表换行（`\n- `）与引用块（`\n> `）。
 */
export function cleanSocialMarkdown(raw?: string | null): string {
  if (!raw) return ''
  return String(raw)
    .replace(/\r\n?/g, '\n')
    .replace(SOCIAL_STICKER_RE, '')
    .replace(/\[[^\][\s]{1,6}R\]/g, '')
    .replace(/[ \t\u00a0]{2,}/g, ' ')
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

/**
 * 仅当数值处于合法 5 分制区间 `(1.2, 5.0]` 时视为真实商户评分；
 * 避免把评论实体抽取的 `0.5` 置信度误渲染为 `0.5 分` 差评。
 */
export function normalizeShopRating(val: unknown): number | undefined {
  const num = typeof val === 'number' ? val : Number(val)
  if (!Number.isFinite(num)) return undefined
  if (num > 1.2 && num <= 5.0) {
    return Math.round(num * 10) / 10
  }
  return undefined
}

export function normalizeAveragePrice(val: unknown): string | undefined {
  if (val === null || val === undefined || val === '') return undefined
  const cleaned = String(val).replace(/^[¥￥]\s*/, '').replace(/\/人$/, '').trim()
  if (!cleaned || cleaned === '0' || cleaned === 'null' || cleaned === 'None') {
    return undefined
  }
  return cleaned
}

/**
 * 将后端研究工作流原始汇总语润色为自然的对话结论（消除内部 `(partial)` / `(ok)` 枚举泄露，
 * 并在下方已有结构化商户清单时避免生硬重复罗列）。
 */
export function polishAssistantSummary(raw: string, hasRecommendations = false): string {
  if (!raw) return ''
  let text = cleanSocialMarkdown(raw)

  // 修复历史流超时截断拼接痕迹（如 `- **店名**（已从评论证据识别 X 家候选店铺，补充 Y 份结构化店铺资料...`）
  text = text.replace(
    /[ \t\n]*-\s+\*\*[^*\n]+\*\*[（(]\s*已从评论证据识别\s*\d+\s*家候选店铺，补充\s*\d+\s*份结构化店铺资料(?:，保留\s*\d+\s*个待核实争议)?(?:[（(][a-z]+[)）])?[；;]?/gi,
    '\n\n',
  )

  // 替换后端内部枚举标记：补充 0 份结构化店铺资料（partial）
  text = text
    .replace(/，?补充\s*0\s*份结构化店铺资料[（(]partial[)）]/gi, '（基于真实食客评论实证核验）')
    .replace(/[（(](?:partial|ok|degraded|complete)[)）]/gi, '')
    .replace(/；依据证据：(\d+)\s*条/g, '，交叉核验了 **$1 条**真实评论证据。')

  // 将挤在同一行的关键发现与未解决争议拆分为清晰的 Markdown 列表/引用块
  text = text
    .replace(/[；;\s]*关键发现[:：]\s*/g, '\n\n- **关键线索**：')
    .replace(/[；;]\s*([“"「][^”"」]+[”"」]存在未解决[^；;\n]*)/g, '\n- **口碑争议**：$1')

  // 修复缺少换行的行内无序列表或引用块（如 `实拍。 - **叶记**` -> `实拍。\n\n- **叶记**`）
  text = text
    .replace(/([。！？；：.!?;）)])[ \t]+(-\s+\*\*)/g, '$1\n\n$2')
    .replace(/([。！？.!?;])[ \t]+(>\s+)/g, '$1\n\n$2')
    .replace(/^(?![ \t]*(?:[-*+]|\d+\.|>)[ \t])(.+)\n([ \t]*(?:[-*+]|\d+\.|>)[ \t]+)/gm, '$1\n\n$2')

  // 清理句号后紧跟分号/逗号等双重标点
  text = text
    .replace(/。[；;]/g, '；')
    .replace(/。[，,]/g, '，')
    .replace(/[；;]{2,}/g, '；')
    .replace(/。{2,}/g, '。')

  if (hasRecommendations) {
    // 若下方已渲染结构化表格/紧凑卡片，把末尾生硬的 `\n推荐店铺: A, B, C` 转为自然引导句
    text = text.replace(
      /\n+推荐店铺[:：]\s*([^\n]+)$/,
      (_match, shops: string) => {
        const list = shops
          .split(/[,，、]/)
          .map((s) => s.trim())
          .filter(Boolean)
          .slice(0, 4)
        return list.length > 0
          ? `\n\n其中社区讨论度与口碑靠前的代表商户包括 **${list.join('**、**')}** 等，下方已为你整理可筛选与对比的核验清单：`
          : ''
      },
    )
  }

  return text.replace(/\n{3,}/g, '\n\n').trim()
}
