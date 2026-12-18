// Filament use (#/usage): grams per colour + material per month, logged from
// finished prints, with the spools still on hand and when to reorder.
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path) {
  const res = await fetch(path);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

const MONTH = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const monthLabel = (ym) => { const [y, m] = ym.split("-").map(Number); return m === 1 ? `${MONTH[0]} ${String(y).slice(2)}` : MONTH[m - 1]; };
const grams = (g) => (g >= 1000 ? `${(g / 1000).toFixed(g >= 10000 ? 0 : 1)} kg` : `${Math.round(g)} g`);
const lasts = (m) => (m == null ? "" : m < 1 ? `${Math.max(1, Math.round(m * 4.3))} wk` : m >= 24 ? "2+ yr" : `${m.toFixed(m < 3 ? 1 : 0)} mo`);

const STATUS = {
  out: ["Out", "Used lately and no spool left. Buy now.", "bad"],
  reorder: ["Reorder", "Runs out within about 2 months at your recent rate. Order more.", "warn"],
  last: ["Last spool", "About one spool left, but it lasts more than 2 months at your recent rate.", "last"],
  ok: ["OK", "More than one spool on hand.", "ok"],
  idle: ["Not used lately", "Spools on hand, not printed in the last 3 months.", ""],
  none: ["", "", ""],
};

export async function usagePage(view) {
  document.title = "Filament use · Print Pantry";
  let months = Number(localStorage.getItem("pp.usage.months")) || 6;
  async function paint() {
    const d = await api(`/api/usage?months=${months}&tz_offset=${new Date().getTimezoneOffset()}`);
    const max = Math.max(1, ...d.rows.flatMap((r) => d.months.map((m) => r.months[m])));
    const cur = d.months[d.months.length - 1];
    const alerts = d.rows.filter((r) => r.status === "out" || r.status === "reorder");
    const cell = (g) => (g ? `<td class="num" style="--a:${Math.round((g / max) * 38)}%">${grams(g)}</td>` : `<td class="num zero">·</td>`);
    const row = (r) => {
      const [word, tip, kind] = STATUS[r.status] || STATUS.none;
      return `<tr>
        <th scope="row"><span class="use-name"><i class="use-dot" style="--c:${esc(r.color || "transparent")}"></i>
          <span>${esc(r.color_name)} <b>${esc(r.material || "?")}</b></span></span></th>
        ${d.months.map((m) => cell(r.months[m])).join("")}
        <td class="num strong">${r.total ? grams(r.total) : ""}</td>
        <td class="num">${r.per_month ? grams(r.per_month) : ""}</td>
        <td class="num">${r.spools ? `${grams(r.left_g)} <small>(${r.spools} spool${r.spools === 1 ? "" : "s"})</small>` : '<small class="muted">none</small>'}</td>
        <td class="num">${lasts(r.lasts_months)}</td>
        <td>${word ? `<span class="use-chip ${kind}" title="${esc(tip)}">${word}</span>` : ""}</td>
      </tr>`;
    };
    view.innerHTML = `
      <div class="page-head"><h1>Filament use</h1>
        <div class="use-range" role="group" aria-label="How many months">
          ${[6, 12].map((n) => `<button class="small${n === months ? "" : " ghost"}" data-months="${n}">${n} months</button>`).join("")}
        </div></div>
      <p class="sub">${grams(d.total)} used in the last ${months} months over ${d.prints} print${d.prints === 1 ? "" : "s"}.
        Logged by itself from every finished print; cancelled prints count as far as they got.</p>
      ${alerts.length ? `<div class="notice use-alert"><b>Time to reorder:</b> ${alerts.map((r) =>
        `${esc(r.color_name)} ${esc(r.material)} (${r.spools ? `${grams(r.left_g)} left, about ${lasts(r.lasts_months)}` : "none left"})`).join(" · ")}</div>` : ""}
      ${d.rows.length ? `<div class="use-wrap"><table class="use-table">
        <thead><tr><th scope="col">Colour and material</th>
          ${d.months.map((m) => `<th scope="col" class="num">${monthLabel(m)}${m === cur ? " <small>so far</small>" : ""}</th>`).join("")}
          <th scope="col" class="num">Total</th><th scope="col" class="num" title="Average over the last 3 months">Per month</th>
          <th scope="col" class="num">On hand</th><th scope="col" class="num" title="On hand / per month">Lasts</th><th scope="col"></th></tr></thead>
        <tbody>${d.rows.map(row).join("")}</tbody>
        <tfoot><tr><th scope="row">All filament</th>${d.months.map((m) => `<td class="num">${d.totals[m] ? grams(d.totals[m]) : ""}</td>`).join("")}
          <td class="num strong">${grams(d.total)}</td><td colspan="4"></td></tr></tfoot>
      </table></div>` : '<div class="notice">No finished prints with filament amounts yet.</div>'}
      <p class="muted">Per month is the average of the last 3 months. Colours come from the spool the print was taken off, or from the slicer.
        Last spool shows when a colour you use is down to about one spool; Reorder when it runs out within about 2 months.</p>`;
    view.querySelectorAll("[data-months]").forEach((b) => (b.onclick = () => {
      months = Number(b.dataset.months);
      localStorage.setItem("pp.usage.months", String(months));
      paint();
    }));
  }
  await paint();
}
