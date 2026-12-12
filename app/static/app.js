"use strict";

const state = {
  sessionId: null,
  baseDigest: null,
  files: [],
  before: null,
  selections: new Map(), // canonical name -> {file, data}
};

const $ = (id) => document.getElementById(id);

function canonical(name) {
  return name.trim().toUpperCase();
}

function shortNameOk(name) {
  const parts = name.split(".");
  if (parts.length > 2) return false;
  const base = parts[0] || "";
  const ext = parts[1] || "";
  return base.length >= 1 && base.length <= 8 && ext.length <= 3;
}

function setStatus(el, text, kind) {
  el.textContent = text;
  el.className = "status" + (kind ? " " + kind : "");
}

async function readFileBytes(file) {
  return new Uint8Array(await file.arrayBuffer());
}

function bytesToBase64(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

async function api(path, options) {
  const response = await fetch(path, options);
  let data = null;
  const type = response.headers.get("content-type") || "";
  if (type.includes("application/json")) {
    data = await response.json();
  }
  if (!response.ok) {
    const error = new Error((data && (data.error || data.code)) || response.statusText);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

// ---------------------------------------------------------------- load image

async function loadImage(file) {
  const status = $("load-status");
  setStatus(status, "正在校验并载入…");
  $("load-btn").disabled = true;
  try {
    const bytes = await readFileBytes(file);
    const body = JSON.stringify({ image_base64: bytesToBase64(bytes) });
    const listing = await api("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
    });
    state.sessionId = listing.session_id;
    state.baseDigest = listing.digest;
    state.files = listing.files;
    state.before = listing.files;
    state.selections.clear();
    setStatus(status, `已载入：${listing.files.length} 个花样，${listing.cluster_count} 个数据簇`, "ok");
    renderDisk(listing);
    renderDropzones();
    $("disk-panel").classList.remove("hidden");
    $("apply-panel").classList.remove("hidden");
    $("compare").classList.add("hidden");
  } catch (error) {
    const data = error.data || {};
    setStatus(status, `拒绝载入：${data.error || error.message}${data.code ? "（" + data.code + "）" : ""}`, "bad");
  } finally {
    $("load-btn").disabled = false;
  }
}

// ---------------------------------------------------------------- render disk

function renderDisk(listing) {
  const badge = $("disk-badge");
  badge.textContent = `${listing.files.length} 个文件`;
  const list = $("file-list");
  list.innerHTML = "";
  const head = document.createElement("div");
  head.className = "file-row head";
  head.innerHTML = "<span>#</span><span>文件名</span><span>长度</span><span>簇链</span><span>首簇</span>";
  list.appendChild(head);
  listing.files.forEach((file, index) => {
    const row = document.createElement("div");
    row.className = "file-row";
    row.dataset.name = canonical(file.name);
    const chain = file.clusters.join(", ") || "—";
    row.innerHTML = `
      <span>${index}</span>
      <span class="name">${escapeHtml(file.name)}</span>
      <span>${file.size}</span>
      <span class="chain">${chain}</span>
      <span>${file.first_cluster || 0}</span>`;
    list.appendChild(row);
  });
  $("disk-digest").textContent = "SHA-256 " + listing.digest;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// ---------------------------------------------------------------- batch UI

function selectedNames() {
  return state.files
    .map((f) => canonical(f.name))
    .filter((name) => state.selections.has(name));
}

function renderDropzones() {
  const container = $("dropzones");
  container.innerHTML = "";
  state.files.forEach((file) => {
    const name = canonical(file.name);
    const zone = document.createElement("div");
    zone.className = "dropzone";
    zone.dataset.name = name;
    const chosen = state.selections.get(name);
    zone.innerHTML = `
      <div class="dropzone-head">
        <label><input type="checkbox" ${chosen ? "checked" : ""}> <span class="mono">${escapeHtml(file.name)}</span></label>
        <span class="meta">当前 ${file.size} 字节 · ${file.clusters.length} 簇</span>
      </div>
      <input type="file" ${chosen ? "" : "disabled"}>
      <div class="picked ${chosen ? "ok" : ""}">${chosen ? "新文件：" + escapeHtml(chosen.file.name) + "（" + chosen.data.length + " 字节）" : "勾选后选择同名新文件"}</div>`;

    const checkbox = zone.querySelector("input[type=checkbox]");
    const input = zone.querySelector("input[type=file]");
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        input.disabled = false;
        input.focus();
      } else {
        state.selections.delete(name);
        renderDropzones();
        updateBatchState();
      }
    });
    input.addEventListener("change", async () => {
      const picked = input.files[0];
      if (!picked) return;
      if (!shortNameOk(picked.name)) {
        zone.querySelector(".picked").textContent = "不是 8.3 文件名，无法作为目标名";
        zone.querySelector(".picked").className = "picked bad";
        state.selections.delete(name);
        updateBatchState();
        return;
      }
      if (canonical(picked.name) !== name) {
        zone.querySelector(".picked").textContent =
          `文件名 ${picked.name} 与目标 ${file.name} 不一致，必须按原名选择`;
        zone.querySelector(".picked").className = "picked bad";
        state.selections.delete(name);
        updateBatchState();
        return;
      }
      try {
        const data = await readFileBytes(picked);
        state.selections.set(name, { file: picked, data });
        renderDropzones();
        updateBatchState();
      } catch (error) {
        zone.querySelector(".picked").textContent = "读取文件失败：" + error.message;
        zone.querySelector(".picked").className = "picked bad";
      }
    });
    container.appendChild(zone);
  });
  updateBatchState();
}

