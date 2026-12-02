import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Allow asynchronous DOM updates under parallel Vitest runs.
configure({ asyncUtilTimeout: 3000 });

afterEach(() => {
  window.history.replaceState({}, "", "/");
  vi.restoreAllMocks();
});
