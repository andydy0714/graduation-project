# -*- coding: utf-8 -*-
"""几何内核封装（geokernel）：本项目与 FreeCAD / Open CASCADE 打交道的唯一入口。

上层模块（算子库 operators.py、重演引擎 replay.py、几何查询工具 geotools.py、
验证 verify_geo.py、附图 make_fig.py）一律经过本模块调用几何内核，不直接用
Part 接口。这样做有三个目的：

  1. 容差、有效性检查、读回复检这类容易写错又必须一致的地方只写一次；
  2. 每次布尔运算都产生一条统一格式的运算记录，逐步累积即成为可追溯的操作日志；
  3. 将来若更换或升级几何内核，只改这一个文件。

自检（读回 data/ 下 10 件工件的毛坯与成品，核对体积、包围盒与布尔包含关系，
结果写入 exp/dataset_selfcheck.json）：

    "D:\\FreeCAD 1.1\\bin\\python.exe" src\\geokernel.py --selfcheck
"""

import glob
import itertools
import json
import math
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, r'D:\FreeCAD 1.1\bin')
sys.path.insert(0, r'D:\FreeCAD 1.1\lib')

import FreeCAD
import Import
import Part

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 工程根
DATA = os.path.join(ROOT, 'data')                                    # 10 个典型工件
OUT = os.path.join(ROOT, 'out')                                      # 中间模型、日志、附图
EXP = os.path.join(ROOT, 'exp')                                      # 实验记录与统计结果

# 工艺尺寸判定阈值（mm），与开题报告的技术指标一致：关键尺寸偏差不得超过它
TOL_MM = 0.1
# 纯数值比较容差（mm）：只用于「两个坐标是否算同一点」这类判断，不用于工艺判定
TOL_NUMERIC = 1e-6
# 退化面面积阈值（mm²）：布尔运算在刀刃、相切处会留下面积 ~1e-7 的碎片面。
# 这种面没有可测的几何量——面积乘上任何尺度都远小于 0.1mm 判定阈值——留着
# 只会让「未配对面」计数误报：接头工件六方刀刃两侧各有 6 片，合并后总面积
# 4.6e-7，被当成两张未配对平面，把几何正确的末态判成 mismatch。
TINY_FACE_AREA = 1e-6

_DOC_SEQ = itertools.count(1)


# ---------------------------------------------------------------- 读 / 写

