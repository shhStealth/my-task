"use strict";
/* My Task - single page app. No build step, no inline code (strict CSP), never uses innerHTML with data. */

// ------------------------------------------------------------------ helpers
const $app = document.getElementById("app");
const state = { me: null, partnerships: [] };

function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value" || k === "checked" || k === "selected" || k === "disabled") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  const add = (c) => {
    if (c == null || c === false) return;
    if (Array.isArray(c)) c.forEach(add);
    else el.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  };
  children.forEach(add);
  return el;
}

/** Like replaceChildren, but flattens nested arrays and skips null/false. */
function fill(el, ...children) {
  el.replaceChildren(...children.flat(Infinity).filter((c) => c != null && c !== false));
}

async function api(method, path, body) {
  const opts = { method, headers: { "X-MyTask": "1" }, credentials: "same-origin" };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  if (r.status === 401 && path !== "/api/login") { state.me = null; route(); throw new Error("Please log in"); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (r.status === 423 && data?.detail === "vault_locked" && path !== "/api/vault/unlock") {
    if (await unlockDialog()) return api(method, path, body);
    throw new Error("Photos & videos are locked");
  }
  if (!r.ok) {
    let msg = data?.detail ?? r.statusText;
    if (Array.isArray(msg)) msg = msg.map((d) => (d.msg || "").replace(/^Value error, /, "")).join("; ");
    throw new Error(msg);
  }
  return data;
}
const GET = (p) => api("GET", p), POST = (p, b = {}) => api("POST", p, b),
  PATCH = (p, b) => api("PATCH", p, b), DEL = (p) => api("DELETE", p);

function toast(msg, error = false) {
  const t = h("div", { class: "toast" + (error ? " error" : "") }, msg);
  document.getElementById("toasts").appendChild(t);
  setTimeout(() => t.remove(), error ? 6000 : 3000);
}
const fail = (e) => toast(e.message || String(e), true);

/** Wraps an async click handler: disables the button while running, toasts errors. */
function act(fn) {
  return async (ev) => {
    const btn = ev?.currentTarget;
    if (btn) btn.disabled = true;
    try { await fn(ev); } catch (e) { fail(e); } finally { if (btn) btn.disabled = false; }
  };
}

function formData(form) {
  const out = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    if (el.type === "checkbox") {
      if (el.dataset.multi) { (out[el.name] ||= []); if (el.checked) out[el.name].push(Number(el.value)); }
      else out[el.name] = el.checked;
    } else if (el.type === "number") out[el.name] = el.value === "" ? null : Number(el.value);
    else out[el.name] = el.value === "" && el.dataset.nullable ? null : el.value;
  }
  return out;
}

function modal(title, body) {
  const dlg = h("dialog", {},
    h("div", { class: "dlg-head" }, h("h3", {}, title),
      h("button", { class: "ghost", "aria-label": "Close", onclick: () => dlg.close() }, "✕")),
    h("div", { class: "dlg-body" }, body));
  dlg.addEventListener("close", () => dlg.remove());
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
  document.body.appendChild(dlg);
  dlg.showModal();
  return dlg;
}

function confirmDlg(message, okLabel = "Confirm", danger = true) {
  return new Promise((resolve) => {
    let ok = false;
    const dlg = modal("Are you sure?", [
      h("p", {}, message),
      h("div", { class: "row", style: null }, h("div", { class: "spacer" }),
        h("button", { onclick: () => dlg.close() }, "Cancel"),
        h("button", { class: danger ? "primary danger" : "primary", onclick: () => { ok = true; dlg.close(); } }, okLabel)),
    ]);
    dlg.addEventListener("close", () => resolve(ok));
  });
}

const DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const fmtDate = (iso) => iso ? new Date(iso + "T12:00:00").toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" }) : "";
const addDays = (iso, n) => { const d = new Date(iso + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
const fmtDateTime = (iso) => iso ? new Date(iso.endsWith("Z") || iso.includes("+") ? iso : iso + "Z").toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "";
const PROOF = { checkbox: "☑ Checkbox", photo: "📷 Photo", video: "🎥 Video", media: "📷/🎥 Photo or video" };
const PERIOD = { day: "day", week: "week", month: "month" };
const STATUS = {
  pending: ["Open", ""], completed: ["Completed", "ok"], auto_completed: ["Skipped (reward)", "ok"],
  rejected: ["Rejected", "bad"], missed: ["Missed", "warn"],
};
function recurrenceText(t) {
  switch (t.recurrence) {
    case "once": return t.due_date ? `One-time, due ${fmtDate(t.due_date)}` : "One-time";
    case "daily": return "Every day";
    case "weekly": return "Once a week";
    case "monthly": return "Once a month";
    case "days": return "Every " + t.weekdays.map((d) => DOW[d]).join(", ");
    case "anytime": return `Anytime (up to ${t.max_per_day}× a day)`;
  }
}
function dueText(o, today, day) {
  if (o.task.recurrence === "anytime") {
    const n = o.task.max_per_day;
    return n > 1 ? `Anytime · ${o.remaining_today} of ${n} left ${day ? "that day" : "today"}` : "Anytime";
  }
  if (!o.window_end) return "No due date";
  if (o.window_end < today) return "Was due " + fmtDate(o.window_end);
  if (o.window_end === today) return "Due today";
  return "Due by " + fmtDate(o.window_end);
}
const pts = (n) => h("span", { class: "pill points" }, `${n} pt${n === 1 ? "" : "s"}`);
const statusPill = (s) => h("span", { class: "pill " + STATUS[s][1] }, STATUS[s][0]);

async function loadPartnerships() { state.partnerships = await GET("/api/partnerships"); return state.partnerships; }
const owned = () => state.partnerships.filter((p) => p.role === "owner" && p.status === "active");
const other = (p) => (p.role === "owner" ? p.member : p.owner);

// ------------------------------------------------------------------ vault (encrypted evidence)

/** Ask for the user's password (or the recovery key) to unlock evidence after a server restart. */
function unlockDialog() {
  return new Promise((resolve) => {
    let ok = false;
    const pw = h("input", { type: "password", autocomplete: "current-password", placeholder: "Your password" });
    const rk = h("input", { placeholder: "XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX", autocomplete: "off" });
    const useRecovery = h("details", {}, h("summary", { class: "small muted" }, "Use the recovery key instead"), h("div", { class: "field" }, rk));
    const form = h("form", {},
      h("p", { class: "small muted" }, "The server was restarted, so photos and videos are locked. Enter your password to unlock them."),
      h("div", { class: "field" }, pw), useRecovery,
      h("button", { class: "primary", type: "submit" }, "🔓 Unlock"));
    form.addEventListener("submit", act(async (ev) => {
      ev.preventDefault();
      const body = useRecovery.open && rk.value ? { recovery_key: rk.value } : { password: pw.value };
      state.me = await api("POST", "/api/vault/unlock", body);
      ok = true; dlg.close(); toast("Unlocked");
    }));
    const dlg = modal("Unlock photos & videos", form);
    dlg.addEventListener("close", () => resolve(ok));
    pw.focus();
  });
}

function showRecoveryKey(code) {
  return new Promise((resolve) => {
    const done = h("button", { class: "primary", disabled: true, onclick: () => dlg.close() }, "Continue");
    const tick = h("input", { type: "checkbox", onchange: () => { done.disabled = !tick.checked; } });
    const dlg = modal("Save your recovery key", [
      h("p", {}, "Photos and videos are encrypted with your users' passwords. If every password is forgotten, this key is the only way to get them back."),
      h("pre", { class: "recovery" }, code),
      h("div", { class: "row" }, h("button", { onclick: act(async () => { await navigator.clipboard.writeText(code); toast("Copied"); }) }, "Copy")),
      h("p", { class: "small muted" }, "Store it somewhere safe, like your password manager. It won't be shown again (an admin can generate a new one)."),
      h("label", { class: "inline" }, tick, "I've saved it"), h("div", {}, done),
    ]);
    dlg.addEventListener("cancel", (e) => e.preventDefault());
    dlg.addEventListener("close", () => resolve());
  });
}

function lockedBanner() {
  return state.me?.vault_locked ? h("div", { class: "notice info row between" },
    h("span", {}, "🔒 Photos & videos are locked since the server restarted."),
    h("button", { class: "sm", onclick: async () => { if (await unlockDialog()) route(); } }, "Unlock")) : null;
}

// ------------------------------------------------------------------ evidence

function thumbMedia(e) {
  const src = `/api/evidence/${e.id}`;
  const isVideo = e.mime.startsWith("video/");
  return { isVideo, media: isVideo ? h("video", { src: src + "#t=0.1", preload: "metadata", muted: true, playsinline: true })
    : h("img", { src, alt: "Evidence", loading: "lazy" }) };
}

function evidenceThumbs(o, { canDelete = false, onChange } = {}) {
  if (!o.evidence.length) return null;
  if (state.me.vault_locked) {
    return h("div", { class: "thumbs" }, o.evidence.map(() => h("div", {
      class: "thumb locked", title: "Locked", onclick: async () => { if (await unlockDialog()) route(); },
    }, "🔒")));
  }
  return h("div", { class: "thumbs" }, o.evidence.map((e, i) => {
    const src = `/api/evidence/${e.id}`;
    const { media, isVideo } = thumbMedia(e);
    return h("div", { class: "thumb", onclick: () => viewEvidence(o.evidence, i) }, media, isVideo && h("span", { class: "play" }, "▶"),
      canDelete && h("button", {
        class: "x", title: "Delete", onclick: act(async (ev) => {
          ev.stopPropagation();
          if (!(await confirmDlg("Permanently delete this file?", "Delete"))) return;
          await DEL(src); toast("Deleted"); onChange?.();
        }),
      }, "✕"));
  }));
}

/** Full-screen viewer. Step through `items` by swiping, with the arrow buttons or the arrow keys; tapping
 *  the photo hides the controls. `more` (optional) loads further items onto the end of the array. */
function viewEvidence(items, index = 0, more = null) {
  const title = h("div", { class: "viewer-title" });
  const stage = h("div", { class: "viewer-stage" });
  const step = (n) => { if (items[index + n]) { index += n; show(); } };
  const prev = h("button", { class: "viewer-step prev", "aria-label": "Previous", onclick: () => step(-1) }, "‹");
  const next = h("button", { class: "viewer-step next", "aria-label": "Next", onclick: () => step(1) }, "›");
  const controls = () => {
    const e = items[index];
    fill(title, e.task_title && h("b", {}, e.task_title), h("div", { class: "small" },
      [e.uploader?.display_name, fmtDateTime(e.created_at), items.length > 1 && `${index + 1} / ${items.length}`].filter(Boolean).join(" · ")));
    prev.hidden = index === 0;
    next.hidden = index === items.length - 1;
  };
  const show = () => {
    const e = items[index], src = `/api/evidence/${e.id}`;
    fill(stage, e.mime.startsWith("video/") ? h("video", { src, controls: true, autoplay: true, playsinline: true }) : h("img", { src, alt: "Evidence", draggable: "false" }));
    controls();
    if (more && index === items.length - 1) more().then(controls, fail);
  };
  const box = h("div", { class: "viewer-box" }, stage,
    h("div", { class: "viewer-head" }, title, h("button", { class: "viewer-close", "aria-label": "Close", onclick: () => dlg.close() }, "✕")),
    prev, next);
  const dlg = h("dialog", { class: "viewer", "aria-label": "Evidence" }, box);

  // Phones: the address bar and pinch-zoom change what is visible, so follow the visible area.
  const vv = window.visualViewport;
  const zoomed = () => !!vv && vv.scale > 1.01;
  const fit = () => {
    dlg.classList.toggle("zoomed", zoomed());
    if (zoomed()) return;
    dlg.style.top = `${vv.offsetTop}px`;
    dlg.style.height = `${vv.height}px`;
  };

  let start = null, swiped = false;
  const slide = (dx) => { if (stage.firstChild) stage.firstChild.style.transform = dx ? `translateX(${dx}px)` : ""; };
  stage.addEventListener("touchstart", (e) => {
    const t = e.touches[0], r = stage.getBoundingClientRect();
    const onPlayerBar = e.target.tagName === "VIDEO" && t.clientY > r.bottom - 90; // leave seeking alone
    swiped = false;
    start = e.touches.length === 1 && !zoomed() && !onPlayerBar ? { x: t.clientX, y: t.clientY } : null;
    if (!start) slide(0);
  }, { passive: true });
  stage.addEventListener("touchmove", (e) => { if (start) slide(e.touches[0].clientX - start.x); }, { passive: true });
  stage.addEventListener("touchend", (e) => {
    if (!start) return;
    const dx = e.changedTouches[0].clientX - start.x, dy = e.changedTouches[0].clientY - start.y;
    start = null;
    slide(0);
    swiped = Math.abs(dx) > 10;
    if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy)) step(dx < 0 ? 1 : -1);
  });
  stage.addEventListener("touchcancel", () => { start = null; slide(0); });
  stage.addEventListener("click", (e) => { if (!swiped && e.target.tagName !== "VIDEO") box.classList.toggle("bare"); });
  dlg.addEventListener("keydown", (e) => {
    if (e.target.tagName === "VIDEO") return; // the player uses the arrow keys to seek
    if (e.key === "ArrowLeft") step(-1);
    if (e.key === "ArrowRight") step(1);
  });

  // Leaving full screen (e.g. Android's back gesture) also closes the viewer.
  const onFullscreen = () => { if (!document.fullscreenElement) dlg.close(); };
  dlg.addEventListener("close", () => {
    document.removeEventListener("fullscreenchange", onFullscreen);
    vv?.removeEventListener("resize", fit);
    vv?.removeEventListener("scroll", fit);
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    dlg.remove();
  });
  show();
  document.body.appendChild(dlg);
  dlg.showModal();
  if (vv) { fit(); vv.addEventListener("resize", fit); vv.addEventListener("scroll", fit); }
  // Real full screen on touch devices. iPhones don't support it for pages; there it fills the browser window.
  if (matchMedia("(pointer: coarse)").matches && box.requestFullscreen) {
    box.requestFullscreen({ navigationUI: "hide" })
      .then(() => { if (dlg.open) document.addEventListener("fullscreenchange", onFullscreen); else document.exitFullscreen().catch(() => {}); }, () => {});
  }
}

function uploadFile(occId, file, onProgress, day) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/occurrences/${occId}/evidence` + (day ? `?day=${day}` : ""));
    xhr.setRequestHeader("X-MyTask", "1");
    xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onload = async () => {
      let d = null; try { d = JSON.parse(xhr.responseText); } catch { /* empty */ }
      if (xhr.status === 423 && d?.detail === "vault_locked") {
        if (await unlockDialog()) uploadFile(occId, file, onProgress, day).then(resolve, reject);
        else reject(new Error("Photos & videos are locked"));
        return;
      }
      xhr.status < 300 ? resolve(d) : reject(new Error(d?.detail || `Upload failed (${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error("Upload failed - network error"));
    xhr.send(file);
  });
}

// ------------------------------------------------------------------ occurrence card

