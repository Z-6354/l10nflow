import type { UsageStat } from "./api/client";

export type UsageSummary = {
  calls: number;
  unknownCalls: number;
  knownInput: number;
  knownOutput: number;
  knownCached: number;
  maxTokens: number;
  hasUnknown: boolean;
};

export function summarizeUsage(rows: UsageStat[]): UsageSummary {
  let calls = 0;
  let unknownCalls = 0;
  let knownInput = 0;
  let knownOutput = 0;
  let knownCached = 0;
  let maxTokens = 1;
  for (const row of rows) {
    calls += row.calls;
    if (row.usage_status === "UNKNOWN") {
      unknownCalls += row.calls;
      continue;
    }
    knownInput += row.input_tokens;
    knownOutput += row.output_tokens;
    knownCached += row.cached_tokens;
    maxTokens = Math.max(maxTokens, row.input_tokens + row.output_tokens);
  }
  return {
    calls,
    unknownCalls,
    knownInput,
    knownOutput,
    knownCached,
    maxTokens,
    hasUnknown: unknownCalls > 0,
  };
}

export function statusLabel(status: string): string {
  if (status === "REAL") return "真实用量";
  if (status === "ESTIMATED") return "估算";
  return "未知用量";
}
