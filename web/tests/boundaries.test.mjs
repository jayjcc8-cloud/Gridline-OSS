import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { posix } from "node:path";
import { test } from "node:test";
import ts from "typescript";

const SOURCE_ROOT = new URL("../src/", import.meta.url);
const sourceFiles = () => readdirSync(SOURCE_ROOT, {recursive: true})
  .filter(file => /\.tsx?$/.test(file)).map(file => file.replaceAll("\\", "/")).sort();

test("shared code, navigation and forecasts keep their dependency direction", () => {
  const violations = [];
  for (const file of sourceFiles()) {
    const from = file.split("/")[0];
    const source = readFileSync(new URL(file, SOURCE_ROOT), "utf8");
    for (const {fileName} of ts.preProcessFile(source).importedFiles) {
      if (!fileName.startsWith(".")) continue;
      const to = posix.join(posix.dirname(file), fileName).split("/")[0];
      if (from === to) continue;
      if ((from === "shared" || (from === "app" && to !== "shared")) ||
          (from === "forecast" && to === "reports") || to === "main") {
        violations.push(file + " → " + fileName);
      }
    }
  }
  assert.deepEqual(violations, [], "shared 只依赖通用代码，app 不导入业务页。由 main 组装页面，日报复用预测目录。");
});

test("upstream page keeps every render state inside the shared main canvas", () => {
  const file = "upstream/upstream-data.tsx";
  const source = readFileSync(new URL(file, SOURCE_ROOT), "utf8");
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const component = tree.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === "UpstreamData");
  assert.ok(component, "UpstreamData 页面组件应可定位");
  const returns = [];
  const collect = node => {
    if (ts.isFunctionLike(node) && node !== component) return;
    if (ts.isReturnStatement(node) && node.parent && !ts.isFunctionLike(node.parent)) returns.push(node);
    ts.forEachChild(node, collect);
  };
  collect(component);
  const roots = returns.filter(node => node.expression);
  assert.ok(roots.length >= 3, "应覆盖加载、空快照和正常快照三种页面状态");
  for (const node of roots) {
    const expression = ts.isParenthesizedExpression(node.expression) ? node.expression.expression : node.expression;
    assert.ok(ts.isJsxElement(expression) && ts.isIdentifier(expression.openingElement.tagName) &&
      expression.openingElement.tagName.text === "main",
    "每个页面状态都必须位于 main 容器内，复用工作台宽度和窄屏布局");
  }
});

// ---- T9 architecture guards -------------------------------------------------
// AST-based checks for the three allowed difference layers. These look at code
// (not comments or string labels in general) so legitimate method names, raw
// response fields and display copy do not cause false positives.

