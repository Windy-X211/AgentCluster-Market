// retarget.js —— BVH 动作的「模型自匹配」运行时重定向
//
// 输入：bvh2src.mjs 生成的模型无关动作文件（format: 'srcquat'）
//       + 当前 VRM 的静息骨架快照
// 输出：与旧 bvh_stream 完全同构的 { params, values }（四元数局部增量），
//       直接喂给 pet.js 的流式播放器。
//
// 为什么能「一次生成、任意模型通用」：
//   动作文件里只有源骨架自己的逐帧旋转；目标模型的轴向修正 K、静息朝向、
//   父子链全部在这里按当前 VRM 现算，所以换模型只需重算，不必重跑转换。
//
// 与旧离线转换器的关键差异（顺带修掉的 bug）：
//   叶骨（头 / 手 / 脚趾）过去是「绝对朝向硬套」，会把父链上任意选定的那圈自转
//   一起算进来，表现为头固定歪向一侧、脚趾翻 180°、缺手腕通道时手掌乱拧。
//   这里改成父骨定好朝向、叶骨只叠自身局部旋转，并用该骨的 K 做共轭换轴。

import * as THREE from 'three';

const _tmpQ = new THREE.Quaternion();

/* ------------------------------------------------------------------ 静息快照 */
/* 必须在任何 vrm.humanoid.update() 之前调用，否则拿到的是「已经被摆过姿势」的值 */
export function restInfoFromVrm(vrm, boneKeys) {
  const snap = new Map();   // Object3D -> { p, q, parent }
  vrm.scene.traverse((o) => {
    snap.set(o, { p: o.position.clone(), q: o.quaternion.clone(), parent: o.parent });
  });
  const nodeOf = new Map();
  for (const k of boneKeys) {
    const n = vrm.humanoid?.getRawBoneNode?.(k) || vrm.humanoid?.getNormalizedBoneNode?.(k) || null;
    if (n) nodeOf.set(k, n);
  }
  const parentOfNode = new Map();
  for (const [k, n] of nodeOf) parentOfNode.set(n, k);

  /* 最近的一个已映射祖先 */
  const parentOf = new Map();
  for (const [k, n] of nodeOf) {
    let p = snap.get(n)?.parent ?? n.parent;
    let found = null, guard = 0;
    while (p && guard++ < 64) {
      if (parentOfNode.has(p)) { found = parentOfNode.get(p); break; }
      p = snap.get(p)?.parent ?? p.parent;
    }
    parentOf.set(k, found);
  }

  const restQ = new Map();
  for (const [k, n] of nodeOf) restQ.set(k, (snap.get(n)?.q || n.quaternion).clone());

  /** fromKey 到 toKey（toKey 是 fromKey 的后代）的累积位移，表达在 fromKey 的局部系 */
  const disp = (fromKey, toKey) => {
    const from = nodeOf.get(fromKey), to = nodeOf.get(toKey);
    const v = new THREE.Vector3();
    if (!from || !to) return v;
    let p = to, guard = 0;
    while (p && p !== from && guard++ < 64) {
      const s = snap.get(p);
      v.add(s ? s.p : p.position);
      // 中间节点的静息旋转（humanoid 节点都是单位阵，这里保险起见仍应用）
      const q = s ? s.q : p.quaternion;
      if (q.w !== 1 || q.x || q.y || q.z) v.applyQuaternion(_tmpQ.copy(q).invert());
      p = s ? s.parent : p.parent;
    }
    return v;
  };

  return { keys: [...nodeOf.keys()], parentOf, restQ, disp, has: (k) => nodeOf.has(k) };
}



/* ------------------------------------------------------------------ 重定向器 */
const DEG = Math.PI / 180;

