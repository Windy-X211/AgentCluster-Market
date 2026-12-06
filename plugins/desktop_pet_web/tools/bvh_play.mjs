// bvh_play.mjs —— 把转换好的 JSON 通过 WebSocket 桥推给桌宠播放
// 桌宠需先启动（默认 ws://127.0.0.1:8765）
//
//   node tools/bvh_play.mjs list                       列出可播放动画
//   node tools/bvh_play.mjs walk_normal                播一遍
//   node tools/bvh_play.mjs dance_short_normal --loop  循环
//   node tools/bvh_play.mjs wave_right_hand_normal --speed 1.5
//   node tools/bvh_play.mjs kick_normal --hold 2       播完保持末帧 2 秒
//
// 播放期间会临时关掉待机生命层与桌面漫步，结束（或 Ctrl+C）后恢复。

import fs from 'node:fs';
import path from 'node:path';
import WebSocket from 'ws';

const argv = process.argv.slice(2);
const flag = (k, d = false) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};
const num = (k, d) => {
  const v = flag(k, null);
  return v === true || v == null ? d : Number(v);
};

const DIR = String(flag('dir', 'E:\\3d-animations\\bvh_stream'));
const URL = String(flag('url', 'ws://127.0.0.1:8765'));
const LOOP = !!flag('loop');
const HOLD = num('hold', 0);        // 播完保持末帧的秒数
const SPEED = num('speed', 1);
const QUIET = !!flag('quiet');
const NO_STOP = !!flag('no-stop');  // 结束后不 stop_stream，保持末帧姿势

const target = argv.find((a) => !a.startsWith('--') && !/^[-\d.]/.test(a));

if (!target || target === 'list') {
  const files = fs.existsSync(DIR) ? fs.readdirSync(DIR).filter((f) => f.endsWith('.json')).sort() : [];
  console.log(`动画目录 ${DIR}`);
  if (!files.length) {
    console.log('（空）先跑 tools/bvh2stream.mjs 转换');
    process.exit(0);
  }
  for (const f of files) {
    try {
      const j = JSON.parse(fs.readFileSync(path.join(DIR, f), 'utf8'));
      console.log(
        '  ' + path.basename(f, '.json').padEnd(28) +
        String((j.duration_ms / 1000).toFixed(1)).padStart(6) + 's  ' +
        String(j.frame_count).padStart(5) + '帧'
      );
    } catch (_) {
      console.log('  ' + f + '  (读取失败)');
    }
  }
  process.exit(0);
}

const name = target.replace(/\.json$/i, '');
const file = path.join(DIR, name + '.json');
if (!fs.existsSync(file)) {
  console.error(`找不到 ${file}`);
  process.exit(1);
}
const clip = JSON.parse(fs.readFileSync(file, 'utf8'));
const interval = Math.max(8, clip.interval_ms / (SPEED || 1));
const durationMs = clip.frame_count * interval;

const ws = new WebSocket(URL);
let seq = 0;
const waiters = new Map();

ws.on('message', (raw) => {
  let msg;
  try { msg = JSON.parse(raw.toString()); } catch (_) { return; }
  const w = waiters.get(msg.id);
  if (w) { waiters.delete(msg.id); w(msg); }
});
ws.on('error', (e) => {
  console.error('连接失败：' + e.message + '\n请先启动桌宠（启动桌宠.bat）');
  process.exit(1);
});

function rpc(cmd, extra = {}, timeout = 15000) {
  return new Promise((resolve) => {
    const id = 'p' + (++seq);
    const t = setTimeout(() => { waiters.delete(id); resolve({ ok: false, error: 'timeout' }); }, timeout);
    waiters.set(id, (m) => { clearTimeout(t); resolve(m); });
    ws.send(JSON.stringify({ id, cmd, ...extra }));
  });
}

let streaming = false;
let lifeBefore = true;
let walkBefore = true;

async function cleanup() {
  if (streaming && !NO_STOP) await rpc('stop_stream');
  await rpc('life.enable', { on: lifeBefore });
  await rpc('walk.enable', { on: walkBefore });
}

ws.on('open', async () => {
  const info = await rpc('sys.info');
  if (!info.ok) { console.error('桌宠未就绪：' + info.error); process.exit(1); }
  if (!info.result.ready) { console.error('模型还没加载完，稍等再试'); process.exit(1); }

  const st = await rpc('state.get');
  // 记下当前开关，播完按原样恢复
  walkBefore = st.result?.settings?.walk !== false;

  await rpc('life.enable', { on: false });
  await rpc('walk.enable', { on: false });

  const params = clip.params;
  const values = clip.values;

  if (!QUIET) {
    console.log(`▶ ${name}  ${clip.frame_count}帧 / ${(durationMs / 1000).toFixed(1)}s  ${params.length / 3} 骨  ${LOOP ? '循环' : '单次'}`);
  }

  // 一次性把帧灌进去（几 MB 的 JSON 桥扛得住），再让渲染端自己插值
  const r = await rpc('start_stream', {
    stream_data: {
      params,
      values,
      interval,
      repeat: LOOP,
      fade_ms: 200
    }
  }, 60000);
  streaming = true;
  if (!r.ok) { console.error('start_stream 失败：' + r.error); await cleanup(); process.exit(1); }
  if (!QUIET) console.log(`  已注入 ${r.result.frames} 帧，播放中…（Ctrl+C 停止）`);
});

// Ctrl+C：收尾
process.on('SIGINT', async () => {
  console.log('\n停止播放…');
  await cleanup();
  ws.close();
  process.exit(0);
});

// 定时结束
let endTimer = null;
const armEnd = () => {
  if (endTimer) clearTimeout(endTimer);
  if (LOOP) return;
  endTimer = setTimeout(async () => {
    if (HOLD > 0) await new Promise((res) => setTimeout(res, HOLD * 1000));
    await cleanup();
    if (!QUIET) console.log('✓ 播放结束');
    ws.close();
    process.exit(0);
  }, durationMs + 400);
};
ws.on('open', () => setTimeout(armEnd, 1200));