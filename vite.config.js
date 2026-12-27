import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import fs from 'node:fs'

// index.html is written for 2026; its titles follow scripts/season.json
const { season } = JSON.parse(fs.readFileSync(new URL('./scripts/season.json', import.meta.url), 'utf8'))
const seasonTitles = { name: 'season-titles', transformIndexHtml: html => html.replaceAll('2026', String(season)) }

export default defineConfig(({ isSsrBuild }) => ({
  plugins: [react(), seasonTitles],
  // IMPORTANT: Change 'f1-dashboard' to match your GitHub repo name
  base: '/f1-dashboard/',
  // The SSR build (src/prerender.jsx, for scripts/prerender.mjs) needs no copy of public/
  build: { copyPublicDir: !isSsrBuild },
}))
