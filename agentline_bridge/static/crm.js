// The CRM's only script. Everything except fingerprint sign-in and the phone's contact picker works without it.
"use strict";
(() => {
  const $ = (s, el = document) => el.querySelector(s), $$ = (s, el = document) => [...el.querySelectorAll(s)];
  document.documentElement.classList.add("js");

  // --- fingerprint or face -------------------------------------------------------------------------------
  const toBytes = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
  const toText = b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const send = async (url, body) => {
    let r;
    try {
      r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
    } catch { throw new Error("No connection. Please try again."); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "Something went wrong. Please try again.");
    return j;
  };
  const go = $("[data-passkey]"), oops = $("#oops");
  const complain = t => { oops.textContent = t; oops.hidden = !t; };
  if (go && !window.PublicKeyCredential) {
    go.disabled = true;
    complain("This browser can't use your fingerprint. Please open this page in Chrome.");
  } else if (go) go.addEventListener("click", async () => {
    const setup = go.dataset.passkey === "setup";
    go.disabled = true; complain("");
    try {
      const o = await send(go.dataset.options);
      o.challenge = toBytes(o.challenge);
      if (o.user) o.user.id = toBytes(o.user.id);
      for (const k of ["excludeCredentials", "allowCredentials"]) (o[k] || []).forEach(c => { c.id = toBytes(c.id); });
      const c = await navigator.credentials[setup ? "create" : "get"]({publicKey: o}), a = c.response;
      const answer = {id: c.id, rawId: toText(c.rawId), type: c.type, clientExtensionResults: {},
        response: setup ? {clientDataJSON: toText(a.clientDataJSON), attestationObject: toText(a.attestationObject)}
          : {clientDataJSON: toText(a.clientDataJSON), authenticatorData: toText(a.authenticatorData),
             signature: toText(a.signature), userHandle: a.userHandle ? toText(a.userHandle) : null}};
      location.replace((await send(go.dataset.verify, answer)).next);
    } catch (e) {
      complain(e.name === "NotAllowedError" ? "Cancelled. Tap the button to try again."
        : e.name === "InvalidStateError" ? "This phone is already set up. Go back and open the CRM." : e.message);
      go.disabled = false;
    }
  });

  // --- home screen ---------------------------------------------------------------------------------------
  const inst = $("#install");
  if (inst) {
    if (matchMedia("(display-mode: standalone)").matches) inst.hidden = true;
    addEventListener("beforeinstallprompt", e => {
      e.preventDefault();
      const b = $("#install-go");
      b.hidden = false; $("#install-how").hidden = true;
      b.onclick = async () => { await e.prompt(); inst.hidden = true; };
    });
  }

  // --- keyboard open: the menu goes away and Save waits at the end of the form (John, 2026-12-28) ---------
  const vv = window.visualViewport;
  if (vv) {
    let tall = 0, wide = 0;
    const look = () => {
      const h = vv.height * vv.scale, w = Math.round(vv.width * vv.scale);   // pinch-zoom isn't a keyboard
      if (w !== wide) { wide = w; tall = 0; }                                // the phone was turned
      tall = Math.max(tall, h);
      const el = document.activeElement, was = document.documentElement.classList.contains("typing");
      const text = !!el && el.matches("input:not([type=radio],[type=checkbox]),textarea");
      // Until the keyboard has closed nothing moves, even when the box loses focus: a tap on Save would miss.
      const open = tall - h > 150 && (was || text);
      document.documentElement.classList.toggle("typing", open);
      if (open && text) el.scrollIntoView({block: "nearest"});
    };
    vv.addEventListener("resize", look);
    document.addEventListener("focusin", look);
    look();
  }

  // --- forms ---------------------------------------------------------------------------------------------
  // The app's own question instead of the browser's (John, 2026-12-28). Resolves to true for the second button.
  const sheet = $("#ask");
  const ask = (title, text, no, yes, look) => new Promise(done => {
    const [n, y] = $$("button", sheet);
    $("h2", sheet).textContent = title; $("p", sheet).textContent = text;
    n.textContent = no; y.textContent = yes; y.className = "b " + look;
    sheet.returnValue = "";
    n.onclick = y.onclick = e => sheet.close(e.currentTarget.value);
    sheet.onclick = e => { if (e.target === sheet) {                       // a tap beside it means no
      const r = sheet.getBoundingClientRect();
      if (e.clientY < r.top || e.clientY > r.bottom || e.clientX < r.left || e.clientX > r.right) sheet.close("no"); } };
    sheet.onclose = () => done(sheet.returnValue === "yes");
    if (document.activeElement) document.activeElement.blur();
    sheet.showModal();
  });

  // A question the server has after saving: shown as a card without this script, and as the app's own question with it.
  const now = $("[data-ask-now]");
  if (now) {
    now.hidden = true;
    const u = new URL(location.href);
    u.searchParams.delete("ask"); history.replaceState(null, "", u);       // not asked again by going back or reloading
    ask($("h2", now).textContent, $("p", now).textContent, now.dataset.no, $("button", now).textContent, "main")
      .then(yes => { if (yes) $("form", now).requestSubmit(); });
  }

  // Leaving a form: ask only if something typed or chosen would be lost, whether by a link or the phone's back
  // button. The back button is caught with one extra history entry, added at the first change.
  const guarded = $$("form[data-guard]");
  const differs = i => i.type === "checkbox" || i.type === "radio" ? i.checked !== i.defaultChecked
    : i.tagName === "SELECT" ? i.selectedIndex !== Math.max(0, [...i.options].findIndex(o => o.defaultSelected))
    : i.type !== "hidden" && "defaultValue" in i && i.value !== i.defaultValue;
  let leaving = false, extra = false, asking = false;
  const unsaved = () => !leaving && guarded.some(f => "unsaved" in f.dataset || [...f.elements].some(differs));
  const mayLeave = async () => {
    if (asking) return false;
    asking = true;
    const yes = await ask("Leave without saving?", "What you typed will be lost.", "Keep editing", "Leave", "bad");
    asking = false;
    return yes;
  };
  const hold = () => { if (!extra && unsaved()) { history.pushState({held: true}, ""); extra = true; } };
  if (guarded.length) {
    if (history.state && history.state.held) history.back();             // came back to the extra entry: skip it
    guarded.forEach(f => f.addEventListener("input", hold));
    addEventListener("popstate", async () => {
      if (!extra) return;
      extra = false;
      if (unsaved() && !await mayLeave()) return hold();
      leaving = true;
      history.back();
    });
    document.addEventListener("click", async e => {
      const a = e.target.closest("a[href]");
      if (!a || a.target || !a.href.startsWith("http") || e.ctrlKey || e.metaKey || !unsaved()) return;
      e.preventDefault();
      if (!await mayLeave()) return;
      leaving = true;
      if (extra) location.replace(a.href); else location.href = a.href;
    });
    // Closing or reloading the app: here a page can only ask the browser to warn.
    addEventListener("beforeunload", e => { if (unsaved()) e.preventDefault(); });
  }
  document.addEventListener("submit", e => {
    const f = e.target;
    if (f.dataset.confirm && !f.dataset.sure) {
      e.preventDefault();
      const [title, ...rest] = f.dataset.confirm.split("? "), b = $("button", f);
      ask(title + (rest.length ? "?" : ""), rest.join("? "), "Cancel", b.textContent, "bad").then(yes => {
        if (yes) { f.dataset.sure = "1"; f.requestSubmit(); } else f.reset();   // a choice goes back to what it was
      });
      return;
    }
    if (f.getAttribute("method") === "post") {                             // f.method can be a field with that name
      leaving = true;
      setTimeout(() => $$("button", f).forEach(b => { b.disabled = true; }));   // no double taps
    }
  });
  addEventListener("pageshow", e => { if (e.persisted) leaving = false; if (e.persisted) $$("button:disabled").forEach(b => { b.disabled = false; }); });
  $$("[data-auto]").forEach(r => r.addEventListener("change", () => r.form.requestSubmit()));

  for (const b of $$("[data-fill]")) {                                     // "All of it": the whole balance
    b.hidden = false;
    b.onclick = () => { const i = b.form.elements.amount; i.value = b.dataset.fill; i.dispatchEvent(new Event("input", {bubbles: true})); };
  }

  // --- photos and files: made smaller here, then sent one at a time ----------------------------------------
  // Drawing a photo again also leaves out what the camera wrote in it, such as the place it was taken.
  const drawn = async (bmp, most, quality) => {
    const k = Math.min(1, most / Math.max(bmp.width, bmp.height)), cv = document.createElement("canvas"), x = cv.getContext("2d");
    cv.width = Math.max(1, Math.round(bmp.width * k)); cv.height = Math.max(1, Math.round(bmp.height * k));
    x.fillStyle = "#fff"; x.fillRect(0, 0, cv.width, cv.height); x.drawImage(bmp, 0, 0, cv.width, cv.height);
    const b = await new Promise(r => cv.toBlob(r, "image/jpeg", quality));
    cv.width = cv.height = 0;
    return b;
  };
  const shrink = async f => {
    if (!/^image\/(?!gif|svg)/.test(f.type)) return {file: f, name: f.name};
    try {
      const bmp = await createImageBitmap(f, {imageOrientation: "from-image"});
      const file = await drawn(bmp, 2400, .85), thumb = await drawn(bmp, 420, .72);
      bmp.close();
      if (file && thumb) return {file, thumb, name: f.name.replace(/\.[^.]*$/, "") + ".jpg"};
    } catch { /* a kind of photo this browser can't read: sent as it is */ }
    return {file: f, name: f.name};
  };
  const up = $("[data-upload]");
  if (up) {
    const say = $(".up-say", up), inputs = $$("input[type=file]", up), once = new Map();
    const words = t => { say.hidden = !t; say.textContent = t; };
    const sendOne = async f => {
      const s = await shrink(f), d = new FormData();
      if (s.file.size > +up.dataset.upload) throw new Error(`${f.name} is larger than 25 MB.`);
      if (!once.has(f)) once.set(f, toText(crypto.getRandomValues(new Uint8Array(18))));
      d.set("token", up.elements.token.value); d.set("js", "1"); d.set("once", once.get(f));
      if (up.elements.job) d.set("job", up.elements.job.value);
      if (s.thumb) d.set("thumb", s.thumb, "t.jpg");
      d.set("files", s.file, s.name);
      let r;
      for (let go = 0; ; go++) {
        try { r = await fetch(up.action, {method: "POST", body: d}); break; }
        catch { if (go) throw new Error("No connection. Please try again."); await new Promise(w => setTimeout(w, 1500)); }
      }
      const j = await r.json().catch(() => null);                          // a page instead: signed out
      if (!j) throw new Error("Please open the CRM again and sign in.");
      if (!r.ok) throw new Error(j.error || "Something went wrong. Please try again.");
    };
    inputs.forEach(i => i.addEventListener("change", async () => {
      const all = [...i.files]; let n = 0;
      if (!all.length) return;
      up.classList.add("busy"); inputs.forEach(x => { x.disabled = true; });
      try {
        for (const f of all) { words(all.length > 1 ? `Saving ${n + 1} of ${all.length}…` : "Saving…"); await sendOne(f); n++; }
        location.reload();
      } catch (e) {
        words(`${e.message} ${n ? `${n} of ${all.length} saved.` : ""}`);
        const rest = document.createElement("button");                     // the ones that are left, without choosing them again
        rest.type = "button"; rest.className = "b wide"; rest.textContent = n ? "Show what was saved" : "Close";
        rest.onclick = () => location.reload(); say.after(rest);
      }
    }));
  }

  // A short message above the menu that goes away by itself.
  let toastTimer;
  const toast = text => {
    const t = $("#toast");
    t.textContent = text; t.classList.add("on");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove("on"), 4000);
  };
  for (const b of $$("[data-copy]")) b.onclick = async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); toast("Phone number copied"); }
    catch { toast("Couldn't copy. The number is " + b.dataset.shown); }
  };

  for (const a of $$("[data-open]")) a.addEventListener("click", e => {
    e.preventDefault();
    const f = document.getElementById(a.dataset.open);
    if (f.classList.toggle("open")) $("textarea", f).focus();
  });

  for (const b of $$("[data-add]")) {
    const spare = () => $$(`.spare[data-group=${b.dataset.add}]`);
    spare().forEach(x => { x.hidden = true; });
    b.hidden = !spare().length;
    b.onclick = () => {
      const x = spare()[0];
      x.hidden = false; x.classList.remove("spare"); $("input", x).focus();
      b.hidden = !spare().length;
    };
  }

  const person = $("form.person");
  if (person) {   // show the names themselves on the "What should ... call them?" choices
    const cap = s => s && s === s.toLowerCase() && person.elements.tidy.checked ?   // a preview of tidy.py
      s.replace(/(^|[\s-])\p{L}/gu, m => m.toUpperCase()).replace(/\bMc(\p{L})(?=\p{L}{2})/gu, (m, x) => "Mc" + x.toUpperCase()) : s;
    const val = n => cap(person.elements[n].value.trim());
    const show = () => {
      const say = (k, t) => { $(`[data-say=${k}]`).textContent = t; };
      say("first", val("first_name") || "First name");
      say("title", val("last_name") ? `${person.elements.title.value || "Mr. or Ms."} ${val("last_name")}` : "Mr. or Ms. and last name");
    };
    person.addEventListener("input", show); show();
  }

  // --- the phone's own contacts (Chrome on Android) ------------------------------------------------------
  const picker = $("#picker");
  if (picker && "contacts" in navigator && "select" in navigator.contacts) {
    picker.hidden = false;
    $("button", picker).onclick = async () => {
      let got;
      try { got = await navigator.contacts.select(["name", "tel", "email"], {multiple: true}); } catch { return; }
      if (!got.length) return;
      picker.elements.people.value = JSON.stringify(got);
      picker.requestSubmit();
    };
  }

  // --- search as you type --------------------------------------------------------------------------------
  const box = $(".search input[type=search]:not([data-plain])"), results = $("#results");
  if (box) {
    let timer, turn = 0;
    const part = async url => { const r = await fetch(url + (url.includes("?") ? "&" : "?") + "part=1"); return r.ok && !r.redirected ? r.text() : null; };
    box.form.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const mine = ++turn, url = "?" + new URLSearchParams(new FormData(box.form));
        const html = await part(url).catch(() => null);
        if (html !== null && mine === turn) { results.innerHTML = html; history.replaceState(null, "", url); }
      }, 180);
    });
    results.addEventListener("click", async e => {
      const m = e.target.closest("[data-more]");
      if (!m) return;
      e.preventDefault();
      const html = await part(m.href).catch(() => null);
      if (html === null) { location.href = m.href; return; }
      const t = document.createElement("template");
      t.innerHTML = html;
      $("[data-list]", results).append(...$$("li", t.content));
      const next = $("[data-more]", t.content);
      if (next) m.replaceWith(next); else m.remove();
    });
  }
})();
