# -*- coding: utf-8 -*-
"""逐序择优合并：从多次盲解析里按顺序挑「本序检查错误最少」的一版，拼成一条链。

    .venv\\Scripts\\python.exe agent/merge_runs.py 连杆螺钉_LianGanLuoDing \
        --runs "run44（最好）" run47 run29 run43 --out-name merge1

背景：同一套提示词，模型在不同轮里会把不同工序做对（run44 的孔/扁对、
run47 的轴向链对），但整链修表一改就互相破坏。这里不再让模型重写，而是
把各轮已生成的逐序结果按**逐序静态检查**择优组合，再用重演验证组合后的链。

盲协议不变：候选全部来自各轮的盲解析输出（stepwise/op_*.json 与
operations.json），只用检查打分，不读成品。

产物：out/blind/<工件>/<out-name>/<工件>.operations.json + dryrun/ + replay/
"""
import argparse
import glob
import hashlib
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import minimal_loop as ml  # noqa: E402


def load_run(run_dir, part):
    """返回 (final_ops, stepwise_candidates, states)。"""
    final = {}
    ops_path = os.path.join(run_dir, '%s.operations.json' % part)
    if os.path.isfile(ops_path):
        with open(ops_path, encoding='utf-8') as fh:
            for op in json.load(fh).get('ops') or []:
                final[str(op.get('no'))] = op
    step = {}
    for p in glob.glob(os.path.join(run_dir, 'stepwise', 'op_*.json')):
        base = os.path.basename(p)
        if '.attempt' in base:
            pass
        no = base[3:].split('.')[0]
        if not no.isdigit():
            continue
        try:
            with open(p, encoding='utf-8') as fh:
                step.setdefault(no, []).append(json.load(fh))
        except (OSError, ValueError):
            continue
    states = {}
    dry_path = os.path.join(run_dir, 'dryrun', 'dryrun.json')
    if os.path.isfile(dry_path):
        try:
            with open(dry_path, encoding='utf-8') as fh:
                for o in json.load(fh).get('ops') or []:
                    states[str(o.get('no'))] = o.get('state')
        except (OSError, ValueError):
            pass
    return final, step, states


