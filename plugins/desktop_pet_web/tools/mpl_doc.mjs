// mpl_doc.mjs —— 把 MPL 规格同步进 tool.yaml 的工具声明
//
// 唯一来源：tools/mpl_spec.mjs 的 SPEC。
// 目标：tool.yaml 里 【MPL-DOC:BEGIN】…【MPL-DOC:END】 之间的内容。
//
//   node tools/mpl_doc.mjs            # 重写 tool.yaml 里那段
//   node tools/mpl_doc.mjs --check    # 只检查是否同步（退出码 0 同步 / 2 不同步）
//
// 改语法的流程：改 tools/mpl_spec.mjs → 跑 mpl_doc → 跑 `nl2mpl --check mpl/wave3s.mpl` 确认示例仍可编译。

import fs from 'node:fs';
import { SPEC } from './mpl_spec.mjs';

const YAML = 'tool.yaml';
const BEGIN = '【MPL-DOC:BEGIN】';
const END = '【MPL-DOC:END】';
const IND = '  ';

const raw = fs.readFileSync(YAML, 'utf8');
const eol = raw.includes('\r\n') ? '\r\n' : '\n';
const lines = raw.split(/\r?\n/);

const i = lines.findIndex((l) => l.includes(BEGIN));
const j = lines.findIndex((l) => l.includes(END));
if (i < 0 || j < i) {
  console.error(`[mpl_doc] ${YAML} 里找不到 ${BEGIN} / ${END} 标记对`);
  process.exit(1);
}

const head = IND + BEGIN + '（由 node tools/mpl_doc.mjs 从 tools/mpl_spec.mjs 生成，勿手改）';
const body = SPEC.split('\n').map((l) => (l.trim() ? IND + l : ''));
const out = [...lines.slice(0, i), head, ...body, ...lines.slice(j)].join(eol);

if (process.argv.includes('--check')) {
  if (out === raw) {
    console.log(`[mpl_doc] 已同步（${body.length} 行）`);
    process.exit(0);
  }
  console.error('[mpl_doc] 不同步：mpl_spec.mjs 改了但没跑 mpl_doc.mjs');
  process.exit(2);
}

if (out === raw) {
  console.log('[mpl_doc] 无变化');
} else {
  fs.writeFileSync(YAML, out, 'utf8');
  console.log(`[mpl_doc] 已写入 ${YAML}（${body.length} 行）`);
}