function occurrenceCard(o, today, { onChange, mode = "assignee", day }) {
  const t = o.task;
  const awaiting = o.late && !o.approved && o.status === "completed";
  const card = h("div", { class: `card kind-${t.kind}` + (o.status === "rejected" ? " rejected" : "") });
  const head = h("div", { class: "row between" },
    h("div", {}, h("h3", {}, t.title),
      h("div", { class: "small muted" },
        mode === "assignee" ? `From ${t.assigner.display_name}` : `${t.assignee.display_name}`,
        " · ", o.open ? dueText(o, today, day) : o.completed_at ? fmtDateTime(o.completed_at) : `${fmtDate(o.window_start)}${o.window_end && o.window_end !== o.window_start ? " – " + fmtDate(o.window_end) : ""}`)),
    h("div", { class: "row" },
      t.kind === "special" && h("span", { class: "pill warn" }, "Special"),
      t.kind === "reward" && h("span", { class: "pill ok" }, "Reward task"),
      t.proof !== "checkbox" && h("span", { class: "pill" }, PROOF[t.proof]),
      mode === "assignee" && o.open ? pts(t.points) : (o.status !== "pending" && statusPill(o.status)),
      o.late && h("span", { class: "pill" }, `Late, for ${fmtDate(o.completed_on)}`),
      awaiting && h("span", { class: "pill warn" }, "Awaiting approval"),
      o.approved && h("span", { class: "pill ok" }, "✓ Approved"),
      o.points_awarded > 0 && !o.open && (awaiting ? h("span", { class: "pill" }, `+${o.points_awarded} if approved`) : pts(o.points_awarded))));
  card.append(head);
  if (t.description) card.append(h("p", { class: "small" }, t.description));
  if (o.status === "rejected" && o.reject_reason) card.append(h("div", { class: "notice" }, "Rejected: ", o.reject_reason));
  else if (o.status === "rejected") card.append(h("div", { class: "notice" }, "Rejected - please redo this task."));
  if (o.note) card.append(h("p", { class: "small muted" }, "Note: ", o.note));
  card.append(evidenceThumbs(o, { canDelete: (o.can_complete) || mode === "assigner", onChange }) || "");

  if (o.can_complete) {
    const note = h("input", { placeholder: "Add a note (optional)", maxlength: "2000" });
    const actions = h("div", { class: "row" });
    if (t.proof !== "checkbox") {
      const accept = { photo: "image/*", video: "video/*", media: "image/*,video/*" }[t.proof];
      const bar = h("div", {});
      const input = h("input", { type: "file", accept, multiple: true, hidden: true });
      input.addEventListener("change", async () => {
        for (const file of input.files) {
          const prog = h("div", {}); bar.replaceChildren(h("div", { class: "small muted" }, `Encrypting & uploading ${file.name}…`), h("div", { class: "upload-bar" }, prog));
          try { await uploadFile(o.id, file, (f) => { prog.style.width = `${Math.round(f * 100)}%`; }, day); }
          catch (e) { fail(e); }
        }
        bar.replaceChildren(); onChange();
      });
      actions.append(h("button", { onclick: () => input.click() }, t.proof === "video" ? "🎥 Add video" : t.proof === "photo" ? "📷 Add photo" : "📎 Add photo/video"), input);
      card.append(bar);
    }
    const hasProof = t.proof === "checkbox" || o.evidence.some((e) => t.proof === "media" || e.mime.startsWith(t.proof === "photo" ? "image/" : "video/"));
    actions.append(h("button", {
      class: "primary", disabled: !hasProof, title: hasProof ? "" : "Upload evidence first",
      onclick: act(async () => {
        await POST(`/api/occurrences/${o.id}/complete`, { note: note.value, day: day || null });
        toast(day ? `Sent to ${t.assigner.display_name} for approval` : t.points && t.kind === "normal" ? `Nice! +${t.points} points` : "Marked complete"); onChange();
      }),
    }, day ? "✓ Complete for this day" : "✓ Mark complete"));
    card.append(h("div", { class: "stack" }, note, actions));
  }
  if (o.can_reject || o.can_approve) {
    card.append(h("div", { class: "row" }, o.can_approve && h("button", {
      class: "sm primary", onclick: act(async () => { await POST(`/api/occurrences/${o.id}/approve`); toast("Approved"); onChange(); }),
    }, "✓ Approve"), o.can_reject && h("button", {
      class: "sm danger", onclick: () => {
        const reason = h("textarea", { placeholder: "Why? (shown to " + t.assignee.display_name + ")" });
        const dlg = modal("Reject completion", [
          h("p", { class: "small muted" }, awaiting ? "No points will be given. They can redo it and send it again." : "Points will be removed. They can redo it and send it again."),
          h("div", { class: "field" }, reason),
          h("button", { class: "primary", onclick: act(async () => { await POST(`/api/occurrences/${o.id}/reject`, { reason: reason.value }); dlg.close(); toast("Rejected"); onChange(); }) }, "Reject"),
        ]);
      },
    }, "Reject")));
  }
  return card;
}

// ------------------------------------------------------------------ views

function progressBlock(p) {
  const { earned, target, period_end, prorated, days, full_days, full_target } = p.progress;
  const pct = target ? Math.min(100, Math.round((earned / target) * 100)) : 100;
  return h("div", { class: "card" },
    h("div", { class: "row between" },
      h("div", {}, h("div", { class: "small muted" }, p.role === "member" ? `Your target from ${p.owner.display_name}` : `${p.member.display_name}'s target`),
        h("div", { class: "stat" }, `${earned} / ${target} pts`)),
      h("div", { class: "small muted" }, `this ${PERIOD[p.target_period]} · ends ${fmtDate(period_end)}`)),
    prorated && h("p", { class: "small muted" }, `First ${PERIOD[p.target_period]} is partial (${days} of ${full_days} days), so the ${full_target}-point target is scaled down to ${target}. The full target applies from the next ${PERIOD[p.target_period]}.`),
    h("div", { class: "progress" + (earned >= target ? " done" : "") }, h("div", { style: null, "data-w": pct })),
    h("div", { class: "row small muted" },
      h("span", {}, `${p.role === "member" ? "Your" : p.member.display_name + "'s"} reward points: `, h("b", {}, p.balances.member)),
      h("span", {}, `· ${p.role === "owner" ? "Your" : p.owner.display_name + "'s"} special points: `, h("b", {}, p.balances.owner))));
}
function applyBars(root) { root.querySelectorAll("[data-w]").forEach((el) => { el.style.width = el.dataset.w + "%"; }); }

/** ‹ date › bar for moving between today and earlier days. */
function dayBar(main, day, today) {
  const go = (d) => (d < today ? viewDay(main, d) : viewToday(main)).catch(fail);
  const input = h("input", { type: "date", "aria-label": "Day", max: today, value: day, onchange: () => { if (input.value) go(input.value); } });
  return h("div", { class: "row nowrap daybar" },
    h("button", { "aria-label": "Previous day", onclick: () => go(addDays(day, -1)) }, "‹"), input,
    h("button", { "aria-label": "Next day", disabled: day >= today, onclick: () => go(addDays(day, 1)) }, "›"));
}

async function viewDay(main, day) {
  const data = await GET(`/api/day/${day}`);
  const opts = { day, onChange: () => viewDay(main, day).catch(fail) };
  fill(main,
    h("div", { class: "row between page-head" }, h("h1", {}, fmtDate(day)), dayBar(main, day, data.today)),
    lockedBanner(),
    h("p", { class: "small muted" }, "Catching up on an earlier day. What you complete here is sent for approval, and the points count towards that day's period once it's approved. ",
      h("a", { href: "#/today", onclick: (e) => { e.preventDefault(); viewToday(main).catch(fail); } }, "Back to today")),
    h("h2", {}, `Not done (${data.open.length})`),
    data.open.length ? data.open.map((o) => occurrenceCard(o, data.today, opts)) : h("div", { class: "empty" }, "Nothing left to do for this day."),
    data.done.length ? [h("h2", {}, "Done for this day"), data.done.map((o) => occurrenceCard(o, data.today, opts))] : null,
  );
}

