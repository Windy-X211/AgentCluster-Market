// bvh2stream.mjs —— 把 Mixamo 风格 BVH 转成 desktop_pet_web 的流式帧数据
//
//   node tools/bvh2stream.mjs --in "E:\3d-animations\bvh\walk_normal.bvh" --vrm "E:\vrm模型\涂山小玉1.02.vrm"
//   node tools/bvh2stream.mjs --dir "E:\3d-animations\bvh" --only walk_normal,waving --out "E:\3d-animations\bvh_stream"
//
// 原理：BVH 与 VRM 的静息骨骼朝向完全不同（混合器里 spine 沿 +X、VRM 沿 +Y），
// 所以不能直接抄欧拉角，必须做重定向：
//   1. 还原每个 BVH 骨骼的世界四元数（通道按声明顺序右乘，与 three 的 BVHLoader 一致）
//   2. 用双腿方向求"上"、双肩方向求"侧"，平均出角色自身坐标基，得到一个全局修正 C
//   3. 目标世界朝向 = C * 源世界朝向；再沿 VRM 的父链解出局部旋转
//   4. 减去 VRM 骨骼的静息旋转，拆成 XYZ 欧拉角 —— 这正好是渲染端
//      node.quaternion = restQ * quatFromDeg(x,y,z) 需要的输入
//
// 关节位置（BVH 的 position 通道）默认丢弃：桌宠原地播放，不做根位移。

import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

/* ------------------------------------------------------------------ 参数 */
const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};
const has = (k) => argv.includes('--' + k);

const SRCDIR = arg('dir', null);
const SRCFILE = arg('in', null);
const VRM = arg('vrm', 'E:\\vrm模型\\涂山小玉1.02.vrm');
const OUTDIR = arg('out', 'E:\\3d-animations\\bvh_stream');
const ONLY = arg('only', null);
const FPS = Number(arg('fps', 0)) || 0;      // 0 = 用源文件帧率
const STEP = Number(arg('step', 1)) || 1;    // 抽帧间隔（2 = 隔一帧取一帧）

/* BVH 骨名 → VRM humanoid 骨名 */
const BONE_MAP = {
  Hips: 'hips',
  Spine: 'spine',
  Chest: 'chest',
  Neck: 'neck',
  Head: 'head',
  Shoulder_L: 'leftShoulder', UpperArm_L: 'leftUpperArm', LowerArm_L: 'leftLowerArm', Hand_L: 'leftHand',
  Shoulder_R: 'rightShoulder', UpperArm_R: 'rightUpperArm', LowerArm_R: 'rightLowerArm', Hand_R: 'rightHand',
  UpperLeg_L: 'leftUpperLeg', LowerLeg_L: 'leftLowerLeg', Foot_L: 'leftFoot', Toes_L: 'leftToes',
  UpperLeg_R: 'rightUpperLeg', LowerLeg_R: 'rightLowerLeg', Foot_R: 'rightFoot', Toes_R: 'rightToes'
};

