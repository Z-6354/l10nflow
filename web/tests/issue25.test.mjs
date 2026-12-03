import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { compileFunction } from "node:vm";

const require = createRequire(import.meta.url);
const { build } = createRequire(require.resolve("vite/package.json"))(
  "esbuild",
);

// Exercise page handlers with the existing Node test runner and JSX renderer.
async function mount(path, component, props) {
  const { outputFiles } = await build({
    entryPoints: [
      fileURLToPath(new URL(`../src/pages/${path}.tsx`, import.meta.url)),
    ],
    bundle: true,
    write: false,
    packages: "external",
    platform: "node",
    format: "cjs",
    jsx: "automatic",
  });
  const slots = [];
  let cursor = 0;
  let effects = [];
  function memo(factory, deps) {
    const index = cursor++;
    const previous = slots[index];
    if (!previous || deps.some((dep, i) => !Object.is(dep, previous.deps[i]))) {
      slots[index] = { value: factory(), deps };
    }
    return slots[index].value;
  }
  const hooks = {
    useState(initial) {
      const index = cursor++;
      if (!(index in slots))
        slots[index] = typeof initial === "function" ? initial() : initial;
      return [
        slots[index],
        (next) => {
          slots[index] = typeof next === "function" ? next(slots[index]) : next;
        },
      ];
    },
    useCallback: (callback, deps) => memo(() => callback, deps),
    useRef: (current) => memo(() => ({ current }), []),
    useEffect(effect, deps) {
      memo(() => effects.push(effect), deps);
    },
  };
  const module = { exports: {} };
  compileFunction(outputFiles[0].text, ["require", "module", "exports"])(
    (id) => (id === "react" ? hooks : require(id)),
    module,
    module.exports,
  );
  const render = () => {
    cursor = 0;
    effects = [];
    const tree = module.exports[component](props);
    effects.forEach((effect) => effect());
    return tree;
  };
  render();
  await setImmediate();
  return render;
}

function elements(node, match) {
  if (Array.isArray(node))
    return node.flatMap((child) => elements(child, match));
  if (!node?.props) return [];
  return [
    ...(match(node) ? [node] : []),
    ...elements(node.props.children, match),
  ];
}

function text(node) {
  if (Array.isArray(node)) return node.map(text).join("");
  return node?.props
    ? text(node.props.children)
    : typeof node === "string"
      ? node
      : "";
}

function button(tree, label) {
  const [match] = elements(
    tree,
    (node) => node.type === "button" && text(node) === label,
  );
  assert.ok(match, `Missing button ${label}`);
  return match.props;
}

const response = (data, next_cursor) =>
  Response.json({ data, meta: { next_cursor } });

const globalTranslation = {
  locale: "zh-CN",
  max_items: 58,
  max_input_tokens: 16384,
  max_output_tokens: 4096,
  concurrency: 6,
  quality_attempts: 2,
};

for (const locale of ["fr-CA", "ja-JP"]) {
  test(`first project config save keeps ${locale} and inherits global numeric parameters`, async (t) => {
    const head = { revision: 0, content: null };
    let saved;
    t.mock.method(globalThis, "fetch", async (url, options) => {
      if (url.includes("/configs/export?")) return response(head);
      if (url.endsWith("/configs/effective")) {
        return response({
          translation: { source: "global", content: globalTranslation },
        });
      }
      if (url.endsWith("/configs/defaults?project_id=p1")) {
        return response({ translation: { locale, max_items: 40 } });
      }
      assert.equal(
        url,
        "/api/admin/v1/projects/p1/configs/translation/revisions",
      );
      assert.equal(options.method, "POST");
      saved = JSON.parse(options.body).content;
      return response({ revision: 1, content: saved });
    });
    const render = await mount("admin/Configs", "ConfigEditor", {
      project: { id: "p1" },
    });
    const tree = render();
    const [input] = elements(
      tree,
      (node) => node.type === "input" && node.props.readOnly,
    );
    assert.equal(input.props.value, locale);
    const [form] = elements(tree, (node) => node.type === "form");
    await form.props.onSubmit({ preventDefault() {} });
    assert.deepEqual(saved, { ...globalTranslation, locale });
  });
}

