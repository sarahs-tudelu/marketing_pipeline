(() => {
  const pending = new Map();
  let sessionRefresh;
  const postProgress = document.getElementById("post-progress");
  const postForms = [...document.querySelectorAll('form[action^="/forms/posts/"]')];
  const remoteDisabled = new Map();
  let postBusy = false;
  let postEdited = false;
  postForms.forEach((form) => form.addEventListener("input", () => { postEdited = true; }));
  const captionPreview = document.querySelector("[data-caption-preview]");
  if (captionPreview) {
    document.querySelector("[data-caption-editor]").addEventListener("input", () => {
      captionPreview.hidden = true;
    });
  }

  const campaignForm = document.querySelector("form[data-creative-brief]");
  if (campaignForm) {
    const interval = campaignForm.elements.namedItem("interval_hours");
    const rights = campaignForm.elements.namedItem("rights");
    const updateInterval = () => {
      const privateCampaign = rights.value === "not_public";
      interval.min = privateCampaign ? "0" : "24";
      interval.step = privateCampaign ? "any" : "1";
      if (privateCampaign) interval.removeAttribute("max");
      else interval.max = "720";
      interval.setCustomValidity(privateCampaign && interval.value !== "" && interval.valueAsNumber <= 0
        ? "Enter a recurring interval greater than zero." : "");
    };
    rights.addEventListener("change", updateInterval);
    interval.addEventListener("input", updateInterval);
    updateInterval();
  }

  function relatedForms(form) {
    const match = new URL(form.action).pathname.match(/^\/forms\/posts\/([^/]+)\//);
    return match && postForms.includes(form) ? postForms.filter((other) => new URL(other.action).pathname.startsWith(`/forms/posts/${match[1]}/`)) : [form];
  }

  function showPostBusy(busy) {
    postBusy = busy;
    if (!postProgress) return;
    postProgress.hidden = !busy;
    if (busy) {
      postProgress.querySelector(".loading-spinner").hidden = false;
      const publishing = postProgress.dataset.phase === "publishing";
      postProgress.querySelector("strong").textContent = publishing ? "Preparing delivery…" : "Processing post…";
      postProgress.querySelector("small").textContent = publishing ? "Running final checks or waiting for the platform. Publication is not confirmed yet." : "Work is already running. The result will update here automatically.";
    }
    postForms.forEach((form) => {
      form.querySelectorAll('button, input[type="submit"]').forEach((button) => {
        if (busy) {
          if (!remoteDisabled.has(button)) remoteDisabled.set(button, button.disabled);
          button.disabled = true;
        } else if (remoteDisabled.has(button)) {
          button.disabled = remoteDisabled.get(button);
          remoteDisabled.delete(button);
        }
      });
    });
  }

  function refreshSession() {
    // Share concurrent refreshes so an expired session gets only one new cookie.
    if (!sessionRefresh) {
      sessionRefresh = fetch("/api/session", {
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(10000),
      }).then(async (response) => {
        if (!response.ok) throw new Error("Session refresh failed");
        const data = await response.json();
        if (typeof data.csrf !== "string" || !data.csrf) throw new Error("Missing session token");
        return data.csrf;
      }).finally(() => { sessionRefresh = null; });
    }
    return sessionRefresh;
  }

  function restore(form) {
    const state = pending.get(form);
    if (!state) return;
    state.states.forEach(({button, disabled}) => { button.disabled = disabled; });
    state.status.remove();
    state.submitterInput?.remove();
    form.removeAttribute("aria-busy");
    pending.delete(form);
  }
  const labels = {
    ads: ["Updating Ads optimizer…", "Checking the request against the current campaign settings."],
    availability: ["Checking availability…", "Reading the original post from the platform."],
    repost: ["Preparing repost…", "Rechecking the original and creating a draft for your review."],
    "save-media": ["Saving media details…", "Updating permissions and source information."],
    automation: ["Updating automation…", "Saving your automatic-post preference."],
    "media-studio": ["Saving creative brief…", "Preparing your media queue or recurring campaign."],
    "save-campaign": ["Saving campaign…", "Updating the brief for future batches."],
    plan: ["Planning your idea…", "Saving any files you added, then reading your idea, tudelu.com and the approved facts. This can take up to a minute."],
    create: ["Saving your plan…", "Adding it to the generation queue."],
    replan: ["Planning the edit again…", "The editor looks at your media again. This can take a minute."],
    "change-media": ["Queuing your changes…", "The current media is reused; a new version comes back for your review."],
    "import-bucket-asset": ["Importing bucket asset…", "Preserving the original media and its provenance."],
    connect: ["Opening authorization…", "Preparing your account connection."],
    generate: ["Writing caption…", "Finding the right words. This can take a minute."],
    "generate-asset": ["Generating media…", "Creating your media. This may take a few minutes."],
    check: ["Checking post…", "Reviewing the caption, facts, and media."],
    approve: ["Rechecking post…", "Checking the reviewed content before scheduling."],
    approve_anyway: ["Rechecking post…", "Checking publication requirements and recording your decision."],
    edit: ["Saving and checking…", "Reviewing your changes."],
    delete: ["Deleting draft…", "Removing this draft from your workspace."],
    "delete-published": ["Deleting post…", "Waiting for confirmation."],
    "suggest-caption": ["Writing a suggested caption…", "The rewrite will appear for review."],
    "apply-caption": ["Applying caption…", "Waiting for confirmation."],
    preview: ["Checking caption…", "Reviewing the wording and supporting facts."],
    stop: ["Stopping scheduled delivery...", "Saving this post for review."],
    restart: ["Starting again...", "Keeping the original idea and saved media."],
    regenerate: ["Queuing it…", "Everything else is reused."],
    rewrite: ["Writing a new caption…", "Then running the checks again. This can take a minute."],
    resubmit: ["Starting it again…", "Adding it back to the generation queue."],
    retry: ["Preparing retry…", "Reusing the saved caption and media, then queuing fresh checks for your review."],
    assets: ["Uploading media…", "Saving the original file and its details."],
    "delete-files": ["Deleting files…", "Removing them from the asset library."],
    "restore-files": ["Restoring files…", "Bringing them back into the asset library."],
    "import-again": ["Queuing the import…", "The file is imported on the next Google Drive scan."],
    posts: ["Creating draft…", "Preparing your post."],
  };

  document.addEventListener("submit", async (event) => {
    if (event.defaultPrevented) return;
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post") return;
    if (new URL(form.action).origin !== window.location.origin) return;
    event.preventDefault();
    if (relatedForms(form).some((other) => pending.has(other)) || (postForms.includes(form) && postBusy)) {
      return;
    }
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      return;
    }
    form.querySelector(".session-error")?.remove();
    // A button can name its own progress label, such as Plan the edit again in the plan form.
    const path = new URL(form.action).pathname;
    const action = event.submitter?.dataset.busy || (path.startsWith("/forms/ads/") ? "ads" : path.split("/").filter(Boolean).pop());
    const [label, detail] = labels[action] || ["Working…", "Please wait."];
    const buttons = relatedForms(form).flatMap((other) => [...other.querySelectorAll('button, input[type="submit"]')]);
    const states = buttons.map((button) => ({button, disabled: button.disabled}));
    const status = document.createElement("div");
    status.className = "loading-state";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    const spinner = document.createElement("span");
    spinner.className = "loading-spinner";
    spinner.setAttribute("aria-hidden", "true");
    const message = document.createElement("span");
    const title = document.createElement("strong");
    title.textContent = label;
    const note = document.createElement("small");
    note.textContent = detail;
    message.append(title, note);
    status.append(spinner, message);
    // A form can mark where its progress shows, such as under a button in a side column.
    const statusSlot = form.querySelector("[data-form-status]") || form;
    statusSlot.append(status);
    form.setAttribute("aria-busy", "true");
    pending.set(form, {states, status});
    // Keep named submitters in the native request even after disabling buttons.
    if (event.submitter?.name) {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = event.submitter.name;
      input.value = event.submitter.value;
      form.append(input);
      pending.get(form).submitterInput = input;
    }
    buttons.forEach((button) => { button.disabled = true; });
    const state = pending.get(form);
    try {
      const token = await refreshSession();
      // A Back navigation may already have restored this form while the GET ran.
      if (pending.get(form) !== state) return;
      form.querySelectorAll('input[name="csrf"]').forEach((input) => { input.value = token; });
      if (!form.reportValidity()) {
        restore(form);
        return;
      }
      if (form === upload && (form.dataset.libraryUpload === "assets" || fileInput.files.length > 1)) {
        await uploadFiles(form, title, note);
        return;
      }
      // Keep the regular single-file form and other actions on native navigation.
      HTMLFormElement.prototype.submit.call(form);
    } catch {
      if (pending.get(form) !== state) return;
      restore(form);
      const error = document.createElement("p");
      error.className = "error session-error";
      error.setAttribute("role", "alert");
      error.textContent = "We couldn't refresh your session. Nothing was submitted. Your entries are still here; check your connection and try again, or reload this page.";
      statusSlot.append(error);
    }
  });

  // When available, use the actual preceding Studio page, including its filters.
  const back = document.querySelector("[data-history-back]");
  const navigation = window.navigation;
  if (back && navigation?.currentEntry) {
    const previous = navigation.entries()[navigation.currentEntry.index - 1];
    if (previous?.url) {
      const url = new URL(previous.url);
      if (url.origin === location.origin && (url.pathname === "/" || /^\/(admin|posts)\//.test(url.pathname))) {
        back.href = url.href;
        const label = back.querySelector("[data-back-label]");
        if (label) label.textContent = "Back to previous page";
        back.addEventListener("click", (event) => {
          if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            history.back();
          }
        });
      }
    }
  }

  const slideshow = document.querySelector(".review-slides");
  if (slideshow) document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        event.target.closest("input, textarea, select, video, audio, [contenteditable=true]")) return;
    const label = {ArrowLeft: "Previous post", ArrowRight: "Next post"}[event.key];
    const link = label && slideshow.querySelector(`a[aria-label="${label}"]`);
    if (link) {
      event.preventDefault();
      link.click();
    }
  });

  // On phones the menu and the idea steps are rows that scroll sideways; show the current one,
  // again once the brand font has loaded and widened the items.
  const showCurrent = () => [[document.querySelector('nav[aria-label="Main"]'), 'a[aria-current="page"]'], [document.querySelector(".steps"), "li.current"]]
    .forEach(([row, current]) => {
      const item = row?.querySelector(current);
      if (!item || row.scrollWidth <= row.clientWidth) return;
      const offset = item.getBoundingClientRect().left - row.getBoundingClientRect().left;
      row.scrollLeft += offset - (row.clientWidth - item.offsetWidth) / 2;
    });
  showCurrent();
  document.fonts?.ready.then(showCurrent);

  // New post from an idea: files dropped anywhere on the files box are added to it, and a
  // drop that misses the box is ignored instead of the browser opening the file in this tab.
  const ideaMedia = document.getElementById("idea-media");
  const ideaFiles = ideaMedia?.querySelector('input[type="file"]');
  if (ideaFiles) {
    const carriesFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
    document.addEventListener("dragover", (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      const inside = ideaMedia.contains(event.target) && !ideaFiles.disabled;
      event.dataTransfer.dropEffect = inside ? "copy" : "none";
      ideaMedia.classList.toggle("dragging", inside);
    });
    document.addEventListener("dragleave", (event) => {
      if (!event.relatedTarget || !ideaMedia.contains(event.relatedTarget)) ideaMedia.classList.remove("dragging");
    });
    document.addEventListener("drop", (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      ideaMedia.classList.remove("dragging");
      if (!ideaMedia.contains(event.target) || ideaFiles.disabled || !event.dataTransfer.files.length) return;
      ideaFiles.files = event.dataTransfer.files;
      ideaFiles.dispatchEvent(new Event("change", {bubbles: true}));
    });
  }

  // The library accepts a drop anywhere on the page. Keep a real file input for
  // keyboard selection and for the existing single-file form without JavaScript.
  const upload = document.querySelector("form[data-library-upload]");
  const fileInput = upload?.elements.namedItem("file");
  const dropArea = upload?.closest("section");
  const queue = upload?.querySelector("[data-file-queue]");
  const details = upload?.querySelector("[data-upload-details]");
  const dropError = upload?.querySelector("[data-drop-error]");

  // Read only the files directly inside one dropped folder. A Tulia export also
  // has covers and subtitle folders, so never descend through the whole export.
  async function folderFiles(folder) {
    const reader = folder.createReader();
    const entries = [];
    while (true) {
      const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!batch.length) break;
      entries.push(...batch.filter(item => item.isFile && /\.(jpe?g|png|gif|webp|mp4|mov|webm|mp3|wav|m4a|ogg|flac)$/i.test(item.name)));
    }
    return Promise.all(entries.map(item => new Promise((resolve, reject) => item.file(resolve, reject))));
  }

  function showFiles(files) {
    dropError.hidden = true;
    const transfer = new DataTransfer();
    const list = queue.querySelector("ul");
    list.replaceChildren();
    files.forEach((file, index) => {
      transfer.items.add(file);
      const row = document.createElement("li");
      const name = document.createElement("span");
      name.textContent = file.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "compact-button";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", "Remove " + file.name);
      remove.addEventListener("click", () => showFiles(files.filter((_, i) => i !== index)));
      row.append(name, remove);
      list.append(row);
    });
    fileInput.files = transfer.files;
    queue.hidden = files.length === 0;
    if (files.length) upload.querySelector("[data-edition-hint]")?.remove();
    details.hidden = upload.dataset.libraryUpload === "assets" && !files.length;
    const folder = upload.querySelector("[data-series-folder]");
    folder.hidden = !files.some(file => /^\d\d - .+\.mp4$/i.test(file.name)) && !folder.querySelector("select").value;
    queue.querySelector("[data-file-count]").textContent = files.length + (files.length === 1 ? " file selected" : " files selected");
    upload.querySelector("[data-batch-note]").hidden = files.length < 2;
    upload.querySelector("button.primary").textContent = files.length > 1 ? "Upload " + files.length + " files" : "Ingest asset";
  }

  if (fileInput) {
    fileInput.multiple = true;
    showFiles([...fileInput.files]);
    fileInput.addEventListener("change", () => showFiles([...fileInput.files]));
    const carriesFiles = (event) => event.dataTransfer?.types.includes("Files");
    document.addEventListener("dragover", (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      const busy = pending.has(upload) || fileInput.disabled;
      event.dataTransfer.dropEffect = busy ? "none" : "copy";
      dropArea.classList.toggle("dragging", !busy);
    });
    document.addEventListener("dragleave", (event) => {
      if (!event.relatedTarget) dropArea.classList.remove("dragging");
    });
    document.addEventListener("drop", async (event) => {
      if (!carriesFiles(event)) return;
      event.preventDefault();
      dropArea.classList.remove("dragging");
      if (pending.has(upload) || fileInput.disabled) return;
      dropArea.scrollIntoView({block: "start"});
      const items = [...event.dataTransfer.items];
      const folder = items.map(item => item.webkitGetAsEntry?.()).find(entry => entry?.isDirectory);
      if (folder) {
        if (items.length !== 1 || fileInput.files.length) {
          dropError.textContent = "Drop one folder at a time with an empty selection.";
          dropError.hidden = false;
          return;
        }
        fileInput.disabled = true;
        try {
          const files = await folderFiles(folder);
          if (!files.length) {
            dropError.textContent = "No media found in this folder. Drop the folder containing the files, such as Posts or Widescreen.";
            dropError.hidden = false;
            return;
          }
          if (["Posts", "Widescreen"].includes(folder.name) && files.every(file => /^\d\d - .+\.mp4$/i.test(file.name))) {
            upload.elements.namedItem("series_edition").value = folder.name;
          }
          showFiles(files);
        } catch {
          dropError.textContent = "Could not read this folder. Select the files inside it instead.";
          dropError.hidden = false;
        } finally {
          fileInput.disabled = false;
        }
        return;
      }
      if (!event.dataTransfer.files.length) return;
      const files = [...fileInput.files];
      for (const file of event.dataTransfer.files) {
        if (!files.some(f => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified)) files.push(file);
      }
      showFiles(files);
    });
  }

  // One request per original keeps the request size bounded even for a whole
  // series. Never retry a write automatically, including after a lost response.
  async function uploadFiles(form, title, note) {
    const files = [...fileInput.files];
    const body = new FormData(form);
    const inputs = [...form.querySelectorAll("input:enabled,select:enabled")];
    inputs.forEach(input => { input.disabled = true; });
    let saved = 0;
    try {
      for (const file of files) {
        title.textContent = "Uploading " + (saved + 1) + " of " + files.length;
        note.textContent = file.name;
        if (!file.size || file.size > Number(form.dataset.fileLimit)) {
          throw new Error("Choose a nonempty file within the upload limit.");
        }
        body.set("file", file);
        const response = await fetch(form.action, {
          method: "POST", headers: {Accept: "application/json"}, body, redirect: "error",
        });
        const result = await response.json();
        if (!response.ok || !result.id) throw new Error(result.detail || "Upload could not be confirmed.");
        saved++;
      }
      // A fragment-only change would leave the old table and submitted form in place.
      fileInput.value = "";
      if (location.pathname === "/admin/assets" && !location.search) {
        history.replaceState(history.state, "", "#library");
        location.reload();
      } else {
        location.replace("/admin/assets#library");
      }
    } catch (error) {
      const message = document.createElement("p");
      message.className = "error session-error";
      message.setAttribute("role", "alert");
      const reason = error instanceof TypeError || error instanceof SyntaxError
        ? "Check the library before retrying. The server did not confirm the upload." : error.message;
      message.textContent = saved + " of " + files.length + " saved. " + files[saved].name + " — " + reason;
      restore(form);
      showFiles(files.slice(saved));
      form.querySelector("[data-form-status]").append(message);
      message.scrollIntoView({block: "nearest"});
    } finally {
      inputs.forEach(input => { input.disabled = false; });
    }
  }

  // Restore controls when the browser brings a submitted page back from its cache.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    pending.forEach((_, form) => { restore(form); });
  });

  if (postProgress) {
    let polling = false;
    showPostBusy(postProgress.dataset.processing === "true");
    const pollPost = async () => {
      if (document.hidden || pending.size || polling) return;
      polling = true;
      try {
        const response = await fetch(postProgress.dataset.activityUrl, {
          credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000),
        });
        if (!response.ok) return;
        const activity = await response.json();
        if (pending.size) return;
        postProgress.dataset.phase = activity.status;
        showPostBusy(activity.processing);
        if (!activity.processing && String(activity.revision) !== postProgress.dataset.revision) {
          if (!postEdited) window.location.reload();
          else {
            postProgress.hidden = false;
            postProgress.querySelector(".loading-spinner").hidden = true;
            postProgress.querySelector("strong").textContent = "Post updated";
            postProgress.querySelector("small").textContent = "Your edits are still here. Reload when ready to see the latest results.";
          }
        }
      } catch { /* A temporary polling failure never submits or repeats an action. */ }
      finally { polling = false; }
    };
    setInterval(pollPost, 2000);
    window.addEventListener("focus", pollPost);
  }

  // Show only the plan fields that apply to the chosen format (image, video or video edit).
  document.querySelectorAll("select[data-format-switch]").forEach((select) => {
    const update = () => {
      select.form.querySelectorAll("[data-show-for]").forEach((element) => {
        element.hidden = !element.dataset.showFor.split(" ").includes(select.value);
      });
    };
    select.addEventListener("change", update);
    update();
  });

  const attentionBadge = document.querySelector("[data-attention-count]");
  if (attentionBadge) {
    let checking = false;
    const refreshAttention = async () => {
      const panel = document.getElementById("attention-panel");
      if (checking || document.hidden || panel?.contains(document.activeElement)) return;
      checking = true;
      try {
        const response = await fetch(panel ? "/admin/queues" : "/api/attention-count", {
          credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000)
        });
        if (!response.ok) return;
        let count;
        if (panel) {
          const page = new DOMParser().parseFromString(await response.text(), "text/html");
          const updated = page.getElementById("attention-panel");
          if (!updated || panel.contains(document.activeElement)) return;
          count = Number(updated.dataset.count);
          if (!panel.isEqualNode(updated)) panel.replaceWith(updated);
        } else {
          count = (await response.json()).count;
        }
        if (Number.isInteger(count)) {
          attentionBadge.textContent = String(count);
          attentionBadge.hidden = count === 0;
        }
      } catch { /* Keep the last successful count and queue. */ }
      finally { checking = false; }
    };
    setInterval(refreshAttention, 30000);
    window.addEventListener("focus", refreshAttention);
  }

  if (document.getElementById("media-queue")) {
    let polling = false;
    const pollMedia = async () => {
      const queue = document.getElementById("media-queue");
      if (document.hidden || pending.size || polling || queue.contains(document.activeElement)) return;
      polling = true;
      try {
        const params = new URLSearchParams(queue.dataset.scope);
        params.set("queue_revision", "true");
        const response = await fetch("/api/media-jobs?" + params, {credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000)});
        if (!response.ok || (await response.json()).revision === queue.dataset.revision) return;
        const html = await fetch("/admin/media-queue" + queue.dataset.scope, {credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000)});
        if (!html.ok) return;
        const replacement = new DOMParser().parseFromString(await html.text(), "text/html").getElementById("media-queue");
        if (replacement && !pending.size && !queue.contains(document.activeElement)) {
          queue.replaceWith(replacement);
          const count = document.querySelector("[data-queue-count]");
          if (count) {
            count.textContent = replacement.dataset.count;
            count.hidden = replacement.dataset.count === "0";
          }
        }
      } catch { /* Keep the last known state and the manual refresh link available. */ }
      finally { polling = false; }
    };
    setInterval(pollMedia, 3000);
  }

  // Media pickers: search, filter and sort a list of library files inside a form. The controls have no
  // name, so only the ticked files are submitted; files hidden by a filter stay ticked.
  document.querySelectorAll("[data-picker]").forEach((picker) => {
    const list = picker.querySelector("[data-picker-list]");
    if (!list) return;
    const items = [...list.children];
    const field = (selector) => picker.querySelector(selector);
    const rank = (item) => (item.dataset.rank === "" ? Infinity : Number(item.dataset.rank));
    const newest = (a, b) => b.dataset.created.localeCompare(a.dataset.created);
    const orders = {
      match: (a, b) => rank(a) - rank(b) || newest(a, b),
      newest,
      oldest: (a, b) => a.dataset.created.localeCompare(b.dataset.created),
      name: (a, b) => a.dataset.name.localeCompare(b.dataset.name),
      longest: (a, b) => Number(b.dataset.seconds) - Number(a.dataset.seconds),
    };
    let order = "";
    const update = () => {
      const words = (field("[data-picker-search]")?.value || "").toLowerCase().split(/\s+/).filter(Boolean);
      const filters = [...picker.querySelectorAll("[data-picker-filter]")].map((select) => [select.dataset.pickerFilter, select.value]);
      const chosenOnly = field("[data-picker-chosen-only]")?.checked;
      let shown = 0;
      let ticked = 0;
      items.forEach((item) => {
        const box = item.querySelector('input[type="checkbox"]');
        ticked += box.checked;
        const fits = filters.every(([key, wanted]) => {
          if (!wanted) return true;
          if (key !== "product") return item.dataset[key] === wanted;
          return wanted === "none" ? !item.dataset.products : item.dataset.products.split("|").includes(wanted);
        });
        item.hidden = !(fits && words.every((word) => item.dataset.text.includes(word)) && (!chosenOnly || box.checked));
        shown += !item.hidden;
      });
      const wanted = field("[data-picker-sort]")?.value || "newest";
      if (wanted !== order) {
        order = wanted;
        items.slice().sort(orders[wanted] || newest).forEach((item) => list.append(item));
      }
      const total = items.length;
      field("[data-picker-count]").textContent = shown === total ? `${total} file${total === 1 ? "" : "s"}` : `Showing ${shown} of ${total} files`;
      field("[data-picker-chosen]").textContent = ticked ? `${ticked} chosen` : "";
      field("[data-picker-empty]").hidden = shown > 0;
    };
    field("[data-picker-filters]").hidden = false;
    picker.addEventListener("input", update);
    picker.addEventListener("change", update);
    update();
  });

  // The asset library's filters apply as soon as a choice changes; the search box waits for Apply or Enter.
  document.querySelectorAll("form[data-auto-submit]").forEach((form) => {
    form.querySelectorAll("select").forEach((select) => select.addEventListener("change", () => form.requestSubmit()));
  });
  // A "tick all" box ticks every file on the page for the form it names.
  document.querySelectorAll("[data-tick-all]").forEach((all) => {
    all.addEventListener("change", () => {
      document.querySelectorAll(`input[type="checkbox"][form="${all.dataset.tickAll}"]`).forEach((box) => { box.checked = all.checked; });
    });
  });
  const libraryCompose = document.querySelector("[data-library-compose]");
  if (libraryCompose) {
    const composer = libraryCompose.href;
    function updatePostSelection() {
      const selected = document.querySelectorAll("[data-post-asset]:checked");
      const url = new URL(composer);
      selected.forEach((box) => url.searchParams.append("asset_id", box.value));
      libraryCompose.href = url.href;
      libraryCompose.textContent = selected.length
        ? `Create post with ${selected.length} ${selected.length === 1 ? "file" : "files"}` : "Create post";
    }
    document.getElementById("library").addEventListener("change", updatePostSelection);
    window.addEventListener("pageshow", updatePostSelection);
    updatePostSelection();
  }

  // A link to a closed part opens it, so the jump lands on that part's prompt and button.
  function openPart(hash) {
    let target;
    try { target = hash.length > 1 && document.getElementById(decodeURIComponent(hash.slice(1))); } catch { return; }
    if (target instanceof HTMLDetailsElement) target.open = true;
  }
  document.addEventListener("click", (event) => {
    const link = event.target instanceof Element && event.target.closest('a[href^="#"]');
    if (link) openPart(link.getAttribute("href"));
  });
  window.addEventListener("hashchange", () => openPart(location.hash));
  openPart(location.hash);
})();
// The Ad report prints, or saves as a PDF, from the browser's own dialog.
document.querySelectorAll("[data-print]").forEach((button) => {
  button.addEventListener("click", () => window.print());
});
