import { defineConfig } from "vitest/config";
import { fileURLToPath } from "node:url";

export default defineConfig({
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  test: {
    include: ["tests/**/*.test.{ts,tsx}"],
    environment: "node",
    // `vitest run --coverage` writes coverage/lcov.info for SonarQube Cloud. Every source file is measured, including
    // files no test imports, so untested code is reported as uncovered rather than left out.
    coverage: { provider: "v8", reporter: ["lcov", "text-summary"], include: ["src/**/*.{ts,tsx}"] },
  },
});