test("build uses the selected release's version and runs the created build", async (t) => {
  const releases = [
    {
      id: "c5a419ef-f158-4c68-aa75-84350c766e44",
      version: "1.0.2",
      platform: "web",
    },
    {
      id: "414ed099-83a1-4062-a5d4-d770db07a8b9",
      version: "1.0.1",
      platform: "linux",
    },
  ];
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "POST") {
      requests.push([url, options.body && JSON.parse(options.body)]);
      return response({ id: "build-1" });
    }
    return response(url.endsWith("/releases") ? releases : []);
  });
  const render = await mount("admin/ReleaseOps", "ReleaseOps", {
    project: {
      id: "p1",
      platforms: ["web"],
      operation: {
        repository: { verified_refs: { "refs/heads/main": "a".repeat(40) } },
      },
    },
  });
  const [select] = elements(
    render(),
    (node) => node.type === "select" && node.props.value === releases[0].id,
  );
  select.props.onChange({ target: { value: releases[1].id } });
  const create = button(render(), "构建并验收");
  assert.equal(create.disabled, false);
  create.onClick();
  await setImmediate();
  assert.deepEqual(requests, [
    [
      "/api/admin/v1/projects/p1/builds",
      {
        release_id: releases[1].id,
        release_version: "1.0.1",
        platform: "linux",
        arch: "x64",
        candidate_sha: "a".repeat(40),
        toolchain_digest: "sha256:" + "0".repeat(64),
        kind: "web_bundle",
      },
    ],
    ["/api/admin/v1/builds/build-1/run", undefined],
  ]);
});

test("legacy release uses selected valid platform and channel publish uses release platform sequence", async (t) => {
  const releases = [
    {
      id: "r-linux",
      version: "1.0.22",
      state: "RESERVED",
      platform: "linux",
    },
    {
      id: "r-legacy",
      version: "1.0.23",
      state: "RESERVED",
      platform: "legacy",
    },
  ];
  const channels = [
    { platform: "web", arch: "x64", channel: "stable", sequence: 2 },
    { platform: "linux", arch: "x64", channel: "stable", sequence: 7 },
  ];
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "POST") {
      requests.push([url, options.body && JSON.parse(options.body)]);
      return response({ id: "build-2" });
    }
    if (url.endsWith("/releases")) return response(releases);
    if (url.endsWith("/channels")) return response(channels);
    return response([]);
  });
  const render = await mount("admin/ReleaseOps", "ReleaseOps", {
    project: {
      id: "p1",
      platforms: ["web", "linux"],
      operation: {
        repository: { verified_refs: { "refs/heads/main": "a".repeat(40) } },
      },
    },
  });
  await setImmediate();
  render();
  await setImmediate();
  const publishChannelBtn = button(render(), "发布渠道");
  publishChannelBtn.onClick();
  await setImmediate();
  const [select] = elements(
    render(),
    (node) => node.type === "select" && node.props.value === releases[0].id,
  );
  select.props.onChange({ target: { value: releases[1].id } });
  await setImmediate();
  const create = button(render(), "构建并验收");
  create.onClick();
  await setImmediate();
  assert.deepEqual(requests[0], [
    "/api/admin/v1/projects/p1/channels/linux/x64/stable",
    {
      release_id: "r-linux",
      release_version: "1.0.22",
      artifact_ids: [],
      compatibility: {},
      expected_sequence: 7,
    },
  ]);
  assert.equal(requests[1][0], "/api/admin/v1/projects/p1/builds");
  assert.equal(requests[1][1].release_id, "r-legacy");
  assert.equal(requests[1][1].platform, "linux");
  const selects = elements(render(), (node) => node.type === "select");
  assert.equal(
    selects.filter((node) => node.props.value === "linux").length,
    2,
  );
  assert.equal(selects.filter((node) => node.props.disabled).length, 0);
  select.props.onChange({ target: { value: releases[0].id } });
  await setImmediate();
  const lockedSelects = elements(render(), (node) => node.type === "select");
  assert.equal(
    lockedSelects.filter(
      (node) => node.props.value === "linux" && node.props.disabled,
    ).length,
    2,
  );
});

