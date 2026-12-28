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
  let changed = false;
  $$("form[data-guard]").forEach(f => f.addEventListener("input", () => { changed = true; }));
  addEventListener("beforeunload", e => { if (changed) e.preventDefault(); });
  document.addEventListener("submit", e => {
    const f = e.target;
    if (f.dataset.confirm && !confirm(f.dataset.confirm)) return e.preventDefault();
    if (f.method === "post") {
      changed = false;
      setTimeout(() => $$("button", f).forEach(b => { b.disabled = true; }));   // no double taps
    }
  });
  addEventListener("pageshow", e => { if (e.persisted) $$("button:disabled").forEach(b => { b.disabled = false; }); });
  $$("[data-auto]").forEach(r => r.addEventListener("change", () => r.form.requestSubmit()));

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
  const box = $(".search input[type=search]"), results = $("#results");
  if (box) {
    let timer, turn = 0;
    const part = async url => { const r = await fetch(url + (url.includes("?") ? "&" : "?") + "part=1"); return r.ok && !r.redirected ? r.text() : null; };
    box.addEventListener("input", () => {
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