async function viewToday(main) {
  const [data, ps] = await Promise.all([GET("/api/today"), loadPartnerships()]);
  const pending = ps.filter((p) => p.awaiting_me);
  fill(main, 
    h("div", { class: "row between page-head" }, h("h1", {}, "Today"), dayBar(main, data.today, data.today)),
    lockedBanner(),
    data.sent_back.map((s) => h("div", { class: "notice row between" }, h("span", {}, `“${s.title}” (${fmtDate(s.day)}) was sent back.`),
      h("button", { class: "sm", onclick: () => viewDay(main, s.day).catch(fail) }, "Redo it"))),
    pending.map((p) => h("div", { class: "notice info" }, `${other(p).display_name} sent you a connection request. `, h("a", { href: "#/people" }, "Review →"))),
    ps.filter((p) => p.role === "member" && p.status === "active").map(progressBlock),
    h("h2", {}, `To do (${data.open.length})`),
    data.open.length ? data.open.map((o) => occurrenceCard(o, data.today, { onChange: () => viewToday(main) }))
      : h("div", { class: "empty" }, "Nothing to do right now. 🎉"),
    data.done.length ? [h("h2", {}, "Done this week"), data.done.map((o) => occurrenceCard(o, data.today, { onChange: () => viewToday(main) }))] : null,
  );
  applyBars(main);
}

async function viewReview(main) {
  const [data, ps] = await Promise.all([GET("/api/review"), loadPartnerships()]);
  const today = data.today;
  const isLate = (o) => o.late && o.can_approve;
  const late = data.recent.filter(isLate), recent = data.recent.filter((o) => !isLate(o));
  fill(main, 
    h("h1", {}, "Review"),
    lockedBanner(),
    ps.filter((p) => p.role === "owner" && p.status === "active").map(progressBlock),
    late.length ? [h("h2", {}, `Late, waiting for your approval (${late.length})`),
      h("p", { class: "small muted" }, "Completed for an earlier day. The points only count if you approve."),
      late.map((o) => occurrenceCard(o, today, { mode: "assigner", onChange: () => viewReview(main) }))] : null,
    h("h2", {}, "Recent results"),
    recent.length ? recent.map((o) => occurrenceCard(o, today, { mode: "assigner", onChange: () => viewReview(main) }))
      : h("div", { class: "empty" }, "No completed tasks yet."),
    h("h2", {}, `Still open (${data.waiting.length})`),
    data.waiting.length ? data.waiting.map((o) => occurrenceCard(o, today, { mode: "assigner", onChange: () => viewReview(main) }))
      : h("div", { class: "empty" }, "Nothing outstanding."),
  );
  applyBars(main);
}

async function viewGallery(main) {
  const items = [];
  const grid = h("div", {});
  const moreBtn = h("button", { onclick: act(() => load()) }, "Load more");
  let month = null, tiles = null, loading = null;
  const load = () => (loading ||= loadPage().finally(() => { loading = null; }));
  const more = async () => { if (!moreBtn.hidden) await load(); };
  const loadPage = async () => {
    const last = items[items.length - 1];
    const data = await GET("/api/gallery" + (last ? `?before=${last.id}` : ""));
    for (const e of data.items) {
      const i = items.push(e) - 1;
      const label = new Date(e.created_at.endsWith("Z") || e.created_at.includes("+") ? e.created_at : e.created_at + "Z").toLocaleDateString(undefined, { month: "long", year: "numeric" });
      if (label !== month) { month = label; tiles = h("div", { class: "gallery" }); grid.append(h("h2", {}, label), tiles); }
      const { media, isVideo } = thumbMedia(e);
      tiles.append(h("button", { class: "tile", onclick: () => viewEvidence(items, i, more) },
        h("div", { class: "thumb" }, media, isVideo && h("span", { class: "play" }, "▶")),
        h("div", { class: "tile-title" }, e.task_title),
        h("div", { class: "small muted" }, `${e.uploader.display_name} · ${fmtDateTime(e.created_at)}`)));
    }
    moreBtn.hidden = !data.more;
  };
  if (state.me.vault_locked) {
    fill(main, h("h1", {}, "Gallery"), lockedBanner());
    return;
  }
  await load();
  fill(main, h("h1", {}, "Gallery"),
    items.length ? [h("p", { class: "small muted" }, "Every photo and video from tasks you assigned or were assigned, newest first."), grid, moreBtn]
      : h("div", { class: "empty" }, "No photos or videos yet."));
}

function taskForm({ partnerships, task, fixedOnce = false, onSubmit, submitLabel = "Save" }) {
  const edit = !!task;
  const recur = h("select", { name: "recurrence", disabled: fixedOnce || (edit && task.kind !== "normal") },
    ["once", "daily", "weekly", "monthly", "days", "anytime"].map((v) => h("option", { value: v, selected: (task?.recurrence || "daily") === v && !fixedOnce || (fixedOnce && v === "once") },
      { once: "One-time", daily: "Daily", weekly: "Weekly (any day that week)", monthly: "Monthly (any day that month)", days: "Specific days of the week", anytime: "Anytime (no due date)" }[v])));
  const days = h("div", { class: "field" }, h("label", {}, "Days"),
    DOW.map((d, i) => h("label", { class: "inline" }, h("input", { type: "checkbox", name: "weekdays", value: i, "data-multi": "1", checked: task?.weekdays?.includes(i) }), d)));
  const due = h("div", { class: "field" }, h("label", {}, "Due date (optional)"), h("input", { type: "date", name: "due_date", "data-nullable": "1", value: task?.due_date || "" }));
  const start = h("div", { class: "field" }, h("label", {}, "Starts"), h("input", { type: "date", name: "start_date", "data-nullable": "1", value: task?.start_date || "" }));
  const maxPerDay = h("div", { class: "field" }, h("label", {}, "Max times per day"),
    h("input", { type: "number", name: "max_per_day", min: "1", max: "50", value: task?.max_per_day ?? 1 }),
    h("div", { class: "small muted" }, "Points are earned for each completion, up to this many per day."));
  const sync = () => {
    maxPerDay.hidden = recur.value !== "anytime";
    days.hidden = recur.value !== "days";
    due.hidden = recur.value !== "once";
  };
  recur.addEventListener("change", sync);
  const form = h("form", {},
    partnerships && h("div", { class: "field" }, h("label", {}, "Assign to"),
      h("select", { name: "partnership_id" }, partnerships.map((p) => h("option", { value: p.id }, p.member.display_name)))),
    h("div", { class: "field" }, h("label", {}, "Task"), h("input", { name: "title", required: true, maxlength: "200", value: task?.title || "", placeholder: "e.g. Go for a 30 min run" })),
    h("div", { class: "field" }, h("label", {}, "Details"), h("textarea", { name: "description", maxlength: "5000" }, task?.description || "")),
    h("div", { class: "fields-2" },
      !fixedOnce && h("div", { class: "field" }, h("label", {}, "Points"), h("input", { type: "number", name: "points", min: "0", value: task?.points ?? 5, disabled: task && task.kind !== "normal" })),
      h("div", { class: "field" }, h("label", {}, "To complete, they must…"),
        h("select", { name: "proof" }, Object.entries({ checkbox: "Tick a checkbox", photo: "Upload a photo", video: "Upload a video", media: "Upload a photo or video" })
          .map(([v, l]) => h("option", { value: v, selected: (task?.proof || "checkbox") === v }, l))))),
    h("div", { class: "fields-2" }, h("div", { class: "field" }, h("label", {}, "Repeats"), recur), start),
    days, due, maxPerDay,
    edit && h("p", { class: "small muted" }, "Changes apply from today on. Past results and points already earned stay as they are."),
    h("button", { class: "primary", type: "submit" }, submitLabel));
  form.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    const d = formData(form);
    if (d.partnership_id) d.partnership_id = Number(d.partnership_id);
    if (fixedOnce) d.recurrence = "once";
    await onSubmit(d);
  }));
  sync();
  return form;
}

function newTaskDialog(onDone) {
  const ps = owned();
  if (!ps.length) { toast("First add someone on the People page", true); location.hash = "#/people"; return; }
  const dlg = modal("New task", taskForm({
    partnerships: ps, submitLabel: "Create task",
    onSubmit: async (d) => { await POST("/api/tasks", d); dlg.close(); toast("Task created"); onDone(); },
  }));
}

