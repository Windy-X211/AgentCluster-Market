// 冒烟：补充层在 100 帧内的稳定性（不外溢、不 NaN、能收敛）
import * as THREE from 'three';
import { createMotionLayer } from '../renderer/motion_layer.js';

const bones = new Map();
for (const n of ['head', 'neck', 'spine', 'chest', 'leftHand', 'rightHand', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes']) {
  bones.set(n, { node: new THREE.Object3D(), restQ: new THREE.Quaternion() });
}
const resolve = (n) => bones.get(n) || null;
const layer = createMotionLayer();

// 模拟流式动作每帧写目标：head 先慢后快
let bad = 0;
for (let f = 0; f < 200; f++) {
  const t = f / 60;
  for (const [n, b] of bones) {
    const amp = n === 'head' ? Math.sin(t * 3) * 0.5 : Math.sin(t * 5 + n.length) * 0.3;
    b.node.quaternion.setFromEuler(new THREE.Euler(amp, amp * 0.5, 0));
  }
  const over = new Map([...bones.keys()].map((k) => [k, {}]));
  layer.apply(1 / 60, {
    enabled: true, bones: over, resolve, t,
    look: { yaw: 30 * Math.sin(t), pitch: 10 }
  });
  for (const [n, b] of bones) {
    const q = b.node.quaternion;
    if (!Number.isFinite(q.x + q.y + q.z + q.w)) { console.log('NaN at', n, f); bad++; }
    if (Math.abs(q.length() - 1) > 1e-3) { console.log('未归一化', n, f, q.length()); bad++; }
  }
}
// 静止收敛测试：目标恒定 30° 偏航，100 帧后应基本贴合
const l2 = createMotionLayer();
const target = new THREE.Quaternion().setFromEuler(new THREE.Euler(0, 0.6, 0));
for (let f = 0; f < 120; f++) {
  bones.get('head').node.quaternion.copy(target);
  l2.apply(1 / 60, { enabled: true, bones: new Map([['head', {}]]), resolve, t: f / 60, look: null });
}
const q = bones.get('head').node.quaternion;
const err = (2 * Math.acos(Math.min(1, Math.abs(q.dot(target)))) * 180) / Math.PI;
console.log(`稳态误差 ${err.toFixed(3)}°  ${bad === 0 && err < 0.5 ? '✓ 通过' : '✗ 有问题'}`);