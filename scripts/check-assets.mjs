import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

const launchers = readdirSync(".").filter(file => /\.bat$/i.test(file));
assert.ok(launchers.length, "Missing Windows launcher");
for (const file of launchers) {
  const raw = readFileSync(file);
  const source = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(raw);
  assert.ok(!source.startsWith("\uFEFF"), file + ": remove the UTF-8 BOM");
  assert.ok(source.includes("\r\n") && !/[\r\n]/.test(source.replaceAll("\r\n", "")),
    file + ": expected CRLF throughout");
}

// Block remote scripts, styles, fonts and other assets. Plain links may remain.
const remote = /(?:\b(?:src|srcset|poster)\s*=\s*["']?|<link\b[^>]*\bhref\s*=\s*["']?|url\(\s*["']?|@import\s*["']|(?:import|from)\s*\(?\s*["'])(?:https?:)?\/\/|(?:cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|fonts\.googleapis\.com|fonts\.gstatic\.com)\b/i;
let count = 0;
for (const dir of ["web"]) {
  for (const name of readdirSync(dir, { recursive: true })) {
    if (!/\.(?:html?|m?js|css|svg)$/i.test(name)) continue;
    const file = join(dir, name);
    const match = remote.exec(readFileSync(file, "utf8"));
    assert.ok(!match, file + ": remote asset " + match?.[0]);
    count++;
  }
}
assert.ok(count, "No web assets found");
console.log("Verified", launchers.length, "UTF-8 CRLF launcher(s) and", count, "offline assets.");
