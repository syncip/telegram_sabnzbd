// The little the page does itself: menu on the phone, questions before deleting, hints that go away, copying a link.
document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-do]");
  if (!t) return;
  const what = t.dataset.do;
  if (what === "menue") {
    const open = t.closest("nav").classList.toggle("open");
    t.setAttribute("aria-expanded", open);
  } else if (what === "zu") {
    (t.closest("dialog") ? t.closest("dialog").close() : t.closest(".toast").remove());
  } else if (what === "frage") {
    document.getElementById(t.dataset.ziel).showModal();
  } else if (what === "kopieren") {
    const field = document.getElementById(t.dataset.ziel);
    field.select();
    (navigator.clipboard ? navigator.clipboard.writeText(field.value) : Promise.resolve(document.execCommand("copy")))
      .then(() => { t.textContent = "Kopiert"; });
  } else if (what === "alle") {
    const on = t.dataset.an !== "1";
    document.querySelectorAll(t.dataset.ziel).forEach((c) => { if (!c.disabled) c.checked = on; });
    t.dataset.an = on ? "1" : "";
    document.querySelector(t.dataset.ziel)?.dispatchEvent(new Event("change", { bubbles: true }));
  }
});
let timer;
document.addEventListener("htmx:afterSwap", (e) => {
  if (e.detail.target.id !== "hinweis") return;
  clearTimeout(timer);
  timer = setTimeout(() => { e.detail.target.innerHTML = ""; }, e.detail.target.querySelector(".bad") ? 12000 : 6000);
});
// scope "Staffeln auswählen": choosing a season switches to it, the summary follows
document.addEventListener("change", (e) => {
  if (e.target.name === "staffel") {
    const some = document.querySelector('input[name=umfang][value=some]');
    if (some) some.checked = true;
  }
});
document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-staffeln]");
  if (!t) return;
  const keep = t.dataset.staffeln.split(",");
  document.querySelectorAll("input[name=staffel]").forEach((c) => { c.checked = keep.includes(c.value); });
  document.querySelectorAll("input[name=staffel]")[0]?.dispatchEvent(new Event("change", { bubbles: true }));
});
document.addEventListener("htmx:sendError", () => {
  const h = document.getElementById("hinweis");
  if (h && !h.innerHTML) h.innerHTML = '<div class="toast bad" role="status"><span>Die Medienzentrale antwortet gerade nicht.</span></div>';
});
// a poster that cannot be loaded: the coloured tile with the title stays
document.addEventListener("error", (e) => { if (e.target.tagName === "IMG") e.target.remove(); }, true);
// "Aufräumen": how much is selected; the question opens once the full list is there
function sum(form) {
  const on = [...form.querySelectorAll("input[name=id]:checked")];
  const bar = form.querySelector(".leiste");
  if (!bar) return;
  bar.hidden = !on.length;
  bar.querySelector("[data-anzahl]").textContent = on.length;
  const size = bar.querySelector("[data-groesse]");
  if (!size) return;
  const gb = on.reduce((s, c) => s + Number(c.dataset.gb), 0) / 2 ** 30;
  size.textContent = (gb >= 1024 ? (gb / 1024).toFixed(1) + " TB" : gb.toFixed(1) + " GB").replace(".", ",");
}
document.addEventListener("change", (e) => { const f = e.target.closest("[data-summe]"); if (f) sum(f); });
document.addEventListener("htmx:afterSwap", (e) => { if (e.detail.target.id === "frage_inhalt") document.getElementById("frage").showModal(); });
document.addEventListener("htmx:afterRequest", (e) => {
  if (e.detail.elt.matches && e.detail.elt.matches("form[data-zu]")) e.detail.elt.closest("dialog").close();
});
// settings: the check brings the profiles and folders of the service along, the drop-downs offer them
document.addEventListener("htmx:afterSwap", (e) => {
  e.detail.target.querySelectorAll("datalist[data-fuer]").forEach((list) => {
    const s = document.querySelector(`select[data-wahl][name="${list.dataset.fuer}"]`);
    if (!s) return;
    const now = s.value, values = [...list.children].map((o) => o.value);
    const same = values.find((v) => v.toLowerCase() === now.toLowerCase());
    const want = same || !now ? values : [now, ...values];
    while (s.options.length > 1) s.remove(1);
    want.forEach((v) => s.add(new Option(v, v)));
    s.value = same || now;
  });
});
// something was changed after "Nicht gespeichert": that answer is about the old values
document.addEventListener("change", (e) => { const r = e.target.closest("form")?.querySelector("#ergebnis"); if (r) r.innerHTML = ""; });
// ranges in every list: tick one, then the last one with Shift, everything in between follows
let ticked = null;
document.addEventListener("click", (e) => {
  const t = e.target;
  if (!t.matches || !t.matches("[data-summe] input[name=id]")) return;
  const all = [...t.closest("[data-summe]").querySelectorAll("input[name=id]:not(:disabled)")];
  const from = all.indexOf(ticked), to = all.indexOf(t);
  if (e.shiftKey && from >= 0) {
    all.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((c) => { c.checked = t.checked; });
    getSelection().removeAllRanges();
    sum(t.closest("[data-summe]"));
  }
  ticked = t;
});
// a list that refreshes itself keeps its ticks
let kept = [];
document.addEventListener("htmx:beforeSwap", (e) => {
  if (e.detail.target.id === "liste") kept = [...e.detail.target.querySelectorAll("input[name=id]:checked")].map((c) => c.value);
});
document.addEventListener("htmx:afterSwap", (e) => {
  if (e.detail.target.id !== "liste" || !kept.length) return;
  e.detail.target.querySelectorAll("input[name=id]").forEach((c) => { if (kept.includes(c.value) && !c.disabled) c.checked = true; });
  e.detail.target.querySelectorAll("[data-summe]").forEach(sum);
  kept = [];
});
// what was folded out stays folded out
let unfolded = [];
document.addEventListener("htmx:beforeSwap", (e) => {
  if (e.detail.target.id === "liste") unfolded = [...e.detail.target.querySelectorAll("details[id][open]")].map((d) => d.id);
});
document.addEventListener("htmx:afterSwap", (e) => {
  if (e.detail.target.id === "liste") unfolded.forEach((id) => { const d = document.getElementById(id); if (d) d.open = true; });
});
// what somebody is typing right now is not swept away by a list that refreshes itself
document.addEventListener("htmx:beforeSwap", (e) => {
  const a = document.activeElement, t = e.detail.target;
  if (a && a.tagName === "INPUT" && a.closest("[data-los]") && t !== a && t.contains(a) && a.value !== a.defaultValue) e.detail.shouldSwap = false;
});
document.addEventListener("htmx:beforeRequest", (e) => { if (e.target.matches("[data-los]")) document.activeElement.blur(); });
// at least this quality: never more than what is wanted at best
document.addEventListener("change", (e) => {
  if (e.target.name !== "res" || !e.target.form) return;
  const all = [...e.target.form.querySelectorAll("input[name=ab]")], best = Number(e.target.value);
  all.forEach((x) => { x.disabled = Number(x.value) > best; x.closest("label").hidden = x.disabled; });
  if (all.some((x) => x.checked && x.disabled)) all.filter((x) => !x.disabled).pop().checked = true;
});
