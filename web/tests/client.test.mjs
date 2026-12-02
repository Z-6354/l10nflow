import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { api, apiCursorPage, apiList, setIdentity } from "../src/api/client.ts";

const originalFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = originalFetch;
  setIdentity(null);
});

for (const path of ["/projects", "/projects/test/releases", "/accounts"]) {
  test(`${path} collects all rows with a server page limit of 25`, async () => {
    const rows = Array.from({ length: 205 }, (_, id) => ({ id }));
    const cursorFor = (index) => `游标:${index}&next`;
    let start = 0;
    globalThis.fetch = async (url) => {
      const parsed = new URL(String(url), "https://example.invalid");
      assert.equal(parsed.pathname, `/api/admin/v1${path}`);
      assert.equal(
        parsed.searchParams.get("cursor"),
        start ? cursorFor(start) : null,
      );
      if (parsed.searchParams.has("limit")) {
        return Response.json({ code: "CONFIG_INVALID" }, { status: 422 });
      }
      const data = rows.slice(start, start + 25);
      start += 25;
      return Response.json({
        data,
        meta: {
          request_id: "test",
          next_cursor: start < rows.length ? cursorFor(start) : null,
        },
      });
    };
    assert.deepEqual(await apiList(path), rows);
  });
}

test("a resumed project list sends only its encoded cursor", async () => {
  const cursor = '项目 & "游标"';
  globalThis.fetch = async (url) => {
    const parsed = new URL(String(url), "https://example.invalid");
    assert.equal(parsed.pathname, "/api/admin/v1/projects");
    assert.deepEqual([...parsed.searchParams], [["cursor", cursor]]);
    return Response.json({
      data: [{ id: "second" }],
      meta: { request_id: "test" },
    });
  };
  assert.deepEqual((await apiCursorPage("/projects", cursor)).data, [
    { id: "second" },
  ]);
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