function taskRow(t, managed, onChange) {
  return h("div", { class: `card kind-${t.kind}` },
    h("div", { class: "row between" },
      h("div", {}, h("h3", {}, t.title),
        h("div", { class: "small muted" }, managed ? `For ${t.assignee.display_name}` : `From ${t.assigner.display_name}`, " · ", recurrenceText(t),
          t.next_due ? ` · next ${fmtDate(t.next_due)}` : "")),
      h("div", { class: "row" }, t.proof !== "checkbox" && h("span", { class: "pill" }, PROOF[t.proof]), t.kind === "normal" && pts(t.points),
        t.kind === "special" && h("span", { class: "pill warn" }, "Special"), t.kind === "reward" && h("span", { class: "pill ok" }, "Reward task"))),
    t.description && h("p", { class: "small" }, t.description),
    h("div", { class: "row" },
      h("button", { class: "sm", onclick: () => historyDialog(t.id) }, "History"),
      managed && t.active && h("button", {
        class: "sm", onclick: () => {
          const dlg = modal("Edit task", taskForm({
            task: t, onSubmit: async (d) => {
              const body = { title: d.title, description: d.description, proof: d.proof, recurrence: d.recurrence, start_date: d.start_date };
              if (t.kind === "normal") body.points = d.points;
              if (d.recurrence === "days") body.weekdays = d.weekdays;
              if (d.recurrence === "once") body.due_date = d.due_date;
              if (d.recurrence === "anytime") body.max_per_day = d.max_per_day;
              await PATCH(`/api/tasks/${t.id}`, body); dlg.close(); toast("Saved"); onChange();
            },
          }));
        },
      }, "Edit"),
      managed && t.active && h("button", {
        class: "sm danger", onclick: act(async () => {
          if (!(await confirmDlg("Archive this task? Open instances (and any evidence attached to them) are removed. History is kept.", "Archive"))) return;
          await DEL(`/api/tasks/${t.id}`); toast("Archived"); onChange();
        }),
      }, "Archive")));
}

async function historyDialog(tid) {
  try {
    const d = await GET(`/api/tasks/${tid}/history`);
    const today = d.today;
    const reload = () => { dlg.close(); historyDialog(tid); };
    const dlg = modal(d.task.title, d.occurrences.length
      ? d.occurrences.map((o) => occurrenceCard(o, today, { mode: d.task.assigner.id === state.me.id ? "assigner" : "assignee", onChange: reload }))
      : h("div", { class: "empty" }, "No history yet."));
  } catch (e) { fail(e); }
}

async function viewTasks(main, tab = "managed") {
  await loadPartnerships();
  const [list, archived] = await Promise.all([GET(`/api/tasks?scope=${tab}`), tab === "managed" ? GET("/api/tasks?scope=managed&archived=true") : []]);
  const rerender = () => viewTasks(main, tab);
  fill(main, 
    h("div", { class: "row between" }, h("h1", {}, "Tasks"), owned().length ? h("button", { class: "primary", onclick: () => newTaskDialog(rerender) }, "+ New task") : null),
    h("div", { class: "tabs" },
      h("button", { class: tab === "managed" ? "active" : "", onclick: () => viewTasks(main, "managed") }, "I assigned"),
      h("button", { class: tab === "mine" ? "active" : "", onclick: () => viewTasks(main, "mine") }, "Assigned to me")),
    list.length ? list.map((t) => taskRow(t, tab === "managed", rerender))
      : h("div", { class: "empty" }, tab === "managed" ? (owned().length ? "You haven't assigned any tasks yet." : "Add someone on the People page to start assigning tasks.") : "No one has assigned you tasks."),
    archived.length ? [h("h2", { class: "muted" }, "Archived"), archived.map((t) => taskRow(t, true, rerender))] : null,
  );
}

// ---- rewards

async function viewRewards(main, pid) {
  const ps = (await loadPartnerships()).filter((p) => p.status === "active");
  if (!ps.length) { fill(main, h("h1", {}, "Points & rewards"), h("div", { class: "empty" }, "No active partnerships yet. Set one up on the People page.")); return; }
  pid = Number(pid) || ps[0].id;
  const [data, ledger] = await Promise.all([GET(`/api/partnerships/${pid}/rewards`), GET(`/api/partnerships/${pid}/ledger`)]);
  const p = data.partnership;
  const myAccount = p.role; // "owner" or "member"
  const myBalance = p.balances[myAccount];
  const rerender = () => viewRewards(main, pid);
  const label = (x) => (x.role === "owner" ? `${x.member.display_name} (you assign)` : `${x.owner.display_name} (assigns you)`);

  const shop = data.items.filter((i) => i.buyer === myAccount);
  const theirs = data.items.filter((i) => i.buyer !== myAccount);
  fill(main, 
    h("h1", {}, "Points & rewards"),
    ps.length > 1 && h("div", { class: "tabs" }, ps.map((x) => h("button", { class: x.id === pid ? "active" : "", onclick: () => viewRewards(main, x.id) }, label(x)))),
    progressBlock(p),
    h("div", { class: "card" },
      h("div", { class: "small muted" }, myAccount === "member" ? "Your reward points (from beating your target)" : `Your special points (from ${p.member.display_name} missing their target)`),
      h("div", { class: "stat" }, `${myBalance} pts`)),
    h("div", { class: "row between" }, h("h2", {}, myAccount === "member" ? "Spend your points" : "Spend special points"),
      p.role === "owner" && h("button", { class: "sm", onclick: () => rewardDialog(p, null, rerender) }, "+ Add reward")),
    shop.length ? h("div", { class: "grid" }, shop.map((i) => rewardCard(i, p, myBalance, rerender))) : h("div", { class: "empty" }, "Nothing available."),
    p.role === "owner" && [h("h2", {}, `${p.member.display_name}'s rewards`), h("div", { class: "grid" }, theirs.map((i) => rewardCard(i, p, null, rerender)))],
    h("h2", {}, "Purchases"),
    data.purchases.length ? h("div", {}, data.purchases.map((x) => purchaseRow(x, p, rerender))) : h("div", { class: "empty" }, "No purchases yet."),
    h("h2", {}, "Points history"),
    ledger.length ? h("div", { class: "card" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Account"), h("th", {}, "Change"), h("th", {}, "Reason"))),
      h("tbody", {}, ledger.map((l) => h("tr", {}, h("td", { class: "muted" }, fmtDateTime(l.created_at)),
        h("td", {}, l.account === "member" ? `${p.member.display_name} (rewards)` : `${p.owner.display_name} (special)`),
        h("td", { class: l.amount > 0 ? "amount-pos" : "amount-neg" }, (l.amount > 0 ? "+" : "") + l.amount), h("td", {}, l.reason))))))
      : h("div", { class: "empty" }, "Points are settled at the end of each period."),
  );
  applyBars(main);
}

const REWARD_TYPES = {
  auto_complete: "Skip a task (auto-complete)", assign_to_owner: "Assign a task to the assigner",
  special_task: "Assign a special task", custom: "Custom reward (fulfilled in real life)",
};

function rewardCard(i, p, balance, onChange) {
  const canBuy = balance != null && i.active;
  return h("div", { class: "card" },
    h("div", { class: "row between" }, h("h3", {}, i.name), h("span", { class: "pill points" }, `${i.cost} pts`)),
    h("p", { class: "small muted" }, i.description || REWARD_TYPES[i.type]),
    !i.active && h("p", { class: "small" }, h("span", { class: "pill" }, "Disabled")),
    h("div", { class: "row" },
      canBuy && h("button", { class: "primary sm", disabled: balance < i.cost, onclick: () => buyReward(i, p, onChange) }, "Buy"),
      p.role === "owner" && h("button", { class: "sm", onclick: () => rewardDialog(p, i, onChange) }, "Edit")));
}

