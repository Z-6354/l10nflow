import { test } from "node:test";
import assert from "node:assert/strict";
import { statusLabel, summarizeUsage } from "../src/stats.ts";

test("unknown usage is excluded from token totals and bars", () => {
  const summary = summarizeUsage([
    {
      model_id: "m1",
      usage_status: "REAL",
      calls: 2,
      input_tokens: 10,
      output_tokens: 5,
      cached_tokens: 1,
    },
    {
      model_id: "m1",
      usage_status: "UNKNOWN",
      calls: 3,
      input_tokens: 0,
      output_tokens: 0,
      cached_tokens: 0,
    },
  ]);
  assert.equal(summary.calls, 5);
  assert.equal(summary.unknownCalls, 3);
  assert.equal(summary.knownInput, 10);
  assert.equal(summary.knownOutput, 5);
  assert.equal(summary.hasUnknown, true);
  assert.equal(summary.maxTokens, 15);
});

test("known-only usage has no unknown note", () => {
  const summary = summarizeUsage([
    {
      model_id: "m1",
      usage_status: "ESTIMATED",
      calls: 1,
      input_tokens: 4,
      output_tokens: 2,
      cached_tokens: 0,
    },
  ]);
  assert.equal(summary.hasUnknown, false);
  assert.equal(summary.knownInput, 4);
  assert.equal(statusLabel("UNKNOWN"), "未知用量");
  assert.equal(statusLabel("ESTIMATED"), "估算");
});
