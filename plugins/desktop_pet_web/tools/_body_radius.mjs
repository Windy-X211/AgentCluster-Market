// _vrm_probe2.mjs —— 按蒙皮权重把顶点分部位，量躯干厚度（排除尾巴/头发/裙子）
import fs from 'node:fs';
const file = process.argv[2] || 'E:\\vrm模型\\涂山小玉1.02.vrm';
const buf = fs.readFileSync(file);
let off = 12, json = null, bin = null;
while (off < buf.length) {
  const len = buf.readUInt32LE(off), type = buf.readUInt32LE(off + 4);
  const chunk = buf.subarray(off + 8, off + 8 + len);
  if (type === 0x4e4f534a) json = JSON.parse(chunk.toString('utf8'));
  else if (type === 0x004e4942) bin = chunk;
  off += 8 + len;
}
const g = json;
const hb = g.extensions.VRMC_vrm.humanoid.humanBones;
const nodeOf = (k) => (hb[k] ? hb[k].node : -1);
function mul(a, b) { const o = new Array(16); for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) { let s = 0; for (let k = 0; k < 4; k++) s += a[k * 4 + r] * b[c * 4 + k]; o[c * 4 + r] = s; } return o; }
const I = [1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1];
function local(n) {
  if (n.matrix) return n.matrix.slice();
  const t = n.translation || [0,0,0], r = n.rotation || [0,0,0,1], s = n.scale || [1,1,1];
  const [x,y,z,w] = r;
  return [
    (1-2*y*y-2*z*z)*s[0], (2*x*y+2*z*w)*s[0], (2*x*z-2*y*w)*s[0], 0,
    (2*x*y-2*z*w)*s[1], (1-2*x*x-2*z*z)*s[1], (2*y*z+2*x*w)*s[1], 0,
    (2*x*z+2*y*w)*s[2], (2*y*z-2*x*w)*s[2], (1-2*x*x-2*y*y)*s[2], 0,
    t[0], t[1], t[2], 1];
}
const world = new Array(g.nodes.length).fill(null);
function walk(i, p) { const m = mul(p, local(g.nodes[i])); world[i] = m; for (const c of g.nodes[i].children || []) walk(c, m); }
for (const n of g.scenes[g.scene || 0].nodes) walk(n, I);
const nm = (i) => (g.nodes[i] && g.nodes[i].name) || '#' + i;
const pos = (i) => [world[i][12], world[i][13], world[i][14]];

const CT = { 5121: Uint8Array, 5123: Uint16Array, 5126: Float32Array, 5120: Int8Array, 5122: Int16Array, 5125: Uint32Array };
const NUM = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4 };
function readAcc(idx) {
  const a = g.accessors[idx], bv = g.bufferViews[a.bufferView];
  const TA = CT[a.componentType], n = NUM[a.type];
  const base = (bv.byteOffset || 0) + (a.byteOffset || 0);
  const stride = bv.byteStride || 0;
  const out = new Float64Array(a.count * n);
  if (!stride) { const s = new TA(bin.buffer, bin.byteOffset + base, a.count * n); for (let i = 0; i < out.length; i++) out[i] = s[i]; }
  else for (let i = 0; i < a.count; i++) { const s = new TA(bin.buffer, bin.byteOffset + base + i * stride, n); for (let k = 0; k < n; k++) out[i * n + k] = s[k]; }
  return { data: out, n, count: a.count };
}

/* 各部位归类：按主导关节名 */
const TORSO = /下半身|上半身|胸|首|頭|肩|hips|spine|chest|neck|head|shoulder/i;
const ARM = /腕|ひじ|手|上腕|前腕|arm|hand/i;
const LEG = /足|ひざ|太もも|leg|foot|toe/i;
const SKIP = /しっぽ|尻尾|尾|tail|髪|hair|スカート|skirt|袖|リボン|ribbon|耳|ear|acc/i;

const stat = {};
function add(k, p) {
  const s = stat[k] || (stat[k] = { n: 0, xmin: 1e9, xmax: -1e9, ymin: 1e9, ymax: -1e9, zmin: 1e9, zmax: -1e9 });
  s.n++;
  s.xmin = Math.min(s.xmin, p[0]); s.xmax = Math.max(s.xmax, p[0]);
  s.ymin = Math.min(s.ymin, p[1]); s.ymax = Math.max(s.ymax, p[1]);
  s.zmin = Math.min(s.zmin, p[2]); s.zmax = Math.max(s.zmax, p[2]);
}

for (let mi = 0; mi < g.meshes.length; mi++) {
  for (const pr of g.meshes[mi].primitives) {
    if (pr.attributes.POSITION == null || pr.attributes.JOINTS_0 == null) continue;
    const P = readAcc(pr.attributes.POSITION), J = readAcc(pr.attributes.JOINTS_0), W = readAcc(pr.attributes.WEIGHTS_0);
    let node = -1; for (let i = 0; i < g.nodes.length; i++) if (g.nodes[i].mesh === mi) node = i;
    const m = node >= 0 ? world[node] : I;
    const skin = g.skins[0];
    for (let i = 0; i < P.count; i++) {
      // 主导关节
      let bi = 0, bw = -1;
      for (let k = 0; k < 4; k++) { const w = W.data[i * 4 + k]; if (w > bw) { bw = w; bi = J.data[i * 4 + k]; } }
      const jn = skin ? nm(skin.joints[bi]) : '';
      const x = P.data[i*3], y = P.data[i*3+1], z = P.data[i*3+2];
      const p = [m[0]*x + m[4]*y + m[8]*z + m[12], m[1]*x + m[5]*y + m[9]*z + m[13], m[2]*x + m[6]*y + m[10]*z + m[14]];
      let k;
      if (SKIP.test(jn)) continue;
      else if (TORSO.test(jn)) k = 'torso:' + jn;
      else if (ARM.test(jn)) k = 'arm:' + jn;
      else if (LEG.test(jn)) k = 'leg:' + jn;
      else k = 'other:' + jn;
      add(k, p);
    }
  }
}
const hy = pos(nodeOf('hips'))[1], hz = pos(nodeOf('hips'))[2];
console.log('髋 y=' + hy.toFixed(3) + ' z=' + hz.toFixed(3));
const rows = Object.entries(stat).sort((a, b) => b[1].n - a[1].n);
for (const [k, s] of rows.slice(0, 40)) {
  console.log(`${k.padEnd(28)} n=${String(s.n).padStart(6)}  y[${s.ymin.toFixed(2)},${s.ymax.toFixed(2)}]  z[${s.zmin.toFixed(2)},${s.zmax.toFixed(2)}]  x[${s.xmin.toFixed(2)},${s.xmax.toFixed(2)}]`);
}
/* 躯干整体（髋±0.25m 高度带内）厚度 */
let zmin = 1e9, zmax = -1e9, xabs = 0, cnt = 0;
for (const [k, s] of Object.entries(stat)) {
  if (!k.startsWith('torso')) continue;
  zmin = Math.min(zmin, s.zmin); zmax = Math.max(zmax, s.zmax);
  xabs = Math.max(xabs, Math.abs(s.xmin), Math.abs(s.xmax)); cnt += s.n;
}
console.log(`\n躯干类合计 n=${cnt}  z∈[${zmin.toFixed(3)}, ${zmax.toFixed(3)}]  后背距离(髋z-zmin)=${(hz - zmin).toFixed(3)}  前身=${(zmax - hz).toFixed(3)}  侧向=${xabs.toFixed(3)}`);