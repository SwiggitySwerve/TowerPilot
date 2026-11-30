// Wiki drawer panel: renders into aside#wikiDrawer (its hidden attribute follows wikiOpen) and loads whatever
// store.openWiki asked for. Wiki text comes from an external site: it is only ever rendered as text nodes.
import { render } from "preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { effect, untracked } from "@preact/signals";
import { html } from "../ui.js";
import { getJson } from "../api.js";
import { wikiOpen, wikiRequest, closeWiki } from "../store.js";

export const enabled = true;

const CATEGORIES = [
  ["", "All"],
  ["card", "Cards"],
  ["module", "Modules"],
  ["uw", "UWs"],
  ["enemy", "Enemies"],
  ["tier", "Tiers"],
];

// An external link is followed only when it is an http(s) URL.
function safeUrl(url) {
  try {
    const parsed = new URL(String(url), "http://invalid.local");
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? String(url) : "#";
  } catch (_) {
    return "#";
  }
}

function metaText(data) {
  const bits = [];
  if (data.category) bits.push(String(data.category).toUpperCase());
  if (Array.isArray(data.aliases) && data.aliases.length > 0) bits.push(data.aliases.join(" / "));
  if (data.page_title && data.page_title !== data.name) bits.push(`Page: ${data.page_title}`);
  if (data.revid) bits.push(`rev ${data.revid}`);
  return bits.join(" · ");
}

// renderWikiContent: "## x" headings, "a | b" rows, anything else a plain line.
function WikiContent({ text }) {
  if (!text) return html`<div class="ledger-empty">No text excerpt available.</div>`;
  const lines = [];
  for (const line of String(text).split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("## ")) lines.push(html`<div class="wiki-heading">${trimmed.slice(3)}</div>`);
    else if (trimmed.includes(" | ")) lines.push(html`<div class="wiki-row">${trimmed}</div>`);
    else lines.push(html`<div>${trimmed}</div>`);
  }
  return lines;
}

function SearchResults({ results, q }) {
  if (results === null) return null;
  if (results.length === 0) {
    return html`<span class="ledger-empty">${q ? `Press Enter to search Fandom for "${q}".` : "Type to search the game index."}</span>`;
  }
  return results.slice(0, 18).map(
    (item) => html`<button type="button" class="wiki-chip" onClick=${item.onPick}>${item.name}<span class="chip-detail">${item.category}</span></button>`,
  );
}

