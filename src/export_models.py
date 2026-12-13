#!/usr/bin/env python3
"""把盲解析逐序产出的中间 STEP 汇总成模型库（默认 out/models/）。

只做文件复制与索引，不调用 FreeCAD，纯标准库。

用法：
  .venv/Scripts/python.exe src/export_models.py
  .venv/Scripts/python.exe src/export_models.py --out out/models --parts 定位销轴 柱塞

选 run 规则：对每个工件扫描 out/blind/<工件>/runN/replay/verify.json，
按 verdict 优先级 exact > exact_with_assumptions > out_of_scope >
incomplete > mismatch 取最好的一版；同一优先级取 runN 最大（规则最新）的一版。
没有 verify.json 的运行（中途停止、未进重演）不参与选取。
"""
import argparse
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLIND = os.path.join(ROOT, 'out', 'blind')

VERDICT_RANK = {
    'exact': 5,
    'exact_with_assumptions': 4,
    'out_of_scope': 3,
    'incomplete': 2,
    'mismatch': 1,
}

VERDICT_NOTE = {
    'exact': '末态与成品逐项一致，无未执行动作、无已启用假设',
    'exact_with_assumptions': '末态与成品逐项一致，但依赖已记录的假设',
    'out_of_scope': '有工序超出动作词表；本件不作通过/不通过的判定',
    'incomplete': '有动作未执行（pending / 跳过），末态不完整',
    'mismatch': '末态与成品几何不一致',
}


def load_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def run_no(name):
    # 最好的一版目录名带「（最好）」后缀（用户要求，方便在资源管理器里找），
    # 解析时先剥掉后缀再取 runN。
    base = name
    for marker in ('（最好）', '_best'):
        if base.endswith(marker):
            base = base[:-len(marker)]
            break
    if not (base.startswith('run') and base[3:].isdigit()):
        return None
    return int(base[3:])


def find_runs(part_dir):
    runs = []
    for name in os.listdir(part_dir):
        n = run_no(name)
        if n is None:
            continue
        run_dir = os.path.join(part_dir, name)
        verify = os.path.join(run_dir, 'replay', 'verify.json')
        assembled = os.path.join(run_dir, 'stepwise', 'assembled.json')
        if not (os.path.isfile(verify) and os.path.isfile(assembled)):
            continue
        try:
            verdict = load_json(verify).get('verdict')
        except (OSError, ValueError):
            continue
        if verdict not in VERDICT_RANK:
            continue
        runs.append({'run': name, 'no': n, 'rank': VERDICT_RANK[verdict],
                     'verdict': verdict, 'run_dir': run_dir,
                     'best': name.endswith('（最好）')})
    return runs


def pick_run(runs):
    if not runs:
        return None
    # 目录名带「（最好）」的是人工选定的交付版，优先于自动排序：
    # 活塞杆 run23（几何全对但 incomplete）与连杆螺钉 run29（体积 +0.63%）
    # 在纯结论排序里都排不过早期 out_of_scope 的 run1。
    return sorted(runs, key=lambda r: (r.get('best'), r['rank'], r['no']),
                  reverse=True)[0]


def export_part(part, picked, out_root):
    run_dir = picked['run_dir']
    stepwise = os.path.join(run_dir, 'stepwise')
    replay = os.path.join(run_dir, 'replay')
    # 以「最终接受并验证」的 operations.json 为准。逐序组装的 assembled.json
    # 在终检修表时可能被整份重写（定位销轴 run61 只差 note，柱塞 run31 动作数
    # 不同，连杆螺钉 op9 的工艺凸台端相反），中间 STEP 必须和 verify.json
    # 出自同一条链。
    ops_path = os.path.join(run_dir, part + '.operations.json')
    ops_obj = load_json(ops_path)
    unsupported = {str(o.get('no')): o.get('unsupported_reason')
                   for o in ops_obj.get('ops', []) if o.get('unsupported')}
    # replay/summary.json 记录每序执行前后的体积：用它区分「真的改变了几何」
    # 与「只是重演走了一遍」（中性序、空操作、跳过）。
    vol = {}
    summary_path = os.path.join(replay, 'summary.json')
    if os.path.isfile(summary_path):
        for row in load_json(summary_path).get('ops', []):
            vol[str(row.get('no'))] = (row.get('volume_before'),
                                       row.get('volume_after'),
                                       row.get('applied_actions'))

    part_out = os.path.join(out_root, part)
    os.makedirs(part_out, exist_ok=True)

    ops_out = []
    prev_step = None
    for op in ops_obj.get('ops', []):
        no = str(op.get('no'))
        width = 3 if len(no) >= 3 else 2
        fname = 'op%s.step' % no.zfill(width)
        dst = os.path.join(part_out, fname)
        src = os.path.join(replay, 'op_%s.step' % no)
        entry = {
            'no': no,
            'name': op.get('name'),
            'kind': op.get('kind'),
            'actions': len(op.get('actions') or []),
            'unsupported': bool(op.get('unsupported')),
            'step': None,
            'state_unchanged': False,
        }
        copied = False
        if os.path.isfile(src):
            shutil.copy2(src, dst)
            copied = True
        elif prev_step is None:
            # 首序没有可继承的实体：逐序链第 1 序的 final.step 就是毛坯态。
            fallback = os.path.join(stepwise, 'op_%s' % no, 'final.step')
            if os.path.isfile(fallback):
                shutil.copy2(fallback, dst)
                copied = True
        if copied:
            entry['step'] = os.path.join(part, fname)
            prev_step = entry['step']
        elif prev_step is not None:
            # 本序没有执行任何改变几何的动作（中性序 / 未超出词表但动作空 /
            # 失败跳过）：沿用上一序的实体，但仍写一个同名文件便于按序取用。
            shutil.copy2(os.path.join(out_root, prev_step), dst)
            entry['step'] = os.path.join(part, fname)
            entry['state_unchanged'] = True
        else:
            entry['missing'] = True
            print('  ! %s 工序 %s 缺少状态 STEP' % (part, no))
        v = vol.get(no)
        if v and v[0] is not None and v[1] is not None:
            entry['applied_actions'] = v[2]
            entry['volume_before'] = v[0]
            entry['volume_after'] = v[1]
            entry['state_unchanged'] = abs(v[1] - v[0]) <= 1e-6
        if op.get('unsupported'):
            entry['reason'] = unsupported.get(no)
        ops_out.append(entry)

    final_src = os.path.join(replay, 'final.step')
    if os.path.isfile(final_src):
        shutil.copy2(final_src, os.path.join(part_out, 'final.step'))

    shutil.copy2(os.path.join(replay, 'verify.json'),
                 os.path.join(part_out, 'verify.json'))
    shutil.copy2(ops_path, os.path.join(part_out, 'operations.json'))

    return {
        'part': part,
        'run': picked['run'],
        'verdict': picked['verdict'],
        'verdict_note': VERDICT_NOTE.get(picked['verdict']),
        'op_count': len(ops_out),
        'step_count': sum(1 for o in ops_out
                          if o['step'] and not o['state_unchanged']),
        'state_unchanged_ops': [o['no'] for o in ops_out if o['state_unchanged']],
        'unsupported_ops': [o['no'] for o in ops_out if o['unsupported']],
        'final_step': (os.path.join(part, 'final.step')
                       if os.path.isfile(final_src) else None),
        'source': os.path.relpath(run_dir, ROOT).replace('\\', '/'),
        'ops': ops_out,
    }


