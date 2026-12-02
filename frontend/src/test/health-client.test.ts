import { afterEach, expect, it, vi } from "vitest";
import { HealthService } from "../api/generated/services/HealthService";
import { DashboardService } from "../api/generated/services/DashboardService";

const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
afterEach(() => vi.unstubAllGlobals());

it("uses the operation-level root server for health and the global base for business requests", async () => {
  vi.stubGlobal("fetch", fetchMock);
  await HealthService.getHealth();
  await DashboardService.getDashboardSummary();
  expect(fetchMock.mock.calls[0][0]).toBe("/health");
  expect(fetchMock.mock.calls[0][1].method).toBe("GET");
  expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/dashboard/summary");
});
