// 冒烟：用当前模型把 bvh_src 里全部动作跑一遍重定向，确认没有异常、耗时可控
import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';
import { restInfoFromVrm, createRetargeter } from '../renderer/retarget.js';

const VRM = process.argv[2] || 'E:\\vrm模型\\伊邪那美誓约2.0.vrm';
const DIR = process.argv[3] || 'E:\\3d-animations\\bvh_src';

const buf = fs.readFileSync(VRM);
const gltf = JSON.parse(buf.slice(20, 20 + buf.readUInt32LE(12)).toString('utf8'));
const nodes = gltf.nodes || [];
const objs = nodes.map(() => new THREE.Object3D());
nodes.forEach((n, i) => {
  const o = objs[i];
  if (n.translation) o.position.set(...n.translation);
  if (n.rotation) o.quaternion.set(...n.rotation);
  for (const c of n.children || []) o.add(objs[c]);
});
const scene = new THREE.Object3D();
const roots = nodes.map((_, i) => i).filter((i) => !nodes.some((n) => (n.children || []).includes(i)));
for (const r of roots) scene.add(objs[r]);
const ext = gltf.extensions || {};
const map = new Map();
if (ext.VRMC_vrm?.humanoid?.humanBones) for (const [k, v] of Object.entries(ext.VRMC_vrm.humanoid.humanBones)) map.set(k, objs[v.node]);
else if (ext.VRM?.humanoid?.humanBones) for (const v of ext.VRM.humanoid.humanBones) map.set(v.bone, objs[v.node]);

const KEYS = ['hips', 'spine', 'chest', 'neck', 'head',
  'leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'leftToes',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot', 'rightToes'];

const rest = restInfoFromVrm({ scene, humanoid: { getRawBoneNode: (k) => map.get(k) || null } }, KEYS);
const rt = createRetargeter(rest);

let total = 0, worst = 0, worstName = '', bad = 0;
for (const f of fs.readdirSync(DIR).filter((n) => n.endsWith('.json')).sort()) {
  const clip = JSON.parse(fs.readFileSync(path.join(DIR, f), 'utf8'));
  try {
    const t0 = Date.now();
    const out = rt.build(clip);
    const ms = Date.now() - t0;
    total += ms;
    if (ms > worst) { worst = ms; worstName = clip.name; }
    // 结构自检
    const need = out.params.length * 4;
    const okRow = out.values.every((r) => r.length === need);
    console.log(`${clip.name.padEnd(26)} ${String(out.values.length).padStart(5)}帧 ${String(ms).padStart(4)}ms ${out.params.length}骨 ${okRow ? 'ok' : '字段长度异常'}`);
    if (!okRow) bad++;
  } catch (e) {
    bad++;
    console.log(`${path.basename(f)} 失败: ${e.message}`);
  }
}
console.log(`\n合计 ${total}ms，最慢 ${worstName} ${worst}ms，异常 ${bad} 个`);