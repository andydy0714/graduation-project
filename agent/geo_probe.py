# -*- coding: utf-8 -*-
"""几何探针：由 FreeCAD 自带的 python.exe 执行，把成品实测几何以 JSON 打到 stdout。

    "D:\\FreeCAD 1.1\\bin\\python.exe" agent\\geo_probe.py 铜套

agent 进程用标准 Python（.venv），几何查询走这个子进程，两边环境互不污染。
"""
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import FreeCAD  # noqa: F401  —— 必须早于 Part
import geokernel as gk
from audit_dims import cylinders_of, planes_of


def find_part(name):
    for d in sorted(os.listdir(gk.DATA)):
        full = os.path.join(gk.DATA, d)
        if os.path.isdir(full) and (name == d or name in d):
            return full
    raise SystemExit('找不到工件 %r；可选：%s'
                     % (name, ', '.join(sorted(os.listdir(gk.DATA)))))


def main():
    if len(sys.argv) < 2:
        raise SystemExit('用法: python agent/geo_probe.py <工件名>')
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    folder = find_part(sys.argv[1])
    files = sorted(glob.glob(os.path.join(folder, '成品_*.step')))
    if not files:
        raise SystemExit('没有成品 STEP：%s' % folder)

    shape = gk.read_step(files[0])
    bb = shape.BoundBox
    out = {
        'part': os.path.basename(folder),
        'part_file': os.path.basename(files[0]),
        'bbox_mm': {
            'x': round(bb.XLength, 3),
            'y': round(bb.YLength, 3),
            'z': round(bb.ZLength, 3),
        },
        'cylinders': [
            {'axis': a, 'dia_mm': d, 'from_mm': z0, 'to_mm': z1}
            for a, d, z0, z1 in cylinders_of(shape)
            if a in ('Z', 'X', 'Y')
        ],
        'planes_z': [{'z_mm': z, 'area_mm2': area} for z, area in planes_of(shape)],
        'tol_mm': gk.TOL_MM,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
