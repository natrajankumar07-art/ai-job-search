import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

// Builds the unchanged B12 workspace files in ../src for local use.
// PUBLIC_API_BASE is the name B12 (Astro) exposes; Vite exposes it too via envPrefix.
// Set it in b12/local/.env.local, e.g. PUBLIC_API_BASE=http://127.0.0.1:8770
export default defineConfig({
  plugins: [react(), tailwindcss()],
  envPrefix: 'PUBLIC_',
  // ../src has no node_modules of its own: resolve its packages from this folder.
  resolve: {
    alias: ['react-dom', 'react', 'lucide-react'].map(name => ({
      find: new RegExp(`^${name}(/.*)?$`),
      replacement: `${fileURLToPath(new URL(`./node_modules/${name}`, import.meta.url))}$1`,
    })),
  },
  server: { host: '127.0.0.1', port: 4321, strictPort: true, fs: { allow: ['..'] } },
  preview: { host: '127.0.0.1', port: 4321, strictPort: true },
});
