import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import { hybridMockApi } from './hybridVision.mock-api.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const fixture = '/tests/hybridVision.mock.html';
const staticPath = /^(?:\/src\/|\/node_modules\/|\/@(?:vite|id)\/|\/@react-refresh$|\/tests\/hybridVision\.mock\.jsx$)/;

export default defineConfig({
  root,
  envDir: false,
  publicDir: false,
  cacheDir: 'node_modules/.vite-hybrid-vision',
  define: { 'import.meta.env.VITE_API_URL': JSON.stringify('/__hybrid_api') },
  plugins: [react(), {
    name: 'hybrid-vision-mock-only',
    configureServer(server) {
      const api = hybridMockApi();
      server.middlewares.use((req, res, next) => {
        res.setHeader('X-Hybrid-Mock', '1');
        res.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; font-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
        res.setHeader('Cache-Control', 'no-store');
        const path = new URL(req.url, 'http://127.0.0.1').pathname;
        if (path.startsWith('/__hybrid_api/')) {
          void api(req, res, path).catch(() => {
            if (!res.destroyed && !res.headersSent) res.writeHead(400).end('Invalid mock request');
          });
        } else if (req.method === 'GET' && (path === fixture || staticPath.test(path))) {
          next();
        } else {
          res.writeHead(403).end('Hybrid OCR fixture: route blocked');
        }
      });
    },
  }],
  server: { host: '127.0.0.1', port: 5173, strictPort: true, hmr: false, ws: false },
});
