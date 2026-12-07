import { describe, expect, it } from "vitest";

import { healthBody } from "../lib/health";

describe("healthBody", () => {
  it("отдаёт статус ok", () => {
    expect(healthBody()).toMatchObject({ status: "ok", service: "frontend" });
  });
});
