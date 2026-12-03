/**
 * 单色相表：每个工具或产物类型只配 1 个 hex 主色，
 * 所有徽章底色、文字色、描边与光晕统一通过 `color-mix(in oklab, var(--kind) ...)` 自动派生。
 */
export const KIND_HUE = {
  // —— 通用编码与研究工具类型 ——
  read: '#4B73FF',        // 读文件 / 读档案 · 蓝
  write: '#8B5CF6',       // 写文件 / 生成报告 · 紫
  edit: '#8B5CF6',        // 修改文件 · 紫
  delete: '#EF4444',      // 删除操作 · 红
  bash: '#0EA5E9',        // 执行命令 · 青
  search: '#F59E0B',      // 检索查询 · 橙
  web: '#10B981',         // 联网抓取 · 绿
  think: '#A855F7',       // 意图解析 / 推理 · 紫粉
  todo: '#6366F1',        // 任务规划 · 靛
  screenshot: '#EC4899',  // 截图取证 · 粉

  // —— 产物类型 ——
  website: '#4B73FF',
  app: '#8B5CF6',
  dashboard: '#F59E0B',

  // —— Food Agent 探店多源 MCP 与调研阶段 ——
  intent: '#A855F7',      // Step 1: 意图解析
  xhs: '#F43F5E',         // Step 2: 小红书 MCP 笔记与评论采集
  candidates: '#6366F1',  // Step 3: 候选商户识别
  evidence: '#10B981',    // Step 4: 评论证据链交叉核验
  dianping: '#F59E0B',    // Step 5: 大众点评 MCP 门店事实档案
  ctrip: '#0EA5E9',       // 携程旅行 MCP 酒店与出行核验
  geo: '#0D9488',         // 高德路网与空间通勤测算
  profile: '#4B73FF',     // 商户画像构建
  synthesize: '#8B5CF6',  // Step 6: 综合评估与排序推荐
  approval: '#D97706',    // 高风险操作审批
} as const

export type ToolKind = keyof typeof KIND_HUE | (string & {})

export const resolveHue = (kind: string): string =>
  KIND_HUE[kind as keyof typeof KIND_HUE] ?? '#6B7280'

/**
 * 根据后端步骤 ID、工具名或描述推断语义 kind
 */
export function inferToolKind(nameOrStep?: string, label?: string): string {
  const raw = `${nameOrStep ?? ''} ${label ?? ''}`.toLowerCase()
  if (raw.includes('background task') || raw.includes('background')) return 'bash'
  if (raw.includes('step_corpus') || raw.includes('会话记忆') || raw.includes('历史语料')) return 'read'
  if (raw.includes('step_ctrip') || raw.includes('ctrip') || raw.includes('携程') || raw.includes('酒店')) return 'ctrip'
  if (raw.includes('step_geo') || raw.includes('geo') || raw.includes('高德') || raw.includes('路网') || raw.includes('通勤')) return 'web'
  if (raw.includes('xhs') || raw.includes('小红书') || raw.includes('step2')) return 'xhs'
  if (raw.includes('dianping') || raw.includes('大众点评') || raw.includes('点评') || raw.includes('step5')) return 'dianping'
  if (raw.includes('step1') || raw.includes('意图') || raw.includes('intent') || raw.includes('think')) return 'think'
  if (raw.includes('step3') || raw.includes('候选') || raw.includes('candidate') || raw.includes('门店')) return 'candidates'
  if (raw.includes('todo') || raw.includes('清单')) return 'todo'
  if (raw.includes('step4') || raw.includes('证据') || raw.includes('评论') || raw.includes('evidence')) return 'evidence'
  if (raw.includes('step6') || raw.includes('综合') || raw.includes('synthesi') || raw.includes('总结') || raw.includes('write') || raw.includes('export') || raw.includes('写入')) return 'write'
  if (raw.includes('approval') || raw.includes('审批') || raw.includes('授权')) return 'approval'
  if (raw.includes('screenshot') || raw.includes('截图') || raw.includes('media')) return 'screenshot'
  if (raw.includes('delete') || raw.includes('remove')) return 'delete'
  if (raw.includes('bash') || raw.includes('exec') || raw.includes('cmd')) return 'bash'
  if (raw.includes('read') || raw.includes('profile') || raw.includes('档案')) return 'read'
  if (raw.includes('web_search') || raw.includes('联网')) return 'web'
  if (raw.includes('search') || raw.includes('搜索') || raw.includes('检索')) return 'search'
  return 'web'
}