test("out-of-list release displays its real platform and switching to legacy publishes to project platform", async (t) => {
  const releases = [
    { id: "r-linux", version: "1.0.22", state: "PUBLISHED", platform: "linux" },
    {
      id: "r-legacy",
      version: "1.0.23",
      state: "PUBLISHED",
      platform: "legacy",
    },
  ];
  const channels = [
    { platform: "web", arch: "x64", channel: "stable", sequence: 2 },
    { platform: "android", arch: "x64", channel: "stable", sequence: 9 },
    { platform: "linux", arch: "x64", channel: "stable", sequence: 7 },
  ];
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "POST") {
      requests.push([url, options.body && JSON.parse(options.body)]);
      return response({});
    }
    if (url.endsWith("/releases")) return response(releases);
    if (url.endsWith("/channels")) return response(channels);
    return response([]);
  });
  const render = await mount("admin/ReleaseOps", "ReleaseOps", {
    project: {
      id: "p1",
      platforms: ["web", "android"],
      operation: {
        repository: { verified_refs: { "refs/heads/main": "a".repeat(40) } },
      },
    },
  });
  await setImmediate();
  render();
  await setImmediate();
  const allSelects = elements(render(), (node) => node.type === "select");
  const lockedSelects = allSelects.filter(
    (node) => node.props.value === "linux" && node.props.disabled,
  );
  assert.equal(lockedSelects.length, 2);
  assert.ok(
    lockedSelects.every((selectNode) =>
      selectNode.props.children.some((opt) => opt.props.value === "linux"),
    ),
  );
  const [releaseSelect] = allSelects;
  releaseSelect.props.onChange({ target: { value: "r-legacy" } });
  await setImmediate();
  render();
  await setImmediate();
  const legacySelects = elements(render(), (node) => node.type === "select");
  assert.equal(
    legacySelects.filter(
      (node) => node.props.value === "web" && !node.props.disabled,
    ).length,
    2,
  );
  button(render(), "发布渠道").onClick();
  await setImmediate();
  assert.deepEqual(requests[0], [
    "/api/admin/v1/projects/p1/channels/web/x64/stable",
    {
      release_id: "r-legacy",
      release_version: "1.0.23",
      artifact_ids: [],
      compatibility: {},
      expected_sequence: 2,
    },
  ]);
});

test("shows current releases across platforms and keeps distinct historical releases", async (t) => {
  function release(platform, version) {
    const id = `${platform}-${version}`;
    return {
      platform,
      version,
      source_sha: "b".repeat(40),
      published_at: 1730000000,
      files: [
        {
          id,
          kind: "installer",
          size: 1,
          sha256: "0".repeat(64),
          url: `/downloads/${id}`,
        },
      ],
    };
  }
  const currentWeb = release("web", "1.0.1");
  const currentLinux = release("linux", "1.0.1");
  const oldWeb = release("web", "1.0.0");
  const oldLinux = release("linux", "1.0.0");
  const currentWindows = release("windows", "1.0.0");
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url.endsWith("/projects/demo")) {
      return response(
        {
          name: "Demo",
          upstream_url: "https://example.com",
          current_releases: [currentWeb, currentLinux, oldWeb],
        },
        "next",
      );
    }
    assert.equal(url, "/api/public/v1/projects/demo/releases?cursor=next");
    return response([currentWindows, oldLinux]);
  });
  const render = await mount("public/Project", "PublicProject", {
    slug: "demo",
  });
  button(render(), "加载更多历史版本").onClick();
  await setImmediate();
  const [current, history] = ["public-release", "public-history"].map(
    (className) =>
      elements(
        render(),
        (node) => node.type === "section" && node.props.className === className,
      ),
  );
  const downloads = (tree) =>
    elements(
      tree,
      (node) => node.type === "a" && node.props.href.startsWith("/downloads/"),
    ).map((node) => node.props.href);
  assert.deepEqual(
    downloads(current),
    [currentWeb, currentLinux, currentWindows].map((row) => row.files[0].url),
  );
  assert.deepEqual(
    downloads(history),
    [oldWeb, oldLinux].map((row) => row.files[0].url),
  );
  const details = elements(history, (node) => node.type === "details");
  assert.equal(new Set(details.map((node) => node.key)).size, 2);
});
