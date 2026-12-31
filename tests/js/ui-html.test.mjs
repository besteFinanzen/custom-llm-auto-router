// Dependency-free checks for the browser escaping helpers. Run with:
//   node --test tests/js/ui-html.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const JS_DIR = path.join(HERE, "../../worktracker/ui/assets/js");
const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
const ui = await import(pathToFileURL(path.join(JS_DIR, "ui.js")).href);
const projectView = await import(pathToFileURL(
  path.join(JS_DIR, "views/project.js")).href);

const IMG_PAYLOAD = '<img src=x onerror="alert(1)">';
const PROJECT_PAYLOAD = '<img src=x onerror="alert(1)">';
const BRANCH_PAYLOAD = 'feat/<b>"quoted"&more</b>';
const MODEL_PAYLOAD = 'openai/<script>alert(2)</script>';
const CATALOG_PAYLOAD = '<svg onload=alert(3)>provider&catalog</svg>';

function fakeDom() {
  class FakeNode {}
  class FakeElement extends FakeNode {
    constructor(tag = "") {
      super();
      this.tagName = tag;
      this.children = [];
      this.attributes = {};
      this.dataset = {};
      this.className = "";
      this.textContent = "";
      this.innerHTML = "";
      this.hidden = false;
      this.style = {};
      this.listeners = {};
    }

    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    contains(node) {
      return node === this || this.children.some((child) => child === node
        || (child instanceof FakeElement && child.contains(node)));
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    addEventListener(type, listener) {
      (this.listeners[type] ||= []).push(listener);
    }
    removeEventListener(type, listener) {
      this.listeners[type] = (this.listeners[type] || []).filter((item) => item !== listener);
    }
    querySelector() { return new FakeElement(); }
    querySelectorAll() { return []; }
    focus() {}
  }
  const roots = new Map([
    ["modals", new FakeElement("div")],
    ["inspector", new FakeElement("aside")],
    ["scrim", new FakeElement("div")],
  ]);
  const listeners = {};
  const document = {
    body: new FakeElement("body"),
    activeElement: null,
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (text) => {
      const node = new FakeElement("#text");
      node.textContent = String(text);
      return node;
    },
    getElementById: (id) => roots.get(id) || null,
    addEventListener(type, listener) {
      (listeners[type] ||= []).push(listener);
    },
    removeEventListener(type, listener) {
      listeners[type] = (listeners[type] || []).filter((item) => item !== listener);
    },
  };
  return { FakeNode, document, roots, listeners };
}

function findAll(root, predicate) {
  const found = [];
  const walk = (node) => {
    if (predicate(node)) found.push(node);
    for (const child of node.children || []) walk(child);
  };
  walk(root);
  return found;
}

test("syncNavCount replaces the Live badge instead of stacking", () => {
  let badges = [];
  const item = {
    querySelectorAll: () => badges.slice(),
    insertAdjacentHTML: (_position, html) => {
      const badge = {
        html,
        remove() { badges = badges.filter((candidate) => candidate !== badge); },
      };
      badges.push(badge);
    },
  };
  const root = {
    querySelector: (selector) => (selector === '.nav-item[href="/live"]' ? item : null),
  };

  lib.syncNavCount(root, 1);
  lib.syncNavCount(root, 1);
  lib.syncNavCount(root, 2);
  assert.equal(badges.length, 1);
  assert.match(badges[0].html, />2<\/span>/);

  lib.syncNavCount(root, 0);
  assert.equal(badges.length, 0);
});

test("esc escapes every HTML-significant character", () => {
  assert.equal(lib.esc(IMG_PAYLOAD),
    "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;");
  assert.equal(lib.esc(`'"&<>`), "&#39;&quot;&amp;&lt;&gt;");
  assert.equal(lib.esc("plain text"), "plain text");
  assert.equal(lib.esc(42), "42");
  assert.equal(lib.esc(null), "");
  assert.equal(lib.attr(IMG_PAYLOAD), lib.esc(IMG_PAYLOAD));
});

test("html escapes interpolated values but keeps template markup", () => {
  const markup = lib.html`<p class="note">${IMG_PAYLOAD}</p>`;
  assert.equal(String(markup), '<p class="note">&lt;img src=x onerror=&quot;alert(1)&quot;&gt;</p>');
  assert.equal(lib.isSafeHtml(markup), true);
  assert.equal(String(lib.html`<b>${'"&'}</b>`), "<b>&quot;&amp;</b>");
});

test("html escapes arrays and ignores empty template values", () => {
  const markup = lib.html`<ul>${["<one>", "<two>"]}</ul>${null}${undefined}${false}`;
  assert.equal(String(markup), "<ul>&lt;one&gt;&lt;two&gt;</ul>");
});

test("raw and nested html fragments are trusted explicitly", () => {
  const icon = lib.html`<span title="${"a\"b"}">ok</span>`;
  const page = lib.html`<div>${icon}${lib.raw("<hr>")}</div>`;
  assert.equal(String(icon), '<span title="a&quot;b">ok</span>');
  assert.equal(String(page), '<div><span title="a&quot;b">ok</span><hr></div>');
  assert.equal(String(lib.raw(`${IMG_PAYLOAD}`)), IMG_PAYLOAD);
});

test("kv escapes keys and values by default", () => {
  const markup = ui.kv([
    ["<key>", "<img src=x onerror=alert(2)>"],
    ["Branch", `feat/"quoted"`],
    ["Missing", null],
  ]);
  assert.equal(markup,
    '<dl class="kv"><dt>&lt;key&gt;</dt><dd>&lt;img src=x onerror=alert(2)&gt;</dd>' +
    "<dt>Branch</dt><dd>feat/&quot;quoted&quot;</dd><dt>Missing</dt><dd>—</dd></dl>");
});

test("kv only allows markup through raw() or the trusted option", () => {
  assert.equal(ui.kv([["k", lib.raw("<b>trusted</b>")]]),
    '<dl class="kv"><dt>k</dt><dd><b>trusted</b></dd></dl>');
  assert.equal(ui.kv([["k", "<b>not trusted</b>"]], { trusted: true }),
    '<dl class="kv"><dt>k</dt><dd><b>not trusted</b></dd></dl>');
});

test("kv escapes project, branch and model values with quotes and ampersands", () => {
  const markup = ui.kv([
    ["Project", PROJECT_PAYLOAD],
    ["Branch", BRANCH_PAYLOAD],
    ["Model", MODEL_PAYLOAD],
  ]);
  assert.match(markup, /<dd>&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/dd>/);
  assert.match(markup, /<dd>feat\/&lt;b&gt;&quot;quoted&quot;&amp;more&lt;\/b&gt;<\/dd>/);
  assert.match(markup, /<dd>openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/dd>/);
  assert.doesNotMatch(markup, /<img src=x|<script>alert\(2\)<\/script>/);
});

test("pageHead escapes text fields and trusts only caller-escaped subtitles", () => {
  const markup = ui.pageHead({
    eyebrow: PROJECT_PAYLOAD,
    title: MODEL_PAYLOAD,
    subtitle: lib.esc(BRANCH_PAYLOAD),
    actions: lib.html`<button class="btn">${CATALOG_PAYLOAD}</button>`,
  });
  assert.match(markup, /<span class="eyebrow">&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/span>/);
  assert.match(markup, /<h1>openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/h1>/);
  assert.match(markup, /<div class="sub">feat\/&lt;b&gt;&quot;quoted&quot;&amp;more&lt;\/b&gt;<\/div>/);
  assert.match(markup, /<button class="btn">&lt;svg onload=alert\(3\)&gt;provider&amp;catalog&lt;\/svg&gt;<\/button>/);
  assert.doesNotMatch(markup, /<img src=x|<script>alert\(2\)<\/script>|<svg onload/);
});

test("card escapes title and meta and trusts only escaped body and note markup", () => {
  const markup = ui.card({
    title: PROJECT_PAYLOAD,
    meta: BRANCH_PAYLOAD,
    href: `/p?key=${encodeURIComponent(PROJECT_PAYLOAD)}`,
    body: lib.esc(MODEL_PAYLOAD),
    note: lib.esc(CATALOG_PAYLOAD),
    actions: lib.html`<span class="pill">${BRANCH_PAYLOAD}</span>`,
  });
  assert.match(markup, /<h2>&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/h2>/);
  assert.match(markup, /<span class="meta">feat\/&lt;b&gt;&quot;quoted&quot;&amp;more&lt;\/b&gt;<\/span>/);
  assert.match(markup, /<div class="card-body">openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/div>/);
  assert.match(markup, /<div class="card-note">&lt;svg onload=alert\(3\)&gt;provider&amp;catalog&lt;\/svg&gt;<\/div>/);
  assert.match(markup, /href="\/p\?key=%3Cimg%20src%3Dx%20onerror%3D%22alert\(1\)%22%3E"/);
  assert.doesNotMatch(markup, /<img src=x|<script>alert\(2\)<\/script>|<svg onload/);
});

test("stat and table escape labels, tooltips and row metadata", () => {
  const stat = ui.stat({
    label: PROJECT_PAYLOAD,
    value: lib.esc(MODEL_PAYLOAD),
    sub: lib.esc(BRANCH_PAYLOAD),
    title: CATALOG_PAYLOAD,
    href: `/p?key=${encodeURIComponent(PROJECT_PAYLOAD)}`,
  });
  assert.match(stat, /<div class="label">&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/div>/);
  assert.match(stat, /<div class="value">openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/div>/);
  assert.match(stat, /title="&lt;svg onload=alert\(3\)&gt;provider&amp;catalog&lt;\/svg&gt;"/);
  assert.doesNotMatch(stat, /<img src=x|<script>alert\(2\)<\/script>|<svg onload/);

  const built = ui.table({
    columns: [{ label: PROJECT_PAYLOAD, num: true }],
    rows: [{ href: `/p?key=${encodeURIComponent(PROJECT_PAYLOAD)}`,
      cells: [lib.esc(BRANCH_PAYLOAD)] }],
    rowKey: () => MODEL_PAYLOAD,
  });
  assert.match(built.html, /<th class="num ">&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/th>/);
  assert.match(built.html, /<td class="num "\s+data-label="&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;">feat\/&lt;b&gt;/);
  assert.match(built.html, /class="click"\s+data-href="\/p\?key=/);
  assert.match(built.html, /data-key="openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;"/);
  assert.doesNotMatch(built.html, /<img src=x|<script>alert\(2\)<\/script>/);
});

test("reviewPrUrl links each stored repo_remote format to its GitHub PR", () => {
  assert.equal(projectView.reviewPrUrl("github.com/acme/widgets", 12),
    "https://github.com/acme/widgets/pull/12");
  assert.equal(projectView.reviewPrUrl("git@github.com:acme/widgets.git", 7),
    "https://github.com/acme/widgets/pull/7");
  assert.equal(projectView.reviewPrUrl("https://github.com/acme/widgets", 3),
    "https://github.com/acme/widgets/pull/3");
  assert.equal(projectView.reviewPrUrl("", 1), "");
  assert.equal(projectView.reviewPrUrl("github.com/acme/widgets", null), "");
  assert.equal(projectView.reviewPrUrl("github.com/acme/widgets", ""), "");
  assert.equal(projectView.reviewPrUrl("gitlab.example.com/acme/widgets", 4), "");
});

test("renderReviewJobCells renders the PR cell as an external link with escaped text", () => {
  const anchor = projectView.renderReviewJobCells({
    repo_remote: "github.com/acme/widgets", pr_number: 42,
  })[0];
  assert.match(anchor, /<a class="link mono" href="https:\/\/github\.com\/acme\/widgets\/pull\/42"/);
  assert.match(anchor, /target="_blank"\s+rel="noopener noreferrer">#42<\/a>/);

  const missing = projectView.renderReviewJobCells({
    repo_remote: "", pr_number: 1,
  })[0];
  assert.equal(missing, '<span class="mono">#1</span>');

  const hostile = projectView.renderReviewJobCells({
    repo_remote: "github.com/acme/widgets",
    pr_number: '<img src=x onerror="alert(1)">',
  })[0];
  assert.doesNotMatch(hostile, /<img/);
  assert.match(hostile, /href="https:\/\/github\.com\/acme\/widgets\/pull\/%3Cimg/);
  assert.match(hostile, />#&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/a>/);
});

test("select escapes catalog values and provider labels", () => {
  const markup = ui.select("provider", [
    { value: PROJECT_PAYLOAD, label: MODEL_PAYLOAD },
  ], PROJECT_PAYLOAD);
  assert.match(markup, /<option value="&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;" selected>openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/option>/);
  assert.doesNotMatch(markup, /<img src=x|<script>alert\(2\)<\/script>/);
});

test("modal renders untrusted strings as text and SafeHtml as escaped markup", () => {
  const { FakeNode, document, roots } = fakeDom();
  const previous = { Node: globalThis.Node, document: globalThis.document };
  globalThis.Node = FakeNode;
  globalThis.document = document;
  try {
    ui.modal({
      title: PROJECT_PAYLOAD,
      subtitle: BRANCH_PAYLOAD,
      body: MODEL_PAYLOAD,
      actions: [{ label: CATALOG_PAYLOAD }],
    });
    const dialog = roots.get("modals").children[0].children[0];
    const body = findAll(dialog, (node) => node.className === "modal-body")[0];
    assert.equal(body.textContent, MODEL_PAYLOAD);
    assert.equal(body.innerHTML, "");
    assert.equal(findAll(dialog, (node) => node.tagName === "h2")[0].textContent, PROJECT_PAYLOAD);
    assert.equal(findAll(dialog, (node) => node.className === "sub")[0].textContent, BRANCH_PAYLOAD);
    const action = findAll(dialog, (node) => node.tagName === "button" && node.className === "btn")[0];
    assert.equal(action.children[0].textContent, CATALOG_PAYLOAD);

    ui.modal({
      title: "Safe body",
      body: lib.html`<p class="note">${PROJECT_PAYLOAD}</p>`,
    });
    const safeDialog = roots.get("modals").children[0].children[0];
    const safeBody = findAll(safeDialog, (node) => node.className === "modal-body")[0];
    assert.equal(safeBody.innerHTML,
      '<p class="note">&lt;img src=x onerror=&quot;alert(1)&quot;&gt;</p>');
    assert.equal(safeBody.textContent, "");
  } finally {
    if (previous.Node === undefined) delete globalThis.Node;
    else globalThis.Node = previous.Node;
    if (previous.document === undefined) delete globalThis.document;
    else globalThis.document = previous.document;
  }
});

test("an action that opens a replacement modal keeps it mounted until it closes", async () => {
  const { FakeNode, document, roots, listeners } = fakeDom();
  const previous = { Node: globalThis.Node, document: globalThis.document };
  globalThis.Node = FakeNode;
  globalThis.document = document;
  try {
    let reloads = 0;
    ui.modal({
      title: "Create API key",
      actions: [{
        label: "Create",
        class: "primary",
        onClick: async () => {
          ui.modal({
            title: "Copy your key now",
            body: lib.html`<input readonly value="wt_secret">`,
            actions: [{ label: "Done" }],
            onClose: () => { reloads += 1; },
          });
        },
      }],
    });
    const outer = roots.get("modals").children[0].children[0];
    const create = findAll(outer, (node) =>
      node.tagName === "button" && node.className === "btn primary")[0];
    await create.listeners.click[0]();

    const current = roots.get("modals").children[0].children[0];
    assert.notEqual(current, outer);
    assert.equal(findAll(current, (node) => node.tagName === "h2")[0].textContent,
      "Copy your key now");
    const body = findAll(current, (node) => node.className === "modal-body")[0];
    assert.match(body.innerHTML, /wt_secret/);
    assert.equal((listeners.keydown || []).length, 1);

    const done = findAll(current, (node) =>
      node.tagName === "button" && node.className === "btn")[0];
    await done.listeners.click[0]();
    assert.equal(roots.get("modals").children.length, 0);
    assert.equal(reloads, 1);
    assert.equal((listeners.keydown || []).length, 0);
  } finally {
    if (previous.Node === undefined) delete globalThis.Node;
    else globalThis.Node = previous.Node;
    if (previous.document === undefined) delete globalThis.document;
    else globalThis.document = previous.document;
  }
});

test("openInspector escapes its title and trusts escaped subtitle, body and actions", () => {
  const { FakeNode, document, roots } = fakeDom();
  const previous = { Node: globalThis.Node, document: globalThis.document };
  globalThis.Node = FakeNode;
  globalThis.document = document;
  try {
    ui.openInspector({
      title: PROJECT_PAYLOAD,
      subtitle: lib.esc(BRANCH_PAYLOAD),
      body: lib.esc(MODEL_PAYLOAD),
      actions: lib.html`<button class="btn">${CATALOG_PAYLOAD}</button>`,
    });
    const markup = roots.get("inspector").innerHTML;
    assert.match(markup, /<h2>&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;<\/h2>/);
    assert.match(markup, /<div class="sub">feat\/&lt;b&gt;&quot;quoted&quot;&amp;more&lt;\/b&gt;<\/div>/);
    assert.match(markup, /<div class="inspector-body">openai\/&lt;script&gt;alert\(2\)&lt;\/script&gt;<\/div>/);
    assert.match(markup, /<div class="inspector-foot"><button class="btn">&lt;svg onload=alert\(3\)&gt;provider&amp;catalog&lt;\/svg&gt;<\/button><\/div>/);
    assert.doesNotMatch(markup, /<img src=x|<script>alert\(2\)<\/script>|<svg onload/);
  } finally {
    if (previous.Node === undefined) delete globalThis.Node;
    else globalThis.Node = previous.Node;
    if (previous.document === undefined) delete globalThis.document;
    else globalThis.document = previous.document;
  }
});
