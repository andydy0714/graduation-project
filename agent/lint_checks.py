# -*- coding: utf-8 -*-
"""用 8 条参照链（exp/operations）回归逐序静态检查，确认新检查零误报。

    .venv\\Scripts\\python.exe agent\\lint_checks.py
    .venv\\Scripts\\python.exe agent\\lint_checks.py --part 接头 输出轴

逐序静态检查是在**模型每一版 JSON 上**跑的，一条误报就会被当成错误退回去
重写；所以新加检查必须先在参照链上跑一遍。参照链 = exp/operations/*.json
（人工确认过的正确动作序列），状态由 replay 从毛坯试跑产生，缓存在
out/lint/<工件>/dryrun/dryrun.json，删掉缓存即重跑。

退出码：0 = 全部零错误；1 = 有检查在参照链上误报（打印工件/工序/错误）。
"""
import argparse
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import minimal_loop as ml  # noqa: E402


def load_or_dryrun(folder, ops_path):
    """取逐序试跑结果；没有缓存就跑一次 replay（FreeCAD 子进程）。"""
    out_dir = os.path.join(ml.ROOT, 'out', 'lint', folder)
    dry_path = os.path.join(out_dir, 'dryrun', 'dryrun.json')
    if os.path.isfile(dry_path):
        with open(dry_path, encoding='utf-8') as fh:
            return json.load(fh)
    dry = ml.run_dryrun(folder, ops_path, out_dir)
    return dry


# 检查列表在 minimal_loop 里只有一份（逐序生成与整链修表共用），这里直接
# 复用，避免两边再分叉。
per_op_checks = ml.per_op_checks


def lint_part(ops_path):
    folder = os.path.basename(ops_path).replace('.operations.json', '')
    data_dir = os.path.join(ml.DATA, folder)
    src_text = open(os.path.join(data_dir, '工艺规程.txt'),
                    encoding='utf-8').read()
    text_ops = ml.parse_text_ops(src_text)
    with open(ops_path, encoding='utf-8') as fh:
        chain = json.load(fh)
    dry = load_or_dryrun(folder, ops_path)
    if not dry:
        return folder, [('-', '试跑失败，检查未跑')], False
    states = [o.get('state') for o in dry.get('ops') or []]
    # 毛坯状态：第一个空工序（下料/热处理）之后的实体就是毛坯
    stock_state = states[0] if states else {}
    blank_info = {
        'bbox_z_mm': [stock_state.get('z_min'), stock_state.get('z_max')],
        'volume_mm3': stock_state.get('volume'),
        'cylinders': [{'dia_mm': c.get('dia'), 'from_mm': c.get('from'),
                       'to_mm': c.get('to')}
                      for c in stock_state.get('cylinders') or []],
    }
    findings = []
    prefix = []
    for i, op in enumerate(chain.get('ops') or []):
        src = text_ops[i] if i < len(text_ops) else {}
        op = dict(op)
        op['text'] = src.get('text') or ''
        future = '\n'.join(t['text'] for t in text_ops[i + 1:])
        before = states[i - 1] if i > 0 else stock_state
        after = states[i] if i < len(states) else None
        for e in per_op_checks(op, prefix, future, src_text, before, after,
                               blank_info):
            findings.append((str(op.get('no')), e))
        prefix = prefix + [op]
    return folder, findings, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--part', nargs='*', default=None)
    args = ap.parse_args()
    files = sorted(glob.glob(os.path.join(ml.ROOT, 'exp', 'operations',
                                          '*.operations.json')))
    if args.part:
        files = [f for f in files
                 if any(p in os.path.basename(f) for p in args.part)]
    bad = 0
    for ops_path in files:
        folder, findings, ran = lint_part(ops_path)
        if not ran:
            print('%s：%s' % (folder, findings[0][1]))
            bad += 1
            continue
        if findings:
            bad += 1
            print('%s：%d 条误报' % (folder, len(findings)))
            for no, e in findings:
                print('  工序 %s：%s' % (no, e.replace('\n', ' ')[:160]))
        else:
            print('%s：零误报' % folder)
    print('\n%d/%d 条参照链零误报' % (len(files) - bad, len(files)))
    return 0 if bad == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
