// Files for the next chat message: picked, dropped or pasted, uploaded here
// and now, and named in the send that follows (the `attachment` ids).
//
// A file goes up in chunks (POST /chat/files, then PUT .../{id}?offset=N), one
// file at a time: the page's connections are few (HTTP/1.1) and its runs'
// streams hold some. The server says where a file is, so a dropped connection
// or a restarted dashboard resumes from there. There is no size limit.
(function () {
  "use strict";

  var CHUNK_BYTES = 16 * 1024 * 1024;
  var MAX_RETRIES = 8;
  var RETRY_BASE_MS = 1000;
  var RETRY_MAX_MS = 30000;
  var UNITS = ["KB", "MB", "GB", "TB", "PB"];

  // Each: {key, file, name, size, id, offset, sent, state, error, xhr, retries, timer}.
  // One put back by an /undo is `restored`: its message was sent with it.
  // One named in a send that has no answer yet is `sending`.
  // state: queued | uploading | waiting (to retry) | done | failed.
  var uploads = [];
  var nextKey = 1;
  var note = "";

  function tray() { return document.getElementById("chat-files-tray"); }
  function textInput() { return document.querySelector("form.chat-input [name=text]"); }

  function humanSize(size) {
    if (size < 1024) return size + " B";
    var amount = size;
    for (var i = 0; i < UNITS.length; i++) {
      amount /= 1024;
      if (amount < 1024 || i === UNITS.length - 1) {
        return (amount >= 100 ? amount.toFixed(0) : amount.toFixed(1)) + " " + UNITS[i];
      }
    }
  }

  function isBusy(upload) {
    return upload.state === "queued" || upload.state === "uploading" || upload.state === "waiting";
  }
  function anyBusy() { return uploads.some(isBusy); }
  function anyFailed() { return uploads.some(function (u) { return u.state === "failed"; }); }
  function readyIds() {
    return uploads.filter(function (u) { return u.state === "done"; }).map(function (u) { return u.id; });
  }

  // ---- the tray ---------------------------------------------------------

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function statusText(upload) {
    if (upload.state === "done") return humanSize(upload.size);
    if (upload.state === "failed") return upload.error || "Upload failed";
    if (upload.state === "queued") return "waiting · " + humanSize(upload.size);
    var percent = upload.size ? Math.floor((upload.sent / upload.size) * 100) : 100;
    var progress = humanSize(upload.sent) + " of " + humanSize(upload.size) + " · " + percent + "%";
    return upload.state === "waiting" ? "reconnecting · " + progress : progress;
  }

  function chip(upload) {
    var node = el("div", "chat-upload chat-upload-" + upload.state);
    node.setAttribute("data-upload", String(upload.key));
    node.appendChild(el("span", "chat-upload-name", upload.name));
    node.appendChild(el("span", "chat-upload-status", statusText(upload)));
    if (upload.state === "failed" && upload.id) {
      var again = el("button", "copy-btn chat-upload-retry", "Retry");
      again.setAttribute("type", "button");
      again.setAttribute("data-upload-retry", String(upload.key));
      node.appendChild(again);
    }
    var remove = el("button", "copy-btn chat-upload-remove", "✕");
    remove.setAttribute("type", "button");
    remove.setAttribute("aria-label", "Remove " + upload.name);
    remove.setAttribute("data-upload-remove", String(upload.key));
    // Hermes may be about to read it: not while its message is on its way.
    remove.disabled = !!upload.sending;
    node.appendChild(remove);
    if (isBusy(upload)) {
      var track = el("div", "progress-track chat-upload-progress");
      var fill = el("div", "progress-fill progress-green");
      fill.style.width = (upload.size ? Math.min(100, (upload.sent / upload.size) * 100) : 0) + "%";
      track.appendChild(fill);
      node.appendChild(track);
    }
    return node;
  }

  function render() {
    var box = tray();
    var input = textInput();
    // Files alone are a message: the box may be empty while there are some.
    if (input) input.required = uploads.length === 0;
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    uploads.forEach(function (upload) { box.appendChild(chip(upload)); });
    if (note) box.appendChild(el("div", "chat-upload-note", note));
    box.hidden = uploads.length === 0 && !note;
  }

  function say(text) {
    note = text;
    render();
  }

  // ---- uploading --------------------------------------------------------

  function request(method, url, body, upload, onProgress, done) {
    var xhr = new XMLHttpRequest();
    xhr.open(method, url);
    if (typeof body === "string") xhr.setRequestHeader("Content-Type", "application/x-www-form-urlencoded");
    else if (body) xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (onProgress && xhr.upload) xhr.upload.onprogress = onProgress;
    xhr.onload = function () {
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      done(xhr.status, data || {});
    };
    xhr.onerror = function () { done(0, {}); };
    xhr.onabort = function () {};
    if (upload) upload.xhr = xhr;
    xhr.send(body || null);
    return xhr;
  }

  function fail(upload, message) {
    upload.state = "failed";
    upload.error = message;
    upload.xhr = null;
    render();
    pump();
  }

  function finish(upload) {
    upload.state = "done";
    upload.offset = upload.sent = upload.size;
    upload.xhr = null;
    if (!anyBusy() && !anyFailed()) note = "";
    render();
    pump();
  }

  // The connection dropped, or the dashboard is restarting: ask where the
  // file is after a pause that grows, and go on from there.
  function retry(upload) {
    if (upload.retries >= MAX_RETRIES) {
      fail(upload, "Upload interrupted");
      return;
    }
    var delay = Math.min(RETRY_MAX_MS, RETRY_BASE_MS * Math.pow(2, upload.retries));
    upload.retries += 1;
    upload.state = "waiting";
    upload.xhr = null;
    render();
    upload.timer = setTimeout(function () {
      upload.timer = null;
      if (upload.id) resync(upload); else create(upload);
    }, delay);
  }

  function resync(upload) {
    upload.state = "uploading";
    request("GET", "/chat/files/" + upload.id, null, upload, null, function (status, data) {
      if (uploads.indexOf(upload) < 0) return;
      if (status === 200) {
        upload.offset = upload.sent = data.offset;
        if (data.complete) finish(upload); else sendChunk(upload);
      } else if (status === 404) {
        fail(upload, "The upload is gone: attach the file again");
      } else {
        retry(upload);
      }
    });
  }

  function sendChunk(upload) {
    upload.state = "uploading";
    var start = upload.offset;
    var piece = upload.file.slice(start, Math.min(upload.size, start + CHUNK_BYTES));
    render();
    request("PUT", "/chat/files/" + upload.id + "?offset=" + start, piece, upload, function (event) {
      upload.sent = Math.min(upload.size, start + (event.loaded || 0));
      render();
    }, function (status, data) {
      if (uploads.indexOf(upload) < 0) return;
      if (status === 200) {
        upload.retries = 0;
        upload.offset = upload.sent = data.offset;
        if (data.complete) finish(upload); else sendChunk(upload);
      } else if (status === 409 && typeof data.offset === "number") {
        // The file is somewhere else than this chunk started: go on from there.
        upload.offset = upload.sent = data.offset;
        sendChunk(upload);
      } else if (status === 404) {
        fail(upload, "The upload is gone: attach the file again");
      } else if (status === 507 || status === 400) {
        fail(upload, data.error || "Upload failed");
      } else {
        retry(upload);
      }
    });
  }

  function create(upload) {
    upload.state = "uploading";
    render();
    var body = "name=" + encodeURIComponent(upload.name) + "&size=" + encodeURIComponent(String(upload.size));
    request("POST", "/chat/files", body, upload, null, function (status, data) {
      if (uploads.indexOf(upload) < 0) return;
      if (status === 201) {
        upload.id = data.id;
        upload.retries = 0;
        if (data.complete) finish(upload); else sendChunk(upload);
      } else if (status === 507 || status === 400) {
        fail(upload, data.error || "Upload failed");
      } else {
        retry(upload);
      }
    });
  }

  // One file at a time.
  function pump() {
    if (uploads.some(function (u) { return u.state === "uploading" || u.state === "waiting"; })) return;
    for (var i = 0; i < uploads.length; i++) {
      if (uploads[i].state === "queued") {
        // One that got part of the way (its Retry) goes on from there.
        if (uploads[i].id) resync(uploads[i]); else create(uploads[i]);
        return;
      }
    }
  }

  function pastedName(file) {
    // A pasted screenshot is "image.png" every time.
    if (file.name && file.name !== "image.png") return file.name;
    var now = new Date();
    function two(n) { return (n < 10 ? "0" : "") + n; }
    var stamp = now.getFullYear() + "-" + two(now.getMonth() + 1) + "-" + two(now.getDate()) + " " +
      two(now.getHours()) + "." + two(now.getMinutes()) + "." + two(now.getSeconds());
    var type = (file.type || "").split("/")[1] || "png";
    return "Pasted " + stamp + "." + type;
  }

  function add(files, pasted) {
    for (var i = 0; i < files.length; i++) {
      var file = files[i];
      uploads.push({
        key: nextKey++, file: file, name: pasted ? pastedName(file) : (file.name || "file"), size: file.size,
        id: "", offset: 0, sent: 0, state: "queued", error: "", xhr: null, retries: 0, timer: null,
      });
    }
    note = "";
    render();
    pump();
  }

  // The files of a message an /undo took out ({id, name, size}; no id: the
  // dashboard has it no more), as finished uploads for the next message.
  function restore(files) {
    var missing = [];
    files.forEach(function (file) {
      if (!file.id) {
        missing.push(file.name);
        return;
      }
      if (uploads.some(function (u) { return u.id === file.id; })) return;
      uploads.push({
        key: nextKey++, file: null, name: file.name, size: file.size, id: file.id, offset: file.size, sent: file.size,
        state: "done", error: "", xhr: null, retries: 0, timer: null, restored: true,
      });
    });
    say(missing.length ? "No longer on the dashboard, so attach again if needed: " + missing.join(", ") + "." : "");
  }

  function find(key) {
    for (var i = 0; i < uploads.length; i++) if (String(uploads[i].key) === String(key)) return uploads[i];
    return null;
  }

  function drop(upload, keepOnServer) {
    var index = uploads.indexOf(upload);
    if (index < 0) return;
    uploads.splice(index, 1);
    if (upload.timer) clearTimeout(upload.timer);
    if (upload.xhr) { try { upload.xhr.abort(); } catch (e) { /* already over */ } }
    if (upload.id && !keepOnServer) request("DELETE", "/chat/files/" + upload.id, null, null, null, function () {});
    if (!uploads.length) note = "";
    render();
    pump();
  }

  // ---- the page ---------------------------------------------------------

  function closest(target, selector) {
    return target && target.closest ? target.closest(selector) : null;
  }

  document.addEventListener("click", function (event) {
    // Attach, and /image's Choose a file (chat_command_view.html).
    if (closest(event.target, "#chat-attach-btn") || closest(event.target, "[data-pick-file]")) {
      var picker = document.getElementById("chat-file-input");
      if (picker) picker.click();
      return;
    }
    var remove = closest(event.target, "[data-upload-remove]");
    if (remove) {
      var gone = find(remove.getAttribute("data-upload-remove"));
      // The chat's history may name a restored file: it stays on the dashboard.
      if (gone && !gone.sending) drop(gone, !!gone.restored);
      return;
    }
    var again = closest(event.target, "[data-upload-retry]");
    if (again) {
      var upload = find(again.getAttribute("data-upload-retry"));
      if (upload && upload.state === "failed") {
        upload.retries = 0;
        upload.error = "";
        upload.state = "queued";
        if (!anyFailed()) note = "";
        render();
        pump();
      }
    }
  });

  document.addEventListener("change", function (event) {
    var picker = event.target;
    if (!picker || picker.id !== "chat-file-input") return;
    if (picker.files && picker.files.length) add(picker.files, false);
    // The same file can be picked again.
    picker.value = "";
  });

  function carriesFiles(event) {
    var types = event.dataTransfer && event.dataTransfer.types;
    if (!types) return false;
    for (var i = 0; i < types.length; i++) if (types[i] === "Files") return true;
    return false;
  }

  function dropZone(event) { return closest(event.target, ".chat-main"); }

  document.addEventListener("dragover", function (event) {
    var zone = dropZone(event);
    if (!zone || !carriesFiles(event)) return;
    event.preventDefault();
    zone.classList.add("chat-drop-active");
  });

  document.addEventListener("dragleave", function (event) {
    var zone = dropZone(event);
    if (zone && (!event.relatedTarget || !zone.contains(event.relatedTarget))) zone.classList.remove("chat-drop-active");
  });

  document.addEventListener("drop", function (event) {
    var zone = dropZone(event);
    if (!zone || !carriesFiles(event)) return;
    event.preventDefault();
    zone.classList.remove("chat-drop-active");
    var items = event.dataTransfer.items;
    var files = [];
    var folders = 0;
    for (var i = 0; i < event.dataTransfer.files.length; i++) {
      var entry = items && items[i] && items[i].webkitGetAsEntry ? items[i].webkitGetAsEntry() : null;
      if (entry && entry.isDirectory) folders += 1; else files.push(event.dataTransfer.files[i]);
    }
    if (files.length) add(files, false);
    if (folders) say("Folders can't be attached: zip the folder, or drop its files.");
  });

  document.addEventListener("paste", function (event) {
    var input = textInput();
    var data = event.clipboardData;
    if (!input || event.target !== input || !data || !data.files || !data.files.length) return;
    // Text copied from an office app carries a picture of itself too: that
    // paste is its text.
    var types = data.types || [];
    for (var i = 0; i < types.length; i++) if (types[i] === "text/html" || types[i] === "text/plain") return;
    event.preventDefault();
    add(data.files, true);
  });

  document.body.addEventListener("htmx:configRequest", function (event) {
    var detail = event.detail || {};
    if (!detail.elt || !detail.elt.matches || !detail.elt.matches("form.chat-input") || !detail.parameters) return;
    var ids = readyIds();
    if (ids.length) detail.parameters.attachment = ids;
  });

  // A message goes with all its files or not yet.
  document.body.addEventListener("htmx:beforeRequest", function (event) {
    var detail = event.detail || {};
    if (!detail.elt || !detail.elt.matches || !detail.elt.matches("form.chat-input")) return;
    if (anyBusy()) {
      event.preventDefault();
      say("Still uploading: send once the files are in.");
    } else if (anyFailed()) {
      event.preventDefault();
      say("A file didn't upload: retry it or remove it, then send.");
    } else if (!event.defaultPrevented) {
      var ids = sentIds(detail);
      markSending(ids, true);
      // However it ends. When its page was left meanwhile (hx-boost), no
      // htmx event about it reaches the body.
      var xhr = detail.xhr;
      if (xhr) xhr.addEventListener("loadend", function () { settleFiles(ids, xhr.status >= 200 && xhr.status < 400); });
    }
  });

  // Whether an ended request was a send: htmx names an element of the page
  // shown now (detail.elt) when the form it was sent from is gone.
  function wasSend(detail) {
    return [detail.elt, detail.requestConfig && detail.requestConfig.elt].some(function (elt) {
      return !!(elt && elt.matches && elt.matches("form.chat-input"));
    });
  }

  function sentIds(detail) {
    return (detail.requestConfig && detail.requestConfig.parameters && detail.requestConfig.parameters.attachment) || [];
  }

  function markSending(ids, sending) {
    if (!ids.length) return;
    uploads.forEach(function (u) { if (ids.indexOf(u.id) >= 0) u.sending = sending; });
    render();
  }

  // The files a send took are the message's now; a refused send keeps them.
  function settleFiles(ids, taken) {
    markSending(ids, false);
    if (taken) uploads.filter(function (u) { return ids.indexOf(u.id) >= 0; }).forEach(function (u) { drop(u, true); });
  }

  document.body.addEventListener("htmx:afterRequest", function (event) {
    var detail = event.detail || {};
    if (!wasSend(detail)) return;
    var sent = sentIds(detail);
    settleFiles(sent, !!detail.successful);
    // What a note said about the message is over with it.
    if (detail.successful && !sent.length && note && !uploads.length) say("");
  });

  // hx-boost swaps the page under this script: show the tray again.
  document.body.addEventListener("htmx:afterSettle", function () {
    if (uploads.length || note) render();
  });

  window.addEventListener("beforeunload", function (event) {
    if (!anyBusy()) return;
    event.preventDefault();
    event.returnValue = "";
  });

  // /paste's Paste image: the images on the clipboard, attached as pasted
  // ones are (navigator.clipboard.read, where the browser lets the page read
  // the clipboard; it asks the user first). Resolves to what it did.
  var NO_CLIPBOARD = "Your browser didn't let the page read the clipboard: paste in the chat box with ⌘V or Ctrl+V.";

  function pasteFromClipboard() {
    if (!navigator.clipboard || !navigator.clipboard.read) return Promise.resolve(NO_CLIPBOARD);
    return navigator.clipboard.read().then(function (items) {
      var reads = [];
      Array.prototype.forEach.call(items || [], function (item) {
        var type = Array.prototype.find.call(item.types || [], function (each) { return /^image\//.test(each); });
        if (!type) return;
        reads.push(item.getType(type).then(function (blob) {
          // Named as a pasted screenshot is: pastedName gives it its time.
          return new File([blob], "image.png", { type: type });
        }));
      });
      if (!reads.length) return "There's no image on the clipboard: copy one first, or paste text in the chat box.";
      return Promise.all(reads).then(function (files) {
        add(files, true);
        return files.length === 1 ? "Attached the image from your clipboard to your next message." :
          "Attached " + files.length + " images from your clipboard to your next message.";
      });
    }).catch(function () { return NO_CLIPBOARD; });
  }

  // For tests and the console, and chat.js (/paste, /undo).
  window.HermesChatFiles = {
    add: add,
    restore: restore,
    pasteFromClipboard: pasteFromClipboard,
    uploads: function () { return uploads; },
    humanSize: humanSize,
  };
})();
