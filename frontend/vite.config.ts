import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// Preserve the browser-facing Host for the backend's same-origin write checks.
const proxy = { '/api': { target: 'http://127.0.0.1:18765', changeOrigin: false } }

export default defineConfig({
  plugins: [vue()],
  server: { proxy },
  preview: { proxy },
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [{ name: 'element-plus', test: /[\\/]element-plus[\\/]/ }],
        },
      },
    },
  },
})
