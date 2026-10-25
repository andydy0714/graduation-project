# -*- coding: utf-8 -*-
"""几何探针：由 FreeCAD 自带的 python.exe 执行，把单个 STEP 的实测几何以 JSON 打到 stdout。

    "D:\\FreeCAD 1.1\\bin\\python.exe" agent\\geo_probe.py 铜套 --stage blank
    "D:\\FreeCAD 1.1\\bin\\python.exe" agent\\geo_probe.py 铜套 --stage finished
    "D:\\FreeCAD 1.1\\bin\\python.exe" agent\\geo_probe.py --step out\\replay\\铜套_TongTao\\op_4.step

agent 进程用标准 Python（.venv），几何查询走这个子进程，两边环境互不污染。
盲解析只允许 --stage blank：成品 STEP 是留出验证的对照物，不能进解析输入。

输出字段：
    stage / part / part_file / sha1 / volume_mm3 / bbox_mm / bbox_z_mm /
    com_mm / faces_total / cylinders / cones / planes / planes_z / tol_mm
圆柱与圆锥的 from/to 是**绝对**轴向坐标（沿统一后的轴，见 geokernel 的说明），
不是相对曲面 Center 的偏移。
"""
import argparse
import glob
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import FreeCAD  # noqa: F401  —— 必须早于 Part
import geokernel as gk


def find_part(name):
    cands = [d for d in sorted(os.listdir(gk.DATA))
             if os.path.isdir(os.path.join(gk.DATA, d))]
    for d in cands:
        if name == d:
            return os.path.join(gk.DATA, d)
    hits = [d for d in cands if name in d]
    if len(hits) == 1:
        return os.path.join(gk.DATA, hits[0])
    raise SystemExit('找不到或无法唯一确定工件 %r；可选：%s'
                     % (name, ', '.join(cands)))


def stage_step(folder, stage):
    prefix = {'blank': '毛坯', 'finished': '成品'}.get(stage)
    if prefix is None:
        raise SystemExit('stage=%r 必须用 --step 指定具体文件' % stage)
    files = sorted(glob.glob(os.path.join(folder, prefix + '_*.step')))
    if not files:
        raise SystemExit('没有 %s STEP：%s' % (prefix, folder))
    return files[0]


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, 'rb') as fh:
        for block in iter(lambda: fh.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description='STEP 几何探针')
    ap.add_argument('part', nargs='?', help='工件名或子串，如 铜套')
    ap.add_argument('--step', help='直接指定 STEP 路径（中间态用）')
    ap.add_argument('--stage', choices=('blank', 'finished', 'intermediate'),
                    help='blank/finished 按工件目录找；intermediate 必须配 --step')
    args = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    if not args.part and not args.step:
        raise SystemExit('用法: geo_probe.py <工件名> --stage blank|finished，'
                         '或 geo_probe.py --step <路径>')

    folder = find_part(args.part) if args.part else None
    stage = args.stage or ('intermediate' if args.step else 'finished')
    if args.step:
        path = os.path.abspath(args.step)
        if not os.path.isfile(path):
            raise SystemExit('STEP 不存在：%s' % path)
    else:
        if stage == 'intermediate':
            raise SystemExit('stage=intermediate 必须用 --step 指定文件')
        path = stage_step(folder, stage)

    shape = gk.read_step(path)
    bb = shape.BoundBox
    sig = gk.face_signature(shape)
    try:
        com = shape.CenterOfMass
        com_mm = [round(com.x, 4), round(com.y, 4), round(com.z, 4)]
    except Exception:
        com_mm = None

    planes_z = [
        {'z_mm': p['offset'], 'area_mm2': p['area']}
        for p in sig['planes']
        if abs(abs(p['normal'][2]) - 1.0) <= 1e-6
    ]

    out = {
        'stage': stage,
        'part': os.path.basename(folder) if folder else None,
        'part_file': os.path.basename(path),
        'sha1': sha1_of(path),
        'volume_mm3': sig['volume'],
        'bbox_mm': {
            'x': round(bb.XLength, 4),
            'y': round(bb.YLength, 4),
            'z': round(bb.ZLength, 4),
        },
        'bbox_z_mm': [round(bb.ZMin, 4), round(bb.ZMax, 4)],
        'com_mm': com_mm,
        'faces_total': sig['faces'],
        'cylinders': [
            {'axis': c['axis'], 'dia_mm': c['dia'],
             'axis_point_mm': c['axis_point'],
             'from_mm': c['from'], 'to_mm': c['to'], 'area_mm2': c['area']}
            for c in sig['cylinders']
        ],
        'cones': [
            {'axis': c['axis'], 'semi_angle_deg': c['semi_angle_deg'],
             'radius_mid_mm': c['radius_mid'],
             'axis_point_mm': c['axis_point'],
             'from_mm': c['from'], 'to_mm': c['to'], 'area_mm2': c['area']}
            for c in sig['cones']
        ],
        'planes': [
            {'normal': p['normal'], 'offset_mm': p['offset'],
             'area_mm2': p['area']}
            for p in sig['planes']
        ],
        'planes_z': planes_z,
        'tol_mm': gk.TOL_MM,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
