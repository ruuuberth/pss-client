import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("../frontend/index.html", import.meta.url), "utf8");
const scripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
  .map((m) => m[1])
  .filter((src) => src.includes("function parseUtc("));
if (scripts.length !== 1) {
  throw new Error(`Se esperaba un único <script> con las funciones de inmunidad; encontrados ${scripts.length}`);
}
const SCRIPT = scripts[0];

function skipString(src, i) {
  const quote = src[i];
  i += 1;
  while (i < src.length) {
    if (src[i] === "\\") { i += 2; continue; }
    if (src[i] === quote) return i + 1;
    i += 1;
  }
  return i;
}

function skipComment(src, i) {
  if (src.startsWith("//", i)) {
    const end = src.indexOf("\n", i + 2);
    return end === -1 ? src.length : end + 1;
  }
  if (src.startsWith("/*", i)) {
    const end = src.indexOf("*/", i + 2);
    return end === -1 ? src.length : end + 2;
  }
  return i;
}

function findMatching(src, start, open, close) {
  let depth = 0;
  let i = start;
  while (i < src.length) {
    const ch = src[i];
    if (ch === '"' || ch === "'" || ch === "`") { i = skipString(src, i); continue; }
    const afterComment = skipComment(src, i);
    if (afterComment !== i) { i = afterComment; continue; }
    if (ch === open) depth += 1;
    else if (ch === close) {
      depth -= 1;
      if (depth === 0) return i;
    }
    i += 1;
  }
  throw new Error(`No se encontró el cierre '${close}'`);
}

function fnBody(name) {
  const start = SCRIPT.search(new RegExp(`(?:^|\\n)function\\s+${name}\\s*\\(`));
  if (start === -1) {
    throw new Error(`No se encontró la declaración function ${name}() al inicio de línea`);
  }
  try {
    const paren = SCRIPT.indexOf("(", start);
    const parenEnd = findMatching(SCRIPT, paren, "(", ")");
    const brace = SCRIPT.indexOf("{", parenEnd);
    const braceEnd = findMatching(SCRIPT, brace, "{", "}");
    const body = SCRIPT.slice(brace + 1, braceEnd);
    if (!body.trim()) throw new Error("cuerpo vacío");
    return body;
  } catch (err) {
    throw new Error(`No se pudo extraer function ${name}(): ${err.message}`);
  }
}

const FNS =
  `\nfunction parseUtc(s) {${fnBody("parseUtc")}\n}` +
  `\nfunction formatUtc(date) {${fnBody("formatUtc")}\n}` +
  `\nfunction formatCountdown(remainS) {${fnBody("formatCountdown")}\n}` +
  `\nfunction immunityCellBody(im, now = Date.now()) {${fnBody("immunityCellBody")}\n}` +
  `\nfunction immunityRow() {${fnBody("immunityRow")}\n}` +
  `\nfunction tickImmunity() {${fnBody("tickImmunity")}\n}`;

const EXPECTED_FUNCTIONS = [
  "parseUtc",
  "formatUtc",
  "formatCountdown",
  "immunityCellBody",
  "immunityRow",
  "tickImmunity",
];
const missingFunctions = EXPECTED_FUNCTIONS.filter((name) => !FNS.includes(`function ${name}(`));
if (missingFunctions.length) {
  throw new Error(`FNS incompleto: faltan ${missingFunctions.join(", ")}`);
}
try {
  new vm.Script(FNS);
} catch (err) {
  throw new Error(`FNS no es JavaScript válido: ${err.message}`);
}

function immunityJson(im) {
  if (im === null) return "null";
  if (typeof im !== "object" || Array.isArray(im)) {
    throw new Error("immunity debe ser un objeto o null");
  }
  const unexpected = Object.keys(im).filter((k) => k !== "active" && k !== "until");
  if (unexpected.length) {
    throw new Error(`Claves inesperadas en immunity: ${unexpected.join(", ")}`);
  }
  if (typeof im.active !== "boolean") {
    throw new Error("immunity.active debe ser boolean");
  }
  if (im.until !== null && typeof im.until !== "string") {
    throw new Error("immunity.until debe ser string o null");
  }
  return JSON.stringify({ active: im.active, until: im.until });
}

function sandbox(cellExpr) {
  return `
  const shipData = { immunity: JSON.parse(__IMMUNITY_JSON__) };
  const IMMUNITY_LABEL = "Protección (inmunidad PvP)";
  const row = (k, v, cell) => "<tr><td class='sub2'>" + k + "</td><td class='strong'" +
    (cell ? ' data-cell="' + cell + '"' : "") + ">" + (v ?? "—") + "</td></tr>";
  let stopped = 0;
  function stopImmunityClock() { stopped++; }
  ${
    cellExpr !== null
      ? `const __cell = { innerHTML: "" };
  const document = { querySelector: (sel) => (${cellExpr})(sel) };`
      : ""
  }
`;
}

