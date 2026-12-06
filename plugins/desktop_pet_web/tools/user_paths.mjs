// user_paths.mjs —— 用户数据目录的统一解析（node 侧工具用）
//
// 规则与 main.js 保持一致：
//   PET_USER_ROOT 环境变量 > config.json 的 userRoot > E:\appdata\desktop_pet_web
// 用户数据（settings.json / userdata / mpl / pet.log）都放在这里，不再写进插件目录。

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(path.join(ROOT, 'config.json'), 'utf8')); } catch (_) {}

export const USER_ROOT = path.resolve(
  process.env.PET_USER_ROOT || cfg.userRoot || 'E:\\appdata\\desktop_pet_web'
);
export const USER_MPL = path.join(USER_ROOT, 'mpl');

export function ensureMplDir() {
  try { fs.mkdirSync(USER_MPL, { recursive: true }); } catch (_) {}
  return USER_MPL;
}

/** 相对路径落到用户 mpl 目录，绝对路径原样返回 */
export function mplPath(p) {
  return path.isAbsolute(String(p)) ? String(p) : path.join(ensureMplDir(), String(p));
}