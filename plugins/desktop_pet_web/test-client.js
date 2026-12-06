// 自检客户端：验证桥是否能连通并驱动骨骼 / 动作 / 表情 / 字幕
const WebSocket = require('ws');

const url = process.argv[2] || 'ws://127.0.0.1:8765';

function rpc(ws, cmd, extra = {}, timeout = 8000) {
  return new Promise((resolve) => {
    const id = Math.random().toString(36).slice(2);
    const t = setTimeout(() => resolve({ id, ok: false, error: 'timeout' }), timeout);
    const onMsg = (raw) => {
      const msg = JSON.parse(raw.toString());
      if (msg.id !== id) return;
      clearTimeout(t);
      ws.off('message', onMsg);
      resolve(msg);
    };
    ws.on('message', onMsg);
    ws.send(JSON.stringify({ id, cmd, ...extra }));
  });
}

const short = (r, n = 180) => JSON.stringify(r).slice(0, n);

(async () => {
  const ws = new WebSocket(url);
  ws.on('error', (e) => { console.error('CONNECT FAILED:', e.message); process.exit(1); });
  await new Promise((r) => ws.on('open', r));
  console.log('CONNECTED', url);

  console.log('ping       ->', short(await rpc(ws, 'ping')));
  console.log('sys.info   ->', short(await rpc(ws, 'sys.info')));
  console.log('bone.list  ->', short(await rpc(ws, 'bone.list', { limit: 3 })));
  console.log('action.list->', short(await rpc(ws, 'action.list')));
  console.log('exprs      ->', short(await rpc(ws, 'expression.list')));
  console.log('setting.get->', short(await rpc(ws, 'setting.get')));

  console.log('say        ->', short(await rpc(ws, 'say', { text: '你好呀，我是涂山小玉～', duration_ms: 4000 })));
  console.log('action.play->', short(await rpc(ws, 'action.play', { name: 'greet' })));
  await new Promise((r) => setTimeout(r, 800));

  const params = ['head.rotation.y', 'head.rotation.z', 'morph:happy'];
  const values = [];
  for (let i = 0; i <= 20; i++) {
    const a = Math.sin((i / 20) * Math.PI * 2);
    values.push([a * 22, a * 6, Math.abs(a) * 0.6]);
  }
  console.log('stream     ->', short(await rpc(ws, 'start_stream', {
    stream_data: { interval: 40, params, values, repeat: true, fade_ms: 200 }
  })));
  await new Promise((r) => setTimeout(r, 1200));
  console.log('state      ->', short(await rpc(ws, 'state.get')));
  console.log('stop       ->', short(await rpc(ws, 'stop_stream')));

  ws.close();
  process.exit(0);
})();