import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const target = loadEnv(mode, process.cwd(), 'BACKEND_').BACKEND_URL || 'http://127.0.0.1:8000'
  const proxy = { '/api': { target, timeout: 0, proxyTimeout: 0 }, '/health': target }
  return {
    plugins: [react()],
    server: { proxy, host: '127.0.0.1' },
    preview: { proxy, host: '127.0.0.1' },
    build: { target: 'es2022', license: { fileName: 'licenses.txt' } },
  }
})
