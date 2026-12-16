import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react(), {
    name: "teamwork-ui-version",
    apply: "build",
    transformIndexHtml: {
      order: "post",
      async handler(html) {
        // 此时入口已包含脚本和样式的内容哈希。同一份产物重复部署不会触发更新。
        const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(html));
        const version = Array.from(new Uint8Array(digest).slice(0, 12), byte => byte.toString(16).padStart(2, "0")).join("");
        return [{ tag: "meta", attrs: { name: "teamwork-ui-version", content: version } }];
      },
    },
  }],
  build: {
    outDir: "../src/teamwork_review_agents/web/dist",
    emptyOutDir: true,
  },
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8080",
    },
  },
});
