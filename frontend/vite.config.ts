import fs from 'node:fs';
import path from 'node:path';
import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

/** Stamp dist/sw.js CACHE_NAME per production build so installed PWAs auto-update and purge stale caches. */
function swVersionStampPlugin(): Plugin {
  return {
    name: 'sw-version-stamp',
    apply: 'build',
    closeBundle() {
      const distSwPath = path.resolve(__dirname, 'dist/sw.js');
      if (!fs.existsSync(distSwPath)) return;
      const versionTag = Date.now().toString(36);
      const raw = fs.readFileSync(distSwPath, 'utf-8');
      const stamped = raw.replace(
        /const CACHE_NAME = ['"][^'"]+['"];/,
        `const CACHE_NAME = 'vaultcity-pwa-${versionTag}';`
      );
      fs.writeFileSync(distSwPath, stamped, 'utf-8');
    },
  };
}

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => ({
  plugins: [react(), swVersionStampPlugin()],
  esbuild: mode === 'production' ? { drop: ['console', 'debugger'] } : undefined,
  server: {
    host: '0.0.0.0',
    port: 3000,
    proxy: {
      '/api': {
        target: process.env.VITE_BACKEND_URL || 'http://backend:8000',
        changeOrigin: true,
      },
    },
  },
}));
