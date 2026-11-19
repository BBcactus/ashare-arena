import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        // 后端端口可用 VITE_API_TARGET 覆盖（8700 被占用时可指向备用实例）
        target: process.env.VITE_API_TARGET ?? "http://localhost:8700",
        changeOrigin: true,
      },
    },
  },
});
