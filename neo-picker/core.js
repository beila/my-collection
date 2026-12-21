const NeoPickerCore = (() => {
  function selectItem(items, currentId, initial, randomValue) {
    if (!Array.isArray(items) || items.length === 0) {
      throw new Error("Neo empty.");
    }
    if (initial || items.length === 1) {
      return items[0];
    }
    const alternatives = items.filter((item) => String(item.id) !== String(currentId));
    const candidates = alternatives.length ? alternatives : items;
    const index = Math.min(
      candidates.length - 1,
      Math.floor(randomValue * candidates.length),
    );
    return candidates[index];
  }

  function rssPath(user, folderId) {
    if (!user?.id || !user?.rss_key) {
      throw new Error("Sign in to Instapaper before opening Neo Picker.");
    }
    return [
      "",
      "rss",
      "folder",
      encodeURIComponent(folderId),
      encodeURIComponent(user.id),
      encodeURIComponent(user.rss_key),
    ].join("/");
  }

  function pageUrl(path, currentUrl) {
    return new URL(path, currentUrl).href;
  }

  function normalizedUrl(value) {
    let url;
    try {
      url = new URL(value, "https://www.instapaper.com");
    } catch {
      return value;
    }
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) {
      return value;
    }
    url.hostname = url.hostname.toLowerCase().replace(/^www\./, "");
    url.pathname = url.pathname.replace(/\/+$/, "");
    if (["youtube.com", "m.youtube.com", "youtu.be"].includes(url.host)) {
      const parts = url.pathname.split("/");
      let video;
      if (url.host === "youtu.be") {
        video = parts[1];
      } else if (url.pathname === "/watch") {
        video = url.searchParams.get("v");
      } else if (["embed", "live", "shorts", "v"].includes(parts[1])) {
        video = parts[2];
      }
      url.searchParams.delete("si");
      if (video && /^[\w-]{11}$/.test(video)) {
        url.searchParams.delete("v");
        url.pathname = "/watch";
        url.search = `v=${video}${url.search ? "&" + url.search.slice(1) : ""}`;
        url.host = "youtube.com";
      } else if (url.host !== "youtu.be") {
        url.host = "youtube.com";
        try {
          const handle = decodeURIComponent(parts[1]);
          if (/^@[^\s\x00-\x1f\x7f/?#%\\]+$/u.test(handle)) {
            parts[1] = handle.replace(/[A-Z]/g, (letter) => letter.toLowerCase());
            url.pathname = parts.join("/");
          }
        } catch {
          // Keep the stored path if the handle has invalid escapes.
        }
      }
      url.protocol = "https:";
    } else {
      url.hash = "";
    }
    return url.href;
  }

  function rssBookmarkId(guid, url) {
    if (guid === url) return "";
    if (/^\d+$/.test(guid)) return guid;
    return guid.match(
      /^(?:https?:\/\/(?:www\.)?instapaper\.com)?\/read\/(\d+)(?:\/content)?\/?$/i,
    )?.[1] || "";
  }

  function matchItems(rssItems, profileItems, hasNext = false) {
    const key = hasNext ? (url) => url : normalizedUrl;
    const byId = new Map();
    const byUrl = new Map();
    for (const row of profileItems) {
      const id = String(row.id);
      if (!row.id || !row.url || byId.has(id)) continue;
      byId.set(id, row);
      const url = key(row.url);
      if (!byUrl.has(url)) byUrl.set(url, []);
      byUrl.get(url).push(row);
    }
    const pairs = [];
    for (const [index, item] of rssItems.entries()) {
      const rows = item.id
        ? [byId.get(String(item.id))]
        : byUrl.get(key(item.url)) || [];
      const saved = Date.parse(item.published) / 1000;
      for (const row of rows) {
        if (!row) continue;
        const exact = item.url === row.url;
        const time = saved === row.time;
        const title = Boolean(item.title) && item.title === (row.title || row.url);
        const agrees = exact && (time || !Number.isFinite(saved)) && (title || !item.title);
        // A later page can supply a stronger match.
        if (!hasNext || item.id || agrees) {
          pairs.push({index, row, id: Boolean(item.id), exact, time, title});
        }
      }
    }
    // Equal candidates retain feed order and then folder order.
    pairs.sort((a, b) =>
      b.id - a.id || b.exact - a.exact || b.time - a.time || b.title - a.title
    );
    const selected = new Map();
    for (const {index, row} of pairs) {
      if (!selected.has(index) && byId.has(String(row.id))) {
        selected.set(index, row);
        byId.delete(String(row.id));
      }
    }
    if (hasNext && selected.size < rssItems.length) return null;
    return rssItems.map((item, index) => {
      const row = selected.get(index);
      if (!row) throw new Error(`Neo RSS item has no profile match: ${item.title}`);
      return {
        ...row,
        title: item.title || row.title,
        description: item.description || row.description || "",
        published: item.published || "",
      };
    });
  }

  function youtubeSource(value) {
    const url = new URL(value, "https://www.instapaper.com");
    const host = url.hostname.toLowerCase().replace(/^www\./, "");
    if (host === "youtu.be") {
      return "oembed";
    }
    if (host !== "youtube.com") {
      return null;
    }
    const parts = url.pathname.split("/").filter(Boolean);
    if (
      (parts.length === 1 && parts[0].startsWith("@"))
      || (parts.length === 2 && ["channel", "c", "user"].includes(parts[0]))
    ) {
      return "channel";
    }
    if (
      url.pathname === "/watch"
      || url.pathname === "/playlist"
      || ["embed", "live", "shorts", "v"].includes(parts[0])
    ) {
      return "oembed";
    }
    return null;
  }

  function canonicalChannelUrl(value) {
    const url = new URL(value, "https://youtube.com");
    if (youtubeSource(url.href) !== "channel") {
      return null;
    }
    return `https://youtube.com${url.pathname.replace(/\/+$/, "")}`;
  }

  function channelFromOembed(metadata) {
    const url = canonicalChannelUrl(metadata?.author_url || "");
    if (!url) {
      throw new Error("YouTube did not return a channel URL.");
    }
    return {
      url,
      title: metadata.author_name || "",
      thumbnail: metadata.thumbnail_url || "",
    };
  }

  function createBookmarkBody(url) {
    return {url};
  }

  function bookmarkAction(bookmarkId, action, folderId) {
    const value = {bookmark_id: bookmarkId, action};
    if (folderId !== undefined) {
      value.folder_id = folderId;
    }
    return value;
  }

  return {
    bookmarkAction,
    canonicalChannelUrl,
    channelFromOembed,
    createBookmarkBody,
    matchItems,
    normalizedUrl,
    pageUrl,
    rssPath,
    rssBookmarkId,
    selectItem,
    youtubeSource,
  };
})();

if (typeof module !== "undefined") {
  module.exports = NeoPickerCore;
}
