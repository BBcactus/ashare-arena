import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import ts from 'typescript';
const root = path.resolve(import.meta.dirname, '../..');
const app = fs.readFileSync(path.join(root, 'src/App.tsx'), 'utf8');
const routed = [...app.matchAll(/element=\{<(\w+Page)\b/g)].map(m => m[1]);
const inventory = JSON.parse(fs.readFileSync(path.join(import.meta.dirname, 'inventory.json'), 'utf8'));
assert.equal(routed.length, 45);
assert.deepEqual(new Set(routed), new Set(inventory.map(p => p.name)));
for (const page of inventory) {
  const file = path.join(root, 'src/pages', page.file);
  const source = fs.readFileSync(file, 'utf8');
  const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const fn = ast.statements.find(n => ts.isFunctionDeclaration(n) && n.name?.text === page.name);
  assert.ok(fn?.getText(ast).includes('<PageHeader'), `${page.name} lacks PageHeader`);
  assert.ok(!/<h1\b/.test(source), `${page.file} has a separate h1`);
}
const header = fs.readFileSync(path.join(root, 'src/components/layout/page-header.tsx'), 'utf8');
assert.match(header, /<h1 className="text-base font-semibold">/);
assert.match(header, /flex flex-wrap items-center justify-between gap-2/);
console.log(`Page headers: PASS (${routed.length} routes; 13 replaced + 32 added; no separate page h1)`);
