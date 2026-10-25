# -*- coding: utf-8 -*-
"""工序重演：从毛坯 STEP 出发，按 operations.json 逐步布尔减，写出中间 STEP。

    "D:\\FreeCAD 1.1\\bin\\python.exe" src\\replay.py 铜套
    "D:\\FreeCAD 1.1\\bin\\python.exe" src\\replay.py 铜套 --apply-visual
    "D:\\FreeCAD 1.1\\bin\\python.exe" src\\replay.py 铜套 --check

产物（默认 out/replay/<工件>/）：
    op_02.step …      每道工序后的中间模型
    final.step        末态
    oplog.jsonl       一行一条布尔运算记录（体积、包围盒、交集、耗时）
    summary.json      本次执行的动作、跳过项、假设、与成品比对结果
    verify.json       末态 vs 成品 STEP 的几何比对

原则：
  - 只有 text / derived 动作默认执行；assumption 按 scope 决定（execution 默认执行，
    geometry / visual 需显式开关）；pending 一律跳过并列入报告。
  - 每一步都要求结果仍是单一有效实体，体积不得增大；
  - 成品 STEP 只用于最后比对，不参与任何一步的造形。
"""

import argparse
import glob
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import geokernel as gk          # noqa: E402
import operators as ops_lib     # noqa: E402
import ops_audit                # noqa: E402
from plan_schema import load as load_json, validate  # noqa: E402

DATA = os.path.join(ROOT, 'data')
EXP = os.path.join(ROOT, 'exp')
OUT = os.path.join(ROOT, 'out', 'replay')
SCHEMA = os.path.join(ROOT, 'src', 'operations.schema.json')

VERDICT_TEXT = {
    'exact': '几何完全一致（无未执行动作、无已启用假设）',
    'exact_with_assumptions': '在已启用假设的前提下几何一致',
    'incomplete': '几何比对通过，但有动作未执行，结论不完整',
    'mismatch': '几何不一致',
}


