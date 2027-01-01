import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'

// Everything the gateway answers. A path that is missing here is answered by Vite, with a page.
const API = ['agents', 'approvals', 'audit', 'counterparties', 'delegate', 'events', 'facts', 'freeze',
  'healthz', 'incident', 'intake', 'mandates', 'pay', 'payout', 'replay', 'revoke', 'runs', 'session',
  'standing', 'status', 'stream', 'unsettled']

const here = (path) => fileURLToPath(new URL(path, import.meta.url))

// The fonts are under the SIL Open Font License, which has to go wherever they go.
const fontLicences = {
  name: 'font-licences',
  generateBundle() {
    for (const font of ['inter', 'jetbrains-mono', 'vt323']) {
      this.emitFile({ type: 'asset', fileName: `assets/${font}-LICENSE.txt`,
        source: readFileSync(here(`./node_modules/@fontsource/${font}/LICENSE`)) })
    }
  },
}

export default defineConfig({
  plugins: [fontLicences],
  // A path, not a prefix: approvals.js in this folder is not GET /approvals.
  server: { proxy: { [`^/(${API.join('|')})(?=[/?]|$)`]: 'http://localhost:8080' } },
  build: {
    // Nothing is put into the page as data:. The policy it runs under allows no such thing.
    assetsInlineLimit: 0,
    modulePreload: { polyfill: false },
    rollupOptions: { input: [here('./index.html'), here('./app.html')] },
  },
})
