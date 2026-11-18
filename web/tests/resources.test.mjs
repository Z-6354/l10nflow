import { test } from "node:test";
import assert from "node:assert/strict";
import { collectPages } from "../src/pagination.ts";
import {
  accountLabel,
  modelLabel,
  providerLabel,
} from "../src/resourceLabels.ts";

test("collects every project page beyond the first 200", async () => {
  const all = Array.from({ length: 205 }, (_, index) => ({ id: `p${index}` }));
  const calls = [];
  const items = await collectPages(async (cursor) => {
    calls.push(cursor);
    const start = cursor ? Number(cursor) : 0;
    const data = all.slice(start, start + 200);
    return {
      data,
      meta: {
        next_cursor: start + 200 < all.length ? String(start + 200) : null,
      },
    };
  });
  assert.equal(items.length, 205);
  assert.equal(items[204].id, "p204");
  assert.deepEqual(calls, [null, "200"]);
});

test("labels keep same-named accounts and models distinguishable", () => {
  const providers = [
    { id: "prov-a", name: "Provider A" },
    { id: "prov-b", name: "Provider B" },
  ];
  const accountA = {
    id: "a",
    provider_id: "prov-a",
    label: "primary",
    quota_group: "g1",
  };
  const accountB = {
    id: "b",
    provider_id: "prov-b",
    label: "primary",
    quota_group: "g1",
  };
  assert.notEqual(
    accountLabel(providers, accountA),
    accountLabel(providers, accountB),
  );
  assert.match(accountLabel(providers, accountA), /Provider A/);
  const modelA = { id: "m1", provider_id: "prov-a", label: "luna" };
  const modelB = { id: "m2", provider_id: "prov-b", label: "luna" };
  assert.notEqual(modelLabel(providers, modelA), modelLabel(providers, modelB));
  assert.equal(providerLabel(providers, "prov-b"), "Provider B");
});

test("reports an explicit page limit instead of silently truncating", async () => {
  const { PageLimitError } = await import("../src/pagination.ts");
  const all = Array.from({ length: 12 }, (_, index) => ({ id: `p${index}` }));
  const fetchPage = async (cursor) => {
    const start = cursor ? Number(cursor) : 0;
    const data = all.slice(start, start + 5);
    return {
      data,
      meta: { next_cursor: start + 5 < all.length ? String(start + 5) : null },
    };
  };
  await assert.rejects(collectPages(fetchPage, 5), (error) => {
    assert.ok(error instanceof PageLimitError);
    assert.equal(error.items.length, 5);
    assert.equal(error.nextCursor, "5");
    return true;
  });
  assert.equal((await collectPages(fetchPage, 100)).length, 12);
});
