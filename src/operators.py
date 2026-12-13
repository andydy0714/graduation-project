# -*- coding: utf-8 -*-
"""工序算子库：把 operations.json 里的一条动作，翻译成一个「去除体」（刀具体）。

这一层只做工艺语义到几何的翻译，不执行布尔运算，也不写文件：
  - 车外圆 / 车锥面 / R 圆弧过渡 / 车偏心轴颈 / 滚齿 / 车端面 / 钻孔 / 镗孔 /
    内槽 / 倒角 / 坡口 / 径向孔；
  - 铣六方 / 铣两扁 / 铣键槽（平面铣削，非回转体）；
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


# 「这一刀还有料可切吗」的判据。不能沿用比对用的 TOL_MM（0.1mm）：磨削余量
# 0.05~0.10mm 是真实要去除的量，用 0.1 判会把半精磨/精磨整段当成已到位，
# 末态反而停在粗磨尺寸上。这里取 0.01mm，只吸收浮点误差与同尺寸重切的噪声。
SKIM_TOL = 0.01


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
    lo, hi = min(z0, z1), max(z0, z1)
    # 端点落在实体外是正常的越程；整段都在实体外则一定是端面引用/符号写反。
    # 不先查这一条，布尔运算只会报「交 0」，看不出是 z_ref 的方向问题。
    bb = work.BoundBox
    if hi <= bb.ZMin + gk.TOL_MM or lo >= bb.ZMax - gk.TOL_MM:
        raise ValueError(
            '动作 %s 的轴向范围 %.3f..%.3f 与实体 z=%.3f..%.3f 不相交：'
            'left_face 的偏移向材料内为正、right_face 的偏移向材料内为负'
            '（from/to 只界定区间，顺序不影响）；倒头后要按当前自由端重选 z_ref'
            % (action['type'], lo, hi, bb.ZMin, bb.ZMax))
    return lo, hi


def _outer_radius(work):
    """当前工件在 XY 平面上的最大半径 + 2mm 余量（刀具体必须包住外圆）。"""
    bb = work.BoundBox
    return max(abs(bb.XMin), abs(bb.XMax), abs(bb.YMin), abs(bb.YMax)) + 2.0


def _radii_at(work, z):
    """端面 z 处所有轴对齐圆柱面的半径（去重、升序）。

    倒角只能作用在当前真实存在的缘上：外圆缘取最大半径，内孔缘取最小半径。
    实心件只有一个半径，此时没有内孔缘。
    """
    radii = set()
    for c in gk.cylinder_features(work):
        ax = c.get('axis') or [0.0, 0.0, 1.0]
        if abs(abs(ax[2]) - 1.0) > 1e-6:
            continue
        if c['from'] - gk.TOL_MM <= z <= c['to'] + gk.TOL_MM:
            r = c['dia'] / 2.0
            if r > gk.TOL_MM:
                radii.add(round(r, 6))
    return sorted(radii)


def _outer_radius_at(work, z):
    """z 处材料外缘半径。

    不能用圆柱面最大值：端面倒过角后外缘是锥面，圆柱面清单里只剩内孔。
    薄片实测能同时覆盖圆柱与锥面。
    """
    return gk.max_radius_at(work, z)


def _inner_radius_at(work, z):
    """z 处内孔半径；实心件返回 None。

    只有一个圆柱面时，要区分「实心件的外圆」与「空心件已倒角的外缘」：
    与薄片实测外缘比，明显小于外缘的才是内孔。
    """
    radii = _radii_at(work, z)
    if not radii:
        return None
    r_min = radii[0]
    if len(radii) >= 2:
        return r_min
    r_out = gk.max_radius_at(work, z)
    if r_out is not None and r_min < r_out - gk.TOL_MM:
        return r_min
    return None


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
    # 目标直径已经不小于该段的实际外径：刀具体整段落在实体外，切不到料。
    # 窄而两端都不在端面上的「孤立段」通常是槽；落在工艺凸台上时，最常见
    # 的原因是把「距端面 X」按物理端面算，忘了加凸台长度（R19）。
    samples = [z0, (z0 + z1) / 2.0, z1]
    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= dia / 2.0 + SKIM_TOL for r in local):
        bb = work.BoundBox
        isolated = (abs(z1 - z0) <= 40.0
                    and z0 > bb.ZMin + gk.TOL_MM
                    and z1 < bb.ZMax - gk.TOL_MM)
        detail = ', '.join('%.3f' % (2.0 * r) for r in local if r is not None)
        # 整段已经是目标直径：这是「磨削/研磨按车外圆表达」的空操作，不是
        # 切在凸台上的错槽。run56 工序 7：φ20 段左端被前序倒角占用，段起点
        # 不在物理端面上，旧判定把它当成孤立窄槽报错，磨序 6 轮都过不去。
        if all(r is not None and abs(r - dia / 2.0) <= SKIM_TOL
               for r in local):
            raise NoOp('车外圆 φ%.3f：该段已经是这个直径，无需车削' % dia,
                       {'dia': dia, 'z0': round(z0, 4),
                        'z1': round(z1, 4)})
        msg = ('车外圆 φ%.3f：该段当前外径只有 φ%s，刀具体整段落在实体外，'
               '切不到料' % (dia, detail))
        if isolated:
            raise ValueError(
                msg + '。这段两端都不在端面上，像是一条槽；若它落在工艺凸台上，'
                '「距端面 X」是凸台根部的有效端面，以物理端面为 z_ref 时偏移'
                '要加上凸台长度（R19），否则槽会切在 φ 更小的凸台上')
        raise NoOp(msg, {'dia': dia, 'z0': round(z0, 4),
                         'z1': round(z1, 4)})
    p0, p1 = _axis_z(z0, z1)
    tool = gk.tube(2.0 * r_out, dia, p0, p1)
    return tool, {'dia': dia, 'z0': round(z0, 4), 'z1': round(z1, 4),
                  'r_tool_outer': round(r_out, 4)}


def turn_taper(action, work):
    """车外圆锥：`from` 端直径 dia_start，`to` 端直径 dia_end。

    与倒角算子同构，刀具体是「外圆柱减去目标锥面以内的材料」：
      - p0/p1 按 z 从小到大排，内锥直径也按同一顺序配对；
      - 目标锥面以内的材料保留，锥面以外的环状材料全部切掉。
    锥度是一个独立的制造特征体，不能拆成多段 turn_outer：拆段会在锥面上
    留下台阶，末态比对必然露馅。
    """
    d_from = _positive(action, 'dia_start')
    d_to = _positive(action, 'dia_end')
    if abs(d_from - d_to) <= gk.TOL_NUMERIC:
        raise ValueError('turn_taper 两端直径相同（φ%.3f），应改用 turn_outer'
                         % d_from)
    ref = _zref(action)
    z_from = _z(work, ref, _num(action, 'from'))
    z_to = _z(work, ref, _num(action, 'to'))
    lo, hi = _z_span(action, work)
    if z_from < z_to:
        d_lo, d_hi = d_from, d_to
    else:
        d_lo, d_hi = d_to, d_from

    # 锥面只能把外圆车小，不能在空气里“长”出材料；两端目标直径都必须
    # 不大于该处当前外径。端点写错或顺序写反时，这里会先于布尔运算报出来。
    for z, d in ((z_from, d_from), (z_to, d_to)):
        r_cur = _outer_radius_at(work, z)
        if r_cur is None:
            raise ValueError('车锥面：z=%.3f 处没有外圆面' % z)
        if d / 2.0 > r_cur + gk.TOL_MM:
            raise ValueError(
                '车锥面：z=%.3f 处目标 φ%.3f 大于当前外径 φ%.3f，'
                '锥面不能把材料车大' % (z, d, 2.0 * r_cur))

    r_out = _outer_radius(work)
    if max(d_lo, d_hi) / 2.0 >= r_out:
        raise ValueError('车锥面目标 φ%.3f 不小于刀具外径 φ%.3f'
                         % (max(d_lo, d_hi), 2.0 * r_out))

    # 目标锥面已经不小于该段实际外径：刀具体整段落在实体外，切不到料。
    # 目标直径沿 z 线性变化，不能拿两端较大的那个直径代表整段——粗车到
    # φ18 的轴上车 φ18→φ15 锥面时，大端正好等于当前外径，但小端仍有料可切。
    samples = [lo, (lo + hi) / 2.0, hi]

    def target_dia(z):
        return d_lo + (d_hi - d_lo) * (z - lo) / (hi - lo)

    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= target_dia(z) / 2.0 + SKIM_TOL
           for z, r in zip(samples, local)):
        raise NoOp('车锥面 φ%.3f→φ%.3f：该段当前外径已不大于目标锥面，'
                   '无需去除' % (d_lo, d_hi),
                   {'dia_start': d_from, 'dia_end': d_to,
                    'z0': round(lo, 4), 'z1': round(hi, 4)})

    p0, p1 = _axis_z(lo, hi)
    tool = gk.cone_shell(2.0 * r_out, 2.0 * r_out, d_lo, d_hi, p0, p1)
    return tool, {'dia_start': d_from, 'dia_end': d_to, 'ref': ref,
                  'z_start': round(z_from, 4), 'z_end': round(z_to, 4),
                  'z0': round(lo, 4), 'z1': round(hi, 4),
                  'r_tool_outer': round(r_out, 4)}


def turn_arc(action, work):
    """R 圆弧过渡：两段不同直径的外圆之间按半径 radius 的光滑圆弧连接。

    语义与 turn_taper 同构：dia_start 是 from 端直径、dia_end 是 to 端直径，
    两端直径不同。圆弧与**较大直径**那一端的圆柱相切（切点就在 from/to 的
    那一端），切点到此端过渡终点的轴向距离由几何决定：

        Δz = sqrt(R² − (R − Δr)²)，Δr = (d_large − d_small)/2

    from/to 括住整个过渡段（含较小直径的直段），例如「过渡轴向 5mm，其中
    2mm 直段 + 3mm R5 圆弧」：from/to 跨度 5，Δz=3，剩余 2mm 自动是直段。
    刀具体是「弧线以外的材料」绕 Z 轴的回转体，不能用 turn_taper 或多段
    turn_outer 近似——近似会在弧面上留台阶，逐面比对必然露馅。
    """
    d_from = _positive(action, 'dia_start')
    d_to = _positive(action, 'dia_end')
    radius = _positive(action, 'radius')
    if abs(d_from - d_to) <= gk.TOL_NUMERIC:
        raise ValueError('turn_arc 两端直径相同（φ%.3f），应改用 turn_outer'
                         % d_from)
    ref = _zref(action)
    z_from = _z(work, ref, _num(action, 'from'))
    z_to = _z(work, ref, _num(action, 'to'))
    lo, hi = _z_span(action, work)
    span = hi - lo

    r_small = min(d_from, d_to) / 2.0
    r_large = max(d_from, d_to) / 2.0
    dr = r_large - r_small
    if dr > 2.0 * radius + gk.TOL_NUMERIC:
        raise ValueError(
            'turn_arc：半径 R%.3f 太小，过渡不了 φ%.3f→φ%.3f（径向差 %.3f，'
            '需 R ≥ %.3f）' % (radius, 2 * r_small, 2 * r_large, dr, dr / 2.0))
    dz = math.sqrt(max(0.0, radius ** 2 - (radius - dr) ** 2))
    if span < dz - gk.TOL_MM:
        raise ValueError(
            'turn_arc：过渡段轴向只有 %.3f，R%.3f 圆弧需要 %.3f（两端直径差 '
            'φ%.3f）；从/到写短了，或半径/直径从别处抄错'
            % (span, radius, dz, 2.0 * dr))

    # 大直径在哪一端由 dia_start/dia_end 决定；几何上再按 from/to 的先后换成
    # lo/hi，避免 from/to 写反时圆弧和直段接错端。
    z_large = z_from if d_from > d_to else z_to
    large_at_lo = (z_large == lo)
    z_arc_small = z_large + (dz if large_at_lo else -dz)

    # 圆弧只能把外圆车小：两端目标直径都不能大于该处当前外径。
    for z, d in ((z_from, d_from), (z_to, d_to)):
        r_cur = _outer_radius_at(work, z)
        if r_cur is None:
            raise ValueError('R 圆弧过渡：z=%.3f 处没有外圆面' % z)
        if d / 2.0 > r_cur + gk.TOL_MM:
            raise ValueError(
                'R 圆弧过渡：z=%.3f 处目标 φ%.3f 大于当前外径 φ%.3f，'
                '圆弧过渡不能把材料车大' % (z, d, 2.0 * r_cur))

    def boundary(z):
        """过渡段在 z 处的母线半径：靠大端是圆弧，其余是小的那个半径。"""
        if large_at_lo:
            if z >= z_arc_small - gk.TOL_NUMERIC:
                dz_rel = z - z_large
                return r_large - radius + math.sqrt(
                    max(0.0, radius ** 2 - dz_rel ** 2))
            return r_small
        if z <= z_arc_small + gk.TOL_NUMERIC:
            dz_rel = z - z_large
            return r_large - radius + math.sqrt(
                max(0.0, radius ** 2 - dz_rel ** 2))
        return r_small

    samples = [lo, (lo + hi) / 2.0, hi]
    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= boundary(z) + gk.TOL_MM
           for z, r in zip(samples, local)):
        raise NoOp('R 圆弧过渡 φ%.3f→φ%.3f：该段外径已经不大于圆弧母线，'
                   '无需去除' % (2 * r_small, 2 * r_large),
                   {'dia_start': d_from, 'dia_end': d_to, 'radius': radius,
                    'z0': round(lo, 4), 'z1': round(hi, 4)})

    r_tool = max(_outer_radius(work), r_large + 1.0)
    # 圆弧中点：圆心在 (r_large - radius, z_large)，切点方向为 0°，另一端
    # 相对圆心的角度 = ±atan2(dz, radius - dr)。
    theta = math.atan2(z_arc_small - z_large, r_small - (r_large - radius))
    r_c, z_c = r_large - radius, z_large
    mid = (r_c + radius * math.cos(theta / 2.0),
           z_c + radius * math.sin(theta / 2.0))
    if large_at_lo:
        segs = [
            ('arc', (r_large, z_large), mid, (r_small, z_arc_small)),
            ('line', (r_small, z_arc_small), (r_small, hi)),
            ('line', (r_small, hi), (r_tool, hi)),
            ('line', (r_tool, hi), (r_tool, lo)),
            ('line', (r_tool, lo), (r_large, z_large)),
        ]
    else:
        segs = [
            ('line', (r_small, lo), (r_small, z_arc_small)),
            ('arc', (r_small, z_arc_small), mid, (r_large, z_large)),
            ('line', (r_large, z_large), (r_tool, hi)),
            ('line', (r_tool, hi), (r_tool, lo)),
            ('line', (r_tool, lo), (r_small, lo)),
        ]
    tool = gk.revolve_segments(segs)
    return tool, {'dia_start': d_from, 'dia_end': d_to, 'radius': radius,
                  'ref': ref, 'z_start': round(z_from, 4),
                  'z_end': round(z_to, 4), 'z0': round(lo, 4),
                  'z1': round(hi, 4), 'arc_from': round(z_arc_small, 4),
                  'arc_to': round(z_large, 4), 'r_tool_outer': round(r_tool, 4)}


def turn_eccentric(action, work):
    """车偏心轴颈：把 [z0,z1] 段切成以偏移轴线为中心的直径 dia 的圆柱。

    偏心轴颈是整段材料里「留下」的部分，不是叠加的部分：去除体 = 包住当前
    外圆的大圆柱 − 偏心圆柱。偏心方向约定为 +Y（与建模型时一致），
    offset_y 是偏移量。孔若开在偏心端面上，钻孔动作也要带同一个 offset_y。
    """
    dia = _positive(action, 'dia')
    offset = _num(action, 'offset_y', 0.0)
    if abs(offset) <= gk.TOL_NUMERIC:
        raise ValueError('turn_eccentric 的 offset_y 为 0：同轴轴颈请用 turn_outer')
    z0, z1 = _z_span(action, work)
    r_out = _outer_radius(work)
    if dia / 2.0 + abs(offset) >= r_out - gk.TOL_MM:
        raise ValueError(
            '偏心轴颈 φ%.3f（偏心 %.3f）的外缘已经达到刀具外径 φ%.3f'
            % (dia, offset, 2.0 * r_out))
    samples = [z0, (z0 + z1) / 2.0, z1]
    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= dia / 2.0 + abs(offset) + gk.TOL_MM
           for r in local):
        raise NoOp('车偏心轴颈 φ%.3f：该段已经不大于偏心圆外缘，无需去除' % dia,
                   {'dia': dia, 'offset_y': offset, 'z0': round(z0, 4),
                    'z1': round(z1, 4)})
    p0, p1 = _axis_z(z0, z1)
    tool = gk.eccentric_shell(2.0 * r_out, dia, offset, z0, z1)
    return tool, {'dia': dia, 'offset_y': offset,
                  'z0': round(z0, 4), 'z1': round(z1, 4),
                  'r_tool_outer': round(r_out, 4)}


def hob_gear(action, work):
    """滚齿：在 [z0,z1] 段的齿坯外圆上滚出渐开线直齿。

    只去除齿槽：刀具体 = 齿顶圆圆柱 − 齿廓棱柱。参数用原文给的齿轮基本参数
    （m、z、α、齿顶圆、齿根圆），不按分度圆或"齿顶圆 = m(z+2)"自行补数；
    齿坯外径必须已经车到齿顶圆，否则滚齿切不出完整齿顶（应该先精车外圆）。
    """
    module = _positive(action, 'module')
    teeth_f = _positive(action, 'teeth')
    alpha = _num(action, 'pressure_angle_deg')
    tip_dia = _positive(action, 'tip_dia')
    root_dia = _positive(action, 'root_dia')
    teeth = int(round(teeth_f))
    if abs(teeth - teeth_f) > 1e-6:
        raise ValueError('滚齿齿数必须是整数，实际 %r' % teeth_f)
    z0, z1 = _z_span(action, work)

    # 齿坯外径必须已经是齿顶圆：滚齿只切齿槽，不负责把外圆车到 d_a。
    # 取 1/4、1/2、3/4 三个站位：两端可能已经有 C1/C2 倒角，端面处的
    # 外缘半径比齿顶圆小，不能拿它判齿坯直径。
    span = z1 - z0
    for z in (z0 + 0.25 * span, (z0 + z1) / 2.0, z0 + 0.75 * span):
        r_cur = _outer_radius_at(work, z)
        if r_cur is None:
            raise ValueError('滚齿：z=%.3f 处没有外圆面' % z)
        if abs(2.0 * r_cur - tip_dia) > gk.TOL_MM:
            raise ValueError(
                '滚齿：z=%.3f 处当前外径 φ%.3f ≠ 齿顶圆 φ%.3f；齿坯应先'
                '精车到齿顶圆，再滚齿' % (z, 2.0 * r_cur, tip_dia))
    if not (root_dia < tip_dia):
        raise ValueError('滚齿：齿根圆 φ%.3f 必须小于齿顶圆 φ%.3f'
                         % (root_dia, tip_dia))

    tool = gk.gear_slot_cutter(module, teeth, alpha, tip_dia, root_dia,
                               z0, z1)
    return tool, {'module': module, 'teeth': teeth,
                  'pressure_angle_deg': alpha, 'tip_dia': tip_dia,
                  'root_dia': root_dia, 'z0': round(z0, 4),
                  'z1': round(z1, 4),
                  'cutter_solids': len(tool.Solids)}


def fillet_outer(action, work):
    """外圆根部圆角：把台阶端面（z_face）与相邻小圆柱之间的**内凹**根部
    倒成半径 radius 的圆角。

    与 turn_arc 的区别：turn_arc 是两段外圆之间的**凸**过渡（圆弧与较大
    直径的圆柱相切）；这里圆弧一头切于端面平面、一头切于小圆柱，是画在
    台阶根部的 R（如「φ34 段两端根部 R1」「φ45 与 φ30 连接处 R2」）。
    参数：dia=相邻小圆柱直径，shoulder_dia=台阶端面外径（校验端面够宽），
    side='+Z' 表示小圆柱在端面 +Z 侧，'-Z' 表示在 -Z 侧。

    去除体是**圆弧以外**那块：根部倒 R 是保留材料（未倒圆时那里是直角），
    所以本动作切掉的正是「不带着半径车过去会切掉的部分」——半径方向从
    圆弧面到当前毛坯外圆。相邻小圆柱的车削必须停在切点（z_face ± radius），
    把切点附近这块料留给本动作；小圆柱先整段车到 φdia 再倒圆，根部已经
    没有料可切，本动作会是空刀（NoOp 判据之外的零去除）。

    母线按 segments 段折线回转：成品 STEP 里的 R 圆角是 arc_points(n=32)
    的 32 段折线回转出来的 32 个小锥面（build_parts 的约定），用同样的
    段数与弦点车出来，逐面比对才能一一配对；用真圆弧会得到一张环面，
    与成品的分段面数量对不上。
    """
    dia = _positive(action, 'dia')
    shoulder_dia = _positive(action, 'shoulder_dia')
    radius = _positive(action, 'radius')
    side = action.get('side', '+Z')
    if side not in ('+Z', '-Z'):
        raise ValueError("fillet_outer 的 side 只能是 '+Z' 或 '-Z'，实际 %r"
                         % (side,))
    ref = _zref(action)
    if ref == 'absolute':
        raise ValueError('fillet_outer 的 z_ref 必须是 left_face 或 right_face')
    z_face = _face_z(work, ref) + _num(action, 'at', 0.0)
    r_small = dia / 2.0
    r_face = shoulder_dia / 2.0
    if r_small + radius > r_face + gk.TOL_MM:
        raise ValueError(
            'fillet_outer：R%.3f 圆角要求台阶端面至少到 φ%.3f，'
            '比 shoulder_dia=φ%.3f 还大' % (radius, 2.0 * (r_small + radius),
                                             shoulder_dia))
    sign = 1.0 if side == '+Z' else -1.0
    # 小圆柱必须已经车到 φdia：圆角的切点就在这根圆柱上。往圆柱里偏 0.2
    # 取样——max_radius_at 的薄片有厚度，正好贴切点取样会把切点另一侧的
    # 毛坯（还没车的 φ35）量进来。
    probe = z_face + sign * (radius + 0.2)
    r_cur = _outer_radius_at(work, probe)
    if r_cur is None:
        raise ValueError('fillet_outer：z=%.3f 处没有外圆面' % probe)
    if abs(r_cur - r_small) > gk.TOL_MM:
        raise ValueError(
            'fillet_outer：z=%.3f 处当前外径 φ%.3f，不是要倒圆角的 φ%.3f；'
            '先把小圆柱车到该直径再倒根部圆角'
            % (probe, 2.0 * r_cur, dia))
    # 根部这块料还在：小圆柱车削不能整段车到底，必须停在切点 z_face±R。
    r_mid = _outer_radius_at(work, z_face + sign * radius * 0.5)
    if r_mid is None or r_mid <= r_small + SKIM_TOL:
        raise ValueError(
            'fillet_outer：z=%.3f 处已经是 φ%.3f 的整段圆柱，根部没有料可'
            '倒圆——相邻小圆柱的车削要停在切点 z=%.3f（向根部方向留出 '
            'R%.3f），把根部这块留给圆角动作'
            % (z_face + sign * radius * 0.5,
               2.0 * (r_mid if r_mid is not None else r_small),
               z_face + sign * radius, radius))
    # 台阶端面要真的存在：端面另一侧的外径应不小于圆弧上端。
    r_sh = _outer_radius_at(work, z_face - sign * 1e-3)
    if r_sh is None or r_sh < r_small + radius - gk.TOL_MM:
        raise ValueError(
            'fillet_outer：z=%.3f 处台阶外径只有 φ%s，端面不够宽，'
            '倒不出 R%.3f 的根部圆角'
            % (z_face, '未知' if r_sh is None else '%.3f' % (2.0 * r_sh),
               radius))

    n = int(action.get('segments', 32))
    if n < 2:
        raise ValueError('fillet_outer 的 segments 至少 2')
    r_c = r_small + radius
    z_c = z_face + sign * radius
    # 与 build_parts.arc_points 同一套弦点：圆弧从切于端面那头（+Z 侧是
    # 270°，-Z 侧是 90°）数到切于小圆柱那头（180°），正好是保留材料的
    # 圆弧；去除体取它的补集，所以从外圆侧绕过去。
    t0, t1 = (180.0, 270.0) if side == '+Z' else (180.0, 90.0)
    arc = []
    for i in range(n + 1):
        t = math.radians(t0 + (t1 - t0) * i / n)
        arc.append((r_c + radius * math.cos(t), z_c + radius * math.sin(t)))
    r_out = max(_outer_radius(work), r_c + 1e-3)
    pts = [(r_out, z_face), (r_out, z_c)] + arc
    segs = [('line', pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    segs.append(('line', pts[-1], pts[0]))
    tool = gk.revolve_segments(segs)
    return tool, {'dia': dia, 'shoulder_dia': shoulder_dia,
                  'radius': radius, 'side': side, 'face': round(z_face, 4),
                  'segments': n}


def mill_hex(action, work):
    """铣六方：在 [z0,z1] 段把外圆铣成正六棱柱，对边宽 across_flats。

    去除体 = 当前外圆的大圆柱 − 六棱柱。六方角向按 +X 为侧面法向
    （顶点在 30°/90°/…）——与成品模型一致；角度约定不写进工艺文本，
    由算子固定，否则六个平面整体错位、逐面对比全不过。
    六方尺寸给的常常是「铣六方 42mm」这类对边宽，段长由尺寸链给。
    """
    across = _positive(action, 'across_flats')
    z0, z1 = _z_span(action, work)
    R_hex = across / math.sqrt(3.0)
    r_out = _outer_radius(work)
    if 2.0 * R_hex >= 2.0 * r_out - gk.TOL_MM:
        raise ValueError('铣六方：对边 %.3f 的外接圆半径 %.3f 不小于刀具外径 %.3f'
                         % (across, R_hex, r_out))
    span = z1 - z0
    samples = [z0 + 0.25 * span, (z0 + z1) / 2.0, z0 + 0.75 * span]
    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= R_hex + gk.TOL_MM for r in local):
        raise NoOp('铣六方 %.3f：该段外圆已不大于六方外接圆，无需去除' % across,
                   {'across_flats': across, 'z0': round(z0, 4),
                    'z1': round(z1, 4)})
    tool = gk.prism_shell(2.0 * r_out, across, z0, z1)
    return tool, {'across_flats': across, 'z0': round(z0, 4),
                  'z1': round(z1, 4), 'corner_dia': round(2.0 * R_hex, 4),
                  'r_tool_outer': round(r_out, 4)}


def mill_flats(action, work):
    """铣两扁：在 [z0,z1] 段把外圆两侧铣平，对边宽 across_flats。

    扁面法向 ±X（与键槽同侧约定），去除体是 |x| > 对边/2 的两块料。
    只铣一段的两个平面，不会把整段车小；用 turn_outer 近似会在轴上留
    一整圈台阶（输出轴 run3 的错法）。
    """
    across = _positive(action, 'across_flats')
    z0, z1 = _z_span(action, work)
    r_out = _outer_radius(work)
    if across / 2.0 >= r_out - gk.TOL_MM:
        raise ValueError('铣两扁：对边 %.3f 不小于刀具直径 %.3f'
                         % (across, 2.0 * r_out))
    span = z1 - z0
    samples = [z0 + 0.25 * span, (z0 + z1) / 2.0, z0 + 0.75 * span]
    local = [_outer_radius_at(work, z) for z in samples]
    if all(r is not None and r <= across / 2.0 + gk.TOL_MM for r in local):
        raise NoOp('铣两扁 %.3f：该段外圆已不大于对边，无需去除' % across,
                   {'across_flats': across, 'z0': round(z0, 4),
                    'z1': round(z1, 4)})
    tool = gk.flats_cutter(across, 2.0 * r_out, z0, z1)
    return tool, {'across_flats': across, 'z0': round(z0, 4),
                  'z1': round(z1, 4), 'r_tool_outer': round(r_out, 4)}


def mill_keyway(action, work):
    """铣键槽：在 [z0,z1] 段的 +X 侧铣 A 型圆头平键槽。

    dia 是所在轴段的直径，depth 是槽深（从外圆量到槽底，即 d−t 的 t），
    width 是槽宽。段长 z0..z1 含两端 R=width/2 的圆头；所在轴段必须已经
    精车到 dia——键槽是轴上的局部特征，不能开在留磨量的粗车直径上。
    """
    dia = _positive(action, 'dia')
    depth = _positive(action, 'depth')
    width = _positive(action, 'width')
    z0, z1 = _z_span(action, work)
    R = dia / 2.0
    for z in (z0, (z0 + z1) / 2.0, z1):
        r_cur = _outer_radius_at(work, z)
        if r_cur is None:
            raise ValueError('铣键槽：z=%.3f 处没有外圆面' % z)
        if abs(r_cur - R) > gk.TOL_MM:
            raise ValueError(
                '铣键槽：z=%.3f 处当前外径 φ%.3f ≠ φ%.3f；轴段应先精车到'
                '改直径，再铣键槽' % (z, 2.0 * r_cur, dia))
    tool = gk.keyway_cutter(dia, depth, width, z0, z1)
    return tool, {'dia': dia, 'depth': depth, 'width': width,
                  'z0': round(z0, 4), 'z1': round(z1, 4),
                  'side': '+X'}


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
    """钻孔 / 镗孔：轴向圆柱去除体。

    offset_y：孔轴线相对工件轴线的 +Y 偏移，用于偏心轴颈端面上的孔
    （如调整偏心轴的 M4 底孔，轴线跟着偏心轴颈走）。
    """
    dia = _positive(action, 'dia')
    offset = _num(action, 'offset_y', 0.0)
    if action.get('through'):
        bb = work.BoundBox
        z0, z1 = bb.ZMin - 1.0, bb.ZMax + 1.0
    else:
        z0, z1 = _z_span(action, work)
    p0 = (0.0, offset, z0)
    p1 = (0.0, offset, z1)
    tool = gk.cylinder(dia, p0, p1)
    return tool, {'kind': kind, 'dia': dia, 'z0': round(z0, 4),
                  'z1': round(z1, 4), 'offset_y': offset,
                  'through': bool(action.get('through'))}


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
    # 内槽只能切在**已有的内孔**上：实心件上写 groove_inner 会切出一圈封闭的
    # 内部空腔，外圆上看不见，重演也不报错，只有末态体积/截面能发现。外圆槽
    # 必须用 turn_outer。bore_dia 也要与当前实际孔径一致，防止模型自己编一个
    # 孔径（如把 φ17 外圆槽写成 bore_dia=16）。
    r_in = _inner_radius_at(work, center)
    if r_in is None:
        raise ValueError(
            '内槽：z=%.3f 处没有内孔（实心件），不能切内槽；外圆槽请用 '
            'turn_outer(dia=槽底直径, from/to 覆盖槽宽)' % center)
    if abs(2.0 * r_in - bore_dia) > gk.TOL_MM:
        raise ValueError(
            '内槽 bore_dia=%.3f 与 z=%.3f 处实际孔径 φ%.3f 不符'
            % (bore_dia, center, 2.0 * r_in))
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
    # 倒角只能倒当前真实存在的外圆缘：外圆还没车到 φdia 时，这条缘不存在。
    # 这条检查拦住「外圆最终 φ39，但在精车外圆之前就按 φ39 倒角」的工序顺序错误。
    # 判据取**锥面与圆柱相切那一侧**（端点再往里 0.05）的外径：端面处可能是
    # 上一刀的旧 C 锥面，但相切点往里一定是这一刀要倒的那根圆柱母线。不能
    # 取端面处，也不能取整条带的最大值——车削正好从相切点起步时，带内靠端面
    # 一侧还是没车的毛坯，取 max 会把毛坯直径当成「该倒的外圆」。
    sign = 1.0 if ref == 'left_face' else -1.0
    probe = face + sign * (c + 0.05)
    r_cur = _outer_radius_at(work, probe)
    if r_cur is None:
        raise ValueError('外倒角：端面 z=%.3f 往里 %.3f 处没有外圆面'
                         % (face, c))
    if abs(R - r_cur) > gk.TOL_MM:
        raise ValueError('外倒角 φ%.3f 与端面内 %.3f 处当前外径 φ%.3f 不符：'
                         '外圆还没车到该尺寸，这条缘要等外圆精车后再倒'
                         % (dia, c, 2.0 * r_cur))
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
    # 内孔缘同理：只倒当前孔径已经加工到 φdia 的那条缘。
    r_cur = _inner_radius_at(work, face)
    if r_cur is None:
        raise ValueError('内倒角：端面 z=%.3f 处没有内孔' % face)
    if abs(r - r_cur) > gk.TOL_MM:
        raise ValueError('内倒角 φ%.3f 与端面处当前孔径 φ%.3f 不符：内孔还没加工到该尺寸'
                         % (dia, 2.0 * r_cur))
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


def countersink(action, work):
    """孔口坡口 / 锪孔：在 z_ref 指定的端面上，把孔径 dia 扩成锥角 angle_deg、
    最大直径 dia_max 的锥面（如「倒坡口 120°，控制坡口最大直径 φ16.5」）。

    去除体是一个实心圆台：大端在端面（dia_max），向材料内收到孔径 dia，
    轴向深度 L = (dia_max − dia)/2 / tan(angle/2)。锥角按**全角**给
    （120° → 半角 60°）。不能用一段 turn_outer 近似：阶梯孔在成品里会留下
    一个本不存在的台阶面，锥面也配对不上。
    """
    dia = _positive(action, 'dia')
    dia_max = _positive(action, 'dia_max')
    angle = _num(action, 'angle_deg')
    if dia_max <= dia:
        raise ValueError('坡口最大直径 φ%.3f 必须大于孔径 φ%.3f'
                         % (dia_max, dia))
    if not (0.0 < angle < 180.0):
        raise ValueError('坡口锥角必须在 0~180° 之间，实际 %r' % angle)
    half = math.radians(angle / 2.0)
    depth = (dia_max - dia) / 2.0 / math.tan(half)
    ref = _zref(action)
    if ref == 'absolute':
        raise ValueError('坡口/锪孔的 z_ref 必须是 left_face 或 right_face')
    face = _face_z(work, ref) + _num(action, 'at', 0.0)
    r = dia / 2.0
    r_cur = _inner_radius_at(work, face)
    if r_cur is None:
        raise ValueError('坡口：端面 z=%.3f 处没有内孔（先钻孔）' % face)
    if abs(r - r_cur) > gk.TOL_MM:
        raise ValueError('坡口孔径 φ%.3f 与端面处当前孔径 φ%.3f 不符'
                         % (dia, 2.0 * r_cur))
    r_out = _outer_radius_at(work, face)
    if r_out is not None and dia_max / 2.0 >= r_out - gk.TOL_MM:
        raise ValueError('坡口最大直径 φ%.3f 已经不小于端面处外径 φ%.3f'
                         % (dia_max, 2.0 * r_out))
    if ref == 'right_face':
        p0, p1 = _axis_z(face, face - depth)
    else:
        p0, p1 = _axis_z(face, face + depth)
    tool = gk.cone(dia_max, dia, p0, p1)
    return tool, {'dia': dia, 'dia_max': dia_max, 'angle_deg': angle,
                  'ref': ref, 'face': round(face, 4),
                  'depth': round(depth, 4),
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
    'turn_taper': turn_taper,
    'turn_arc': turn_arc,
    'fillet_outer': fillet_outer,
    'turn_eccentric': turn_eccentric,
    'mill_hex': mill_hex,
    'mill_flats': mill_flats,
    'mill_keyway': mill_keyway,
    'hob_gear': hob_gear,
    'face_end': face_end,
    'drill': drill,
    'bore': bore,
    'groove_inner': groove_inner,
    'chamfer_outer': chamfer_outer,
    'chamfer_inner': chamfer_inner,
    'countersink': countersink,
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

    # 锥面：φ18 的轴上车 φ15→φ18、长 3.5 的锥面，去除量应等于
    # 「圆柱 − 圆台」= π·h/3·(R²+Rr+r²) 的差（约 140.194 mm³）。
    # 只测「能造出刀具体」不够：斜率或直径配错时体积会变，必须对量。
    taper_ok = False
    try:
        shaft = gk.cylinder(18, (0, 0, 0), (0, 0, 10))
        tool, _ = turn_taper({'type': 'turn_taper', 'dia_start': 15.0,
                              'dia_end': 18.0, 'z_ref': 'absolute',
                              'from': 0.0, 'to': 3.5}, shaft)
        removed = shaft.Volume - shaft.cut(tool).Volume
        taper_ok = abs(removed - 140.194) <= 0.1
        print('turn_taper 去除 %.3f mm3（期望 140.194）%s'
              % (removed, 'PASS' if taper_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001 - 自检要报告原因
        print('turn_taper 造形失败：%s FAIL' % exc)
    ok += taper_ok

    # R 圆弧过渡：φ20→φ22、R5、过渡段 5mm（2mm 直段 + 3mm 圆弧）。
    # 刀具体积按母线的解析积分对照，并检查两个方向（大端在 lo / hi）都建对。
    def arc_removed(d_from, d_to, z_from, z_to):
        stock = gk.cylinder(24, (0, 0, 0), (0, 0, 11))
        tool, meta = turn_arc({'type': 'turn_arc', 'dia_start': d_from,
                               'dia_end': d_to, 'radius': 5.0,
                               'z_ref': 'absolute', 'from': z_from,
                               'to': z_to}, stock)
        return stock.Volume - stock.cut(tool).Volume, meta

    try:
        # 母线：0..2 直段 r=10；2..5 圆弧 r=6+sqrt(25-(z-5)^2)。
        # ∫boundary² = 100*2 + [36+12√(25-u²)+(25-u²)] du 在 u=-3..0 上的积分
        arc_sq = 108.0 + 12.0 * (6.0 + 12.5 * math.asin(0.6)) + 66.0
        expect = math.pi * (144.0 * 5.0 - (200.0 + arc_sq))
        got, meta = arc_removed(20.0, 22.0, 0.0, 5.0)
        arc_ok = abs(got - expect) <= 0.05
        print('turn_arc 大端在 to 去除 %.3f mm3（期望 %.3f）%s'
              % (got, expect, 'PASS' if arc_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001 - 自检要报告原因
        print('turn_arc 造形失败：%s FAIL' % exc)
        arc_ok = False
    ok += arc_ok

    try:
        got, meta = arc_removed(22.0, 20.0, 5.0, 10.0)
        expect = math.pi * (144.0 * 5.0 - (200.0 + arc_sq))
        rev_ok = abs(got - expect) <= 0.05
        print('turn_arc 大端在 from 去除 %.3f mm3（期望 %.3f）%s'
              % (got, expect, 'PASS' if rev_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('turn_arc 反向造形失败：%s FAIL' % exc)
        rev_ok = False
    ok += rev_ok

    # 滚齿：小模数齿轮，刀具体应恰好切出 z 个齿槽，末态体积等于齿廓面积×长度。
    try:
        tip, root, length = 52.0, 47.5, 5.0
        blank = gk.cylinder(tip, (0, 0, 0), (0, 0, length))
        tool, meta = hob_gear({'type': 'hob_gear', 'module': 1.0,
                               'teeth': 50, 'pressure_angle_deg': 20.0,
                               'tip_dia': tip, 'root_dia': root,
                               'z_ref': 'absolute', 'from': 0.0,
                               'to': length}, blank)
        res, _ = gk.cut(blank, tool, op='selftest-hob', require_removal=True)
        expect = gk.gear_face(1.0, 50, 20.0, tip, root).Area * length
        gear_ok = abs(res.Volume - expect) <= 0.5 and len(res.Solids) == 1
        print('hob_gear 体积 %.3f mm3（期望 %.3f），结果实体数 %d %s'
              % (res.Volume, expect, len(res.Solids),
                 'PASS' if gear_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('hob_gear 造形失败：%s FAIL' % exc)
        gear_ok = False
    ok += gear_ok

    # 坡口/锪孔：120° 全角、φ12.5 孔口扩到 φ16.5，深度应为 1.1547，刀具是圆台。
    try:
        work = gk.tube(24.0, 12.5, (0, 0, 0), (0, 0, 20))
        tool, meta = countersink({'type': 'countersink', 'dia': 12.5,
                                  'dia_max': 16.5, 'angle_deg': 120.0,
                                  'z_ref': 'right_face'}, work)
        depth = (16.5 - 12.5) / 2.0 / math.tan(math.radians(60.0))
        expect = math.pi * depth / 3.0 * (8.25 ** 2 + 8.25 * 6.25 + 6.25 ** 2)
        cs_ok = (abs(tool.Volume - expect) <= 1e-3
                 and abs(meta['depth'] - depth) <= 1e-6)
        print('countersink 深度 %.4f、刀具体积 %.3f（期望 %.3f）%s'
              % (meta['depth'], tool.Volume, expect,
                 'PASS' if cs_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('countersink 造形失败：%s FAIL' % exc)
        cs_ok = False
    ok += cs_ok

    # 铣六方：φ50 圆柱铣成对边 42 的六方，去除量 = 圆面积 − 六方面积（× 长）。
    try:
        blank = gk.cylinder(50.0, (0, 0, 0), (0, 0, 20.0))
        tool, meta = mill_hex({'type': 'mill_hex', 'across_flats': 42.0,
                               'z_ref': 'absolute', 'from': 0.0,
                               'to': 20.0}, blank)
        got = blank.Volume - blank.cut(tool).Volume
        expect = (math.pi * 25.0 ** 2
                  - math.sqrt(3.0) / 2.0 * 42.0 ** 2) * 20.0
        hex_ok = abs(got - expect) <= 0.05
        print('mill_hex 去除 %.3f mm3（期望 %.3f）外接圆 φ%.3f %s'
              % (got, expect, meta['corner_dia'],
                 'PASS' if hex_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('mill_hex 造形失败：%s FAIL' % exc)
        hex_ok = False
    ok += hex_ok

    # 铣两扁：φ45 铣到对边 42，每侧一段圆缺，面积 = R²acos(x/R) − x√(R²−x²)。
    try:
        blank = gk.cylinder(45.0, (0, 0, 0), (0, 0, 15.0))
        tool, meta = mill_flats({'type': 'mill_flats', 'across_flats': 42.0,
                                 'z_ref': 'absolute', 'from': 0.0,
                                 'to': 15.0}, blank)
        got = blank.Volume - blank.cut(tool).Volume
        R, x = 22.5, 21.0
        seg = R * R * math.acos(x / R) - x * math.sqrt(R * R - x * x)
        expect = 2.0 * seg * 15.0
        flat_ok = abs(got - expect) <= 0.05
        print('mill_flats 去除 %.3f mm3（期望 %.3f）%s'
              % (got, expect, 'PASS' if flat_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('mill_flats 造形失败：%s FAIL' % exc)
        flat_ok = False
    ok += flat_ok

    # 铣键槽：φ54.4 段、宽 18、深 6.9、长 73。去除量按同一母线数值积分
    # （与 build_parts.keyway_volume 独立实现，不共用代码）。
    try:
        blank = gk.cylinder(54.4, (0, 0, 0), (0, 0, 85.0))
        tool, meta = mill_keyway({'type': 'mill_keyway', 'dia': 54.4,
                                  'depth': 6.9, 'width': 18.0,
                                  'z_ref': 'absolute', 'from': 6.0,
                                  'to': 79.0}, blank)
        got = blank.Volume - blank.cut(tool).Volume
        R, r_end, bottom, length = 27.2, 9.0, 27.2 - 6.9, 73.0
        n = 20000
        area = 0.0
        for i in range(n):
            y = -r_end + (i + 0.5) * (2.0 * r_end / n)
            h = math.sqrt(max(R * R - y * y, 0.0)) - bottom
            area += max(h, 0.0) * ((length - 18.0) + 2.0 * math.sqrt(
                max(r_end * r_end - y * y, 0.0))) * (2.0 * r_end / n)
        # OCC 对「圆柱 + 两块圆头」布尔结果的体积积分在这里有约 0.1 mm3
        # （1.2e-5 相对）的偏差：辛普森积分与蒙特卡洛都确认解析值 7991.006，
        # 取 0.2 的容差以区别「几何错」和「积分器误差」。
        kw_ok = abs(got - area) <= 0.2
        print('mill_keyway 去除 %.3f mm3（期望 %.3f）%s'
              % (got, area, 'PASS' if kw_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('mill_keyway 造形失败：%s FAIL' % exc)
        kw_ok = False
    ok += kw_ok

    # 车偏心轴颈：φ16 × 17 上切出 φ8、偏心 2 的轴颈，留下的是整个偏心圆柱。
    try:
        blank = gk.cylinder(16.0, (0, 0, 0), (0, 0, 17.0))
        tool, meta = turn_eccentric({'type': 'turn_eccentric', 'dia': 8.0,
                                     'offset_y': 2.0, 'z_ref': 'absolute',
                                     'from': 0.0, 'to': 17.0}, blank)
        res = blank.cut(tool)
        expect = math.pi * 4.0 ** 2 * 17.0
        ecc_ok = abs(res.Volume - expect) <= 0.05
        print('turn_eccentric 末态 %.3f mm3（期望留下的偏心圆柱 %.3f）%s'
              % (res.Volume, expect, 'PASS' if ecc_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('turn_eccentric 造形失败：%s FAIL' % exc)
        ecc_ok = False
    ok += ecc_ok

    # 偏心端面上的孔：轴线必须跟着偏移量走，否则孔会打在回转轴线上。
    try:
        pin = gk.cylinder(8.0, (0, 2.0, 0), (0, 2.0, 17.0))
        tool, meta = drill({'type': 'drill', 'dia': 3.3, 'offset_y': 2.0,
                            'z_ref': 'absolute', 'from': 0.0, 'to': 12.0},
                           pin)
        bb = tool.BoundBox
        off_ok = abs((bb.YMin + bb.YMax) / 2.0 - 2.0) <= 1e-6
        print('drill offset_y 孔轴 y=%.3f（期望 2.000）%s'
              % ((bb.YMin + bb.YMax) / 2.0, 'PASS' if off_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('drill offset_y 造形失败：%s FAIL' % exc)
        off_ok = False
    ok += off_ok

    # 根部圆角：φ45 台阶 + φ30 小圆柱、R2。小圆柱车到切点 z=17 停下，
    # 圆角动作切掉「圆弧以外到 φ45 毛坯外圆」那块月牙。去除量按母线
    # ∫(r_out² − (r_c − √(R²−u²))²)du 的解析值对照；同一把刀在小圆柱
    # 已经整段车到底时必须报「根部没有料可倒圆」，而不是空切。
    try:
        blank = gk.cylinder(45.0, (0, 0, 0), (0, 0, 30.0))
        shaft_tool, _ = turn_outer({'type': 'turn_outer', 'dia': 30.0,
                                    'z_ref': 'absolute', 'from': 17.0,
                                    'to': 30.0}, blank)
        work = blank.cut(shaft_tool)
        tool, meta = fillet_outer({'type': 'fillet_outer', 'dia': 30.0,
                                   'shoulder_dia': 45.0, 'radius': 2.0,
                                   'side': '+Z', 'segments': 32,
                                   'z_ref': 'left_face', 'at': 15.0}, work)

        def root_area(u, r_c, R, r_out):
            return (r_out ** 2 - (r_c - math.sqrt(max(R * R - u * u, 0.0)))
                    ** 2)

        n_int = 20000
        area = sum(root_area(-2.0 + (i + 0.5) * 2.0 / n_int, 17.0, 2.0, 22.5)
                   for i in range(n_int)) * 2.0 / n_int
        expect = math.pi * area
        got = work.Volume - work.cut(tool).Volume
        fil_ok = abs(got - expect) <= 0.5
        print('fillet_outer 去除 %.3f mm3（期望 %.3f）%s'
              % (got, expect, 'PASS' if fil_ok else 'FAIL'))
    except Exception as exc:                     # noqa: BLE001
        print('fillet_outer 造形失败：%s FAIL' % exc)
        fil_ok = False
    ok += fil_ok

    try:
        full = blank.cut(turn_outer({'type': 'turn_outer', 'dia': 30.0,
                                     'z_ref': 'absolute', 'from': 15.0,
                                     'to': 30.0}, blank)[0])
        try:
            fillet_outer({'type': 'fillet_outer', 'dia': 30.0,
                          'shoulder_dia': 45.0, 'radius': 2.0, 'side': '+Z',
                          'segments': 32, 'z_ref': 'left_face',
                          'at': 15.0}, full)
            root_ok = False
        except ValueError:
            root_ok = True
        print('fillet_outer 整段车到底 -> %s（期望 ValueError）'
              % ('ValueError' if root_ok else '没报错'), 'PASS' if root_ok
              else 'FAIL')
    except Exception as exc:                     # noqa: BLE001
        print('fillet_outer 反向用例执行失败：%s FAIL' % exc)
        root_ok = False
    ok += root_ok

    total = len(cases) + 12
    print('\n自检 %d 项，通过 %d，失败 %d' % (total, ok, total - ok))
    return 0 if ok == total else 1


if __name__ == '__main__':
    import sys
    if '--selftest' in sys.argv:
        raise SystemExit(_selftest())
    raise SystemExit('用法: operators.py --selftest（需 FreeCAD 的 python.exe）')