def read_text(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def part_folder(name):
    cands = [d for d in sorted(os.listdir(DATA))
             if os.path.isdir(os.path.join(DATA, d))]
    for d in cands:
        if name == d:
            return d
    hits = [d for d in cands if name in d]
    if len(hits) == 1:
        return hits[0]
    raise SystemExit('工件名 %r 不唯一或不存在；可选：%s'
                     % (name, ', '.join(cands)))


def step_path(folder, prefix):
    hits = sorted(glob.glob(os.path.join(DATA, folder, prefix + '_*.step')))
    if not hits:
        raise SystemExit('%s 缺 %s_*.step' % (folder, prefix))
    return hits[0]


def clean_output(out_dir):
    """只清本脚本自己的产物，不动目录里的其他东西。"""
    for pat in ('op_*.step', 'final.step', 'oplog.jsonl',
                'summary.json', 'verify.json'):
        for path in glob.glob(os.path.join(out_dir, pat)):
            os.remove(path)


# ---------------------------------------------------------------- 静态检查

def check_operations(part, plan, operations):
    """返回 (errors, warnings)；errors 非空则不进入重演。"""
    errors, warnings = [], []

    actual_sha1 = hashlib.sha1(
        open(os.path.join(DATA, part, '工艺规程.txt'), 'rb').read()).hexdigest()
    if operations.get('plan_sha1') != actual_sha1:
        errors.append('operations.plan_sha1 与 工艺规程.txt 实际 sha1 不一致：%s vs %s'
                      % (operations.get('plan_sha1'), actual_sha1))
    if plan is not None and plan.get('plan_sha1') != actual_sha1:
        errors.append('process_plan.plan_sha1 与 工艺规程.txt 实际 sha1 不一致')

    if not os.path.isfile(os.path.join(DATA, part, operations.get('stock', ''))):
        errors.append('stock 文件不存在：data/%s/%s' % (part, operations.get('stock')))

    errors.extend(ops_audit.check_structure(operations))

    if plan is not None:
        errors.extend(ops_audit.check_alignment(operations, plan))
    else:
        warnings.append('没有找到参照 process_plan，跳过工序对齐检查')

    # 反向核对：自称 text 的主参数必须真的出现在原文里。
    errors.extend(ops_audit.audit_text_sources(
        operations, read_text(os.path.join(DATA, part, '工艺规程.txt'))))
    return errors, warnings


# ---------------------------------------------------------------- 动作执行策略

def should_apply(action, assumptions, apply_geometry, apply_visual):
    src = action.get('source')
    # 一个动作可以同时有文本值和假设值（如径向孔：直径/轴向位置是文本，
    # 角向是 A2）。此时 source 可能写 derived，但引用假设的 scope 仍必须
    # 生效，否则 --apply-geometry 的开关会被绕过。
    aid = action.get('assumption')
    if aid:
        scope = assumptions.get(aid, {}).get('scope')
        if scope == 'geometry' and not apply_geometry:
            return False, '假设 %s（geometry）未启用' % aid
        if scope == 'visual' and not apply_visual:
            return False, '假设 %s（visual）未启用' % aid
    if src in ('text', 'derived'):
        return True, '文本/推导'
    if src == 'pending':
        return False, 'pending：待确认，不执行'
    if src == 'assumption':
        aid = action.get('assumption')
        scope = assumptions.get(aid, {}).get('scope')
        if scope == 'execution':
            return True, '假设 %s（execution）' % aid
        if scope == 'geometry':
            return apply_geometry, '假设 %s（geometry）%s' % (
                aid, '已启用' if apply_geometry else '未启用')
        if scope == 'visual':
            return apply_visual, '假设 %s（visual）%s' % (
                aid, '已启用' if apply_visual else '未启用')
        return False, '假设 %s 的 scope 未知' % aid
    return False, '未知 source %r' % src


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description='工序重演')
    ap.add_argument('part', help='工件名或子串，如 铜套')
    ap.add_argument('--ops', help='operations.json 路径')
    ap.add_argument('--plan', help='process_plan.json 路径')
    ap.add_argument('--out', help='输出目录')
    ap.add_argument('--check', action='store_true', help='只做静态检查，不重演')
    ap.add_argument('--apply-geometry', action='store_true',
                    help='启用 scope=geometry 的假设（如油孔角向）')
    ap.add_argument('--apply-visual', action='store_true',
                    help='启用 scope=visual 的假设（如未注倒角 C1）')
    ap.add_argument('--apply-all', action='store_true',
                    help='等价于同时打开 --apply-geometry 与 --apply-visual')
    ap.add_argument('--per-action', action='store_true',
                    help='每个 action 后也写一个中间 STEP')
    ap.add_argument('--keep-going', action='store_true',
                    help='动作执行失败时记录并继续（诊断用）；默认遇错即停')
    ap.add_argument('--strict', action='store_true',
                    help='末态比对有任何 ok_* 为 False 就返回非零')
    args = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    part = part_folder(args.part)
    ops_path = args.ops or os.path.join(EXP, 'operations', part + '.operations.json')
    plan_path = args.plan or os.path.join(EXP, 'plans', part, 'process_plan.json')
    out_dir = args.out or os.path.join(OUT, part)
    os.makedirs(out_dir, exist_ok=True)
    if not args.check:
        clean_output(out_dir)

    if not os.path.isfile(ops_path):
        raise SystemExit('找不到 operations：%s' % ops_path)
    operations = load_json(ops_path)
    schema = load_json(SCHEMA)
    schema_errors = validate(operations, schema)
    plan = load_json(plan_path) if os.path.isfile(plan_path) else None

    print('=== %s 重演 ===' % part)
    print('operations：%s' % os.path.relpath(ops_path, ROOT))
    print('process_plan：%s' % (os.path.relpath(plan_path, ROOT)
                                if plan else '（无，跳过对齐）'))

    errors, warns = check_operations(part, plan, operations)
    for w in warns:
        print('  [WARN] %s' % w)
    for e in errors:
        print('  [ERROR] %s' % e)
    if errors:
        print('\n静态检查未通过：%d 个错误' % len(errors))
        return 1
    print('静态检查：通过')

    if args.check:
        return 0

    apply_geometry = args.apply_geometry or args.apply_all
    apply_visual = args.apply_visual or args.apply_all
    assumptions = {a['id']: a for a in operations.get('assumptions', [])}

    # 用 operations 声明的 stock，而不是目录里第一个毛坯：换料/换毛坯时必须
    # 重演的就是声明的那一件，静默替换会让结论对不上输入。
    blank = gk.read_step(os.path.join(DATA, part, operations['stock']))
    work = blank
    print('\n毛坯：%s  %.3f mm3  z=%.3f..%.3f'
          % (operations['stock'], work.Volume,
             work.BoundBox.ZMin, work.BoundBox.ZMax))

    log_path = os.path.join(out_dir, 'oplog.jsonl')
    summary = {
        'part': part,
        'operations': os.path.relpath(ops_path, ROOT),
        'plan': os.path.relpath(plan_path, ROOT) if plan else None,
        'apply_geometry': apply_geometry,
        'apply_visual': apply_visual,
        'stock': operations['stock'],
        'blank': gk.describe(blank),
        'ops': [],
        'applied': [],
        'skipped': [],
        'failed': [],
        'assumptions': [],
    }

    with gk.OpLogger(log_path) as logger:
        for op in operations['ops']:
            no = str(op['no'])
            print('\n工序 %s %s [%s]' % (no, op['name'], op['kind']))
            before = work
            applied_here = 0
            for k, action in enumerate(op.get('actions', []), 1):
                act, reason = should_apply(action, assumptions,
                                           apply_geometry, apply_visual)
                row = {
                    'op_no': no,
                    'action_index': k,
                    'action': action,
                    'reason': reason,
                }
                if not act:
                    row['status'] = 'skipped'
                    summary['skipped'].append(row)
                    print('  [跳过] %-16s %s' % (action.get('type'), reason))
                    continue

                try:
                    tool, meta = ops_lib.build_tool(action, work)
                except ops_lib.NoOp as exc:
                    # 合法但零去除（如「见平即可」且总长已达标）：不造刀、不布尔，
                    # 只记一条可查的记录，继续后续动作。它不算「未执行动作」。
                    row.update({'status': 'no_op', 'meta': exc.meta,
                                'note': str(exc)})
                    summary['applied'].append(row)
                    print('  [空操作] %-16s %s' % (action.get('type'), exc))
                    continue
                except Exception as exc:
                    row.update({'status': 'error',
                                'error': '造刀具体失败: %s' % exc})
                    summary['failed'].append(row)
                    print('  [ERROR] %s' % row['error'])
                    if args.keep_going:
                        print('         --keep-going：保留上一步实体，继续')
                        continue
                    with open(os.path.join(out_dir, 'summary.json'), 'w',
                              encoding='utf-8', newline='\n') as fh:
                        json.dump(summary, fh, ensure_ascii=False, indent=2)
                    return 1

                try:
                    new, rec = gk.cut(
                        work, tool,
                        op='%s.%s' % (no, action.get('type')),
                        params={'action': action, 'resolved': meta},
                        single=True,
                        require_removal=not action.get('allow_empty', False),
                    )
                except gk.BooleanError as exc:
                    rec = exc.record
                    logger.write(rec)
                    row.update({'status': 'error', 'error': str(exc),
                                'record': rec})
                    summary['failed'].append(row)
                    print('  [ERROR] %s' % exc)
                    if args.keep_going:
                        print('         --keep-going：保留上一步实体，继续')
                        continue
                    with open(os.path.join(out_dir, 'summary.json'), 'w',
                              encoding='utf-8', newline='\n') as fh:
                        json.dump(summary, fh, ensure_ascii=False, indent=2)
                    return 1

                if new.Volume > work.Volume + 1e-6:
                    row.update({'status': 'error',
                                'error': '体积增大 %.6f -> %.6f'
                                         % (work.Volume, new.Volume)})
                    summary['failed'].append(row)
                    print('  [ERROR] %s' % row['error'])
                    if args.keep_going:
                        print('         --keep-going：保留上一步实体，继续')
                        continue
                    return 1

                logger.write(rec)
                row.update({'status': 'ok', 'meta': meta, 'record': rec})
                summary['applied'].append(row)
                applied_here += 1
                work = new
                print('  [执行] %-16s 去除 %10.3f mm3  余 %10.3f mm3  z=%.3f..%.3f'
                      % (action.get('type'), rec['volume_removed'], work.Volume,
                         work.BoundBox.ZMin, work.BoundBox.ZMax))
                if args.per_action:
                    name = 'op_%s_a%d_%s.step' % (no, k, action.get('type'))
                    # 以读回实体继续，保证后续工序与磁盘上的中间 STEP 是同一个 B-Rep
                    work = gk.write_step(work, os.path.join(out_dir, name))

            op_file = None
            if applied_here:
                op_file = 'op_%s.step' % no
                work = gk.write_step(work, os.path.join(out_dir, op_file))
            summary['ops'].append({
                'no': no, 'name': op['name'], 'kind': op['kind'],
                'applied_actions': applied_here,
                'volume_before': round(before.Volume, 6),
                'volume_after': round(work.Volume, 6),
                'z_min': round(work.BoundBox.ZMin, 6),
                'z_max': round(work.BoundBox.ZMax, 6),
                'step': op_file,
            })

    final_path = os.path.join(out_dir, 'final.step')
    work = gk.write_step(work, final_path)
    summary['final'] = {
        'step': os.path.relpath(final_path, ROOT),
        'describe': gk.describe(work),
    }
    summary['assumptions'] = [
        dict(a, applied=any(
            r.get('action', {}).get('assumption') == a['id']
            and r.get('status') == 'ok' for r in summary['applied']))
        for a in operations.get('assumptions', [])
    ]

    # ---- 末态 vs 成品（成品只在这里出现）
    finished_path = step_path(part, '成品')
    finished = gk.read_step(finished_path)
    report = gk.compare_shapes(finished, work, tol=gk.TOL_MM, align='bbox')
    blocks = ('volume', 'bbox', 'sections', 'cylinders', 'planes', 'cones')
    all_geometric_ok = all(report[k]['ok'] for k in blocks)
    skipped_actions = [
        {'op_no': r['op_no'], 'type': r['action'].get('type'), 'reason': r['reason']}
        for r in summary['skipped']
    ] + [
        {'op_no': r['op_no'], 'type': r['action'].get('type'),
         'reason': '执行失败：%s' % r.get('error')}
        for r in summary['failed']
    ]
    applied_assumptions = [
        {'id': a['id'], 'scope': a['scope']}
        for a in summary['assumptions'] if a['applied']
    ]
    if not all_geometric_ok:
        verdict = 'mismatch'
    elif skipped_actions:
        verdict = 'incomplete'
    elif applied_assumptions:
        verdict = 'exact_with_assumptions'
    else:
        verdict = 'exact'
    summary['verification'] = {
        'finished': os.path.relpath(finished_path, ROOT),
        'report': report,
        'verdict': verdict,
        'all_geometric_ok': all_geometric_ok,
    }
    verify_doc = {
        'part': part,
        'finished': os.path.relpath(finished_path, ROOT),
        'final': os.path.relpath(final_path, ROOT),
        'verdict': verdict,
        'all_geometric_ok': all_geometric_ok,
        'applied_assumptions': applied_assumptions,
        'skipped_actions': skipped_actions,
        'failed_actions': [
            {'op_no': r['op_no'], 'type': r['action'].get('type'),
             'error': r.get('error')}
            for r in summary['failed']
        ],
        'report': report,
    }
    with open(os.path.join(out_dir, 'verify.json'), 'w',
              encoding='utf-8', newline='\n') as fh:
        json.dump(verify_doc, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, 'summary.json'), 'w',
              encoding='utf-8', newline='\n') as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    print('\n=== 末态 vs 成品 ===')
    print('  成品：%s  %.3f mm3' % (os.path.basename(finished_path), finished.Volume))
    print('  末态：%s  %.3f mm3' % (os.path.basename(final_path), work.Volume))
    print('  体积差：%+.3f mm3（%.2f%%）  ok=%s'
          % (report['volume']['diff'], 100.0 * report['volume']['rel'],
             report['volume']['ok']))
    print('  包围盒最大差：%.3f mm  ok=%s'
          % (report['bbox']['max_diff'], report['bbox']['ok']))
    print('  截面最大相对差：%.2f%%  ok=%s'
          % (100.0 * report['sections']['max_rel'], report['sections']['ok']))
    for name in ('cylinders', 'planes', 'cones'):
        block = report[name]
        print('  %-10s 配对 %d，未配对 ref=%d cand=%d  ok=%s'
              % (name, block['pairs'], len(block['unmatched_ref']),
                 len(block['unmatched_cand']), block['ok']))
        for item in block['unmatched_ref'][:4]:
            print('      ref 未配对：%s' % json.dumps(item, ensure_ascii=False))
        for item in block['unmatched_cand'][:4]:
            print('      cand 未配对：%s' % json.dumps(item, ensure_ascii=False))

    skipped = [r for r in summary['skipped']]
    if skipped:
        print('\n  未执行动作（这些特征不参与结论）：')
        for r in skipped:
            print('    工序 %s %s：%s' % (r['op_no'], r['action'].get('type'),
                                         r['reason']))
    failed = summary['failed']
    if failed:
        print('\n  执行失败的动作（已保留失败前实体，结论不完整）：')
        for r in failed:
            print('    工序 %s %s：%s' % (r['op_no'], r['action'].get('type'),
                                         r.get('error')))
    assumed = [a for a in summary['assumptions'] if a['applied']]
    if assumed:
        print('\n  已执行的假设（结论不能证明它们）：')
        for a in assumed:
            print('    %s [%s] %s' % (a['id'], a['scope'], a['text']))

    print('\n  结论：%s（%s）' % (VERDICT_TEXT[verdict], verdict))

    print('\n产物目录：%s' % os.path.relpath(out_dir, ROOT))
    print('  操作日志：%s' % os.path.relpath(log_path, ROOT))
    print('  末态模型：%s' % os.path.relpath(final_path, ROOT))
    print('  验证报告：%s' % os.path.relpath(
        os.path.join(out_dir, 'verify.json'), ROOT))

    if args.strict:
        return 0 if all_geometric_ok else 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
