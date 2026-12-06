// stream2vrma.mjs —— 把 bvh2stream 产出的 json 帧数据（restQ 相对旋转）打包成 .vrma
//
//   node tools/stream2vrma.mjs --in "E:\3d-animations\cmu_stream\dance_cmu01.json"
//   node tools/stream2vrma.mjs --dir "E:\3d-animations\cmu_stream" --out "E:\3d-animations\vrma" --fps 30
//
// 原理：
//   json.values 里存的是 rel = restQ^-1 * R（相对静息姿态的局部旋转），正好等于
//   VRM Animation 里该骨骼局部四元数相对 T-pose 的增量。VRMA 节点自身保持单位旋转，
//   加载器算出的世界静息矩阵就是单位阵，轨道的值原样落到目标骨骼的归一化局部旋转上，
//   与渲染端 node.quaternion = restQ * rel 等价。
//
//   所以这里不需要 VRM 模型，纯几何封装：
//   一个 Armature 根节点 + N 个骨骼节点（扁平），每个骨骼一条 rotation 轨道。

import fs from 'node:fs';
import path from 'node:path';

const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};

const SRC = arg('in', null);
const SRCDIR = arg('dir', null);
const OUTDIR = arg('out', 'E:\\3d-animations\\vrma');
const FPS = Number(arg('fps', 0)) || 0;      // 0 = 沿用 json 里的 fps
const PREFIX = arg('prefix', '');

/* ------------------------------------------------------------ GLB 封装 */
function writeGlb(file, gltf, bin) {
  let jsonStr = JSON.stringify(gltf);
  while (Buffer.byteLength(jsonStr) % 4 !== 0) jsonStr += ' ';
  const jsonBuf = Buffer.from(jsonStr, 'utf8');
  const binBuf = Buffer.alloc(Math.ceil(bin.length / 4) * 4);
  bin.copy(binBuf, 0);

  const total = 12 + 8 + jsonBuf.length + 8 + binBuf.length;
  const head = Buffer.alloc(12);
  head.writeUInt32LE(0x46546c67, 0);
  head.writeUInt32LE(2, 4);
  head.writeUInt32LE(total, 8);

  const c0 = Buffer.alloc(8);
  c0.writeUInt32LE(jsonBuf.length, 0);
  c0.writeUInt32LE(0x4e4f534a, 4);

  const c1 = Buffer.alloc(8);
  c1.writeUInt32LE(binBuf.length, 0);
  c1.writeUInt32LE(0x004e4942, 4);

  fs.writeFileSync(file, Buffer.concat([head, c0, jsonBuf, c1, binBuf]));
}

/* ------------------------------------------------------- json → vrma */
function convert(file) {
  const data = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (data.format !== 'quat') throw new Error('只支持 format=quat 的帧数据');

  const bones = data.params;
  const N = bones.length;
  const stride = N * 4;
  const srcFrames = data.frame_count;
  const srcFps = data.fps || 30;
  const fps = FPS || srcFps;

  // 抽帧：源帧率高于目标帧率时按比例取样
  const idx = [];
  if (Math.abs(fps - srcFps) < 1e-6) {
    for (let i = 0; i < srcFrames; i++) idx.push(i);
  } else {
    const n = Math.max(1, Math.round((srcFrames - 1) * fps / srcFps) + 1);
    for (let k = 0; k < n; k++) idx.push(Math.min(srcFrames - 1, Math.round(k * srcFps / fps)));
  }
  const T = idx.length;

  // ---- 二进制：时间列 + 每骨四元数列
  const times = new Float32Array(T);
  for (let i = 0; i < T; i++) times[i] = i / fps;

  const quats = bones.map(() => new Float32Array(T * 4));
  let prev = new Array(N).fill(null);
  for (let i = 0; i < T; i++) {
    const row = data.values[idx[i]];
    for (let b = 0; b < N; b++) {
      let x = row[b * 4], y = row[b * 4 + 1], z = row[b * 4 + 2], w = row[b * 4 + 3];
      const len = Math.hypot(x, y, z, w) || 1;
      x /= len; y /= len; z /= len; w /= len;
      // 半球连续化，避免 slerp 绕远路
      const p = prev[b];
      if (p && x * p[0] + y * p[1] + z * p[2] + w * p[3] < 0) { x = -x; y = -y; z = -z; w = -w; }
      prev[b] = [x, y, z, w];
      quats[b][i * 4] = x; quats[b][i * 4 + 1] = y; quats[b][i * 4 + 2] = z; quats[b][i * 4 + 3] = w;
    }
  }

  const chunks = [Buffer.from(times.buffer)];
  const views = [{ buffer: 0, byteOffset: 0, byteLength: times.byteLength }];
  let offset = times.byteLength;
  for (const q of quats) {
    chunks.push(Buffer.from(q.buffer));
    views.push({ buffer: 0, byteOffset: offset, byteLength: q.byteLength });
    offset += q.byteLength;
  }
  const bin = Buffer.concat(chunks);

  // ---- glTF 结构
  const nodes = [{ name: 'Armature', children: bones.map((_, i) => i + 1) }];
  const humanBones = {};
  bones.forEach((name, i) => {
    nodes.push({ name });
    humanBones[name] = { node: i + 1 };
  });

  const accessors = [{
    bufferView: 0, componentType: 5126, count: T, type: 'SCALAR',
    min: [0], max: [times[T - 1]]
  }];
  const samplers = [];
  const channels = [];
  for (let b = 0; b < N; b++) {
    accessors.push({ bufferView: b + 1, componentType: 5126, count: T, type: 'VEC4' });
    samplers.push({ input: 0, output: b + 1, interpolation: 'LINEAR' });
    channels.push({ sampler: b, target: { node: b + 1, path: 'rotation' } });
  }

  const gltf = {
    asset: { version: '2.0', generator: 'desktop_pet_web stream2vrma' },
    extensionsUsed: ['VRMC_vrm_animation'],
    extensions: {
      VRMC_vrm_animation: {
        specVersion: '1.0',
        humanoid: { humanBones }
      }
    },
    scene: 0,
    scenes: [{ nodes: [0] }],
    nodes,
    animations: [{ name: path.basename(file, '.json'), channels, samplers }],
    accessors,
    bufferViews: views,
    buffers: [{ byteLength: bin.length }]
  };

  const out = path.join(OUTDIR, PREFIX + path.basename(file, '.json') + '.vrma');
  writeGlb(out, gltf, bin);
  return { out, T, N, duration: times[T - 1] };
}

/* ------------------------------------------------------------------ 主流程 */
if (!SRC && !SRCDIR) {
  console.error('用法: node tools/stream2vrma.mjs --in <json> | --dir <目录> [--out <目录>] [--fps 30] [--prefix X_]');
  process.exit(1);
}
fs.mkdirSync(OUTDIR, { recursive: true });

let files = [];
if (SRCDIR) files = fs.readdirSync(SRCDIR).filter((f) => /\.json$/i.test(f)).map((f) => path.join(SRCDIR, f));
else files = [SRC];

let ok = 0, fail = 0;
for (const f of files) {
  try {
    const r = convert(f);
    ok++;
    console.log(`OK   ${path.basename(r.out)}  ${r.T}帧 ${r.N}骨 ${r.duration.toFixed(2)}s`);
  } catch (e) {
    fail++;
    console.log(`FAIL ${path.basename(f)}  ${e.message}`);
  }
}
console.log(`\n完成 ${ok} 个，失败 ${fail} 个 → ${OUTDIR}`);