/* ============================================================ BVH 解析 */
function parseBvh(text) {
  const lines = text.split(/\r?\n/);
  const bones = [];
  const byName = new Map();
  const stack = [];
  let i = 0;

  const isHeader = (t) => ['ROOT', 'JOINT', 'End'].includes(t[0]);

  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    const t = line.split(/\s+/);
    const head = t[0].toUpperCase();

    if (head === 'MOTION') { i++; break; }

    if (t[0] === 'End' || head === 'ENDSITE' || (head === 'END' && (t[1] || '').toUpperCase() === 'SITE')) {
      // End Site { OFFSET ... } —— 跳掉整块
      while (i < lines.length && lines[i].trim() !== '{') i++;
      while (i < lines.length && lines[i].trim() !== '}') i++;
      continue;
    }

    if (t[0] === 'ROOT' || t[0] === 'JOINT') {
      const b = {
        name: t[1], offset: [0, 0, 0], channels: [],
        parent: stack.length ? stack[stack.length - 1] : -1,
        index: bones.length
      };
      bones.push(b);
      byName.set(b.name, b);
      stack.push(b.index);
      continue;
    }

    if (t[0] === '{') continue;

    if (t[0] === 'OFFSET') {
      const cur = bones[stack[stack.length - 1]];
      cur.offset = [+t[1], +t[2], +t[3]];
      continue;
    }

    if (t[0] === 'CHANNELS') {
      const cur = bones[stack[stack.length - 1]];
      cur.channels = t.slice(2);
      continue;
    }

    if (t[0] === '}') { stack.pop(); continue; }
    if (t[0] === 'HIERARCHY') continue;
  }

  // MOTION 段
  let frameTime = 1 / 30;
  let frames = 0;
  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    if (/^Frames:/i.test(line)) { frames = parseInt(line.split(':')[1], 10); continue; }
    if (/^Frame Time:/i.test(line)) { frameTime = parseFloat(line.split(':')[1]); i++; break; }
  }

  const nums = [];
  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    for (const s of line.split(/\s+/)) {
      const v = parseFloat(s);
      if (Number.isFinite(v)) nums.push(v);
    }
  }

  const stride = bones.reduce((a, b) => a + b.channels.length, 0);
  const total = Math.floor(nums.length / stride);
  if (frames && total !== frames) {
    // 以真实数据为准，只提示
  }
  return { bones, byName, frameTime, stride, data: nums, frames: total };
}

/* 按通道顺序组装局部四元数：q = q_c0 * q_c1 * q_c2 ...（与 three BVHLoader 一致） */
const AXIS = { x: new THREE.Vector3(1, 0, 0), y: new THREE.Vector3(0, 1, 0), z: new THREE.Vector3(0, 0, 1) };
const _tq = new THREE.Quaternion();
const DEG = Math.PI / 180;

/* 欧拉角连续化：同一旋转有多组 XYZ 欧拉表示，
 * 挑与上一帧最接近的一组，避免渲染端线性插值时出现整圈甩动。
 * 顺带处理万向锁（|cos y| ≈ 0）附近 x/z 可互相补偿的问题。 */
function decomposeContinuous(q, prev) {
  const e = new THREE.Euler().setFromQuaternion(q, 'XYZ');
  let bx = e.x / DEG, by = e.y / DEG, bz = e.z / DEG;

  if (!prev) return [bx, by, bz];

  const cands = [];
  for (const flip of [0, 1]) {
    const x0 = bx + (flip ? 180 : 0);
    const y0 = flip ? 180 - by : by;
    const z0 = bz + (flip ? 180 : 0);
    for (const kx of [-720, -360, 0, 360, 720]) {
      for (const kz of [-720, -360, 0, 360, 720]) {
        cands.push([x0 + kx, y0, z0 + kz]);
      }
    }
    // 万向锁附近 x/z 可反向滑动补偿，给一个对齐上一帧的候选
    if (Math.abs(Math.cos(by * DEG)) < 0.06) {
      const c = (prev[2] - z0 + prev[0] - x0) / 2;
      if (Math.abs(c) < 90) cands.push([x0 + c, y0, z0 - c]);   // 只在局部补偿，避免无限漂移
    }
  }

  let best = null;
  let bestCost = Infinity;
  for (const c of cands) {
    // 等价性校验（避免挑到别的旋转）
    const tq = new THREE.Quaternion().setFromEuler(new THREE.Euler(c[0] * DEG, c[1] * DEG, c[2] * DEG, 'XYZ'));
    if (Math.abs(tq.dot(q)) < 0.9995) continue;
    const cost = Math.max(Math.abs(c[0] - prev[0]), Math.abs(c[1] - prev[1]), Math.abs(c[2] - prev[2]));
    if (cost < bestCost) { bestCost = cost; best = c; }
  }
  if (bestCost < Infinity) {
    // 把数值收敛到 ±540，避免无意义地累加到几千度（加减 360 不改变旋转）
    for (const i of [0, 2]) {
      while (best[i] > 540) best[i] -= 360;
      while (best[i] < -540) best[i] += 360;
    }
  }
  return best || [bx, by, bz];
}

