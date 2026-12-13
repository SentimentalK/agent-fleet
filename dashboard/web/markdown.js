"use strict";

/* Zero-dependency, XSS-safe Markdown renderer.
   Every node is built with createElement/createTextNode; no HTML is parsed.
   Only absolute http(s) URLs become links. Images render as links, never <img>. */

(function () {
  // Trailing punctuation trimmed off bare URLs: ASCII closers plus fullwidth
  // CJK closers/terminators that commonly wrap a URL in prose.
  const PUNCT = ".,;:!?)]}）)」』】》〉，。；！？：";
  const BARE_URL = /https?:\/\/[^\s<>"'`\\]+/;

  function safeUrl(raw) {
    if (typeof raw !== "string") return null;
    const value = raw.trim();
    if (!value) return null;
    // Parity with Go's url.Parse: backslashes and whitespace are never URL text.
    if (value.indexOf("\\") !== -1 || /\s/.test(value)) return null;
    try {
      const parsed = new URL(value);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
      if (!parsed.host) return null;
      return parsed.href;
    } catch (err) {
      return null;
    }
  }

  function trimBareUrl(candidate) {
    let out = candidate;
    while (out.length && PUNCT.indexOf(out[out.length - 1]) !== -1) {
      out = out.slice(0, -1);
    }
    let opens = 0;
    let closes = 0;
    for (const ch of out) {
      if (ch === "(") opens += 1;
      if (ch === ")") closes += 1;
    }
    while (out.endsWith(")") && closes > opens) {
      out = out.slice(0, -1);
      closes -= 1;
    }
    return out;
  }

  function link(parent, rawUrl, label) {
    const href = safeUrl(rawUrl);
    if (!href) {
      parent.appendChild(document.createTextNode(label ? label + " (" + rawUrl + ")" : rawUrl));
      return;
    }
    const a = document.createElement("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = label || rawUrl;
    parent.appendChild(a);
  }

  function appendInline(parent, source) {
    const s = String(source || "");
    let i = 0;
    let plain = "";
    const flush = () => {
      if (plain) {
        parent.appendChild(document.createTextNode(plain));
        plain = "";
      }
    };

    while (i < s.length) {
      const ch = s[i];

      if (ch === "`") {
        const end = s.indexOf("`", i + 1);
        if (end > i + 1) {
          flush();
          const code = document.createElement("code");
          code.textContent = s.slice(i + 1, end);
          parent.appendChild(code);
          i = end + 1;
          continue;
        }
      }

      if (ch === "*" && s[i + 1] === "*") {
        const end = s.indexOf("**", i + 2);
        if (end > i + 2) {
          flush();
          const strong = document.createElement("strong");
          appendInline(strong, s.slice(i + 2, end));
          parent.appendChild(strong);
          i = end + 2;
          continue;
        }
      }

      if (ch === "~" && s[i + 1] === "~") {
        const end = s.indexOf("~~", i + 2);
        if (end > i + 2) {
          flush();
          const del = document.createElement("del");
          appendInline(del, s.slice(i + 2, end));
          parent.appendChild(del);
          i = end + 2;
          continue;
        }
      }

      if (ch === "*") {
        const end = s.indexOf("*", i + 1);
        if (end > i + 1) {
          flush();
          const em = document.createElement("em");
          appendInline(em, s.slice(i + 1, end));
          parent.appendChild(em);
          i = end + 1;
          continue;
        }
      }

      if (ch === "[" || (ch === "!" && s[i + 1] === "[")) {
        const isImage = ch === "!";
        const start = isImage ? i + 1 : i;
        const mid = s.indexOf("](", start + 1);
        if (mid > start + 1) {
          const end = s.indexOf(")", mid + 2);
          if (end > mid + 2) {
            const label = s.slice(start + 1, mid);
            const url = s.slice(mid + 2, end);
            flush();
            link(parent, url, isImage ? "Image: " + label : label);
            i = end + 1;
            continue;
          }
        }
      }

      if ((ch === "h" || ch === "H") && (s.slice(i, i + 7) === "http://" || s.slice(i, i + 8) === "https://")) {
        const before = i === 0 ? " " : s[i - 1];
        // Whitespace, opening brackets, and fullwidth CJK punctuation are valid URL boundaries.
        if (/\s|[（(\[<：。，；、]/.test(before)) {
          const match = /^https?:\/\/[^\s<>"'`\\]+/.exec(s.slice(i));
          if (match) {
            const candidate = trimBareUrl(match[0]);
            const href = safeUrl(candidate);
            if (href) {
              flush();
              link(parent, candidate, candidate);
              i += candidate.length;
              continue;
            }
          }
        }
      }

      plain += ch;
      i += 1;
    }
    flush();
  }

  const FENCE = /^\s*```/;
  const HEADING = /^(#{1,4})\s+(.*)$/;
  const RULE = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;
  const QUOTE = /^\s*>\s?(.*)$/;
  const LIST = /^(\s*)([-*]|\d+\.)\s+(.*)$/;

  const TABLE_ALIGN = { left: "md-align-left", center: "md-align-center", right: "md-align-right" };

  function isEscaped(text, index) {
    let backslashes = 0;
    for (let i = index - 1; i >= 0 && text[i] === "\\"; i -= 1) backslashes += 1;
    return backslashes % 2 === 1;
  }

  function splitTableRow(line) {
    const s = String(line || "");
    let start = 0;
    while (start < 3 && s[start] === " ") start += 1;
    let end = s.length;
    while (end > start && (s[end - 1] === " " || s[end - 1] === "\t")) end -= 1;

    let pipes = 0;
    for (let i = start; i < end; i += 1) {
      if (s[i] === "|" && !isEscaped(s, i)) pipes += 1;
    }
    if (!pipes) return null;

    if (s[start] === "|") start += 1;
    if (end > start && s[end - 1] === "|" && !isEscaped(s, end - 1)) end -= 1;

    const cells = [];
    let cell = "";
    let inCode = false;
    for (let i = start; i < end; i += 1) {
      const ch = s[i];
      if (ch === "\\" && s[i + 1] === "|") {
        cell += "|";
        i += 1;
        continue;
      }
      if (ch === "`") {
        if (inCode) {
          inCode = false;
          cell += ch;
          continue;
        }
        if (s.indexOf("`", i + 1) !== -1) {
          inCode = true;
          cell += ch;
          continue;
        }
      }
      if (ch === "|" && !inCode) {
        cells.push(cell.trim());
        cell = "";
        continue;
      }
      cell += ch;
    }
    cells.push(cell.trim());
    return { cells };
  }

  function delimiterAlignments(line) {
    const row = splitTableRow(line);
    if (!row || !row.cells.length) return null;
    const alignments = [];
    for (const cell of row.cells) {
      if (!/^:?-+:?$/.test(cell)) return null;
      const head = cell[0] === ":";
      const tail = cell[cell.length - 1] === ":";
      alignments.push(head && tail ? "center" : head ? "left" : tail ? "right" : null);
    }
    return alignments;
  }

  function isTableStart(lines, index) {
    if (!lines || index + 1 >= lines.length) return false;
    const header = splitTableRow(lines[index]);
    if (!header) return false;
    const alignments = delimiterAlignments(lines[index + 1]);
    if (!alignments) return false;
    return header.cells.length === alignments.length;
  }

  function tableBodyRows(lines, index) {
    const rows = [];
    let i = index + 2;
    while (i < lines.length) {
      const line = lines[i];
      if (FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || LIST.test(line)) break;
      const row = splitTableRow(line);
      if (!row) break;
      rows.push({ line, cells: row.cells });
      i += 1;
    }
    return rows;
  }

  function renderTable(frag, headerLine, alignments, bodyLines) {
    const header = splitTableRow(headerLine);
    const wrap = document.createElement("div");
    wrap.className = "md-table-wrap";
    const table = document.createElement("table");
    table.className = "md-table";
    wrap.appendChild(table);
    frag.appendChild(wrap);

    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    header.cells.forEach((text, index) => {
      const th = document.createElement("th");
      if (alignments[index]) th.className = TABLE_ALIGN[alignments[index]];
      appendInline(th, text);
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    for (const bodyRow of bodyLines) {
      const cells = bodyRow.cells;
      const row = document.createElement("tr");
      for (let index = 0; index < alignments.length; index += 1) {
        const td = document.createElement("td");
        if (alignments[index]) td.className = TABLE_ALIGN[alignments[index]];
        if (index < cells.length) appendInline(td, cells[index]);
        row.appendChild(td);
      }
      tbody.appendChild(row);
    }
    table.appendChild(tbody);
  }

  function isBlockStart(lines, index) {
    const line = lines[index];
    return (
      FENCE.test(line) ||
      HEADING.test(line) ||
      RULE.test(line) ||
      QUOTE.test(line) ||
      LIST.test(line) ||
      isTableStart(lines, index)
    );
  }

  function paragraph(frag, lines) {
    if (!lines.length) return;
    const p = document.createElement("p");
    lines.forEach((line, index) => {
      if (index > 0) p.appendChild(document.createElement("br"));
      appendInline(p, line);
    });
    frag.appendChild(p);
  }

  function renderList(frag, lines) {
    // One level per indentation: same-indent sub-items share a single nested list.
    const levels = []; // {indent, list, lastLi}
    let currentLi = null;

    for (const line of lines) {
      const match = LIST.exec(line);
      if (!match) {
        if (currentLi) {
          currentLi.appendChild(document.createElement("br"));
          appendInline(currentLi, line.trim());
        }
        continue;
      }
      const indent = match[1].length;
      const ordered = /\d+\./.test(match[2]);
      let level = levels.find((lvl) => lvl.indent === indent);
      if (!level) {
        const parent = levels.filter((lvl) => lvl.indent < indent).pop();
        if (parent && indent > parent.indent + 1 && parent.lastLi) {
          const list = document.createElement(ordered ? "ol" : "ul");
          parent.lastLi.appendChild(list);
          level = { indent, list, lastLi: null };
        } else if (parent) {
          // Indentation too small to nest: treat as a sibling at the parent level.
          level = parent;
        } else {
          const list = document.createElement(ordered ? "ol" : "ul");
          frag.appendChild(list);
          level = { indent, list, lastLi: null };
        }
      }
      while (levels.length && levels[levels.length - 1].indent > level.indent) levels.pop();
      if (levels.indexOf(level) === -1) levels.push(level);
      currentLi = document.createElement("li");
      appendInline(currentLi, match[3]);
      level.list.appendChild(currentLi);
      level.lastLi = currentLi;
    }
  }

  function render(text) {
    const frag = document.createDocumentFragment();
    const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      if (/^\s*$/.test(line)) {
        i += 1;
        continue;
      }

      if (FENCE.test(line)) {
        const codeLines = [];
        i += 1;
        while (i < lines.length && !FENCE.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        const pre = document.createElement("pre");
        pre.className = "md-code";
        const code = document.createElement("code");
        code.textContent = codeLines.join("\n");
        pre.appendChild(code);
        frag.appendChild(pre);
        continue;
      }

      if (isTableStart(lines, i)) {
        const body = tableBodyRows(lines, i);
        if (body.length > 0) {
          renderTable(frag, lines[i], delimiterAlignments(lines[i + 1]), body);
          i += 2 + body.length;
          continue;
        }
      }

      const heading = HEADING.exec(line);
      if (heading) {
        const level = heading[1].length;
        const tag = level <= 1 ? "h3" : level === 2 ? "h4" : "h5";
        const node = document.createElement(tag);
        appendInline(node, heading[2]);
        frag.appendChild(node);
        i += 1;
        continue;
      }

      if (RULE.test(line)) {
        frag.appendChild(document.createElement("hr"));
        i += 1;
        continue;
      }

      if (QUOTE.test(line)) {
        const quoted = [];
        while (i < lines.length) {
          const q = QUOTE.exec(lines[i]);
          if (!q) break;
          quoted.push(q[1]);
          i += 1;
        }
        const quote = document.createElement("blockquote");
        const p = document.createElement("p");
        quoted.forEach((text, index) => {
          if (index > 0) p.appendChild(document.createElement("br"));
          appendInline(p, text);
        });
        quote.appendChild(p);
        frag.appendChild(quote);
        continue;
      }

      if (LIST.test(line)) {
        const items = [];
        while (i < lines.length && (LIST.test(lines[i]) || /^\s+\S/.test(lines[i]))) {
          items.push(lines[i]);
          i += 1;
        }
        renderList(frag, items);
        continue;
      }

      const para = [];
      while (i < lines.length && !/^\s*$/.test(lines[i]) && !(para.length > 0 && isBlockStart(lines, i))) {
        para.push(lines[i]);
        i += 1;
      }
      paragraph(frag, para);
    }
    return frag;
  }

  function extractUrls(text) {
    const out = [];
    const seen = new Set();
    const re = new RegExp(BARE_URL.source, "g");
    const raw = String(text || "");
    let match;
    while ((match = re.exec(raw)) !== null) {
      const candidate = trimBareUrl(match[0]);
      const href = safeUrl(candidate);
      if (href && !seen.has(href)) {
        seen.add(href);
        out.push(href);
      }
    }
    return out;
  }

  window.FleetMarkdown = { render, appendInline, extractUrls, safeUrl };
})();
