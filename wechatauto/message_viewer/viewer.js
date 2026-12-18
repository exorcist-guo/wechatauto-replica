"use strict";

const byId = (id) => document.getElementById(id);
const chats = byId("chat-list");
const form = byId("filters");
const notice = byId("notice");
const list = byId("message-list");
const more = byId("more-area");
const state = { chats: [], selected: null, filters: {}, cursor: null, request: null };
const dateTime = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

const sameChat = (left, right) => left && right &&
  left.account === right.account && left.chat_username === right.chat_username;
const displayName = (chat) => chat.chat_username === "filehelper"
  ? "文件传输助手" : chat.display_name || chat.chat_username;
const formatDate = (seconds) => dateTime.format(new Date(seconds * 1000));

function element(tag, className, text) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  if (text !== undefined) result.textContent = text;
  return result;
}

function showNotice(message) {
  notice.textContent = message;
  notice.hidden = !message;
}

function renderChats() {
  const keyword = byId("chat-search").value.trim().toLowerCase();
  const visible = state.chats.filter((chat) =>
    [displayName(chat), chat.chat_username, chat.account].some((name) => name.toLowerCase().includes(keyword))
  );
  byId("chat-count").textContent = state.chats.length;
  chats.replaceChildren();
  if (!visible.length) {
    chats.append(element("li", "sidebar-empty", keyword ? "没有匹配的会话" : "采集库暂无会话"));
    return;
  }
  const multiAccount = new Set(state.chats.map((chat) => chat.account)).size > 1;
  for (const chat of visible) {
    const item = element("li");
    const button = element("button", "chat-button");
    button.type = "button";
    button.setAttribute("aria-current", sameChat(chat, state.selected) ? "true" : "false");
    const avatar = element("span", "avatar", Array.from(displayName(chat))[0]);
    avatar.setAttribute("aria-hidden", "true");
    const label = element("span", "chat-label");
    label.append(element("strong", null, displayName(chat)));
    const detail = multiAccount ? chat.account : chat.chat_username === "filehelper"
      ? "filehelper" : chat.chat_username.endsWith("@chatroom") ? "群聊" : "联系人";
    label.append(element("small", null, detail));
    button.append(avatar, label, element("span", "chat-total", chat.message_count));
    button.addEventListener("click", () => {
      if (sameChat(chat, state.selected)) return;
      state.selected = chat;
      chats.querySelector('[aria-current="true"]')?.setAttribute("aria-current", "false");
      button.setAttribute("aria-current", "true");
      updateHeading();
      loadMessages();
    });
    item.append(button);
    chats.append(item);
  }
}

function updateHeading() {
  const chat = state.selected;
  byId("chat-name").textContent = chat ? displayName(chat) : "聊天记录";
  const groupId = chat?.chat_username.endsWith("@chatroom") ? chat.chat_username : "";
  byId("chat-group-id").textContent = groupId;
  byId("chat-group").hidden = !groupId;
  byId("chat-meta").textContent = chat?.last_success_at
    ? "最近同步 " + formatDate(chat.last_success_at)
    : chat ? "暂无同步时间" : "请选择会话";
  const total = byId("message-count");
  total.hidden = !chat;
  total.textContent = chat ? "已采集 " + chat.message_count + " 条" : "";
}

async function getJson(url, signal, method = "GET") {
  const response = await fetch(url, { signal, method });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "暂时无法读取数据");
  return payload;
}

function renderAttachments(container, msg) {
  container.replaceChildren();
  if (msg.image_url) {
    const image = element("img", "message-image");
    image.src = msg.image_url;
    image.alt = "图片，本地 ID " + msg.id;
    image.loading = "lazy";
    container.append(image);
    return;
  }
  for (const file of msg.attachments || []) {
    const tag = { "audio/wav": "audio", "video/mp4": "video" }[file.mime];
    if (tag && (msg.media_kind === "voice" || msg.media_kind === "video")) {
      const player = element(tag, "message-player");
      player.controls = true;
      player.preload = "metadata";
      player.src = file.url;
      container.append(player);
    }
    const download = element("a", "message-download", "下载 " + file.name);
    download.href = file.url;
    download.download = file.name;
    container.append(download);
  }
  if (msg.attachments?.length && msg.media_kind !== "forward") return;
  const button = element("button", null, msg.media_kind === "forward" ? "保存转发附件" : "保存到本机");
  button.type = "button";
  const status = element("span", "attachment-status", "");
  status.setAttribute("role", "status");
  container.append(button, status);
  button.addEventListener("click", async () => {
    button.disabled = true;
    status.textContent = "正在保存…";
    try {
      const result = await getJson("/api/media/" + msg.id, undefined, "POST");
      Object.assign(msg, result);
      renderAttachments(container, msg);
      if (result.missing) {
        container.querySelector(".attachment-status").textContent =
          `${result.missing} 个附件尚无可用的本机缓存`;
      }
    } catch (error) {
      status.textContent = error.message;
      button.disabled = false;
    }
  });
}

