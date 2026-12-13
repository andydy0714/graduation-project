# -*- coding: utf-8 -*-
"""逐序比对两份重演产物：参照 operations 链 vs 盲解析 operations 链。

    "D:\\FreeCAD 1.1\\bin\\python.exe" src\\compare_steps.py 铜套 ^
        --ref out\\replay\\铜套_TongTao --cand out\\blind\\agent_run8\\replay

用途：数据集内的事后诊断。参照链的每个 op_N.step 是「这一步应该长什么样」的
对照物，能查出「末态碰巧对、中间某序错」的情况（如倒角倒早了、后续被车掉）。
留出零件没有参照链，只能做末态与成品比对；本脚本不参与盲解析闭环。

参照目录必须是 `replay.py <工件> --apply-all` 的产物。负对照（故意不执行
visual/geometry 假设）请用 --out 指到独立目录——直接跑默认输出会覆盖
out/replay/<工件>，把参照链换成缺特征的版本，比对结果随之失真。

比对口径与 replay 的末态比对相同（geokernel.compare_shapes，0.1mm），
按包围盒对齐——不同装夹方案允许整体平移，不允许形状不同。
"""

import argparse
import glob
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import geokernel as gk  # noqa: E402

BLOCKS = ('volume', 'bbox', 'sections', 'cylinders', 'planes', 'cones')


def step_map(folder):
    steps = {}
    for path in glob.glob(os.path.join(folder, 'op_*.step')):
        steps[os.path.basename(path)] = path
    final = os.path.join(folder, 'final.step')
    if os.path.isfile(final):
        steps['final.step'] = final
    return steps


def sort_key(name):
    if name == 'final.step':
        return (1, 0)
    try:
        return (0, int(name.split('_')[1].split('.')[0]))
    except (IndexError, ValueError):
        return (2, name)


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    ap = argparse.ArgumentParser(description='逐序比对两份重演产物')
    ap.add_argument('part', help='工件名（仅用于标题）')
    ap.add_argument('--ref', required=True, help='参照重演产物目录')
    ap.add_argument('--cand', required=True, help='待检重演产物目录')
    args = ap.parse_args()

    ref, cand = step_map(args.ref), step_map(args.cand)
    keys = sorted(set(ref) | set(cand), key=sort_key)
    if not keys:
        print('两个目录都没有 op_*.step / final.step')
        return 1

    print('=== %s 逐序比对 ===' % args.part)
    print('参照：%s' % os.path.relpath(args.ref, ROOT))
    print('待检：%s' % os.path.relpath(args.cand, ROOT))
    bad = 0
    for key in keys:
        if key not in ref:
            print('  %-12s [缺参照]' % key)
            bad += 1
            continue
        if key not in cand:
            print('  %-12s [缺待检]' % key)
            bad += 1
            continue
        a = gk.read_step(ref[key])
        b = gk.read_step(cand[key])
        report = gk.compare_shapes(a, b, tol=gk.TOL_MM, align='bbox')
        ok = all(report[block]['ok'] for block in BLOCKS)
        print('  %-12s %s  体积差 %+.3f mm3  包围盒 %.3f mm  截面 %.2f%%'
              % (key, 'PASS' if ok else 'FAIL',
                 report['volume']['diff'], report['bbox']['max_diff'],
                 100.0 * report['sections']['max_rel']))
        if not ok:
            bad += 1
            for block in ('cylinders', 'planes', 'cones'):
                row = report[block]
                if not row['ok']:
                    print('      %-9s 配对 %d，未配对 ref=%d cand=%d'
                          % (block, row['pairs'], len(row['unmatched_ref']),
                             len(row['unmatched_cand'])))
                    for item in row['unmatched_ref'][:3]:
                        print('        ref  %s' % item)
                    for item in row['unmatched_cand'][:3]:
                        print('        cand %s' % item)

    print('\n结论：%s（%d 个序/末态不一致）'
          % ('逐序一致' if bad == 0 else '存在差异', bad))
    return 0 if bad == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
