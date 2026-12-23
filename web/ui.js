// Strict allowlist HTML sanitizer for untrusted LLM / remote literature Markdown, plus SSE & DOM helpers.

const ALLOWED_TAGS = new Set([
  "P",
  "BR",
  "STRONG",
  "B",
  "EM",
  "I",
  "S",
  "DEL",
  "H1",
  "H2",
  "H3",
  "H4",
  "H5",
  "H6",
  "UL",
  "OL",
  "LI",
  "BLOCKQUOTE",
  "PRE",
  "CODE",
  "TABLE",
  "THEAD",
  "TBODY",
  "TR",
  "TH",
  "TD",
  "HR",
  "A",
]);

export function renderMarkdown(markdown) {
  const container = document.createElement("div");
  if (!window.marked) {
    container.textContent = markdown || "";
    return container;
  }
  const doc = new DOMParser().parseFromString(
    window.marked.parse(markdown || ""),
    "text/html",
  );
  function copy(node, parent) {
    if (node.nodeType === Node.TEXT_NODE) {
      parent.append(document.createTextNode(node.textContent));
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (!ALLOWED_TAGS.has(node.tagName)) {
      return;
    }
    const clean = document.createElement(node.tagName.toLowerCase());
    if (node.tagName === "A") {
      const href = node.getAttribute("href") || "";
      try {
        const url = new URL(href, window.location.origin);
        if (["http:", "https:"].includes(url.protocol)) {
          clean.href = url.href;
          clean.rel = "noopener noreferrer";
          clean.target = "_blank";
        }
      } catch {
        /* preserve link text without unsafe href */
      }
    }
    for (const child of node.childNodes) copy(child, clean);
    parent.append(clean);
  }
  for (const child of doc.body.childNodes) copy(child, container);
  return container;
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key === "className") node.className = value;
    else if (key === "textContent") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "dataset" && typeof value === "object") {
      for (const [dk, dv] of Object.entries(value)) node.dataset[dk] = dv;
    } else if (value === true) {
      node.setAttribute(key, "");
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children) {
    if (child == null || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

export function molImgUrl({ name, smiles }) {
  const params = new URLSearchParams(smiles ? { smiles } : { name });
  return `/api/molimg?${params}`;
}

export function moleculeCard(item, { caption, onSelect } = {}) {
  const figure = document.createElement("figure");
  const image = document.createElement("img");
  image.src = molImgUrl(item);
  image.alt = `${item.name || item.id || "分子"} 结构`;
  image.loading = "lazy";
  image.width = 320;
  image.height = 240;
  image.addEventListener(
    "error",
    () => {
      const message = el("div", {
        className: "image-error",
        textContent: "结构图暂不可用",
      });
      image.replaceWith(message);
    },
    { once: true },
  );
  const figcaption = el("figcaption", {
    textContent: caption || item.label || item.name || item.id || "",
  });
  figure.append(image, figcaption);
  if (typeof onSelect === "function") {
    figure.tabIndex = 0;
    figure.setAttribute("role", "button");
    figure.addEventListener("click", () => onSelect(item));
    figure.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        onSelect(item);
      }
    });
  }
  return figure;
}

export async function copyText(text, triggerBtn = null) {
  try {
    await navigator.clipboard.writeText(text);
    if (triggerBtn) {
      const original = triggerBtn.textContent;
      triggerBtn.textContent = "已复制";
      setTimeout(() => {
        triggerBtn.textContent = original;
      }, 1400);
    }
  } catch {
    /* ignore clipboard restrictions */
  }
}

export async function readSseStream(response, onEvent) {
  if (!response.body) {
    const fullText = await response.text();
    for (const line of fullText.split(/\r?\n/)) {
      if (line.startsWith("data: ")) {
        onEvent(JSON.parse(line.slice(6)));
      }
    }
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let boundary = buffer.indexOf("\n\n");
    while (boundary !== -1) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith("data: ")) {
          onEvent(JSON.parse(line.slice(6)));
        }
      }
      boundary = buffer.indexOf("\n\n");
    }
  }
  if (buffer.trim()) {
    for (const line of buffer.split(/\r?\n/)) {
      if (line.startsWith("data: ")) {
        onEvent(JSON.parse(line.slice(6)));
      }
    }
  }
}

export function formatDelta(value, digits = 3) {
  if (typeof value !== "number" || Number.isNaN(value)) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(digits)}`;
}
