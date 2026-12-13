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

test("GFM pipe table builds thead/tbody, alignment classes and inline cells", () => {
  const source = [
    "| 请求 | 状态 | 大小 |",
    "| :--- | :---: | ---: |",
    "| `GET /` | **OK** | 12 B |",
    "| 说明 | [docs](https://example.com/d) | 见 https://example.com/x |",
  ].join("\n");
  const frag = markdown.render(source);

  const wrappers = elements(frag, "div");
  assert.equal(wrappers.length, 1);
  assert.equal(wrappers[0].className, "md-table-wrap");

  const table = wrappers[0].children[0];
  assert.equal(table.type, "table");
  assert.equal(table.className, "md-table");
  assert.equal(table.children[0].type, "thead");
  assert.equal(table.children[1].type, "tbody");

  const headers = elements(table, "th");
  assert.deepEqual(headers.map((th) => th.className), ["md-align-left", "md-align-center", "md-align-right"]);
  assert.deepEqual(headers.map((th) => th.textContent), ["请求", "状态", "大小"]);

  const rows = table.children[1].children;
  assert.equal(rows.length, 2);
  for (const row of rows) {
    assert.equal(row.type, "tr");
    assert.equal(row.children.length, 3);
    for (const cell of row.children) assert.equal(cell.type, "td");
  }

  const codes = elements(rows[0].children[0], "code");
  assert.deepEqual(codes.map((code) => code.textContent), ["GET /"]);
  const strongs = elements(rows[0].children[1], "strong");
  assert.deepEqual(strongs.map((strong) => strong.textContent), ["OK"]);

  const links = elements(frag, "a");
  assert.deepEqual(links.map((a) => a.href), ["https://example.com/d", "https://example.com/x"]);
  assert.ok(rows[1].children[2].textContent.endsWith("https://example.com/x"));
  assert.ok(!frag.textContent.includes("---"));
});

test("table interrupts a paragraph and stops at a non-pipe line", () => {
  const interrupted = markdown.render("前文\n| a | b |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |\n\n后文");
  assert.deepEqual(elements(interrupted, "p").map((p) => p.textContent), ["前文", "后文"]);
  const tables = elements(interrupted, "table");
  assert.equal(tables.length, 1);
  assert.equal(tables[0].children[1].children.length, 2);

  const stopped = markdown.render("前文\n| a | b |\n| --- | --- |\n| 1 | 2 |\n尾行");
  const stoppedTables = elements(stopped, "table");
  assert.equal(stoppedTables.length, 1);
  assert.equal(stoppedTables[0].children[1].children.length, 1);
  assert.deepEqual(elements(stopped, "p").map((p) => p.textContent), ["前文", "尾行"]);
});

test("cells split on pipes outside code spans and honor escaped pipes", () => {
  const frag = markdown.render("| `a|b` | c \\| d |\n| --- | --- |\n| 1 | 2 |");
  const headers = elements(frag, "th");
  assert.equal(headers.length, 2);
  assert.deepEqual(elements(headers[0], "code").map((code) => code.textContent), ["a|b"]);
  assert.equal(headers[1].textContent, "c | d");
  assert.equal(elements(frag, "table").length, 1);
});

test("malformed pipe lines stay plain paragraphs", () => {
  const sources = [
    "| a | b |",
    "| a | b |\n| nope | nope |\n| 1 | 2 |",
    "| a | b |\n| --- |",
    "| a | b |\n| --- | --- |",
    "| | |\n| --- | --- |",
  ];
  for (const source of sources) {
    const frag = markdown.render(source);
    assert.equal(elements(frag, "table").length, 0, source);
    assert.equal(frag.textContent, source.replace(/\n/g, ""), source);
  }
});

test("optional outer pipes and trailing pipes are accepted", () => {
  const sources = ["a | b\n--- | ---\n1 | 2", "| a | b\n| --- | --- |\n| 1 | 2", "a | b |\n--- | ---\n1 | 2 |"];
  for (const source of sources) {
    const frag = markdown.render(source);
    const tables = elements(frag, "table");
    assert.equal(tables.length, 1, source);
    assert.equal(elements(frag, "th").length, 2, source);
    assert.equal(elements(frag, "td").length, 2, source);
    assert.equal(tables[0].children[1].children.length, 1, source);
  }
});