function localQuats(bvh, frameIdx) {
  const base = frameIdx * bvh.stride;
  const out = [];
  let p = base;
  for (const b of bvh.bones) {
    const q = new THREE.Quaternion();
    for (const ch of b.channels) {
      if (ch.endsWith('rotation')) {
        const ax = ch[0].toLowerCase();
        _tq.setFromAxisAngle(AXIS[ax], bvh.data[p] * DEG);
        q.multiply(_tq);
      }
      p++;
    }
    out.push(q);
  }
  return out;
}

function worldQuats(bvh, local) {
  const world = new Array(bvh.bones.length);
  for (const b of bvh.bones) {
    const par = b.parent >= 0 ? world[b.parent] : null;
    world[b.index] = par ? par.clone().multiply(local[b.index]) : local[b.index].clone();
  }
  return world;
}

/* ============================================================ VRM 解析 */
function readVrmHumanoid(file) {
  const buf = fs.readFileSync(file);
  if (buf.readUInt32LE(0) !== 0x46546c67) throw new Error('不是 GLB/VRM 容器: ' + file);
  const jsonLen = buf.readUInt32LE(12);
  const gltf = JSON.parse(buf.slice(20, 20 + jsonLen).toString('utf8'));

  const ext = gltf.extensions || {};
  const map = {};
  if (ext.VRMC_vrm?.humanoid?.humanBones) {
    for (const [k, v] of Object.entries(ext.VRMC_vrm.humanoid.humanBones)) map[k] = v.node;
  } else if (ext.VRM?.humanoid?.humanBones) {
    for (const v of ext.VRM.humanoid.humanBones) map[v.bone] = v.node;
  }
  const nodes = gltf.nodes || [];
  const parentOf = new Array(nodes.length).fill(-1);
  nodes.forEach((n, i) => (n.children || []).forEach((c) => (parentOf[c] = i)));

  const rest = {};     // humanoid 名 -> { node, q, t, parent }
  for (const [bone, idx] of Object.entries(map)) {
    const n = nodes[idx] || {};
    const r = n.rotation || [0, 0, 0, 1];
    rest[bone] = {
      node: idx,
      name: n.name || bone,
      q: new THREE.Quaternion(r[0], r[1], r[2], r[3]),
      t: new THREE.Vector3(...(n.translation || [0, 0, 0])),
      parentNode: parentOf[idx]
    };
  }

  // 全节点表：算"某骨到某后代的位移向量"要穿过未映射的中间节点
  const nodeT = nodes.map((n) => new THREE.Vector3(...(n.translation || [0, 0, 0])));
  const nodeQ = nodes.map((n) => {
    const r = n.rotation || [0, 0, 0, 1];
    return new THREE.Quaternion(r[0], r[1], r[2], r[3]);
  });

  /** 目标骨 from 到 to（to 为 from 的后代）的累积位移，表达在 from 的局部坐标系里 */
  function dispInFrame(fromNode, toNode) {
    const v = new THREE.Vector3();
    let p = toNode;
    let guard = 0;
    while (p >= 0 && p !== fromNode && guard++ < 64) {
      v.add(nodeT[p]);
      // 中间节点的静息旋转（humanoid 节点都是单位阵，这里保险起见仍应用）
      const q = nodeQ[p];
      if (q.w !== 1 || q.x || q.y || q.z) v.applyQuaternion(q.clone().invert());
      p = parentOf[p];
    }
    return v;
  }

  return {
    bones: rest,
    nodeT,
    nodeQ,
    parentOf,
    nodeToBone: Object.fromEntries(Object.entries(map).map(([k, v]) => [v, k])),
    dispInFrame
  };
}

/* ============================================================ 全局修正 C */
// 这套 BVH 的绑定是"扁平绑定"：静息时每根骨沿本地 +X 排布，真正的人形姿态全在通道里。
// 所以"骨骼朝向"一律取 W(骨) * +X，而不是拿 OFFSET 当方向。
const XAXIS = new THREE.Vector3(1, 0, 0);

