// nl2mpl.mjs —— 自然语言 → MPL → 校验 → （可选）直接播放
//
// 三种模式：
//   agent（默认，没有配模型接口时）：不调用任何外部模型，只打印"任务简报"，
//         由调用本插件的 AI 自己写 MPL，再 --submit 回来校验/播放。
//   ollama：POST {base}/api/chat
//   openai：POST {base}/chat/completions（任何 OpenAI 兼容网关都行）
//
//   node tools/nl2mpl.mjs "做一个挥手打招呼的三秒动画"                    # agent 简报
//   node tools/nl2mpl.mjs --submit mpl/wave.mpl --play                   # 校验并播放
//   node tools/nl2mpl.mjs --submit - --play < wave.mpl                   # 正文走 stdin，落盘到 mpl/gen_<hash>.mpl
//   node tools/nl2mpl.mjs --text "<MPL 正文>" --play                     # 正文当参数直传（短脚本）
//   node tools/nl2mpl.mjs --check mpl/wave.mpl                           # 只校验
//   node tools/nl2mpl.mjs "..." --api ollama --model qwen2.5:7b --play
//   node tools/nl2mpl.mjs "..." --api openai --base https://api.openai.com/v1 --key sk-xxx --model gpt-4o-mini
//
// 模型接口/密钥的预设位置（优先级从高到低）：
//   --api/--base/--model/--key 命令行
//   MPL_API / MPL_BASE / MPL_MODEL / MPL_KEY 环境变量
//   config.json 的 "mpl" 段：{ "api": "openai", "base": "...", "model": "...", "key": "..." }
//   都没有 → agent 模式
//
// 设计：模型只负责产出 MPL 文本，语法/几何校验交给 mpl2stream 的 --dump（同一套解析器，
// 不会出现"两套规则"）。校验失败时把编译器原文错误回喂给模型重试，最多 --tries 次。

import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { SYSTEM as SYSTEM_SPEC, SPEC } from './mpl_spec.mjs';
import { USER_MPL, ensureMplDir } from './user_paths.mjs';

/* ------------------------------------------------------------------ 参数 */

const argv = process.argv.slice(2);
const arg = (k, d = null) => {
  const i = argv.indexOf('--' + k);
  return i < 0 ? d : (argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[i + 1] : true);
};

// 预设优先级：命令行 > 环境变量 > config.json 的 mpl 段 > 内置默认（agent 模式）
function loadCfg() {
  try {
    return JSON.parse(fs.readFileSync('config.json', 'utf8')).mpl || {};
  } catch {
    return {};
  }
}
const CFG = loadCfg();
const pick = (k, env, dft) => arg(k) ?? process.env[env] ?? CFG[k] ?? dft;

const PROMPT = argv[0] && !argv[0].startsWith('--') ? argv[0] : null;
const CHECK = arg('check');
const SUBMIT = arg('submit');
const OUT = arg('out');
const API = pick('api', 'MPL_API', 'agent');           // agent | ollama | openai
const BASE = pick('base', 'MPL_BASE', API === 'openai' ? 'https://api.openai.com/v1' : 'http://127.0.0.1:11434');
const KEY = pick('key', 'MPL_KEY', '');
const MODEL = pick('model', 'MPL_MODEL', API === 'openai' ? 'gpt-4o-mini' : 'qwen2.5:7b');
const TRIES = Number(arg('tries', 3));
const PORT = Number(arg('port', CFG.port || 8765));
const PLAY = !!arg('play');
const SHOW = !!arg('show');

const USAGE = `用法:
  node tools/nl2mpl.mjs "<自然语言描述>" [--out mpl/x.mpl]         # agent 模式：输出任务简报，由上层 AI 自己写 MPL
  node tools/nl2mpl.mjs --submit mpl/x.mpl [--play]               # 校验（+播放）上层 AI 写好的脚本
  node tools/nl2mpl.mjs --submit - [--play]                       # 同上，但 MPL 正文从 stdin 传入
  node tools/nl2mpl.mjs --text "<MPL 正文>" [--play]              # 同上，正文当参数传（短脚本用）
  node tools/nl2mpl.mjs --check mpl/x.mpl                         # 只校验
  node tools/nl2mpl.mjs "<描述>" --api ollama|openai [--base --model --key]   # 走外部模型
参数也可预设：环境变量 MPL_API/MPL_BASE/MPL_MODEL/MPL_KEY，或 config.json 的 "mpl" 段`;