test("body rows pad missing cells and drop extra cells", () => {
  const frag = markdown.render("| a | b |\n| --- | --- |\n| 1 |\n| 1 | 2 | 3 |");
  const tables = elements(frag, "table");
  assert.equal(tables.length, 1);
  const rows = tables[0].children[1].children;
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[0].children.map((cell) => cell.textContent), ["1", ""]);
  assert.deepEqual(rows[1].children.map((cell) => cell.textContent), ["1", "2"]);
});

test("table XSS payloads render as inert text", () => {
  const source = [
    "| name | value |",
    "| --- | --- |",
    "| a | <script>alert(1)</script> |",
    "| b | <img src=x onerror=alert(1)> |",
    "| c | [x](javascript:alert(1)) |",
    "| d | ![x](javascript:alert(1)) |",
  ].join("\n");
  const frag = markdown.render(source);

  const forbidden = new Set(["script", "img", "iframe", "object", "embed", "svg"]);
  walk(frag, (node) => {
    assert.ok(!forbidden.has(node.type), `unexpected <${node.type}>`);
  });
  for (const link of elements(frag, "a")) assert.match(link.href, /^https?:\/\//i);

  const rows = elements(frag, "table")[0].children[1].children;
  assert.equal(elements(rows[2].children[1], "a").length, 0);
  assert.equal(elements(rows[3].children[1], "a").length, 0);
  assert.equal(rows[0].children[1].textContent, "<script>alert(1)</script>");
  assert.equal(rows[1].children[1].textContent, "<img src=x onerror=alert(1)>");
  assert.equal(rows[2].children[1].textContent, "x (javascript:alert(1))");
  assert.equal(rows[3].children[1].textContent, "Image: x (javascript:alert(1))");
});

test("rows with trailing whitespace still form a table", () => {
  const spaced = markdown.render("| a | b |  \n| --- | --- | \n| 1 | 2 |  ");
  const tables = elements(spaced, "table");
  assert.equal(tables.length, 1);
  assert.equal(elements(spaced, "th").length, 2);
  assert.equal(elements(spaced, "td").length, 2);
  assert.deepEqual(elements(spaced, "th").map((th) => th.textContent), ["a", "b"]);
  assert.deepEqual(elements(spaced, "td").map((td) => td.textContent), ["1", "2"]);
  assert.ok(!spaced.textContent.includes("---"));

  const headerOnly = markdown.render("| a | b |  \n| --- | --- |\n| 1 | 2 |");
  assert.equal(elements(headerOnly, "table").length, 1);

  const delimiterOnly = markdown.render("| a | b |\n| --- | --- | \n| 1 | 2 |");
  assert.equal(elements(delimiterOnly, "table").length, 1);
});

test("empty header cells are allowed when a body row exists", () => {
  const frag = markdown.render("| | b |\n| --- | --- |\n| 1 | 2 |");
  assert.equal(elements(frag, "table").length, 1);
  const headers = elements(frag, "th");
  assert.equal(headers.length, 2);
  assert.equal(headers[0].textContent, "");
  assert.equal(headers[1].textContent, "b");
});

test("tables may be indented up to three spaces", () => {
  const frag = markdown.render("  | a | b |\n  | --- | --- |\n  | 1 | 2 |");
  const tables = elements(frag, "table");
  assert.equal(tables.length, 1);
  assert.equal(elements(frag, "th").length, 2);
  assert.equal(tables[0].children[1].children.length, 1);
});

test("2000-column table renders every cell without throwing", () => {
  const header = "| " + "a | ".repeat(1999) + "a |";
  const delimiter = "| " + "--- | ".repeat(1999) + "--- |";
  const body = "| " + "b | ".repeat(1999) + "b |";
  const frag = markdown.render([header, delimiter, body].join("\n"));
  assert.equal(elements(frag, "table").length, 1);
  assert.equal(elements(frag, "th").length, 2000);
  assert.equal(elements(frag, "td").length, 2000);
});
