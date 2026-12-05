// 把页面里的 window.__NUXT__ 表达式求值成 JSON（一亩田的 SSR 数据是压缩成
// (function(a,b,c...){...}(v1,v2,...)) 形式的，纯正则拆不出来，只能真跑一遍 JS）
// 用法：node _nuxt_eval.js <expr.txt>  → stdout 输出 JSON
const vm = require('vm');
const fs = require('fs');

const expr = fs.readFileSync(process.argv[2], 'utf8').trim().replace(/;\s*$/, '');
const sandbox = {
  window: {}, document: { cookie: '', location: { href: '' } },
  navigator: { userAgent: 'node' }, location: { href: '' },
  console: { log() {}, warn() {}, error() {} },
};
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.createContext(sandbox);
let out;
try {
  out = vm.runInContext('(' + expr + ')', sandbox, { timeout: 15000 });
} catch (e) {
  process.stderr.write('EVAL_FAIL ' + (e && e.message));
  process.exit(3);
}
process.stdout.write(JSON.stringify(out));
