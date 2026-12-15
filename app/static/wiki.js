import { renderMarkdown } from "./markdown.js";

function articleBody(box, markdown) {
  box.innerHTML = renderMarkdown(markdown);
  for (const link of box.querySelectorAll("a")) {
    if (link.origin !== "https://wiki.bambulab.com" || !/\.(jpe?g|png|webp)$/i.test(link.pathname)) continue;
    const photo = document.createElement("img");
    photo.loading = "lazy";
    photo.referrerPolicy = "no-referrer";
    photo.alt = "";
    photo.onerror = () => photo.remove();
    photo.src = link.href;
    link.className = "wiki-photo";
    link.prepend(photo);
    link.parentElement.classList.add("wiki-photos");
  }
}

export async function wikiPage(view, id, api, esc) {
  const page = document.createElement("div");
  page.className = "wiki";
  page.textContent = "Loading wiki…";
  view.replaceChildren(page);
  const articles = await api("/api/wiki");
  if (!page.isConnected) return;
  const current = articles.find(a => a.id === id);
  document.title = (current ? current.title + " · " : "") + "Wiki · Print Pantry";
  if (current) {
    page.innerHTML = `<div class="page-head"><a href="#/wiki">← All articles</a>
      <button class="small ghost" data-edit>Edit article</button></div>
      <p class="wiki-topic">${esc(current.topic)}</p><h1>${esc(current.title)}</h1>
      <article class="guide-body"></article>`;
    articleBody(page.querySelector("article"), current.markdown);
    page.querySelector("[data-edit]").onclick = () => edit(current);
  } else {
    page.innerHTML = `<div class="page-head"><h1>Wiki</h1><button data-new>New article</button></div>
      ${id ? '<p class="notice">That article could not be found.</p>' : ""}
      <input type="search" class="wiki-find" placeholder="Search articles, printers or error codes" aria-label="Search wiki">
      <div data-list></div>`;
    const search = page.querySelector(".wiki-find");
    function filter() {
      const words = search.value.trim().toLowerCase().split(/\s+/);
      const rows = articles.filter(a => words.every(w =>
        [a.topic, a.title, a.markdown].join(" ").toLowerCase().includes(w)));
      page.querySelector("[data-list]").innerHTML = rows.map(a => `
        <a class="panel wiki-link" href="#/wiki/${a.id}">
          <span class="wiki-topic">${esc(a.topic)}</span><h2>${esc(a.title)}</h2>
          <span>${esc(a.markdown.split("\n")[0].slice(0, 200))}</span>
        </a>`).join("") || '<p role="status">No articles match. Try a printer name or error code.</p>';
    }
    search.oninput = filter;
    filter();
    page.querySelector("[data-new]").onclick = () => edit();
  }

  function edit(article) {
    const dlg = document.createElement("dialog");
    dlg.className = "wiki-form";
    dlg.innerHTML = `<form>
      <h2>${article ? "Edit article" : "New wiki article"}</h2>
      <label>Title<input name="title" required maxlength="140"></label>
      <label>Topic<input name="topic" required maxlength="60" placeholder="Printer repair"></label>
      <label>Article (Markdown)<textarea name="markdown" class="guide-editor" required maxlength="60000"></textarea></label>
      <p class="hint">Use ## for section headings, - for lists and [text](https://…) for links.</p>
      <div class="guide-body" hidden></div><div role="alert"></div>
      <div class="dialog-actions"><button class="ghost" type="button" data-cancel>Cancel</button>
      <button class="ghost" type="button" data-preview>Preview</button><button type="submit">Save article</button></div>
      </form>`;
    page.append(dlg);
    const form = dlg.querySelector("form");
    const preview = form.querySelector("[data-preview]");
    const body = form.querySelector(".guide-body");
    const md = form.elements.markdown;
    if (article) for (const key of ["title", "topic", "markdown"]) form.elements[key].value = article[key];
    preview.onclick = () => {
      body.hidden = !body.hidden;
      md.hidden = !body.hidden;
      preview.textContent = body.hidden ? "Preview" : "Edit text";
      if (!body.hidden) articleBody(body, md.value);
    };
    form.querySelector("[data-cancel]").onclick = () => dlg.close();
    dlg.onclose = () => dlg.remove();
    form.onsubmit = async e => {
      e.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      if (article) data.revision = article.revision;
      const save = form.querySelector('[type="submit"]');
      save.disabled = true;
      try {
        const result = await api(article ? "/api/wiki/" + article.id : "/api/wiki", {
          method: article ? "PUT" : "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
        });
        dlg.close();
        if (!page.isConnected) return;
        if (article) await wikiPage(view, result.id, api, esc);
        else location.hash = "#/wiki/" + result.id;
      } catch (err) {
        form.querySelector("[role=alert]").textContent = err.message;
        save.disabled = false;
      }
    };
    dlg.showModal();
  }
}