def read_step(path):
    """读入 STEP，返回其中一个实体（Part.Shape）。

    走 Import.insert 通道，与 write_step 的 exportStep 不是同一条代码路径，
    因此「写出再读回」构成一次独立复检。文件里若不止一个实体就报错，
    免得后续布尔运算拿到意料之外的形状。
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    doc = FreeCAD.newDocument('rd_%d' % next(_DOC_SEQ))
    try:
        Import.insert(path, doc.Name)
        shapes = [o.Shape for o in doc.Objects if hasattr(o, 'Shape')]
    finally:
        FreeCAD.closeDocument(doc.Name)
    if len(shapes) != 1:
        raise ValueError('%s: 期望 1 个实体，实际读到 %d 个' % (path, len(shapes)))
    shape = shapes[0]
    if shape.isNull() or not shape.isValid():
        raise ValueError('%s: 实体无效' % path)
    return shape


def write_step(shape, path, tol_rel=1e-4, tol_abs=1e-3):
    """写出 STEP 并立刻读回复检，返回读回后的实体。

    STEP 往返不是逐字节无损：小孔与内槽相交处可能被写出器按公差修整，
    体积差在 0.01% 量级是正常的（对 0.1mm 的工艺判定没有影响）。因此容差取
    max(tol_abs, |V| * tol_rel)，而不是 1e-9；超过这个量级仍然报错。
    """
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    shape.exportStep(path)
    back = read_step(path)
    dv = abs(back.Volume - shape.Volume)
    tol = max(tol_abs, abs(shape.Volume) * tol_rel)
    if dv > tol:
        raise ValueError('%s: 读回体积不一致 %.6f vs %.6f（差 %.6f > %.6f）'
                         % (path, back.Volume, shape.Volume, dv, tol))
    return back


# ---------------------------------------------------------------- 查询

def bbox_tuple(shape):
    """包围盒 (xmin, ymin, zmin, xmax, ymax, zmax)，便于比较与写进日志。

    用 optimalBoundingBox() 而不是 Shape.BoundBox：FreeCAD 对**裁剪过的曲面**
    （部分圆环面、样条面）的 BoundBox 是按底层整张曲面估的，会把一段 R5
    圆角段的包围盒放大到 11.906（实际 11.000），让一件几何正确的零件在
    bbox 检查上判负。optimalBoundingBox 按实际面求紧包围盒；取不到或为空
    时退回 BoundBox。
    """
    bb = None
    opt = getattr(shape, 'optimalBoundingBox', None)
    if opt is not None:
        try:
            cand = opt()
            if cand.isValid():
                bb = cand
        except Exception:
            bb = None
    if bb is None:
        bb = shape.BoundBox
    return (bb.XMin, bb.YMin, bb.ZMin, bb.XMax, bb.YMax, bb.ZMax)


def describe(shape):
    """一个实体的一句话体检：有效性、实体数、面数、体积、包围盒尺寸。"""
    bb = bbox_tuple(shape)
    return {
        'valid': bool(shape.isValid()),
        'solids': len(shape.Solids),
        'faces': len(shape.Faces),
        'volume': shape.Volume,
        'bbox': [round(v, 6) for v in bb],
        'size': [round(bb[3] - bb[0], 6), round(bb[4] - bb[1], 6),
                 round(bb[5] - bb[2], 6)],
    }


def contains_bbox(outer, inner, tol=TOL_NUMERIC):
    """inner 的包围盒是否完全落在 outer 的包围盒内（必要条件，不是充分条件）。"""
    o, i = bbox_tuple(outer), bbox_tuple(inner)
    return all(i[k] >= o[k] - tol for k in range(3)) and all(i[k] <= o[k] + tol for k in range(3, 6))


def max_bbox_diff(a, b):
    """两个实体包围盒六个面的最大差值（mm），用于判断方位是否一致。"""
    ba, bb_ = bbox_tuple(a), bbox_tuple(b)
    return max(abs(ba[k] - bb_[k]) for k in range(6))


# ---------------------------------------------------------------- 造形
#
# 算子库（operators.py）只调这里造刀具体；工艺语义（车外圆、切槽……）不放进内核。
# 所有造形函数都返回 Part.Shape，并做最基本的参数校验；有效性由 cut/write_step 再查。

def _v(p):
    """三元组 / FreeCAD.Vector -> FreeCAD.Vector。"""
    if isinstance(p, FreeCAD.Vector):
        return p
    if len(p) != 3:
        raise ValueError('点必须是三元组: %r' % (p,))
    return FreeCAD.Vector(float(p[0]), float(p[1]), float(p[2]))


def cylinder(dia, p0, p1):
    """以 p0、p1 为两底面圆心的圆柱实体。"""
    if dia <= 0:
        raise ValueError('圆柱直径必须 > 0: %r' % dia)
    a, b = _v(p0), _v(p1)
    axis = b - a
    length = axis.Length
    if length <= TOL_NUMERIC:
        raise ValueError('圆柱长度必须 > 0: %r -> %r' % (p0, p1))
    return Part.makeCylinder(dia / 2.0, length, a, axis.normalize())


def tube(d_out, d_in, p0, p1):
    """圆管实体：外径 d_out、内径 d_in（d_in=0 时就是实心圆柱）。"""
    if d_out <= 0:
        raise ValueError('圆管外径必须 > 0: %r' % d_out)
    if d_in < 0 or d_in >= d_out:
        raise ValueError('圆管内径必须 0 <= d_in < d_out: %r / %r' % (d_in, d_out))
    outer = cylinder(d_out, p0, p1)
    if d_in <= TOL_NUMERIC:
        return outer
    inner = cylinder(d_in, p0, p1)
    res = outer.cut(inner)
    if res.isNull() or not res.isValid() or len(res.Solids) != 1:
        raise ValueError('圆管造形失败 %.3f/%.3f（%s）' % (d_out, d_in, describe(res)))
    return res


def cone(d1, d2, p0, p1):
    """圆台实体：p0 端直径 d1，p1 端直径 d2；两端相等时退化为圆柱。"""
    if d1 < 0 or d2 < 0 or (d1 <= TOL_NUMERIC and d2 <= TOL_NUMERIC):
        raise ValueError('圆锥直径不合法: %r / %r' % (d1, d2))
    if abs(d1 - d2) <= TOL_NUMERIC:
        return cylinder(d1, p0, p1)      # makeCone 不接受等半径
    a, b = _v(p0), _v(p1)
    axis = b - a
    length = axis.Length
    if length <= TOL_NUMERIC:
        raise ValueError('圆锥长度必须 > 0: %r -> %r' % (p0, p1))
    return Part.makeCone(d1 / 2.0, d2 / 2.0, length, a, axis.normalize())


def cone_ring(d1, d2, d_in, p0, p1):
    """圆台减去同轴圆柱，得到环状刀具体。

    d1/d2 是圆台在 p0/p1 端的直径，d_in 是内圆柱直径；要求内圆柱完全落在
    圆台内（d_in <= min(d1,d2)），结果是一圈楔形材料。
    """
    if d_in <= 0 or d_in > min(d1, d2) + TOL_NUMERIC:
        raise ValueError('cone_ring 内径必须 <= min(d1,d2): %r / %r,%r'
                         % (d_in, d1, d2))
    outer = cone(d1, d2, p0, p1)
    inner = cylinder(d_in, p0, p1)
    res = outer.cut(inner)
    if res.isNull() or not res.isValid() or len(res.Solids) != 1:
        raise ValueError('cone_ring 造形失败（%s）' % describe(res))
    return res


def cone_shell(d_out1, d_out2, d_in1, d_in2, p0, p1):
    """双圆台环：外圆台 d_out1→d_out2 减去内圆台 d_in1→d_in2。

    与 cone_ring 的区别是内边界也可以是斜的。外圆角倒角要保留 r 小于
    45° 锥面的材料，刀具体就必须是「大圆柱减去内锥」，不能是「锥减去圆柱」：
    后者把刀具体放在锥面内侧，切出来的是台阶而不是倒角。
    """
    if min(d_out1, d_out2, d_in1, d_in2) < 0:
        raise ValueError('cone_shell 直径不能为负: %r / %r / %r / %r'
                         % (d_out1, d_out2, d_in1, d_in2))
    if d_in1 > d_out1 + TOL_NUMERIC or d_in2 > d_out2 + TOL_NUMERIC:
        raise ValueError('cone_shell 内圆台必须在外圆台内: %r,%r / %r,%r'
                         % (d_in1, d_in2, d_out1, d_out2))
    outer = cone(d_out1, d_out2, p0, p1)
    inner = cone(d_in1, d_in2, p0, p1)
    res = outer.cut(inner)
    if res.isNull() or not res.isValid() or len(res.Solids) != 1:
        raise ValueError('cone_shell 造形失败（%s）' % describe(res))
    return res


def box(p0, p1):
    """轴对齐长方体：p0/p1 是体对角线两个角点。"""
    a, b = _v(p0), _v(p1)
    dx, dy, dz = b.x - a.x, b.y - a.y, b.z - a.z
    if dx <= 0 or dy <= 0 or dz <= 0:
        raise ValueError('长方体必须给两个不同角点: %r -> %r' % (p0, p1))
    return Part.makeBox(dx, dy, dz, FreeCAD.Vector(min(a.x, b.x), min(a.y, b.y), min(a.z, b.z)))


def hex_prism(across_flats, z0, z1, phase_deg=30.0):
    """正六棱柱（对边宽 across_flats），轴向 z0..z1，与 Z 轴同轴。

    phase_deg=30 时顶点在 30°/90°/…，侧面法向为 ±X、±60° 方向——与
    build_parts.hex_prism 的取法一致。铣六方的刀具体靠它挖出「圆柱内、
    六方外」的材料；角度取法必须与成品模型相同，否则六个平面会整体转 30°，
    逐面对比时六个平面全部对不上。
    """
    if across_flats <= 0:
        raise ValueError('六方对边宽必须 > 0: %r' % across_flats)
    length = z1 - z0
    if abs(length) <= TOL_NUMERIC:
        raise ValueError('六棱柱轴向长度不能为 0: %r..%r' % (z0, z1))
    if length < 0:
        z0, length = z1, -length
    R = across_flats / math.sqrt(3.0)          # 外接圆半径
    phase = math.radians(phase_deg)
    pts = [FreeCAD.Vector(R * math.cos(phase + i * math.pi / 3.0),
                          R * math.sin(phase + i * math.pi / 3.0), z0)
           for i in range(6)]
    pts.append(pts[0])
    face = Part.Face(Part.makePolygon(pts))
    solid = face.extrude(FreeCAD.Vector(0.0, 0.0, length))
    if hasattr(solid, 'removeSplitter'):
        solid = solid.removeSplitter()
    if solid.isNull() or not solid.isValid() or len(solid.Solids) != 1:
        raise ValueError('六棱柱造形失败（%s）' % describe(solid))
    return solid


def prism_shell(d_out, across_flats, z0, z1):
    """铣六方的去除体：外圆柱 minus 六棱柱，即「圆柱内、六方外」的料。"""
    outer = cylinder(d_out, (0.0, 0.0, z0), (0.0, 0.0, z1))
    res = outer.cut(hex_prism(across_flats, z0, z1))
    if res.isNull() or not res.isValid() or len(res.Solids) != 1:
        raise ValueError('六方去除体造形失败（%s）' % describe(res))
    return res


def flats_cutter(across_flats, d_out, z0, z1):
    """铣两扁的去除体：|x| > across_flats/2 的两块料（扁面法向 ±X）。"""
    if across_flats <= 0 or d_out <= across_flats:
        raise ValueError('两扁对边 %.3f 必须小于外径 %.3f'
                         % (across_flats, d_out))
    half = across_flats / 2.0
    R = d_out / 2.0
    a = box((half, -R, z0), (R, R, z1))
    b = box((-R, -R, z0), (-half, R, z1))
    res = a.fuse(b)
    if hasattr(res, 'removeSplitter'):
        res = res.removeSplitter()
    if res.isNull() or not res.isValid():
        raise ValueError('两扁去除体造形失败（%s）' % describe(res))
    return res


def eccentric_shell(d_out, dia, offset_y, z0, z1):
    """车偏心轴颈的去除体：包住工件的大圆柱 minus 偏心圆柱（轴线偏 +Y）。"""
    outer = cylinder(d_out, (0.0, 0.0, z0), (0.0, 0.0, z1))
    pin = cylinder(dia, (0.0, offset_y, z0), (0.0, offset_y, z1))
    res = outer.cut(pin)
    if res.isNull() or not res.isValid():
        raise ValueError('偏心轴颈去除体造形失败（%s）' % describe(res))
    return res


def keyway_cutter(axis_dia, depth, width, z0, z1):
    """A 型圆头平键槽的去除体，开在 +X 一侧。

    槽底平面距轴线 R - depth（R = axis_dia/2，即图样标注的 d - t），
    两侧壁 y = ±width/2，槽长 z0..z1 含两端 R = width/2 的圆头。
    与 build_parts.keyway 的取法逐点一致：同一段轴、同一个槽，重演的
    去除体与建模时的布尔减落在同一位置，否则槽底平面和两个圆头端面
    会整体错位。
    """
    R = axis_dia / 2.0
    if depth <= 0 or depth >= R:
        raise ValueError('键槽深 %.3f 必须在 0..R(%.3f) 之间' % (depth, R))
    if width <= 0:
        raise ValueError('键槽宽必须 > 0: %r' % width)
    length = z1 - z0
    if length < width:
        raise ValueError('键槽长 %.3f 小于槽宽 %.3f' % (length, width))
    x_bot = R - depth
    x_out = R + 5.0
    r_end = width / 2.0
    parts = []
    if length - width > TOL_NUMERIC:
        parts.append(box((x_bot, -r_end, z0 + r_end),
                         (x_out, r_end, z1 - r_end)))
    for zc in (z0 + r_end, z1 - r_end):
        parts.append(cylinder(2.0 * r_end, (x_bot, 0.0, zc),
                              (x_out, 0.0, zc)))
    cutter = parts[0]
    for p in parts[1:]:
        cutter = cutter.fuse(p)
    if hasattr(cutter, 'removeSplitter'):
        cutter = cutter.removeSplitter()
    if cutter.isNull() or not cutter.isValid():
        raise ValueError('键槽去除体造形失败（%s）' % describe(cutter))
    return cutter


def revolve_profile(points, axis_point=(0.0, 0.0, 0.0), axis_dir=(0.0, 0.0, 1.0)):
    """把 (半径, 轴向坐标) 点列围成的闭合截面绕轴旋转 360°，得到回转实体。

    点列按给定的轴向坐标（默认 Z）解释；首尾不重合时自动闭合。
    截面可以碰到轴线，也可以是一圈环状截面（如倒角刀具体）。
    """
    if len(points) < 3:
        raise ValueError('回转截面至少 3 个点')
    pts = [FreeCAD.Vector(float(r), 0.0, float(z)) for r, z in points]
    if (pts[0] - pts[-1]).Length > TOL_NUMERIC:
        pts.append(pts[0])
    face = Part.Face(Part.makePolygon(pts))
    solid = face.revolve(_v(axis_point), _v(axis_dir), 360.0)
    if hasattr(solid, 'removeSplitter'):
        solid = solid.removeSplitter()
    if solid.isNull() or not solid.isValid() or len(solid.Solids) != 1:
        raise ValueError('回转造形失败（%s）' % describe(solid))
    return solid


def revolve_segments(segments, axis_point=(0.0, 0.0, 0.0),
                     axis_dir=(0.0, 0.0, 1.0)):
    """把由直线段/圆弧段围成的闭合截面绕轴旋转 360°，得到回转实体。

    segments 是首尾相接的有序段列，每段为：
      ('line', (r0, z0), (r1, z1))
      ('arc',  (r0, z0), (rm, zm), (r1, z1))   # 三点式：起点、弧上一点、终点
    圆弧可以是任意圆心/半径，用于 R 圆弧过渡这类不能用直线近似的母线。
    """
    if not segments:
        raise ValueError('回转截面至少 1 段')
    edges = []
    for seg in segments:
        if seg[0] == 'line':
            a = FreeCAD.Vector(float(seg[1][0]), 0.0, float(seg[1][1]))
            b = FreeCAD.Vector(float(seg[2][0]), 0.0, float(seg[2][1]))
            if (a - b).Length <= TOL_NUMERIC:
                raise ValueError('回转截面的直线段长度为 0: %r' % (seg,))
            edges.append(Part.makeLine(a, b))
        elif seg[0] == 'arc':
            a = FreeCAD.Vector(float(seg[1][0]), 0.0, float(seg[1][1]))
            m = FreeCAD.Vector(float(seg[2][0]), 0.0, float(seg[2][1]))
            b = FreeCAD.Vector(float(seg[3][0]), 0.0, float(seg[3][1]))
            edges.append(Part.Edge(Part.Arc(a, m, b)))
        else:
            raise ValueError('未知截面段类型: %r' % (seg[0],))
    wire = Part.Wire(edges)
    if not wire.isClosed():
        raise ValueError('回转截面不闭合：相邻段端点不重合')
    face = Part.Face(wire)
    solid = face.revolve(_v(axis_point), _v(axis_dir), 360.0)
    if hasattr(solid, 'removeSplitter'):
        solid = solid.removeSplitter()
    if solid.isNull() or not solid.isValid() or len(solid.Solids) != 1:
        raise ValueError('回转造形失败（%s）' % describe(solid))
    return solid


def gear_face(module, teeth, alpha_deg, tip_dia, root_dia):
    """渐开线直齿外齿轮的端面齿廓（Z=0 处的 Face）。

    齿顶圆、齿根圆是精确圆弧，左右齿廓是沿齿廓按渐开线展开的样条；
    齿槽按 z 等分，第 k 齿的中心在 k·2π/z 处。构建一个齿的四个边界后
    由 Part.Wire 闭合，得到整圈端面。
    """
    if module <= 0 or teeth < 4:
        raise ValueError('齿轮参数不合法: m=%r z=%r' % (module, teeth))
    if not (0.0 < alpha_deg < 45.0):
        raise ValueError('压力角不合法: %r' % alpha_deg)

    def inv(a):
        return math.tan(a) - a

    def flank_angle(r, alpha):
        r_p = module * teeth / 2.0
        r_b = r_p * math.cos(alpha)
        psi = math.pi * module / (4.0 * r_p)
        ar = math.acos(min(1.0, r_b / r))
        return psi + (inv(ar) - inv(alpha))

    alpha = math.radians(float(alpha_deg))
    r_tip, r_root = tip_dia / 2.0, root_dia / 2.0
    r_b = module * teeth / 2.0 * math.cos(alpha)
    if r_root >= r_tip:
        raise ValueError('齿根圆 φ%.3f 必须小于齿顶圆 φ%.3f'
                         % (root_dia, tip_dia))
    if r_root < r_b - TOL_NUMERIC:
        raise ValueError('齿根圆 φ%.3f 小于基圆 φ%.3f，齿廓会穿过基圆'
                         % (root_dia, 2.0 * r_b))
    pitch = 2.0 * math.pi / teeth
    nf = 10
    rs = [r_root + (r_tip - r_root) * i / (nf - 1) for i in range(nf)]
    edges = []
    for k in range(teeth):
        th = k * pitch
        pts = [FreeCAD.Vector(
            r * math.cos(th - flank_angle(r, alpha)),
            r * math.sin(th - flank_angle(r, alpha)), 0.0) for r in rs]
        spl = Part.BSplineCurve()
        spl.interpolate(pts)
        edges.append(Part.Edge(spl))
        a_t = flank_angle(r_tip, alpha)
        c = Part.Circle(FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(0, 0, 1), r_tip)
        edges.append(Part.Edge(Part.ArcOfCircle(c, th - a_t, th + a_t)))
        pts = [FreeCAD.Vector(
            r * math.cos(th + flank_angle(r, alpha)),
            r * math.sin(th + flank_angle(r, alpha)), 0.0) for r in reversed(rs)]
        spl = Part.BSplineCurve()
        spl.interpolate(pts)
        edges.append(Part.Edge(spl))
        a_r = flank_angle(r_root, alpha)
        c = Part.Circle(FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(0, 0, 1), r_root)
        edges.append(Part.Edge(Part.ArcOfCircle(c, th + a_r, th + pitch - a_r)))
    face = Part.Face(Part.Wire(edges))
    if face.isNull() or not face.isValid():
        raise ValueError('齿轮端面齿廓无效（m=%r z=%r）' % (module, teeth))
    return face


def gear_slot_cutter(module, teeth, alpha_deg, tip_dia, root_dia, z0, z1):
    """滚齿去除体：齿顶圆圆柱减去齿廓棱柱，剩下的就是 z0..z1 段的齿槽。

    外圆柱取齿顶圆 +2mm，因此齿槽在齿顶之外由一圈环带连成一个实体；
    齿顶以上那圈是空气，不改变去除结果。不要求单一实体。
    """
    if z1 <= z0:
        raise ValueError('滚齿轴向范围不合法: %r..%r' % (z0, z1))
    face = gear_face(module, teeth, alpha_deg, tip_dia, root_dia)
    prism = face.extrude(FreeCAD.Vector(0.0, 0.0, z1 - z0))
    prism = prism.translate(FreeCAD.Vector(0.0, 0.0, z0))
    # 外圆柱取齿顶圆 +2mm：刀具体要比工件外缘大，避免与齿顶面共面。
    outer = cylinder(tip_dia + 2.0, (0.0, 0.0, z0), (0.0, 0.0, z1))
    tool = outer.cut(prism)
    if tool.isNull() or not tool.isValid() or not tool.Solids:
        raise ValueError('滚齿去除体造形失败（%s）' % describe(tool))
    return tool


def translated(shape, v):
    """平移副本；不修改原实体。"""
    return shape.translated(_v(v))


def rotated(shape, axis, angle_deg, center=(0.0, 0.0, 0.0)):
    """绕轴旋转副本；不修改原实体。"""
    return shape.rotated(_v(center), _v(axis), float(angle_deg))


# ---------------------------------------------------------------- 特征与截面

def _canonical_axis(axis):
    """把轴向统一到「第一个非零分量为正」，返回 (axis, flipped)。

    同一个圆柱面在不同模型里可能因面朝向不同而给出相反的 Axis；统一之后
    from/to 才能直接比较，半角也要跟着翻转才保持同一物理锥面。
    """
    for comp in (axis.x, axis.y, axis.z):
        if abs(comp) > TOL_NUMERIC:
            if comp < 0:
                return FreeCAD.Vector(-axis.x, -axis.y, -axis.z), True
            return axis, False
    return axis, False


def _axial_range(face, axis):
    """面在**绝对**轴向 axis 上的投影范围 (min, max)，用于圆柱/圆锥的起止。

    用顶点坐标 P·axis，而不是相对 Surface.Center 的偏移：Center 是曲面
    参数中心，位置随面的大小变化，相对值会让同一特征在不同模型里得到不同
    的 from/to，配对时出现假匹配。整圆面没有顶点时，退回包围盒 8 个角点。
    """
    ts = [v.Point.x * axis.x + v.Point.y * axis.y + v.Point.z * axis.z
          for v in face.Vertexes]
    if not ts:
        bb = face.BoundBox
        for x in (bb.XMin, bb.XMax):
            for y in (bb.YMin, bb.YMax):
                for z in (bb.ZMin, bb.ZMax):
                    ts.append(x * axis.x + y * axis.y + z * axis.z)
    return min(ts), max(ts)


def _r(v):
    return round(float(v), 4)


def _rv(v):
    return [_r(v.x), _r(v.y), _r(v.z)]


def _same_axis_line(p, c):
    """两条轴线是否重合：轴向同向，且轴线上一点之差没有垂直分量。

    不能只比 axis_point 的 x/y——那等于假定轴一定沿 Z。键槽两端的半圆柱面
    轴沿 X，只在 z 上不同，比 x/y 会把它们当成同一根轴、进而因轴向区间
    完全相同而错误合并成一块。
    """
    if p['axis'] != c['axis']:
        return False
    ax = p['axis']
    dp = [p['axis_point'][k] - c['axis_point'][k] for k in range(3)]
    t = sum(dp[k] * ax[k] for k in range(3))
    return all(abs(dp[k] - t * ax[k]) <= TOL_NUMERIC for k in range(3))


def _merge_cylinders(features):
    """合并同轴、同直径、轴向首尾相接的圆柱面。

    两刀各车一段会在同一段外圆上留下接缝，面被拆成两段；几何上仍是同一个
    圆柱。不合并，compare_shapes 会把「面分段不同」误判成几何不同。
    只在轴向严格相接（间隙 <= 1e-6）时合并；中间隔了槽/台阶的不合并。

    另外合并轴向区间完全相同、同轴同径的两块：同一根圆柱面上不可能有两块
    轴向范围完全一样又互不相连的面，它们只能是**角度方向**被切开的两段。
    滚齿时齿坯外圆的 B-Rep 接缝（θ=0）正好落在一个齿顶上，滚完那一圈齿顶
    被切成两块半宽的圆弧面，面积之和与成品的一整块相等——不合并就会报
    「候选多一块 φ615 圆柱面」，把正确的齿形判成不相符。
    """
    out = []
    for c in sorted(features, key=lambda d: (-d['dia'], d['axis'], d['from'])):
        if out:
            p = out[-1]
            same_line = _same_axis_line(p, c)
            contiguous = abs(p['to'] - c['from']) <= TOL_NUMERIC
            same_span = (abs(p['from'] - c['from']) <= TOL_NUMERIC
                         and abs(p['to'] - c['to']) <= TOL_NUMERIC)
            if (same_line and abs(p['dia'] - c['dia']) <= TOL_NUMERIC
                    and (contiguous or same_span)):
                p['to'] = c['to']
                p['area'] = _r(p['area'] + c['area'])
                continue
        out.append(dict(c))
    return out


def cylinder_features(shape):
    """圆柱面清单（含轴线位置）：axis/dia/axis_point/from/to/area。

    axis_point 是轴线上一点（Part.Cylinder.Center），径向孔的 y/z 位置靠它保留；
    from/to 是**绝对**轴向起止（沿统一后的 axis 量），不是相对 Center 的偏移，
    也不是包围盒的 Z 范围。首尾相接的同径同轴面已合并（见 _merge_cylinders）。
    """
    out = []
    for f in shape.Faces:
        if f.Area <= TINY_FACE_AREA:
            continue
        s = f.Surface
        if not isinstance(s, Part.Cylinder):
            continue
        ax, _ = _canonical_axis(s.Axis)
        z0, z1 = _axial_range(f, ax)
        out.append({
            'axis': _rv(ax),
            'dia': _r(2.0 * s.Radius),
            'axis_point': _rv(s.Center),
            'from': _r(z0),
            'to': _r(z1),
            'area': _r(f.Area),
        })
    return _merge_cylinders(out)


def cone_features(shape):
    """圆锥面清单（倒角、锥面）：axis/semi_angle/radius/axis_point/from/to/area。

    Part.Cone 只给 Center 处的半径与半角，半径随轴向变化；比对时用半角、
    面中点半径、轴线位置和轴向范围四项。
    """
    out = []
    for f in shape.Faces:
        if f.Area <= TINY_FACE_AREA:
            continue
        s = f.Surface
        if not isinstance(s, Part.Cone):
            continue
        ax, flipped = _canonical_axis(s.Axis)
        semi = math.degrees(s.SemiAngle)
        if flipped:
            semi = -semi
        z0, z1 = _axial_range(f, ax)
        # Part.Cone.Radius 是曲面参数中心处的半径；刀具体带越程时，裁出来的
        # 面只是整张锥面的一段，Center 落在面外，半径读数会跟着刀具体变。
        # 取面轴向中点处的半径才是这张面的不变量。
        t_center = s.Center.x * ax.x + s.Center.y * ax.y + s.Center.z * ax.z
        t_mid = 0.5 * (z0 + z1)
        r_mid = getattr(s, 'Radius', 0.0) + (t_mid - t_center) * math.tan(math.radians(semi))
        out.append({
            'axis': _rv(ax),
            'semi_angle_deg': _r(semi),
            'radius_mid': _r(r_mid),
            'radius_center': _r(getattr(s, 'Radius', 0.0)),
            'axis_point': _rv(s.Center),
            'from': _r(z0),
            'to': _r(z1),
            'area': _r(f.Area),
        })
    return sorted(out, key=lambda d: (-d['radius_mid'], d['axis'], d['from']))


def _merge_tori(features):
    """合并同一张环面上的面片（同轴、同主/次半径、同中心）。"""
    groups = {}
    for t in features:
        key = (tuple(t['axis']), t['major'], t['minor'], tuple(t['center']))
        if key in groups:
            g = groups[key]
            g['area'] = _r(g['area'] + t['area'])
            g['from'] = min(g['from'], t['from'])
            g['to'] = max(g['to'], t['to'])
        else:
            groups[key] = dict(t)
    return sorted(groups.values(), key=lambda d: (d['from'], d['major']))


def torus_features(shape):
    """圆环面清单（R 圆弧过渡绕轴回转出来的面）。

    Part.Toroid 的 Center 是整张环面的中心（落在轴线上），MajorRadius 是中心
    到管心的距离，MinorRadius 是管半径；三者加轴向范围才能把「同一个 R、不同
    位置的圆角」与「不同 R 的圆角」分开。R5 过渡的 R 在几何上唯一地体现在
    (major, minor) 上，比拿母线上的采样点近似可靠。
    """
    out = []
    for f in shape.Faces:
        if f.Area <= TINY_FACE_AREA:
            continue
        s = f.Surface
        if not isinstance(s, Part.Toroid):
            continue
        ax, _ = _canonical_axis(s.Axis)
        z0, z1 = _axial_range(f, ax)
        out.append({
            'axis': _rv(ax),
            'major': _r(s.MajorRadius),
            'minor': _r(s.MinorRadius),
            'center': _rv(s.Center),
            'from': _r(z0),
            'to': _r(z1),
            'area': _r(f.Area),
        })
    return _merge_tori(out)


def freeform_features(shape):
    """平面/圆柱/圆锥/圆环/球面之外的面（样条、拉伸面等），按曲面类型汇总面积。

    渐开线齿廓是 BSpline 边拉伸出来的 SurfaceOfExtrusion，没有半径/半角之类
    可比的标量；逐面配对又会被布尔运算的面分割搅乱（同一张齿廓面可能被切成
    几块）。按曲面类型汇总总面积：齿廓没滚出来、模数/齿数滚错、齿宽不对，
    总面积都会偏；面数只作参考，不作为判据。
    """
    skip = (Part.Plane, Part.Cylinder, Part.Cone, Part.Toroid, Part.Sphere)
    groups = {}
    for f in shape.Faces:
        if f.Area <= TINY_FACE_AREA:
            continue
        s = f.Surface
        if isinstance(s, skip):
            continue
        key = s.__class__.__name__
        g = groups.setdefault(key, {'faces': 0, 'area': 0.0})
        g['faces'] += 1
        g['area'] += f.Area
    return {k: {'faces': v['faces'], 'area': _r(v['area'])}
            for k, v in sorted(groups.items())}


def _merge_planes(features):
    """合并同一平面上的共面面片（同法向、同 offset），面积相加。

    两刀相邻切削会在同一端面/台肩上留下接缝，B-Rep 把一个平面拆成几块；
    几何上仍是同一个平面。不合并，compare_shapes 会把「面分段不同」误判成
    几何不同——定位销轴工序 5 的 z=17 台肩就出现过 φ30→φ21、φ21→φ18、
    φ18→φ16 三块共面面片，面积和与成品单块一致。
    """
    groups = {}
    for p in features:
        key = (tuple(p['normal']), p['offset'])
        if key in groups:
            groups[key]['area'] = _r(groups[key]['area'] + p['area'])
        else:
            groups[key] = dict(p)
    return sorted(groups.values(), key=lambda d: (d['normal'], d['offset']))


def plane_features(shape):
    """平面清单：normal/offset/area。法向做统一朝向，便于两模型直接比。

    共面面片先合并（见 _merge_planes），再按 normal/offset 排序。
    """
    out = []
    for f in shape.Faces:
        if f.Area <= TINY_FACE_AREA:
            continue
        s = f.Surface
        if not isinstance(s, Part.Plane):
            continue
        n = s.Axis
        # 统一法向：第一个非零分量为正
        for comp in (n.x, n.y, n.z):
            if abs(comp) > TOL_NUMERIC:
                if comp < 0:
                    n = FreeCAD.Vector(-n.x, -n.y, -n.z)
                break
        d = n.x * s.Position.x + n.y * s.Position.y + n.z * s.Position.z
        out.append({
            'normal': _rv(n),
            'offset': _r(d),
            'area': _r(f.Area),
        })
    return _merge_planes(out)


def face_signature(shape):
    """一个实体的面特征总览，供几何探针与验证报告共用。"""
    return {
        'volume': _r(shape.Volume),
        'bbox': [_r(v) for v in bbox_tuple(shape)],
        'faces': len(shape.Faces),
        'cylinders': cylinder_features(shape),
        'cones': cone_features(shape),
        'tori': torus_features(shape),
        'freeform': freeform_features(shape),
        'planes': plane_features(shape),
    }


def max_radius_at(shape, z, thickness=0.01):
    """z 处薄片材料外缘到轴线的最大半径。

    cylinder_features 只认圆柱面：端面倒了角，该处外缘已是锥面，取不到外径。
    用一层薄片与实体求交、取包围盒到轴线的最大距离，锥面也能测到。
    轴心取整体包围盒中心（工件按 Z 轴回转）。
    """
    if thickness <= 0:
        raise ValueError('薄片厚度必须 > 0')
    bb = shape.BoundBox
    m = max(bb.XLength, bb.YLength, 1.0) + 10.0
    slab = Part.makeBox(m, m, thickness,
                        FreeCAD.Vector(bb.Center.x - m / 2.0,
                                       bb.Center.y - m / 2.0,
                                       z - thickness / 2.0))
    inter = shape.common(slab)
    if inter.isNull():
        return None
    ib = inter.BoundBox
    cx, cy = bb.Center.x, bb.Center.y
    # 回转截面的包围盒是正方形，只取四边到轴线的距离；取角点会大 √2 倍。
    r = max(abs(ib.XMin - cx), abs(ib.XMax - cx),
            abs(ib.YMin - cy), abs(ib.YMax - cy))
    return _r(r)


def section_area(shape, z, thickness=0.01):
    """用 z 处一层薄片与实体的交，算截面净面积（mm²）。

    比 shape.slice 可靠：slice 会把内孔轮廓当成独立的面相加，空心件面积会翻倍。
    薄片厚度 0.01mm，面积 = 交体积 / 厚度；边界处会有少量涂抹，比对时取
    远离端面的站位。
    """
    if thickness <= 0:
        raise ValueError('薄片厚度必须 > 0')
    bb = shape.BoundBox
    m = max(bb.XLength, bb.YLength, 1.0) + 10.0
    slab = Part.makeBox(m, m, thickness,
                        FreeCAD.Vector(bb.Center.x - m / 2.0,
                                       bb.Center.y - m / 2.0,
                                       z - thickness / 2.0))
    inter = shape.common(slab)
    if inter.isNull():
        return 0.0
    return inter.Volume / thickness


# ---------------------------------------------------------------- 形状比对

def _parallel(u, v, tol=0.999):
    a, b = _v(u), _v(v)
    return abs(a.dot(b)) >= tol


def _line_distance(p1, u, p2):
    """两条平行轴线（方向 u）之间的距离。"""
    d = _v(p2) - _v(p1)
    u = _v(u).normalize()
    proj = d.dot(u)
    perp = d - u * proj
    return perp.Length


def _interval_gap(a0, a1, b0, b1):
    """两个区间的间隙（重叠时为 0）。"""
    return max(0.0, max(a0, b0) - min(a1, b1))


def _interval_diff(a0, a1, b0, b1):
    """两个区间对应端点的最大差。

    只查重叠（_interval_gap）会把「更长但覆盖了参考区间」的面判成匹配：
    外圆多车或少车 1mm 时区间仍然重叠，必须比端点。
    """
    return max(abs(a0 - b0), abs(a1 - b1))


def _match_cylinders(ref, cand, tol):
    """按直径/轴线/轴向区间做贪心配对，返回 (pairs, unmatched_ref, unmatched_cand)。"""
    used, pairs, unref = set(), [], []
    for i, r in enumerate(ref):
        best, best_score = None, None
        for j, c in enumerate(cand):
            if j in used:
                continue
            if abs(r['dia'] - c['dia']) > tol or not _parallel(r['axis'], c['axis']):
                continue
            line_d = _line_distance(r['axis_point'], r['axis'], c['axis_point'])
            end_d = _interval_diff(r['from'], r['to'], c['from'], c['to'])
            if line_d > tol or end_d > tol:
                continue
            score = abs(r['dia'] - c['dia']) + line_d + end_d
            if best_score is None or score < best_score:
                best, best_score = j, score
        if best is None:
            unref.append(r)
        else:
            used.add(best)
            pairs.append({'ref': r, 'cand': cand[best],
                          'dia_diff': _r(abs(r['dia'] - cand[best]['dia'])),
                          'line_dist': _r(_line_distance(r['axis_point'], r['axis'],
                                                         cand[best]['axis_point'])),
                          'axial_diff': _r(_interval_diff(r['from'], r['to'],
                                                          cand[best]['from'], cand[best]['to']))})
    uncand = [c for j, c in enumerate(cand) if j not in used]
    return pairs, unref, uncand


def _match_planes(ref, cand, tol):
    used, pairs, unref = set(), [], []
    for r in ref:
        best, best_score = None, None
        for j, c in enumerate(cand):
            if j in used or not _parallel(r['normal'], c['normal']):
                continue
            off_d = abs(abs(r['offset']) - abs(c['offset']))
            if off_d > tol:
                continue
            score = off_d
            if best_score is None or score < best_score:
                best, best_score = j, score
        if best is None:
            unref.append(r)
        else:
            used.add(best)
            pairs.append({'ref': r, 'cand': cand[best],
                          'offset_diff': _r(abs(abs(r['offset']) - abs(cand[best]['offset'])))})
    uncand = [c for j, c in enumerate(cand) if j not in used]
    return pairs, unref, uncand


def _match_cones(ref, cand, tol):
    used, pairs, unref = set(), [], []
    for r in ref:
        best, best_score = None, None
        for j, c in enumerate(cand):
            if j in used or not _parallel(r['axis'], c['axis']):
                continue
            if abs(r['semi_angle_deg'] - c['semi_angle_deg']) > 0.5:
                continue
            rad_d = abs(r['radius_mid'] - c['radius_mid'])
            line_d = _line_distance(r['axis_point'], r['axis'], c['axis_point'])
            end_d = _interval_diff(r['from'], r['to'], c['from'], c['to'])
            if rad_d > tol or line_d > tol or end_d > tol:
                continue
            score = rad_d + line_d + end_d
            if best_score is None or score < best_score:
                best, best_score = j, score
        if best is None:
            unref.append(r)
        else:
            used.add(best)
            pairs.append({'ref': r, 'cand': cand[best],
                          'radius_diff': _r(abs(r['radius_mid'] - cand[best]['radius_mid'])),
                          'line_dist': _r(_line_distance(r['axis_point'], r['axis'],
                                                         cand[best]['axis_point'])),
                          'axial_diff': _r(_interval_diff(r['from'], r['to'],
                                                          cand[best]['from'], cand[best]['to']))})
    uncand = [c for j, c in enumerate(cand) if j not in used]
    return pairs, unref, uncand


def _match_tori(ref, cand, tol):
    used, pairs, unref = set(), [], []
    for r in ref:
        best, best_score = None, None
        for j, c in enumerate(cand):
            if j in used or not _parallel(r['axis'], c['axis']):
                continue
            if (abs(r['major'] - c['major']) > tol
                    or abs(r['minor'] - c['minor']) > tol):
                continue
            center_d = (_v(r['center']) - _v(c['center'])).Length
            end_d = _interval_diff(r['from'], r['to'], c['from'], c['to'])
            if center_d > tol or end_d > tol:
                continue
            score = abs(r['major'] - c['major']) + center_d + end_d
            if best_score is None or score < best_score:
                best, best_score = j, score
        if best is None:
            unref.append(r)
        else:
            used.add(best)
            pairs.append({'ref': r, 'cand': cand[best],
                          'major_diff': _r(abs(r['major'] - cand[best]['major'])),
                          'center_dist': _r((_v(r['center']) - _v(cand[best]['center'])).Length),
                          'axial_diff': _r(_interval_diff(r['from'], r['to'],
                                                          cand[best]['from'], cand[best]['to']))})
    uncand = [c for j, c in enumerate(cand) if j not in used]
    return pairs, unref, uncand


def compare_shapes(reference, candidate, tol=TOL_MM, align='bbox', stations=5,
                   volume_tol_rel=0.02, area_tol_rel=0.02, check_flip=False):
    """比较 candidate 与 reference，返回可直接写进验证报告的字典。

    align='bbox'：先把 candidate 平移，使包围盒中心（X/Y）与 ZMin 对齐 reference。
    绝对坐标不是工艺属性（毛坯在模型里居中、实际装夹会变），必须先对齐再比。

    check_flip=True：再试一次「绕横轴 180°」的等价装夹。工艺规程原文只说
    「夹毛坯的一端」，没有规定哪一端是左端；先夹右端还是先夹左端会得到互为
    端面翻转的同一回转体。对绕 Z 轴对称的零件，绕 X 轴转 180° 是刚体变换，
    不是镜像；不试这一下，会把正确的工艺判成几何不符。报告里的 `z_flip`
    说明用了哪一种。非对称特征（径向孔）也随之旋转，仍是同一个实体。

    返回的是原始差值 + 若干 ok_* 标志；是否判通过由应用层结合 not_modeled /
    pending 决定，内核不认 R 规则。
    """
    if check_flip:
        direct = compare_shapes(
            reference, candidate, tol=tol, align=align, stations=stations,
            volume_tol_rel=volume_tol_rel, area_tol_rel=area_tol_rel)
        bb = bbox_tuple(candidate)
        turned = rotated(candidate, (1.0, 0.0, 0.0), 180.0,
                         center=((bb[0] + bb[3]) / 2.0, (bb[1] + bb[4]) / 2.0,
                                 (bb[2] + bb[5]) / 2.0))
        flipped = compare_shapes(
            reference, turned, tol=tol, align=align, stations=stations,
            volume_tol_rel=volume_tol_rel, area_tol_rel=area_tol_rel)

        def _score(rep):
            unmatched = sum(len(rep[k]['unmatched_ref'])
                            + len(rep[k]['unmatched_cand'])
                            for k in ('cylinders', 'planes', 'cones', 'tori'))
            return (unmatched, rep['sections']['max_rel'],
                    rep['bbox']['max_diff'], rep['volume']['rel'])

        if _score(flipped) < _score(direct):
            flipped['z_flip'] = True
            return flipped
        direct['z_flip'] = False
        return direct
    if align == 'bbox':
        ba, bb = bbox_tuple(reference), bbox_tuple(candidate)
        candidate = translated(candidate,
                               ((ba[0] + ba[3]) / 2.0 - (bb[0] + bb[3]) / 2.0,
                                (ba[1] + ba[4]) / 2.0 - (bb[1] + bb[4]) / 2.0,
                                ba[2] - bb[2]))
    elif align not in (None, 'none'):
        raise ValueError('未知 align: %r' % (align,))

    v_ref, v_cand = reference.Volume, candidate.Volume
    vol_diff = v_cand - v_ref
    vol_rel = abs(vol_diff) / max(abs(v_ref), 1e-9)

    bbox_diff = max_bbox_diff(reference, candidate)

    za, zb = reference.BoundBox, candidate.BoundBox
    lo, hi = max(za.ZMin, zb.ZMin), min(za.ZMax, zb.ZMax)
    rows = []
    if hi > lo and stations > 0:
        for k in range(stations):
            f = (k + 1.0) / (stations + 1.0)
            z = lo + (hi - lo) * f
            a = section_area(reference, z)
            b = section_area(candidate, z)
            rows.append({
                'z': _r(z), 'area_ref': _r(a), 'area_cand': _r(b),
                'diff': _r(b - a),
                'rel': _r(abs(b - a) / max(abs(a), 1e-9)),
            })
    max_area_diff = max([r['diff'] for r in rows], key=abs) if rows else 0.0
    max_area_rel = max([r['rel'] for r in rows]) if rows else 0.0

    cyl_pairs, cyl_unref, cyl_uncand = _match_cylinders(
        cylinder_features(reference), cylinder_features(candidate), tol)
    pln_pairs, pln_unref, pln_uncand = _match_planes(
        plane_features(reference), plane_features(candidate), tol)
    cone_pairs, cone_unref, cone_uncand = _match_cones(
        cone_features(reference), cone_features(candidate), tol)
    tor_pairs, tor_unref, tor_uncand = _match_tori(
        torus_features(reference), torus_features(candidate), tol)

    ff_ref = freeform_features(reference)
    ff_cand = freeform_features(candidate)
    ff_rows, ff_ok = [], True
    for key in sorted(set(ff_ref) | set(ff_cand)):
        a = ff_ref.get(key, {'faces': 0, 'area': 0.0})
        b = ff_cand.get(key, {'faces': 0, 'area': 0.0})
        rel = abs(b['area'] - a['area']) / max(abs(a['area']), 1e-9)
        ok = rel <= area_tol_rel
        ff_ok = ff_ok and ok
        ff_rows.append({
            'surface': key,
            'faces_ref': a['faces'], 'faces_cand': b['faces'],
            'area_ref': a['area'], 'area_cand': b['area'],
            'rel': _r(rel), 'ok': ok,
        })

    return {
        'tol_mm': tol,
        'align': align,
        'volume': {
            'ref': _r(v_ref), 'cand': _r(v_cand),
            'diff': _r(vol_diff), 'rel': _r(vol_rel),
            'ok': vol_rel <= volume_tol_rel,
        },
        'bbox': {
            'ref': [_r(v) for v in bbox_tuple(reference)],
            'cand': [_r(v) for v in bbox_tuple(candidate)],
            'max_diff': _r(bbox_diff),
            'ok': bbox_diff <= tol,
        },
        'sections': {
            'stations': rows,
            'max_abs_diff': _r(max_area_diff),
            'max_rel': _r(max_area_rel),
            'ok': max_area_rel <= area_tol_rel,
        },
        'cylinders': {
            'pairs': len(cyl_pairs),
            'unmatched_ref': cyl_unref,
            'unmatched_cand': cyl_uncand,
            'ok': not cyl_unref and not cyl_uncand,
        },
        'planes': {
            'pairs': len(pln_pairs),
            'unmatched_ref': pln_unref,
            'unmatched_cand': pln_uncand,
            'ok': not pln_unref and not pln_uncand,
        },
        'cones': {
            'pairs': len(cone_pairs),
            'unmatched_ref': cone_unref,
            'unmatched_cand': cone_uncand,
            'ok': not cone_unref and not cone_uncand,
        },
        'tori': {
            'pairs': len(tor_pairs),
            'unmatched_ref': tor_unref,
            'unmatched_cand': tor_uncand,
            'ok': not tor_unref and not tor_uncand,
        },
        'freeform': {
            'rows': ff_rows,
            'ok': ff_ok,
        },
    }


# ---------------------------------------------------------------- 布尔运算

def _record(op, params, before, after, seconds, valid, removed, error=None, extra=None):
    """一条运算记录：操作、参数、运算前后的体积与包围盒、是否有效、耗时。"""
    rec = {
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'op': op,
        'params': params or {},
        'volume_before': round(before.Volume, 6),
        'volume_after': round(after.Volume, 6),
        'volume_removed': round(removed, 6),
        'bbox_before': [round(v, 6) for v in bbox_tuple(before)],
        'bbox_after': [round(v, 6) for v in bbox_tuple(after)],
        'seconds': round(seconds, 4),
        'valid': bool(valid),
        'error': error,
    }
    if extra:
        rec.update(extra)
    return rec


class BooleanError(RuntimeError):
    """布尔运算失败，附带已经写好的记录，供重演日志落盘。"""

    def __init__(self, message, record):
        super().__init__(message)
        self.record = record


def cut(work, tool, op='cut', params=None, single=True, require_removal=False):
    """布尔差 work - tool，返回 (结果实体, 运算记录)。

    两种用法对结果的要求不同，用 single 区分：

      single=True （重演每一步）：结果必须是单一有效实体。工件被切散，
        说明这一步的去除体构造有问题，应当停下来查，不能带着坏形状往下做。
      single=False（毛坯 - 成品）：待去除材料本来就可能分成几块——两端余料、
        外圆余量、切掉的料头互不相连，只要结果有效即可。

    require_removal=True 时，去除量为 0 视为失败（参数写错却静默通过是最难查的错）。
    """
    t0 = time.perf_counter()
    try:
        inter = work.common(tool).Volume
    except Exception:                             # 交运算失败不致命，记录为 None
        inter = None
    try:
        res = work.cut(tool)
    except Exception as exc:                      # 内核异常也记一笔，便于回溯
        rec = _record(op, params, work, work, time.perf_counter() - t0, False, 0.0,
                      str(exc), {'tool_volume': round(tool.Volume, 6),
                                 'intersection_volume': None})
        raise BooleanError('布尔差失败 %s: %s' % (op, exc), rec) from exc
    seconds = time.perf_counter() - t0
    removed = work.Volume - res.Volume
    rec = _record(op, params, work, res, seconds, res.isValid(), removed)
    rec['solids'] = len(res.Solids)
    rec['tool_volume'] = round(tool.Volume, 6)
    rec['intersection_volume'] = None if inter is None else round(inter, 6)
    if inter is not None:
        # 交集体积是「如果此前没切过、这一刀应该去掉多少」；与实际去除量之差
        # 说明部分材料已经被前面的工序切掉了（重切），不是错误，但值得记录。
        rec['recut_volume'] = round(max(0.0, inter - removed), 6)
        rec['air_volume'] = round(max(0.0, tool.Volume - inter), 6)
    rec['empty'] = removed <= max(TOL_NUMERIC, 1e-9 * max(abs(work.Volume), 1.0))
    if res.isNull() or not res.isValid():
        rec['valid'] = False
        raise BooleanError('布尔差结果无效 %s（%s）' % (op, describe(res)), rec)
    if single and len(res.Solids) != 1:
        rec['valid'] = False
        raise BooleanError('布尔差后实体数 %d ≠ 1（%s），工件被切散'
                           % (len(res.Solids), op), rec)
    if require_removal and rec['empty']:
        rec['valid'] = False
        raise BooleanError('布尔差没有去除材料 %s（刀具体积 %.6f，交 %.6f）'
                           % (op, tool.Volume, inter if inter is not None else float('nan')),
                           rec)
    return res, rec


def common(a, b):
    """布尔交 a ∩ b：用于判断去除体是否落在成品范围内（过切、重复加工）。"""
    return a.common(b)


def cut_volume(work, tool):
    """只要去除体积，不要结果实体——用于过切 / 重复加工的量值判断。"""
    return work.cut(tool).Volume


# ---------------------------------------------------------------- 操作日志

class OpLogger:
    """把运算记录按 JSONL 追加写入文件，形成可追溯的操作日志。

    一行一条记录，方便用 pandas 直接读，也方便出问题时用文本工具翻。
    日志属于交付物的一部分（开题报告里「保留操作日志等可追溯的辅助文件」）。
    """

    def __init__(self, path):
        self.path = path
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        self._fh = open(path, 'w', encoding='utf-8', newline='\n')

    def write(self, rec):
        self._fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
        self._fh.flush()

    def close(self):
        self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------- 数据集自检

def _part_folders():
    for name in sorted(os.listdir(DATA)):
        d = os.path.join(DATA, name)
        if os.path.isdir(d):
            yield name, d


def selfcheck(report_path=None):
    """逐件读回毛坯 / 成品，核对体积、包围盒与布尔包含关系，结果写 JSON。"""
    rows, bad = [], []
    for name, folder in _part_folders():
        blanks = sorted(glob.glob(os.path.join(folder, '毛坯_*.step')))
        parts = sorted(glob.glob(os.path.join(folder, '成品_*.step')))
        if not (blanks and parts):
            print('跳过 %s：缺毛坯或成品' % name)
            continue
        blank, part = read_step(blanks[0]), read_step(parts[0])
        rest, rec = cut(blank, part, op='毛坯-成品', params={'工件': name}, single=False)
        removed = blank.Volume - rest.Volume
        inside = contains_bbox(blank, part)
        vol_ok = abs(removed - part.Volume) < 1e-3
        ok = inside and vol_ok and rec['valid']
        rows.append({
            'part': name,
            'blank': describe(blank),
            'finished': describe(part),
            'removed': round(removed, 6),
            'removed_solids': rec['solids'],
            'bbox_inside': inside,
            'volume_conserved': vol_ok,
            'seconds': rec['seconds'],
            'ok': ok,
        })
        if not ok:
            bad.append(name)
        print('%-22s 毛坯 %12.3f  成品 %12.3f  去除 %12.3f (%d 块)  包含=%-5s 守恒=%-5s  %s'
              % (name, blank.Volume, part.Volume, removed, rec['solids'],
                 inside, vol_ok, 'OK' if ok else '不一致 !'))

    print('')
    print('工件数 %d，通过 %d，失败 %d' % (len(rows), len(rows) - len(bad), len(bad)))
    if bad:
        print('未通过: %s' % '、'.join(bad))
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump({'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                       'parts': rows, 'failed': bad}, fh, ensure_ascii=False, indent=2)
        print('结果已写入 %s' % report_path)
    return 1 if bad else 0


def _near(a, b, tol=1e-6):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def selftest():
    """造形 / 截面 / 比对的自检：正常样本要过，异常样本必须报错（R16）。"""
    rows = []

    def check(name, cond, detail=''):
        rows.append((name, bool(cond), detail))
        print('%-42s %s %s' % (name, 'PASS' if cond else 'FAIL', detail))

    cyl = cylinder(10.0, (0, 0, 0), (0, 0, 20))
    check('cylinder 体积', _near(cyl.Volume, math.pi * 25 * 20),
          '%.6f' % cyl.Volume)

    tub = tube(10.0, 6.0, (0, 0, 0), (0, 0, 20))
    check('tube 体积', _near(tub.Volume, math.pi * (25 - 9) * 20),
          '%.6f' % tub.Volume)

    con = cone(10.0, 4.0, (0, 0, 0), (0, 0, 10))
    check('cone 体积', _near(con.Volume, math.pi * 10 / 3.0 * (25 + 10 + 4)),
          '%.6f' % con.Volume)

    bx = box((0, 0, 0), (2, 3, 4))
    check('box 体积', _near(bx.Volume, 24), '%.6f' % bx.Volume)

    ring = revolve_profile([(2, 0), (4, 0), (4, 2), (2, 2)])
    check('revolve_profile 环体积', _near(ring.Volume, math.pi * (16 - 4) * 2),
          '%.6f' % ring.Volume)

    cham = cone_ring(10.0, 8.0, 8.0, (0, 0, 0), (0, 0, 1))
    check('cone_ring 倒角体积',
          _near(cham.Volume, math.pi / 3.0 * (25 + 20 + 16) - math.pi * 16),
          '%.6f' % cham.Volume)

    work = box((0, 0, 0), (10, 10, 10))
    tool = cylinder(4.0, (5, 5, -1), (5, 5, 11))
    res, rec = cut(work, tool, op='selftest', params={'dia': 4})
    check('cut 去除体积', _near(rec['volume_removed'], math.pi * 4 * 10),
          '%.6f' % rec['volume_removed'])
    check('cut 记录交集体积', rec['intersection_volume'] is not None
          and _near(rec['intersection_volume'], math.pi * 4 * 10),
          str(rec['intersection_volume']))
    check('cut 记录空切标志', rec['empty'] is False, str(rec['empty']))

    outside = cylinder(4.0, (20, 20, -1), (20, 20, 11))
    try:
        cut(work, outside, op='selftest-empty', require_removal=True)
        check('空切必须报错', False, '没报错')
    except BooleanError as exc:
        check('空切必须报错', exc.record.get('empty') is True,
              'empty=%s' % exc.record.get('empty'))

    check('section_area 方截面', _near(section_area(work, 5.0), 100.0),
          '%.6f' % section_area(work, 5.0))

    same = compare_shapes(work, work, align='bbox')
    check('同一实体比对：体积', same['volume']['ok'] and _near(same['volume']['rel'], 0),
          str(same['volume']))
    check('同一实体比对：特征全配对',
          same['cylinders']['ok'] and same['planes']['ok'] and same['cones']['ok']
          and same['tori']['ok'] and same['freeform']['ok'],
          'cyl=%d pln=%d' % (same['cylinders']['pairs'], same['planes']['pairs']))

    shifted = compare_shapes(work, translated(work, (5, 0, 0)), align='bbox')
    check('平移后对齐比对', shifted['bbox']['max_diff'] <= TOL_NUMERIC
          and shifted['volume']['ok'], str(shifted['bbox']['max_diff']))

    raw = [
        {'axis': [0.0, 0.0, 1.0], 'dia': 42.0,
         'axis_point': [0.0, 0.0, 1.0], 'from': 1.0, 'to': 21.0,
         'area': 100.0},
        {'axis': [0.0, 0.0, 1.0], 'dia': 42.0,
         'axis_point': [0.0, 0.0, 21.0], 'from': 21.0, 'to': 37.0,
         'area': 200.0},
    ]
    merged = _merge_cylinders(raw)
    check('相邻同径圆柱面合并',
          len(merged) == 1 and _near(merged[0]['from'], 1.0)
          and _near(merged[0]['to'], 37.0)
          and _near(merged[0]['area'], 300.0), str(merged))
    gap = [dict(raw[0]), dict(raw[1])]
    gap[1]['from'], gap[1]['to'] = 22.0, 38.0
    check('有间隙的圆柱面不合并', len(_merge_cylinders(gap)) == 2)

    split_planes = [
        {'normal': [0.0, 0.0, 1.0], 'offset': 17.0, 'area': 10.0},
        {'normal': [0.0, 0.0, 1.0], 'offset': 17.0, 'area': 20.0},
    ]
    merged_planes = _merge_planes(split_planes)
    check('共面面片合并', len(merged_planes) == 1
          and _near(merged_planes[0]['area'], 30.0), str(merged_planes))

    wrong = compare_shapes(cylinder(10.0, (0, 0, 0), (0, 0, 20)),
                           cylinder(12.0, (0, 0, 0), (0, 0, 20)), align='bbox')
    check('直径错误必须报出',
          (not wrong['cylinders']['ok']) and (not wrong['bbox']['ok']),
          'cyl_ok=%s bbox=%.3f' % (wrong['cylinders']['ok'],
                                   wrong['bbox']['max_diff']))

    # R 圆弧过渡：真圆弧绕轴回转得到圆环面，拿直线（弦）近似就会变成圆锥面。
    # 这一组用例保证「圆环面配对」这项既能通过、也能失败。
    segs_arc = [
        ('line', (0.0, 0.0), (0.0, 5.0)),
        ('line', (0.0, 5.0), (10.0, 5.0)),
        ('line', (10.0, 5.0), (10.0, 6.0)),
        ('arc', (10.0, 6.0), (10.743, 7.419), (11.0, 9.0)),
        ('line', (11.0, 9.0), (11.0, 10.0)),
        ('line', (11.0, 10.0), (0.0, 10.0)),
        ('line', (0.0, 10.0), (0.0, 0.0)),
    ]
    segs_chord = list(segs_arc)
    segs_chord[3] = ('line', (10.0, 6.0), (11.0, 9.0))
    r_arc = revolve_segments(segs_arc)
    r_chord = revolve_segments(segs_chord)
    torus_same = compare_shapes(r_arc, r_arc, align='bbox')
    torus_diff = compare_shapes(r_arc, r_chord, align='bbox')
    check('同一 R 圆弧回转体：圆环面配对',
          torus_same['tori']['ok'] and torus_same['tori']['pairs'] == 1,
          'pairs=%d ref=%d cand=%d' % (torus_same['tori']['pairs'],
                                       len(torus_same['tori']['unmatched_ref']),
                                       len(torus_same['tori']['unmatched_cand'])))
    check('圆弧被直线近似必须报出',
          (not torus_diff['tori']['ok'])
          and len(torus_diff['tori']['unmatched_ref']) == 1,
          'ref_un=%d cand_un=%d' % (len(torus_diff['tori']['unmatched_ref']),
                                    len(torus_diff['tori']['unmatched_cand'])))

    # 齿廓是 BSpline 拉伸面：拿光圆柱顶替齿坯时，自由曲面面积必须露馅。
    gear = gear_face(1.0, 50, 20.0, 52.0, 47.5).extrude(FreeCAD.Vector(0, 0, 3))
    plain = cylinder(52.0, (0, 0, 0), (0, 0, 3))
    ff = compare_shapes(gear, plain, align='bbox')['freeform']
    check('齿廓样条面缺失必须报出', not ff['ok'] and ff['rows'], str(ff['rows']))

    bad = [r for r in rows if not r[1]]
    print('\n自检 %d 项，通过 %d，失败 %d' % (len(rows), len(rows) - len(bad), len(bad)))
    if bad:
        print('未通过: %s' % '、'.join(r[0] for r in bad))
    return 1 if bad else 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--selfcheck':
        sys.exit(selfcheck(os.path.join(EXP, 'dataset_selfcheck.json')))
    if len(sys.argv) > 1 and sys.argv[1] == '--selftest':
        sys.exit(selftest())
    print(__doc__)