function renderMessages(rows) {
  const result = document.createDocumentFragment();
  for (const msg of rows) {
    const item = byId("message-template").content.cloneNode(true);
    const system = msg.message_type === "系统消息";
    const sender = system ? "系统通知" : msg.sender_name || msg.sender_username || "未知发送者";
    item.querySelector(".avatar").textContent = Array.from(sender)[0];
    item.querySelector("strong").textContent = sender;
    if (!system && msg.sender_username && msg.sender_username !== sender) {
      const senderId = item.querySelector(".sender-id");
      senderId.textContent = "微信 ID " + msg.sender_username;
      senderId.hidden = false;
    }
    const type = item.querySelector(".message-type");
    type.textContent = msg.label || msg.message_type;
    type.hidden = system;
    item.querySelector(".message-id").textContent = "本地 ID " + msg.id;
    const time = item.querySelector("time");
    time.textContent = formatDate(msg.create_time);
    time.dateTime = new Date(msg.create_time * 1000).toISOString();
    const content = item.querySelector(".message-content");
    if (msg.media_kind !== "image" && (msg.content || !msg.media_kind)) {
      content.append(element("p", "message-text", msg.content || "[无正文]"));
    }
    if (msg.description) content.append(element("p", "message-description", msg.description));
    if (msg.quote) content.append(element("blockquote", "message-quote", msg.quote));
    if (msg.link_url) {
      const link = element("a", "message-download", "打开链接");
      link.href = msg.link_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      content.append(link);
    }
    if (msg.media_kind) {
      const attachments = element("div", "message-attachments");
      renderAttachments(attachments, msg);
      content.append(attachments);
    }
    result.append(item);
  }
  list.append(result);
}

async function loadMessages(append = false) {
  state.request?.abort();
  if (!append) {
    state.cursor = null;
    list.replaceChildren();
    more.hidden = true;
  }
  if (!state.selected) {
    showNotice("还没有可查看的采集会话");
    return;
  }
  const request = new AbortController();
  state.request = request;
  const { account, chat_username: chat } = state.selected;
  const params = new URLSearchParams({ account, chat, ...state.filters });
  if (append) params.set("cursor", state.cursor);
  byId("load-more").disabled = true;
  showNotice(append ? "" : "正在读取消息…");
  try {
    const result = await getJson("/api/messages?" + params, request.signal);
    if (state.request !== request) return;
    state.cursor = result.next_cursor;
    renderMessages(result.messages);
    more.hidden = !state.cursor;
    showNotice(list.children.length ? "" : Object.keys(state.filters).length
      ? "没有符合筛选条件的消息" : "这个会话还没有已采集的消息");
  } catch (error) {
    if (error.name !== "AbortError") showNotice(error.message);
  } finally {
    if (state.request === request) byId("load-more").disabled = false;
  }
}

async function refresh() {
  const button = byId("refresh");
  const status = byId("database-status");
  button.disabled = true;
  try {
    const result = await getJson("/api/chats");
    state.chats = result.chats;
    state.selected = state.chats.find((chat) => sameChat(chat, state.selected)) || state.chats[0] || null;
    status.textContent = "采集库已连接";
    status.dataset.state = "ready";
    renderChats();
    updateHeading();
    await loadMessages();
  } catch (error) {
    status.textContent = "采集库不可用";
    status.dataset.state = "error";
    showNotice(error.message);
  } finally {
    button.disabled = false;
  }
}

function dateBoundary(value, exclusive) {
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(0);
  date.setFullYear(year, month - 1, day + Number(exclusive));
  date.setHours(0, 0, 0, 0);
  return date.getTime() / 1000;
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const { q, start, end } = Object.fromEntries(new FormData(form));
  if (start && end && start > end) {
    showNotice("起始日期不能晚于结束日期");
    return;
  }
  state.filters = {};
  if (q.trim()) state.filters.q = q.trim();
  if (start) state.filters.start = dateBoundary(start, false);
  if (end) state.filters.end = dateBoundary(end, true);
  loadMessages();
});

byId("reset").addEventListener("click", () => {
  form.reset();
  state.filters = {};
  loadMessages();
});
byId("chat-search").addEventListener("input", renderChats);
byId("refresh").addEventListener("click", refresh);
byId("load-more").addEventListener("click", () => loadMessages(true));
refresh();
