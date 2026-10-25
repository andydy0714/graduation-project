# -*- coding: utf-8 -*-
"""operations.json 的零依赖审计：结构、工序对齐、文本出处。

放在 geokernel/replay 之外，是因为 agent 跑在 .venv（没有 FreeCAD），
而重演跑在 FreeCAD 的 python.exe；两边必须用同一份契约检查，不能让
「agent 说通过、重演说不通过」。

只查 JSON 与原文，不读 STEP、不造几何。
"""
import re

# 每种动作的必填字段（与 operations.schema.json 的字段表一致；schema 不写
# oneOf，所以按 type 的必填项在这里查）。
REQUIRED = {
    'turn_outer': ('dia', 'z_ref', 'from', 'to'),
    'face_end': ('side', 'target_length'),
    'drill': ('dia',),
    'bore': ('dia',),
    'groove_inner': ('dia', 'bore_dia', 'width', 'z_ref', 'center_offset'),
    'chamfer_outer': ('dia', 'c', 'z_ref'),
    'chamfer_inner': ('dia', 'c', 'z_ref'),
    'radial_hole': ('dia', 'depth', 'z_ref', 'center_offset'),
}

# 标为 source=text 时，必须能在原文里找到的「主参数」。from/to 是相对端面的
# 偏置（由文本长度推出），不在此列；bore_dia 之类也常由文本推算。
PRIMARY = {
    'turn_outer': ('dia',),
    'face_end': ('target_length',),
    'drill': ('dia',),
    'bore': ('dia',),
    'groove_inner': ('dia', 'width'),
    'chamfer_outer': ('dia', 'c'),
    'chamfer_inner': ('dia', 'c'),
    'radial_hole': ('dia', 'depth'),
}


def numbers_in_text(text):
    """原文里出现的所有数值（不辨单位）；用于「text 出处」的反向核对。"""
    return [float(x) for x in re.findall(r'\d+(?:\.\d+)?', text)]


def _has_number(numbers, value, tol=1e-6):
    return any(abs(n - float(value)) <= tol for n in numbers)


def check_structure(operations):
    """按 type 查必填字段、source 合法性、assumption 引用、中性序约束。"""
    errors = []
    assumptions = {a.get('id'): a for a in operations.get('assumptions', [])}

    for a in operations.get('assumptions', []):
        if not a.get('id') or not a.get('text') or a.get('scope') not in (
                'execution', 'geometry', 'visual'):
            errors.append('assumption 字段不完整：%r' % (a,))

    for op in operations.get('ops', []):
        no = op.get('no')
        actions = op.get('actions', [])
        kind = op.get('kind')
        if kind == 'neutral' and actions:
            errors.append('工序 %s 是 neutral，不应有 actions' % no)
        if kind in ('removal', 'quasi_removal') and not actions:
            errors.append('工序 %s 是 %s，但没有任何 action' % (no, kind))

        for k, act in enumerate(actions):
            where = '工序 %s 动作 %d（%s）' % (no, k + 1, act.get('type'))
            typ = act.get('type')
            if typ not in REQUIRED:
                errors.append('%s：未知动作类型' % where)
                continue
            src = act.get('source')
            if src not in ('text', 'derived', 'assumption', 'pending'):
                errors.append('%s：source 不合法 %r' % (where, src))
            # pending 是「缺值声明」：允许字段缺失或为 null，重演会跳过。
            # 其余动作必须给全，且不能用 null 绕过。
            if src != 'pending':
                for key in REQUIRED[typ]:
                    if key not in act:
                        errors.append('%s：缺字段 %s' % (where, key))
                    elif act[key] is None:
                        errors.append('%s：非 pending 动作的 %s 不能为 null'
                                      % (where, key))
            if src == 'pending' and not act.get('note'):
                errors.append('%s：pending 必须写 note 说明缺什么' % where)
            if src == 'derived' and not act.get('note'):
                errors.append('%s：derived 必须写 note 说明推导依据' % where)
            if src == 'assumption':
                aid = act.get('assumption')
                if not aid or aid not in assumptions:
                    errors.append('%s：assumption 必须指向已有 id，实际 %r'
                                  % (where, aid))
            if act.get('assumption') and act['assumption'] not in assumptions:
                errors.append('%s：引用了不存在的 assumption %r'
                              % (where, act['assumption']))
            if (typ in ('drill', 'bore') and not act.get('through')
                    and src != 'pending'):
                for key in ('z_ref', 'from', 'to'):
                    if key not in act:
                        errors.append('%s：非通孔时必须给 %s' % (where, key))
            if typ in ('chamfer_outer', 'chamfer_inner') and act.get('z_ref') == 'absolute':
                errors.append('%s：倒角必须用端面引用，不能写绝对 z' % where)
    return errors


