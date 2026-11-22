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
    // 0.0.0.0 = 监听所有网卡，局域网内其他设备可通过 http://<本机IPv4>:5173 访问。
    // 代理 target 仍指本机 127.0.0.1:8700：转发发生在 vite 服务端，后端就在同机。
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        // 后端端口可用 VITE_API_TARGET 覆盖（8700 被占用时可指向备用实例）
        target: process.env.VITE_API_TARGET ?? "http://127.0.0.1:8700",
        changeOrigin: true,
      },
    },
  },
});