function computeGlobalFix(bvh, vrm) {
  const need = ['LowerLeg_L', 'LowerLeg_R', 'UpperArm_L', 'UpperArm_R'];
  for (const n of need) if (!bvh.byName.has(n)) return { q: new THREE.Quaternion(), basis: null, missing: n };

  const upAcc = new THREE.Vector3();
  const sideAcc = new THREE.Vector3();
  const frames = Math.min(bvh.frames, 240);

  // 骨段方向 = 父骨世界旋转 × 本骨 OFFSET（标准 BVH 约定）
  for (let f = 0; f < frames; f++) {
    const world = worldQuats(bvh, localQuats(bvh, f));
    const segDir = (name) => {
      const b = bvh.byName.get(name);
      const p = b.parent >= 0 ? world[b.parent] : new THREE.Quaternion();
      return new THREE.Vector3(...b.offset).normalize().applyQuaternion(p);
    };
    // 大腿（小腿的入射段）朝下 → 取反为"上"
    const up = segDir('LowerLeg_L').add(segDir('LowerLeg_R')).multiplyScalar(-0.5);
    if (up.lengthSq() < 1e-8) continue;
    up.normalize();
    // 上臂入射段（肩→上臂）朝外：左减右 ≈ 角色左手方向
    const side = segDir('UpperArm_L').sub(segDir('UpperArm_R'));
    if (side.lengthSq() < 1e-8) continue;
    side.normalize();
    side.addScaledVector(up, -side.dot(up));
    if (side.lengthSq() < 1e-8) continue;
    side.normalize();
    upAcc.add(up);
    sideAcc.add(side);
  }

  const up = upAcc.normalize();
  // 只校正"倾斜"到竖直，不校正朝向：
  // 朝向是动画本身的一部分（walk_left 就该朝左走），而且左右方向在转身类动作里平均后会退化。
  return { q: new THREE.Quaternion().setFromUnitVectors(up, new THREE.Vector3(0, 1, 0)).normalize(), basis: { up: up.toArray() } };
}

