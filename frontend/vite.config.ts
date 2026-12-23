import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  // Older targets rewrite light-dark() in a way that ignores the theme button.
  build: { cssTarget: ["chrome123", "edge123", "firefox120", "safari17.5"] },
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
});
