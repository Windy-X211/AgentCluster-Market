// motion_layer.js —— 流式动作的「补充层」
//
// 这套 BVH 只带大关节：头、腕、踝的通道幅度普遍只有 1–3°，手指完全没有。
// 直接播放时末端看起来像焊死的。这里在动作之外叠一层程序化微动，
// 不改动作数据、不改重定向，只在 raw 骨骼写完之后补最后一手。
//
// 三条规则：
//   1) 视线回归：流式动作会覆盖 applyLife 写好的头部朝向，导致「头锁死」。
//      这里把 lookSm 的目标再叠一次（和 applyLife 同一套权重），头就能边做动作边看鼠标。
//   2) 呼吸层：spine / chest 低频起伏，消掉完全静止的机械感。
//   3) 末端阻尼：head / hand / foot 用指数跟随（τ≈40–75ms）滞后父骨，
//      挥臂、转身时手和头有自然拖尾，静止时收敛到目标、不抖。
//
// 只作用于「本帧被流式覆盖过」的骨，避免和 applyLife 重复叠加。

import * as THREE from 'three';

const DEG = Math.PI / 180;
const _e = new THREE.Euler();
const _q = new THREE.Quaternion();

/* 参与阻尼的骨：名称 + 跟随强度（1/k 秒 ≈ 时间常数） */
const DAMP = [
  ['head', 13], ['neck', 18],
  ['leftHand', 20], ['rightHand', 20],
  ['leftFoot', 26], ['rightFoot', 26],
  ['leftToes', 30], ['rightToes', 30]
];

export function createMotionLayer() {
  const cur = new Map();   // 骨名 -> 当前平滑值

  function addEuler(resolve, name, x, y, z) {
    if (!x && !y && !z) return;
    const b = resolve(name);
    if (!b) return;
    _e.set(x * DEG, y * DEG, z * DEG, 'XYZ');
    _q.setFromEuler(_e);
    b.node.quaternion.multiply(_q);
  }

  return {
    /* 换模型 / 重载后清掉历史值，否则第一帧会从旧姿态滑过来 */
    reset() { cur.clear(); },

    apply(dt, ctx) {
      if (!ctx || ctx.enabled === false) return;
      const resolve = ctx.resolve;
      const bones = ctx.bones;          // 本帧被流式覆盖的骨（Map or Set）
      if (!resolve || !bones || !bones.size) return;
      const has = (n) => bones.has(n);

      /* 1) 呼吸：两个不同频率叠加，避免规律感 */
      const br = Math.sin(ctx.t * 1.35) * 0.55 + Math.sin(ctx.t * 2.31 + 1.7) * 0.22;
      if (has('spine')) addEuler(resolve, 'spine', br, 0, 0);
      if (has('chest')) addEuler(resolve, 'chest', br * 0.6, 0, 0);

      /* 2) 视线：权重与 applyLife 一致，头 0.6/0.65、颈 0.3/0.3；
         lookScale 为主动画期间的弱跟随缩放（1 = 全权重） */
      const lk = ctx.look;
      const ls = ctx.lookScale == null ? 1 : ctx.lookScale;
      if (lk && (Math.abs(lk.yaw) > 0.05 || Math.abs(lk.pitch) > 0.05)) {
        if (has('head')) addEuler(resolve, 'head', lk.pitch * 0.6 * ls, lk.yaw * 0.65 * ls, 0);
        if (has('neck')) addEuler(resolve, 'neck', lk.pitch * 0.3 * ls, lk.yaw * 0.3 * ls, 0);
      }

      /* 3) 末端阻尼：目标就是当前 raw 姿态，曲线跟随上去 */
      const k = Math.max(0, Math.min(0.05, dt));   // 掉帧时别一步追平，也别爆
      for (const [name, speed] of DAMP) {
        if (!has(name)) continue;
        const b = resolve(name);
        if (!b) continue;
        let c = cur.get(name);
        if (!c) { c = b.node.quaternion.clone(); cur.set(name, c); }
        c.slerp(b.node.quaternion, 1 - Math.exp(-speed * k));
        b.node.quaternion.copy(c);
      }
    }
  };
}