def key_of(obj):
    return json.dumps(obj.get('actions') or [], sort_keys=True,
                      ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('part')
    ap.add_argument('--runs', nargs='+', required=True,
                    help='run 目录（先写的优先级高）')
    ap.add_argument('--out-name', default='merge')
    ap.add_argument('--override', nargs='*', default=[],
                    help='指定某序只从某个 run 取，如 15=run44')
    args = ap.parse_args()

    base = os.path.join(ml.ROOT, 'out', 'blind', args.part)
    src_text = open(os.path.join(ml.DATA, args.part, '工艺规程.txt'),
                    encoding='utf-8').read()
    text_ops = ml.parse_text_ops(src_text)

    overrides = {}
    for item in args.override:
        if '=' in item:
            no, rn = item.split('=', 1)
            overrides[str(no).strip()] = rn.strip()

    runs = []
    for name in args.runs:
        run_dir = os.path.join(base, name)
        if not os.path.isdir(run_dir):
            print('跳过不存在的 run：%s' % name)
            continue
        final, step, states = load_run(run_dir, args.part)
        runs.append({'name': name, 'final': final, 'step': step,
                     'states': states})
    if not runs:
        print('没有可用的 run')
        return 1

    stock_state = None
    for r in runs:
        for no in sorted(r['states']):
            if r['states'][no]:
                stock_state = r['states'][no]
                break
        if stock_state:
            break
    blank_info = {
        'bbox_z_mm': [(stock_state or {}).get('z_min'),
                      (stock_state or {}).get('z_max')],
        'volume_mm3': (stock_state or {}).get('volume'),
        'cylinders': [{'dia_mm': c.get('dia'), 'from_mm': c.get('from'),
                       'to_mm': c.get('to')}
                      for c in (stock_state or {}).get('cylinders') or []],
    }

    merged, chosen = [], []
    prefix = []
    for i, src in enumerate(text_ops):
        no = src['no']
        future = '\n'.join(t['text'] for t in text_ops[i + 1:])
        cands, seen = [], set()
        pool = runs
        if no in overrides:
            pool = [r for r in runs if r['name'] == overrides[no]] or runs
        for r in pool:
            items = []
            if no in r['final']:
                items.append(r['final'][no])
            items.extend(r['step'].get(no) or [])
            for it in items:
                k = key_of(it)
                if k in seen:
                    continue
                seen.add(k)
                cands.append((r['name'], it))
        if not cands:
            merged.append({'no': no, 'name': src['name'], 'kind': 'neutral',
                           'actions': []})
            prefix = prefix + [{'no': no, 'name': src['name'],
                                'kind': 'neutral', 'actions': []}]
            continue
        best = None
        for rname, cand in cands:
            r = next(x for x in runs if x['name'] == rname)
            before = r['states'].get(str(int(no) - 1)) if no.isdigit() \
                and int(no) > 1 else stock_state
            after = r['states'].get(no)
            op = {'no': no, 'name': src['name'],
                  'kind': cand.get('kind'),
                  'actions': cand.get('actions') or [],
                  'text': src['text']}
            errs = ml.per_op_checks(op, prefix, future, src_text,
                                    before or {}, after, blank_info)
            score = (len(errs), 0 if after else 1)
            if best is None or score < best[0]:
                best = (score, rname, cand, errs)
        score, rname, cand, errs = best
        op = {'no': no, 'name': src['name'], 'kind': cand.get('kind'),
              'actions': cand.get('actions') or []}
        merged.append(op)
        prefix = prefix + [dict(op, text=src['text'])]
        chosen.append((no, rname, score[0], len(cand.get('actions') or [])))
        print('工序 %-3s <- %-12s 检查错误 %d，动作 %d'
              % (no, rname, score[0], len(cand.get('actions') or [])))

    assumptions = []
    have = set()
    for r in runs:
        p = os.path.join(base, r['name'], '%s.operations.json' % args.part)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding='utf-8') as fh:
                for a in json.load(fh).get('assumptions') or []:
                    if a.get('id') and a['id'] not in have:
                        have.add(a['id'])
                        assumptions.append(a)
        except (OSError, ValueError):
            continue
    # 信封字段与 harness 的 fill_envelope 一致（登记信息，不由模型解析）
    with open(os.path.join(ml.DATA, args.part, '工艺规程.txt'), 'rb') as fh:
        raw = fh.read()
    blanks = glob.glob(os.path.join(ml.DATA, args.part, '毛坯_*.step'))
    obj = {'assumptions': assumptions, 'ops': merged,
           'schema_version': '1.0', 'part': args.part,
           'plan_sha1': hashlib.sha1(raw).hexdigest(),
           'frame': {'unit': 'mm', 'axis': 'Z', 'z_positive': 'right'},
           'stock': os.path.basename(blanks[0]) if blanks else ''}

    out_dir = os.path.join(base, args.out_name)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, '%s.operations.json' % args.part)
    with open(out_path, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    print('\n写出 %s' % os.path.relpath(out_path, ml.ROOT))

    dry = ml.run_dryrun(args.part, out_path, out_dir)
    if dry is None:
        print('试跑失败')
        return 1
    print('试跑：失败 %d 条' % dry.get('failed_count', 0))
    replay_dir = os.path.join(out_dir, 'replay')
    cmd = [ml.FREECAD_PY, os.path.join(ml.SRC, 'replay.py'), args.part,
           '--ops', out_path, '--out', replay_dir,
           '--apply-all', '--keep-going', '--strict', '--no-plan']
    print('\n=== 重演（含成品比对）===')
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')
    print(proc.stdout.strip()[-3000:])
    return 0


if __name__ == '__main__':
    sys.exit(main())
