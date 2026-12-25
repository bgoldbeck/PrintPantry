// Helpers to organize and filter STL parts on the model page.

const TYPE_DIRS = new Set([
  "stl", "stls", "3mf", "3mfs", "gcode", "gcodes", "sliced", "prints", "print files",
  "files", "models", "model", "project", "projects", "source", "sources",
]);

const STOP_WORDS = new Set([
  "for", "of", "with", "and", "or", "the", "a", "an", "to", "in", "on", "by", "from",
]);

const UNIT_OR_NUM = /^(\d+([.,]\d+)?\s*(mm|cm|m|in|deg|t|teeths?|x)?|v\d+|m\d+)$/i;

export const stlStem = (name) => String(name ?? "").replace(/\.stl$/i, "");

export const naturalCompare = (a, b) =>
  String(a ?? "").localeCompare(String(b ?? ""), undefined, { numeric: true, sensitivity: "base" });

export const pieceKey = (name) => stlStem(String(name ?? "").trim()).replace(/[\s_]+/g, " ").trim().toLowerCase();

/**
 * Which pieces of a project 3MF are the ticked STLs? `items` are the slicer's
 * pieces ("Object" or "Object · Part"), `stems` the ticked STL names.
 * Names must match whole ("Strap" is not "Pen fit test - strap"); a copy's
 * "(2)" is ignored. Returns the pieces to leave off and the names not found.
 */
export function pickPieces(items, stems) {
  const wanted = new Map(stems.map((s) => [pieceKey(s), s]));
  const found = new Set();
  const off = items.filter((it) => {
    const segs = String(it.name ?? "").split(" · ");
    const names = [segs.join(" "), segs[0], segs[segs.length - 1]].map(pieceKey);
    const hits = [...names, ...names.map((n) => n.replace(/ ?\(\d+\)$/, ""))].filter((n) => wanted.has(n));
    hits.forEach((n) => found.add(n));
    return !hits.length;
  }).map((it) => it.key);
  return { off, missing: [...wanted].filter(([k]) => !found.has(k)).map(([, s]) => s) };
}

/** Folder inside the model directory, skipping type-only folders like `stls/`. */
export function stlSubdir(file, modelPath) {
  const path = String(file?.path ?? "");
  if (!modelPath || modelPath.includes("#")) return "";
  const prefix = modelPath.endsWith("/") ? modelPath : `${modelPath}/`;
  if (!path.startsWith(prefix)) return "";
  const rel = path.slice(prefix.length);
  const slash = rel.lastIndexOf("/");
  if (slash <= 0) return "";
  const dirs = rel
    .slice(0, slash)
    .split("/")
    .filter((d) => d && !TYPE_DIRS.has(d.toLowerCase()));
  return dirs.join("/");
}

/**
 * Split an STL stem into leading prefix tokens, stopping at a ` - ` sub-part
 * separator once we already have at least one word.
 */
function leadingWords(stem) {
  const beforeSep = stem.split(/\s+-\s+/);
  const head = beforeSep[0].trim();
  const source = head || stem;
  return source.split(/[\s_-]+/).filter(Boolean);
}

function commonPrefixWords(stems) {
  const lists = stems.map(leadingWords);
  const first = lists[0] || [];
  let len = 0;
  const max = Math.min(3, ...lists.map((w) => w.length));
  for (let i = 0; i < max; i++) {
    const w = first[i].toLowerCase();
    if (!lists.every((arr) => arr[i].toLowerCase() === w)) break;
    len = i + 1;
  }
  // Drop trailing connectors/units so labels read like "Spooler Centering Disc" instead of "... for".
  while (len > 1 && (STOP_WORDS.has(first[len - 1].toLowerCase()) || UNIT_OR_NUM.test(first[len - 1]))) {
    len--;
  }
  return first.slice(0, len);
}

function prefixGroupItems(items) {
  const ordered = [...items].sort((a, b) => naturalCompare(stlStem(a.name), stlStem(b.name)));
  const clusters = new Map();
  const singles = [];

  for (const f of ordered) {
    const words = leadingWords(stlStem(f.name));
    const w0 = words[0] || "";
    const key = w0.toLowerCase();
    if (!w0 || UNIT_OR_NUM.test(w0)) {
      singles.push(f);
      continue;
    }
    if (!clusters.has(key)) clusters.set(key, []);
    clusters.get(key).push(f);
  }

  const groups = [];
  for (const [key, list] of clusters.entries()) {
    if (list.length < 2) {
      singles.push(...list);
      continue;
    }
    const prefix = commonPrefixWords(list.map((f) => stlStem(f.name)));
    if (prefix.length === 1 && prefix[0].length < 2) {
      singles.push(...list);
      continue;
    }
    groups.push({
      key: `prefix:${key}`,
      label: prefix.join(" "),
      items: list,
    });
  }

  groups.sort((a, b) => naturalCompare(a.label, b.label));
  if (singles.length) {
    singles.sort((a, b) => naturalCompare(stlStem(a.name), stlStem(b.name)));
    groups.push({ key: "other", label: "Other", items: singles });
  }
  return groups;
}