const PRESENTATION = "app/market-presentation.ts";
const CATALOG = "forward/catalog.ts";
const REPORT_ENTRY = "app/report-entry.ts";
const NAVIGATION = "app/navigation.ts";
const EXPLICIT_REPORT_SOURCE = "reports/algorithm-sheet.tsx";
const legacyParamLayer = new Set([CATALOG, REPORT_ENTRY, NAVIGATION]);
const marketLayer = new Set([PRESENTATION]);
// Market / portfolio identity as it appears in conditions, predicates and URLs.
// Raw field names such as hainan_semantics_confirmed are deliberately excluded;
// market meter scopes and region map identities are included explicitly.
const MARKET_IDENTITY = new RegExp([
  "(?:^|[^a-z0-9_])(?:hainan|guangdong|hn|gd)(?=$|[^a-z0-9_])",
  "(?:^|[^a-z0-9_])(?:hn_|gd_)",
  "海南|广东",
  "(?:^|[^0-9])(?:440000|460000|460300)(?=$|[^0-9])",
  "(?:^|[^a-z0-9_])(?:hainan_user_rollup|settlement_user)(?=$|[^a-z0-9_])",
].join("|"), "i");
const RESEARCH_KEY = /v4[.\-]|weekend_state|layered_no_state/;
const OLD_MARKET_NAMES = /\b(?:hainanPrimary|legacyV4|HainanValidation|ComparisonArchive|hainanTrial|isHainan|useHainan[A-Za-z0-9_]*|HainanOnly)\b/g;
const MARKET_EXPRESSION_NAMES = new Set([
  "market", "marketName", "portfolio", "meter_scope", "meterScope", "regionPrefix",
]);
const STRING_PREDICATES = new Set([
  "startsWith", "endsWith", "includes", "indexOf", "lastIndexOf", "test", "match", "matchAll",
  "search", "localeCompare", "replace", "replaceAll",
]);
const COLLECTION_LOOKUPS = new Set([
  "includes", "indexOf", "lastIndexOf", "has", "hasOwnProperty", "some", "find", "findIndex",
]);
const EQUALITY = new Set([
  ts.SyntaxKind.EqualsEqualsEqualsToken, ts.SyntaxKind.ExclamationEqualsEqualsToken,
  ts.SyntaxKind.EqualsEqualsToken, ts.SyntaxKind.ExclamationEqualsToken,
  ts.SyntaxKind.LessThanToken, ts.SyntaxKind.LessThanEqualsToken,
  ts.SyntaxKind.GreaterThanToken, ts.SyntaxKind.GreaterThanEqualsToken,
  ts.SyntaxKind.InKeyword,
]);

function unwrap(node) {
  while (node && (ts.isParenthesizedExpression(node) || ts.isAsExpression(node) ||
      ts.isSatisfiesExpression(node) || ts.isNonNullExpression(node) || ts.isTypeAssertionExpression(node))) {
    node = node.expression;
  }
  return node;
}

function literalValue(node, sf, seen = new Set()) {
  node = unwrap(node);
  if (!node) return null;
  if (ts.isStringLiteralLike(node)) return {type: "string", value: node.text};
  if (ts.isNumericLiteral(node)) return {type: "number", value: node.text};
  if (ts.isPrefixUnaryExpression(node) && node.operator === ts.SyntaxKind.MinusToken &&
      ts.isNumericLiteral(node.operand)) return {type: "number", value: "-" + node.operand.text};
  let name = null;
  if (ts.isIdentifier(node)) name = node.text;
  if (seen.has(node)) return null;
  seen.add(node);
  if (name !== null) {
    let found = null;
    const visit = n => {
      if (found || !ts.isVariableDeclaration(n) || !ts.isIdentifier(n.name) || n.name.text !== name ||
          !n.initializer || (ts.getCombinedNodeFlags(n) & ts.NodeFlags.Const) === 0) return;
      const value = literalValue(n.initializer, sf, seen);
      if (value) found = value;
    };
    const walk = n => { if (found) return; visit(n); if (!found) ts.forEachChild(n, walk); };
    walk(sf);
    return found;
  }
  if (ts.isPropertyAccessExpression(node) && ts.isIdentifier(node.expression)) {
    let objectLiteral = null;
    const findObject = n => {
      if (objectLiteral || !ts.isVariableDeclaration(n) || !ts.isIdentifier(n.name) ||
          n.name.text !== node.expression.text || !n.initializer) return;
      const init = unwrap(n.initializer);
      if (init && ts.isObjectLiteralExpression(init)) objectLiteral = init;
    };
    const walk = n => { if (objectLiteral) return; findObject(n); if (!objectLiteral) ts.forEachChild(n, walk); };
    walk(sf);
    if (objectLiteral) {
      const property = objectLiteral.properties.find(prop => prop.name &&
        (ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name)) && prop.name.text === node.name.text);
      if (property && ts.isPropertyAssignment(property)) return literalValue(property.initializer, sf, seen);
    }
  }
  return null;
}

