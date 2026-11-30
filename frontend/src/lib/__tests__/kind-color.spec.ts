import { describe, expect, it } from 'vitest'
import { inferToolKind, KIND_HUE, kindBadge, kindRing, kindText, kindVars, resolveHue } from '../kind-color'

describe('kind-color & oklab derivation', () => {
  it('injects single hex into --kind CSS custom property', () => {
    const hue = resolveHue('read')
    expect(hue).toBe('#4B73FF')
    expect(kindVars(hue)).toEqual({ '--kind': '#4B73FF' })
  })

  it('derives badge, text, and ring strictly via color-mix(in oklab, ...)', () => {
    expect(kindBadge).toContain('color-mix(in_oklab,var(--kind)_16%,white)')
    expect(kindBadge).toContain('color-mix(in_oklab,var(--kind)_88%,black)')
    expect(kindText).toContain('color-mix(in_oklab,var(--kind)_70%,white)')
    expect(kindRing).toContain('color-mix(in_oklab,var(--kind)_40%,transparent)')
    expect(kindBadge).not.toContain('srgb')
  })

  it('maps Food Agent MCP and step kinds to single hex values', () => {
    expect(KIND_HUE.xhs).toMatch(/^#[0-9A-Fa-f]{6}$/)
    expect(KIND_HUE.dianping).toMatch(/^#[0-9A-Fa-f]{6}$/)
    expect(inferToolKind('step2', '采集小红书评论')).toBe('xhs')
    expect(inferToolKind('step5', '大众点评档案')).toBe('dianping')
    expect(resolveHue('unknown_custom_tool')).toBe('#6B7280')
  })
})