function formatDirLabel(dir) {
  if (!dir) return "Main";
  if (dir.toLowerCase() === "generated") return "Generated";
  return dir;
}

/**
 * Group STLs by subfolder and/or shared name prefixes when helpful.
 * Returns { grouped, groups, sorted }.
 */
export function groupStls(stls, modelPath = "") {
  const list = [...(stls || [])];
  if (!list.length) return { grouped: false, groups: [], sorted: [] };

  const byDir = new Map();
  for (const f of list) {
    const dir = stlSubdir(f, modelPath);
    if (!byDir.has(dir)) byDir.set(dir, []);
    byDir.get(dir).push(f);
  }

  // Only one directory (usually root): sort naturally, and prefix-group when >= 6 parts.
  if (byDir.size === 1) {
    const [onlyDir, items] = [...byDir.entries()][0];
    const sorted = [...items].sort((a, b) => naturalCompare(stlStem(a.name), stlStem(b.name)));
    if (sorted.length < 6) {
      return {
        grouped: false,
        groups: [{ key: onlyDir || "all", label: formatDirLabel(onlyDir), items: sorted }],
        sorted,
      };
    }
    const groups = prefixGroupItems(sorted);
    if (groups.length <= 1) {
      return { grouped: false, groups, sorted };
    }
    return {
      grouped: true,
      groups,
      sorted: groups.flatMap((g) => g.items),
    };
  }

  // Multiple directories (e.g. root + generated/ or variant folders).
  const dirOrder = [...byDir.keys()].sort((a, b) => {
    if (a === "") return -1;
    if (b === "") return 1;
    const ag = a.toLowerCase() === "generated";
    const bg = b.toLowerCase() === "generated";
    if (ag !== bg) return ag ? 1 : -1;
    return naturalCompare(a, b);
  });

  const groups = [];
  for (const dir of dirOrder) {
    const items = [...byDir.get(dir)].sort((a, b) => naturalCompare(stlStem(a.name), stlStem(b.name)));
    if (dir === "" && items.length >= 6) {
      const sub = prefixGroupItems(items);
      if (sub.length > 1) {
        groups.push(...sub);
        continue;
      }
    }
    groups.push({
      key: `dir:${dir}`,
      label: formatDirLabel(dir),
      items,
    });
  }

  return {
    grouped: groups.length > 1,
    groups,
    sorted: groups.flatMap((g) => g.items),
  };
}

/** Return true if every space-separated search term matches the file name or subfolder. */
export function matchesPartQuery(file, subdir, query) {
  const terms = String(query ?? "").trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return true;
  const hay = `${file?.name ?? ""} ${subdir ?? ""}`.toLowerCase();
  return terms.every((t) => hay.includes(t));
}

export const UNSORTED = "Unsorted";

/**
 * Sections the user made by hand (``m.sections`` from the API) win over the
 * automatic grouping: one group per section in its order, then "Unsorted"
 * (auto-grouped by name when it's long). Without sections, groupStls as before.
 */
export function sectionedGroups(files, sections, modelPath = "") {
  const order = sections?.order || [];
  const secOf = (f) => sections?.files?.[f.id]?.section || "";
  if (!order.length) return groupStls(files, modelPath);
  const sortItems = (items) => [...items].sort((a, b) => naturalCompare(stlStem(a.name), stlStem(b.name)));
  const groups = [];
  for (const name of order) {
    const items = files.filter((f) => secOf(f) === name);
    if (items.length) groups.push({ key: `section:${name}`, label: name, section: name, items: sortItems(items) });
  }
  const rest = files.filter((f) => !order.includes(secOf(f)));
  if (rest.length) groups.push({ key: "section:", label: UNSORTED, section: "", items: sortItems(rest) });
  return { grouped: groups.length > 1 || !!groups[0]?.section, groups, sorted: groups.flatMap((g) => g.items) };
}