function updateBatchState() {
  const count = state.selections.size;
  $("batch-count").textContent = `${count} / 6`;
  $("apply-btn").disabled = count === 0 || !state.sessionId;
}

// ---------------------------------------------------------------- apply

async function applyBatch() {
  const status = $("apply-status");
  const errors = $("apply-errors");
  errors.classList.add("hidden");
  const entries = [...state.selections.entries()];
  if (!entries.length) return;
  const files = entries.map(([name, item]) => ({
    name: item.file.name,
    content_base64: bytesToBase64(item.data),
  }));
  setStatus(status, "正在整批换入…");
  $("apply-btn").disabled = true;
  try {
    const result = await api(`/api/sessions/${state.sessionId}/apply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ base_digest: state.baseDigest, files }),
    });
    state.files = result.files;
    state.baseDigest = result.digest;
    // Only drop the selections this batch actually applied; anything the
    // user picked while the upload was in flight stays selected.
    for (const [name, item] of entries) {
      if (state.selections.get(name) === item) state.selections.delete(name);
    }
    renderDisk(result);
    renderDropzones();
    setStatus(status, `整批换入成功：${result.replaced.join(", ")}`, "ok");
    showCompare(state.before, result.files);
    state.before = result.files;
    await refreshListing();
  } catch (error) {
    const data = error.data || {};
    setStatus(status, "整批拒绝，当前盘未改动", "bad");
    errors.innerHTML =
      `<strong>${escapeHtml(data.code || "error")}</strong><ul><li>${escapeHtml(data.error || error.message)}</li></ul>`;
    errors.classList.remove("hidden");
    if (data.code === "target_changed" || data.code === "stale_base") {
      await refreshListing(true);
    }
  } finally {
    updateBatchState();
  }
}

async function refreshListing(force = false) {
  try {
    const listing = await api(`/api/sessions/${state.sessionId}`);
    state.files = listing.files;
    if (force) {
      state.baseDigest = listing.digest;
      state.selections.clear();
    }
    renderDisk(listing);
    renderDropzones();
  } catch (error) {
    /* session may have expired; leave the UI as-is */
  }
}

function showCompare(before, after) {
  if (!before) return;
  const beforeMap = new Map(before.map((f) => [canonical(f.name), f]));
  const afterMap = new Map(after.map((f) => [canonical(f.name), f]));
  const render = (map, other) => {
    const holder = document.createElement("div");
    [...map.keys()].forEach((name) => {
      const row = document.createElement("div");
      const mine = map.get(name);
      const theirs = other.get(name);
      let cls = "";
      if (!theirs) cls = "gone";
      else if (theirs.size !== mine.size || mine.clusters.join() !== theirs.clusters.join()) cls = "new";
      row.className = cls;
      row.textContent = `${mine.name.padEnd(12, " ")} ${String(mine.size).padStart(6)} B  [${mine.clusters.join(",")}]`;
      holder.appendChild(row);
    });
    return holder;
  };
  $("compare-before").replaceChildren(render(beforeMap, afterMap));
  $("compare-after").replaceChildren(render(afterMap, beforeMap));
  $("compare").classList.remove("hidden");
}

// ---------------------------------------------------------------- wiring

$("load-btn").addEventListener("click", () => {
  const file = $("image-file").files[0];
  if (!file) {
    setStatus($("load-status"), "请先选择一个 .img 镜像", "bad");
    return;
  }
  loadImage(file);
});

$("image-file").addEventListener("change", () => {
  const file = $("image-file").files[0];
  if (file) setStatus($("load-status"), `已选择 ${file.name}（${file.size} 字节）`);
});

$("apply-btn").addEventListener("click", applyBatch);

$("reset-btn").addEventListener("click", () => {
  state.selections.clear();
  renderDropzones();
  $("apply-status").textContent = "";
  $("apply-errors").classList.add("hidden");
});

$("download-btn").addEventListener("click", async () => {
  if (!state.sessionId) return;
  const response = await fetch(`/api/sessions/${state.sessionId}/image`);
  if (!response.ok) {
    setStatus($("apply-status"), "下载失败：当前盘不存在", "bad");
    return;
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "patterns.img";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
});

// drag & drop on the upload box
const drop = document.querySelector(".file-drop");
["dragenter", "dragover"].forEach((evt) =>
  drop.addEventListener(evt, (e) => { e.preventDefault(); drop.classList.add("dragover"); }));
["dragleave", "drop"].forEach((evt) =>
  drop.addEventListener(evt, (e) => { e.preventDefault(); drop.classList.remove("dragover"); }));
drop.addEventListener("drop", (e) => {
  const file = e.dataTransfer.files[0];
  if (file) {
    $("image-file").files = e.dataTransfer.files;
    loadImage(file);
  }
});
