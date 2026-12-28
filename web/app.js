"use strict";
/* Whence page. The engine runs in Python inside a worker. Everything that
   reads a finished trace is plain JavaScript, so the page is useful before
   Python has loaded. The pure functions at the top have no DOM use and can
   be loaded in Node for tests. */

const RUN_LIMIT_MS = 10000; // a run gets this long once Python is ready
const BOOT_LIMIT_MS = 60000; // loading Python the first time
const MAX_STEPS = 60; // a loop can make thousands of events; cap the readout

// Built-in example, used only if web/examples.json is missing or empty.
const ev = (id, line, kind, fields = {}) => ({
  id, line, end_line: line, kind, func: "<module>", frame: 0,
  control: null, call: null, taken: null, reads: [], writes: [], ...fields,
});

const FIXTURE = {
  id: "discount",
  title: "A discount that adds",
  hook: "The discount was meant to take 10 percent off. Click the wrong number.",
  source: [
    "def apply_discount(price, percent):",
    "    return price - price * percent / 100",
    "",
    "prices = [40, 25]",
    "shipping = 6",
    "total = 0",
    "for p in prices:",
    "    total += p",
    "total = apply_discount(total, -10)",
    'print(f"Items: {len(prices)}")',
    'print(f"You pay {total}")',
    "",
    "def refund(order):",
    "    return order * 0.5",
  ].join("\n"),
  stdin: "",
  trace: {
    ok: true,
    truncated: false,
    error: null,
    stdout: [
      { text: "Items: 2", event: 13 }, { text: "\n", event: 13 },
      { text: "You pay 71.5", event: 14 }, { text: "\n", event: 14 },
    ],
    executed_lines: [1, 2, 4, 5, 6, 7, 8, 9, 10, 11],
    events: [
      ev(0, 1, "def", { writes: [{ name: "apply_discount", value: "<function>" }] }),
      ev(1, 4, "assign", { writes: [{ name: "prices", value: "[40, 25]" }] }),
      ev(2, 5, "assign", { writes: [{ name: "shipping", value: "6" }] }),
      ev(3, 6, "assign", { writes: [{ name: "total", value: "0" }] }),
      ev(4, 7, "for", { taken: true, reads: [{ name: "prices", value: "[40, 25]", from: 1 }], writes: [{ name: "p", value: "40" }] }),
      ev(5, 8, "augassign", { control: 4, reads: [{ name: "total", value: "0", from: 3 }, { name: "p", value: "40", from: 4 }], writes: [{ name: "total", value: "40" }] }),
      ev(6, 7, "for", { taken: true, reads: [{ name: "prices", value: "[40, 25]", from: 1 }], writes: [{ name: "p", value: "25" }] }),
      ev(7, 8, "augassign", { control: 6, reads: [{ name: "total", value: "40", from: 5 }, { name: "p", value: "25", from: 6 }], writes: [{ name: "total", value: "65" }] }),
      ev(8, 7, "for", { taken: false, reads: [{ name: "prices", value: "[40, 25]", from: 1 }] }),
      ev(9, 9, "assign", { control: 8, reads: [{ name: "total", value: "65", from: 7 }, { name: "apply_discount()", value: "71.5", from: 12 }], writes: [{ name: "total", value: "71.5" }] }),
      ev(10, 1, "param", { func: "apply_discount", frame: 1, call: 9, reads: [{ name: "total", value: "65", from: 7 }], writes: [{ name: "price", value: "65" }] }),
      ev(11, 1, "param", { func: "apply_discount", frame: 1, call: 9, writes: [{ name: "percent", value: "-10" }] }),
      ev(12, 2, "return", { func: "apply_discount", frame: 1, call: 9, reads: [{ name: "price", value: "65", from: 10 }, { name: "percent", value: "-10", from: 11 }], writes: [{ name: "return", value: "71.5" }] }),
      ev(13, 10, "expr", { reads: [{ name: "prices", value: "[40, 25]", from: 1 }] }),
      ev(14, 11, "expr", { reads: [{ name: "total", value: "71.5", from: 9 }] }),
    ],
  },
  start: { event: 14, name: "total" },
};

// Inbound edges of one event. `only` is a read name when the start event is
// asked about one value; then no control or call edges are followed.
function inbound(e, byId, only) {
  const out = [];
  for (const r of e.reads) {
    if (r.from == null || !byId.has(r.from)) continue;
    if (only != null && r.name !== only) continue;
    out.push({ from: r.from, edge: { from: r.from, to: e.id, name: r.name, value: r.value, type: "data" } });
  }
  if (only == null) {
    if (e.control != null && byId.has(e.control)) {
      out.push({ from: e.control, edge: { from: e.control, to: e.id, name: null, value: null, type: "control" } });
    }
    if (e.call != null && byId.has(e.call)) {
      out.push({ from: e.call, edge: { from: e.call, to: e.id, name: null, value: null, type: "call" } });
    }
  }
  return out;
}