if (!PROMPT && !CHECK && !SUBMIT && !arg('text')) {
  console.error(USAGE);
  process.exit(1);
}

/* --------------------------------------------------------------- 提示词 */
/* 语法规格的唯一定义在 tools/mpl_spec.mjs；改语法后跑 node tools/mpl_doc.mjs 同步 tool.yaml */
const SYSTEM = SYSTEM_SPEC;

/* ------------------------------------------------------------ 模型调用 */

async function chat(messages) {
  if (API === 'openai') {
    const r = await fetch(BASE.replace(/\/$/, '') + '/chat/completions', {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: 'Bearer ' + KEY },
      body: JSON.stringify({ model: MODEL, messages, temperature: 0.3 }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status} ${await r.text()}`);
    const j = await r.json();
    return j.choices?.[0]?.message?.content ?? '';
  }
  const r = await fetch(BASE.replace(/\/$/, '') + '/api/chat', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ model: MODEL, messages, stream: false, options: { temperature: 0.3 } }),
  });
  if (!r.ok) throw new Error(`HTTP ${r.status} ${await r.text()}`);
  const j = await r.json();
  return j.message?.content ?? '';
}

/* --------------------------------------------------------------- 校验 */

function run(cmd, args) {
  return new Promise((res) => {
    const p = spawn(cmd, args, { cwd: process.cwd() });
    let out = '';
    p.stdout.on('data', (d) => (out += d));
    p.stderr.on('data', (d) => (out += d));
    p.on('close', (code) => res({ code, out }));
    p.on('error', (e) => res({ code: -1, out: String(e) }));
  });
}

/** 用编译器的 --dump 校验：语法 + 结构 + 几何可达性 */
async function validate(file) {
  const src = fs.readFileSync(file, 'utf8');
  if (!/@animation\s+\w+\s*\{/.test(src)) return { ok: false, err: '缺少 @animation 块' };
  if (!/main\s*\{/.test(src)) return { ok: false, err: '缺少 main { <animation名>; } 入口（--play 靠它选要播的动画）' };

  const r = await run(process.execPath, ['tools/mpl2stream.mjs', '--file', file, '--dump', '--port', String(PORT)]);
  const offline = r.code !== 0 && /ECONNREFUSED|connect|WebSocket/i.test(r.out);
  if (offline) return { ok: true, warn: '模型未启动，只做了语法校验（几何可达性未检查）', raw: r.out };
  if (r.code !== 0) return { ok: false, err: r.out.slice(-1200) };

  const bad = [];
  for (const line of r.out.split(/\r?\n/)) {
    const m = line.match(/欠=(\d+)mm/);
    if (m && Number(m[1]) > 15) bad.push(line.trim());
    if (/reach=1\.0[1-9]/.test(line)) bad.push(line.trim());
  }
  if (bad.length) {
    return { ok: false, err: '以下关节够不到目标（欠得太多，说明姿势数值不合理）：\n' + bad.join('\n') };
  }
  return { ok: true, raw: r.out };
}

const strip = (t) =>
  String(t).replace(/^\s*```[a-zA-Z]*\s*/m, '').replace(/```\s*$/m, '').trim();

/* ------------------------------------------------------------------ 主流程 */

// 内容直传：--submit -（stdin）或 --text "<MPL 源码>"，落盘后再校验/播放
async function materialize() {
  let text = null;
  if (arg('text')) {
    text = String(arg('text'));
  } else if (SUBMIT === '-') {
    text = await new Promise((res) => {
      let s = '';
      process.stdin.setEncoding('utf8');
      process.stdin.on('data', (d) => (s += d));
      process.stdin.on('end', () => res(s));
    });
  }
  if (text == null) return null;

  text = text.replace(/^\uFEFF/, '').replace(/^\s*```[a-zA-Z]*\s*/, '').replace(/```\s*$/, '').trim() + '\n';
  if (!text.trim()) {
    console.error('[nl2mpl] 收到空内容');
    process.exit(1);
  }
  const file = OUT || path.join(ensureMplDir(), 'gen_' + createHash('md5').update(text).digest('hex').slice(0, 8) + '.mpl');
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, 'utf8');
  console.log(`[nl2mpl] 已保存到 ${file}（${text.length} 字节）`);
  return file;
}

const inlineFile = await materialize();
const target = inlineFile || SUBMIT || CHECK;

// 1) 校验 / 播放：上层 AI 或外部模型写好的脚本走这里
if (target) {
  const v = await validate(target);
  if (!v.ok) {
    console.log(`[nl2mpl] FAIL ${target}\n${v.err}`);
    process.exit(2);
  }
  console.log(`[nl2mpl] OK ${target}${v.warn ? '  · ' + v.warn : ''}`);
  if (PLAY) {
    const p = await run(process.execPath, ['tools/mpl2stream.mjs', '--file', target, '--play', '--fade', '0', '--port', String(PORT)]);
    console.log(p.out.trim());
    process.exit(p.code === 0 ? 0 : 2);
  }
  process.exit(0);
}

const outFile = OUT || path.join(USER_MPL, 'gen_' + createHash('md5').update(String(PROMPT)).digest('hex').slice(0, 6) + '.mpl');

// 2) agent 模式：不调用任何外部模型，把任务简报交给上层 AI，自己写 MPL
if (API === 'agent') {
  console.log(`[MPL 任务简报]
动作描述：${PROMPT}
建议输出：${outFile}
写完后二选一：
  A. 存文件：node tools/nl2mpl.mjs --submit ${outFile}${PLAY ? ' --play' : ''}
  B. 直传正文：node tools/nl2mpl.mjs --text "<MPL 正文>"${PLAY ? ' --play' : ''}   （长脚本建议 --submit - 走 stdin）
（--submit 用编译器自己的解析器校验语法与 IK 可达性，报 "欠 xx mm" 说明姿势数值不合理，改数值再提交）

${SYSTEM.replace(/^你是 MPL（Motion Pose Language）的编译器前端。[^\n]*\n\n?/, '')}`);
  process.exit(0);
}

// 3) 外部模型模式
const messages = [
  { role: 'system', content: SYSTEM },
  { role: 'user', content: PROMPT },
];

let last = null;
for (let i = 1; i <= TRIES; i++) {
  process.stdout.write(`[nl2mpl] 第 ${i}/${TRIES} 次生成（${API}:${MODEL}）… `);
  let text;
  try {
    text = strip(await chat(messages));
  } catch (e) {
    console.log('调用失败');
    console.error(String(e.message || e));
    process.exit(1);
  }
  if (!/^@pose|^\/\//m.test(text)) {
    console.log('输出不像 MPL');
    last = '输出必须以 @pose 开头，不要任何解释文字或代码块标记。';
    messages.push({ role: 'assistant', content: text }, { role: 'user', content: last });
    continue;
  }
  fs.mkdirSync(path.dirname(outFile), { recursive: true });
  fs.writeFileSync(outFile, text + '\n', 'utf8');
  const v = await validate(outFile);
  if (v.ok) {
    console.log('通过');
    console.log(`[nl2mpl] 已写入 ${outFile}${v.warn ? '  · ' + v.warn : ''}`);
    if (SHOW || !PLAY) console.log('\n' + text + '\n');
    if (PLAY) {
      const p = await run(process.execPath, ['tools/mpl2stream.mjs', '--file', outFile, '--play', '--fade', '0', '--port', String(PORT)]);
      console.log(p.out.trim());
    }
    process.exit(0);
  }
  console.log('校验失败');
  last = v.err;
  messages.push({ role: 'assistant', content: text },
    { role: 'user', content: '刚才的脚本没通过编译器校验，错误如下。请修正后重新输出完整脚本（只输出脚本）：\n' + last });
}

console.error(`[nl2mpl] ${TRIES} 次都失败，最后一份留在 ${outFile}\n${last}`);
process.exit(2);