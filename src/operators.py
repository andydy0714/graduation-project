# -*- coding: utf-8 -*-
"""工序算子库：把 operations.json 里的一条动作，翻译成一个「去除体」（刀具体）。

这一层只做工艺语义到几何的翻译，不执行布尔运算，也不写文件：
  - 车外圆 / 车端面 / 钻孔 / 镗孔 / 内槽 / 倒角 / 径向孔；
  - 每个算子返回 (刀具体, 解析后的参数)，参数写进操作日志，便于复核。

坐标约定：
  - 工件轴向为 Z；
  - z_ref = "absolute"    : from/to/center_offset 直接是 Z 坐标；
  - z_ref = "left_face"  : 以当前工件左端面（ZMin）为 0，向 +Z 为正；
  - z_ref = "right_face" : 以当前工件右端面（ZMax）为 0，向 +Z 为正
                           （因此向材料内部通常是负偏移）。
  每道工序的端面位置由重演引擎按当前实体算，不写死绝对坐标；毛坯在模型里
  居中、实际装夹会变，写死绝对坐标会让工序链对不上。

刀具体的构造一律走 geokernel，不在这里直接 import Part。
"""

import math

import geokernel as gk


class NoOp(Exception):
    """动作在当前实体上不需要去除材料（如「见平即可」且总长已达标）。

    与 ValueError 的区别：NoOp 是**合法但零去除**的动作，重演应记录后继续；
    ValueError 是参数与当前实体矛盾（例如目标总长大于实体），必须中止。
    """

    def __init__(self, reason, meta=None):
        Exception.__init__(self, reason)
        self.meta = meta or {}


# ---------------------------------------------------------------- 参数解析

