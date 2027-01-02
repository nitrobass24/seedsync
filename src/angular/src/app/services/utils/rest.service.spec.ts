import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { TestBed } from "@angular/core/testing";
import {
  provideHttpClient,
} from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";

import { RestService, WebReaction } from "./rest.service";
import { LoggerService } from "./logger.service";

describe("RestService", () => {
  let service: RestService;
  let httpTesting: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        RestService,
        provideHttpClient(),
        provideHttpClientTesting(),
        {
          provide: LoggerService,
          useValue: {
            debug: vi.fn(),
            error: vi.fn(),
            info: vi.fn(),
            warn: vi.fn(),
          },
        },
      ],
    });
    service = TestBed.inject(RestService);
    httpTesting = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpTesting.verify();
  });

  // --- Successful GET ---

  it("should return a successful WebReaction for a 200 response", () => {
    let result: WebReaction | undefined;
    service.sendRequest("/server/config/get").subscribe((r) => (result = r));

    const req = httpTesting.expectOne("/server/config/get");
    expect(req.request.method).toBe("GET");
    req.flush("response body");

    expect(result!.success).toBe(true);
    expect(result!.data).toBe("response body");
    expect(result!.errorMessage).toBeNull();
  });

  it("should request with responseType text", () => {
    service.sendRequest("/server/test").subscribe();

    const req = httpTesting.expectOne("/server/test");
    expect(req.request.responseType).toBe("text");
    req.flush("");
  });

  // --- Error handling ---

  it("should return a failed WebReaction for a 404 response", () => {
    let result: WebReaction | undefined;
    service.sendRequest("/server/missing").subscribe((r) => (result = r));

    httpTesting
      .expectOne("/server/missing")
      .flush("Not Found", { status: 404, statusText: "Not Found" });

    expect(result!.success).toBe(false);
    expect(result!.data).toBeNull();
    expect(result!.errorMessage).toBe("Not Found");
  });

  it("should return a failed WebReaction for a 500 response", () => {
    let result: WebReaction | undefined;
    service.sendRequest("/server/error").subscribe((r) => (result = r));

    httpTesting
      .expectOne("/server/error")
      .flush("Internal Server Error", {
        status: 500,
        statusText: "Internal Server Error",
      });

    expect(result!.success).toBe(false);
    expect(result!.data).toBeNull();
    expect(result!.errorMessage).toBe("Internal Server Error");
  });

  it("should take the message out of the web server's own error page", () => {
    let result: WebReaction | undefined;
    service.sendRequest("/server/limited").subscribe((r) => (result = r));

    httpTesting
      .expectOne("/server/limited")
      .flush("\n    <!DOCTYPE HTML><html><head><title>Error: 429 Too Many Requests</title></head><body><pre>Rate limit exceeded</pre></body></html>\n", {
        status: 429,
        statusText: "Too Many Requests",
      });

    expect(result!.errorMessage).toBe("Rate limit exceeded");
  });

  it.each([
    ["nginx", "<html>\r\n<head><title>502</title></head>\r\n<body>\r\n<h1>502 Bad Gateway</h1>\r\n</body>\r\n</html>", "502 Bad Gateway"],
    ["a page without <pre>", "<!doctype html><html><body><style>p{}</style><p>Proxy &lt;b&gt;error</p></body></html>", "502 Bad Gateway"],
    ["an empty page", "<!DOCTYPE html><html></html>", "502 Bad Gateway"],
  ])("should show only the status for an error page from %s, never the URL: it can hold a password", (_from, page, expected) => {
    let result: WebReaction | undefined;
    const url = "/server/config/set/lftp/remote_password/hunter2";
    service.sendRequest(url).subscribe((r) => (result = r));

    httpTesting.expectOne(url).flush(page, { status: 502, statusText: "Bad Gateway" });

    expect(result!.errorMessage).toBe(expected);
  });

  it("should not show the <pre> of a page that isn't SeedSync's own: it can hold the URL", () => {
    let result: WebReaction | undefined;
    const url = "/server/config/set/lftp/remote_password/hunter2";
    service.sendRequest(url).subscribe((r) => (result = r));

    httpTesting
      .expectOne(url)
      .flush(`<!DOCTYPE html><html><head><title>Error</title></head><body><pre>Cannot GET ${url}</pre></body></html>`, {
        status: 404,
        statusText: "Not Found",
      });

    expect(result!.errorMessage).toBe("404 Not Found");
  });

  it("should handle network error (Event-based error)", () => {
    let result: WebReaction | undefined;
    service.sendRequest("/server/network-fail").subscribe((r) => (result = r));

    httpTesting
      .expectOne("/server/network-fail")
      .error(new ProgressEvent("error"));

    expect(result!.success).toBe(false);
    expect(result!.data).toBeNull();
    expect(result!.errorMessage).toBe("error");
  });

  // --- shareReplay behavior ---

  it("should replay the last value to late subscribers via shareReplay", () => {
    const obs = service.sendRequest("/server/config/get");

    // First subscriber triggers the request
    let result1: WebReaction | undefined;
    obs.subscribe((r) => (result1 = r));

    httpTesting.expectOne("/server/config/get").flush("data");

    // Late subscriber should still get the value
    let result2: WebReaction | undefined;
    obs.subscribe((r) => (result2 = r));

    expect(result1!.data).toBe("data");
    expect(result2!.data).toBe("data");
  });

  // --- URL construction ---

  it("should send GET to the exact URL provided", () => {
    service.sendRequest("/server/command/queue/my%20file").subscribe();

    const req = httpTesting.expectOne("/server/command/queue/my%20file");
    expect(req.request.method).toBe("GET");
    req.flush("");
  });

});