function Wiki({ root }) {
  const inputRef = useRef(null);
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState({ results: null, q: "" });
  // entry: null (article hidden) | { phase: "loading" | "loaded" | "error", query, data?, message? }
  const [entry, setEntry] = useState(null);
  const live = useRef({ category: "", activeQuery: "", searchSeq: 0, entrySeq: 0, seenRequest: 0 });

  async function searchIndex(q, cat) {
    const token = (live.current.searchSeq += 1);
    const params = new URLSearchParams({ mode: "search", q: q || "" });
    if (cat) params.set("category", cat);
    try {
      const data = await getJson(`/api/wiki?${params.toString()}`);
      if (token !== live.current.searchSeq) return;
      const list = Array.isArray(data.results) ? data.results : [];
      setSearch({ results: list.slice(0, 18).map((item) => ({ ...item, onPick: () => loadEntry(item.slug) })), q });
    } catch (_) {
      // ignore, like the legacy drawer: the previous list stays
    }
  }

  async function loadEntry(query, refresh = false) {
    if (!query) return;
    live.current.activeQuery = query;
    const token = (live.current.entrySeq += 1);
    setEntry({ phase: "loading", query });
    const params = new URLSearchParams({ q: query });
    if (refresh) params.set("refresh", "1");
    try {
      const data = await getJson(`/api/wiki?${params.toString()}`);
      if (token !== live.current.entrySeq) return;
      setEntry({ phase: "loaded", query, data });
    } catch (err) {
      if (token !== live.current.entrySeq) return;
      setEntry({ phase: "error", query, message: (err && err.message) || "Failed to load wiki" });
    }
  }

  // loadWikiRequest: a new store.openWiki request fills the drawer.
  function loadRequest(query) {
    const input = inputRef.current;
    if (query) {
      const text = String(query);
      const displayQ = text.includes(":") ? text.split(":").slice(1).join(":").replace(/_/g, " ") : text;
      input.value = displayQ;
      searchIndex(displayQ, live.current.category);
      loadEntry(query);
    } else {
      searchIndex(input.value.trim(), live.current.category);
      input.focus();
    }
  }

  // Show/hide the drawer first, then fill it (focus needs it shown).
  useEffect(
    () =>
      effect(() => {
        const open = wikiOpen.value;
        const request = wikiRequest.value;
        untracked(() => {
          root.hidden = !open;
          if (request && request.seq !== live.current.seenRequest) {
            live.current.seenRequest = request.seq;
            loadRequest(request.query);
          }
        });
      }),
    [],
  );

  const pickCategory = (cat) => {
    live.current.category = cat;
    setCategory(cat);
    searchIndex(inputRef.current.value.trim(), cat);
  };
  const onKeyDown = (e) => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const q = inputRef.current.value.trim();
    if (q) loadEntry(q);
  };

  const phase = entry ? entry.phase : "idle";
  const data = phase === "loaded" ? entry.data : null;
  const errorText = phase === "error" ? entry.message : data && data.error ? data.error : "";
  const pillTone = data && data.cached ? "cyan" : "green";
  return html`
    <div class="card-header">
      <div class="header-left">
        <span class="title">Wiki</span>
        <span id="wikiCachePill" class=${"pill" + (data && data.fetched_at ? " " + pillTone : "")} hidden=${!(data && data.fetched_at)}>${data && data.fetched_at ? html`<span class="dot"></span>${data.cached ? "Cached" : "Live"}` : null}</span>
      </div>
      <div class="sidebar-header-actions">
        <button id="wikiRefreshBtn" class="mini-btn" type="button" hidden=${!data} onClick=${() => live.current.activeQuery && loadEntry(live.current.activeQuery, true)}>Refresh</button>
        <a id="wikiExternalLink" class="mini-btn" href=${data && data.url ? safeUrl(data.url) : "#"} target="_blank" rel="noopener noreferrer" hidden=${!(data && data.url)}>Fandom ↗</a>
        <button id="closeWikiBtn" class="icon-btn" type="button" title="Close Wiki" onClick=${closeWiki}>×</button>
      </div>
    </div>

    <div class="wiki-search-bar">
      <input id="wikiSearchInput" ref=${inputRef} class="compact-input text" type="search" placeholder="Search cards, modules, UWs, enemies, tiers..." autocomplete="off" onInput=${() => searchIndex(inputRef.current.value.trim(), live.current.category)} onKeyDown=${onKeyDown} />
      <div id="wikiCats" class="wiki-cats" role="group" aria-label="Category filter">
        ${CATEGORIES.map(([cat, label]) => html`<button type="button" data-cat=${cat} class=${category === cat ? "active" : null} onClick=${() => pickCategory(cat)}>${label}</button>`)}
      </div>
    </div>

    <div class="wiki-drawer-body">
      <div id="wikiResults" class="wiki-results"><${SearchResults} results=${search.results} q=${search.q} /></div>
      <article id="wikiArticle" class="wiki-article" hidden=${phase === "idle"}>
        <div class="wiki-article-head">
          <h2 id="wikiTitle">${phase === "loading" ? "Loading..." : phase === "error" ? entry.query : data ? data.name || entry.query : ""}</h2>
          <div id="wikiMeta" class="wiki-meta">${data ? metaText(data) : ""}</div>
        </div>
        <div id="wikiError" class="alert-banner amber" hidden=${!errorText}>${errorText}</div>
        <div id="wikiContent" class="wiki-content">${data ? html`<${WikiContent} text=${data.excerpt || ""} />` : null}</div>
      </article>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Wiki} root=${el} />`, el);
}