def write_readme(out_root, entries):
    lines = [
        '# 中间 STEP 模型库',
        '',
        '由 `src/export_models.py` 从 `out/blind/<工件>/<run>/replay/` 汇总而来，',
        '每个 `opNN.step` 是**执行完第 NN 序之后**的实体，与同目录 `verify.json`',
        '出自同一条重演链（不是逐序组装的 `assembled.json`）。',
        '本序没有改变几何时（中性序 / 超出词表 / 动作被跳过）复制上一序的实体，',
        '并在 `index.json` 里标 `state_unchanged: true`。',
        '',
        '结论只表示「末态与成品 STEP 的比对结果」，不表示工艺规程本身正确：',
        '',
        '| 结论 | 含义 |',
        '|---|---|',
    ]
    for k in ('exact', 'exact_with_assumptions', 'out_of_scope', 'incomplete', 'mismatch'):
        lines.append('| `%s` | %s |' % (k, VERDICT_NOTE[k]))
    lines += [
        '',
        '| 工件 | 取用运行 | 结论 | 工序数 | 几何变化的序 | 超出词表的序 |',
        '|---|---|---|---|---|---|',
    ]
    for e in entries:
        lines.append('| %s | %s | `%s` | %d | %d | %s |' % (
            e['part'], e['run'], e['verdict'], e['op_count'], e['step_count'],
            ', '.join(e['unsupported_ops']) or '—'))
    lines += [
        '',
        '`out_of_scope` 与 `mismatch` 的工件是边界样本，未通过验证；',
        '`out_of_scope` 只表示「这些特征没做」，不证明其余工序对。',
        '超出词表的序本身不生成动作、不推进实体；它之后的序仍照常执行，',
        '所以 `几何变化的序` 可能出现在超出词表的序之后。',
        '',
        '索引：`index.json`（每个工件的工序表、动作数、STEP 相对路径）；',
        '每件最终接受并验证的 `verify.json` 与 `operations.json` 一并复制在各自目录下。',
        '',
    ]
    with open(os.path.join(out_root, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))


def main():
    ap = argparse.ArgumentParser(description='汇总逐序中间 STEP 为模型库')
    ap.add_argument('--out', default=os.path.join(ROOT, 'out', 'models'))
    ap.add_argument('--parts', nargs='*', default=None,
                    help='只导出这些工件（默认导出 out/blind 下全部）')
    args = ap.parse_args()

    if not os.path.isdir(BLIND):
        print('没有 %s，先跑盲解析' % BLIND)
        return 1

    wanted = args.parts
    parts = sorted(d for d in os.listdir(BLIND)
                   if os.path.isdir(os.path.join(BLIND, d))
                   and not d.startswith('_'))
    if wanted:
        parts = [p for p in parts if any(w in p for w in wanted)]

    entries = []
    for part in parts:
        runs = find_runs(os.path.join(BLIND, part))
        picked = pick_run(runs)
        if picked is None:
            print('跳过 %s：没有可用的 run（缺 verify.json 或 assembled.json）' % part)
            continue
        entry = export_part(part, picked, args.out)
        entries.append(entry)
        print('%-34s %-6s %-24s %d 序 / %d 个 STEP' % (
            part, picked['run'], picked['verdict'],
            entry['op_count'], entry['step_count']))

    if not entries:
        print('没有导出任何工件')
        return 1

    index = {
        'generated': '2026-11-07',
        'source_root': 'out/blind',
        'note': ('每个 opNN.step 是执行完第 NN 序后的实体，取自验证用的重演链 '
                 'replay/op_N.step；state_unchanged 表示该序没有改变几何，'
                 '文件是上一序实体的副本'),
        'parts': entries,
    }
    with open(os.path.join(args.out, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    write_readme(args.out, entries)
    print('\n索引：%s' % os.path.relpath(os.path.join(args.out, 'index.json'), ROOT))
    return 0


if __name__ == '__main__':
    sys.exit(main())