function isMarketExpression(node) {
  node = unwrap(node);
  if (!node) return false;
  if (ts.isIdentifier(node)) return MARKET_EXPRESSION_NAMES.has(node.text);
  if (ts.isPropertyAccessExpression(node)) return MARKET_EXPRESSION_NAMES.has(node.name.text);
  return false;
}

function isMarketLiteral(literal) {
  if (!literal) return false;
  return literal.type === "string"
    ? MARKET_IDENTITY.test(literal.value)
    : ["440000", "460000", "460300"].includes(literal.value);
}

function enclosingFunction(node) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (ts.isFunctionDeclaration(parent) && parent.name) return parent.name.text;
  }
  return null;
}

function templateChunks(node) {
  if (ts.isNoSubstitutionTemplateLiteral(node)) return [node.text];
  if (ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)) return [node.text];
  return [];
}

export function scanArchitectureSource(file, source) {
  const findings = [];
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true,
    file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const add = (node, rule, detail = "") => {
    const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
    findings.push({file, line, rule, detail});
  };
  for (const match of source.matchAll(OLD_MARKET_NAMES)) {
    const line = source.slice(0, match.index).split("\n").length;
    findings.push({file, line, rule: "old-market-name", detail: match[0]});
  }
  const checkMarket = !marketLayer.has(file);
  const visit = node => {
    if (checkMarket && ts.isBinaryExpression(node) && EQUALITY.has(node.operatorToken.kind)) {
      const left = unwrap(node.left), right = unwrap(node.right);
      const leftLiteral = literalValue(left, sf), rightLiteral = literalValue(right, sf);
      const leftMarket = isMarketExpression(left), rightMarket = isMarketExpression(right);
      const empty = literal => literal?.type === "string" && literal.value === "";
      if ((leftMarket && rightLiteral && !empty(rightLiteral)) ||
          (rightMarket && leftLiteral && !empty(leftLiteral))) {
        add(node, "market-comparison", node.getText().slice(0, 120));
      } else if (node.operatorToken.kind === ts.SyntaxKind.InKeyword &&
          (leftMarket || isMarketLiteral(leftLiteral))) {
        add(node, "market-membership", node.getText().slice(0, 120));
      } else if (isMarketLiteral(leftLiteral) || isMarketLiteral(rightLiteral)) {
        add(node, "market-identity-comparison", node.getText().slice(0, 120));
      }
    }
    if (checkMarket && ts.isSwitchStatement(node)) {
      const marketSwitch = isMarketExpression(node.expression) ||
        node.caseBlock.clauses.some(clause => ts.isCaseClause(clause) &&
          isMarketLiteral(literalValue(clause.expression, sf)));
      if (marketSwitch) add(node, "market-switch", node.expression.getText().slice(0, 80));
    }
    if (checkMarket && ts.isCallExpression(node)) {
      const callName = ts.isPropertyAccessExpression(node.expression) ? node.expression.name.text
        : ts.isIdentifier(node.expression) ? node.expression.text : "";
      if (ts.isPropertyAccessExpression(node.expression) && STRING_PREDICATES.has(callName)) {
        const receiverMarket = isMarketExpression(node.expression.expression);
        const literalMarket = node.arguments.some(arg => isMarketLiteral(literalValue(arg, sf)));
        if (receiverMarket || literalMarket) add(node, "market-string-predicate", node.getText().slice(0, 120));
      }
      if (ts.isPropertyAccessExpression(node.expression) && COLLECTION_LOOKUPS.has(callName) &&
          node.arguments.some(arg => isMarketExpression(arg))) {
        add(node, "market-collection-lookup", node.getText().slice(0, 120));
      }
      if (callName === "RegExp" && node.arguments.some(arg => isMarketLiteral(literalValue(arg, sf)))) {
        add(node, "market-regex", node.getText().slice(0, 120));
      }
    }
    if (checkMarket && ts.isNewExpression(node) && ts.isIdentifier(node.expression) &&
        node.expression.text === "RegExp" &&
        (node.arguments ?? []).some(arg => isMarketLiteral(literalValue(arg, sf)))) {
      add(node, "market-regex", node.getText().slice(0, 120));
    }
    if (checkMarket && ts.isElementAccessExpression(node) && isMarketExpression(node.argumentExpression)) {
      add(node, "market-indexed-lookup", node.getText().slice(0, 120));
    }
    if (checkMarket && ts.isStringLiteralLike(node)) {
      if (/(?:\/(?:api|maps)\/|[?&](?:market|portfolio)=)[^\s"']*(?:hainan|guangdong|hn_|gd_|440000|460000|460300|海南|广东)/i.test(node.text)) {
        add(node, "market-specific-url", node.text.slice(0, 120));
      }
    }
    if (checkMarket && (ts.isTemplateExpression(node) || ts.isNoSubstitutionTemplateLiteral(node))) {
      const text = ts.isTemplateExpression(node)
        ? node.head.text + node.templateSpans.map(span => span.literal.text).join("")
        : node.text;
      if (/(?:\/(?:api|maps)\/|[?&](?:market|portfolio)=)[^\s"']*(?:hainan|guangdong|hn_|gd_|440000|460000|460300|海南|广东)/i.test(text)) {
        add(node, "market-specific-url", text.slice(0, 120));
      }
    }
    if (file !== CATALOG && (ts.isStringLiteralLike(node) ||
        ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node))) {
      const chunks = ts.isStringLiteralLike(node) ? [node.text] : templateChunks(node);
      for (const text of chunks) {
        if (RESEARCH_KEY.test(text) && !(legacyParamLayer.has(file) && text === "v4-latest")) {
          add(node, "research-key", text.slice(0, 100));
        }
      }
    }
    if (file !== CATALOG && ts.isIdentifier(node) &&
        ["RESEARCH_PREFIX", "MAIN_METHOD_KEY", "REPORT_MAIN_METHOD"].includes(node.text)) {
      // Ignore the declaration/type position names in comments are not AST identifiers.
      add(node, "research-symbol", node.text);
    }
    if (!legacyParamLayer.has(file)) {
      if (ts.isIdentifier(node) && node.text === "v4") add(node, "legacy-v4-parameter", node.text);
      if (ts.isStringLiteralLike(node) && (node.text === "v4" || /[?&]v4=/.test(node.text))) {
        add(node, "legacy-v4-parameter", node.text.slice(0, 100));
      }
      if ((ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)) &&
          (node.text === "v4" || /[?&]v4=/.test(node.text))) {
        add(node, "legacy-v4-parameter", node.text.slice(0, 100));
      }
    }
    if (ts.isPropertyAssignment(node) && ts.isIdentifier(node.name) && node.name.text === "algorithm") {
      const value = literalValue(node.initializer, sf);
      if (value?.type === "string" && (value.value === "latest" || value.value === "v4-latest")) {
        const explicit = file === EXPLICIT_REPORT_SOURCE && value.value === "latest" &&
          enclosingFunction(node) === "ReportSource";
        if (!explicit) add(node, "implicit-latest-algorithm", node.getText().slice(0, 120));
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return findings;
}

function scanRuntime() {
  return sourceFiles().flatMap(file =>
    scanArchitectureSource(file, readFileSync(new URL(file, SOURCE_ROOT), "utf8")));
}

test("architecture scanner catches market branches, URLs, research keys, legacy params and implicit defaults", () => {
  const rulesFor = (file, source) => [...new Set(scanArchitectureSource(file, source).map(item => item.rule))];
  const cases = [
    ["app/widget.ts", "export const x = (market: string) => market === \"hainan\";", "market-comparison"],
    ["app/widget.ts", "export const x = (portfolio: string) => portfolio == \"海南零售\";", "market-comparison"],
    ["app/widget.ts", "export const x = (market: string) => market.startsWith(\"HN\");", "market-string-predicate"],
    ["app/widget.ts", "export const x = (code: string) => code.includes(\"海南\");", "market-string-predicate"],
    ["app/widget.ts", "const HN = \"hainan\"; export const x = (market: string) => market === HN;", "market-comparison"],
    ["app/widget.ts", "const M = { gd: \"guangdong\" } as const; export const x = (market: string) => market === M.gd;", "market-comparison"],
    ["app/widget.ts", "export const x = (portfolio: string) => { switch (portfolio) { case \"海南零售\": return 1; default: return 0; } };", "market-switch"],
    ["app/widget.ts", "const MAP: Record<string, string> = { hainan: \"x\" }; export const x = (market: string) => MAP[market];", "market-indexed-lookup"],
    ["app/widget.ts", "const MARKETS = [\"hainan\", \"guangdong\"]; export const x = (market: string) => MARKETS.includes(market);", "market-collection-lookup"],
    ["app/widget.ts", "export const x = () => fetch(\"/api/markets/hainan/settlements\");", "market-specific-url"],
    ["app/widget.ts", "export const x = () => \"/maps/440000.json\";", "market-specific-url"],
    ["app/widget.ts", "export const x = () => \"/?market=guangdong&view=monitor\";", "market-specific-url"],
    ["app/widget.ts", "export const method = \"v4.weekend_state\";", "research-key"],
    ["app/widget.ts", "export const legacyMethod = \"weekend_state\";", "research-key"],
    ["app/widget.ts", "export const params = (q: URLSearchParams) => q.get(\"v4\");", "legacy-v4-parameter"],
    ["app/widget.ts", "export const params = new URLSearchParams(); params.get(\"v4\");", "legacy-v4-parameter"],
    ["app/widget.ts", "export const params = (q: URLSearchParams) => q.set(\"algorithm\", \"v4-latest\");", "research-key"],
    ["app/widget.ts", "export const defaults = {kind: \"preview\", algorithm: \"latest\"};", "implicit-latest-algorithm"],
    ["app/widget.ts", "// hainanPrimary legacyV4 HainanValidation ComparisonArchive hainanTrial isHainan\n", "old-market-name"],
    ["app/report-entry.ts", "export const bad = \"v4.weekend_state\";", "research-key"],
    ["forward/catalog.ts", "export const bad = (market: string) => market === \"hainan\";", "market-comparison"],
    ["reports/algorithm-sheet.tsx", "export function Other() { return {algorithm: \"latest\"}; }", "implicit-latest-algorithm"],
  ];
  for (const [file, source, expected] of cases) {
    const rules = rulesFor(file, source);
    assert.ok(rules.includes(expected), `${file} sample should report ${expected}; got ${JSON.stringify(rules)}: ${source}`);
  }
  const allowed = [
    ["app/widget.ts", "// market === \"hainan\", weekend_state, v4-latest in a comment only"],
    ["app/widget.ts", "export const same = (market: string, rows: {market: string}[]) => rows.filter(row => row.market === market);"],
    ["app/widget.ts", "export const genericURL = (market: string) => `/api/markets/${encodeURIComponent(market)}/settlements`;"],
    ["app/widget.ts", "export const name = (method: string) => method === \"province_weather_analog_v1\" ? \"广东全省气象相似日\" : method;"],
    ["app/widget.ts", "export type Facts = {hainan_semantics_confirmed?: boolean | null}; export const read = (x: Facts | null) => x?.hainan_semantics_confirmed === true;"],
    ["app/widget.ts", "const offsets = {GD_440500: [15, 10] as const}; export const get = (id: string) => Object.hasOwn(offsets, id) ? offsets[id] : undefined;"],
    ["app/widget.ts", "export const one = (market: string, list: string[]) => market === \"\" || list.includes(\"\");"],
    ["app/widget.ts", "export const defaults = {kind: \"latest\"};"],
    ["app/market-presentation.ts", "export const config = {hainan: {map: \"/maps/460000.json\", key: \"hainan_user_rollup\", portfolio: \"海南零售\"}};"],
    ["forward/catalog.ts", "export const MAIN = \"v4.weekend_state\"; const tag = \"v4\"; const x = (source: string) => source === \"v4\"; export {tag,x};"],
    ["app/report-entry.ts", "export const read = (q: URLSearchParams) => q.get(\"v4\") === \"latest\" ? \"v4-latest\" : q.get(\"algorithm\");"],
    ["app/navigation.ts", "export const link = (q: URLSearchParams) => { q.delete(\"v4\"); return q.get(\"algorithm\") === \"v4-latest\"; };"],
    ["reports/algorithm-sheet.tsx", "export function ReportSource() { return {algorithm: \"latest\"}; }"],
  ];
  for (const [file, source] of allowed) {
    assert.deepEqual(scanArchitectureSource(file, source), [], `legal sample in ${file} must not be reported: ${source}`);
  }
});

test("market branches and dedicated URLs exist only in the static presentation config", () => {
  const findings = scanRuntime();
  assert.deepEqual(findings, [], "运行时源码只能消费配置/已归一化目录/明确字段：\n" +
    findings.map(item => `${item.file}:${item.line} [${item.rule}] ${item.detail}`).join("\n"));
});

test("research keys stay in catalog, legacy params stay in compatibility layers, old names are gone", () => {
  const files = sourceFiles();
  assert.ok(files.includes(PRESENTATION) && files.includes(CATALOG));
  for (const file of files) {
    const source = readFileSync(new URL(file, SOURCE_ROOT), "utf8");
    assert.equal(OLD_MARKET_NAMES.test(source), false, `${file} still has a removed market-specific name`);
    OLD_MARKET_NAMES.lastIndex = 0;
  }
  // The compatibility layer only translates legacy report links into intents.
  const entry = readFileSync(new URL(REPORT_ENTRY, SOURCE_ROOT), "utf8");
  assert.doesNotMatch(entry, /v4\.[a-z_]+|weekend_state|layered_no_state/);
  assert.doesNotMatch(entry, /from\s+["']\.\.\/(forward|reports)\//, "report-entry must not import forward or reports");
  const navigation = readFileSync(new URL(NAVIGATION, SOURCE_ROOT), "utf8");
  assert.doesNotMatch(navigation, /from\s+["']\.\.\/(forward|reports)\//, "navigation must not import forward or reports");
  // operations/routes.ts is limited to Scope / endpoint / Operation.
  const routesFile = "operations/routes.ts";
  const routes = ts.createSourceFile(routesFile, readFileSync(new URL(routesFile, SOURCE_ROOT), "utf8"),
    ts.ScriptTarget.Latest, true);
  const exported = [];
  for (const statement of routes.statements) {
    if (ts.isExportDeclaration(statement)) {
      const clause = statement.exportClause;
      if (clause && ts.isNamedExports(clause)) exported.push(...clause.elements.map(element => element.name.text));
      continue;
    }
    const modifiers = ts.canHaveModifiers(statement) ? ts.getModifiers(statement) ?? [] : [];
    if (!modifiers.some(modifier => modifier.kind === ts.SyntaxKind.ExportKeyword)) continue;
    const names = ts.isVariableStatement(statement)
      ? statement.declarationList.declarations.map(declaration => declaration.name.getText(routes))
      : statement.name ? [statement.name.text] : [];
    exported.push(...names);
  }
  assert.deepEqual(exported.sort(), ["Operation", "Scope", "endpoint"]);
  const noticesComponents = files.filter(file => file.includes("report-notices.tsx"));
  assert.deepEqual(noticesComponents, []);
  assert.ok(existsSync(new URL("app/report-notice-list.tsx", SOURCE_ROOT)));
});
