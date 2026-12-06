'use strict';
const { app, BrowserWindow, ipcMain, screen, dialog, shell } = require('electron');
const path = require('path');
const fs = require('fs');
const http = require('http');
const net = require('net');
const { spawn } = require('child_process');
const { WebSocketServer } = require('ws');

const ROOT = __dirname;
const configPath = path.join(ROOT, 'config.json');
const config = Object.assign(
  { model: '', width: 460, height: 820, scale: 1, wsPort: 8765, tcpPort: 8766, alwaysOnTop: true, startPosition: 'bottom-right' },
  JSON.parse(fs.readFileSync(configPath, 'utf8'))
);
/* 插件宿主（tool.py）用环境变量指定端口：8765/8766 被用户自己开的桌宠占着时也能并存 */
if (process.env.PET_WS_PORT) config.wsPort = Number(process.env.PET_WS_PORT) || config.wsPort;
if (process.env.PET_TCP_PORT) config.tcpPort = Number(process.env.PET_TCP_PORT) || config.tcpPort;

/* ---------------- 用户数据根目录 ----------------
 * 程序装在插件目录里（会被更新/覆盖），用户数据一律外置：
 *   <USER_ROOT>/settings.json   用户设置
 *   <USER_ROOT>/userdata/       Chromium 配置与缓存
 *   <USER_ROOT>/mpl/            MPL 语义脚本（AI 生成的动画）
 *   <USER_ROOT>/pet.log         运行日志
 * 位置由 config.json 的 userRoot 或环境变量 PET_USER_ROOT 决定。 */
const USER_ROOT = path.resolve(
  process.env.PET_USER_ROOT || config.userRoot || 'E:\\appdata\\desktop_pet_web'
);
const USER_MPL = path.join(USER_ROOT, 'mpl');
for (const d of [USER_ROOT, path.join(USER_ROOT, 'userdata'), USER_MPL]) {
  try { fs.mkdirSync(d, { recursive: true }); } catch (_) {}
}

const LOG_PATH = path.join(USER_ROOT, 'pet.log');
function log(...args) {
  const line = '[' + new Date().toISOString().slice(11, 23) + '] ' + args.map(String).join(' ') + '\n';
  try { fs.appendFileSync(LOG_PATH, line); } catch (_) {}
}

/* 老版本把设置/日志/脚本写在项目目录里：首次启动时复制到用户目录，原文件保留不动 */
function migrateUserData() {
  const pairs = [
    [path.join(ROOT, 'settings.json'), path.join(USER_ROOT, 'settings.json')],
    [path.join(ROOT, 'pet.log'), LOG_PATH],
  ];
  for (const [src, dst] of pairs) {
    try {
      if (fs.existsSync(src) && !fs.existsSync(dst)) {
        fs.copyFileSync(src, dst);
        log('[userdata] migrated ' + path.basename(src));
      }
    } catch (e) { log('[userdata] migrate failed ' + src + ' ' + e.message); }
  }
  try {
    const oldDir = path.join(ROOT, 'mpl');
    if (fs.existsSync(oldDir) && !fs.readdirSync(USER_MPL).some((f) => /\.mpl$/i.test(f))) {
      for (const f of fs.readdirSync(oldDir).filter((f) => /\.mpl$/i.test(f))) {
        fs.copyFileSync(path.join(oldDir, f), path.join(USER_MPL, f));
        log('[userdata] migrated mpl/' + f);
      }
    }
  } catch (e) { log('[userdata] migrate mpl failed ' + e.message); }
}
migrateUserData();

process.on('uncaughtException', (e) => log('UNCAUGHT', e && e.stack || e));
process.on('unhandledRejection', (e) => log('UNHANDLED', e && e.stack || e));

// 默认 userData 在本机被重定向，Chromium 会崩，必须显式指到用户目录
app.setPath('userData', path.join(USER_ROOT, 'userdata'));
app.setPath('crashDumps', path.join(USER_ROOT, 'userdata', 'crash'));
app.commandLine.appendSwitch('no-sandbox');
log('boot pid=' + process.pid + ' electron=' + process.versions.electron + ' userRoot=' + USER_ROOT);

