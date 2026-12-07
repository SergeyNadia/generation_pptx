import { describe, expect, it } from "vitest";

import { viaBff } from "@/lib/api";
import { buildCsp, STATIC_SECURITY_HEADERS } from "@/lib/csp";

describe("CSP", () => {
  it("скрипты только с nonce, без unsafe-inline в production", () => {
    const csp = buildCsp("abc", false);
    expect(csp).toContain("script-src 'self' 'nonce-abc' 'strict-dynamic'");
    expect(csp).not.toContain("unsafe-inline");
    expect(csp).not.toContain("unsafe-eval");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).toContain("object-src 'none'");
    expect(csp).toContain("connect-src 'self'");
  });

  it("картинки — только свой origin: превью отдаёт backend через BFF, S3 наружу не виден", () => {
    const csp = buildCsp("n", false);
    expect(csp).toContain("img-src 'self' data: blob:;");
    expect(csp).not.toContain("8333");
  });

  it("unsafe-eval только в dev", () => {
    expect(buildCsp("n", true)).toContain("'unsafe-eval'");
  });

  it("адреса файлов backend превращаются в пути BFF, чужие — отклоняются", () => {
    expect(viaBff("/versions/v1/previews/1")).toBe("/api/backend/versions/v1/previews/1");
    expect(viaBff("/versions/v1/file")).toBe("/api/backend/versions/v1/file");
    expect(() => viaBff("http://seaweedfs:8333/pptxgen/x.png")).toThrow();
    expect(() => viaBff("//evil.example/x")).toThrow();
  });

  it("запрет фреймов и подмены типа", () => {
    expect(STATIC_SECURITY_HEADERS["X-Frame-Options"]).toBe("DENY");
    expect(STATIC_SECURITY_HEADERS["X-Content-Type-Options"]).toBe("nosniff");
  });
});
