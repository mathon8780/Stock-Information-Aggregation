const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const ts = require('typescript');
const source = fs.readFileSync(path.join(__dirname, '../src/features/news/newsBriefData.ts'), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
const target = { exports: {} };
vm.runInNewContext(compiled.outputText, { exports: target.exports, module: target, Intl, Date });
const { briefTime, briefStockCodes } = target.exports;

test('brief timestamp stays in China time with month/day and minutes', () => {
  assert.equal(briefTime('2026-11-10T16:02:00Z'), '11/11 00:02');
  assert.equal(briefTime('2026-11-11T09:30:00'), '11/11 09:30');
  assert.equal(briefTime(null), '—');
  assert.equal(briefTime('invalid'), '—');
});

test('brief combines explicit links, exchange codes and known stock names without duplicates', () => {
  const codes = briefStockCodes({ code: '300308.SZ', stock: { code: '300308.SZ' }, title: '中际旭创与工业富联', summary: 'sh601138、300308.sz、BJ 920002' }, [{ name: '工业富联', code: '601138.SH' }]);
  assert.deepEqual(Array.from(codes), ['300308.SZ', '601138.SH', '920002.BJ']);
});

test('brief does not invent stock references from bare six-digit amounts or unknown names', () => {
  assert.equal(briefStockCodes({ title: '成交额 600000 元，增长 12%' }).length, 0);
  assert.equal(briefStockCodes({ title: '未知公司发布公告', code: 'INVALID' }).length, 0);
});