async function buyReward(i, p, onChange) {
  try {
    if (i.type === "auto_complete") {
      const today = await GET("/api/today");
      const options = today.open.filter((o) => o.task.partnership_id === p.id && o.task.assignee.id === state.me.id);
      if (!options.length) { toast("You have no open tasks to skip", true); return; }
      const sel = h("select", {}, options.map((o) => h("option", { value: o.id }, `${o.task.title} (${dueText(o, today.today)})`)));
      const dlg = modal(`Use “${i.name}”`, [h("div", { class: "field" }, h("label", {}, "Task to skip"), sel),
        h("p", { class: "small muted" }, `Costs ${i.cost} points. The task is marked done but earns no points.`),
        h("button", { class: "primary", onclick: act(async () => { await POST(`/api/rewards/${i.id}/buy`, { occurrence_id: Number(sel.value) }); dlg.close(); toast("Task skipped"); onChange(); }) }, "Buy & skip")]);
      return;
    }
    const note = h("input", { placeholder: "Note (optional)" });
    const dlg = modal(`Buy “${i.name}”?`, [h("p", {}, `This costs ${i.cost} points.`),
      i.type === "custom" ? h("div", { class: "field" }, note) : h("p", { class: "small muted" }, "You'll get a token you can use to assign the task whenever you like."),
      h("button", {
        class: "primary", onclick: act(async () => {
          const pu = await POST(`/api/rewards/${i.id}/buy`, { note: note.value }); dlg.close(); toast("Purchased!"); onChange();
          if (pu.status === "available") useToken(pu, p, onChange);
        }),
      }, "Buy")]);
  } catch (e) { fail(e); }
}

function useToken(pu, p, onChange) {
  const target = pu.item_type === "special_task" ? p.member : p.owner;
  const dlg = modal(`Assign a task to ${target.display_name}`, [
    h("p", { class: "small muted" }, "One-time task. It doesn't award points."),
    taskForm({ fixedOnce: true, submitLabel: "Assign task", onSubmit: async (d) => { await POST(`/api/purchases/${pu.id}/use`, d); dlg.close(); toast("Task assigned"); onChange(); } }),
  ]);
}

function purchaseRow(x, p, onChange) {
  const mine = x.buyer.id === state.me.id;
  const statusText = { available: ["Ready to use", "warn"], used: ["Used", ""], pending: ["Awaiting fulfilment", "warn"], fulfilled: ["Fulfilled", "ok"] }[x.status];
  return h("div", { class: "card row between" },
    h("div", {}, h("b", {}, x.item_name), h("div", { class: "small muted" }, `${x.buyer.display_name} · ${x.cost} pts · ${fmtDateTime(x.created_at)}`),
      x.note && h("div", { class: "small" }, x.note)),
    h("div", { class: "row" }, h("span", { class: "pill " + statusText[1] }, statusText[0]),
      mine && x.status === "available" && h("button", { class: "primary sm", onclick: () => useToken(x, p, onChange) }, "Use now"),
      !mine && x.status === "pending" && h("button", { class: "sm", onclick: act(async () => { await POST(`/api/purchases/${x.id}/fulfill`); toast("Marked fulfilled"); onChange(); }) }, "Mark fulfilled")));
}

function rewardDialog(p, item, onChange) {
  const form = h("form", {},
    !item && h("div", { class: "fields-2" },
      h("div", { class: "field" }, h("label", {}, "Who can buy it"), h("select", { name: "buyer" },
        h("option", { value: "member" }, `${p.member.display_name} (reward points)`), h("option", { value: "owner" }, "Me (special points)"))),
      h("div", { class: "field" }, h("label", {}, "Type"), h("select", { name: "type" }, Object.entries(REWARD_TYPES).map(([v, l]) => h("option", { value: v }, l))))),
    h("div", { class: "field" }, h("label", {}, "Name"), h("input", { name: "name", required: true, value: item?.name || "" })),
    h("div", { class: "field" }, h("label", {}, "Description"), h("textarea", { name: "description" }, item?.description || "")),
    h("div", { class: "fields-2" },
      h("div", { class: "field" }, h("label", {}, "Cost (points)"), h("input", { type: "number", name: "cost", min: "1", required: true, value: item?.cost ?? 20 })),
      item && h("div", { class: "field" }, h("label", {}, "Status"), h("label", { class: "inline" }, h("input", { type: "checkbox", name: "active", checked: item.active }), "Available"))),
    h("div", { class: "row" }, h("button", { class: "primary", type: "submit" }, item ? "Save" : "Add reward"),
      item && h("button", {
        type: "button", class: "danger", onclick: act(async () => {
          if (!(await confirmDlg("Delete this reward?", "Delete"))) return;
          await DEL(`/api/rewards/${item.id}`); dlg.close(); onChange();
        }),
      }, "Delete")));
  form.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    const d = formData(form);
    item ? await PATCH(`/api/rewards/${item.id}`, d) : await POST(`/api/partnerships/${p.id}/rewards`, d);
    dlg.close(); toast("Saved"); onChange();
  }));
  const dlg = modal(item ? "Edit reward" : "New reward", form);
}

// ---- people

async function viewPeople(main) {
  const [ps, users] = await Promise.all([loadPartnerships(), GET("/api/users")]);
  const rerender = () => viewPeople(main);
  const others = users.filter((u) => u.id !== state.me.id);
  const card = (p) => {
    const o = other(p);
    const pending = p.status === "pending";
    return h("div", { class: "card" },
      h("div", { class: "row between" },
        h("div", {}, h("h3", {}, p.role === "owner" ? `You → ${p.member.display_name}` : `${p.owner.display_name} → you`),
          h("div", { class: "small muted" }, p.role === "owner" ? "You assign tasks" : "Assigns tasks to you", " · target ", `${p.target_points} pts per ${PERIOD[p.target_period]}`)),
        pending ? h("span", { class: "pill warn" }, p.awaiting_me ? "Needs your OK" : `Waiting for ${o.display_name}`) : h("span", { class: "pill ok" }, "Active")),
      pending && p.awaiting_me && h("p", { class: "small" },
        p.role === "member"
          ? `${o.display_name} would assign you tasks, with a target of ${p.target_points} points per ${p.target_period}. They'll see any photos or videos you upload for their tasks.`
          : `${o.display_name} is asking you to assign them tasks, with a target of ${p.target_points} points per ${p.target_period}. You can change the target after accepting.`),
      h("div", { class: "row" },
        pending && p.awaiting_me && h("button", { class: "primary sm", onclick: act(async () => { await POST(`/api/partnerships/${p.id}/accept`); toast("Connected"); rerender(); }) }, "Accept"),
        !pending && p.role === "owner" && h("button", { class: "sm", onclick: () => targetDialog(p, rerender) }, "Change target"),
        h("button", {
          class: "sm danger", onclick: act(async () => {
            const msg = pending ? (p.awaiting_me ? "Decline this request?" : "Cancel this request?")
              : "End this connection? ALL its tasks, history, points and evidence files will be permanently deleted.";
            if (!(await confirmDlg(msg, pending ? "Yes" : "Delete everything"))) return;
            await DEL(`/api/partnerships/${p.id}`); toast("Removed"); rerender();
          }),
        }, pending ? (p.awaiting_me ? "Decline" : "Cancel request") : "End")));
  };

  fill(main,
    h("div", { class: "row between" }, h("h1", {}, "People"),
      others.length ? h("button", { class: "primary", onclick: () => newPartnershipDialog(others, rerender) }, "+ New connection") : null),
    ps.length ? ps.map(card) : h("div", { class: "empty" }, others.length
      ? "No connections yet. Create one to start assigning tasks, or to have someone assign tasks to you."
      : state.me.is_admin ? h("span", {}, "You're the only one here. ", h("a", { href: "#/admin" }, "Invite someone →")) : "Nobody else has an account yet."),
  );
}

function periodSelect(value) {
  return h("select", { name: "target_period" }, ["day", "week", "month"].map((v) => h("option", { value: v, selected: v === value }, `per ${v}`)));
}

