import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: '/workbench/assets/',
  build: {
    outDir: '../src/workbench',
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    proxy: {
      '/workbench/business': 'http://127.0.0.1:8080',
      '/workbench/agent': 'http://127.0.0.1:8080',
      '/workbench/operations': 'http://127.0.0.1:8080',
      '/workbench/capabilities': 'http://127.0.0.1:8080',
    },
  },
});
