import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import 'virtual:uno.css'
import './styles/design-tokens.css'
import App from './App'

// 初始化主题（支持跟随系统 prefers-color-scheme 与手动切换）
const savedTheme = localStorage.getItem('food_agent_theme_mode')
if (savedTheme === 'dark') {
  document.documentElement.setAttribute('data-theme', 'dark')
  document.documentElement.classList.add('dark')
} else if (savedTheme === 'light') {
  document.documentElement.setAttribute('data-theme', 'light')
  document.documentElement.classList.remove('dark')
} else if (window.matchMedia?.('(prefers-color-scheme: dark)').matches) {
  document.documentElement.classList.add('dark')
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      staleTime: 10_000,
    },
  },
})

const container = document.getElementById('app') || document.getElementById('root')
if (container) {
  const root = createRoot(container)
  root.render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <App />
      </QueryClientProvider>
    </React.StrictMode>,
  )
}
