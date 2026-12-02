import { availableParallelism } from "node:os";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  test: {
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    // Limit concurrent jsdom startup on Windows while keeping Vitest's run default on smaller hosts.
    maxWorkers: process.platform === "win32"
      ? Math.min(2, Math.max(1, availableParallelism() - 1))
      : undefined,
  },
});
