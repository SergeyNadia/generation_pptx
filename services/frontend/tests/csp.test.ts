import { describe, expect, it } from "vitest";

import { buildCsp, originOf, STATIC_SECURITY_HEADERS } from "@/lib/csp";

describe("CSP", () => {
  it("скрипты только с nonce, без unsafe-inline в production", () => {
    const csp = buildCsp("abc", [], false);
    expect(csp).toContain("script-src 'self' 'nonce-abc' 'strict-dynamic'");
    expect(csp).not.toContain("unsafe-inline");
    expect(csp).not.toContain("unsafe-eval");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).toContain("object-src 'none'");
    expect(csp).toContain("connect-src 'self'");
  });

  it("картинки — свой origin и S3 для превью", () => {
    const csp = buildCsp("n", ["http://localhost:8333"], false);
    expect(csp).toContain("img-src 'self' data: blob: http://localhost:8333");
  });

  it("unsafe-eval только в dev", () => {
    expect(buildCsp("n", [], true)).toContain("'unsafe-eval'");
  });

  it("origin из S3_PUBLIC_ENDPOINT: путь отбрасывается, мусор — нет", () => {
    expect(originOf("http://localhost:8333/pptxgen?x=1")).toBe("http://localhost:8333");
    expect(originOf("javascript:alert(1)")).toBeNull();
    expect(originOf("not a url")).toBeNull();
    expect(originOf(undefined)).toBeNull();
  });

  it("запрет фреймов и подмены типа", () => {
    expect(STATIC_SECURITY_HEADERS["X-Frame-Options"]).toBe("DENY");
    expect(STATIC_SECURITY_HEADERS["X-Content-Type-Options"]).toBe("nosniff");
  });
});
