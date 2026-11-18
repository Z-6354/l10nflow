import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { api, apiPage, setIdentity } from "../src/api/client.ts";

const originalFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = originalFetch;
  setIdentity(null);
});

test("paginated requests retain cursors after the first 200 projects", async () => {
  let page = 0;
  globalThis.fetch = async (url) => {
    const parsed = new URL(String(url), "https://example.invalid");
    assert.equal(
      parsed.searchParams.get("cursor"),
      page === 0 ? null : String(page * 50),
    );
    const start = page++ * 50;
    const data = Array.from({ length: Math.min(50, 205 - start) }, (_, i) => ({
      id: start + i,
    }));
    return Response.json({
      data,
      meta: {
        request_id: "test",
        next_cursor: start + 50 < 205 ? String(start + 50) : null,
      },
    });
  };
  const projects = [];
  let cursor = null;
  do {
    const response = await apiPage(
      `/projects?limit=50${cursor ? `&cursor=${cursor}` : ""}`,
    );
    projects.push(...response.data);
    cursor = response.meta.next_cursor;
  } while (cursor);
  assert.equal(projects.length, 205);
  assert.equal(new Set(projects.map((p) => p.id)).size, 205);
  assert.equal(projects[204].id, 204);
});

test("aborted requests reject instead of delivering a late response", async () => {
  globalThis.fetch = async (_url, options) =>
    new Promise((_resolve, reject) => {
      options.signal.addEventListener(
        "abort",
        () => reject(new DOMException("Aborted", "AbortError")),
        { once: true },
      );
    });
  const controller = new AbortController();
  const pending = api("/configs/translation/history", {
    signal: controller.signal,
  });
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
});

test("writes carry CSRF, revision and idempotency while 204 returns no data", async () => {
  setIdentity({ id: "admin", login: "admin", csrf_token: "csrf-proof" });
  globalThis.fetch = async (_url, options) => {
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.headers["X-CSRF-Token"], "csrf-proof");
    assert.equal(options.headers["If-Match"], '"3"');
    assert.equal(options.headers["Idempotency-Key"], "request-key");
    return new Response(null, { status: 204 });
  };
  assert.equal(
    await api("/session", {
      method: "DELETE",
      revision: 3,
      idempotencyKey: "request-key",
    }),
    undefined,
  );
});
