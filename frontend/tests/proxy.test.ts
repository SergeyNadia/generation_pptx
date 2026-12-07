import { describe, expect, it } from "vitest";

import {
  CSRF_HEADER,
  backendBase,
  csrfOk,
  forwardRequestHeaders,
  forwardResponseHeaders,
  sessionCookieOptions,
  targetPath,
} from "../lib/proxy";

describe("targetPath", () => {
  it("пропускает разрешённые разделы API", () => {
    expect(targetPath(["jobs"])).toBe("/jobs");
    expect(targetPath(["jobs", "1b4e28ba-2fa1-11d2-883f-0016d3cca427", "events"])).toBe(
      "/jobs/1b4e28ba-2fa1-11d2-883f-0016d3cca427/events",
    );
    expect(targetPath(["auth", "me"])).toBe("/auth/me");
  });

  it("не пропускает чужие разделы и обход путей", () => {
    expect(targetPath([])).toBeNull();
    expect(targetPath(["health"])).toBeNull();
    expect(targetPath(["docs"])).toBeNull();
    expect(targetPath(["jobs", ".."])).toBeNull();
    expect(targetPath(["jobs", "..", "..", "etc"])).toBeNull();
    expect(targetPath(["jobs", "a%2F..%2Fb"])).toBeNull();
    expect(targetPath(["jobs", "x".repeat(65)])).toBeNull();
  });
});

describe("заголовки", () => {
  it("подставляет токен из cookie и не пересылает чужие заголовки", () => {
    const source = new Headers({
      "content-type": "application/json",
      cookie: "pptxgen_session=secret",
      authorization: "Bearer forged",
      "x-forwarded-for": "1.2.3.4",
    });
    const result = forwardRequestHeaders(source, "jwt");
    expect(result.get("authorization")).toBe("Bearer jwt");
    expect(result.get("content-type")).toBe("application/json");
    expect(result.get("cookie")).toBeNull();
    expect(result.get("x-forwarded-for")).toBeNull();
  });

  it("без сессии Authorization не передаётся вовсе", () => {
    const source = new Headers({ authorization: "Bearer forged" });
    expect(forwardRequestHeaders(source, undefined).get("authorization")).toBeNull();
  });

  it("из ответа берёт только безопасные заголовки (без set-cookie)", () => {
    const result = forwardResponseHeaders(
      new Headers({ "content-type": "text/event-stream", "set-cookie": "x=1", server: "uvicorn" }),
    );
    expect(result.get("content-type")).toBe("text/event-stream");
    expect(result.get("set-cookie")).toBeNull();
    expect(result.get("server")).toBeNull();
  });

  it("файлы от backend: имя, кэш и ETag доходят до браузера (S3 наружу не виден)", () => {
    const result = forwardResponseHeaders(
      new Headers({
        "content-type": "image/png",
        "content-disposition": "attachment; filename=\"deck.pptx\"",
        "cache-control": "private, max-age=86400, immutable",
        etag: '"v1-1"',
      }),
    );
    expect(result.get("content-disposition")).toContain("deck.pptx");
    expect(result.get("etag")).toBe('"v1-1"');
    expect(result.get("cache-control")).toContain("immutable");
    const request = forwardRequestHeaders(new Headers({ "if-none-match": '"v1-1"' }), "jwt");
    expect(request.get("if-none-match")).toBe('"v1-1"');
  });
});

describe("CSRF и cookie", () => {
  it("изменяющие запросы требуют свой заголовок", () => {
    expect(csrfOk("GET", new Headers())).toBe(true);
    expect(csrfOk("POST", new Headers())).toBe(false);
    expect(csrfOk("POST", new Headers({ [CSRF_HEADER]: "1" }))).toBe(true);
  });

  it("cookie сессии httpOnly и sameSite=strict", () => {
    expect(sessionCookieOptions(true, 3600)).toEqual({
      httpOnly: true,
      sameSite: "strict",
      secure: true,
      path: "/",
      maxAge: 3600,
    });
  });

  it("адрес backend из окружения", () => {
    expect(backendBase({ BACKEND_INTERNAL_URL: "http://backend:8000/" })).toBe("http://backend:8000");
    expect(backendBase({})).toBe("http://localhost:8000");
  });
});
