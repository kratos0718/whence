// Programs packed into a link must come back unchanged, and a broken link must give null, not a crash.
const assert = require("assert");
const path = require("path");
const { packProgram, unpackProgram } = require(path.join(__dirname, "..", "web", "app.js"));

const programs = [
  ["print(1)\n", ""],
  ["", ""],
  ["name = input()\nprint('\u0c28\u0c2e\u0c38\u0c4d\u0c24\u0c47', name, '\ud83d\ude42')\n", "Asha\nRavi\n"],
  ["x = '\\\\ \"quoted\" </script> #&=?+/%20'\n\ttab\r\n", "a=b&c"],
];
for (const [source, stdin] of programs) {
  const text = packProgram(source, stdin);
  assert.match(text, /^[A-Za-z0-9_-]+$/);
  assert.deepStrictEqual(unpackProgram(text), { source, stdin });
}
const whole = packProgram("total = 0\nprint(total)\n", "");
for (let n = 0; n < whole.length; n++) assert.strictEqual(unpackProgram(whole.slice(0, n)), null, `cut at ${n}`);
for (const bad of ["%%%", btoa("[1,2]"), btoa('{"a":1}'), btoa('["only one"]'), "A".repeat(40000)]) assert.strictEqual(unpackProgram(bad), null);
console.log("link checks passed");
