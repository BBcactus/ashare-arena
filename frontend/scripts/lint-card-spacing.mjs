import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];
let checked = 0;
function scan(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) { scan(file); continue; }
    if (!/\.[jt]sx?$/.test(entry.name)) continue;
    const source = fs.readFileSync(file, "utf8");
    const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, entry.name.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
    const names = new Map();
    const namespaces = new Set();
    const report = (node, message) => {
      const { line } = ast.getLineAndCharacterOfPosition(node.getStart(ast));
      errors.push(path.relative(root, file).replaceAll("\\", "/") + ":" + (line + 1) + ": " + message);
    };
    for (const statement of ast.statements) {
      if (!ts.isImportDeclaration(statement)) continue;
      const module = statement.moduleSpecifier.text;
      if (module.includes("dashboard-card")) report(statement, "Use the single ui/card implementation.");
      if (!/(?:^|\/)ui\/card$/.test(module)) continue;
      const bindings = statement.importClause?.namedBindings;
      if (bindings && ts.isNamedImports(bindings)) {
        for (const item of bindings.elements) names.set(item.name.text, (item.propertyName ?? item.name).text);
      } else if (bindings && ts.isNamespaceImport(bindings)) namespaces.add(bindings.name.text);
    }
    function visit(node) {
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        const tag = node.tagName.getText(ast);
        const [namespace, member] = tag.split(".");
        const name = names.get(tag) ?? (namespaces.has(namespace) ? member : tag);
        if (["CardHeader", "CardHeaderRow", "CardContent"].includes(name)) {
          checked++;
          for (const attr of node.attributes.properties) {
            if (ts.isJsxSpreadAttribute(attr)) {
              report(attr, "Card spacing props must be explicit; move spread props to an inner element.");
              continue;
            }
            if (attr.name.text === "style") report(attr, "Keep inline styles on an inner element.");
            if (attr.name.text === "variant" && (name !== "CardHeader" || !attr.initializer || !ts.isStringLiteral(attr.initializer) || !["title", "description"].includes(attr.initializer.text))) report(attr, "Legal header variants: title, description; actions use CardHeaderRow.");
            if (attr.name.text !== "className") continue;
            if (name !== "CardContent") { report(attr, "Header layout and spacing belong to the three shared header forms."); continue; }
            if (!attr.initializer || !ts.isStringLiteral(attr.initializer)) { report(attr, "Use static content classes so spacing can be checked."); continue; }
            const bad = attr.initializer.text.split(/\s+/).filter(token =>
              /(?:^|[:!])-?(?:p[xytrblse]?|m[xytrblse]?)-/.test(token) || /(?:padding|margin)[:_-]/.test(token));
            if (bad.length) report(attr, "Shared content inset cannot be overridden (" + bad.join(" ") + "); use an inner -mx-4 wrapper for edge-to-edge tables.");
          }
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(ast);
  }
}
scan(path.join(root, "src"));
if (errors.length) {
  console.error(errors.join("\n"));
  console.error("Card spacing: FAIL (" + errors.length + " violations)");
  process.exitCode = 1;
} else {
  console.log("Card spacing: PASS (" + checked + " headers/contents checked; 0 violations)");
}