export function createRetargeter(rest, opts) {
  const skelCache = new Map();   // 骨架签名 -> 预计算结果
  /* 链式骨的解算方式：
   *   'st'  swing + twist：骨段方向严格对齐源，绕骨轴的自转取自源数据本身（默认）
   *   'rm'  rotation-minimizing，只对齐骨段方向、绕骨轴沿用上一帧
   *   'abs' 源局部旋转直接共轭换轴（骨段方向会偏，仅留作对照）
   * 'rm' 的绕骨轴自由度没有约束，会一路累积：实测 dance_long 中小腿漂了
   * 133–159°、左右还反向，表现为脚腕歪、小腿像被拧过去。 */
  const chainMode = (opts && opts.chain) || 'st';
  /* 绕骨轴扭转的限幅与平滑：
   * 这套 BVH 的膝踝内旋峰值 43–58°，帧间还会跳 50–70°，全量跟随会看到脚掌抽搐；
   * 但完全丢掉又会失去内外旋。折中：限在 ±TWIST_LIMIT 内，并做一阶低通。
   * 扭转量每帧都是从源数据重新测出来的，平滑只压抖动，不会像 'rm' 那样越攒越多。 */
  const TWIST_LIMIT = THREE.MathUtils.degToRad((opts && opts.twistLimitDeg) ?? 12);
  const TWIST_TAU = (opts && opts.twistTau) ?? 0.12;
  /* 只有腿链吃扭转：膝踝的内外旋是这类动作里真实存在的自由度，
   * 而脖子 / 手臂的扭转在 BVH 里噪声很大，注进去只会让头抖、胳膊乱转。 */
  const TWIST_BONES = new Set((opts && opts.twistBones) || [
    'leftUpperLeg', 'rightUpperLeg', 'leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot'
  ]);

  function prepare(clip) {
    const nb = clip.bones.length;

    /* 缺骨裁剪：模型没有的骨（及依赖它的骨）直接跳过，不会报错 */
    const map = new Array(nb).fill(-1);
    const names = [];
    for (let i = 0; i < nb; i++) {
      if (rest.has(clip.bones[i])) { map[i] = names.length; names.push(clip.bones[i]); }
    }
    if (!names.length) throw new Error('这个模型没有可用的 humanoid 骨骼');

    const parent = [], offset = [], child = [];
    for (let i = 0; i < nb; i++) {
      if (map[i] < 0) continue;
      let p = clip.parent[i], guard = 0;
      while (p >= 0 && map[p] < 0 && guard++ < 64) p = clip.parent[p];
      parent.push(p >= 0 ? map[p] : -1);
      offset.push(clip.offset[i]);
      const c = clip.child[i];
      child.push(c >= 0 && c < nb && map[c] >= 0 ? map[c] : -1);
    }
    // 裁剪后父索引可能指向「前移」后的位置，上面已用 map 重映射，顺序天然父先子后

    /* ---- 每骨轴向修正 K ----
     * K 把「目标骨局部系的方向」映射到「源骨局部系的方向」：
     *   K · 目标骨段方向 ≈ 源骨段方向
     * 多个子骨时用两组正交基底精确匹配（K = B_src · B_tgtᵀ），
     * 只有一个子骨时退化为最短弧，没有子骨（叶骨）则沿用父骨。 */
    const K = new Array(names.length);
    for (let i = 0; i < names.length; i++) {
      const pairs = [];
      for (let c = 0; c < names.length; c++) {
        if (parent[c] !== i) continue;
        const o = new THREE.Vector3(offset[c][0], offset[c][1], offset[c][2]);
        if (o.lengthSq() < 1e-10) continue;
        const d = rest.disp(names[i], names[c]);
        if (d.lengthSq() < 1e-10) continue;
        pairs.push([d.normalize(), o.normalize()]);
      }

      if (!pairs.length) {
        // 叶骨：没有子段可约束，沿父骨的修正走
        K[i] = parent[i] >= 0 && K[parent[i]] ? K[parent[i]].clone() : new THREE.Quaternion();
        continue;
      }
      if (pairs.length === 1) {
        K[i] = new THREE.Quaternion().setFromUnitVectors(pairs[0][0], pairs[0][1]).normalize();
        continue;
      }
      // 选一对尽量不平行的基底
      const [t0, o0] = pairs[0];
      let best = null, bestAbs = 1;
      for (let k = 1; k < pairs.length; k++) {
        const d = Math.abs(pairs[k][0].dot(t0));
        if (d < bestAbs) { bestAbs = d; best = pairs[k]; }
      }
      if (!best) {
        K[i] = new THREE.Quaternion().setFromUnitVectors(pairs[0][0], pairs[0][1]).normalize();
        continue;
      }
      const [t1, o1] = best;
      const t1p = t1.clone().addScaledVector(t0, -t1.dot(t0)).normalize();
      const o1p = o1.clone().addScaledVector(o0, -o1.dot(o0)).normalize();
      const Bt = new THREE.Matrix4().makeBasis(t0, t1p, new THREE.Vector3().crossVectors(t0, t1p));
      const Bo = new THREE.Matrix4().makeBasis(o0, o1p, new THREE.Vector3().crossVectors(o0, o1p));
      const Kmat = new THREE.Matrix4().multiplyMatrices(Bo, Bt.clone().transpose());
      K[i] = new THREE.Quaternion().setFromRotationMatrix(Kmat).normalize();
    }

    /* 目标骨局部系里的「首选子骨」静息方向 + 源侧对应的骨段方向 */
    const restChildDir = new Array(names.length).fill(null);
    const srcChildDir = new Array(names.length).fill(null);
    for (let i = 0; i < names.length; i++) {
      const c = child[i];
      if (c < 0) continue;
      const d = rest.disp(names[i], names[c]);
      if (d.lengthSq() < 1e-10) continue;
      restChildDir[i] = d.normalize();
      const o = new THREE.Vector3(offset[c][0], offset[c][1], offset[c][2]);
      if (o.lengthSq() < 1e-10) continue;
      srcChildDir[i] = o.normalize();
    }

    const rootIdx = parent.indexOf(-1);
    const Kg = (rootIdx >= 0 && K[rootIdx] ? K[rootIdx] : new THREE.Quaternion()).clone().normalize();
    const restQList = names.map((n) => rest.restQ.get(n) || new THREE.Quaternion());

    return {
      names, parent, child, offset, K, Kg, restChildDir, srcChildDir, restQList, chainMode,
      rootIdx: rootIdx < 0 ? 0 : rootIdx
    };
  }

  function skeletonOf(clip) {
    // 缓存键带上骨段长度指纹：同名同序但骨长不同的骨架不能共用缓存
    const sig = clip.bones.join(',') + '|' + clip.offset.map((v) => v.map((x) => x.toFixed(3)).join(':')).join('|');
    let sk = skelCache.get(sig);
    if (!sk) { sk = prepare(clip); skelCache.set(sig, sk); }
    return sk;
  }

  /** 把一段模型无关动作压成目标模型的帧数据 */
  function build(clip) {
    const sk = skeletonOf(clip);
    const nb = clip.bones.length;
    const n = clip.frame_count || clip.local.length;
    const out = new Array(n);
    // 竖直修正是「每个动作自己的」，不能并进骨架缓存里
    const fix = new THREE.Quaternion(clip.fix[0], clip.fix[1], clip.fix[2], clip.fix[3]).normalize();

    // 源骨索引 -> 裁剪后的索引（被丢掉的骨取 -1）
    const srcIdx = new Array(sk.names.length).fill(-1);
    for (let i = 0, j = 0; i < nb; i++) {
      if (clip.bones[i] === sk.names[j]) { srcIdx[j] = i; j++; }
    }

    const m = sk.names.length;
    const prevR = new Array(m).fill(null);
    const prevTw = new Float32Array(m);
    const prevRaw = new Float32Array(m);
    const hasTw = new Uint8Array(m);
    const dt = 1 / ((clip.fps || 30) > 0 ? (clip.fps || 30) : 30);
    const prevQ = new Array(m).fill(null);
    // 逐帧会写几万次，全部预分配复用，避免 GC 抖动
    const world = Array.from({ length: m }, () => new THREE.Quaternion());
    const tgt = Array.from({ length: m }, () => new THREE.Quaternion());
    const relPool = Array.from({ length: m }, () => new THREE.Quaternion());

    const _w = new THREE.Vector3();
    const _q = new THREE.Quaternion();
    const _r = new THREE.Quaternion();
    const _p = new THREE.Quaternion();
    const _w2 = new THREE.Vector3();
    const _q2 = new THREE.Quaternion();
    const _q3 = new THREE.Quaternion();
    const _q4 = new THREE.Quaternion();

    for (let f = 0; f < n; f++) {
      const row = clip.local[f];

      /* 1) 源世界旋转：local 是「相对最近映射祖先」的累积量，父先子后即可累乘 */
      for (let i = 0; i < m; i++) {
        const s = srcIdx[i] * 4;
        _q.set(row[s], row[s + 1], row[s + 2], row[s + 3]);
        const p = sk.parent[i];
        if (p >= 0) world[i].copy(world[p]).multiply(_q);
        else world[i].copy(_q);
      }

      const frameRow = new Array(m * 4);
      for (let i = 0; i < m; i++) {
        const par = sk.parent[i];
        let R;
        if (par < 0) {
          /* 根骨：整体朝向（含左右手性与转身）由全局修正定住 */
          R = _r.copy(fix).multiply(world[i]).multiply(sk.Kg);
        } else if (sk.chainMode === 'st' && sk.restChildDir[i] && sk.srcChildDir[i]) {
          /* swing 对齐方向（每帧独立、无累积）＋ twist 取自源骨的自身扭转
           * 1) 骨段方向：源骨段方向经父骨修正，得到目标父局部系里的 want
           * 2) swing = 静息骨轴 → want 的最短弧，保证腿指哪儿都对
           * 3) 源骨绕自身轴的转角 θ，再绕 want 叠回去 —— 内外旋跟着源走，
           *    但每帧都是从零解出来的，不会像 'rm' 那样越攒越多 */
          const srcDir = _w.copy(sk.srcChildDir[i]).applyQuaternion(world[i]).applyQuaternion(fix).normalize();
          const want = srcDir.applyQuaternion(_p.copy(tgt[par]).invert()).normalize();
          _r.setFromUnitVectors(sk.restChildDir[i], want);           // swing
          if (!TWIST_BONES.has(sk.names[i])) {
            R = _r;                                                 // 非腿骨：只要方向
          } else {
          const sLoc = _q.copy(world[par]).invert().multiply(world[i]);
          const aSrc = _w2.copy(sk.srcChildDir[i]);
          const aNew = aSrc.applyQuaternion(sLoc).normalize();
          const swingS = _q2.setFromUnitVectors(sk.srcChildDir[i], aNew);
          const tw = _q3.copy(swingS).invert().multiply(sLoc);
          let ang = 2 * Math.acos(Math.min(1, Math.abs(tw.w)));
          if (ang > 1e-5) {
            const sg = (tw.x * aNew.x + tw.y * aNew.y + tw.z * aNew.z) >= 0 ? 1 : -1;
            let th = sg * ang;
            /* 展开到上一帧原始测量的邻近分支（用未限幅的值做参考，否则夹紧会放大翻转） */
            if (hasTw[i]) {
              while (th - prevRaw[i] > Math.PI) th -= Math.PI * 2;
              while (prevRaw[i] - th > Math.PI) th += Math.PI * 2;
            }
            prevRaw[i] = th;
            const lim = Math.max(-TWIST_LIMIT, Math.min(TWIST_LIMIT, th));
            if (hasTw[i]) th = prevTw[i] + (lim - prevTw[i]) * (1 - Math.exp(-dt / TWIST_TAU));
            else th = lim;
            prevTw[i] = th;
            hasTw[i] = 1;
            _q4.setFromAxisAngle(want, th);
            R = _r.premultiply(_q4);
          } else {
            prevTw[i] = 0;
            hasTw[i] = 1;
            R = _r;
          }
          }
        } else if (sk.chainMode === 'abs') {
          /* 绝对解算：源骨的局部旋转经该骨的 K 共轭换轴后直接使用
           *   R = M⁻¹ · (S_world(p)⁻¹ · S_world(b)) · M
           * 骨段方向仍严格对齐（M 把目标骨轴映到源骨轴），
           * 而绕骨轴那一圈来自源数据本身、每帧独立求解，不累积、不漂移。 */
          const M = sk.K[i];
          const sLoc = _q.copy(world[par]).invert().multiply(world[i]);
          R = _r.copy(M).invert().multiply(sLoc).multiply(M).normalize();
        } else if (sk.restChildDir[i] && sk.srcChildDir[i]) {
          /* 链式骨：让骨段方向对上，绕骨轴那一圈沿用上一帧，逐帧连续 */
          const srcDir = _w.copy(sk.srcChildDir[i]).applyQuaternion(world[i]).applyQuaternion(fix).normalize();
          const want = srcDir.applyQuaternion(_p.copy(tgt[par]).invert()).normalize();
          const prev = prevR[i];
          if (prev) {
            const cur = sk.restChildDir[i].clone().applyQuaternion(prev).normalize();
            R = _r.setFromUnitVectors(cur, want).multiply(prev);
          } else {
            R = _r.setFromUnitVectors(sk.restChildDir[i], want);
          }
          prevR[i] = (prevR[i] || new THREE.Quaternion()).copy(R);
        } else {
          /* 叶骨（头 / 手 / 脚趾）：父骨朝向已定，只叠源骨自身的局部旋转，
           * 并用该骨的 K 共轭换轴 —— 否则低头会变成歪头、缺手腕通道时手掌乱拧 */
          const M = sk.K[i];
          const sLoc = _q.copy(world[par]).invert().multiply(world[i]);
          R = _r.copy(M).invert().multiply(sLoc).multiply(M).normalize();
        }

        if (!R.w && !R.x && !R.y && !R.z) R.set(0, 0, 0, 1);
        if (par >= 0) tgt[i].copy(tgt[par]).multiply(R);
        else tgt[i].copy(R);

        // 渲染端做 restQ * q，所以先除掉静息旋转
        const rel = relPool[i].copy(sk.restQList[i]).invert().multiply(R).normalize();
        const pq = prevQ[i];
        if (pq && rel.dot(pq) < 0) rel.set(-rel.x, -rel.y, -rel.z, -rel.w);
        (prevQ[i] || (prevQ[i] = new THREE.Quaternion())).copy(rel);
        const o = i * 4;
        frameRow[o] = +rel.x.toFixed(6);
        frameRow[o + 1] = +rel.y.toFixed(6);
        frameRow[o + 2] = +rel.z.toFixed(6);
        frameRow[o + 3] = +rel.w.toFixed(6);
      }
      out[f] = frameRow;
    }

    return {
      format: 'quat',
      name: clip.name,
      params: sk.names.slice(),
      values: out,
      frame_count: n,
      fps: clip.fps,
      interval_ms: clip.interval_ms,
      duration_ms: clip.duration_ms || Math.round((n * 1000) / (clip.fps || 30)),
      bones: sk.names.map((k) => k),
      retarget: { model: rest.model || '', bones: sk.names.length, fix: clip.fix_deg || null }
    };
  }

  return { build, prepare };
}
