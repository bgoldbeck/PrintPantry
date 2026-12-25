// Large preview of a model's pictures, over the page they were clicked on.
// Shows the whole picture fitted to the screen. X, Esc, a click beside the
// picture and the browser's Back button all close it.

const ICON = (d) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${d}"/></svg>`;

/** pictures: [{ name, src }], start: index of the one to show first. */
export function openPictures(pictures, start = 0) {
  const many = pictures.length > 1;
  const dlg = document.createElement("dialog");
  dlg.className = "picture-dialog";
  dlg.setAttribute("aria-label", "Picture preview");
  dlg.innerHTML = `
    <img alt="">
    <p class="picture-msg" role="status"></p>
    ${many ? `<button type="button" class="picture-btn prev" title="Previous picture" aria-label="Previous picture">${ICON("M15 5l-7 7 7 7")}</button>
    <button type="button" class="picture-btn next" title="Next picture" aria-label="Next picture">${ICON("M9 5l7 7-7 7")}</button>
    <span class="picture-count" aria-live="polite"></span>` : ""}
    <button type="button" class="picture-btn close" title="Close" aria-label="Close" autofocus>${ICON("M6 6l12 12M18 6L6 18")}</button>`;
  const img = dlg.querySelector("img");
  const msg = dlg.querySelector(".picture-msg");
  let at = start;

  const wrap = (i) => (i + pictures.length) % pictures.length;
  const show = (i) => {
    at = wrap(i);
    img.classList.add("loading");
    msg.textContent = "Loading...";
    img.alt = pictures[at].name;
    img.src = pictures[at].src;
    if (many) dlg.querySelector(".picture-count").textContent = `${at + 1} / ${pictures.length}`;
  };
  img.onload = () => {
    img.classList.remove("loading");
    msg.textContent = "";
    // Have the neighbours ready, so the arrows feel instant.
    if (many) for (const step of [1, -1]) new Image().src = pictures[wrap(at + step)].src;
  };
  img.onerror = () => { msg.textContent = "This picture could not be loaded."; };

  dlg.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b?.classList.contains("prev")) show(at - 1);
    else if (b?.classList.contains("next")) show(at + 1);
    else if (e.target !== img) close();
  });
  dlg.addEventListener("keydown", (e) => {
    if (!many || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.key === "ArrowLeft") show(at - 1);
    else if (e.key === "ArrowRight") show(at + 1);
    else return;
    e.preventDefault();
  });

  // An extra history entry with the same address: Back drops it (which closes
  // the preview) instead of leaving the page. Closing any other way drops it too.
  // Done at once rather than on the dialog's close event, which can come late
  // enough to hit the next preview's entry.
  let open = true;
  const close = (popped) => {
    if (!open) return;
    open = false;
    window.removeEventListener("popstate", onPop);
    dlg.close();
    dlg.remove();
    if (!popped) history.back();
  };
  const onPop = () => close(true);
  dlg.addEventListener("cancel", (e) => { e.preventDefault(); close(); }); // Esc
  dlg.addEventListener("close", () => close());
  history.pushState({ picture: true }, "");
  window.addEventListener("popstate", onPop);

  document.body.appendChild(dlg);
  show(start);
  dlg.showModal();
}
