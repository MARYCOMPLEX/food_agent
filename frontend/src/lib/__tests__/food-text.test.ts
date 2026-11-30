import { describe, expect, it } from 'vitest'
import {
  cleanSocialMarkdown,
  cleanSocialText,
  normalizeAveragePrice,
  normalizeShopRating,
  polishAssistantSummary,
} from '../food-text'
import { renderMarkdown } from '../../shared/markdown/renderMarkdown'
import { kindBadge, kindSolid, kindText, kindVars, resolveHue } from '../kind-color'
import {
  normalizeToolApproval,
  resolveToolApprovalPolicy,
} from '../../components/chat/turn-activity/toolApprovalPrefs'
import {
  buildRecoveredResearchTools,
  mapBackendRestaurantsToCards,
} from '../../hooks/useChat'

describe('food-text & merchant card normalization', () => {
  it('strips Xiaohongshu bracket stickers without harming normal text', () => {
    expect(cleanSocialText('楠香雅苑 这边的路边摊 东北亮哥烧烤！[黄金薯R]')).toBe(
      '楠香雅苑 这边的路边摊 东北亮哥烧烤！',
    )
    expect(cleanSocialText('牛new、农乐园、龙哥，你就吃去吧[doge][赞R]')).toBe(
      '牛new、农乐园、龙哥，你就吃去吧',
    )
  })

  it('rejects 0..1 extraction confidence scores as 5-star shop ratings', () => {
    expect(normalizeShopRating(0.5)).toBeUndefined()
    expect(normalizeShopRating(0.85)).toBeUndefined()
    expect(normalizeShopRating(4.68)).toBe(4.7)
    expect(normalizeAveragePrice('¥68/人')).toBe('68')
    expect(normalizeAveragePrice(null)).toBeUndefined()
  })

  it('polishes raw backend partial summaries into natural prose', () => {
    const raw =
      '已从评论证据识别 27 家候选店铺，补充 0 份结构化店铺资料（partial）；依据证据：192 条\n推荐店铺: 东北亮哥烧烤, 云磊烧烤, 农乐园'
    const polished = polishAssistantSummary(raw, true)
    expect(polished).not.toContain('(partial)')
    expect(polished).not.toContain('（partial）')
    expect(polished).toContain('**192 条**')
    expect(polished).toContain('**东北亮哥烧烤**')
  })

  it('preserves Markdown paragraph breaks, bullet lists, and blockquotes for HTML rendering', () => {
    const rawMd = [
      '从小红书实时采集的 **9 篇**笔记、**289 条**真实食客评论中交叉核验，筛出 **6 家**口碑候选店；大众点评已补全 **6 家**门店的权威评分、人均价格与实拍。',
      '',
      '- **叶记潮汕鲜牛肉火锅**（吴兴区｜★ 4.6 · 人均 ¥85）：鲜切吊龙品质稳[赞R]',
      '- **小乔面馆**（长兴县｜★ 4.4 · 人均 ¥22）：本地老客常去的浇头干挑面',
      '',
      '> **口碑分歧提醒**：部分门店高峰期排队较久，建议错峰前往。',
    ].join('\n')

    expect(cleanSocialMarkdown(rawMd)).toContain('\n\n- **叶记潮汕鲜牛肉火锅**')
    const polished = polishAssistantSummary(rawMd, true)
    expect(polished).not.toContain('[赞R]')
    expect(polished).toContain('\n\n- **叶记潮汕鲜牛肉火锅**')
    const html = renderMarkdown(polished)
    expect(html).toContain('<ul>')
    expect(html).toContain('<li><strong>叶记潮汕鲜牛肉火锅</strong>')
    expect(html).toContain('<blockquote>')
  })

  it('repairs truncated stream splices and inline list items into clean Markdown', () => {
    const corrupted =
      '从小红书实时采集的9篇笔记、289条真实食客评论中核验，筛出6家口碑候选店；大众点评已补全6家门店的权威评分、价格、地址与实拍。 - **叶记潮汕鲜牛肉火锅**（已从评论证据识别 10 家候选店铺，补充 6 份结构化店铺资料，保留 7 个待核实争议；关键发现：评论中可保留为候选真实店名包括老湖州面馆等。；“潮八居”存在未解决卫生与服务争议：多名评论称态度差。；依据证据：368 条'
    const polished = polishAssistantSummary(corrupted, true)
    expect(polished).not.toContain('已从评论证据识别')
    expect(polished).not.toContain('。；')
    const html = renderMarkdown(polished)
    expect(html).toContain('<ul>')
    expect(html).toContain('<li><strong>关键线索</strong>')
    expect(html).toContain('<li><strong>口碑争议</strong>')
  })

  it('maps backend restaurants cleanly and builds 6-step recovered checklist', () => {
    const mapped = mapBackendRestaurantsToCards([
      {
        id: 'shop_1',
        name: '东北亮哥烧烤',
        score: 0.5,
        pros: ['楠香雅苑 这边的路边摊 东北亮哥烧烤！[黄金薯R]', '炭火现烤烟火气足[赞R]'],
      },
    ])
    expect(mapped.recommendations[0]?.title).toBe('东北亮哥烧烤')
    expect(mapped.recommendations[0]?.score).toBeUndefined()
    expect(mapped.recommendations[0]?.confidence).toBe(0.5)
    expect(mapped.recommendations[0]?.summary).toBe('楠香雅苑 这边的路边摊 东北亮哥烧烤！')
    expect(mapped.recommendations[0]?.highlights).toEqual(['炭火现烤烟火气足'])

    const tools = buildRecoveredResearchTools('已从评论证据识别 27 家候选店铺；依据证据：192 条', 27)
    expect(tools).toHaveLength(6)
    expect(tools.every((t) => t.status === 'completed')).toBe(true)
    expect(tools.every((t) => Boolean(t.hue) && t.resultStatus === 'succeeded')).toBe(true)
    expect(tools.map((t) => t.kind)).toEqual([
      'think',
      'xhs',
      'candidates',
      'evidence',
      'dianping',
      'write',
    ])
  })

  it('derives oklab kind colors and normalizes 3-tier HITL tool approval preferences', () => {
    expect(kindVars('#4B73FF')).toEqual({ '--kind': '#4B73FF' })
    expect(resolveHue('web')).toMatch(/^#/)
    expect(kindBadge).toContain('color-mix(in_oklab,var(--kind)_16%,white)')
    expect(kindBadge).toContain('color-mix(in_oklab,var(--kind)_88%,black)')
    expect(kindSolid).toContain('bg-[var(--kind)]')
    expect(kindText).toContain('color-mix(in_oklab,var(--kind)_70%,white)')

    const fallbackPref = normalizeToolApproval({ tool_name: 'export_audit_bundle' })
    expect(fallbackPref.approval_preference).toBe('ask')

    const prefs = [
      normalizeToolApproval({
        integration_name: 'workspace',
        tool_name: 'export_audit_bundle',
        approval_preference: 'never',
      }),
    ]
    expect(resolveToolApprovalPolicy(prefs, 'export_audit_bundle', 'ask')).toBe('never')
    expect(resolveToolApprovalPolicy(prefs, 'xhs_mcp_search', 'always')).toBe('always')
  })
})
