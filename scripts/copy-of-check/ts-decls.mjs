// Reads one {"path","text"} JSON request per stdin line and answers each with
// one JSON line: the file's copy-of comments, top-level declarations and
// export statements, or its first syntax error. argv[2] is the TypeScript
// package directory.
import { createRequire } from "node:module";
import { createInterface } from "node:readline";

const ts = createRequire(import.meta.url)(process.argv[2]);
const isJSDoc = (n) => n.kind >= ts.SyntaxKind.FirstJSDocNode && n.kind <= ts.SyntaxKind.LastJSDocNode;

function describe(path, text) {
  const sf = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true);
  const line = (pos) => sf.getLineAndCharacterOfPosition(pos).line + 1;
  const diag = sf.parseDiagnostics[0];
  if (diag) {
    return { error: { line: line(diag.start), msg: ts.flattenDiagnosticMessageText(diag.messageText, "\n") } };
  }
  const tok = (n) => ({ text: n.getText(sf), line: line(n.getStart(sf)) });
  const decls = [];
  const exports = [];
  // owners pairs each node a marker may sit above with the names it declares.
  const owners = [];
  for (const st of sf.statements) {
    const own = leaves(sf, st).filter((n) => !(n.kind === ts.SyntaxKind.ExportKeyword && n.parent === st));
    const names = [];
    if (ts.isVariableStatement(st)) {
      const list = st.declarationList.declarations;
      const head = own.filter((n) => n.getStart(sf) < list[0].getStart(sf)).map(tok);
      const isConst = (st.declarationList.flags & ts.NodeFlags.BlockScoped) === ts.NodeFlags.Const;
      list.forEach((d, i) => {
        const toks = head.concat(leaves(sf, d).map(tok));
        const dn = bound(d.name);
        for (const name of dn) decls.push({ name, isConst, line: line(d.getStart(sf)), toks });
        names.push(...dn);
        if (i > 0) owners.push([d, dn]);
      });
    } else if (ts.isExportDeclaration(st)) {
      const from = st.moduleSpecifier && ts.isStringLiteral(st.moduleSpecifier) ? st.moduleSpecifier.text : "";
      // An export * as ns names no declaration, so it is left out.
      if (!st.exportClause) {
        exports.push({ from, names: null });
      } else if (ts.isNamedExports(st.exportClause)) {
        exports.push({ from, names: st.exportClause.elements.map((e) => [e.name.text, (e.propertyName ?? e.name).text]) });
      }
    } else if (isNamed(st) || ts.isExportAssignment(st)) {
      // An anonymous export default and an export assignment declare the
      // module's default export, so they compare under that name.
      const name = st.name?.text ?? "default";
      decls.push({ name, isConst: false, line: line(st.getStart(sf)), toks: own.map(tok) });
      names.push(name);
    }
    owners.push([st, names.length ? names : null]);
  }
  return { markers: markers(sf, text, line, owners), decls, exports };
}

// leaves returns node's tokens as the parser read them, not a fresh scan:
// only the parser tells a regular expression from a division and a
// template's parts from braces. A semicolon ending a statement or member and
// a comma before a closing bracket are dropped, since the grammar lets them
// be omitted and a formatter adds or removes them with the layout.
function leaves(sf, node) {
  const out = [];
  const walk = (n) => {
    if (isJSDoc(n)) return;
    const kids = n.getChildren(sf);
    if (kids.length > 0) {
      kids.forEach(walk);
    } else if (n.getWidth(sf) > 0 && !(n.kind === ts.SyntaxKind.SemicolonToken && n.end === n.parent.end)) {
      out.push(n);
    }
  };
  walk(node);
  const closing = new Set([ts.SyntaxKind.CloseParenToken, ts.SyntaxKind.CloseBracketToken, ts.SyntaxKind.CloseBraceToken]);
  return out.filter((n, i) => !(n.kind === ts.SyntaxKind.CommaToken && closing.has(out[i + 1]?.kind)));
}

function isNamed(st) {
  return ts.isFunctionDeclaration(st) || ts.isClassDeclaration(st) || ts.isInterfaceDeclaration(st) ||
    ts.isTypeAliasDeclaration(st) || ts.isEnumDeclaration(st) || ts.isModuleDeclaration(st);
}

function bound(name) {
  if (ts.isIdentifier(name)) return [name.text];
  return name.elements.flatMap((e) => (ts.isOmittedExpression(e) ? [] : bound(e.name)));
}

// markers lists every line comment naming copy-of:, with whether it precedes
// the first statement and the names of the owner whose comment block
// (comments on consecutive lines ending on the line above it) holds it.
function markers(sf, text, line, owners) {
  const first = sf.statements.length ? sf.statements[0].getStart(sf) : text.length;
  const doc = new Map();
  for (const [node, names] of owners) {
    let next = line(node.getStart(sf));
    const ranges = ts.getLeadingCommentRanges(text, node.pos) ?? [];
    for (let i = ranges.length - 1; i >= 0; i--) {
      if (line(ranges[i].end) < next - 1) break;
      doc.set(ranges[i].pos, names);
      next = line(ranges[i].pos);
    }
  }
  const out = [];
  const seen = new Set();
  const visit = (node) => {
    const ranges = (ts.getTrailingCommentRanges(text, node.pos) ?? []).concat(ts.getLeadingCommentRanges(text, node.pos) ?? []);
    for (const r of ranges) {
      const body = text.slice(r.pos, r.end);
      if (seen.has(r.pos) || r.kind !== ts.SyntaxKind.SingleLineCommentTrivia || !body.includes("copy-of:")) continue;
      seen.add(r.pos);
      out.push({ text: body, line: line(r.pos), header: r.end <= first, names: doc.get(r.pos) ?? null });
    }
    if (!isJSDoc(node)) for (const k of node.getChildren(sf)) visit(k);
  };
  visit(sf);
  return out;
}

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const req of rl) {
  const { path, text } = JSON.parse(req);
  process.stdout.write(JSON.stringify(describe(path, text)) + "\n");
}
