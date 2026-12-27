// Runs the Whence engine (whence/engine.py) in Python inside Pyodide, in a
// worker of its own. The page starts a new worker for every request and stops
// it when the request ends, so imports, patched modules and os._exit from one
// program never reach the next run.
const PYODIDE_URL = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/pyodide.js";
const LOAD_FAILED = "Python could not load. Check your connection and try again.";

let py = null;
let ready = null;
const stderrLines = []; // Pyodide sends sys.stderr here, not to the page

async function boot() {
  try {
    importScripts(PYODIDE_URL);
    py = await loadPyodide();
  } catch (err) {
    throw new Error(LOAD_FAILED);
  }
  py.setStderr({ batched: (line) => stderrLines.push(line) });
  // Relative to this file, so the engine is found wherever the site is served.
  const response = await fetch(new URL("../whence/engine.py", self.location.href));
  if (!response.ok) throw new Error(`whence/engine.py could not be loaded (HTTP ${response.status}).`);
  py.runPython(await response.text());
}

function reply(id, ok, value) {
  self.postMessage(ok ? { id, ok: true, result: value } : { id, ok: false, error: value });
}

self.onmessage = async (event) => {
  const msg = event.data;
  try {
    ready = ready || boot();
    await ready;
    if (msg.type === "boot") return reply(msg.id, true, null);
    if (msg.type === "trace") {
      // Pass program text as Python variables, never spliced into code.
      py.globals.set("__src", msg.source);
      py.globals.set("__stdin", msg.stdin);
      stderrLines.length = 0;
      const json = py.runPython(`import json\njson.dumps(trace(__src, __stdin, ${Number(msg.maxEvents)}))`);
      return reply(msg.id, true, { trace: JSON.parse(json), stderr: stderrLines.slice() });
    }
    if (msg.type === "why_not") {
      py.globals.set("__src", msg.source);
      py.globals.set("__tr", JSON.stringify(msg.trace));
      py.globals.set("__line", Number(msg.line));
      const json = py.runPython("import json\njson.dumps(why_not(__src, json.loads(__tr), __line))");
      return reply(msg.id, true, JSON.parse(json));
    }
    reply(msg.id, false, `Unknown request: ${msg.type}`);
  } catch (err) {
    reply(msg.id, false, String((err && err.message) || err));
  }
};