const CELL = `__cell`;
const ROWS_PRESENT = `sel => sel === '#ovShip td[data-cell="immunity"]' ? ${CELL} : null`;

function runWithFrozenClock(iso, code, globals = {}) {

  if (/[zZ]$|[+-]\d{2}:?\d{2}$/.test(iso)) {
    throw new Error(`ISO ya contiene zona horaria: ${iso}`);
  }
  const epoch = Date.parse(iso + "Z");
  if (Number.isNaN(epoch)) throw new Error("ISO inválido: " + iso);
  const sandboxGlobals = Object.assign(Object.create(null), { __IMMUNITY_JSON__: "null" }, globals);
  const context = vm.createContext(sandboxGlobals, {
    codeGeneration: { strings: false, wasm: false },
  });
  vm.runInContext(`Date.now = () => ${epoch};`, context);
  return vm.runInContext(`(function () {\n${code}\n})()`, context, { timeout: 1000 });
}

let n = 0;
const results = [];
function check(desc, cond) {
  n += 1;
  results.push(`${cond ? "PASS" : "FAIL"} ${String(n).padStart(2)} — ${desc}`);
}

const untilOf = (offsetSec, iso) =>
  new Date(Date.parse(iso + "Z") + offsetSec * 1000).toISOString().slice(0, 19);

const renderRow = (im, now) =>
  runWithFrozenClock(now, sandbox(null) + FNS + "\nreturn immunityRow()", {
    __IMMUNITY_JSON__: immunityJson(im),
  });

const tickCell = (im, now) =>
  runWithFrozenClock(
    now,
    sandbox(ROWS_PRESENT) + FNS + "\ntickImmunity(); return __cell.innerHTML",
    { __IMMUNITY_JSON__: immunityJson(im) }
  );

{
  const NOW = "2026-10-12T12:00:00";
  const cases = [
    [3600, "verde sin pill (01:00:00)", "var(--success)", false, "01:00:00"],
    [3599, "warn + pill (00:59:59)", "var(--warn)", true, "00:59:59"],
    [1, "warn + pill (00:00:01)", "var(--warn)", true, "00:00:01"],
  ];
  for (const [off, desc, color, pill, cd] of cases) {
    const out = renderRow({ active: true, until: untilOf(off, NOW) }, NOW);
    check(
      `A: render ${off}s → ${desc}`,
      out.includes(color) &&
        out.includes(cd) &&
        out.includes("vence en") &&
        (pill ? out.includes("pill warn") : !out.includes("pill warn")) &&
        !out.includes("vencida")
    );
  }
}

{
  const NOW = "2026-10-12T12:00:00";
  for (const off of [0, -1, -3600]) {

    for (const active of [true, false]) {
      const out = renderRow({ active, until: untilOf(off, NOW) }, NOW);
      check(
        `B: render delta ${off}s (active=${active}) → var(--danger) '⚠ vencida'`,
        out.includes("var(--danger)") && out.includes("vencida") && !out.includes("00:00:00")
      );
    }
  }

  {
    const out1 = renderRow({ active: true, until: "garbage" }, NOW);
    const out2 = renderRow({ active: true, until: null }, NOW);
    check(
      "B: render until no parseable → sin countdown inventado; '(fecha desconocida)'",
      out1.includes("var(--success)") &&
        out1.includes("activa hasta (fecha desconocida)") &&
        !out1.includes("vence en") &&
        !out1.includes("garbage") &&
        out2.includes("activa hasta (fecha desconocida)") &&
        !out2.includes("vence en")
    );
  }

  {
    const out = renderRow({ active: true, until: "2026-99-99T09:00:00" }, NOW);
    check(
      "B: render fecha imposible 2026-99-99 → sin countdown inventado",
      !out.includes("vence en") && out.includes("activa hasta")
    );
  }

  {
    const out = renderRow({ active: false, until: untilOf(600, NOW) }, NOW);
    check(
      "B: render inactiva con fecha futura → 'sin inmunidad activa' en gris",
      out.includes("var(--text-3)") && out.includes("sin inmunidad activa")
    );
  }
  {
    const payload = '<img src=x onerror="alert(1)">';
    const out1 = renderRow({ active: true, until: payload }, NOW);
    const out2 = renderRow({ active: true, until: untilOf(600, NOW) + payload }, NOW);
    check(
      "B: until con HTML no se vuelca crudo en la celda",
      !out1.includes("<img") && !out2.includes("<img") &&
        !out1.includes("onerror") && !out2.includes("onerror") &&
        out1.includes("fecha desconocida") && out2.includes("vence en")
    );
  }
}

