#!/usr/bin/env node
/* 加速乐(_jsl_clearance_s) 反爬挑战求解器。
 * 用法: node jsl_solver.js <url>
 * 输出: 通过挑战后的最终 HTML（stdout），失败返回非 0。
 * 原理: 站点首次返回 HTTP 521 + 一段设置 document.cookie 的 JS，
 *       在 vm 沙箱里执行该 JS 取出 cookie，带 cookie 重放；
 *       通常两轮(第一阶段明文拼接、第二阶段混淆函数)后返回 200 正文。
 */
'use strict';
const vm = require('vm');
const https = require('https');
const http = require('http');
const { URL } = require('url');

const target = process.argv[2] || 'https://www.jkb.com.cn/';
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';

function request(urlstr, cookie) {
  return new Promise((resolve, reject) => {
    const u = new URL(urlstr);
    const lib = u.protocol === 'https:' ? https : http;
    const headers = {
      'User-Agent': UA,
      'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
      'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    };
    if (cookie) headers['Cookie'] = cookie;
    const req = lib.request({
      hostname: u.hostname,
      port: u.port || (u.protocol === 'https:' ? 443 : 80),
      path: u.pathname + u.search,
      method: 'GET',
      headers,
    }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({
        status: res.statusCode,
        body: Buffer.concat(chunks).toString('utf8'),
        setCookies: res.headers['set-cookie'] || [],
      }));
    });
    req.on('error', reject);
    req.setTimeout(20000, () => req.destroy(new Error('request timeout')));
    req.end();
  });
}

/* 在沙箱中执行挑战脚本，收集 document.cookie 赋值 */
function evalChallenge(code) {
  const sets = [];
  let cookieVal = '';
  const document = {
    get cookie() { return cookieVal; },
    set cookie(v) { cookieVal = String(v); sets.push(String(v)); },
    location: { pathname: '/', search: '', hash: '', href: target },
    referrer: '',
    getElementById: () => null,
    createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
    body: { appendChild() {} },
  };
  const location = { pathname: '/', search: '', hash: '', href: target, replace() {}, reload() {} };
  const sandbox = {
    document,
    location,
    navigator: { userAgent: UA, language: 'zh-CN', languages: ['zh-CN', 'zh'] },
    screen: { width: 1920, height: 1080 },
    history: { length: 1 },
    setTimeout: (f) => { try { if (typeof f === 'function') f(); } catch (e) { /* ignore */ } return 0; },
    setInterval: () => 0,
    clearTimeout: () => {},
    console,
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;
  sandbox.top = sandbox;
  sandbox.globalThis = sandbox;
  try {
    vm.createContext(sandbox);
    vm.runInContext(code, sandbox, { timeout: 8000 });
  } catch (e) {
    /* 混淆脚本常故意抛错截断执行，忽略 */
  }
  return sets;
}

function parseCookiePairs(setCookies) {
  const out = {};
  for (const sc of setCookies) {
    const first = String(sc).split(';')[0];
    const i = first.indexOf('=');
    if (i > 0) out[first.slice(0, i).trim()] = first.slice(i + 1).trim();
  }
  return out;
}

(async () => {
  const jar = {};
  let res = await request(target, '');
  for (let step = 0; step < 5 && res.status !== 200; step++) {
    for (const [k, v] of Object.entries(parseCookiePairs(res.setCookies))) {
      if (!(k in jar)) jar[k] = v;
    }
    const m = res.body.match(/<script[^>]*>([\s\S]*?)<\/script>/i);
    if (!m) break;
    for (const raw of evalChallenge(m[1])) {
      const first = raw.split(';')[0];
      const i = first.indexOf('=');
      if (i > 0) jar[first.slice(0, i).trim()] = first.slice(i + 1).trim();
    }
    const cookie = Object.entries(jar).map(([k, v]) => k + '=' + v).join('; ');
    res = await request(target, cookie);
  }
  if (res.status === 200 && res.body) {
    process.stdout.write(res.body);
    process.exit(0);
  }
  process.stderr.write('challenge failed: status=' + res.status + '\n');
  process.exit(1);
})().catch((e) => {
  process.stderr.write('solver error: ' + (e && e.message) + '\n');
  process.exit(1);
});
