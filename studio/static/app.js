(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const form = $("#job-form");
  const dropzone = $("#dropzone");
  const fileInput = $("#file-input");
  const refList = $("#ref-list");
  const refError = $("#ref-error");
  const formError = $("#form-error");
  const tpl = $("#ref-template");

  /** References attached to the request being composed: id -> {ref, el} */
  const attached = new Map();
  let pendingUploads = 0;

  const showError = (el, msg) => { el.textContent = msg || ""; el.hidden = !msg; };
  const fmtSize = (n) => n == null ? "" : n < 1048576 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1048576).toFixed(1)} MB`;

  // -- output type toggle ---------------------------------------------------
  const syncType = () => {
    $("#duration-field").hidden = form.output_type.value !== "video_clip";
  };
  form.addEventListener("change", (e) => { if (e.target.name === "output_type") syncType(); });
  syncType();

  // -- reference rows -------------------------------------------------------
  function createRow(title, previewUrl, kind) {
    const el = tpl.content.firstElementChild.cloneNode(true);
    $(".ref-title", el).textContent = title;
    setThumb(el, previewUrl, kind);
    refList.appendChild(el);
    return el;
  }

  function setThumb(el, url, kind) {
    const thumb = $(".thumb", el);
    thumb.textContent = "";
    if (url && kind === "image") {
      const img = document.createElement("img");
      img.src = url; img.alt = "";
      thumb.appendChild(img);
    } else if (url && kind === "video") {
      const v = document.createElement("video");
      v.src = url; v.muted = true; v.preload = "metadata"; v.playsInline = true;
      v.addEventListener("mouseenter", () => v.play().catch(() => {}));
      v.addEventListener("mouseleave", () => v.pause());
      thumb.appendChild(v);
    } else {
      thumb.textContent = kind === "video" ? "▶ Video link" : kind === "image" ? "Image" : "🔗 Link";
    }
  }

  function bindRow(el, ref) {
    attached.set(ref.id, { ref, el });
    $(".progress", el).hidden = true;
    const bits = [ref.kind === "link" ? "Web link" : ref.kind[0].toUpperCase() + ref.kind.slice(1)];
    if (ref.source === "upload") bits.push(fmtSize(ref.size_bytes));
    if (ref.url) bits.push(ref.url);
    $(".ref-meta", el).textContent = bits.filter(Boolean).join(" · ");
    const role = $(".role", el);
    const notes = $(".notes", el);
    role.value = ref.role; notes.value = ref.notes || "";
    const save = () => patch(ref.id, { role: role.value, notes: notes.value });
    role.addEventListener("change", save);
    notes.addEventListener("change", save);
    $(".remove", el).onclick = async () => {
      el.remove();
      attached.delete(ref.id);
      await fetch(`/api/references/${ref.id}`, { method: "DELETE" }).catch(() => {});
    };
  }

  async function patch(id, body) {
    const res = await fetch(`/api/references/${id}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!res.ok) showError(refError, (await res.json().catch(() => ({}))).error || "Couldn't save changes.");
  }

  // -- uploads ----------------------------------------------------------------
  function uploadFile(file) {
    const kind = file.type.startsWith("video/") ? "video" : file.type.startsWith("image/") ? "image" : null;
    const localUrl = kind ? URL.createObjectURL(file) : null;
    const el = createRow(file.name || "Pasted image", localUrl, kind);
    const progress = $(".progress", el);
    const bar = $(".bar", progress);
    progress.hidden = false;
    $(".ref-meta", el).textContent = `Uploading… ${fmtSize(file.size)}`;
    $(".ref-controls", el).hidden = true;
    pendingUploads++;

    const xhr = new XMLHttpRequest();
    const params = new URLSearchParams({ filename: file.name || "pasted-image.png" });
    xhr.open("POST", `/api/references/upload?${params}`);
    xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) bar.style.width = `${(e.loaded / e.total) * 100}%`; };
    const done = () => { pendingUploads--; };
    xhr.onload = () => {
      done();
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch (_) {}
      if (xhr.status === 201) {
        $(".ref-controls", el).hidden = false;
        bindRow(el, body);
      } else {
        el.remove();
        if (localUrl) URL.revokeObjectURL(localUrl);
        showError(refError, `${file.name}: ${body.error || "upload failed."}`);
      }
    };
    xhr.onerror = () => { done(); el.remove(); showError(refError, `${file.name}: upload failed (network error).`); };
    $(".remove", el).onclick = () => { xhr.abort(); done(); el.remove(); };
    xhr.send(file);
  }

  const handleFiles = (files) => {
    showError(refError, "");
    [...files].forEach(uploadFile);
  };

  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); }
  });
  fileInput.addEventListener("change", () => { handleFiles(fileInput.files); fileInput.value = ""; });
  ["dragenter", "dragover"].forEach((t) => dropzone.addEventListener(t, (e) => {
    e.preventDefault(); dropzone.classList.add("over");
  }));
  ["dragleave", "drop"].forEach((t) => dropzone.addEventListener(t, () => dropzone.classList.remove("over")));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    if (e.dataTransfer.files.length) return handleFiles(e.dataTransfer.files);
    const url = e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain");
    if (url) addLink(url.split("\n")[0].trim());
  });
  document.addEventListener("paste", (e) => {
    if (e.target.matches("textarea, input")) {
      if (![...e.clipboardData.files].length) return;
    }
    const files = [...e.clipboardData.files];
    if (files.length) { e.preventDefault(); handleFiles(files); }
  });

  // -- links ----------------------------------------------------------------
  async function addLink(url) {
    showError(refError, "");
    if (!url) return;
    const res = await fetch("/api/references/link", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) return showError(refError, body.error || "Couldn't add that link.");
    const previewable = body.kind !== "link" && body.media_type;
    const el = createRow(body.title, previewable ? body.url : null, body.kind);
    bindRow(el, body);
    $("#link-input").value = "";
  }
  $("#add-link").addEventListener("click", () => addLink($("#link-input").value.trim()));
  $("#link-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addLink(e.target.value.trim()); }
  });

  // -- submit -----------------------------------------------------------------
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    showError(formError, "");
    if (pendingUploads > 0) return showError(formError, "Please wait for uploads to finish.");
    const btn = $("button[type=submit]", form);
    btn.disabled = true;
    try {
      const payload = {
        output_type: form.output_type.value,
        prompt: form.prompt.value,
        aspect_ratio: form.aspect_ratio.value,
        duration_seconds: form.output_type.value === "video_clip" ? Number(form.duration_seconds.value) : null,
        reference_ids: [...attached.keys()],
      };
      const res = await fetch("/api/jobs", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) return showError(formError, body.error || "Couldn't create the request.");
      attached.clear();
      refList.textContent = "";
      form.prompt.value = "";
      loadJobs();
    } finally {
      btn.disabled = false;
    }
  });

  // -- job list ---------------------------------------------------------------
  async function loadJobs() {
    const list = $("#job-list");
    const jobs = await fetch("/api/jobs").then((r) => r.json()).catch(() => []);
    list.textContent = "";
    if (!jobs.length) {
      list.innerHTML = '<li class="muted">No requests yet.</li>';
      return;
    }
    for (const job of jobs) {
      const li = document.createElement("li");
      li.className = "job";
      const head = document.createElement("div");
      const what = job.output_type === "video_clip" ? `Video clip · ${job.duration_seconds}s` : "Image";
      head.innerHTML = "<strong></strong> <span class='muted small'></span>";
      head.querySelector("strong").textContent = `${what} · ${job.aspect_ratio}`;
      head.querySelector("span").textContent = `${job.status} · ${new Date(job.created_at).toLocaleString()}`;
      li.appendChild(head);
      if (job.prompt) {
        const p = document.createElement("div");
        p.textContent = job.prompt;
        li.appendChild(p);
      }
      if (job.references.length) {
        const chips = document.createElement("div");
        chips.className = "chips";
        for (const r of job.references) {
          const c = document.createElement("span");
          c.className = "chip";
          c.textContent = `${r.role}: ${r.title}`;
          c.title = r.notes || r.url || "";
          chips.appendChild(c);
        }
        li.appendChild(chips);
      }
      list.appendChild(li);
    }
  }
  loadJobs();
})();
