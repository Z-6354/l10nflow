import { test } from "node:test";
import assert from "node:assert/strict";
import { buildPoolRoutes } from "../src/resourceRoutes.ts";

test("builds ordered pool routes with single account refs", () => {
  const routes = buildPoolRoutes([
    { priority: "2", model: "m2", account: "a2" },
    { priority: "1", model: "m1", account: "a1" },
  ]);
  assert.deepEqual(routes, [
    { priority: 1, model_ref: "m1", account_refs: ["a1"] },
    { priority: 2, model_ref: "m2", account_refs: ["a2"] },
  ]);
});

test("rejects empty, duplicate or incomplete routes", () => {
  assert.throws(() => buildPoolRoutes([]), /至少需要一个资源路由/);
  assert.throws(
    () =>
      buildPoolRoutes([
        { priority: "1", model: "m", account: "a" },
        { priority: "1", model: "m", account: "a" },
      ]),
    /优先级不能重复/,
  );
  assert.throws(
    () => buildPoolRoutes([{ priority: "1", model: "", account: "a" }]),
    /模型/,
  );
  assert.throws(
    () => buildPoolRoutes([{ priority: "1", model: "m", account: "" }]),
    /账号/,
  );
});