/* ---------------- 用户设置（settings.json，跟 config.json 分开） ---------------- */
const SETTINGS_PATH = path.join(USER_ROOT, 'settings.json');
const DEFAULT_SETTINGS = {
  scale: config.scale || 1,
  idleInterval: 12,
  transitionMs: 400,
  fpsLimit: 60,
  alwaysOnTop: config.alwaysOnTop !== false,
  followMouse: true,
  handFollow: true,
  footFollow: true,
  walk: true,
  model: config.model,
  modelDir: config.modelDir || '',
  animDir: config.animDir || 'E:\\3d-animations\\bvh_stream',
  vrmaDir: config.vrmaDir || 'E:\\3d-animations\\vrma',
  mplDir: config.mplDir || '',      // 空 = 用 <用户数据根>/mpl
  windowSit: true,
  edgeHang: true,
  lieWhileSit: false
};
function readSettings() {
  try { return Object.assign({}, DEFAULT_SETTINGS, JSON.parse(fs.readFileSync(SETTINGS_PATH, 'utf8'))); }
  catch (_) { return { ...DEFAULT_SETTINGS }; }
}
function writeSettings(s) {
  const merged = Object.assign({}, DEFAULT_SETTINGS, s);
  try { fs.writeFileSync(SETTINGS_PATH, JSON.stringify(merged, null, 2), 'utf8'); } catch (e) { log('[settings] write failed ' + e.message); }
  return merged;
}
let settings = readSettings();
if (!fs.existsSync(SETTINGS_PATH)) writeSettings(settings);
/* 模型路径容错：面板里手填时可能带引号/空格，去掉再判断 */
const modelPath = () => {
  let m = String(settings.model || config.model || '').trim();
  m = m.replace(/^["'“”\s]+/, '').replace(/["'“”\s]+$/, '');
  return m;
};

let win = null;
let baseUrl = '';
const pending = new Map();
let reqSeq = 0;

/* ---------------- 静态服务：让渲染进程能用 ES module + importmap ---------------- */
const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.vrm': 'application/octet-stream',
  '.glb': 'model/gltf-binary',
  '.vrma': 'model/gltf-binary',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.wasm': 'application/wasm'
};

function serveFile(res, file) {
  fs.readFile(file, (err, buf) => {
    if (err) { res.writeHead(404); res.end('not found'); return; }
    const ext = path.extname(file).toLowerCase();
    const headers = { 'Content-Type': MIME[ext] || 'application/octet-stream' };
    // HTML/JS 一律不缓存：reload 时若拿到旧 index.html 配新 pet.js，importmap 会缺条目，
    // 页面直接白屏（表现为「切换模型后崩溃」）
    if (['.html', '.js', '.mjs', '.css', '.json'].includes(ext)) headers['Cache-Control'] = 'no-store, must-revalidate';
    res.writeHead(200, headers);
    res.end(buf);
  });
}

function animDir() {
  let d = String(settings.animDir || '').trim().replace(/^["'“”\s]+/, '').replace(/["'“”\s]+$/, '');
  return d || path.join(ROOT, 'anims');
}

/* 动画库目录清单：只列 *.json，顺手带上时长/帧数给面板显示 */
function listAnims() {
  const dir = animDir();
  let files = [];
  try { files = fs.readdirSync(dir).filter((f) => f.toLowerCase().endsWith('.json')); } catch (_) { return { dir, items: [] }; }
  const items = [];
  for (const f of files.sort()) {
    // 转换器顺带存的 _index.json 之类跳过
    if (f.startsWith('_')) continue;
    try {
      const j = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
      const id = path.basename(f, '.json');
      /* 模型无关格式（srcquat）：没有 params/values，帧数据在渲染端按当前模型现算 */
      if (j.format === 'srcquat') {
        if (!Array.isArray(j.bones) || !Array.isArray(j.local)) continue;
        items.push({
          id,
          name: j.name || id,
          file: f,
          frames: j.frame_count || j.local.length,
          duration_ms: Math.round(j.duration_ms || (j.local.length * (j.interval_ms || 33))),
          bones: j.bones.length,
          adaptive: true
        });
        continue;
      }
      if (!Array.isArray(j.params) || !Array.isArray(j.values)) continue;
      items.push({
        id,
        name: j.name || id,
        file: f,
        frames: j.frame_count || j.values.length,
        duration_ms: Math.round(j.duration_ms || (j.values.length * (j.interval_ms || 33))),
        bones: j.format === 'quat' ? j.params.length : Math.round(j.params.length / 3)
      });
    } catch (_) { /* 坏文件跳过 */ }
  }
  return { dir, items };
}

/* ---------------- VRMA 动画库 ----------------
 * .vrma 是 GLB 容器，为了在面板上显示时长/骨骼数，这里只读 JSON chunk，
 * 不解码顶点，几十毫秒能扫完一个目录。 */
function vrmaDir() {
  let d = String(settings.vrmaDir || '').trim().replace(/^["'“”\s]+/, '').replace(/["'“”\s]+$/, '');
  return d || path.join(ROOT, 'vrma');
}

function readGlb(file) {
  const buf = fs.readFileSync(file);
  if (buf.length < 20 || buf.readUInt32LE(0) !== 0x46546c67) throw new Error('不是 GLB');
  let off = 12, json = null, bin = null;
  while (off + 8 <= buf.length) {
    const len = buf.readUInt32LE(off);
    const type = buf.readUInt32LE(off + 4);
    if (type === 0x4e4f534a) json = JSON.parse(buf.slice(off + 8, off + 8 + len).toString('utf8'));
    else if (type === 0x004e4942) bin = buf.subarray(off + 8, off + 8 + len);
    off += 8 + len + ((4 - (len % 4)) % 4);
  }
  if (!json) throw new Error('无 JSON chunk');
  return { json, bin };
}

/* 取采样器时间轴的最大值；没写 min/max 的就直接读 BIN */
function accessorMaxTime(json, bin, idx) {
  const a = json.accessors && json.accessors[idx];
  if (!a) return 0;
  if (a.max && typeof a.max[0] === 'number') return a.max[0];
  const bv = json.bufferViews && json.bufferViews[a.bufferView];
  if (!bv || !bin) return 0;
  const start = (bv.byteOffset || 0) + (a.byteOffset || 0);
  const stride = bv.byteStride || 4;
  let hi = 0;
  for (let i = 0; i < a.count; i++) {
    const v = bin.readFloatLE(start + i * stride);
    if (v > hi) hi = v;
  }
  return hi;
}

function vrmaMeta(file) {
  const { json, bin } = readGlb(file);
  const ext = json.extensions && json.extensions.VRMC_vrm_animation;
  if (!ext) return null;                       // 不是合法 VRMA，跳过
  const anim = (json.animations || [])[0] || {};
  let dur = 0;
  for (const s of anim.samplers || []) {
    const t = accessorMaxTime(json, bin, s.input);
    if (t > dur) dur = t;
  }
  return {
    duration_ms: Math.round(dur * 1000),
    bones: Object.keys((ext.humanoid && ext.humanoid.humanBones) || {}).length,
    expressions: Object.keys((ext.expressions && ext.expressions.preset) || {}).length
  };
}

function listVrma() {
  const dir = vrmaDir();
  let files = [];
  try { files = fs.readdirSync(dir).filter((f) => /\.vrma$/i.test(f)); } catch (_) { return { dir, items: [] }; }
  const items = [];
  for (const f of files.sort()) {
    try {
      const m = vrmaMeta(path.join(dir, f));
      if (!m) continue;
      items.push(Object.assign({ id: path.basename(f, '.vrma'), file: f }, m));
    } catch (_) { /* 坏文件跳过 */ }
  }
  return { dir, items };
}

/* ---------------- MPL 语义脚本库 ----------------
 * .mpl 不能用 BVH 那套直接读帧：它得先经 tools/mpl2stream.mjs 编译成 euler 帧。
 * 所以这里做两件事：列目录（只扫文本，毫秒级）、按需编译（spawn 一次，结果按 mtime 缓存）。 */
function mplDir() {
  let d = String(settings.mplDir || '').trim().replace(/^["'“”\s]+/, '').replace(/["'“”\s]+$/, '');
  return d || USER_MPL;
}

/* 从 @animation 块里取最大时间；解析不出来就按 0，面板只用来显示时长 */
function mplDuration(src) {
  const m = src.match(/@animation[\s\S]*?\{([\s\S]*?)\}/);
  if (!m) return 0;
  let max = 0;
  for (const line of m[1].split(/[;\n]/)) {
    const n = line.match(/([\d.]+)\s*:/);
    if (n) max = Math.max(max, parseFloat(n[1]));
  }
  // repeat a..b n 会让后面整体顺延 (b-a)*(n-1)；loop 不改时长（尾段本来就落在最后）
  const reps = m[1].match(/repeat\s+([\d.]+)\s*\.\.\s*([\d.]+)\s+(\d+)/g) || [];
  for (const r of reps) {
    const g = r.match(/repeat\s+([\d.]+)\s*\.\.\s*([\d.]+)\s+(\d+)/);
    max += (parseFloat(g[2]) - parseFloat(g[1])) * (parseInt(g[3], 10) - 1);
  }
  return Math.round(max * 1000);
}

function listMpl() {
  const dir = mplDir();
  let files = [];
  try { files = fs.readdirSync(dir).filter((f) => /\.mpl$/i.test(f)); } catch (_) { return { dir, items: [] }; }
  const items = [];
  for (const f of files.sort()) {
    if (f.startsWith('_')) continue;      // _bad.mpl 之类草稿不上面板
    const id = path.basename(f, '.mpl');
    try {
      const src = fs.readFileSync(path.join(dir, f), 'utf8');
      const st = fs.statSync(path.join(dir, f));
      items.push({
        id, name: id, file: f,
        duration_ms: mplDuration(src),
        poses: (src.match(/@pose\s/g) || []).length,
        loop: /(^|[\s;{])loop\s+[\d.]+\s*\.\./.test(src),        // 脚本自带尾段无限循环
        repeat: /(^|[\s;{])repeat\s+[\d.]+\s*\.\./.test(src),    // 内含 repeat 段（面板时长不含展开量）
        mtime: st.mtimeMs,
      });
    } catch (_) { /* 读不了跳过 */ }
  }
  return { dir, items };
}

const mplCache = new Map();   // file -> { mtime, data }

/* 注意：必须用异步 spawn。WS 服务就跑在这个主进程里，spawnSync 会把事件循环钉住，
 * 子进程连 127.0.0.1 时没人 accept，5 秒后报 "ws connect timeout"。 */
function compileMpl(id) {
  const dir = mplDir();
  if (!/^[\w.-]+$/.test(id)) return Promise.resolve({ ok: false, error: '名字非法' });
  const file = path.join(dir, id + '.mpl');
  if (!fs.existsSync(file)) return Promise.resolve({ ok: false, error: '没有这个脚本：' + id });

  const mtime = fs.statSync(file).mtimeMs;
  const hit = mplCache.get(file);
  if (hit && hit.mtime === mtime) return Promise.resolve(Object.assign({ ok: true, cached: true }, hit.data));

  const tmp = path.join(app.getPath('temp'), 'mpl_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7) + '.json');
  return new Promise((resolve) => {
    const p = spawn(process.execPath, [
      path.join(ROOT, 'tools', 'mpl2stream.mjs'), '--file', file, '--bake-json', tmp, '--port', String(config.wsPort || 8765)
    ], { cwd: ROOT, env: Object.assign({}, process.env, { ELECTRON_RUN_AS_NODE: '1' }) });

    let out = '';
    p.stdout.on('data', (d) => (out += d));
    p.stderr.on('data', (d) => (out += d));
    const kill = setTimeout(() => { try { p.kill(); } catch (_) {} }, 25000);

    p.on('close', (code) => {
      clearTimeout(kill);
      let data = null;
      try { data = JSON.parse(fs.readFileSync(tmp, 'utf8')); } catch (_) { data = null; }
      try { fs.unlinkSync(tmp); } catch (_) {}

      if (!data) {
        const raw = out.split('\n')
          .filter((l) => l.trim() && !/^\s+at /.test(l) && !/registration_protocol_win/.test(l) && !/^Node\.js v/.test(l));
        const errLine = raw.reverse().find((l) => /Error|错误|not defined|Cannot/.test(l)) || raw[0] || ('编译失败(退出码 ' + code + ')');
        log('[mpl] compile fail ' + id + ': ' + errLine.trim());
        return resolve({ ok: false, error: errLine.trim() });
      }
      log('[mpl] compiled ' + id + ' ' + data.duration_ms + 'ms ' + data.values.length + '帧');
      mplCache.set(file, { mtime, data });
      resolve(Object.assign({ ok: true, cached: false }, data));
    });
    p.on('error', (e) => { clearTimeout(kill); resolve({ ok: false, error: '启动编译器失败: ' + e.message }); });
  });
}

function startStaticServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const urlPath = decodeURIComponent((req.url || '/').split('?')[0]);

      /* 动画库：/anims/index.json 出清单，/anims/<file>.json 出帧数据 */
      if (urlPath === '/anims' || urlPath === '/anims/' || urlPath === '/anims/index.json') {
        const body = Buffer.from(JSON.stringify(listAnims()), 'utf8');
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
        return res.end(body);
      }
      if (urlPath.startsWith('/anims/')) {
        const base = animDir();
        const rel = urlPath.slice('/anims/'.length);
        if (rel.includes('..') || rel.includes('/') || rel.includes('\\')) { res.writeHead(403); return res.end(); }
        return serveFile(res, path.join(base, rel));
      }

      /* VRMA：/vrma/index.json 出清单，/vrma/<file>.vrma 出二进制 */
      if (urlPath === '/vrma' || urlPath === '/vrma/' || urlPath === '/vrma/index.json') {
        const body = Buffer.from(JSON.stringify(listVrma()), 'utf8');
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
        return res.end(body);
      }
      if (urlPath.startsWith('/vrma/')) {
        const base = vrmaDir();
        const rel = urlPath.slice('/vrma/'.length);
        if (rel.includes('..') || rel.includes('/') || rel.includes('\\')) { res.writeHead(403); return res.end(); }
        return serveFile(res, path.join(base, rel));
      }
      /* MPL：/mpl/index.json 出清单，/mpl/compile?name=x 现场编译成 euler 帧 */
      if (urlPath === '/mpl' || urlPath === '/mpl/' || urlPath === '/mpl/index.json') {
        const body = Buffer.from(JSON.stringify(listMpl()), 'utf8');
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
        return res.end(body);
      }
      if (urlPath === '/mpl/compile') {
        const q = new URLSearchParams((req.url || '').split('?')[1] || '');
        compileMpl(q.get('name') || '').then((out) => {
          const body = Buffer.from(JSON.stringify(out), 'utf8');
          res.writeHead(out.ok ? 200 : 500, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
          res.end(body);
        });
        return;
      }
      if (urlPath === '/' || urlPath === '/index.html') {
        return serveFile(res, path.join(ROOT, 'renderer', 'index.html'));
      }
      if (urlPath.startsWith('/model/')) {
        return serveFile(res, modelPath());
      }
      // 只允许访问 renderer 与 node_modules，避免任意路径读取
      const safe = urlPath.startsWith('/node_modules/')
        ? path.join(ROOT, urlPath)
        : path.join(ROOT, 'renderer', urlPath.replace(/^\/+/, ''));
      if (!safe.startsWith(ROOT)) { res.writeHead(403); res.end(); return; }
      serveFile(res, safe);
    });
    server.listen(0, '127.0.0.1', () => {
      baseUrl = 'http://127.0.0.1:' + server.address().port;
      resolve();
    });
  });
}

/* ---------------- 窗口 ---------------- */
function createWindow() {
  const display = screen.getPrimaryDisplay().workArea;
  const x = config.startPosition === 'bottom-right'
    ? display.x + display.width - config.width - 24
    : Math.round(display.x + (display.width - config.width) / 2);
  const y = display.y + display.height - config.height;

  win = new BrowserWindow({
    width: config.width,
    height: config.height,
    x,
    y,
    transparent: true,
    frame: false,
    resizable: false,
    hasShadow: false,
    skipTaskbar: true,
    alwaysOnTop: settings.alwaysOnTop,
    fullscreenable: false,
    focusable: true,
    webPreferences: {
      preload: path.join(ROOT, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false
    }
  });

  win.setAlwaysOnTop(settings.alwaysOnTop, 'screen-saver');
  win.setMenuBarVisibility(false);
  win.setIgnoreMouseEvents(true);
  win.loadURL(baseUrl + '/');

  win.webContents.on('console-message', (_e, level, message, line, source) => {
    log('[renderer]', message, source ? '(' + path.basename(source) + ':' + line + ')' : '');
  });
  win.webContents.on('render-process-gone', (_e, d) => log('[renderer gone]', d.reason));
  win.on('closed', () => { win = null; });

  startHoverPoll();
}

/* ---------------- 置顶临时覆盖（坐窗口 / 躲窗口边） ----------------
 * 附着到某个目标窗口上时，临时摘掉全局置顶（不动 settings.json，面板勾选仍是用户原值），
 * 再用 Win32 把桌宠排到目标窗口上一层；脱离附着后按设置恢复置顶。
 * 只在内存里记一个 hwnd，任务栏坐 / 左右边缘挂 / 屏幕边藏身不走这条。 */
let pinOverride = null;        // { hwnd: string, lastRepin: number }
let zAboveExeReady = undefined;

function ensureZAboveExe() {
  if (zAboveExeReady !== undefined) return zAboveExeReady;
  const cs = path.join(ROOT, 'tools', 'zorder_above_src.cs');
  const exe = path.join(ROOT, 'tools', 'zorder_above.exe');
  if (!fs.existsSync(cs)) { log('[pin] 缺 tools/zorder_above_src.cs'); zAboveExeReady = null; return null; }
  if (fs.existsSync(exe) && fs.statSync(exe).mtimeMs >= fs.statSync(cs).mtimeMs) { zAboveExeReady = exe; return exe; }
  if (!fs.existsSync(CSC)) { log('[pin] 没有 csc，无法编译 zorder_above.exe'); zAboveExeReady = null; return null; }
  try {
    const r = require('child_process').spawnSync(CSC,
      ['/nologo', '/target:exe', '/optimize+', '/out:' + exe, cs], { windowsHide: true, encoding: 'utf8' });
    if (r.status === 0 && fs.existsSync(exe)) { log('[pin] 已编译 zorder_above.exe'); zAboveExeReady = exe; return exe; }
    log('[pin] 编译失败 ' + String(r.stderr || r.stdout || '').slice(0, 200));
  } catch (e) { log('[pin] 编译异常 ' + e.message); }
  zAboveExeReady = null;
  return null;
}

/* 把自身排到目标窗口上一层；节流 250ms，跟随拍次重复调用不会每拍 spawn */
function repinAbove(force) {
  if (!pinOverride || !win || win.isDestroyed()) return;
  const now = Date.now();
  if (!force && pinOverride.lastRepin && now - pinOverride.lastRepin < 250) return;
  const exe = ensureZAboveExe();
  if (!exe) return;
  pinOverride.lastRepin = now;
  let p;
  try {
    p = spawn(exe, [hwndString(), pinOverride.hwnd], { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (e) { log('[pin] spawn 失败 ' + e.message); return; }
  p.stdout.setEncoding('utf8');
  p.stderr.setEncoding('utf8');
  let out = '';
  p.stdout.on('data', (d) => { out += d; });
  p.stderr.on('data', (d) => { out += d; });
  p.on('error', (e) => log('[pin] error ' + e.message));
  p.on('close', (code) => { if (code !== 0) log('[pin] repin exit ' + code + ' ' + out.trim()); });
}

/* 按覆盖状态落置顶：覆盖中 → 摘顶并排到目标上一层；否则按设置 */
function applyPin() {
  if (!win || win.isDestroyed()) return;
  if (pinOverride) {
    win.setAlwaysOnTop(false);
    repinAbove(true);
  } else {
    win.setAlwaysOnTop(!!settings.alwaysOnTop, 'screen-saver');
  }
}

ipcMain.handle('pin-attach', (_e, m) => {
  if (!win || win.isDestroyed()) return { ok: false, error: 'no window' };
  const hwnd = m && m.hwnd != null ? String(m.hwnd) : null;
  if (!hwnd) return { ok: false, error: 'no hwnd' };
  const changed = !pinOverride || pinOverride.hwnd !== hwnd;
  pinOverride = { hwnd, lastRepin: 0 };
  applyPin();
  log('[pin] attach hwnd=' + hwnd + (changed ? '' : ' (same)'));
  return { ok: true, hwnd };
});

ipcMain.handle('pin-detach', () => {
  if (pinOverride) log('[pin] detach hwnd=' + pinOverride.hwnd);
  pinOverride = null;
  applyPin();
  return { ok: true };
});

/* ---------------- 渲染进程 RPC ---------------- */
function callRenderer(cmd, timeout = 15000) {
  return new Promise((resolve) => {
    if (!win || win.isDestroyed()) return resolve({ ok: false, error: 'renderer not ready' });
    const id = 'r' + (++reqSeq);
    const timer = setTimeout(() => { pending.delete(id); resolve({ ok: false, error: 'timeout' }); }, timeout);
    pending.set(id, (msg) => { clearTimeout(timer); pending.delete(id); resolve(msg); });
    win.webContents.send('bridge-cmd', { ...cmd, id });
  });
}

ipcMain.on('bridge-reply', (_e, msg) => {
  const cb = pending.get(msg.id);
  if (cb) cb(msg);
});

/* ---------------- 光标轮询（不依赖转发事件） ---------------- */
/* 用 forward:true 转发 mousemove 在部分 Windows 版本/组合下失效，
 * 所以改由主进程 30Hz 读全局光标位置，交给渲染进程做像素判定。
 * 渲染进程回 hover-hit，主进程据此切换穿透。 */
let hoverTimer = null;
let lastCapture = null;
let simPoint = null;   // {x, y, until} 调试用：短时间假装光标在窗口内的某个点

let lastSwitchAt = 0;
function setCapture(capture) {
  if (!win || win.isDestroyed()) return;
  if (capture === lastCapture) return;
  // 最小驻留 150ms：命中判定在模型边缘抖动时，避免窗口反复改鼠标穿透状态（会连带重绘抖动）
  const now = Date.now();
  if (now - lastSwitchAt < 150) return;
  lastSwitchAt = now;
  lastCapture = capture;
  win.setIgnoreMouseEvents(!capture);
  log('[capture] ' + (capture ? 'CLICKABLE' : 'pass-through'));
}

let lastPoll = null;
let lastInside = false;
let lastInsideLog = 0;

function startHoverPoll() {
  if (hoverTimer) clearInterval(hoverTimer);
  hoverTimer = setInterval(() => {
    if (!win || win.isDestroyed()) return;
    let p, b;
    try { p = screen.getCursorScreenPoint(); b = win.getBounds(); } catch (_) { return; }
    if (simPoint && Date.now() < simPoint.until) {
      win.webContents.send('hover-point', { x: simPoint.x, y: simPoint.y, inside: true });
      return;
    }
    const inside = p.x >= b.x && p.x < b.x + b.width && p.y >= b.y && p.y < b.y + b.height;
    lastPoll = { cursor: p, bounds: b, inside };
    if (inside !== lastInside && Date.now() - lastInsideLog > 500) {
      lastInside = inside; lastInsideLog = Date.now();
      log('[hover] ' + (inside ? 'enter ' : 'leave ') + (p.x - b.x) + ',' + (p.y - b.y));
    }
    win.webContents.send('hover-point', { x: p.x - b.x, y: p.y - b.y, inside });
  }, 33);
}

ipcMain.on('hover-hit', (_e, capture) => setCapture(!!capture));

ipcMain.on('set-ignore-mouse', (_e, ignore) => {
  if (!win) return;
  lastCapture = !ignore;
  win.setIgnoreMouseEvents(!!ignore);
});

ipcMain.handle('get-config', () => ({ model: modelPath(), scale: settings.scale }));
ipcMain.handle('get-settings', () => settings);
ipcMain.handle('save-settings', (_e, s) => {
  settings = writeSettings(s);
  applyPin();   // 附着覆盖期间保持摘顶，脱离后再按设置恢复
  return settings;
});
ipcMain.on('reload-app', () => { if (win) win.reload(); });
ipcMain.on('quit-app', () => app.quit());

/* ---------------- 模型库：浏览目录 → 递归扫 .vrm → 点击切换 ---------------- */
const samePath = (a, b) => {
  try { return path.resolve(a).toLowerCase() === path.resolve(b).toLowerCase(); }
  catch (_) { return false; }
};

function scanVrm(dir, depth = 0, out = []) {
  if (depth > 3 || out.length >= 500) return out;
  let ents = [];
  try { ents = fs.readdirSync(dir, { withFileTypes: true }); } catch (_) { return out; }
  for (const e of ents) {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (!e.name.startsWith('.') && e.name !== 'node_modules') scanVrm(full, depth + 1, out);
    } else if (e.name.toLowerCase().endsWith('.vrm')) {
      let size = 0;
      try { size = fs.statSync(full).size; } catch (_) {}
      out.push({
        path: full,
        name: path.basename(e.name, path.extname(e.name)),
        dir: path.dirname(full),
        size,
        current: samePath(full, modelPath())
      });
    }
  }
  return out;
}

function scanResult(dir) {
  const items = scanVrm(dir).sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'));
  return { ok: true, dir, current: modelPath(), items };
}

function defaultModelDir() {
  const saved = String(settings.modelDir || '').trim().replace(/^["'“”\s]+/, '').replace(/["'“”\s]+$/, '');
  if (saved && fs.existsSync(saved)) return saved;
  const cur = modelPath();
  if (cur && fs.existsSync(cur)) return path.dirname(cur);
  const home = app.getPath('home');
  for (const guess of [path.join(home, 'Downloads'), path.join(home, 'Pictures')]) {
    if (fs.existsSync(guess)) return guess;
  }
  return home;
}

ipcMain.handle('model-lib-scan', (_e, dir) => {
  const d = String(dir || '').trim() || defaultModelDir();
  if (!d || !fs.existsSync(d)) return { ok: false, error: '目录不存在', dir: d, items: [] };
  settings.modelDir = d;
  writeSettings(settings);
  return scanResult(d);
});

ipcMain.handle('model-lib-pick', async () => {
  const r = await dialog.showOpenDialog(win, {
    title: '选择模型文件夹',
    defaultPath: defaultModelDir(),
    properties: ['openDirectory']
  });
  if (r.canceled || !r.filePaths || !r.filePaths[0]) return { ok: false, canceled: true };
  const d = r.filePaths[0];
  settings.modelDir = d;
  writeSettings(settings);
  log('[model-lib] dir =', d);
  return scanResult(d);
});

ipcMain.handle('model-set', (_e, p) => {
  const f = String(p || '').trim();
  if (!f) return { ok: false, error: '路径为空' };
  if (!f.toLowerCase().endsWith('.vrm')) return { ok: false, error: '不是 .vrm 文件' };
  if (!fs.existsSync(f)) return { ok: false, error: '文件不存在' };
  settings.model = f;
  writeSettings(settings);
  log('[model] switch ->', f);
  return { ok: true, model: f };
});

/* ---------------- 动画库目录选择 ----------------
 * kind: 'bvh' → settings.animDir（帧数据 json），'vrma' → settings.vrmaDir（.vrma），
 *       'mpl' → settings.mplDir（MPL 语义脚本，默认在用户数据目录里）
 * 选完立刻把新目录的清单返回去，渲染进程不用再请求一次。 */
const ANIM_KINDS = {
  bvh: { key: 'animDir', title: '选择 BVH 帧数据文件夹（.json）', list: () => listAnims() },
  vrma: { key: 'vrmaDir', title: '选择 VRMA 动画文件夹（.vrma）', list: () => listVrma() },
  mpl: { key: 'mplDir', title: '选择 MPL 脚本文件夹（.mpl）', list: () => listMpl() },
};

function animDirKey(kind) {
  return (ANIM_KINDS[kind] || ANIM_KINDS.bvh).key;
}

function animDirNow(kind) {
  if (kind === 'vrma') return vrmaDir();
  if (kind === 'mpl') return mplDir();
  return animDir();
}

ipcMain.handle('anim-lib-pick', async (_e, kind) => {
  const k = ANIM_KINDS[kind] ? kind : 'bvh';
  const kd = ANIM_KINDS[k];
  let start = animDirNow(k);
  if (!start || !fs.existsSync(start)) start = app.getPath('home');
  const r = await dialog.showOpenDialog(win, {
    title: kd.title,
    defaultPath: start,
    properties: ['openDirectory']
  });
  if (r.canceled || !r.filePaths || !r.filePaths[0]) return { ok: false, canceled: true };
  const d = r.filePaths[0];
  settings[kd.key] = d;
  writeSettings(settings);
  log('[anim-lib]', k, 'dir =', d);
  return Object.assign({ ok: true, kind: k, items: [] }, kd.list());
});

/* ---------------- 用户数据：查看位置 / 打开目录 / 迁移 ----------------
 * 迁移 = 把 settings.json 与 mpl/*.mpl 复制到新目录 + 把新目录写进 config.json.userRoot，
 * 下次启动生效。Chromium 的 userdata（缓存）不搬：正在运行时里面全是锁文件，搬过去大概率半残，
 * 新目录首次启动会自己重建。旧目录原样保留，确认无误后自己删。 */
ipcMain.handle('userdata-info', () => {
  let mplCount = 0;
  try { mplCount = fs.readdirSync(mplDir()).filter((f) => /\.mpl$/i.test(f)).length; } catch (_) {}
  return { root: USER_ROOT, mpl: mplDir(), mplCount, settings: SETTINGS_PATH, log: LOG_PATH };
});

ipcMain.handle('userdata-open', async () => {
  try {
    const r = await shell.openPath(USER_ROOT);
    return r ? { ok: false, error: r } : { ok: true, root: USER_ROOT };
  } catch (e) { return { ok: false, error: String(e.message || e) }; }
});

ipcMain.handle('userdata-migrate', async () => {
  const r = await dialog.showOpenDialog(win, {
    title: '选择新的用户数据目录',
    defaultPath: USER_ROOT,
    properties: ['openDirectory', 'createDirectory'],
  });
  if (r.canceled || !r.filePaths || !r.filePaths[0]) return { ok: false, canceled: true };
  const dst = path.resolve(r.filePaths[0]);
  if (dst === USER_ROOT) return { ok: false, error: '这就是当前目录，没有需要迁移的' };

  let mplCount = 0;
  try {
    fs.mkdirSync(path.join(dst, 'mpl'), { recursive: true });
    fs.mkdirSync(path.join(dst, 'userdata'), { recursive: true });
    if (fs.existsSync(SETTINGS_PATH)) fs.copyFileSync(SETTINGS_PATH, path.join(dst, 'settings.json'));

    let files = [];
    try { files = fs.readdirSync(mplDir()).filter((f) => /\.mpl$/i.test(f)); } catch (_) {}
    for (const f of files) {
      const to = path.join(dst, 'mpl', f);
      if (fs.existsSync(to)) continue;              // 目标已有同名脚本就不覆盖
      fs.copyFileSync(path.join(mplDir(), f), to);
      mplCount++;
    }

    const cfg = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    cfg.userRoot = dst;
    fs.writeFileSync(configPath, JSON.stringify(cfg, null, 2));
  } catch (e) {
    log('[userdata] migrate failed ' + e.message);
    return { ok: false, error: String(e.message || e) };
  }
  log('[userdata] migrate ->', dst, 'mpl:', mplCount);
  return { ok: true, root: dst, from: USER_ROOT, mpl: mplCount, restart: true };
});

ipcMain.on('drag-window', (_e, { dx, dy }) => {
  if (!win) return;
  const [x, y] = win.getPosition();
  const nx = x + Math.round(dx), ny = y + Math.round(dy);
  win.setPosition(nx, ny);
  notePos(nx, ny);
});

/* ---------------- 桌面漫步：主进程只做执行器 ----------------
 * 位移由渲染进程按「世界距离 × 每米像素」算好，这里只写绝对坐标。
 * 不用 setInterval 自己走，避免和动画时钟脱节（那正是脚步打滑的根因）。
 */
let walkSession = null;

function walkBegin(dir, meters) {
  if (!win || win.isDestroyed()) return { ok: false, error: 'no window' };
  const b = win.getBounds();
  const area = screen.getDisplayMatching(b).workArea;
  walkSession = { dir: Number(dir) < 0 ? -1 : 1, meters: Math.max(0.05, Number(meters) || 0.6) };
  return {
    ok: true,
    startX: b.x,
    y: b.y,
    minX: area.x,
    maxX: area.x + area.width - b.width,
    meters: walkSession.meters
  };
}

ipcMain.handle('walk-begin', (_e, o) => walkBegin(o && o.dir, o && o.meters));
let lastMoveAt = 0;
ipcMain.on('walk-move', (_e, x) => {
  if (!win || win.isDestroyed() || !walkSession) return;
  // 限到 ~30Hz：透明窗口每秒 60 次 SetWindowPos 会让 DWM 合成落后，出现旧位置残影
  const now = Date.now();
  if (now - lastMoveAt < 30) return;
  lastMoveAt = now;
  const [cx, cy] = win.getPosition();
  const nx = Math.round(Number(x));
  if (!Number.isFinite(nx) || nx === cx) return;
  win.setPosition(nx, cy);
});
ipcMain.handle('walk-stop', () => { walkSession = null; return { ok: true }; });
ipcMain.handle('window-bounds', () => {
  if (!win || win.isDestroyed()) return null;
  const b = win.getBounds();
  const area = screen.getDisplayMatching(b).workArea;
  return { bounds: b, workArea: area };
});
/* 弹出菜单用：拿「当前」窗口矩形（带位置缓存，走动时不会拿到旧值）+ 所在屏幕工作区。
 * 窗口被走到屏幕边上时会有半截露在屏幕外，渲染进程要靠这两个矩形把菜单夹在真正看得见的地方。 */
ipcMain.handle('ui-bounds', () => {
  if (!win || win.isDestroyed()) return null;
  const b = curBounds();
  const area = screen.getDisplayMatching(b).workArea;
  return { win: b, area };
});

/* ---------------- 窗口矩形扫描（坐窗口用） ----------------
 * Electron 没有 EnumWindows，用一个常驻子进程只读枚举顶层窗口矩形、JSON-lines 打回来。
 * 首选 tools/winscan.exe（C# 独立进程，实测 30ms 一拍稳定 32 行/秒）；
 * 没有 csc 编译不了时退回 tools/win_rects.ps1（PowerShell 宿主会把 stdout 缓冲成 ~9 行/秒，只能凑合）。
 * 失败就当作「不支持坐窗口」，不影响别的功能。
 */
let rectProc = null;
let rectCache = { t: 0, wins: [] };
let rectBuf = '';
let rectRestartAt = 0;
let rectLagAt = 0;
let rectRate = 40;                      // 当前枚举间隔（ms）：40 平时 / 10 藏身跟随时

/* 藏身期间才需要 100Hz 的窗口位置；平时 40ms 足够，别一直烧 CPU */
function setScanRate(ms) {
  rectRate = ms;
  if (!rectProc || !rectProc.stdin || rectProc.stdin.destroyed) return;
  try { rectProc.stdin.write(String(ms) + '\n'); } catch (_) {}
}
let rectStartAt = 0;
let rectExeReady = null;   // null=未检查 true=可用 false=退回 ps1

const CSC = 'C:\\Windows\\Microsoft.NET\\Framework64\\v4.0.30319\\csc.exe';

function ensureWinScanExe() {
  const cs = path.join(ROOT, 'tools', 'winscan_src.cs');
  const exe = path.join(ROOT, 'tools', 'winscan.exe');
  if (!fs.existsSync(cs)) return null;
  // 源码比 exe 新（改过过滤条件）就重编；没有 csc 就退回脚本
  if (fs.existsSync(exe) && fs.statSync(exe).mtimeMs >= fs.statSync(cs).mtimeMs) return exe;
  if (!fs.existsSync(CSC)) { log('[rects] 没有 csc，退回 win_rects.ps1（节拍会掉到 ~9 行/秒）'); return null; }
  try {
    const r = require('child_process').spawnSync(CSC,
      ['/nologo', '/target:exe', '/optimize+', '/out:' + exe, cs], { windowsHide: true, encoding: 'utf8' });
    if (r.status === 0 && fs.existsSync(exe)) { log('[rects] 已编译 winscan.exe'); return exe; }
    log('[rects] csc 编译失败 ' + String(r.stderr || r.stdout || '').slice(0, 200));
  } catch (e) { log('[rects] csc 调用失败 ' + e.message); }
  return null;
}

function startRectScan() {
  if (rectProc) return;
  if (rectExeReady === null) rectExeReady = ensureWinScanExe();
  const exe = rectExeReady;
  const script = path.join(ROOT, 'tools', 'win_rects.ps1');
  let cmd, args;
  if (exe) {
    cmd = exe;
    args = ['40', String(process.pid)];   // 平时 40ms；藏身时由 setScanRate() 提到 10ms
  } else if (fs.existsSync(script)) {
    cmd = 'powershell.exe';
    args = ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script, '-IntervalMs', '30', '-ExcludePid', String(process.pid)];
  } else { log('[rects] script missing'); return; }
  try {
    rectProc = spawn(cmd, args, { windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
    try { rectProc.stdin.write(String(rectRate) + '\n'); } catch (_) {}
  } catch (e) {
    log('[rects] spawn failed ' + e.message);
    rectProc = null;
    return;
  }
  rectStartAt = Date.now();
  rectProc.stdout.setEncoding('utf8');
  rectProc.stdout.on('data', (d) => {
    rectBuf += d;
    let i;
    while ((i = rectBuf.indexOf('\n')) >= 0) {
      const line = rectBuf.slice(0, i).trim();
      rectBuf = rectBuf.slice(i + 1);
      if (!line) continue;
      try {
        const j = JSON.parse(line);
        if (Array.isArray(j.wins)) {
          rectCache = j;
          if (Date.now() - rectLagAt > 1500) {   // 只用来量化「扫描→到手」的延迟
            rectLagAt = Date.now();
            log('[rects] lag=' + (Date.now() - j.t) + 'ms n=' + j.wins.length);
          }
          // 主动推给渲染进程：拉取模式每帧最多多等 70ms，跟手全靠这条推送
          if (win && !win.isDestroyed()) win.webContents.send('win-rects', rectCache);
          applyPeekFollow();     // 藏身跟随直接在主进程做，少走一趟渲染进程（省 20~40ms）
        }
      } catch (_) {}
    }
  });
  rectProc.stderr.on('data', (d) => {
    const s = String(d).trim();
    if (s) log('[rects] ' + s.slice(0, 200));
  });
  rectProc.on('exit', (code) => {
    log('[rects] exit ' + code);
    if (Date.now() - rectStartAt < 2500 && code !== 0) {
      log(exe
        ? '[rects] winscan.exe 立即退出，下次改为退回 PowerShell 版'
        : '[rects] 脚本立即退出：优先怀疑 tools/win_rects.ps1 少了 UTF-8 BOM（Windows PowerShell 5.1 会按 GBK 解析中文注释并报语法错）');
      if (exe) rectExeReady = false;
    }
    rectProc = null;
    rectCache = { t: 0, wins: [] };
    rectRestartAt = Date.now() + 3000;   // 脚本改坏时别疯狂重启
  });
  rectProc.on('error', (e) => { log('[rects] ' + e.message); rectProc = null; });
}

function stopRectScan() {
  if (!rectProc) return;
  try { rectProc.kill(); } catch (_) {}
  rectProc = null;
}

/* ---------------- 藏身跟随（主进程直跟） ----------------
 * 渲染进程只在裁剪那一刻把「窗口相对目标边线的固定位移」交给主进程，
 * 之后每一拍矩形一到，主进程自己 setPosition —— 不再等渲染帧 + IPC 往返。
 * 位移是绝对量（边线 + 固定偏移），所以不做插值，跟得死紧也不会累积误差。 */
let peekFollow = null;
let followLogAt = 0;

function applyPeekFollow() {
  if (!peekFollow || !win || win.isDestroyed()) return;
  const r = (rectCache.wins || []).find((w) => String(w.id) === peekFollow.hwnd);
  if (!r) return;
  const ax = peekFollow.side > 0 ? r.x + r.w : r.x;
  const nx = Math.round(ax + peekFollow.offX);
  const ny = Math.round(r.y + peekFollow.offY);
  if (!Number.isFinite(nx) || !Number.isFinite(ny)) return;   // offX/offY 没量好就别动窗口
  const b = curBounds();
  if (Date.now() - followLogAt > 2000) {
    followLogAt = Date.now();
    log('[follow] ax=' + Math.round(ax) + ' off=' + peekFollow.offX + ',' + peekFollow.offY +
        ' → ' + nx + ',' + ny + ' was ' + b.x + ',' + b.y);
  }
  if (Math.abs(nx - b.x) < 1 && Math.abs(ny - b.y) < 1) return;
  win.setPosition(nx, ny);
  notePos(nx, ny);
  repinAbove();   // 藏身跟随：目标窗口挪动后顺带保底仍压在它上一层（内部节流）
}

ipcMain.handle('peek-follow', (_e, m) => {
  if (!m || m.off === true) { peekFollow = null; setScanRate(40); return { ok: true, off: true }; }
  const hwnd = m.hwnd != null ? String(m.hwnd) : null;
  if (!hwnd) { peekFollow = null; setScanRate(40); return { ok: false, error: 'no hwnd' }; }
  setScanRate(10);
  peekFollow = {
    hwnd,
    side: Number(m.side) < 0 ? -1 : 1,
    offX: Math.round(Number(m.offX) || 0),
    offY: Math.round(Number(m.offY) || 0)
  };
  applyPeekFollow();
  return { ok: true, peekFollow };
});

ipcMain.handle('win-rects', () => ({ t: rectCache.t, wins: rectCache.wins || [] }));

/* ---------------- 窗口形状（SetWindowRgn） ----------------
 * 躲窗口后面时把窗口裁成「露出来那一条」：
 *   形状外的部分不绘制（被窗口挡住的部分真的没了），也不接收鼠标（点击落到下面那个窗口上）；
 *   形状内的部分照常响应，所以露出来的头/手还能点、还能拖。
 *
 * 只算一次：进入藏身姿态那一刻，用当时的 getBounds() 把「目标窗口边缘在窗口里的位置」
 * 换算成局部区域定下来。之后我们整个窗口跟着目标窗口平移（左右+上下），
 * 两者的相对位置不变 → 局部裁剪区天然一直对齐，不需要也不应该再重算
 * （重算就成了「追着窗口算」，一追就会抖、就会差几像素）。
 * 只有姿态变了（窗口相对目标挪了内缩量）或目标窗口改了尺寸，才重算一次。
 * 传 {} 或 cut=null = 恢复整窗。 */
let shapeCut = null;
let shapeSide = -1;            // -1 贴目标窗口左边缘（留左边），+1 贴右边缘（留右边）
let shapeSlack = 8;
let shapeLastRects = null;
let shapeLastApplied = null;

/* Electron 没有 setShape/setWindowRgn，只能自己调 Win32。
 * tools/rgn.exe 就是一层 SetWindowRgn 包装（启动时按源码时间戳自动编译）。 */
let rgnExeReady = undefined;

function ensureRgnExe() {
  if (rgnExeReady !== undefined) return rgnExeReady;
  const cs = path.join(ROOT, 'tools', 'rgn_src.cs');
  const exe = path.join(ROOT, 'tools', 'rgn.exe');
  if (!fs.existsSync(cs)) { log('[shape] 缺 tools/rgn_src.cs'); rgnExeReady = null; return null; }
  if (fs.existsSync(exe) && fs.statSync(exe).mtimeMs >= fs.statSync(cs).mtimeMs) { rgnExeReady = exe; return exe; }
  if (!fs.existsSync(CSC)) { log('[shape] 没有 csc，无法编译 rgn.exe'); rgnExeReady = null; return null; }
  try {
    const r = require('child_process').spawnSync(CSC,
      ['/nologo', '/target:exe', '/optimize+', '/out:' + exe, cs], { windowsHide: true, encoding: 'utf8' });
    if (r.status === 0 && fs.existsSync(exe)) { log('[shape] 已编译 rgn.exe'); rgnExeReady = exe; return exe; }
    log('[shape] 编译 rgn.exe 失败 ' + String(r.stderr || r.stdout || '').slice(0, 200));
  } catch (e) { log('[shape] 编译 rgn.exe 异常 ' + e.message); }
  rgnExeReady = null;
  return null;
}

function hwndString() {
  const h = win.getNativeWindowHandle();
  return h.length >= 8 ? h.readBigUInt64LE(0).toString() : String(h.readUInt32LE(0));
}

/* 千万不要 spawnSync：rgn.exe 里的 SetWindowRgn/RedrawWindow 都是同步发给
 * 「拥有这个窗口的线程」= Electron 主线程的消息，主线程要是正卡在 spawnSync 等它，
 * 两边就是互等死锁（表现就是 exit null、超时被 kill）。所以一律异步 spawn。 */
let rgnBusy = false;
let rgnPending = null;
let shapeBot = null;      // 模型最下沿（窗口内局部 y），null = 不知道

/* ---------------- 窗口位置缓存 ----------------
 * win.setPosition 是「投递给 UI 线程」的，紧接着调 getBounds() 往往还拿到旧值
 * （实测：刚挪到 y=351，getBounds 还是 269）。裁剪区是按 bounds 算的，
 * 拿到旧值整条横线就会偏几十像素。所以命令过的 250ms 内以命令值为准。 */
let posCache = null;
let posAt = 0;

function notePos(x, y) {
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;   // 脏值不许进缓存，否则整条链都被污染
  posCache = { x: Math.round(x), y: Math.round(y) };
  posAt = Date.now();
}

function curBounds() {
  const b = win.getBounds();
  if (posCache && Number.isFinite(posCache.x) && Number.isFinite(posCache.y) && Date.now() - posAt < 250) {
    return Object.assign({}, b, { x: posCache.x, y: posCache.y });
  }
  posCache = { x: b.x, y: b.y };
  posAt = 0;
  return b;
}

function applyRegion(rects) {
  const exe = ensureRgnExe();
  if (!exe) { log('[shape] rgn.exe 不可用'); return; }
  const b = win.getBounds();
  let sf = 1;
  try { sf = screen.getDisplayMatching(b).scaleFactor || 1; } catch (_) {}
  const full = rects.length === 1 && rects[0].x <= 0 && rects[0].y <= 0 &&
    rects[0].width >= b.width - 1 && rects[0].height >= b.height - 1;
  const args = [hwndString()];
  if (full) args.push('reset');
  else {
    for (const r of rects) {
      args.push([
        Math.round(r.x * sf), Math.round(r.y * sf),
        Math.round(r.width * sf), Math.round(r.height * sf)
      ].join(','));
    }
  }
  // 串行化：一次只飞一个，期间来的只留最后一次
  if (rgnBusy) { rgnPending = args; return; }
  rgnBusy = true;
  runRgn(exe, args);
}

function runRgn(exe, args) {
  let out = '';
  let p;
  try {
    p = spawn(exe, args, { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (e) {
    rgnBusy = false;
    log('[shape] spawn 失败 ' + e.message);
    return;
  }
  p.stdout.setEncoding('utf8');
  p.stderr.setEncoding('utf8');
  p.stdout.on('data', (d) => { out += d; });
  p.stderr.on('data', (d) => { out += d; });
  const done = (why) => {
    if (why) log('[shape] 失败 ' + why + ' ' + out.trim());
    rgnBusy = false;
    if (rgnPending) { const nx = rgnPending; rgnPending = null; applyRegionArgs(exe, nx); }
  };
  p.on('error', (e) => done(e.message));
  p.on('close', (code) => {
    if (code === 0) { shapeLastApplied = args; done(null); }
    else done('exit ' + code + ' ' + out.trim());
  });
}

function applyRegionArgs(exe, args) {
  rgnBusy = true;
  runRgn(exe, args);
}

function applyShapeNow() {
  if (!win || win.isDestroyed()) return null;
  const b = curBounds();   // 不能用 getBounds：刚 setPosition 时会拿到旧值，横线整条偏掉
  const W = b.width, H = b.height;
  let rects = null;
  const cut = shapeCut;
  if (cut && cut.w > 0 && cut.h > 0) {
    const sl = Math.max(0, Math.round(shapeSlack));
    const cl = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    // 目标窗口在我的窗口坐标里的左右/下三条边
    const l = cl(Math.round(cut.x - b.x), 0, W);
    const r = cl(Math.round(cut.x + cut.w - b.x), 0, W);
    const bo = cl(Math.round(cut.y + cut.h - b.y), 0, H);
    rects = [];
    // 1) 竖带：藏在左边线/右边线外侧的那一条（整窗高，绝不在身体中间横切）
    if (shapeSide < 0) {
      rects.push({ x: 0, y: 0, width: Math.max(1, Math.min(l + sl, W)), height: H });
    } else {
      const x = Math.max(0, Math.min(r - sl, W - 1));
      rects.push({ x, y: 0, width: W - x, height: H });
    }
    // 2) 第二条裁剪线：只在「模型真的垂到目标窗口下边缘以下」时才加 ——
    //    bot 是模型最下沿（窗口内局部坐标）。人整个在窗口上方时加横线纯属多余，
    //    还会把身子横切一刀；没给 bot（老调用/诊断）同样按「不加」处理。
    const bot = shapeBot == null ? null : Math.round(shapeBot);
    if (r - l > 0 && bo < H && bot != null && bot > bo + 2) {
      rects.push({ x: l, y: bo, width: r - l, height: H - bo });
    }
  }
  if (!rects || !rects.length) rects = [{ x: 0, y: 0, width: W, height: H }];
  shapeLastRects = rects;
  let applied = null;
  applyRegion(rects);           // 异步：绝不能在主线程等它
  return rects;
}

ipcMain.handle('shape', (_e, m) => {
  if (!win || win.isDestroyed()) return { ok: false, error: 'no window' };
  shapeCut = m && m.cut ? {
    x: Number(m.cut.x) || 0,
    y: Number(m.cut.y) || 0,
    w: Math.max(0, Number(m.cut.w) || 0),
    h: Math.max(0, Number(m.cut.h) || 0)
  } : null;
  if (m && Number.isFinite(Number(m.slack))) shapeSlack = Math.max(0, Number(m.slack));
  if (m && Number.isFinite(Number(m.side))) shapeSide = Number(m.side) < 0 ? -1 : 1;
  // 模型最下沿（窗口内局部坐标）：有没有、多少，决定要不要加那条水平裁剪线
  shapeBot = m && Number.isFinite(Number(m.bot)) ? Number(m.bot) : null;
  if (!shapeCut) { shapeLastRects = null; shapeBot = null; }
  const rects = applyShapeNow();
  if (rects) {
    log('[shape] ' + (shapeCut
      ? 'side=' + shapeSide + ' cut=' + [Math.round(shapeCut.x), Math.round(shapeCut.y), Math.round(shapeCut.w), Math.round(shapeCut.h)].join(',') + ' bot=' + shapeBot
      : 'reset') + ' → ' + rects.map((q) => [q.x, q.y, q.width, q.height].join(',')).join(' | '));
  }
  return { ok: true, rects, bounds: curBounds(), cut: shapeCut };
});

/* 吸附定位：把窗口缓动到目标坐标（对应原版 snapSmoothingTime = 0.12s） */
let seatTimer = null;
ipcMain.handle('seat-move', (_e, o) => {
  if (!win || win.isDestroyed()) return { ok: false, error: 'no window' };
  const b0 = curBounds();
  // x 传 null = 「横向原地不动」，只挪纵向（藏身落位时用，避免拿旧 x 把窗口拽回去）
  const keepX = !o || o.x == null || o.x === '';
  const x = keepX ? b0.x : Math.round(Number(o && o.x));
  const y = Math.round(Number(o && o.y));
  if (!Number.isFinite(x) || !Number.isFinite(y)) return { ok: false, error: 'bad target' };
  const ms = Math.max(0, Math.min(800, Number(o && o.ms) || 0));
  if (seatTimer) { clearInterval(seatTimer); seatTimer = null; }
  const b = curBounds();
  if (ms === 0) { win.setPosition(x, y); notePos(x, y); repinAbove(); return { ok: true, to: { x, y }, bounds: curBounds() }; }
  const t0 = Date.now();
  const step = () => {
    if (!win || win.isDestroyed()) { clearInterval(seatTimer); seatTimer = null; return; }
    const k = Math.min(1, (Date.now() - t0) / ms);
    const e = 1 - Math.pow(1 - k, 3);
    const nx = Math.round(b.x + (x - b.x) * e), ny = Math.round(b.y + (y - b.y) * e);
    if (!Number.isFinite(nx) || !Number.isFinite(ny)) { clearInterval(seatTimer); seatTimer = null; return; }
    win.setPosition(nx, ny);
    notePos(nx, ny);
    if (k >= 1) { repinAbove(); clearInterval(seatTimer); seatTimer = null; }
  };
  seatTimer = setInterval(step, 16);
  step();
  return { ok: true, to: { x, y }, ms, bounds: curBounds() };
});

/* ---------------- 桥：WebSocket + 裸 TCP（JSON-lines） ---------------- */
async function handle(cmd) {
  const name = cmd.cmd || cmd.type;
  const id = cmd.id != null ? cmd.id : null;
  const wrap = (ok, result, error) => ({ id, ok, ...(ok ? { result } : { error }) });

  switch (name) {
    case 'ping':
      return wrap(true, { pong: true, t: Date.now() });
    case 'sys.info': {
      const info = await callRenderer({ cmd: 'sys.info' });
      return wrap(info.ok, info.result || { model: path.basename(config.model), engine: 'three.js' }, info.error);
    }
    case 'bone.list':
    case 'bone.rest':
    case 'state.get':
    case 'trace.start':
    case 'trace.get':
    case 'start_stream':
    case 'append_frames':
    case 'stop_stream':
    case 'expression.set':
    case 'expression.list':
    case 'speak':
    case 'say':
    case 'action.play':
    case 'action.list':
    case 'setting.get':
    case 'setting.set':
    case 'hit.probe':
    case 'life.enable':
    case 'walk.enable':
    case 'walk.now':
    case 'region.list':
    case 'view.get':
    case 'view.reset':
    case 'view.set':
    case 'touch.sim':
    case 'bone.sample':
    case 'anim.list':
    case 'anim.play':
    case 'anim.stop':
    case 'seat.state':
    case 'seat.try':
    case 'seat.stand':
    case 'seat.lift':
    case 'peek.toggle':
    case 'peek.force':
    case 'peek.stop': {
      const r = await callRenderer(cmd);
      return wrap(r.ok, r.result, r.error);
    }
    case 'window.move': {
      if (!win || win.isDestroyed()) return wrap(false, null, 'no window');
      const x = Math.round(Number(cmd.x)), y = Math.round(Number(cmd.y));
      if (!Number.isFinite(x) || !Number.isFinite(y)) return wrap(false, null, 'bad x/y');
      win.setPosition(x, y);
      notePos(x, y);
      return wrap(true, { bounds: curBounds() });
    }
    case 'shape.state':
      return wrap(true, {
        rgn: !!rgnExeReady,
        cut: shapeCut, side: shapeSide, slack: shapeSlack,
        rects: shapeLastRects, applied: shapeLastApplied,
        bounds: win && !win.isDestroyed() ? win.getBounds() : null
      });
    case 'shape.apply': {
      // 测试用：直接按给定 cut 裁一次（不带 cut 就用上次的）
      if (cmd.cut) {
        shapeCut = { x: Number(cmd.cut.x) || 0, y: Number(cmd.cut.y) || 0,
          w: Math.max(0, Number(cmd.cut.w) || 0), h: Math.max(0, Number(cmd.cut.h) || 0) };
        shapeSide = Number(cmd.side) < 0 ? -1 : 1;
        shapeSlack = Math.max(0, Number(cmd.slack) || 8);
      }
      const rects = applyShapeNow();
      log('[shape] manual → ' + (rects ? rects.map((q) => [q.x, q.y, q.width, q.height].join(',')).join(' | ') : 'fail'));
      return wrap(!!rects, { rects, bounds: win.getBounds() });
    }
    case 'shape.reset': {
      shapeCut = null;
      shapeLastRects = null;
      const rects = applyShapeNow();
      log('[shape] manual reset');
      return wrap(!!rects, { rects });
    }
    case 'sys.shutdown':
      setTimeout(() => app.quit(), 100);
      return wrap(true, { bye: true });
    // MPL 直传：{ cmd:'mpl.play', mpl:'<源码>', dry?:true, save?:'mpl/x.mpl' }
    // 编译与校验全部交给 tools/nl2mpl.mjs（同一套解析器），这里只负责落盘和转发输出
    case 'mpl.play': {
      const src = String(cmd.mpl || cmd.text || '');
      if (!src.trim()) return wrap(false, null, '缺少 mpl 字段（MPL 源码文本）');
      const root = app.getAppPath();
      const saveTo = cmd.save
        ? (path.isAbsolute(String(cmd.save)) ? String(cmd.save) : path.join(USER_MPL, String(cmd.save)))
        : null;
      const tmp = saveTo || path.join(app.getPath('temp'), 'pet_mpl_' + Date.now() + '.mpl');
      try {
        fs.mkdirSync(path.dirname(tmp), { recursive: true });
        fs.writeFileSync(tmp, src, 'utf8');
      } catch (e) {
        return wrap(false, null, '写临时文件失败: ' + e.message);
      }
      const args = ['tools/nl2mpl.mjs', '--submit', tmp];
      if (!cmd.dry) args.push('--play');
      if (cmd.out !== undefined) { /* 保留字段，暂未使用 */ }
      /* 不再等整段动画播完才回包（那样 4s 的动画就得静默 5s+，客户端会当成断连）。
       * 策略：给子进程 GRACE 毫秒的「早失败窗口」——校验不过会在这段里退出，错误照旧能报；
       * 过了窗口就认为已开始播放，立刻回包，剩下的播放进度只进日志。 */
      const GRACE = 2500;
      return await new Promise((res) => {
        const p = spawn(process.execPath, args, {
          cwd: root,
          env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
        });
        let out = '';
        let replied = false;
        const reply = (ok, result, error) => {
          if (replied) return;
          replied = true;
          res(wrap(ok, result, error));
        };
        p.stdout.on('data', (d) => (out += d));
        p.stderr.on('data', (d) => (out += d));
        p.on('close', (code) => {
          if (!saveTo) { try { fs.unlinkSync(tmp); } catch {} }
          const last = out.trim().split('\n').pop() || '';
          if (!replied) {
            log('[mpl] ' + last);
            reply(code === 0, { ok: code === 0, code, file: saveTo || null, log: out.trim() },
              code === 0 ? undefined : out.trim().slice(-800));
          } else {
            log('[mpl] 后台播放结束 code=' + code + ' ' + last);
            if (code !== 0) log('[mpl] 后台播放失败: ' + out.trim().slice(-800));
          }
        });
        p.on('error', (e) => reply(false, null, '启动 node 失败: ' + e.message));
        setTimeout(() => reply(true, {
          ok: true, playing: true, async: true, pid: p.pid,
          file: saveTo || null,
          note: '已开始播放，不等播完；结果见 pet.log 的 [mpl] 行',
        }), GRACE);
      });
    }
    case 'hover.state':
      return wrap(true, { lastPoll, capture: lastCapture });
    case 'window.bounds': {
      if (!win || win.isDestroyed()) return wrap(false, null, 'no window');
      const b = win.getBounds();
      const area = screen.getDisplayMatching(b).workArea;
      return wrap(true, { bounds: b, workArea: area });
    }
    case 'capture.force': {
      const on = cmd.on !== false;
      lastCapture = null;
      setCapture(on);
      return wrap(true, { capture: lastCapture });
    }
    case 'hover.inject': {
      if (win) win.webContents.send('hover-point', { x: Number(cmd.x), y: Number(cmd.y), inside: true });
      return wrap(true, { injected: true });
    }
    case 'hover.sim': {
      // 调试：让光标轮询在 ms 毫秒内假装停在窗口坐标 (x,y)，用于端到端验证命中链路
      const ms = Math.max(200, Number(cmd.ms || 1500));
      simPoint = { x: Number(cmd.x), y: Number(cmd.y), until: Date.now() + ms };
      return wrap(true, { sim: simPoint });
    }
    default:
      return wrap(false, null, 'unknown cmd: ' + name);
  }
}

function attachSocket(socket, send) {
  let buf = '';
  socket.on('data', (chunk) => {
    buf += chunk.toString('utf8');
    let i;
    while ((i = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, i).trim();
      buf = buf.slice(i + 1);
      if (!line) continue;
      let cmd;
      try { cmd = JSON.parse(line); } catch (e) { send({ ok: false, error: 'bad json' }); continue; }
      handle(cmd).then((r) => send(r)).catch((e) => send({ id: cmd.id, ok: false, error: String(e) }));
    }
  });
}

function startBridge() {
  const wss = new WebSocketServer({ host: '127.0.0.1', port: config.wsPort });
  wss.on('connection', (ws) => {
    ws.on('message', (raw) => {
      let cmd;
      try { cmd = JSON.parse(raw.toString('utf8')); } catch (e) { return ws.send(JSON.stringify({ ok: false, error: 'bad json' })); }
      handle(cmd).then((r) => ws.send(JSON.stringify(r))).catch((e) => ws.send(JSON.stringify({ id: cmd.id, ok: false, error: String(e) })));
    });
  });
  wss.on('error', (e) => log('[ws]', e.message));

  const tcp = net.createServer((socket) => {
    attachSocket(socket, (obj) => { try { socket.write(JSON.stringify(obj) + '\n'); } catch (_) {} });
  });
  tcp.on('error', (e) => log('[tcp]', e.message));
  tcp.listen(config.tcpPort, '127.0.0.1');

  log('[bridge] ws://127.0.0.1:' + config.wsPort + '  tcp://127.0.0.1:' + config.tcpPort);
}

/* ---------------- 启动 ---------------- */


app.whenReady().then(async () => {
  await startStaticServer();
    createWindow();
  startBridge();
  if (settings.windowSit !== false) startRectScan();
  // 枚举器意外退出后自愈（改脚本调试期间最多 3s 一次重启）
  setInterval(() => {
    if (settings.windowSit === false) { stopRectScan(); return; }
    if (!rectProc && Date.now() >= rectRestartAt) startRectScan();
  }, 5000);

  if (process.env.PET_SELFTEST === '1') {
    setTimeout(runSelfTest, 9000);
  }
});

async function runSelfTest() {
  const t = (cmd, extra) => handle(Object.assign({ id: 'st', cmd }, extra));
  const out = [];
  out.push(['sys.info', await t('sys.info')]);
  out.push(['bone.list', (await t('bone.list', { limit: 5 }))]);
  out.push(['expression.list', (await t('expression.list'))]);

  const params = ['head.rotation.y', 'head.rotation.z', 'morph:happy'];
  const values = [];
  for (let i = 0; i <= 20; i++) {
    const a = Math.sin((i / 20) * Math.PI * 2);
    values.push([a * 20, a * 5, Math.abs(a) * 0.5]);
  }
  out.push(['start_stream', await t('start_stream', { stream_data: { interval: 40, params, values, repeat: true, fade_ms: 150 } })]);
  await new Promise((r) => setTimeout(r, 1200));
  out.push(['state.get', await t('state.get')]);
  out.push(['stop_stream', await t('stop_stream')]);

  for (const [name, r] of out) log('[selftest] ' + name + ' -> ' + JSON.stringify(r).slice(0, 600));
  log('[selftest] done');
  setTimeout(() => app.quit(), 500);
}

app.on('window-all-closed', () => app.quit());
app.on('before-quit', () => { stopRectScan(); if (seatTimer) { clearInterval(seatTimer); seatTimer = null; } });



















