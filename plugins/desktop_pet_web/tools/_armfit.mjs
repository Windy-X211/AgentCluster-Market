// _armfit.mjs —— 单臂几何扫描：固定肩位与头心，扫 elev/azim/flex/wrist
//   node tools/_armfit.mjs lie_prop_head_normal
// 身体坐标系：躺 prop 里 +X = 世界向上（地面在 x≈-6.5），+Y 朝头，+Z 朝身体正面
import fs from 'node:fs';
import * as THREE from 'three';

const DIR = 'E:\\3d-animations\\bvh_src';
const nm = process.argv[2] || 'lie_prop_head_normal';
const ref = JSON.parse(fs.readFileSync(DIR + '\\respond_normal.json', 'utf8'));
const refQ = new THREE.Quaternion(...ref.local[0]).normalize();

function readJ(name) {
  const j = JSON.parse(fs.readFileSync(DIR + '\\' + name + '.json', 'utf8'));
  const row = j.local[0], N = j.bones.length, W = [], P = [];
  for (let i = 0; i < N; i++) {
    const q = new THREE.Quaternion(row[i * 4], row[i * 4 + 1], row[i * 4 + 2], row[i * 4 + 3]).normalize();
    W[i] = j.parent[i] >= 0 ? W[j.parent[i]].clone().multiply(q) : q.clone();
    const o = new THREE.Vector3(...j.offset[i]);
    P[i] = j.parent[i] >= 0 ? P[j.parent[i]].clone().add(o.applyQuaternion(W[j.parent[i]])) : o.clone();
  }
  const qBody = W[0].clone().multiply(refQ.clone().invert()).normalize();
  const hips = P[j.bones.indexOf('hips')];
  const toB = (p) => p.clone().sub(hips).applyQuaternion(qBody.clone().invert());
  const out = {};
  for (const b of ['head', 'leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm']) out[b] = toB(P[j.bones.indexOf(b)]);
  return { j, W, P, qBody, hips, B: out };
}

const { B } = readJ(nm);
const DEG = Math.PI / 180;
const AX = new THREE.Vector3(1, 0, 0), AY = new THREE.Vector3(0, 1, 0), AZ = new THREE.Vector3(0, 0, 1);
const rot = (v, ax, deg) => v.clone().applyAxisAngle(ax, deg * DEG).normalize();
const v3 = (x, y, z) => new THREE.Vector3(x, y, z);

const UA = 24.33, LA = 22.29;      // 大臂 / 小臂长（cm）

/* 与 pose2src.armDirs 同一套语义 */
function arm(side, elev, azim, flex, wristDeg, wristHint) {
  let u = rot(v3(side, 0, 0), AZ, side * elev);
  u = rot(u, AY, -side * azim).normalize();
  const h = v3(-side * 0, 0.15, 1).normalize();
  let w = h.clone().sub(u.clone().multiplyScalar(h.dot(u)));
  if (w.lengthSq() < 1e-8) w = v3(0, 1, 0);
  w.normalize();
  const f = flex * DEG;
  const lower = u.clone().multiplyScalar(Math.cos(f)).add(w.clone().multiplyScalar(Math.sin(f))).normalize();
  let hand = lower;
  if (wristDeg && wristHint) {
    const wh = v3(-side * wristHint.x, wristHint.y, wristHint.z).normalize();
    let ww = wh.clone().sub(lower.clone().multiplyScalar(wh.dot(lower)));
    if (ww.lengthSq() < 1e-8) ww = v3(0, 1, 0);
    ww.normalize();
    const t = wristDeg * DEG;
    hand = lower.clone().multiplyScalar(Math.cos(t)).add(ww.clone().multiplyScalar(Math.sin(t))).normalize();
  }
  return { u, lower, hand };
}
const chain = (side, elev, azim, flex, wd, wh) => {
  const a = arm(side, elev, azim, flex, wd, wh);
  const sh = B[side > 0 ? 'leftUpperArm' : 'rightUpperArm'];
  const el = sh.clone().add(a.u.clone().multiplyScalar(UA));
  const wr = el.clone().add(a.lower.clone().multiplyScalar(LA));
  const tip = wr.clone().add(a.hand.clone().multiplyScalar(8));
  return { ...a, sh, el, wr, tip };
};
const segDist = (a, b, p) => {
  const ab = b.clone().sub(a), t = Math.max(0, Math.min(1, p.clone().sub(a).dot(ab) / ab.lengthSq()));
  return a.clone().add(ab.multiplyScalar(t)).distanceTo(p);
};
const headC = B.head;
const FLOOR = -6.5;               // 身体系 x，右脚/右膝落在这个面

const side = Number(process.argv[3] || -1);
console.log(`臂侧 ${side > 0 ? '左' : '右'}　肩 ${B[side > 0 ? 'leftUpperArm' : 'rightUpperArm'].toArray().map((n) => n.toFixed(1))}` +
  `　头心 ${headC.toArray().map((n) => n.toFixed(1))}　地面 x=${FLOOR}\n`);
console.log('elev azim flex |  肘x   肘↔头  手x   手↔头  小臂↔头  手尖x 手尖↔头');

const rows = [];
const elevs = side > 0 ? [0, -10, -20, -30, -40] : [30, 40, 50, 55, 60, 62, 65, 70];
const azims = side > 0 ? [100, 110, 115, 120] : [0, -8, -15];
for (const e of elevs) for (const az of azims) for (const fx of (side > 0 ? [40, 60, 80, 100, 120] : [100, 120, 130, 140, 150])) {
  const c = chain(side, e, az, fx);
  rows.push({
    e, az, fx,
    elH: c.el.x, wrH: c.wr.x, tipH: c.tip.x,
    elHead: c.el.distanceTo(headC), wrHead: c.wr.distanceTo(headC),
    fa: segDist(c.el, c.wr, headC), tipHead: c.tip.distanceTo(headC)
  });
}
const ok = rows.filter((r) => r.elH > FLOOR - 1.5 && r.fa > 9 && r.tipHead > 9.5);
console.log(' elev azim flex | 肘高 手高 尖高 | 肘↔头 手↔头 小臂↔头 尖↔头');
for (const r of ok) {
  console.log(`${String(r.e).padStart(5)} ${String(r.az).padStart(4)} ${String(r.fx).padStart(4)} | ` +
    `${r.elH.toFixed(1).padStart(5)} ${r.wrH.toFixed(1).padStart(5)} ${r.tipH.toFixed(1).padStart(5)} | ` +
    `${r.elHead.toFixed(1).padStart(6)} ${r.wrHead.toFixed(1).padStart(6)} ${r.fa.toFixed(1).padStart(7)} ${r.tipHead.toFixed(1).padStart(6)}`);
}