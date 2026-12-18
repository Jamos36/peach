import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  base: "/",
  plugins: [react()],
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
  build: { outDir: "dist", sourcemap: false },
  // css.include: the theme contrast test reads the real token values from styles.css (?raw).
  test: { environment: "jsdom", setupFiles: ["src/test/setup.ts"], restoreMocks: true, css: { include: [/styles\.css/] } },
});