function newPartnershipDialog(candidates, onDone) {
  const form = h("form", {},
    h("div", { class: "field" }, h("label", {}, "Person"), h("select", { name: "user_id" }, candidates.map((u) => h("option", { value: u.id }, `${u.display_name} (@${u.username})`)))),
    h("div", { class: "field" }, h("label", {}, "Who assigns the tasks?"),
      h("label", { class: "inline" }, h("input", { type: "radio", name: "my_role", value: "assignee", checked: true }), "They assign tasks to me"),
      h("label", { class: "inline" }, h("input", { type: "radio", name: "my_role", value: "assigner" }), "I assign tasks to them")),
    h("div", { class: "fields-2" },
      h("div", { class: "field" }, h("label", {}, "Point target (for the person doing the tasks)"), h("input", { type: "number", name: "target_points", min: "0", value: 50, required: true })),
      h("div", { class: "field" }, h("label", {}, "Period"), periodSelect("week"))),
    h("p", { class: "small muted" }, "Missing the target gives the assigner “special points” for special assignments; beating it gives the assignee reward points. The assigner can change the target later."),
    h("button", { class: "primary", type: "submit" }, "Send request"));
  form.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    const d = formData(form);
    d.user_id = Number(d.user_id);
    d.my_role = form.querySelector("input[name=my_role]:checked").value;
    await POST("/api/partnerships", d); dlg.close(); toast("Request sent - they need to accept it"); onDone();
  }));
  const dlg = modal("New connection", form);
}

function targetDialog(p, onDone) {
  const form = h("form", {},
    h("div", { class: "fields-2" },
      h("div", { class: "field" }, h("label", {}, "Point target"), h("input", { type: "number", name: "target_points", min: "0", value: p.target_points })),
      h("div", { class: "field" }, h("label", {}, "Period"), periodSelect(p.target_period))),
    h("p", { class: "small muted" }, "Changing the period closes the current one early (with a prorated target) and starts a new one today."),
    h("button", { class: "primary", type: "submit" }, "Save"));
  form.addEventListener("submit", act(async (ev) => { ev.preventDefault(); await PATCH(`/api/partnerships/${p.id}`, formData(form)); dlg.close(); toast("Saved"); onDone(); }));
  const dlg = modal(`Target for ${p.member.display_name}`, form);
}

// ---- admin & account

const inviteUrl = (token) => `${location.origin}/#/invite/${token}`;

function showInvite(token, name) {
  const url = inviteUrl(token);
  modal("Invite link", [
    h("p", {}, `Send this link to ${name || "the new person"}. They choose their own username and password. It works once and expires in 7 days.`),
    h("pre", { class: "recovery" }, url),
    h("div", { class: "row" }, h("button", { class: "primary", onclick: act(async () => { await navigator.clipboard.writeText(url); toast("Copied"); }) }, "Copy link")),
    h("p", { class: "small muted" }, "Treat it like a password: anyone with the link can create an account."),
  ]);
}

async function viewAdmin(main) {
  const [users, invites] = await Promise.all([GET("/api/users"), GET("/api/invites")]);
  const rerender = () => viewAdmin(main);
  const inviteForm = h("form", {},
    h("div", { class: "field" }, h("label", {}, "Their name (optional, just a reminder for you)"), h("input", { name: "display_name" })),
    h("label", { class: "inline" }, h("input", { type: "checkbox", name: "is_admin" }), "Make them an admin too"),
    h("div", {}, h("button", { class: "primary", type: "submit" }, "Create invite link")));
  inviteForm.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    const d = formData(inviteForm);
    const r = await POST("/api/invites", d); inviteForm.reset(); showInvite(r.token, d.display_name); rerender();
  }));
  const form = h("form", {},
    h("div", { class: "fields-2" },
      h("div", { class: "field" }, h("label", {}, "Username"), h("input", { name: "username", required: true, autocomplete: "off" })),
      h("div", { class: "field" }, h("label", {}, "Display name"), h("input", { name: "display_name", required: true }))),
    h("div", { class: "field" }, h("label", {}, "Initial password (min 8 chars)"), h("input", { name: "password", type: "password", minlength: "8", required: true, autocomplete: "new-password" })),
    h("label", { class: "inline" }, h("input", { type: "checkbox", name: "is_admin" }), "Administrator"),
    h("div", {}, h("button", { type: "submit" }, "Create user")));
  form.addEventListener("submit", act(async (ev) => { ev.preventDefault(); await POST("/api/users", formData(form)); toast("User created"); rerender(); }));
  fill(main,
    h("h1", {}, "Users"),
    h("p", { class: "small muted" }, "Admins manage accounts only. They can't see anyone else's tasks or evidence."),
    h("div", { class: "card" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Name"), h("th", {}, "Username"), h("th", {}, "Role"), h("th", {}, ""))),
      h("tbody", {}, users.map((u) => h("tr", {},
        h("td", {}, u.display_name), h("td", { class: "muted" }, "@" + u.username),
        h("td", {}, u.is_admin ? "Admin" : "User", u.active ? "" : " · disabled"),
        h("td", {}, u.id !== state.me.id && h("div", { class: "row" },
          h("button", {
            class: "sm", onclick: () => {
              const pw = h("input", { type: "password", minlength: "8", autocomplete: "new-password" });
              const dlg = modal(`Reset password for ${u.display_name}`, [h("div", { class: "field" }, pw),
                h("button", { class: "primary", onclick: act(async () => { await PATCH(`/api/users/${u.id}`, { password: pw.value }); dlg.close(); toast("Password reset; they've been logged out"); }) }, "Reset")]);
            },
          }, "Reset password"),
          h("button", { class: "sm", onclick: act(async () => { await PATCH(`/api/users/${u.id}`, { is_admin: !u.is_admin }); rerender(); }) }, u.is_admin ? "Remove admin" : "Make admin"),
          h("button", { class: "sm danger", onclick: act(async () => { await PATCH(`/api/users/${u.id}`, { active: !u.active }); rerender(); }) }, u.active ? "Disable" : "Enable")))))))),
    h("h2", {}, "Invite someone"),
    h("div", { class: "card" }, inviteForm),
    invites.length ? [h("h2", {}, "Open invites"), h("div", { class: "card" }, h("table", {}, h("tbody", {}, invites.map((i) => h("tr", {},
      h("td", {}, i.display_name || h("span", { class: "muted" }, "(no name)")), h("td", { class: "muted" }, i.expired ? "Expired" : `Expires ${fmtDateTime(i.expires_at)}`),
      h("td", {}, h("button", { class: "sm danger", onclick: act(async () => { await DEL(`/api/invites/${i.id}`); rerender(); }) }, "Revoke")))))))] : null,
    h("details", {}, h("summary", { class: "muted" }, "Or create an account directly (you set their password)"), h("div", { class: "card" }, form)),
    h("h2", {}, "Recovery key"),
    h("div", { class: "card stack" }, h("p", { class: "small" }, "The recovery key unlocks photos and videos if every password is forgotten. Making a new one invalidates the old one."),
      h("div", {}, h("button", { onclick: act(async () => { if (!(await confirmDlg("Create a new recovery key? The old one will stop working.", "Create new key", false))) return; const r = await POST("/api/vault/recovery-key"); await showRecoveryKey(r.recovery_key); }) }, "Generate new recovery key"))),
  );
}

function randomTopic() {
  const a = new Uint8Array(12); crypto.getRandomValues(a);
  return "mytask-" + Array.from(a, (b) => "abcdefghijkmnpqrstuvwxyz23456789"[b % 32]).join("");
}

