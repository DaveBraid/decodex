"use strict";

const IMAGE_EXT = /\.(?:png|jpe?g|webp|gif|svg|bmp|avif)$/i;
const VIDEO_EXT = /\.(?:mp4|mov|webm|m4v)$/i;
const BARE_FILE = /\.(?:3mf|pdf|py|csv|zip|txt|json|md|stl|tsv|tar|gz|ipynb)$/i;
const PATH_MENTION = /(?<![\p{L}\p{N}_(<])file:\/[^\s<>"'`]+|(?<![\p{L}\p{N}_(<:\/%?=&])\/(?!\/)[\p{L}\p{N}_./%+@~,-]+(?:#L\d+(?:-L?\d+)?)?/giu;

function localMediaPath(url) {
  return Boolean(url && !url.startsWith("#") && !url.startsWith("//") &&
    (/^file:(?:\/(?!\/)|\/\/(?:localhost)?\/)/i.test(url) ||
      !/^[a-z][a-z0-9+.-]*:/i.test(url)));
}

function mediaName(path) {
  const withoutLine = /^file:/i.test(path) ? path.split("#")[0] : path.replace(/#L\d+(?:-L?\d+)?$/i, "");
  const name = (withoutLine.startsWith("inline:") ? "图片附件" + withoutLine.slice(withoutLine.lastIndexOf(".")) :
    withoutLine.split("/").at(-1)) || "文件";
  try {
    return decodeURIComponent(name);
  } catch {
    return name;
  }
}

function mediaMention(path) {
  if (!localMediaPath(path)) return false;
  const name = mediaName(path);
  return /^file:/i.test(path) || IMAGE_EXT.test(name) || VIDEO_EXT.test(name) || BARE_FILE.test(name);
}

function mediaMarkup(path, label, image = false, error = "") {
  const name = path ? mediaName(path) : "图片附件";
  const kind = image || IMAGE_EXT.test(name) ? "image" : VIDEO_EXT.test(name) ? "video" : "file";
  const title = label || name;
  if (error) return `<span class="media-card media-unavailable">${glyph("image")}<span>${escape(error)}</span></span>`;
  const attrs = `data-media="${escape(path)}" data-kind="${kind}" data-label="${escape(title)}"`;
  if (kind === "file") {
    return `<button type="button" class="media-file" ${attrs} title="${escape(path)}" aria-label="${escape("下载 " + title)}">
      ${glyph("file")}<span>${escape(title)}</span>${glyph("download")}</button>`;
  }
  return `<span class="media-card media-${kind}" ${attrs}>
    ${glyph(kind)}<span class="media-card-info"><span class="media-name" title="${escape(name)}">${escape(name)}</span>
    <span class="media-detail">${kind === "image" ? "图片" : "视频"}</span></span></span>`;
}

function useThreadMedia(markdown) {
  // 链接先经过 Markdown 语法解析，最终只生成由面板控制的控件。
  markdown.validateLink = (url) => /^(https?:|mailto:)/i.test(url) || url.startsWith("#") || localMediaPath(url);
  markdown.core.ruler.after("inline", "thread_media", (state) => {
    const slot = (path, label, image = false) => {
      const token = new state.Token("thread_media", "", 0);
      token.meta = [path, label, image];
      return token;
    };
    for (const block of state.tokens) {
      if (!block.children) continue;
      const output = [];
      for (let i = 0; i < block.children.length; i++) {
        const token = block.children[i];
        if (token.type === "link_open") {
          const tail = block.children.findIndex((next, j) => j > i && next.type === "link_close");
          if (tail > i) {
            const parts = block.children.slice(i + 1, tail);
            const path = token.attrGet("href");
            if (localMediaPath(path)) {
              output.push(slot(path, parts.map((part) => part.content).join("")));
            } else {
              output.push(token, ...parts, block.children[tail]);
            }
            i = tail;
            continue;
          }
        }
        if (token.type === "image" && localMediaPath(token.attrGet("src"))) {
          output.push(slot(token.attrGet("src"), token.content, true));
        } else if (token.type === "code_inline" && /^(file:|\.?\/)/i.test(token.content) && mediaMention(token.content)) {
          output.push(slot(token.content, ""));
        } else if (token.type === "text" && token.content.includes("/")) {
          let start = 0;
          const textToken = (text) => {
            if (!text) return;
            const part = new state.Token("text", "", 0);
            part.content = text;
            output.push(part);
          };
          for (const match of token.content.matchAll(PATH_MENTION)) {
            const path = match[0].replace(/[.,;!?)。，；！）]+$/, "");
            if (!mediaMention(path)) continue;
            textToken(token.content.slice(start, match.index));
            output.push(slot(path, ""));
            start = match.index + path.length;
          }
          textToken(token.content.slice(start));
        } else {
          output.push(token);
        }
      }
      block.children = output;
    }
  });
  markdown.renderer.rules.thread_media = (tokens, i) => mediaMarkup(...tokens[i].meta);
  // HTTP 图片按文字显示，防止打开会话便向第三方发请求。
  markdown.renderer.rules.image = (tokens, i) => escape(tokens[i].content || "图片");
}

class ThreadMediaView {
  constructor(root, request, onLayout) {
    this.root = root;
    this.request = request;
    this.onLayout = onLayout;
    this.slots = new Map();
    this.pending = new Set();
    this.active = 0;
    this.preview = document.getElementById("mediaLightbox");
    this.visual = document.getElementById("mediaFullImage");
    this.previewImage = null;
    this.zoom = 1;
    this.visible = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        const entry = this.slots.get(target);
        if (!isIntersecting) this.pending.delete(entry);
        else if (entry) this.pending.add(entry);
      }
      this.drain();
    }, { root });
    root.addEventListener("click", (event) => this.click(event));
    this.preview.addEventListener("click", (event) => {
      const action = event.target.closest("[data-lightbox]")?.dataset.lightbox;
      if (event.target === this.preview || action === "close") this.preview.close();
      if (action === "zoom-in" || action === "zoom-out") this.setZoom(this.zoom + (action === "zoom-in" ? .5 : -.5));
      if (action === "download" && this.previewImage) void this.download(this.previewImage);
    });
    this.preview.addEventListener("close", async () => {
      // 退场仍需显示原图，等待内容层淡出后再清理。
      if (this.preview.open) return;
      this.previewImage = null;
      await Promise.allSettled(this.preview.getAnimations().map((animation) => animation.finished));
      if (!this.preview.open) this.visual.removeAttribute("src");
    });
  }

  hydrate(row) {
    for (const [node, entry] of this.slots) {
      if (this.root.contains(node) && entry.host === row?.host && entry.id === row?.id) continue;
      this.visible.unobserve(node);
      this.pending.delete(entry);
      entry.cancel.abort();
      if (this.previewImage === entry) this.preview.close();
      if (entry.url) URL.revokeObjectURL(entry.url);
      this.slots.delete(node);
    }
    if (!row) return;
    for (const node of this.root.querySelectorAll("[data-media]")) {
      if (this.slots.has(node)) continue;
      const { media: path, kind, label } = node.dataset;
      const entry = { node, host: row.host, id: row.id, path, kind, label, cancel: new AbortController() };
      this.slots.set(node, entry);
      if (kind === "image" || (kind === "video" && row.host === "local")) {
        this.visible.observe(node);
      } else if (kind === "video") {
        this.card(entry, "点击加载播放");
      }
    }
  }

  drain() {
    for (const entry of this.pending) {
      if (this.active >= 2) break;
      this.pending.delete(entry);
      this.visible.unobserve(entry.node);
      if (!entry.node.isConnected) continue;
      this.active++;
      void this.load(entry).finally(() => {
        this.active--;
        this.drain();
      });
    }
  }

  card(entry, action = "", error = "", loading = false) {
    const { node, path, kind, host } = entry;
    const name = mediaName(path);
    node.classList.toggle("media-unavailable", Boolean(error));
    node.toggleAttribute("data-loading", loading);
    node.innerHTML = `${glyph(kind)}<span class="media-card-info">
      <span class="media-name" title="${escape(name)}">${escape(name)}</span>
      <span class="media-detail" aria-live="polite">${escape(error || host)}</span></span>
      ${action ? `<button type="button" data-media-action="load" ${loading ? "disabled" : ""}>${action}</button>` : ""}`;
  }

  async prepare(entry, download = false) {
    const response = await this.request("/api/media/prepare", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ host: entry.host, id: entry.id, path: entry.path, download }),
      signal: AbortSignal.any([entry.cancel.signal, AbortSignal.timeout(80_000)]),
    });
    const data = await response.json();
    if (!response.ok || !/^\/api\/media\/content\?t=[a-zA-Z0-9_-]+$/.test(data.url)) {
      throw new Error(data.error || "暂时无法读取文件");
    }
    return data;
  }

  async load(entry) {
    if (entry.loading || entry.cancel.signal.aborted) return;
    entry.loading = true;
    this.card(entry, "正在读取…", "", true);
    try {
      const data = await this.prepare(entry);
      if (entry.cancel.signal.aborted) return;
      if (entry.kind === "image") {
        const response = await this.request(data.url, {
          signal: AbortSignal.any([entry.cancel.signal, AbortSignal.timeout(25_000)]),
        });
        if (!response.ok || !response.headers.get("Content-Type")?.startsWith("image/")) {
          throw new Error("图像暂不可预览");
        }
        const blob = await response.blob();
        if (!entry.cancel.signal.aborted) this.showImage(entry, blob);
      } else {
        this.showVideo(entry, data);
      }
    } catch (error) {
      if (!entry.cancel.signal.aborted) this.card(entry, "重试", this.errorText(error));
    } finally {
      entry.loading = false;
    }
  }

  errorText(error) {
    return error.name === "TimeoutError" || error instanceof TypeError ? "读取超时或连接已断开" : error.message;
  }

  showImage(entry, blob) {
    if (entry.url) URL.revokeObjectURL(entry.url);
    entry.url = URL.createObjectURL(blob);
    const image = new Image();
    image.alt = entry.label;
    image.decoding = "async";
    // 进入视口后才取 Blob，避免浏览器再次推迟已经取到的图片。
    const button = document.createElement("button");
    button.type = "button";
    button.className = "media-thumb";
    button.dataset.mediaAction = "lightbox";
    button.setAttribute("aria-label", "查看大图 " + entry.label);
    image.addEventListener("load", () => {
      entry.node.removeAttribute("data-loading");
      image.classList.add("is-loaded");
      this.onLayout();
    }, { once: true });
    image.addEventListener("error", () => this.card(entry, "重试", "图像无法显示"), { once: true });
    image.src = entry.url;
    button.append(image);
    entry.node.replaceChildren(button);
  }

  showVideo(entry, data) {
    const video = document.createElement("video");
    video.controls = true;
    video.playsInline = true;
    video.preload = "metadata";
    video.setAttribute("aria-label", entry.label);
    video.addEventListener("loadedmetadata", () => {
      entry.node.removeAttribute("data-loading");
      video.classList.add("is-loaded");
      this.onLayout();
    }, { once: true });
    video.addEventListener("error", () => this.card(entry, "重试", "视频暂不可播放"), { once: true });
    video.src = data.url;
    entry.node.replaceChildren(video);
    this.onLayout();
  }

  click(event) {
    const slot = event.target.closest("[data-media]");
    const entry = this.slots.get(slot);
    if (!entry) return;
    const action = event.target.closest("[data-media-action]")?.dataset.mediaAction;
    if (entry.kind === "file") void this.download(entry);
    else if (action === "load") void this.load(entry);
    else if (action === "lightbox" && entry.url) {
      this.previewImage = entry;
      this.visual.src = entry.url;
      this.visual.alt = entry.label;
      document.getElementById("mediaLightboxTitle").textContent = entry.label;
      this.setZoom(1);
      this.preview.showModal();
      this.preview.querySelector('[data-lightbox="close"]').focus({ preventScroll: true });
    }
  }

  setZoom(value) {
    this.zoom = Math.max(1, Math.min(4, value));
    this.visual.style.setProperty("--media-zoom", this.zoom);
    this.visual.toggleAttribute("data-zoomed", this.zoom > 1);
    document.getElementById("mediaZoomLabel").textContent = Math.round(this.zoom * 100) + "%";
    this.preview.querySelector('[data-lightbox="zoom-in"]').disabled = this.zoom >= 4;
    this.preview.querySelector('[data-lightbox="zoom-out"]').disabled = this.zoom <= 1;
  }

  async download(entry) {
    if (entry.downloading) return;
    entry.downloading = true;
    const button = entry.kind === "file" ? entry.node : this.preview.querySelector('[data-lightbox="download"]');
    button.setAttribute("aria-busy", "true");
    const feedback = document.getElementById(this.preview.open ? "mediaLightboxStatus" : "mediaStatus");
    if (feedback.id === "mediaStatus") feedback.hidden = true;
    else feedback.textContent = "";
    try {
      const data = await this.prepare(entry, true);
      if (entry.cancel.signal.aborted) return;
      const anchor = document.createElement("a");
      if (location.protocol === "plugin:") {
        const url = new URL(data.downloadUrl);
        if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port || url.username || url.password ||
            url.pathname + url.search !== data.url || url.hash) throw new Error("下载地址无效");
        // AGY 2.37 的 Sidecar iframe 禁止下载，交给宿主允许的系统浏览器入口。
        anchor.href = url.href;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        if (navigator.userActivation && !navigator.userActivation.isActive) {
          anchor.textContent = "保存 " + data.name;
          feedback.replaceChildren(anchor);
          feedback.hidden = false;
          anchor.addEventListener("click", () => setTimeout(() => {
            if (feedback.id === "mediaStatus") feedback.hidden = true;
            else anchor.remove();
          }, 0), { once: true });
          return;
        }
      } else {
        anchor.href = data.url;
        anchor.download = data.name;
      }
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
    } catch (error) {
      if (!entry.cancel.signal.aborted) {
        feedback.textContent = this.errorText(error);
        feedback.hidden = false;
      }
    } finally {
      button.removeAttribute("aria-busy");
      entry.downloading = false;
    }
  }
}
