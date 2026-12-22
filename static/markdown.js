(function initMarkdown(root, factory) {
  const api = factory(root);
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) root.AgentSlackMarkdown = api;
}(typeof window !== "undefined" ? window : globalThis, function createMarkdownRenderer(root) {
  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function safeUrl(value) {
    const url = String(value || "").trim();
    if (!url) return null;
    if (/^https?:\/\//i.test(url) || /^#/.test(url)) {
      return escapeHtml(url);
    }
    if (/^[a-z][a-z0-9+.-]*:/i.test(url) || /^\/\//.test(url)) {
      return null;
    }
    if (url.startsWith("/api/")) return escapeHtml(root?.appUrl ? root.appUrl(url) : url);
    const fileUrl = `/api/v1/files?path=${encodeURIComponent(url)}`;
    return escapeHtml(root?.appUrl ? root.appUrl(fileUrl) : fileUrl);
  }

  function renderInline(value) {
    const codeTokens = [];
    const linkTokens = [];
    let text = String(value ?? "");
    text = text.replace(/`([^`\n]+)`/g, (_match, code) => {
      const token = `\u0000CODE${codeTokens.length}\u0000`;
      codeTokens.push(`<code>${escapeHtml(code)}</code>`);
      return token;
    });
    text = text.replace(/\[([^\]]+)]\((?:<([^>]*)>|([^)\s]+))\)/g, (_match, label, angleUrl, bareUrl) => {
      const url = (angleUrl ?? bareUrl ?? "").trim();
      const href = safeUrl(url);
      const token = `\u0000LINK${linkTokens.length}\u0000`;
      linkTokens.push(
        href
          ? `<a href="${href}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`
          : `${escapeHtml(label)} (${escapeHtml(url)})`
      );
      return token;
    });
    text = escapeHtml(text);
    text = text
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      .replace(/__([^_\n]+)__/g, "<strong>$1</strong>")
      .replace(/~~([^~\n]+)~~/g, "<del>$1</del>")
      .replace(/(^|[^\w])\*([^*\n]+)\*/g, "$1<em>$2</em>")
      .replace(/(^|[^\w])_([^_\n]+)_/g, "$1<em>$2</em>");
    linkTokens.forEach((html, index) => {
      text = text.replace(`\u0000LINK${index}\u0000`, html);
    });
    codeTokens.forEach((code, index) => {
      text = text.replace(`\u0000CODE${index}\u0000`, code);
    });
    return text;
  }

  function splitTableRow(line) {
    return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
  }

  function isTableDivider(line) {
    const cells = splitTableRow(line);
    return cells.length > 1 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
  }

  function tableAlignment(cell) {
    if (/^:-+:$/.test(cell)) return "center";
    if (/-+:$/.test(cell)) return "right";
    return "left";
  }

  function parseJsonDocument(value) {
    let source = String(value ?? "").trim();
    const fenced = source.match(/^```json\s*\n([\s\S]*?)\n```$/i);
    if (fenced) source = fenced[1].trim();
    if (!source || !/^[\[{]/.test(source)) return null;
    try {
      const parsed = JSON.parse(source);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_error) {
      return null;
    }
  }

  function jsonLabel(key) {
    return String(key)
      .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
      .replace(/[_-]+/g, " ")
      .replace(/\b\w/g, (letter) => letter.toUpperCase());
  }

  function renderJsonValue(value) {
    if (value === null) return '<span class="json-empty">None</span>';
    if (Array.isArray(value)) {
      if (!value.length) return '<span class="json-empty">None</span>';
      return `<ul class="json-list">${value.map((item) => `<li>${renderJsonValue(item)}</li>`).join("")}</ul>`;
    }
    if (typeof value === "object") {
      if (!Object.keys(value).length) return '<span class="json-empty">No fields</span>';
      return `<div class="json-nested">${Object.entries(value).map(([key, item]) => (
        `<div><strong>${escapeHtml(jsonLabel(key))}</strong>${renderJsonValue(item)}</div>`
      )).join("")}</div>`;
    }
    if (typeof value === "boolean") return `<span class="json-scalar">${value ? "Yes" : "No"}</span>`;
    if (typeof value === "number") return `<span class="json-scalar">${escapeHtml(value)}</span>`;
    return `<span>${renderInline(String(value))}</span>`;
  }

  function renderJsonDocument(document) {
    const entries = Array.isArray(document)
      ? [["items", document]]
      : Object.entries(document).length ? Object.entries(document) : [["fields", null]];
    return `<section class="json-card">${entries.map(([key, value]) => {
      const classes = ["json-field"];
      if (key === "summary") classes.push("json-summary");
      if (key === "status") classes.push("json-status");
      return `<div class="${classes.join(" ")}"><div class="json-label">${escapeHtml(jsonLabel(key))}</div><div class="json-value">${renderJsonValue(value)}</div></div>`;
    }).join("")}</section>`;
  }

  // Parse only a bounded flowchart subset. Unknown statements (including
  // directives, links and styling) leave the whole fence as ordinary code.
  function flowchart(source) {
    if (source.length > 12000) return "";
    const lines = source.split("\n").filter(line => !/^\s*%%/.test(line))
      .flatMap(line => line.split(";")).map(line => line.trim()).filter(Boolean);
    const direction = lines.shift()?.match(/^(?:graph|flowchart)\s+(TD|TB|BT|LR|RL)$/i)?.[1].toUpperCase();
    if (!direction) return "";
    const nodes = new Map();
    const edges = [];
    const nodePattern = /([\w]+(?:-[\w]+)*)(?:\[([^\]]+)\]|\{([^}]+)\}|\(\[([^\]]+)\]\)|\(\(([^)]+)\)\)|\(([^)]+)\))?\s*/y;
    const edgePattern = /(?:-->(?:\s*\|([^|]+)\|)?|--\s+(.+?)\s+-->)\s*/y;
    for (const line of lines) {
      let pos = 0;
      let from;
      let label;
      while (true) {
        nodePattern.lastIndex = pos;
        const match = nodePattern.exec(line);
        if (!match || (nodes.size >= 60 && !nodes.has(match[1])) || edges.length >= 100) return "";
        const [, id, box, diamond, pill, circle, rounded] = match;
        const node = nodes.get(id) || { title: id, rank: 0, incoming: 0, next: [] };
        nodes.set(id, node);
        const title = box || diamond || pill || circle || rounded;
        if (title) {
          node.title = title.trim().replace(/^"(.*)"$/, "$1");
          node.diamond = Boolean(diamond);
          node.round = Boolean(pill || circle || rounded);
        }
        if (from) {
          from.next.push(node);
          node.incoming++;
          edges.push({ from, to: node, label });
        }
        if (nodePattern.lastIndex === line.length) break;
        edgePattern.lastIndex = nodePattern.lastIndex;
        const edge = edgePattern.exec(line);
        if (!edge) return "";
        label = (edge[1] || edge[2] || "").trim();
        if (label.length > 12) return "";
        from = node;
        pos = edgePattern.lastIndex;
      }
    }
    if (!nodes.size) return "";

    // Place each step after its predecessors. Break cycles in declaration
    // order and draw the returning arrows outside the main columns.
    const remaining = new Set(nodes.values());
    const levels = [];
    while (remaining.size) {
      const node = [...remaining].find(n => !n.incoming) || remaining.values().next().value;
      remaining.delete(node);
      (levels[node.rank] ||= []).push(node);
      for (const target of node.next) {
        if (!remaining.has(target)) continue;
        target.incoming--;
        target.rank = Math.max(target.rank, node.rank + 1);
      }
    }
    const horizontal = direction === "LR" || direction === "RL";
    const reverse = direction === "BT" || direction === "RL";
    const unit = horizontal ? 100 : 160;
    const step = horizontal ? 244 : 142;
    const width = Math.max(...levels.map(level => level.length)) * unit;
    const length = (levels.length - 1) * step + (horizontal ? 164 : 100);
    const point = (cross, along) => horizontal ? [along, cross] : [cross, along];
    const shapes = [];
    const paths = [];
    const captions = [];
    for (const node of nodes.values()) {
      const level = levels[node.rank];
      node.cross = width / 2 + (level.indexOf(node) - (level.length - 1) / 2) * unit;
      node.along = (length - (levels.length - 1) * step) / 2 +
        (reverse ? levels.length - 1 - node.rank : node.rank) * step;
      const [x, y] = point(node.cross, node.along);
      const rows = node.title.replace(/<br\s*\/?>/gi, "\n").split("\n")
        .flatMap(row => row.match(/.{1,14}(?:\s|$)|.{1,14}/gu) || []);
      if (!rows.length || rows.length > 3 || (node.diamond && rows.length > 2)) return "";
      const half = node.diamond ? 44 : Math.max(22, rows.length * 10 + 9);
      node.end = horizontal ? 72 : half;
      node.side = horizontal ? half : 72;
      shapes.push(node.diamond
        ? `<polygon points="${x},${y-44} ${x+72},${y} ${x},${y+44} ${x-72},${y}"/>`
        : `<rect x="${x-72}" y="${y-half}" width="144" height="${half*2}" rx="${node.round ? half : 8}"/>`);
      rows.forEach((row, i) => {
        const max = node.diamond ? (rows.length === 1 ? 104 : 78) : 126;
        const fit = row.replace(/[^\x00-\x7f]/g, "xx").length * 10 > max
          ? ` textLength="${max}" lengthAdjust="spacingAndGlyphs"` : "";
        shapes.push(`<text x="${x}" y="${y + (i - (rows.length-1)/2)*19}"${fit}>${escapeHtml(row.trim())}</text>`);
      });
    }
    let extent = width;
    for (const {from, to, label} of edges) {
      let start, end, a, b, caption, arrow;
      if (to.rank === from.rank + 1) {
        const sign = reverse ? -1 : 1;
        const middle = (from.along + to.along) / 2;
        start = point(from.cross, from.along + sign * from.end);
        end = point(to.cross, to.along - sign * to.end);
        a = point(from.cross, middle);
        b = point(to.cross, middle);
        caption = point((from.cross + to.cross) / 2, middle);
        arrow = [point(-4, -8*sign), point(4, -8*sign)];
      } else {
        if (from === to) return "";
        extent += horizontal ? 32 : Math.max(32, label.length * 10 + 12);
        start = point(from.cross + from.side, from.along);
        end = point(to.cross + to.side, to.along);
        a = point(extent, from.along);
        b = point(extent, to.along);
        caption = point(extent, (from.along + to.along) / 2);
        arrow = [point(8, -4), point(8, 4)];
      }
      const route = to.rank === from.rank + 1 ? "C" : "L";
      paths.push(`<path d="M${start} ${route}${a} ${b} ${end}"/><path class="tip" d="M${end} l${arrow[0]} M${end} l${arrow[1]}"/>`);
      if (label) captions.push(`<text x="${caption[0]}" y="${caption[1]}">${escapeHtml(label)}</text>`);
    }
    const [w, h] = point(extent + (extent > width && !horizontal ? 90 : 12), length);
    return `<div class="flowchart" tabindex="0"><svg width="${w}" height="${h}" role="img" aria-label="Flowchart"><g>${paths.join("")}</g>${shapes.join("")}<g>${captions.join("")}</g></svg></div>`;
  }

  function render(markdown) {
    const jsonDocument = parseJsonDocument(markdown);
    if (jsonDocument) return renderJsonDocument(jsonDocument);
    const lines = String(markdown || "").replace(/\r\n?/g, "\n").split("\n");
    const html = [];
    let paragraph = [];

    const flushParagraph = () => {
      if (!paragraph.length) return;
      html.push(`<p>${renderInline(paragraph.join(" "))}</p>`);
      paragraph = [];
    };

    for (let index = 0; index < lines.length;) {
      const line = lines[index];
      const trimmed = line.trim();
      if (!trimmed) {
        flushParagraph();
        index += 1;
        continue;
      }

      const fence = trimmed.match(/^```([\w+-]*)\s*$/);
      if (fence) {
        flushParagraph();
        const language = fence[1].replace(/[^\w+-]/g, "");
        const code = [];
        index += 1;
        while (index < lines.length && !/^```\s*$/.test(lines[index].trim())) {
          code.push(lines[index]);
          index += 1;
        }
        const closed = index < lines.length;
        if (closed) index += 1;
        const languageClass = language ? ` class="language-${language}"` : "";
        const source = code.join("\n");
        const block = `<pre><code${languageClass}>${escapeHtml(source)}</code></pre>`;
        const chart = closed && /^mermaid$/i.test(language) && flowchart(source);
        html.push(chart ? `${chart}<details><summary>Diagram source</summary>${block}</details>` : block);
        continue;
      }

      const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        flushParagraph();
        const level = heading[1].length;
        html.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
        index += 1;
        continue;
      }

      if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        flushParagraph();
        html.push("<hr>");
        index += 1;
        continue;
      }

      if (line.includes("|") && index + 1 < lines.length && isTableDivider(lines[index + 1])) {
        flushParagraph();
        const headers = splitTableRow(line);
        const dividers = splitTableRow(lines[index + 1]);
        const alignments = dividers.map(tableAlignment);
        index += 2;
        const rows = [];
        while (index < lines.length && lines[index].includes("|") && lines[index].trim()) {
          rows.push(splitTableRow(lines[index]));
          index += 1;
        }
        const head = headers.map((cell, cellIndex) => (
          `<th style="text-align:${alignments[cellIndex] || "left"}">${renderInline(cell)}</th>`
        )).join("");
        const body = rows.map((row) => `<tr>${headers.map((_header, cellIndex) => (
          `<td style="text-align:${alignments[cellIndex] || "left"}">${renderInline(row[cellIndex] || "")}</td>`
        )).join("")}</tr>`).join("");
        html.push(`<div class="markdown-table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`);
        continue;
      }

      const listItem = line.match(/^\s*(?:([-+*])|(\d+)\.)\s+(.+)$/);
      if (listItem) {
        flushParagraph();
        const tag = listItem[2] ? "ol" : "ul";
        const items = [];
        while (index < lines.length) {
          const item = lines[index].match(/^\s*(?:([-+*])|(\d+)\.)\s+(.+)$/);
          if (!item || (item[2] ? "ol" : "ul") !== tag) break;
          items.push(`<li>${renderInline(item[3])}</li>`);
          index += 1;
        }
        html.push(`<${tag}>${items.join("")}</${tag}>`);
        continue;
      }

      if (/^>\s?/.test(line)) {
        flushParagraph();
        const quote = [];
        while (index < lines.length && /^>\s?/.test(lines[index])) {
          quote.push(lines[index].replace(/^>\s?/, ""));
          index += 1;
        }
        html.push(`<blockquote>${quote.map(renderInline).join("<br>")}</blockquote>`);
        continue;
      }

      paragraph.push(trimmed);
      index += 1;
    }
    flushParagraph();
    return html.join("");
  }

  function appendStream(currentText, delta) {
    const text = `${currentText || ""}${delta || ""}`;
    return { text, html: render(text) };
  }

  return { appendStream, escapeHtml, parseJsonDocument, render, renderInline, renderJsonDocument, safeUrl };
}));
