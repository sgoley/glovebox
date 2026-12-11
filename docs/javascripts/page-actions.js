(() => {
  "use strict";

  const markdownCache = new Map();
  const initializedToolbars = new WeakSet();
  let documentHandlersInstalled = false;

  function actionMenu(toolbar) {
    return toolbar.querySelector(".gbx-action-menu__panel");
  }

  function closeMenu(toolbar, returnFocus = false) {
    const menu = actionMenu(toolbar);
    const trigger = toolbar.querySelector('[aria-controls="gbx-page-menu"]');
    if (!menu || !trigger) return;
    menu.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (returnFocus) trigger.focus();
  }

  function setStatus(toolbar, message) {
    const status = toolbar.querySelector(".gbx-page-actions__status");
    if (status) status.textContent = message;
  }

  function showCopied(toolbar, button, labelText, message) {
    const label = button.querySelector(".gbx-action__label");
    if (label) label.textContent = "Copied ✓";
    setStatus(toolbar, message);
    window.clearTimeout(toolbar.copyStatusTimer);
    toolbar.copyStatusTimer = window.setTimeout(() => {
      if (label) label.textContent = labelText;
      setStatus(toolbar, "");
    }, 2000);
  }

  function cleanArticleMarkdown(toolbar) {
    const article = document.querySelector(".md-content__inner .md-typeset") ||
      document.querySelector("article.md-content__inner") ||
      document.querySelector(".md-content__inner");
    if (!article) return document.querySelector("main")?.innerText?.trim() || "";

    const clone = article.cloneNode(true);
    clone.querySelectorAll(
      ".gbx-page-actions, .headerlink, .md-clipboard, .md-source-file, .footnote-backref"
    ).forEach((element) => element.remove());

    function inline(node) {
      if (node.nodeType === Node.TEXT_NODE) return node.nodeValue.replace(/\s+/g, " ");
      if (node.nodeType !== Node.ELEMENT_NODE) return "";
      const element = node;
      if (element.matches(".headerlink, .md-clipboard, .footnote-backref")) return "";
      const content = Array.from(element.childNodes, inline).join("");
      const tag = element.tagName.toLowerCase();
      if (tag === "br") return "  \n";
      if (tag === "code" && !element.closest("pre")) return `\`${content.trim()}\``;
      if (tag === "strong" || tag === "b") return `**${content.trim()}**`;
      if (tag === "em" || tag === "i") return `_${content.trim()}_`;
      if (tag === "a") {
        const href = element.getAttribute("href");
        return href ? `[${content.trim()}](${new URL(href, window.location.href).href})` : content;
      }
      if (tag === "img") {
        const src = element.getAttribute("src");
        return src ? `![${element.getAttribute("alt") || ""}](${new URL(src, window.location.href).href})` : "";
      }
      return content;
    }

    function blocks(parent) {
      const output = [];
      for (const node of parent.childNodes) {
        if (node.nodeType === Node.TEXT_NODE) {
          const text = node.nodeValue.trim();
          if (text) output.push(text);
          continue;
        }
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        const element = node;
        if (element.matches(".headerlink, .md-clipboard, .footnote-backref")) continue;
        const tag = element.tagName.toLowerCase();
        if (/^h[1-6]$/.test(tag)) {
          output.push(`${"#".repeat(Number(tag[1]))} ${inline(element).trim()}`);
        } else if (tag === "pre") {
          const code = element.querySelector("code") || element;
          const language = Array.from(code.classList).find((name) => name.startsWith("language-"))
            ?.slice("language-".length) || "";
          const content = code.textContent.replace(/\n+$/, "");
          const fence = "`".repeat(Math.max(3, (content.match(/`+/g) || []).reduce((size, run) => Math.max(size, run.length + 1), 3)));
          output.push(`${fence}${language}\n${content}\n${fence}`);
        } else if (tag === "ul" || tag === "ol") {
          const listItems = Array.from(element.children).filter((child) => child.tagName === "LI");
          output.push(listItems.map((item, index) => {
            const nested = Array.from(item.children).filter((child) => ["UL", "OL"].includes(child.tagName));
            const copy = item.cloneNode(true);
            copy.querySelectorAll("ul, ol").forEach((list) => list.remove());
            const marker = tag === "ol" ? `${index + 1}.` : "-";
            const nestedText = nested.map((list) => blocks(list).join("\n")).join("\n");
            return `${marker} ${inline(copy).trim()}${nestedText ? `\n${nestedText}` : ""}`;
          }).join("\n"));
        } else if (tag === "blockquote") {
          output.push(blocks(element).join("\n\n").split("\n").map((line) => `> ${line}`).join("\n"));
        } else if (tag === "table") {
          const rows = Array.from(element.querySelectorAll("tr"), (row) =>
            Array.from(row.querySelectorAll("th, td"), (cell) => inline(cell).trim().replace(/\|/g, "\\|"))
          );
          if (rows.length) {
            const header = `| ${rows[0].join(" | ")} |`;
            const rule = `| ${rows[0].map(() => "---").join(" | ")} |`;
            output.push([header, rule, ...rows.slice(1).map((row) => `| ${row.join(" | ")} |`)].join("\n"));
          }
        } else if (["p", "div", "section", "article", "details", "summary"].includes(tag)) {
          const nestedBlocks = blocks(element);
          output.push(nestedBlocks.length ? nestedBlocks.join("\n\n") : inline(element).trim());
        } else {
          const content = inline(element).trim();
          if (content) output.push(content);
        }
      }
      return output.filter(Boolean);
    }

    return blocks(clone).join("\n\n").replace(/\n{3,}/g, "\n\n").trim() + "\n";
  }

  async function copyText(text) {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (_) {
        // Fall through to the selection-based clipboard path.
      }
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    textarea.select();
    const copied = document.execCommand("copy");
    textarea.remove();
    if (!copied) throw new Error("Clipboard access is unavailable.");
  }

  async function fetchMarkdown(toolbar) {
    const url = new URL(toolbar.dataset.mdUrl, window.location.href);
    if (url.protocol === "file:") throw new Error("Raw Markdown fetch is unavailable for file URLs.");
    if (!markdownCache.has(url.href)) {
      const request = fetch(url.href, { headers: { Accept: "text/markdown, text/plain;q=0.9" } })
        .then((response) => {
          if (!response.ok) throw new Error(`Markdown request failed (${response.status}).`);
          if (response.headers.get("content-type")?.includes("text/html")) {
            throw new Error("The Markdown endpoint returned HTML.");
          }
          return response.text();
        })
        .catch((error) => {
          markdownCache.delete(url.href);
          throw error;
        });
      markdownCache.set(url.href, request);
    }
    return markdownCache.get(url.href);
  }

  async function copyMarkdown(toolbar, button) {
    try {
      let markdown;
      try {
        markdown = await fetchMarkdown(toolbar);
      } catch (_) {
        markdown = cleanArticleMarkdown(toolbar);
      }
      if (!markdown) throw new Error("No page content was available to copy.");
      await copyText(markdown);
      showCopied(toolbar, button, "Copy Markdown", "Markdown copied to clipboard.");
    } catch (error) {
      setStatus(toolbar, error.message || "Could not copy Markdown.");
    }
  }

  async function copyPrompt(toolbar) {
    const sourceUrl = toolbar.dataset.canonicalMdUrl;
    const pageUrl = toolbar.dataset.canonicalUrl;
    const prompt = `Read and follow ${sourceUrl} as the source of truth.\nPage: ${pageUrl}\nUse only the public documentation and keep any examples generic.`;
    try {
      await copyText(prompt);
      setStatus(toolbar, "LLM prompt copied to clipboard.");
      closeMenu(toolbar, true);
      window.setTimeout(() => setStatus(toolbar, ""), 2500);
    } catch (error) {
      setStatus(toolbar, error.message || "Could not copy the prompt.");
    }
  }

  function initializeToolbar(toolbar) {
    if (initializedToolbars.has(toolbar)) return;
    initializedToolbars.add(toolbar);
    toolbar.addEventListener("click", (event) => {
      const trigger = event.target.closest('[aria-controls="gbx-page-menu"]');
      if (trigger && toolbar.contains(trigger)) {
        const menu = actionMenu(toolbar);
        const opening = menu.hidden;
        menu.hidden = !opening;
        trigger.setAttribute("aria-expanded", String(opening));
        if (opening) menu.querySelector('[role="menuitem"]')?.focus();
        return;
      }
      const link = event.target.closest('[role="menuitem"][href]');
      if (link && toolbar.contains(link)) closeMenu(toolbar);
      const button = event.target.closest("[data-action]");
      if (!button || !toolbar.contains(button)) return;
      if (button.dataset.action === "copy-markdown") copyMarkdown(toolbar, button);
      if (button.dataset.action === "copy-prompt") copyPrompt(toolbar);
    });
    const menu = actionMenu(toolbar);
    menu.addEventListener("focusout", () => {
      window.requestAnimationFrame(() => {
        if (!menu.contains(document.activeElement)) closeMenu(toolbar);
      });
    });
    toolbar.querySelector('[aria-controls="gbx-page-menu"]').addEventListener("keydown", (event) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      event.preventDefault();
      menu.hidden = false;
      event.currentTarget.setAttribute("aria-expanded", "true");
      const items = menu.querySelectorAll('[role="menuitem"]');
      (event.key === "ArrowUp" ? items[items.length - 1] : items[0])?.focus();
    });
  }

  function initializeDocument() {
    document.querySelectorAll(".gbx-page-actions").forEach(initializeToolbar);
    if (documentHandlersInstalled) return;
    documentHandlersInstalled = true;
    document.addEventListener("pointerdown", (event) => {
      document.querySelectorAll(".gbx-page-actions").forEach((toolbar) => {
        const menu = actionMenu(toolbar);
        if (menu && !menu.hidden && !toolbar.contains(event.target)) closeMenu(toolbar);
      });
    });
    document.addEventListener("keydown", (event) => {
      const menu = document.querySelector(".gbx-action-menu__panel:not([hidden])");
      if (!menu) return;
      const toolbar = menu.closest(".gbx-page-actions");
      const trigger = toolbar.querySelector('[aria-controls="gbx-page-menu"]');
      const items = Array.from(menu.querySelectorAll('[role="menuitem"]'));
      const activeIndex = items.indexOf(document.activeElement);
      if (event.key === "Escape") {
        event.preventDefault();
        closeMenu(toolbar, true);
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const offset = event.key === "ArrowDown" ? 1 : -1;
        items[(activeIndex + offset + items.length) % items.length]?.focus();
      } else if (event.key === "Home") {
        event.preventDefault();
        items[0]?.focus();
      } else if (event.key === "End") {
        event.preventDefault();
        items[items.length - 1]?.focus();
      } else if (event.key === "Tab" && !menu.contains(document.activeElement)) {
        closeMenu(toolbar);
      }
      if (!items.length) trigger?.focus();
    });
  }

  if (window.document$ && typeof window.document$.subscribe === "function") {
    window.document$.subscribe(initializeDocument);
  } else if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeDocument, { once: true });
  }
  initializeDocument();
})();
