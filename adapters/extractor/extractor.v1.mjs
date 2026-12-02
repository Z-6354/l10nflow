#!/usr/bin/env node
// extractor.v1 bridge for T3 Code.
//
// T3 Code ships generated catalogs whose keys are hashes of the English source
// string (see apps/desktop/src/i18n/messages.ts and gt-i18n).  The English
// catalogs are therefore the authoritative extraction input: we emit one unit
// per catalog entry with the hash as runtime_key and the English text as source.
// We never guess English from the Chinese patch files.
import fs from "node:fs";
import path from "node:path";

const MAX_SOURCE = 20000;

function readRequest() {
  try {
    return JSON.parse(fs.readFileSync(0, "utf8"));
  } catch {
    process.stderr.write("extractor.v1: invalid request JSON\n");
    process.exit(2);
  }
}

const request = readRequest();
if (request.protocol !== "extractor.v1") {
  process.stderr.write("extractor.v1: unsupported protocol\n");
  process.exit(2);
}
const root = path.resolve(String(request.source_root || ""));
const platforms = new Set(Array.isArray(request.platforms) ? request.platforms : []);

// The service supplies its validated policy. Direct CLI calls use the bundled policy.
const policy = JSON.parse(
  process.env.L10NFLOW_EXTRACTOR_CATALOGS ??
  fs.readFileSync(new URL("../../config/t3code_catalogs.json", import.meta.url), "utf8"),
);
const CATALOGS = Object.entries(policy.contexts).map(([file, context]) => ({
  context,
  file,
  platforms: Object.entries(policy.platform_catalogs)
    .filter(([, catalogs]) => catalogs.includes(file))
    .map(([platform]) => platform),
}));

const HASHED_KEY = /^[0-9a-f]{8,64}$/;
const units = [];
const missingCatalogs = [];
const emptyCatalogs = [];
let skipped = 0;

for (const catalog of CATALOGS) {
  const selected = catalog.platforms.filter((platform) => platforms.has(platform));
  if (selected.length === 0) continue;
  const file = path.join(root, catalog.file);
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    if (error && error.code === "ENOENT") {
      missingCatalogs.push(`${catalog.file} (${selected.join(", ")})`);
      continue;
    }
    process.stderr.write(`extractor.v1: unreadable catalog ${catalog.file}\n`);
    process.exit(2);
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    process.stderr.write(`extractor.v1: catalog is not an object ${catalog.file}\n`);
    process.exit(2);
  }
  let entries = 0;
  for (const [key, value] of Object.entries(parsed)) {
    if (!HASHED_KEY.test(key) || typeof value !== "string" || value.trim() === "") {
      skipped += 1;
      continue;
    }
    if (value.length > MAX_SOURCE) {
      skipped += 1;
      continue;
    }
    entries += 1;
    units.push({
      source: value,
      context: catalog.context,
      format: "icu",
      occurrences: selected.map((platform) => ({
        platform,
        path: catalog.file,
        runtime_key: key,
      })),
    });
  }
  if (entries === 0) emptyCatalogs.push(catalog.file);
}

if (missingCatalogs.length > 0) {
  process.stderr.write(
    `extractor.v1: required catalog missing: ${missingCatalogs.join("; ")}\n`,
  );
  process.exit(4);
}
if (emptyCatalogs.length > 0) {
  process.stderr.write(
    `extractor.v1: required catalog has no usable entries: ${emptyCatalogs.join(", ")}\n`,
  );
  process.exit(4);
}
if (skipped > 0) {
  process.stderr.write(`extractor.v1: skipped ${skipped} non-catalog entries\n`);
}
if (units.length === 0) {
  process.stderr.write("extractor.v1: no T3 Code catalogs found for requested platforms\n");
  process.exit(3);
}
const covered = new Set(
  units.flatMap((unit) => unit.occurrences.map((occurrence) => occurrence.platform)),
);
const missing = [...platforms].filter((platform) => !covered.has(platform)).sort();
if (missing.length > 0) {
  process.stderr.write(`extractor.v1: no catalog covers platform(s): ${missing.join(", ")}\n`);
  process.exit(3);
}
process.stdout.write(JSON.stringify({ units }));