def _num(action, key, default=None):
    if key in action:
        value = action[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('动作 %s 的 %s 必须是数值，实际 %r' % (action['type'], key, value))
        return float(value)
    if default is not None:
        return float(default)
    raise ValueError('动作 %s 缺参数 %s' % (action['type'], key))


def _positive(action, key, default=None):
    value = _num(action, key, default)
    if value <= 0:
        raise ValueError('动作 %s 的 %s 必须 > 0，实际 %r' % (action['type'], key, value))
    return value


def _zref(action):
    ref = action.get('z_ref', 'absolute')
    if ref not in ('absolute', 'left_face', 'right_face'):
        raise ValueError('动作 %s 的 z_ref 不合法: %r' % (action['type'], ref))
    return ref


def _face_z(work, ref):
    bb = work.BoundBox
    if ref == 'left_face':
        return bb.ZMin
    if ref == 'right_face':
        return bb.ZMax
    raise ValueError('不是端面引用: %r' % (ref,))


def _z(work, ref, offset):
    if ref == 'absolute':
        return float(offset)
    return _face_z(work, ref) + float(offset)


def _z_span(action, work):
    ref = _zref(action)
    z0 = _z(work, ref, _num(action, 'from'))
    z1 = _z(work, ref, _num(action, 'to'))
    if abs(z1 - z0) <= gk.TOL_NUMERIC:
        raise ValueError('动作 %s 的 from/to 不能相等: %r' % (action['type'], action))
    return min(z0, z1), max(z0, z1)


def _outer_radius(work):
    """当前工件在 XY 平面上的最大半径 + 2mm 余量（刀具体必须包住外圆）。"""
    bb = work.BoundBox
    return max(abs(bb.XMin), abs(bb.XMax), abs(bb.YMin), abs(bb.YMax)) + 2.0


def _axis_z(z0, z1):
    return (0.0, 0.0, z0), (0.0, 0.0, z1)


# ---------------------------------------------------------------- 算子

def turn_outer(action, work):
    """车外圆：把 [z0,z1] 段的外圆车到直径 dia。"""
    dia = _positive(action, 'dia')
    z0, z1 = _z_span(action, work)
    r_out = _outer_radius(work)
    if dia / 2.0 >= r_out:
        raise ValueError('车外圆目标 φ%.3f 不小于刀具外径 φ%.3f' % (dia, 2 * r_out))
    p0, p1 = _axis_z(z0, z1)
    tool = gk.tube(2.0 * r_out, dia, p0, p1)
    return tool, {'dia': dia, 'z0': round(z0, 4), 'z1': round(z1, 4),
                  'r_tool_outer': round(r_out, 4)}


def face_end(action, work):
    """车端面：保留 target_length 的总长，切掉指定一侧的余量。"""
    side = action.get('side')
    if side not in ('+Z', '-Z'):
        raise ValueError('face_end 的 side 必须是 +Z 或 -Z，实际 %r' % (side,))
    target = _positive(action, 'target_length')
    bb = work.BoundBox
    current = bb.ZLength
    remove = current - target
    if remove <= gk.TOL_NUMERIC:
        if remove >= -gk.TOL_NUMERIC:
            # 「见平即可」在名义毛坯上没有余量：端面已经平，合法的零去除。
            raise NoOp('车端面：目标总长 %.3f 等于当前 %.3f，无需去除'
                       % (target, current),
                       {'side': side, 'target_length': target,
                        'current_length': current})
        raise ValueError('车端面：目标总长 %.3f 大于当前 %.3f，无法保留'
                         % (target, current))
    r_out = _outer_radius(work)
    if side == '+Z':
        z_face = bb.ZMin + target
        p0, p1 = _axis_z(z_face, bb.ZMax + 2.0)
    else:
        z_face = bb.ZMax - target
        p0, p1 = _axis_z(bb.ZMin - 2.0, z_face)
    tool = gk.cylinder(2.0 * r_out, p0, p1)
    return tool, {'side': side, 'target_length': target,
                  'current_length': round(current, 4),
                  'cut_from': round(p0[2], 4), 'cut_to': round(p1[2], 4),
                  'remove_length': round(remove, 4)}


def _hole(action, work, kind):
    """钻孔 / 镗孔：轴向圆柱去除体。"""
    dia = _positive(action, 'dia')
    if action.get('through'):
        bb = work.BoundBox
        z0, z1 = bb.ZMin - 1.0, bb.ZMax + 1.0
    else:
        z0, z1 = _z_span(action, work)
    p0, p1 = _axis_z(z0, z1)
    tool = gk.cylinder(dia, p0, p1)
    return tool, {'kind': kind, 'dia': dia, 'z0': round(z0, 4),
                  'z1': round(z1, 4), 'through': bool(action.get('through'))}


def drill(action, work):
    """钻孔。"""
    return _hole(action, work, 'drill')


def bore(action, work):
    """镗孔。"""
    return _hole(action, work, 'bore')


def groove_inner(action, work):
    """内孔环形槽：槽底直径 dia、槽宽 width，中心距 z_ref center_offset。"""
    dia = _positive(action, 'dia')
    bore_dia = _positive(action, 'bore_dia')
    if dia <= bore_dia:
        raise ValueError('内槽槽底 φ%.3f 必须大于孔径 φ%.3f' % (dia, bore_dia))
    width = _positive(action, 'width')
    ref = _zref(action)
    center = _z(work, ref, _num(action, 'center_offset'))
    z0, z1 = center - width / 2.0, center + width / 2.0
    p0, p1 = _axis_z(z0, z1)
    tool = gk.tube(dia, bore_dia, p0, p1)
    return tool, {'dia': dia, 'bore_dia': bore_dia, 'width': width,
                  'center': round(center, 4), 'z0': round(z0, 4),
                  'z1': round(z1, 4)}


CHAMFER_OVER = 0.5   # 刀具体越过端面/伸进孔内的量，避免与端面共面留下薄片


def chamfer_outer(action, work):
    """外圆端部倒角：45°，C 值 c，作用在 z_ref 指定的端面。

    成品保留 r <= 45° 锥面的材料，刀具体必须是「大圆柱减去内锥」（cone_shell）：
    在端面 face 处内半径 R-c，向材料内 c 处升到 R（与未车外圆相切），再向端面
    外延续 over。若用 cone_ring（锥减去圆柱），刀具体会落在锥面内侧，把外圆
    台阶留下、端面反而切不掉——这是本算子最初切不出倒角的原因；锥的斜率若
    反了，体积仍可能碰巧相等，但会在 face-c 处留一圈水平台阶。
    """
    dia = _positive(action, 'dia')
    c = _positive(action, 'c')
    ref = _zref(action)
    if ref == 'absolute':
        raise ValueError('外倒角的 z_ref 必须是 left_face 或 right_face')
    face = _face_z(work, ref) + _num(action, 'at', 0.0)
    R = dia / 2.0
    if c >= R:
        raise ValueError('倒角 C%.3f 不小于半径 %.3f' % (c, R))
    r_tool = max(_outer_radius(work), R + CHAMFER_OVER + 1.0)
    if ref == 'right_face':
        # z=face-c 处内半径 R（相切，不切）；z=face 处 R-c；越程延续到 R-c-over
        p0, p1 = _axis_z(face - c, face + CHAMFER_OVER)
        tool = gk.cone_shell(2.0 * r_tool, 2.0 * r_tool,
                             2.0 * R, 2.0 * (R - c - CHAMFER_OVER), p0, p1)
    else:
        # z=face-over 处内半径 R-c-over（端面外，是空气）；z=face 处 R-c；z=face+c 处 R
        p0, p1 = _axis_z(face - CHAMFER_OVER, face + c)
        tool = gk.cone_shell(2.0 * r_tool, 2.0 * r_tool,
                             2.0 * (R - c - CHAMFER_OVER), 2.0 * R, p0, p1)
    return tool, {'dia': dia, 'c': c, 'ref': ref, 'face': round(face, 4),
                  'over': CHAMFER_OVER,
                  'z0': round(p0[2], 4), 'z1': round(p1[2], 4)}


def chamfer_inner(action, work):
    """内孔端部倒角：45°，C 值 c，作用在 z_ref 指定的端面。

    成品保留 r >= 45° 锥面的材料，去除体就是锥面以内的实心圆台（cone），
    不再用「锥减去内孔圆柱」：后者内边界与孔壁共面，布尔后容易留 1μm 级
    薄片。圆台两端各伸出 over，伸进孔内的那一段半径小于孔径，是空气。
    """
    dia = _positive(action, 'dia')
    c = _positive(action, 'c')
    ref = _zref(action)
    if ref == 'absolute':
        raise ValueError('内倒角的 z_ref 必须是 left_face 或 right_face')
    face = _face_z(work, ref) + _num(action, 'at', 0.0)
    r = dia / 2.0
    if r <= CHAMFER_OVER:
        raise ValueError('内倒角孔径 φ%.3f 太小，无法留 %.3f 的越程'
                         % (dia, CHAMFER_OVER))
    if ref == 'right_face':
        p0, p1 = _axis_z(face - c - CHAMFER_OVER, face + CHAMFER_OVER)
        tool = gk.cone(2.0 * (r - CHAMFER_OVER),
                       2.0 * (r + c + CHAMFER_OVER), p0, p1)
    else:
        p0, p1 = _axis_z(face - CHAMFER_OVER, face + c + CHAMFER_OVER)
        tool = gk.cone(2.0 * (r + c + CHAMFER_OVER),
                       2.0 * (r - CHAMFER_OVER), p0, p1)
    return tool, {'dia': dia, 'c': c, 'ref': ref, 'face': round(face, 4),
                  'over': CHAMFER_OVER,
                  'z0': round(p0[2], 4), 'z1': round(p1[2], 4)}


def radial_hole(action, work):
    """径向孔：从外圆沿 angle_deg 方向钻入 depth。"""
    dia = _positive(action, 'dia')
    depth = _positive(action, 'depth')
    ref = _zref(action)
    z = _z(work, ref, _num(action, 'center_offset'))
    angle = math.radians(_num(action, 'angle_deg', 0.0))
    start_dia = _num(action, 'start_dia', 0.0)
    if start_dia <= 0:
        start_dia = 2.0 * _outer_radius(work) - 4.0
    d = (math.cos(angle), math.sin(angle), 0.0)
    r0 = start_dia / 2.0 + 1.0
    p0 = (d[0] * r0, d[1] * r0, z)
    p1 = (d[0] * (r0 - depth - 1.0), d[1] * (r0 - depth - 1.0), z)
    tool = gk.cylinder(dia, p0, p1)
    return tool, {'dia': dia, 'depth': depth, 'z': round(z, 4),
                  'angle_deg': round(math.degrees(angle), 4),
                  'start_dia': round(start_dia, 4)}


OPERATORS = {
    'turn_outer': turn_outer,
    'face_end': face_end,
    'drill': drill,
    'bore': bore,
    'groove_inner': groove_inner,
    'chamfer_outer': chamfer_outer,
    'chamfer_inner': chamfer_inner,
    'radial_hole': radial_hole,
}


def build_tool(action, work):
    """按动作类型造刀具体，返回 (tool, meta)。"""
    typ = action.get('type')
    if typ not in OPERATORS:
        raise ValueError('未知动作类型 %r；可用: %s'
                         % (typ, ', '.join(sorted(OPERATORS))))
    return OPERATORS[typ](action, work)


# ---------------------------------------------------------------- 自检

def _selftest():
    """端面车削的三条分支必须都能走到：切除 / 零去除 / 目标大于实体。

    R16：只会通过、不会失败的检查等于没检查。这里要求 NoOp 与 ValueError
    分别出现——把「见平即可」的合法零去除和「目标比毛坯还长」的真错误分开。
    """
    work = gk.cylinder(45, (0, 0, 0), (0, 0, 40))

    def outcome(target):
        try:
            tool, _ = face_end({'type': 'face_end', 'side': '+Z',
                                'target_length': target}, work)
            return 'tool'
        except NoOp:
            return 'NoOp'
        except ValueError:
            return 'ValueError'

    cases = [(40.0, 'NoOp'), (45.0, 'ValueError'), (36.0, 'tool')]
    ok = 0
    for target, want in cases:
        got = outcome(target)
        hit = got == want
        print('target=%.1f -> %-10s %s' % (target, got, 'PASS' if hit else 'FAIL'))
        ok += hit
    print('\n自检 %d 项，通过 %d，失败 %d' % (len(cases), ok, len(cases) - ok))
    return 0 if ok == len(cases) else 1


if __name__ == '__main__':
    import sys
    if '--selftest' in sys.argv:
        raise SystemExit(_selftest())
    raise SystemExit('用法: operators.py --selftest（需 FreeCAD 的 python.exe）')
