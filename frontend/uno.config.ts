import { defineConfig, presetAttributify, presetIcons, presetUno } from 'unocss'

export default defineConfig({
  presets: [
    presetUno({
      dark: 'class',
    }),
    presetAttributify(),
    presetIcons(),
  ],
  theme: {
    colors: {
      ink: {
        0: 'var(--color-ink-0)',
        25: 'var(--color-ink-25)',
        50: 'var(--color-ink-50)',
        75: 'var(--color-ink-75)',
        100: 'var(--color-ink-100)',
        125: 'var(--color-ink-125)',
        150: 'var(--color-ink-150)',
        175: 'var(--color-ink-175)',
        200: 'var(--color-ink-200)',
        300: 'var(--color-ink-300)',
        400: 'var(--color-ink-400)',
        500: 'var(--color-ink-500)',
        600: 'var(--color-ink-600)',
        700: 'var(--color-ink-700)',
        800: 'var(--color-ink-800)',
        900: 'var(--color-ink-900)',
      },
      surface: {
        DEFAULT: 'var(--color-surface)',
        card: 'var(--color-surface-card)',
        sunk: 'var(--color-surface-sunk)',
      },
      line: 'var(--color-line)',
      text: {
        DEFAULT: 'var(--color-text)',
        muted: 'var(--color-text-muted)',
        faint: 'var(--color-text-faint)',
      },
      run: 'var(--color-run)',
      ok: 'var(--color-ok)',
      fail: 'var(--color-fail)',
      wait: 'var(--color-wait)',
      openai: {
        50: '#f0fdf4',
        100: '#dcfce7',
        200: '#bbf7d0',
        300: '#86efac',
        400: '#4ade80',
        500: '#10a37f',
        600: '#0e8c6d',
        700: '#0b7359',
        800: '#095d48',
        900: '#064737',
      },
    },
    borderRadius: {
      card: 'var(--radius-card)',
      panel: 'var(--radius-panel)',
      input: 'var(--radius-input)',
    },
    fontFamily: {
      sans: 'var(--font-sans)',
      mono: 'var(--font-mono)',
    },
    boxShadow: {
      'openai-input': '0 0 24px rgba(0, 0, 0, 0.06), 0 2px 6px rgba(0, 0, 0, 0.04)',
      'openai-card': '0 1px 2px 0 rgba(0, 0, 0, 0.04)',
      'openai-card-hover': '0 4px 16px 0 rgba(0, 0, 0, 0.08)',
      'openai-dropdown': '0 10px 38px -10px rgba(22, 23, 24, 0.35), 0 10px 20px -15px rgba(22, 23, 24, 0.2)',
    },
  },
  shortcuts: {
    'openai-btn-primary': 'bg-zinc-900 hover:bg-zinc-800 text-white rounded-full px-4 py-2 text-sm font-medium transition-colors disabled:opacity-40 disabled:cursor-not-allowed',
    'openai-btn-secondary': 'bg-white hover:bg-zinc-50 border border-zinc-200 text-zinc-700 rounded-full px-4 py-2 text-sm font-medium transition-colors shadow-xs',
    'openai-badge': 'inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium bg-zinc-100 text-zinc-700 border border-zinc-200/60',
    'openai-card-base': 'bg-white border border-zinc-200 rounded-2xl transition-all duration-200',
  },
})
