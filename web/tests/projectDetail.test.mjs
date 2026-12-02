import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { compileFunction } from "node:vm";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const require = createRequire(import.meta.url);
const requireVite = createRequire(require.resolve("vite/package.json"));
const { build } = requireVite("esbuild");
const { outputFiles } = await build({
  entryPoints: [
    fileURLToPath(
      new URL("../src/pages/admin/ProjectDetail.tsx", import.meta.url),
    ),
  ],
  bundle: true,
  write: false,
  packages: "external",
  platform: "node",
  format: "cjs",
  jsx: "automatic",
});
const detailModule = { exports: {} };
compileFunction(outputFiles[0].text, ["require", "module", "exports"])(
  require,
  detailModule,
  detailModule.exports,
);
const { ProjectDetail } = detailModule.exports;

function render(pageVisibility, state, phase) {
  return renderToStaticMarkup(
    createElement(ProjectDetail, {
      project: {
        id: "existing-project",
        slug: "existing-project",
        name: "Existing project",
        owner: "example",
        repo_name: "mirror",
        upstream_url: "https://github.com/example/upstream",
        platforms: ["linux"],
        page_visibility: pageVisibility,
        operation: { state, phase, attempts: Number(state === "SUCCEEDED") },
      },
      back() {},
    }),
  );
}

const connectionSelector = /GitHub 连接<select/;
const bindButton = /<button[^>]*>绑定共享构建仓库<\/button>/;

test("a verified legacy public project can start shared repository binding", () => {
  const html = render("public", "SUCCEEDED", "HISTORY_VERIFIED");
  assert.match(html, /历史与引用已核验/);
  assert.match(html, connectionSelector);
  assert.match(html, bindButton);
});

test("completed shared bindings and verified private projects hide setup controls", () => {
  const bound = render("public", "SUCCEEDED", "BUILD_BRANCH_BOUND");
  const privateProject = render("private", "SUCCEEDED", "HISTORY_VERIFIED");
  assert.match(bound, /已登记共享构建分支/);
  assert.match(privateProject, /私有仓库、安装授权和远端 Git/);
  for (const html of [bound, privateProject]) {
    assert.doesNotMatch(html, connectionSelector);
    assert.doesNotMatch(html, bindButton);
  }
});

test("queued projects preserve the original repository setup controls", () => {
  const html = render("public", "PENDING", "QUEUED");
  assert.match(html, connectionSelector);
  assert.match(html, /<button[^>]*>创建并核验私有仓库<\/button>/);
});