/* ============================================================ 单文件转换 */
function convert(srcFile, vrm) {
  const text = fs.readFileSync(srcFile, 'utf8');
  const bvh = parseBvh(text);
  const fix = computeGlobalFix(bvh, vrm);

  const mapped = bvh.bones
    .map((b) => ({ src: b, tgt: BONE_MAP[b.name] }))
    .filter((m) => m.tgt && vrm.bones[m.tgt]);

  if (!mapped.length) throw new Error('没有任何骨骼能映射到 VRM humanoid');

  // 目标父级（最近的一个已映射祖先）—— 中间未映射节点是单位旋转，不影响朝向
  const tgtParent = {};
  const tgtChildren = {};
  for (const m of mapped) {
    let p = vrm.parentOf[vrm.bones[m.tgt].node];
    let found = null;
    let guard = 0;
    while (p >= 0 && guard++ < 64) {
      const bn = vrm.nodeToBone[p];
      if (bn && vrm.bones[bn]) { found = bn; break; }
      p = vrm.parentOf[p];
    }
    tgtParent[m.tgt] = found;
    if (found) (tgtChildren[found] ||= []).push(m.tgt);
  }

  /* ---- 每骨轴向修正 K ----
   * 需要满足：K · (目标骨段方向) = (源骨段方向)，对所有子骨尽可能同时成立。
   * 一根骨有多个子骨时（hips 有 spine+双髋、chest 有 neck+双肩），
   * 逐个取最小旋转再平均是错的，得用两组正交基底做精确匹配：
   *   K = B_src · B_tgtᵀ
   * 只有一个子骨时退化为最小旋转。 */
  const K = {};
  const pairsFor = {};
  for (const m of mapped) {
    const kids = bvh.bones.filter((c) => c.parent === m.src.index && BONE_MAP[c.name] && vrm.bones[BONE_MAP[c.name]]);
    const pairs = [];
    for (const c of kids) {
      const o = new THREE.Vector3(...c.offset);
      if (o.lengthSq() < 1e-10) continue;
      const tgtBone = BONE_MAP[c.name];
      const disp = vrm.dispInFrame(vrm.bones[m.tgt].node, vrm.bones[tgtBone].node);
      if (disp.lengthSq() < 1e-10) continue;
      pairs.push([disp.normalize(), o.normalize()]);
    }
    pairsFor[m.tgt] = pairs;
  }

  for (const m of mapped) {
    const pairs = pairsFor[m.tgt] || [];
    if (!pairs.length) {
      // 叶子骨（手/脚趾/头）：没有子段可约束，沿父骨的修正走
      const par = tgtParent[m.tgt];
      K[m.tgt] = par && K[par] ? K[par].clone() : new THREE.Quaternion();
      continue;
    }
    if (pairs.length === 1) {
      K[m.tgt] = new THREE.Quaternion().setFromUnitVectors(pairs[0][0], pairs[0][1]).normalize();
      continue;
    }
    // 选一对尽量不平行的基底
    const [t0, o0] = pairs[0];
    let best = null;
    let bestAbs = 1;
    for (let k = 1; k < pairs.length; k++) {
      const d = Math.abs(pairs[k][0].dot(t0));
      if (d < bestAbs) { bestAbs = d; best = pairs[k]; }
    }
    if (!best) {
      K[m.tgt] = new THREE.Quaternion().setFromUnitVectors(pairs[0][0], pairs[0][1]).normalize();
      continue;
    }
    const [t1, o1] = best;
    const t1p = t1.clone().addScaledVector(t0, -t1.dot(t0)).normalize();
    const o1p = o1.clone().addScaledVector(o0, -o1.dot(o0)).normalize();
    const Bt = new THREE.Matrix4().makeBasis(t0, t1p, new THREE.Vector3().crossVectors(t0, t1p));
    const Bo = new THREE.Matrix4().makeBasis(o0, o1p, new THREE.Vector3().crossVectors(o0, o1p));
    const Kmat = new THREE.Matrix4().multiplyMatrices(Bo, Bt.clone().transpose());
    K[m.tgt] = new THREE.Quaternion().setFromRotationMatrix(Kmat).normalize();
  }

  const step = STEP;
  const outFrames = [];
  const prevQ = {};
  const prevR = {};
  let srcFps = 1 / bvh.frameTime || 30;
  const keepFps = FPS || srcFps;
  // 源帧率与目标帧率不一致时按比例抽帧
  const ratio = keepFps / srcFps;
  const pickIdx = [];
  if (Math.abs(ratio - 1) < 1e-3) {
    for (let f = 0; f < bvh.frames; f += step) pickIdx.push(f);
  } else {
    const n = Math.floor((bvh.frames - 1) * ratio) + 1;
    for (let k = 0; k < n; k++) pickIdx.push(Math.min(bvh.frames - 1, Math.round(k / ratio)));
  }

  /* ---- 链式最短弧对齐 ----
   * 每骨单独的轴向修正 K 只能保证「骨段朝向」对，绕骨轴那一圈是任选的：
   * 实测右大腿/右肩比左半边多拧了约 180°，蒙皮被拧翻 —— 这是「人物畸形」的根因。
   * 改成：根骨（hips）用一次全局修正 Kg 定住整体朝向与手性，
   * 其余骨逐级用「静息子骨方向 → 目标子骨方向」的最短弧求局部旋转。
   * 最短弧 = 零额外自转，左右对称，也不会出现 ±180 的表示翻转。 */
  const CHILD = {
    hips: 'spine', spine: 'chest', chest: 'neck', neck: 'head',
    leftShoulder: 'leftUpperArm', rightShoulder: 'rightUpperArm',
    leftUpperArm: 'leftLowerArm', rightUpperArm: 'rightLowerArm',
    leftLowerArm: 'leftHand', rightLowerArm: 'rightHand',
    leftUpperLeg: 'leftLowerLeg', rightUpperLeg: 'rightLowerLeg',
    leftLowerLeg: 'leftFoot', rightLowerLeg: 'rightFoot',
    leftFoot: 'leftToes', rightFoot: 'rightToes'
  };
  const ROOT = 'hips';
  const Kg = (K[ROOT] || new THREE.Quaternion()).clone().normalize();

  // 父在子前的拓扑顺序（每帧行顺序也按这个来）
  const boneOrder = [];
  (function walk(t) { boneOrder.push(t); (tgtChildren[t] || []).forEach(walk); })(ROOT);

  const srcOf = {};
  for (const m of mapped) srcOf[m.tgt] = m.src;

  // 目标骨局部系里的「首选子骨」静息方向
  const restChildDir = {};
  // 对应源骨架里的子骨（用来取它的 offset）
  const srcChildOf = {};
  for (const m of mapped) {
    const c = CHILD[m.tgt];
    if (!c || !vrm.bones[c]) continue;
    const disp = vrm.dispInFrame(vrm.bones[m.tgt].node, vrm.bones[c].node);
    if (disp.lengthSq() < 1e-10) continue;
    restChildDir[m.tgt] = disp.normalize();
    const cb = bvh.bones.find((x) => x.parent === m.src.index && BONE_MAP[x.name] === c);
    if (cb) srcChildOf[m.tgt] = cb;
  }

  for (const f of pickIdx) {
    const local = localQuats(bvh, f);
    const world = worldQuats(bvh, local);

    // 源骨段世界方向（已施加 C 的竖直修正）
    const srcDir = {};
    for (const t in srcChildOf) {
      const o = new THREE.Vector3(...srcChildOf[t].offset);
      if (o.lengthSq() < 1e-12) continue;
      srcDir[t] = o.normalize().applyQuaternion(world[srcOf[t].index]).applyQuaternion(fix.q).normalize();
    }

    const tgtWorld = {};
    const row = [];
    for (const b of boneOrder) {
      const par = tgtParent[b];
      const parentWorld = par ? tgtWorld[par] : null;
      let R;
      if (!par) {
        // 根骨：整体朝向（含左右手性与转向）由全局修正定住
        R = fix.q.clone().multiply(world[srcOf[b].index]).multiply(Kg);
      } else if (srcDir[b] && restChildDir[b]) {
        // 子骨方向在父系下的目标
        const want = srcDir[b].clone().applyQuaternion(parentWorld.clone().invert()).normalize();
        /* rotation-minimizing 传递：不从静息方向直接求最短弧（那样在「子骨方向接近反向」时
         * 轴向不定，单帧自转可达 90°+，表现为贴图/蒙皮突然拧一下），
         * 而是在上一帧的姿态上叠加一个「很小的」增量旋转去对准目标方向，天然连续。 */
        const prev = prevR[b];
        if (prev) {
          const cur = restChildDir[b].clone().applyQuaternion(prev).normalize();
          const dq = new THREE.Quaternion().setFromUnitVectors(cur, want);
          R = dq.multiply(prev);
        } else {
          R = new THREE.Quaternion().setFromUnitVectors(restChildDir[b], want);
        }
        prevR[b] = R.clone();
      } else {
        // 叶子骨（头/手/脚趾）：没有子段可约束，沿用同一个全局映射，只取它相对父骨的增量
        R = parentWorld.clone().invert().multiply(fix.q.clone().multiply(world[srcOf[b].index]).multiply(Kg));
      }
      if (!R.w && !R.x && !R.y && !R.z) R.set(0, 0, 0, 1);
      tgtWorld[b] = parentWorld ? parentWorld.clone().multiply(R) : R.clone();

      // 渲染端做 restQ * q，所以先除掉静息旋转
      const rel = vrm.bones[b].q.clone().invert().multiply(R).normalize();
      // 四元数半球连续化（同一旋转取更接近上一帧的那一半，播放端 slerp 不会绕远路）
      const pq = prevQ[b];
      if (pq && rel.dot(pq) < 0) rel.set(-rel.x, -rel.y, -rel.z, -rel.w);
      prevQ[b] = rel.clone();
      row.push(+rel.x.toFixed(6), +rel.y.toFixed(6), +rel.z.toFixed(6), +rel.w.toFixed(6));
    }
    outFrames.push(row);
  }

  const params = boneOrder.slice();

  /* ---- 调试：逐骨打印 K 与首帧朝向误差 ---- */
  if (has('debug')) {
    const f = Math.min(bvh.frames - 1, Number(arg('frame', 0)) || 0);
    const local = localQuats(bvh, f);
    const world = worldQuats(bvh, local);
    console.log(`\n[debug] 帧 ${f}`);
    console.log('骨'.padEnd(16), 'K(度)'.padEnd(22), '源段方向→目标段方向 误差');
    const tw = {};
    for (const m of mapped) tw[m.tgt] = fix.q.clone().multiply(world[m.src.index]).multiply(K[m.tgt]);
    for (const m of mapped) {
      const b = m.src;
      const par = b.parent >= 0 ? world[b.parent] : new THREE.Quaternion();
      const sdir = new THREE.Vector3(...b.offset).normalize().applyQuaternion(par).applyQuaternion(fix.q);
      const p = vrm.parentOf[vrm.bones[m.tgt].node];
      const tvec = p >= 0 ? vrm.dispInFrame(p, vrm.bones[m.tgt].node) : new THREE.Vector3(0, 1, 0);
      const twp = tgtParent[m.tgt] ? tw[tgtParent[m.tgt]] : new THREE.Quaternion();
      const tdir = tvec.normalize().applyQuaternion(twp);
      const err = THREE.MathUtils.radToDeg(Math.acos(THREE.MathUtils.clamp(sdir.dot(tdir), -1, 1)));
      const ke = new THREE.Euler().setFromQuaternion(K[m.tgt], 'XYZ');
      console.log(
        m.src.name.padEnd(16),
        [ke.x / DEG, ke.y / DEG, ke.z / DEG].map((v) => v.toFixed(1).padStart(6)).join(',').padEnd(22),
        '源(' + [sdir.x, sdir.y, sdir.z].map((v) => v.toFixed(2)).join(',') + ')',
        '→(' + [tdir.x, tdir.y, tdir.z].map((v) => v.toFixed(2)).join(',') + ')',
        err.toFixed(1) + '°'
      );
    }
  }

  const fixEuler = new THREE.Euler().setFromQuaternion(fix.q, 'XYZ');
  return {
    json: {
      format: 'quat',
      name: path.basename(srcFile, '.bvh'),
      source: srcFile,
      vrm: path.basename(VRM),
      fps: +keepFps.toFixed(3),
      interval_ms: +(1000 / keepFps).toFixed(3),
      frame_count: outFrames.length,
      duration_ms: Math.round((outFrames.length * 1000) / keepFps),
      global_fix_deg: [fixEuler.x / DEG, fixEuler.y / DEG, fixEuler.z / DEG].map((v) => +v.toFixed(2)),
      bones: mapped.map((m) => m.src.name + '→' + m.tgt),
      params,
      values: outFrames
    },
    stats: { bvh, fix, mapped, K }
  };
}