def check_alignment(operations, plan):
    """operations 的 no/name/kind 必须与参照 process_plan 逐条对齐。"""
    errors = []
    pops, aops = plan.get('ops', []), operations.get('ops', [])
    if len(pops) != len(aops):
        errors.append('工序条数不一致：process_plan %d，operations %d'
                      % (len(pops), len(aops)))
    for p, a in zip(pops, aops):
        for key in ('no', 'name', 'kind'):
            if p.get(key) != a.get(key):
                errors.append('工序 %s 的 %s 不一致：plan=%r operations=%r'
                              % (p.get('no'), key, p.get(key), a.get(key)))
    return errors


def audit_text_sources(operations, text):
    """source=text 的主参数必须真的出现在原文里。

    这是防「把猜的值标成文本直给」的唯一自动手段：模型可以写错来源，
    但原文里没有那个数就不能自称 text。derived / assumption / pending
    各有自己的说明字段，另由 check_structure 查。
    """
    errors = []
    numbers = numbers_in_text(text)
    for op in operations.get('ops', []):
        no = op.get('no')
        for k, act in enumerate(op.get('actions', []), 1):
            if act.get('source') != 'text':
                continue
            typ = act.get('type')
            for key in PRIMARY.get(typ, ()):
                if key not in act:
                    continue
                value = act[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                if not _has_number(numbers, value):
                    errors.append(
                        '工序 %s 动作 %d（%s）：%s=%.3f 标为 text，但原文没有这个数值'
                        % (no, k, typ, key, value))
    return errors


# ---------------------------------------------------------------- 自检

def _selftest():
    """在内存里构造 5 个变异体，要求每个都报出预期错误（R16：检查要能失败）。"""
    import copy
    import json
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ops_path = os.path.join(root, 'exp', 'operations', '铜套_TongTao.operations.json')
    plan_path = os.path.join(root, 'exp', 'plans', '铜套_TongTao', 'process_plan.json')
    text_path = os.path.join(root, 'data', '铜套_TongTao', '工艺规程.txt')
    with open(ops_path, encoding='utf-8') as fh:
        base = json.load(fh)
    with open(plan_path, encoding='utf-8') as fh:
        plan = json.load(fh)
    with open(text_path, encoding='utf-8') as fh:
        text = fh.read()

    def audit(obj):
        return (check_structure(obj) + check_alignment(obj, plan)
                + audit_text_sources(obj, text))

    def first_action(obj, typ):
        for op in obj['ops']:
            for act in op.get('actions', []):
                if act.get('type') == typ:
                    return op, act
        raise AssertionError('没找到动作 %s' % typ)

    cases = []
    cases.append(('基线：参照 operations 零错误', base, []))

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    act['dia'] = 999.0
    cases.append(('把 999 标成 text', m, ['标为 text，但原文没有这个数值']))

    m = copy.deepcopy(base)
    m['ops'][1]['kind'] = 'neutral'
    cases.append(('有动作却标 neutral', m, ['neutral，不应有 actions']))

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    del act['dia']
    cases.append(('turn_outer 缺 dia', m, ['缺字段 dia']))

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    act['source'] = 'assumption'
    act['assumption'] = 'A9'
    cases.append(('引用不存在的假设 A9', m, ['assumption 必须指向已有 id']))

    ok = 0
    for name, obj, expects in cases:
        errs = audit(obj)
        body = '\n'.join(errs)
        hit = all(e in body for e in expects)
        if not expects:
            hit = not errs
        print('%-34s %s' % (name, 'PASS' if hit else 'FAIL'))
        if not hit:
            print('  预期：%r' % expects)
            print('  实际：%r' % errs)
        else:
            ok += 1
    print('\n自检 %d 项，通过 %d，失败 %d' % (len(cases), ok, len(cases) - ok))
    return 0 if ok == len(cases) else 1


def main():
    import argparse
    import json
    import sys

    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    ap = argparse.ArgumentParser(description='operations.json 零依赖审计')
    ap.add_argument('--selftest', action='store_true', help='跑 5 个变异体')
    ap.add_argument('--ops', help='operations.json 路径')
    ap.add_argument('--text', help='工艺规程.txt 路径')
    ap.add_argument('--plan', help='参照 process_plan.json（可选）')
    args = ap.parse_args()

    if args.selftest:
        return _selftest()
    if not args.ops or not args.text:
        ap.error('要么 --selftest，要么同时给 --ops 与 --text')
    with open(args.ops, encoding='utf-8') as fh:
        ops = json.load(fh)
    with open(args.text, encoding='utf-8') as fh:
        text = fh.read()
    errors = check_structure(ops) + audit_text_sources(ops, text)
    if args.plan:
        with open(args.plan, encoding='utf-8') as fh:
            errors += check_alignment(ops, json.load(fh))
    for e in errors:
        print('[ERROR] %s' % e)
    print('错误 %d 个' % len(errors))
    return 0 if not errors else 1


if __name__ == '__main__':
    raise SystemExit(main())
