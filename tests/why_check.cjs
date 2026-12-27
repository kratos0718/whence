// Checks the page's JavaScript against the engine's Python on every example.
// 1. why() gives the same events, lines and edges as Python for every event and
//    every read name (tests/why_dump.py gives Python's answers).
// 2. The number each example starts from is found by outputPieces, with the
//    read name the example was built with.
// 3. likelyLines() gives the same order as whence/rank.py.
// Run: node tests/why_check.cjs
"use strict";
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");
const page = require(path.join(__dirname, "..", "web", "app.js"));

const examples = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "web", "examples.json"), "utf8"));
const python = JSON.parse(execFileSync("python3", [path.join(__dirname, "why_dump.py")],
  { encoding: "utf8", maxBuffer: 1 << 28, env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" } }));

let compared = 0;
const problems = [];
for (const ex of examples) {
  const t = ex.trace;
  const want = python[ex.id];
  for (const e of t.events) {
    for (const name of [null, ...new Set(e.reads.map((r) => r.name))]) {
      const key = `${e.id}|${name || ""}`;
      const got = page.why(t, e.id, name);
      const gotEdges = [...new Set(got.edges.map((x) => JSON.stringify([x.from, x.to, x.name, x.type])))].sort();
      const ok = JSON.stringify(got.events) === JSON.stringify(want[key].events)
        && JSON.stringify(got.lines) === JSON.stringify(want[key].lines)
        && JSON.stringify(gotEdges) === JSON.stringify(want[key].edges);
      if (JSON.stringify(page.likelyLines(ex.source, t, e.id, name)) !== JSON.stringify(want[key].rank)) problems.push(`${ex.id} likelyLines(${e.id}, ${name}) differs from Python`);
      compared++;
      if (!ok) problems.push(`${ex.id} why(${e.id}, ${name}) differs from Python`);
    }
  }

  const printed = page.printedByEvent(t.stdout).get(ex.start.event) || "";
  const pieces = page.outputPieces(printed, t.events[ex.start.event]);
  const hit = pieces.find((p) => typeof p !== "string" && p.num === ex.number && p.name === ex.start.name);
  if (!hit) problems.push(`${ex.id}: clicking ${ex.number} does not give read ${ex.start.name}`);
  console.log(`${ex.id}: start event ${ex.start.event}, read ${ex.start.name}, number ${ex.number} -> ${hit ? "found" : "MISSING"}`);
}

console.log(`compared ${compared} why() answers and line orders on ${examples.length} examples`);
if (problems.length) {
  console.log(problems.slice(0, 20).join("\n"));
  console.log(`${problems.length} problems`);
  process.exit(1);
}
console.log("all answers match");