function viewAccount(main) {
  const nameForm = h("form", {}, h("div", { class: "field" }, h("label", {}, "Display name"), h("input", { name: "display_name", value: state.me.display_name, required: true })),
    h("button", { class: "primary", type: "submit" }, "Save"));
  nameForm.addEventListener("submit", act(async (ev) => { ev.preventDefault(); state.me = await PATCH("/api/me", formData(nameForm)); toast("Saved"); }));
  const pwForm = h("form", {},
    h("div", { class: "field" }, h("label", {}, "Current password"), h("input", { type: "password", name: "current_password", required: true, autocomplete: "current-password" })),
    h("div", { class: "field" }, h("label", {}, "New password"), h("input", { type: "password", name: "new_password", minlength: "8", required: true, autocomplete: "new-password" })),
    h("button", { class: "primary", type: "submit" }, "Change password"));
  pwForm.addEventListener("submit", act(async (ev) => { ev.preventDefault(); state.me = await PATCH("/api/me", formData(pwForm)); pwForm.reset(); toast("Password changed"); }));

  const n = state.me.ntfy;
  const topic = h("input", { name: "topic", value: n.topic, placeholder: "e.g. mytask-k3j9x…", maxlength: "64" });
  const server = h("input", { name: "server", value: n.server, placeholder: n.default_server });
  const token = h("input", { name: "token", type: "password", placeholder: n.has_token ? "•••••• (saved - leave blank to keep)" : "Only for protected servers", autocomplete: "off" });
  const ntfyForm = h("form", {},
    h("p", { class: "small muted" }, "Get a push notification when someone assigns you a task, completes one, and so on. Install the ntfy app, subscribe to your topic, and enter the same topic here. Messages are deliberately vague (e.g. “Alice assigned you a task”), because anyone who guesses a topic name on a public server can read it. Use a random topic."),
    h("div", { class: "field" }, h("label", {}, "Topic"), h("div", { class: "row nowrap" }, topic, h("button", { type: "button", onclick: () => { topic.value = randomTopic(); } }, "Random"))),
    h("details", {}, h("summary", { class: "small muted" }, "Advanced: self-hosted ntfy server"),
      h("div", { class: "field" }, h("label", {}, "Server"), server),
      h("div", { class: "field" }, h("label", {}, "Access token"), token)),
    h("div", { class: "row" }, h("button", { class: "primary", type: "submit" }, "Save"),
      h("button", { type: "button", onclick: act(async () => { await saveNtfy(); await POST("/api/me/ntfy-test"); toast("Saved & test sent - check your phone"); }) }, "Send test")));
  const saveNtfy = async () => {
    const body = { server: server.value, topic: topic.value };
    if (token.value) body.token = token.value;
    state.me = await PATCH("/api/me", { ntfy: body });
  };
  ntfyForm.addEventListener("submit", act(async (ev) => { ev.preventDefault(); await saveNtfy(); toast("Saved"); }));

  fill(main, h("h1", {}, "Account"), h("p", { class: "muted" }, `Signed in as @${state.me.username}`),
    lockedBanner(),
    state.me.is_admin && h("p", {}, h("a", { href: "#/admin" }, "Manage users & invites →")),
    h("h2", {}, "🔔 Notifications"), h("div", { class: "card" }, ntfyForm),
    h("h2", {}, "Profile"), h("div", { class: "card" }, nameForm), h("div", { class: "card" }, pwForm),
    h("button", { onclick: act(async () => { await POST("/api/logout"); state.me = null; location.hash = ""; route(); }) }, "Log out"));
}

// ------------------------------------------------------------------ auth screens

function authShell(...content) {
  $app.replaceChildren(h("div", { class: "auth" }, h("div", { class: "brand" }, h("img", { src: "/static/icon.svg", alt: "" }), "My Task"), ...content));
}

function authScreen(setup) {
  const form = h("form", {},
    setup && h("p", { class: "muted" }, "Welcome! You're the first one here, so you'll be the admin. That only means you manage accounts: you'll invite the others next."),
    h("div", { class: "field" }, h("label", {}, "Username"), h("input", { name: "username", required: true, autocomplete: "username", autofocus: true })),
    setup && h("div", { class: "field" }, h("label", {}, "Display name"), h("input", { name: "display_name", required: true })),
    h("div", { class: "field" }, h("label", {}, "Password"), h("input", { name: "password", type: "password", required: true, minlength: setup ? "8" : null, autocomplete: setup ? "new-password" : "current-password" })),
    setup && h("p", { class: "small muted" }, "Your password also protects the encrypted photos and videos, so pick a strong one."),
    h("button", { class: "primary", type: "submit" }, setup ? "Create account" : "Sign in"));
  form.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    const r = await POST(setup ? "/api/setup" : "/api/login", formData(form));
    if (r.recovery_key) await showRecoveryKey(r.recovery_key);
    state.me = r;
    if (setup) location.hash = "#/admin";
    route();
  }));
  authShell(h("div", { class: "card" }, form));
}

async function inviteScreen(token) {
  let info;
  try { info = await GET(`/api/invites/${encodeURIComponent(token)}`); } catch (e) {
    authShell(h("div", { class: "card" }, h("p", {}, e.message), h("a", { href: "#/" }, "Go to sign in")));
    return;
  }
  const form = h("form", {},
    h("p", { class: "muted" }, "You've been invited to My Task. Create your account."),
    h("div", { class: "field" }, h("label", {}, "Display name"), h("input", { name: "display_name", required: true, value: info.display_name })),
    h("div", { class: "field" }, h("label", {}, "Username"), h("input", { name: "username", required: true, autocomplete: "username" })),
    h("div", { class: "field" }, h("label", {}, "Password (min 8 characters)"), h("input", { name: "password", type: "password", required: true, minlength: "8", autocomplete: "new-password" })),
    h("p", { class: "small muted" }, "Your password also protects the encrypted photos and videos, so pick a strong one."),
    h("button", { class: "primary", type: "submit" }, "Create account"));
  form.addEventListener("submit", act(async (ev) => {
    ev.preventDefault();
    state.me = await POST(`/api/invites/${encodeURIComponent(token)}/accept`, formData(form));
    location.hash = "#/people"; route();
  }));
  authShell(h("div", { class: "card" }, form));
}

// ------------------------------------------------------------------ router

const ROUTES = {
  today: { label: "Today", ico: "☀️", view: viewToday },
  review: { label: "Review", ico: "🔍", view: viewReview },
  gallery: { label: "Gallery", ico: "🖼️", view: viewGallery },
  tasks: { label: "Tasks", ico: "📋", view: viewTasks },
  rewards: { label: "Points", ico: "⭐", view: viewRewards },
  people: { label: "People", ico: "👥", view: viewPeople },
  admin: { label: "Users", ico: "🛠", view: viewAdmin, admin: true, hideMobile: true },
  account: { label: "Account", ico: "👤", view: viewAccount, hideNav: true },
};

async function route() {
  const invite = location.hash.match(/^#\/invite\/([\w-]+)/);
  if (invite && !state.me) { inviteScreen(invite[1]); return; }
  if (!state.me) {
    try { state.me = await (await fetch("/api/me")).json().then((d) => (d.id ? d : null)); } catch { state.me = null; }
    if (!state.me) {
      const s = await (await fetch("/api/setup")).json();
      authScreen(s.needs_setup);
      return;
    }
  }
  const name = (location.hash.replace(/^#\/?/, "").split("/")[0]) || "today";
  const r = ROUTES[name] && (!ROUTES[name].admin || state.me.is_admin) ? ROUTES[name] : ROUTES.today;
  const main = h("main", { class: "main" }, h("div", { class: "muted" }, "Loading…"));
  const nav = h("nav", { class: "nav" },
    h("div", { class: "brand" }, h("img", { src: "/static/icon.svg", alt: "" }), "My Task"),
    Object.entries(ROUTES).filter(([, v]) => !v.hideNav && (!v.admin || state.me.is_admin)).map(([k, v]) =>
      h("a", { href: `#/${k}`, class: (r === v ? "active" : "") + (v.hideMobile ? " hide-mobile" : "") }, h("span", { class: "ico" }, v.ico), v.label)),
    h("div", { class: "spacer" }),
    h("a", { href: "#/account", class: r === ROUTES.account ? "active" : "" }, h("span", { class: "ico" }, "👤"), h("span", { class: "acct-name" }, state.me.display_name)));
  $app.replaceChildren(h("div", { class: "shell" }, nav, main));
  try { await r.view(main); } catch (e) { fill(main, h("div", { class: "notice" }, e.message)); }
}

window.addEventListener("hashchange", route);
route();