/* ============================================================ 主流程 */
function listSources() {
  if (SRCFILE) return [SRCFILE];
  if (!SRCDIR) throw new Error('需要 --in <file.bvh> 或 --dir <目录>');
  let files = fs.readdirSync(SRCDIR).filter((f) => f.toLowerCase().endsWith('.bvh')).map((f) => path.join(SRCDIR, f));
  if (ONLY) {
    const want = String(ONLY).split(',').map((s) => s.trim().toLowerCase());
    files = files.filter((f) => want.some((w) => path.basename(f, '.bvh').toLowerCase().includes(w)));
  }
  return files.sort();
}

const vrm = readVrmHumanoid(VRM);

fs.mkdirSync(OUTDIR, { recursive: true });
const files = listSources();
let ok = 0, fail = 0;

for (const f of files) {
  const t0 = Date.now();
  try {
    const { json, stats } = convert(f, vrm);
    const out = path.join(OUTDIR, json.name + '.json');
    fs.writeFileSync(out, JSON.stringify(json));
    const size = (fs.statSync(out).size / 1024).toFixed(0);
    const fixDeg = json.global_fix_deg.map((v) => v.toFixed(1) + '°').join(',');
    console.log(
      `✓ ${json.name.padEnd(28)} ${String(json.frame_count).padStart(5)}帧 ` +
      `${(json.duration_ms / 1000).toFixed(1).padStart(6)}s  ${String(json.params.length).padStart(2)}骨 ` +
      `${String(size).padStart(5)}KB  C=(${fixDeg})  ${Date.now() - t0}ms`
    );
    ok++;
  } catch (e) {
    console.log(`✗ ${path.basename(f)}  ${e.message}`);
    fail++;
  }
}

console.log(`\n完成 ${ok} 个，失败 ${fail} 个 → ${OUTDIR}`);