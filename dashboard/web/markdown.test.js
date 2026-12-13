"use strict";

/* Automated regression tests for dashboard/web/markdown.js.
   Run with: node --test dashboard/web/markdown.test.js */

const test = require("node:test");
const assert = require("node:assert/strict");

class StubNode {
  constructor(type) {
    this.type = type;
    this.children = [];
    this.parent = null;
    this.className = "";
    this._text = "";
  }

  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }

  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map((child) => child.textContent).join("");
  }

  set textContent(value) {
    this._text = String(value);
    this.children = [];
  }
}

global.window = {};
global.document = {
  createElement(tag) {
    return new StubNode(String(tag).toLowerCase());
  },
  createTextNode(text) {
    const node = new StubNode("#text");
    node.textContent = text;
    return node;
  },
  createDocumentFragment() {
    return new StubNode("#fragment");
  },
};

require("./markdown.js");

const markdown = global.window.FleetMarkdown;

function walk(node, visit) {
  visit(node);
  for (const child of node.children) walk(child, visit);
}

function elements(root, type) {
  const found = [];
  walk(root, (node) => {
    if (node.type === type) found.push(node);
  });
  return found;
}

function ownText(li) {
  return li.children
    .filter((child) => child.type !== "ul" && child.type !== "ol")
    .map((child) => child.textContent)
    .join("");
}

function liDepth(node) {
  let depth = 1;
  for (let p = node.parent; p; p = p.parent) {
    if (p.type === "li") depth += 1;
  }
  return depth;
}

test("bare URL after fullwidth CJK punctuation renders as a link", () => {
  const frag = markdown.render("链接：https://example.com/x");
  const links = elements(frag, "a");
  assert.equal(links.length, 1);
  assert.equal(links[0].href, "https://example.com/x");
  assert.equal(links[0].rel, "noopener noreferrer");
  assert.equal(links[0].target, "_blank");
  assert.equal(links[0].textContent, "https://example.com/x");
});

test("trailing CJK closing punctuation stays outside the link", () => {
  const frag = markdown.render("（链接：https://example.com/x）");
  const links = elements(frag, "a");
  assert.equal(links.length, 1);
  assert.equal(links[0].href, "https://example.com/x");
  assert.equal(links[0].textContent, "https://example.com/x");
  assert.equal(frag.textContent, "（链接：https://example.com/x）");
  assert.deepEqual(markdown.extractUrls("（链接：https://example.com/x）"), ["https://example.com/x"]);
});

test("fullwidth CJK closers terminate bare URLs at the boundary", () => {
  const source = "见 https://example.com/a】 和 https://example.com/b， 以及（https://example.com/c）》";
  const frag = markdown.render(source);
  const links = elements(frag, "a");
  assert.deepEqual(links.map((a) => a.textContent), [
    "https://example.com/a",
    "https://example.com/b",
    "https://example.com/c",
  ]);
  assert.equal(frag.textContent, source);
});

test("same-indent sub-items are siblings in one nested list", () => {
  const frag = markdown.render("- a\n  - b\n  - c");
  const lists = frag.children.filter((node) => node.type === "ul" || node.type === "ol");
  assert.equal(lists.length, 1, "expected a single root list");

  const items = elements(frag, "li");
  assert.deepEqual(items.map(ownText), ["a", "b", "c"]);

  const b = items.find((li) => ownText(li) === "b");
  const c = items.find((li) => ownText(li) === "c");
  assert.equal(liDepth(b), 2, "b must stay at depth 2");
  assert.equal(liDepth(c), 2, "c must not be nested inside b");
  assert.equal(b.parent, c.parent, "b and c must share one nested list");
  assert.equal(b.parent.parent, items[0], "nested list belongs to item a");
});

test("deeper nesting and dedent keep sibling structure", () => {
  const frag = markdown.render("- a\n  - b\n    - c\n  - d");
  const items = elements(frag, "li");
  assert.deepEqual(items.map(ownText), ["a", "b", "c", "d"]);
  const depth = Object.fromEntries(items.map((li) => [ownText(li), liDepth(li)]));
  assert.deepEqual(depth, { a: 1, b: 2, c: 3, d: 2 });
  const b = items.find((li) => ownText(li) === "b");
  const d = items.find((li) => ownText(li) === "d");
  assert.equal(b.parent, d.parent);
});

test("XSS payloads never produce raw HTML or unsafe links", () => {
  const payloads = [
    "<script>alert(1)</script>",
    '<img src=x onerror=alert(1)>',
    "[x](javascript:alert(1))",
  ];
  const forbidden = new Set(["script", "img", "iframe", "object", "embed", "svg"]);
  for (const payload of payloads) {
    const frag = markdown.render(payload);
    walk(frag, (node) => {
      assert.ok(!forbidden.has(node.type), `unexpected <${node.type}> for ${payload}`);
    });
    for (const link of elements(frag, "a")) {
      assert.match(link.href, /^https?:\/\//i, `unsafe href for ${payload}: ${link.href}`);
    }
  }

  const jsLink = markdown.render("[x](javascript:alert(1))");
  assert.equal(elements(jsLink, "a").length, 0);
  assert.match(jsLink.textContent, /x \(javascript:alert\(1\)\)/);
});