// A program packed into the part of a link after "#", which browsers do not send to the server.
const LINK_LIMIT = 30000; // characters; longer links get cut by chat apps and mail
function packProgram(source, stdin) {
  let bytes = "";
  for (const b of new TextEncoder().encode(JSON.stringify([source, stdin]))) bytes += String.fromCharCode(b);
  return btoa(bytes).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// The program in a link, or null when the text is not one (cut short, or made by hand).
function unpackProgram(text) {
  if (text.length > LINK_LIMIT) return null;
  try {
    const bytes = Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
    const got = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    if (!Array.isArray(got) || got.length !== 2 || !got.every((s) => typeof s === "string")) return null;
    return { source: got[0], stdin: got[1] };
  } catch (err) {
    return null;
  }
}

// For a question about a call result "f()": the reads that were its arguments.
// Same as argument_reads in whence/engine.py, which explains it.
function argumentReads(e, name) {
  const out = [];
  if (!name.endsWith("()")) return out;
  e.reads.forEach((r, end) => {
    if (r.name !== name) return;
    const func = e.reads.slice(0, end).map((x) => x.name).lastIndexOf(name.slice(0, -2));
    for (const a of e.reads.slice(func + 1, end)) if (a.from != null && !out.includes(a)) out.push(a);
  });
  return out;
}

// Backward closure from one event. Ids follow START order, so a call's return
// can point back at an earlier event: the `seen` set stops the walk looping.
// Returns events and lines ascending, the edges, and `order`: breadth first
// from the start, so the nearest causes come first.
function why(trace, start, name = null) {
  const byId = new Map(trace.events.map((e) => [e.id, e]));
  if (!byId.has(start)) return { events: [], lines: [], edges: [], order: [] };
  const seen = new Set([start]);
  const order = [start];
  const edges = [];
  const keys = new Set();
  const queue = [{ id: start, only: name }];
  let returned = false;
  for (let i = 0; i < queue.length; i++) {
    const { id, only } = queue[i];
    for (const { from, edge } of inbound(byId.get(id), byId, only)) {
      const key = `${edge.from}|${edge.to}|${edge.name}|${edge.type}`;
      if (!keys.has(key)) {
        keys.add(key);
        edges.push(edge);
      }
      if (!seen.has(from)) {
        seen.add(from);
        order.push(from);
        queue.push({ id: from, only: null });
      } else if (from === start && id !== start && name != null && edge.type === "data" && !returned) {
        returned = true; // a parameter came from the line asked about: go on through its arguments
        for (const r of argumentReads(byId.get(start), name)) {
          if (!byId.has(r.from)) continue;
          const k = `${r.from}|${start}|${r.name}|data`;
          if (!keys.has(k)) {
            keys.add(k);
            edges.push({ from: r.from, to: start, name: r.name, value: r.value, type: "data" });
          }
          if (!seen.has(r.from)) {
            seen.add(r.from);
            order.push(r.from);
            queue.push({ id: r.from, only: null });
          }
        }
      }
    }
  }
  const events = [...seen].sort((a, b) => a - b);
  const lines = [...new Set(events.map((id) => byId.get(id).line))].sort((a, b) => a - b);
  return { events, lines, edges, order };
}

// The lines of a thread, most likely cause first: the same method as
// whence/rank.py, which explains it. tests/why_check.cjs compares the two.
// Cheap links from the wrong value come first; lines that feed almost
// everything, and lines that only name or pass on a value, are pushed down.
const LINK_COST = { data: 1, call: 1, control: 2 };
const PLUMB_PENALTY = 6;
const HUB_WEIGHT = 80;
const PLUMBING = [
  /^\s*(def|class)\s/,
  /^\s*return\s+(?!(?:None|True|False)\b)[^\W\d]\w*\s*(#.*)?$/,
  /^[^=#'"]*[^=!<>+\-*/%&|^:#'"\s]\s*=\s*(\[\s*\]|\{\s*\}|(dict|list|set)\(\s*\))\s*(#.*)?$/,
];

// For each line, the share of all events that depend on it. Causes always run
// earlier, so one pass in order is enough. Same for every question on a run.
function hubShare(trace) {
  const byId = new Map(trace.events.map((e) => [e.id, e]));
  const masks = new Map();
  const counts = new Map();
  for (const e of trace.events) {
    const lines = new Set();
    for (const { from } of inbound(e, byId, null)) {
      if (from >= e.id) continue;
      for (const n of masks.get(from)) lines.add(n);
      lines.add(byId.get(from).line);
    }
    masks.set(e.id, lines);
    for (const n of lines) counts.set(n, (counts.get(n) || 0) + 1);
  }
  const total = Math.max(trace.events.length, 1);
  return new Map([...counts].map(([n, c]) => [n, c / total]));
}

function likelyLines(source, trace, start, name = null, share = hubShare(trace)) {
  const byId = new Map(trace.events.map((e) => [e.id, e]));
  if (!byId.has(start)) return [];
  const cost = new Map([[start, 0]]);
  let returned = false;
  const buckets = [[start]]; // costs are small whole numbers, so a list per cost replaces a heap
  for (let c = 0; c < buckets.length; c++) {
    for (const id of buckets[c] || []) {
      if (cost.get(id) !== c) continue;
      for (const { from, edge } of inbound(byId.get(id), byId, id === start ? name : null)) {
        let next = c + LINK_COST[edge.type];
        let causes = [from];
        if (from === start && id !== start && name != null && !returned && byId.get(id).reads.some((r) => r.from === start)) {
          returned = true; // as in why(): on through the arguments of the call asked about
          causes = argumentReads(byId.get(start), name).map((r) => r.from);
          next += LINK_COST.data;
        }
        for (const cause of causes) {
          if (!byId.has(cause) || next >= (cost.has(cause) ? cost.get(cause) : Infinity)) continue;
          cost.set(cause, next);
          (buckets[next] = buckets[next] || []).push(cause);
        }
      }
    }
  }
  const best = new Map();
  for (const [id, c] of cost) {
    const n = byId.get(id).line;
    if (!best.has(n) || c < best.get(n)) best.set(n, c);
  }
  const text = source.split("\n");
  const score = (n) => best.get(n) + HUB_WEIGHT * (share.get(n) || 0) + (PLUMBING.some((p) => p.test(text[n - 1] || "")) ? PLUMB_PENALTY : 0);
  return [...best.keys()].map((n) => [score(n), n]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map((x) => x[1]);
}

// Which time a line ran: "time 2 of 3" for loops and repeated calls.
function passInfo(trace) {
  const byLine = new Map();
  for (const e of trace.events) {
    if (!byLine.has(e.line)) byLine.set(e.line, []);
    byLine.get(e.line).push(e.id);
  }
  const info = new Map();
  for (const ids of byLine.values()) {
    ids.forEach((id, i) => info.set(id, { pass: i + 1, of: ids.length }));
  }
  return info;
}

// Text printed by each event, without the trailing newline.
function printedByEvent(stdout) {
  const joined = new Map();
  for (const s of stdout) joined.set(s.event, (joined.get(s.event) || "") + s.text);
  for (const [id, text] of joined) joined.set(id, text.replace(/\n$/, ""));
  return joined;
}

// What a return gave back, read from the caller that used it. null when nobody used it.
function returnedValue(e, byId) {
  for (const other of byId.values()) {
    const hit = other.reads.find((r) => r.from === e.id && r.name.endsWith("()"));
    if (hit) return hit.value;
  }
  return null;
}

// The reads worth naming: functions themselves are left out, and the same name
// with the same value is said once, linked to its latest cause.
function saidReads(reads) {
  const byText = new Map();
  for (const r of reads) {
    if (/^<(function|builtin_function_or_method|class|type)\b/.test(r.value)) continue;
    const key = `${r.name} (${r.value})`;
    const old = byText.get(key);
    if (!old || (r.from ?? -1) > (old.from ?? -1)) byText.set(key, r);
  }
  return [...byText.values()];
}

// One plain sentence per event. Returns parts: strings, or {kind, id, text}
// for a value to pull the thread from (kind "pull") or a step to jump to
// (kind "jump"). The page turns these into buttons with textContent only.
function describeEvent(e, byId, printed, only = null) {
  const parts = [];
  if (e.kind === "return" && e.writes.length) {
    parts.push(`returned ${e.writes[0].value}`);
  } else if (e.kind === "return" && returnedValue(e, byId) != null) {
    parts.push(`returned ${returnedValue(e, byId)}`);
  } else if (e.writes.length) {
    parts.push(e.writes.map((w) => `${w.name} became ${w.value}`).join(", and "));
  } else if (printed.has(e.id)) {
    parts.push(`printed \u201C${printed.get(e.id)}\u201D`);
  } else if (e.kind === "if" || e.kind === "while") {
    parts.push(`the test was ${e.taken ? "true" : "false"}`);
  } else if (e.kind === "for") {
    parts.push(e.taken ? "the loop took another item" : "the loop had no items left");
  } else {
    parts.push(`${e.kind} ran`);
  }
  parts.push(" here");
  // When the thread follows one named value, only that read is named.
  const reads = saidReads(only == null ? e.reads : e.reads.filter((r) => r.name === only));
  if (reads.length) {
    parts.push(", from ");
    reads.forEach((r, i) => {
      if (i) parts.push(" and ");
      const text = `${r.name} (${r.value})`;
      if (r.from != null && byId.has(r.from)) parts.push({ kind: "pull", id: r.from, text });
      else parts.push(text);
    });
  }
  if (e.control != null && byId.has(e.control)) {
    parts.push(". It ran because line ", { kind: "jump", id: e.control, text: String(byId.get(e.control).line) }, " decided it");
  }
  if (e.call != null && byId.has(e.call)) {
    parts.push(". It was inside a call made from line ", { kind: "jump", id: e.call, text: String(byId.get(e.call).line) });
  }
  parts.push(".");
  return parts;
}

// The read a printed number came from. Tried in order, so the plainest match
// wins: the same text; the same text without quotes; a float read rounded to
// the printed decimals (43.33 from 43.333...); last, a text read that holds the
// number as a whole token (35 inside a report line).
function findRead(reads, piece) {
  const bare = (v) => v.replace(/^(['"])([\s\S]*)\1$/, "$2");
  const decimals = (piece.split(".")[1] || "").length;
  const token = new RegExp("(?<![\\w.-])" + piece.replace(/\./g, "\\.") + "(?![\\w.])");
  return reads.find((r) => r.value === piece)
    || reads.find((r) => bare(r.value) === piece)
    || reads.find((r) => /^-?\d+(\.\d+)?$/.test(r.value) && Number(r.value).toFixed(decimals) === piece)
    || reads.find((r) => token.test(r.value))
    || null;
}

// The source text of one statement (several lines for a long print call).
function statementText(source, e) {
  if (!e) return "";
  return source.split("\n").slice(e.line - 1, e.end_line || e.line).join("\n");
}

// Characters of printed text that are label, not value. A label is the plain
// part of a string literal in the statement: "Top 3: " in f"Top 3: {total}".
// Each literal fragment is found in the output in order, and marked.
function labelRanges(text, statement) {
  const marked = new Array(text.length).fill(false);
  let cursor = 0;
  for (const m of statement.matchAll(/(["'])(.*?)\1/g)) {
    // {...} is a value placeholder, so the literal is split around it.
    for (const frag of m[2].replace(/\{[^}]*\}/g, "\u0000").split("\u0000")) {
      if (!/\d/.test(frag)) continue;
      const at = text.indexOf(frag, cursor);
      if (at < 0) continue;
      marked.fill(true, at, at + frag.length);
      cursor = at + frag.length;
    }
  }
  return marked;
}

// Split printed text into plain pieces and numbers. A number that is a value
// (not label text) becomes a pull on a read's name. Each read is used once, in
// order, so "5 5" from print(a, b) gives a then b; a read is reused only when
// the event read fewer values than were printed. A minus sign or digit right
// before a number makes it part of a word (MH-12), not a number.
function outputPieces(text, e, statement = "") {
  const label = labelRanges(text, statement);
  const used = new Set();
  const out = [];
  let plainFrom = 0;
  for (const m of text.matchAll(/(?<![\w.-])-?\d+(?:\.\d+)?/g)) {
    if (label[m.index]) continue;
    out.push(text.slice(plainFrom, m.index));
    plainFrom = m.index + m[0].length;
    const reads = e ? e.reads : [];
    const read = findRead(reads.filter((r) => !used.has(r)), m[0]) || findRead(reads, m[0]);
    if (read) used.add(read);
    out.push({ num: m[0], name: read ? read.name : null });
  }
  out.push(text.slice(plainFrom));
  return out;
}

// Writes made by one statement form one group: print(a, b) writes "5", " ",
// "5" and must be read together so the two numbers get their own reads.
function stdoutGroups(stdout) {
  const groups = [];
  for (const s of stdout) {
    const last = groups[groups.length - 1];
    if (last && last.event === s.event) last.text += s.text;
    else groups.push({ event: s.event, text: s.text });
  }
  return groups;
}

// Lines that ran: the executed lines, plus every line of a simple statement
// that spans several lines (a list literal's second line has no event of its own).
const SIMPLE_KINDS = new Set(["assign", "augassign", "expr", "return", "raise", "assert", "import"]);
function ranLines(trace) {
  const ran = new Set(trace.executed_lines);
  for (const e of trace.events) {
    if (!SIMPLE_KINDS.has(e.kind)) continue;
    for (let n = e.line; n <= (e.end_line || e.line); n++) ran.add(n);
  }
  return ran;
}

// Where the thread starts for a finished run: the error, else the last
// printed number, else the last event.
function defaultStart(trace, source = "") {
  const byId = new Map(trace.events.map((e) => [e.id, e]));
  if (trace.error && trace.error.event != null) return { event: trace.error.event, name: null };
  const printed = stdoutGroups(trace.stdout).filter((g) => g.text.trim());
  if (printed.length) {
    const last = printed[printed.length - 1];
    const e = byId.get(last.event);
    const pieces = outputPieces(last.text, e, statementText(source, e)).filter((p) => typeof p !== "string");
    const name = pieces.length ? pieces[pieces.length - 1].name : null;
    return { event: last.event, name };
  }
  if (trace.events.length) return { event: trace.events[trace.events.length - 1].id, name: null };
  return null;
}

// A never-run line whose enclosing def was never called. Anything else goes
// to the engine's why_not, which needs Python.
function explainNever(line, source, trace) {
  const lines = source.split("\n");
  const indent = (s) => s.match(/^\s*/)[0].length;
  const own = indent(lines[line - 1] || "");
  let i = line - 2;
  while (i >= 0 && (lines[i].trim() === "" || indent(lines[i]) >= own)) i--;
  if (i < 0) return null;
  const def = lines[i].match(/^\s*def\s+(\w+)/);
  if (def && !trace.events.some((e) => e.func === def[1])) {
    return `The function ${def[1]} on line ${i + 1} was never called, so nothing inside it ran.`;
  }
  return null;
}

// ---- The page. Nothing below runs under Node, where `document` is missing. ----
if (typeof document !== "undefined") {
  const $ = (sel) => document.querySelector(sel);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };

  const state = {
    examples: [],
    index: 0,
    title: "",
    hook: "",
    source: "",
    stdin: "",
    trace: null,
    byId: new Map(),
    passes: new Map(),
    printed: new Map(),
    stderr: [],
    start: null,
    history: [],
    thread: { events: [], lines: [], edges: [], order: [] },
    active: 0,
    editing: false,
  };
  let runToken = 0;
  let noteToken = 0;

  // ---- Worker: one Python process at a time, killed when it overruns. ----
  let worker = null;
  let nextId = 1;
  const pending = new Map();
  let pyTurn = 0;

  class Stopped extends Error {}

  function stopWorker(reason) {
    if (worker) worker.terminate();
    worker = null;
    for (const p of pending.values()) {
      clearTimeout(p.timer);
      p.reject(new Stopped(reason));
    }
    pending.clear();
  }

  function getWorker() {
    if (!worker) {
      worker = new Worker("web/worker.js");
      worker.onmessage = (msg) => {
        const p = pending.get(msg.data.id);
        if (!p) return;
        pending.delete(msg.data.id);
        clearTimeout(p.timer);
        if (msg.data.ok) p.resolve(msg.data.result);
        else p.reject(new Error(msg.data.error));
      };
      worker.onerror = (e) => stopWorker(`The worker failed: ${e.message || "unknown error"}`);
    }
    return worker;
  }

  function send(msg, limitMs, overrunText) {
    const id = nextId++;
    const w = getWorker();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        stopWorker(overrunText);
        reject(new Stopped(overrunText));
      }, limitMs);
      pending.set(id, { resolve, reject, timer });
      w.postMessage({ ...msg, id });
    });
  }

  // Every Python request gets a new worker, so no program can change what the
  // next request sees. A newer request stops the older one, whose result is
  // then ignored by its caller.
  async function python(msg, limitMs, overrunText) {
    const turn = ++pyTurn;
    stopWorker("A newer request replaced this one.");
    setEngine("Starting Python for this run.");
    try {
      await send({ type: "boot" }, BOOT_LIMIT_MS, "Python did not load within 60 seconds. Try again.");
      return await send(msg, limitMs, overrunText);
    } finally {
      if (turn === pyTurn) stopWorker();
      setEngine("Python starts fresh for each run and stops after it.");
    }
  }

  function setEngine(text) {
    $("#engine").textContent = text;
  }

  function setStatus(text) {
    $("#status").textContent = text;
  }

  // A run still going, or its late answer, must not replace what the user picked.
  function cancelRun() {
    runToken++;
    stopWorker("Run cancelled.");
  }

  async function runCode(source, stdin) {
    const token = ++runToken;
    setStatus("Running.");
    try {
      const { trace, stderr } = await python(
        { type: "trace", source, stdin, maxEvents: 20000 },
        RUN_LIMIT_MS,
        "Stopped after 10 seconds. The program did not finish, so this run has no thread. A loop that never ends is the usual cause. The thread below is from the last run that finished.",
      );
      if (token !== runToken) return;
      state.source = source;
      state.stdin = stdin;
      state.stderr = stderr;
      state.title = "Your code";
      state.hook = "Click a number in the output, or any value in the thread.";
      state.editing = false;
      loadTrace(trace, defaultStart(trace, source), { keepHistory: false });
      setStatus(runMessage(trace));
    } catch (err) {
      if (token === runToken) setStatus(err.message);
    }
  }

  function runMessage(trace) {
    // Cut at the limit, so it may be a finite program that is just long.
    if (trace.truncated) return "Recording stopped at 20,000 steps, so the thread covers only the start of the run. A loop that never ends is one cause.";
    if (trace.error) return `${trace.error.type}: ${trace.error.message}`;
    return `Done. ${trace.events.length} steps recorded.`;
  }

  // Asks Python why a line did not run; used only when the JavaScript check
  // has no answer.
  function askEngine(line) {
    return python(
      { type: "why_not", source: state.source, trace: state.trace, line },
      RUN_LIMIT_MS,
      "Stopped after 10 seconds while asking the engine.",
    );
  }

  // A why-not answer names the event that decided it (an if test that went the
  // other way, say). The thread moves there, so its own lines light up.
  // The thread moves first: setThread clears the note, so the reason is shown after it.
  function answerNever(answer) {
    if (answer.event != null && state.byId.has(answer.event)) pull({ event: answer.event, name: null });
    showNote(answer.reason);
  }

  // ---- State changes. ----
  function loadTrace(trace, start, opts = {}) {
    state.trace = trace;
    state.byId = new Map(trace.events.map((e) => [e.id, e]));
    state.passes = passInfo(trace);
    state.printed = printedByEvent(trace.stdout);
    state.share = hubShare(trace);
    state.history = opts.keepHistory ? state.history : [];
    state.notRan = opts.notRan || null;
    setThread(start);
    renderAll();
  }

  function setThread(start) {
    state.start = start;
    state.thread = start && state.trace ? why(state.trace, start.event, start.name) : { events: [], lines: [], edges: [], order: [] };
    state.active = 0;
    clearNote();
  }

  function pull(start) {
    if (!start) return;
    state.history.push(state.start);
    setThread(start);
    renderAll();
  }

  function goBack() {
    if (!state.history.length) return;
    setThread(state.history.pop());
    renderAll();
  }

  function setActive(index) {
    const max = Math.min(state.thread.order.length, MAX_STEPS);
    if (!max) return;
    state.active = Math.max(0, Math.min(index, max - 1));
    clearNote();
    keepFocus(() => {
      renderSteps();
      renderCode();
    });
    scheduleRail();
    const row = document.querySelector(`#code li[data-line="${currentLine()}"]`);
    if (row) row.scrollIntoView({ block: "nearest" });
  }

  function currentLine() {
    const id = state.thread.order[state.active];
    return id == null ? null : state.byId.get(id).line;
  }

  function showNote(text) {
    const token = ++noteToken;
    const note = $("#note");
    note.textContent = text;
    return () => token === noteToken;
  }

  function clearNote() {
    noteToken++;
    $("#note").textContent = "";
  }

  // ---- Rendering. Every string goes in with textContent. ----
  // Redrawing replaces the focused button and hides the editor, and focus then
  // falls to the page body. Put it on the thread's active step (or Edit).
  function keepFocus(draw) {
    const had = document.activeElement;
    draw();
    // Chrome may still report a hidden element as focused until the next layout, so check it has no box.
    const lost = had && had !== document.body && (!had.isConnected || !had.getClientRects().length);
    if (lost) {
      const target = document.querySelector("#steps .step.is-active .step-line")
        || document.querySelector("#steps .step-line")
        || $("#edit");
      if (target) target.focus();
    }
  }

  function renderAll() {
    keepFocus(() => {
      renderExamples();
      renderCode();
      renderOutput();
      renderFirst();
      renderSteps();
      $("#title").textContent = state.title;
      $("#hook").textContent = state.hook;
      $("#back").disabled = state.history.length === 0;
      $("#edit").hidden = state.editing;
      $("#editor").hidden = !state.editing;
      $("#code").hidden = state.editing;
    });
    scheduleRail();
  }

  function renderExamples() {
    const box = $("#examples");
    box.replaceChildren();
    state.examples.forEach((ex, i) => {
      const b = el("button", "chip", ex.title);
      b.type = "button";
      b.setAttribute("aria-pressed", String(i === state.index && ex.source === state.source));
      b.addEventListener("click", () => loadExample(i));
      box.append(b);
    });
  }

  function renderCode() {
    const list = $("#code");
    list.replaceChildren();
    const lines = state.source.split("\n");
    const ran = state.trace ? ranLines(state.trace) : new Set();
    const inThread = new Set(state.thread.lines);
    const current = currentLine();
    lines.forEach((text, i) => {
      const n = i + 1;
      const li = document.createElement("li");
      const classes = [];
      const bare = /^(else|try|finally):$/.test(text.trim()); // no event of their own, never "never run"
      // Before any thread is drawn, the code stays unfaded: only the number to click is marked.
      if (inThread.has(n)) classes.push("in");
      else if (state.trace && state.thread.order.length && !ran.has(n) && text.trim() && !text.trim().startsWith("#") && !bare) classes.push("never");
      if (n === current) classes.push("current");
      li.className = classes.join(" ");
      li.dataset.line = String(n);
      const row = el("button", "row");
      row.type = "button";
      row.append(el("span", "n", String(n)), el("span", "t", text || " "));
      row.addEventListener("click", () => onLineClick(n));
      li.append(row);
      list.append(li);
    });
  }

  function renderOutput() {
    const box = $("#output");
    box.replaceChildren();
    if (!state.trace) {
      box.append(el("p", "out-line muted", "Press Run to see what it prints."));
      return;
    }
    for (const g of stdoutGroups(state.trace.stdout)) {
      const line = el("p", "out-line");
      box.append(line);
      const e = state.byId.get(g.event);
      for (const piece of outputPieces(g.text, e, statementText(state.source, e))) {
        if (typeof piece === "string") {
          line.append(piece);
        } else {
          const b = el("button", "num", piece.num);
          b.type = "button";
          b.title = "Trace this value";
          if (state.target && g.event === state.target.event && piece.name === state.target.name) b.classList.add("aim");
          b.addEventListener("click", () => pull({ event: g.event, name: piece.name }));
          line.append(b);
        }
      }
    }
    // stderr has no event of its own, so it is shown after the program's output.
    for (const text of state.stderr) box.append(el("p", "out-line stderr", `stderr: ${text}`));
    if (!state.trace.stdout.length && !state.stderr.length && !state.trace.error) {
      box.append(el("p", "out-line muted", "Nothing was printed."));
    }
    const err = state.trace.error;
    if (err) {
      const block = el("div", "error");
      const where = err.line != null ? ` on line ${err.line}` : "";
      block.append(el("p", "", `${err.type}: ${err.message}${where}`));
      if (err.event != null) {
        const b = el("button", "btn", "Why did this happen?");
        b.type = "button";
        b.addEventListener("click", () => pull({ event: err.event, name: null }));
        block.append(b);
      }
      box.append(block);
    }
  }

  function renderSteps() {
    const list = $("#steps");
    list.replaceChildren();
    const order = state.thread.order;
    if (!order.length) {
      list.append(el("li", "empty", "Click a number in the output to see the lines that produced it."));
      return;
    }
    const shown = order.slice(0, MAX_STEPS);
    shown.forEach((id, i) => {
      const e = state.byId.get(id);
      const li = el("li", i === state.active ? "step is-active" : "step");
      const head = el("button", "step-line");
      head.type = "button";
      head.setAttribute("aria-current", i === state.active ? "step" : "false");
      const info = state.passes.get(id);
      head.textContent = info && info.of > 1 ? `Line ${e.line}, time ${info.pass} of ${info.of}` : `Line ${e.line}`;
      head.addEventListener("click", () => setActive(i));
      const body = el("p", "step-text");
      const only = state.start && id === state.start.event ? state.start.name : null;
      for (const part of describeEvent(e, state.byId, state.printed, only)) {
        if (typeof part === "string") {
          body.append(part);
        } else {
          const b = el("button", part.kind === "pull" ? "val" : "link", part.text);
          b.type = "button";
          if (part.kind === "pull") b.addEventListener("click", () => pull({ event: part.id, name: null }));
          else b.addEventListener("click", () => jumpTo(part.id));
          body.append(b);
        }
      }
      li.append(head, body);
      list.append(li);
    });
    if (order.length > MAX_STEPS) {
      list.append(el("li", "empty", `${order.length - MAX_STEPS} more steps. Pull a value closer to the wrong one to see them.`));
    }
  }

  // The shortlist: up to five lines of this thread to read first. Hidden when the thread is that short anyway.
  const FIRST = 5;
  function renderFirst() {
    const box = $("#first");
    box.replaceChildren();
    const here = state.start && state.byId.get(state.start.event);
    const lines = here ? likelyLines(state.source, state.trace, state.start.event, state.start.name, state.share).filter((n) => n !== here.line) : [];
    box.hidden = lines.length <= FIRST;
    if (box.hidden) return;
    box.append(el("span", "first-label", "Check first"));
    for (const n of lines.slice(0, FIRST)) {
      const b = el("button", "first-line", String(n));
      b.type = "button";
      b.setAttribute("aria-label", `Line ${n}`);
      b.addEventListener("click", () => onLineClick(n));
      box.append(b);
    }
    box.append(el("span", "first-hint", "A guess from this run, not proof."));
  }

  // A "jump" link selects its step when it is in this thread.
  function jumpTo(id) {
    const idx = state.thread.order.indexOf(id);
    if (idx >= 0) setActive(idx);
    else pull({ event: id, name: null });
  }

  // The thread is drawn as a rail in the left gutter, from the first line of
  // the thread to the last, with a square on each line it touches.
  let railFrame = 0;
  function scheduleRail() {
    cancelAnimationFrame(railFrame);
    railFrame = requestAnimationFrame(renderRail);
  }

  function renderRail() {
    const list = $("#code");
    list.querySelectorAll(".rail").forEach((r) => r.remove());
    if (list.hidden) return;
    const rows = [...list.querySelectorAll("li.in")];
    if (rows.length < 2) return;
    const top = rows[0].offsetTop + rows[0].offsetHeight / 2;
    const bottom = rows[rows.length - 1].offsetTop + rows[rows.length - 1].offsetHeight / 2;
    const rail = el("span", "rail");
    rail.setAttribute("aria-hidden", "true");
    rail.style.top = `${top}px`;
    rail.style.height = `${bottom - top}px`;
    list.append(rail);
  }

  // Clicking a line: the thread's line selects its step; a line that never ran
  // gets a reason; a line that ran but is off the thread says so.
  async function onLineClick(n) {
    const idx = state.thread.order.findIndex((id) => state.byId.get(id).line === n);
    if (idx >= 0) return setActive(idx);
    if (!state.trace) return;
    if (ranLines(state.trace).has(n)) {
      return showNote(state.thread.order.length
        ? `Line ${n} ran, but nothing it did reached this value.`
        : "Click a number in the output first.");
    }
    const text = state.source.split("\n")[n - 1] || "";
    if (!text.trim()) return;
    const local = explainNever(n, state.source, state.trace);
    if (local) return showNote(local);
    // Examples carry their why-not answers, so a faded line answers at once.
    const stored = state.notRan && state.notRan[String(n)];
    if (stored) return answerNever(stored);
    const current = showNote("Asking Python why this line did not run.");
    try {
      const answer = await askEngine(n);
      if (current()) answerNever(answer);
    } catch (err) {
      if (current()) showNote(err.message);
    }
  }

  // ---- Examples and the editor. ----
  function loadExample(i) {
    cancelRun();
    // The address must not go on naming a program that is no longer shown.
    if (/^#[pe]=/.test(location.hash)) history.replaceState(null, "", location.pathname + location.search);
    const ex = state.examples[i];
    state.index = i;
    state.title = ex.title;
    state.hook = ex.hook || "";
    state.editing = false;
    state.stdin = ex.stdin || "";
    state.source = ex.source;
    state.stderr = [];
    // The page opens with no thread: the code is unfaded and the number to click is marked.
    state.target = ex.start || defaultStart(ex.trace, ex.source);
    loadTrace(ex.trace, null, { keepHistory: false, notRan: ex.not_ran });
    setStatus("");
  }

  function openEditor() {
    state.editing = true;
    $("#src").value = state.source;
    $("#stdin").value = state.stdin;
    renderAll();
    $("#src").focus();
  }

  function closeEditor() {
    if (!state.trace) return loadExample(state.index); // a program from a link that was never run
    state.editing = false;
    renderAll();
    $("#edit").focus();
  }

  // A program from a link is put in the editor and never run by itself: it is someone else's code.
  function openLink() {
    const [, kind, text] = /^#([pe])=(.*)$/.exec(location.hash) || [];
    if (!kind) return false;
    if (kind === "e") {
      const i = state.examples.findIndex((ex) => ex.id === text);
      if (i < 0) return false;
      loadExample(i);
      return true;
    }
    const got = unpackProgram(text);
    if (!got) {
      loadExample(0);
      setStatus("That link did not hold a whole program. It may have been cut short, so ask for it again.");
      return true;
    }
    cancelRun();
    Object.assign(state, { source: got.source, stdin: got.stdin, stderr: [], trace: null, byId: new Map(), history: [], target: null, index: -1 });
    state.title = "A program from a link";
    state.hook = "Someone shared this program. Read it, then press Run.";
    setThread(null);
    setStatus("");
    openEditor();
    state.index = 0;
    return true;
  }

  async function copyLink() {
    const source = state.editing ? $("#src").value : state.source;
    const stdin = state.editing ? $("#stdin").value : state.stdin;
    const same = state.examples.find((ex) => ex.id && ex.source === source && (ex.stdin || "") === stdin);
    const packed = same ? "" : packProgram(source, stdin);
    if (packed.length > LINK_LIMIT) return setStatus("This program is too long for a link. Send it as a file.");
    const url = `${location.origin}${location.pathname}#${same ? `e=${same.id}` : `p=${packed}`}`;
    try {
      await navigator.clipboard.writeText(url);
      flashShare("Link copied");
      setStatus(same ? "" : "The link holds your whole program, so anyone who has it can read the code.");
    } catch (err) {
      history.replaceState(null, "", url);
      setStatus("The browser blocked copying. The link is in the address bar now, so copy it from there.");
    }
  }

  let flashTimer = 0;
  function flashShare(text) {
    clearTimeout(flashTimer);
    $("#share").textContent = text;
    flashTimer = setTimeout(() => { $("#share").textContent = "Copy link"; }, 2000);
  }

  async function loadExamples() {
    try {
      const response = await fetch("web/examples.json");
      if (!response.ok) throw new Error(String(response.status));
      const list = await response.json();
      if (Array.isArray(list) && list.length) return list;
    } catch (err) {
      // no file yet, or opened from file://: the built-in example is enough
    }
    return [FIXTURE];
  }

  async function start() {
    state.examples = await loadExamples();
    if (!openLink()) loadExample(0);
    window.addEventListener("hashchange", openLink);
    $("#share").addEventListener("click", copyLink);
    $("#edit").addEventListener("click", openEditor);
    $("#cancel").addEventListener("click", closeEditor);
    $("#back").addEventListener("click", goBack);
    $("#editor").addEventListener("submit", (e) => {
      e.preventDefault();
      runCode($("#src").value, $("#stdin").value);
    });
    document.addEventListener("keydown", (e) => {
      if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || state.editing) return;
      if (e.target.closest && e.target.closest("textarea, input, select")) return;
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      if (!state.thread.order.length) return;
      e.preventDefault();
      setActive(state.active + (e.key === "ArrowDown" ? 1 : -1));
    });
    window.addEventListener("resize", scheduleRail);
    document.fonts.ready.then(scheduleRail);
  }

  start();
}

if (typeof module !== "undefined") {
  module.exports = { packProgram, unpackProgram, why, likelyLines, passInfo, printedByEvent, describeEvent, outputPieces, defaultStart, explainNever, FIXTURE };
}
