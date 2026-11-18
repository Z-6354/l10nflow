import { test } from "node:test";
import assert from "node:assert/strict";
import {
  formatBytes,
  formatDate,
  kindLabels,
  shortSha,
} from "../src/format.ts";
import { publicApi } from "../src/api/client.ts";

test("formats byte sizes for release files", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(1023), "1023 B");
  assert.equal(formatBytes(1024), "1.0 KB");
  assert.equal(formatBytes(1024 * 1024 * 3.5), "3.5 MB");
  assert.equal(formatBytes(1024 ** 3 * 12), "12 GB");
  assert.equal(formatBytes(-1), "未知");
});

test("shortens hashes and dates deterministically", () => {
  assert.equal(shortSha("a".repeat(64)), "aaaaaaaaaaaa");
  assert.equal(shortSha(null), "—");
  assert.equal(formatDate(0), "—");
  assert.match(formatDate(1794912000), /^\d{4}\/\d{2}\/\d{2}$/);
  assert.equal(kindLabels.web_bundle, "Web 前端包");
});

test("public API unwraps envelopes and reports 404", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () =>
    Response.json({
      data: { name: "T3 Code" },
      meta: { request_id: "r" },
    });
  assert.deepEqual(await publicApi("/projects/t3code"), { name: "T3 Code" });
  globalThis.fetch = async () =>
    Response.json({ code: "NOT_FOUND", title: "项目不存在" }, { status: 404 });
  await assert.rejects(publicApi("/projects/private"), (error) => {
    assert.equal(error.status, 404);
    assert.equal(error.code, "NOT_FOUND");
    return true;
  });
  globalThis.fetch = original;
});
