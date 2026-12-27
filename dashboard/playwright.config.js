import { defineConfig } from '@playwright/test'

const python = process.platform === 'win32' ? '..\\.venv\\Scripts\\python.exe' : '../.venv/bin/python'

export default defineConfig({
  testDir: 'tests',
  use: { baseURL: 'http://127.0.0.1:18012', channel: process.env.CI_AGENT_BROWSER || 'chrome' },
  webServer: {
    command: python + ' demo.py --port 18012',
    url: 'http://127.0.0.1:18012',
    timeout: 30000
  }
})
