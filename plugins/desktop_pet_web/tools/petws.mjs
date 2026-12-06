// petws.mjs —— 桌宠 WS 桥的最小客户端（给 MPL 工具链用）
//   const pet = await connect(); await pet.call('ping'); await pet.close();
// 协议见 README：发 {id,cmd,...}，收 {id,ok,result,error}
//
// 注意：WebSocket 全局对象是 Node 22 才有的。插件里 spawn 子进程用的是 Electron 自带的
// node（20.x），那里没有全局 WebSocket，所以必须回落到依赖里的 ws 包，否则报
// "ReferenceError: WebSocket is not defined"。

let _WS = globalThis.WebSocket;
if (!_WS) {
  const m = await import('ws');
  _WS = m.WebSocket || m.default;
}

export function connect(port = 8765) {
  return new Promise((resolve, reject) => {
    const ws = new _WS(`ws://127.0.0.1:${port}`);
    const pending = new Map();
    let seq = 0;
    const t = setTimeout(() => reject(new Error('ws connect timeout')), 5000);

    ws.addEventListener('open', () => {
      clearTimeout(t);
      resolve({
        ws,
        call(cmd, extra = {}, timeout = 8000) {
          const id = `m${++seq}`;
          return new Promise((res, rej) => {
            const timer = setTimeout(() => { pending.delete(id); rej(new Error(`${cmd} timeout`)); }, timeout);
            pending.set(id, { res, rej, timer });
            ws.send(JSON.stringify({ id, cmd, ...extra }));
          });
        },
        close() { try { ws.close(); } catch { /* ignore */ } },
      });
    });
    ws.addEventListener('message', (ev) => {
      let msg;
      try { msg = JSON.parse(String(ev.data)); } catch { return; }
      const p = pending.get(msg.id);
      if (!p) return;
      pending.delete(msg.id);
      clearTimeout(p.timer);
      if (msg.ok === false) p.rej(new Error(msg.error || 'error'));
      else p.res(msg.result ?? msg);
    });
    ws.addEventListener('error', () => { clearTimeout(t); reject(new Error('ws error')); });
  });
}