{
  const NOW = "2026-10-12T12:00:00";
  for (const off of [0, -1]) {
    for (const active of [true, false]) {
      const out = tickCell({ active, until: untilOf(off, NOW) }, NOW);
      check(
        `C: tick delta ${off}s (active=${active}) → celda var(--danger) '⚠ vencida'`,
        out.includes("var(--danger)") && out.includes("vencida")
      );
    }
  }
  {
    const out = tickCell({ active: true, until: untilOf(3599, NOW) }, NOW);
    check(
      "C: tick 3599s → warn + pill '⚠ <1h' + 00:59:59",
      out.includes("var(--warn)") && out.includes("pill warn") && out.includes("00:59:59")
    );
  }
  {
    const out = tickCell({ active: true, until: untilOf(3600, NOW) }, NOW);
    check("C: tick 3600s → verde sin pill (01:00:00)", out.includes("var(--success)") && !out.includes("pill warn") && out.includes("01:00:00"));
  }

  {
    const out = runWithFrozenClock(
      NOW,
      sandbox("() => null") + FNS + "\ntickImmunity(); return 'no-op ok'",
      { __IMMUNITY_JSON__: immunityJson({ active: true, until: untilOf(60, NOW) }) }
    );
    check("C: tick con celda ausente en DOM → no-op sin excepción", out === "no-op ok");
  }

  {
    const code =
      sandbox(null) + FNS +
      "\ntickImmunity(); return stopped === 1 ? 'detenido' : 'NO detenido'";
    const out = runWithFrozenClock(NOW, code);
    check("C: tick sin datos → stopImmunityClock() llamado", out === "detenido");
  }
}

{
  const NOW = "2026-10-12T12:00:00";
  const code =
    sandbox(null) + FNS +
    "\nreturn JSON.stringify([" +
    "parseUtc('2026-10-12T02:48:43')?.getTime() ?? null, " +
    "parseUtc(null), parseUtc(''), parseUtc('garbage'), " +
    "parseUtc('2026-99-99T09:00:00'), parseUtc('2026-02-30T09:00:00'), " +
    "parseUtc('2026-10-12T25:00:00'), parseUtc('2026-10-12T12:60:00')])";
  const out = JSON.parse(runWithFrozenClock(NOW, code));
  check("D: parseUtc interpreta la fecha en UTC (epoch exacto)", out[0] === Date.parse("2026-10-12T02:48:43Z"));
  check("D: parseUtc(null) → null", out[1] === null);
  check("D: parseUtc('') → null", out[2] === null);
  check("D: parseUtc('garbage') → null", out[3] === null);
  check("D: parseUtc('2026-99-99T09:00:00') → null (mes/día fuera de rango)", out[4] === null);
  check("D: parseUtc('2026-02-30T09:00:00') → null (día inexistente)", out[5] === null);
  check("D: parseUtc('2026-10-12T25:00:00') → null (hora fuera de rango)", out[6] === null);
  check("D: parseUtc('2026-10-12T12:60:00') → null (minuto fuera de rango)", out[7] === null);
}

{
  const NOW = "2026-10-12T12:00:00";
  const cellBody = (im) =>
    runWithFrozenClock(
      NOW,
      sandbox(null) + FNS + "\nreturn immunityCellBody(shipData.immunity)",
      { __IMMUNITY_JSON__: immunityJson(im) }
    );
  for (const [off, desc] of [[3599, "3599s"], [0, "delta 0"], [-1, "delta -1s"]]) {
    for (const active of [true, false]) {
      const im = { active, until: untilOf(off, NOW) };
      const body = cellBody(im);
      const rowOut = renderRow(im, NOW);
      const tickOut = tickCell(im, NOW);
      check(
        `E: ${desc} (active=${active}) → render y tick pintan el mismo cuerpo`,
        rowOut.includes(body) && tickOut === body
      );
    }
  }

  check(
    "E: immunityRow emite data-cell='immunity'",
    renderRow({ active: true, until: untilOf(3600, NOW) }, NOW).includes('data-cell="immunity"')
  );
}

console.log(results.join("\n"));
const fails = results.filter((r) => r.startsWith("FAIL")).length;
console.log(`\n${n - fails}/${n} checks passed`);
process.exit(fails ? 1 : 0);
