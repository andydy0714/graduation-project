# -*- coding: utf-8 -*-
"""工序附图（按用户给定的版式重写）。

一张图四个视图：
  主视图（左上）   外形轮廓，两端倒角；竖直 A-A 剖切线（箭头向右、标 A）
                   和水平 B-B 剖切线（箭头向下、标 B）；画出 +X 侧油孔位置；
  A-A 剖视图（左下） 主视图竖直剖切 → 内部被挖空的矩形（全剖）；
  B-B 剖视图（右下） 主视图水平剖切 → 圆环/圆盘剖面（全剖）。
剖视图只有剖面线，不画剖切线/箭头；剖切线两端不加粗短画。
尺寸尽量标全：主视图总长/外径/孔位/孔 φ；剖视图各段 φ 与台阶深度。
右下角标题栏：图名、图号、单位、工序号。

    D:/FreeCAD 1.1/bin/python.exe src/op_drawing.py 铜套_TongTao \
        --run out/blind/铜套_TongTao/run16（最好） --out out/drawings/铜套_TongTao
"""
import argparse
import glob
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import FreeCAD  # noqa: E402
import Part  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')


# ------------------------------------------------------------------ 几何
def read_loops(step_path, plane='y'):
    """切一刀，返回各闭合环的 2D 折线 [(r, z), ...]。

    plane='y'：过轴线、含 X 方向（A-A）；plane='x'：与 A-A 垂直（备用）。
    """
    sh = Part.Shape()
    sh.read(step_path)
    axis = FreeCAD.Vector(0, 1, 0) if plane == 'y' else FreeCAD.Vector(1, 0, 0)
    try:
        wires = sh.slice(axis, 0.0)
    except Exception:
        return []
    loops = []
    for w in wires or []:
        for wire in (w.Wires if hasattr(w, 'Wires') else [w]):
            edges = list(getattr(wire, 'OrderedEdges', None) or wire.Edges)
            pts = []
            for e in edges:
                try:
                    seg = [((p.x if plane == 'y' else p.y), p.z)
                           for p in e.discretize(48)]
                except Exception:
                    continue
                if not seg:
                    continue
                if pts and (abs(seg[-1][0] - pts[-1][0])
                            + abs(seg[-1][1] - pts[-1][1])
                            < abs(seg[0][0] - pts[-1][0])
                            + abs(seg[0][1] - pts[-1][1])):
                    seg.reverse()
                for x, z in seg:
                    q = (round(x, 4), round(z, 4))
                    if not pts or abs(q[0] - pts[-1][0]) > 1e-3 \
                            or abs(q[1] - pts[-1][1]) > 1e-3:
                        pts.append(q)
            if len(pts) >= 3:
                if (abs(pts[0][0] - pts[-1][0])
                        + abs(pts[0][1] - pts[-1][1]) < 1e-3):
                    pts.pop()
                loops.append(pts)
    return loops


def sample_profile(loops, zmin, zmax, n=800):
    """沿 z 采样：返回 [(z, r_out, r_in)]，r_in=0 表示实心。"""
    rows = []
    if zmax - zmin <= 0:
        return rows
    for i in range(n + 1):
        z = zmin + (zmax - zmin) * i / n
        radii = []
        for pts in loops:
            m = len(pts)
            for k in range(m):
                x1, z1 = pts[k]
                x2, z2 = pts[(k + 1) % m]
                if min(z1, z2) - 1e-6 <= z <= max(z1, z2) + 1e-6 \
                        and abs(z2 - z1) > 1e-9:
                    t = (z - z1) / (z2 - z1)
                    radii.append(abs(x1 + (x2 - x1) * t))
        if radii:
            rows.append((z, max(radii), min(radii)))
    return rows


def fmt(v):
    s = '%.2f' % v
    return s.rstrip('0').rstrip('.') if '.' in s else s


def esc(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;'))


# ------------------------------------------------------------------ 画图

def labeled_diameters(rows, which, min_len=2.5):
    """同名直径的连续区间（取每段中点标注）：返回 [(dia, z_center)]。"""
    runs = []
    cur = None
    for z, ro, ri in rows:
        r = ro if which == 'out' else ri
        # 0.1 量化：避免台阶过渡处的单点采样值（如 9.95）带偏整段标签
        r = round(r, 1)
        if r <= 0.05:
            if cur:
                runs.append(cur)
                cur = None
            continue
        if cur and abs(cur[0] - r) <= 0.06:
            cur = (cur[0], cur[1], z)
        else:
            if cur:
                runs.append(cur)
            cur = (r, z, z)
    if cur:
        runs.append(cur)
    out = []
    for r, a, b in runs:
        if b - a >= min_len:
            out.append((2.0 * r, 0.5 * (a + b)))
    return out




def cross_section(step_path, z):
    """在 z=const 处横切，返回截面各面 [(外环, [内环, ...]), ...]。

    用大平面与实体求交得到真实截面面（判断材料/孔洞靠面的环）。
    """
    sh = Part.Shape()
    sh.read(step_path)
    bb = sh.BoundBox
    r = max(bb.XLength, bb.YLength, 1.0)
    pl = Part.makePlane(
        2 * r + 20, 2 * r + 20,
        FreeCAD.Vector(bb.XMin - r - 10, bb.YMin - r - 10, z),
        FreeCAD.Vector(0, 0, 1))
    try:
        com = sh.common(pl)
    except Exception:
        return []

    def wire_pts(wire):
        edges = list(getattr(wire, 'OrderedEdges', None) or wire.Edges)
        pts = []
        for e in edges:
            try:
                seg = [(p.x, p.y) for p in e.discretize(48)]
            except Exception:
                continue
            if not seg:
                continue
            if pts and (abs(seg[-1][0] - pts[-1][0])
                        + abs(seg[-1][1] - pts[-1][1])
                        < abs(seg[0][0] - pts[-1][0])
                        + abs(seg[0][1] - pts[-1][1])):
                seg.reverse()
            for x, y in seg:
                q = (round(x, 4), round(y, 4))
                if not pts or abs(q[0] - pts[-1][0]) > 1e-3 \
                        or abs(q[1] - pts[-1][1]) > 1e-3:
                    pts.append(q)
        if len(pts) >= 3:
            if (abs(pts[0][0] - pts[-1][0])
                    + abs(pts[0][1] - pts[-1][1]) < 1e-3):
                pts.pop()
            return pts
        return None

    out = []
    for f in com.Faces:
        loops = [lp for lp in (wire_pts(wi) for wi in f.Wires) if lp]
        if not loops:
            continue
        rad = [max(math.hypot(x, y) for x, y in lp) for lp in loops]
        io = rad.index(max(rad))
        out.append((loops[io],
                    [lp for j, lp in enumerate(loops) if j != io]))
    return out


def abs_z(action, zmin, zmax):
    """动作的轴向绝对 z（from/to 中点或 center_offset）。"""
    ref = action.get('z_ref')
    base = zmin if ref == 'left_face' else (zmax if ref == 'right_face' else None)
    if base is None:
        return None
    try:
        if action.get('from') is not None and action.get('to') is not None:
            return 0.5 * ((base + float(action['from']))
                          + (base + float(action['to'])))
        if action.get('center_offset') is not None:
            return base + float(action['center_offset'])
    except (TypeError, ValueError):
        pass
    return None


def build_drawing(op_no, op_name, step_path, actions, part_label, out_path):
    loops = read_loops(step_path, 'y')
    if not loops:
        return False
    zs = [p[1] for loop in loops for p in loop]
    xs = [abs(p[0]) for loop in loops for p in loop]
    zmin, zmax = min(zs), max(zs)
    rmax = max(xs) if xs else 1.0
    rows = sample_profile(loops, zmin, zmax)
    has_bore = len(loops) >= 2
    ri_mid = min((ri for z, ro, ri in rows
                  if abs(z - 0.5 * (zmin + zmax)) < 0.5), default=0.0)
    if ri_mid <= 0.05:
        ri_mid = min((ri for z, ro, ri in rows if ri > 0.05), default=0.0)

    L_mm, D_mm = zmax - zmin, 2.0 * rmax

    s = min(6.0, 380.0 / max(L_mm, 1e-6), 170.0 / max(D_mm, 1e-6))
    s = max(s, 1.0)
    L, D = L_mm * s, D_mm * s

    W, Hc = 1500, 1080
    # 主视图（左上，轴线竖直）
    cx1, top1 = 240, 120

    # A-A（左下）
    cx3, top3 = 240, 660
    # B-B（右下，标题栏上方）
    cx4, cy4, rr4 = 1040, 690, 140.0


    def dim_h(w_, x1, x2, y, label, above=True):
        """直径尺寸：双向箭头画在尺寸线两端（原来的形式），文字靠近该尺寸线。"""
        w_('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
           'stroke-width="0.6" marker-start="url(#ar)" '
           'marker-end="url(#ar)"/>' % (x1, y, x2, y))
        ty = y - 8 if above else y + 18
        w_('<text x="%.2f" y="%.2f" font-size="12" fill="#000" '
           'text-anchor="middle">Φ%s</text>'
           % (0.5 * (x1 + x2), ty, fmt(label)))

    def X1(x):
        return cx1 + x * s

    def Y1(z):
        return top1 + (z - zmin) * s

    def X3(x):
        return cx3 + x * s

    def Y3(z):
        return top3 + (z - zmin) * s

    o = []
    w = o.append
    w('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
      'viewBox="0 0 %d %d" font-family="Microsoft YaHei, SimSun, sans-serif">'
      % (W, Hc, W, Hc))
    w('<defs>')
    w('<pattern id="h45" width="8" height="8" patternTransform="rotate(45)" '
      'patternUnits="userSpaceOnUse">'
      '<line x1="0" y1="0" x2="0" y2="8" stroke="#222" stroke-width="0.7"/>'
      '</pattern>')
    w('<pattern id="h45d" width="5" height="5" patternTransform="rotate(45)" '
      'patternUnits="userSpaceOnUse">'
      '<line x1="0" y1="0" x2="0" y2="5" stroke="#222" stroke-width="0.7"/>'
      '</pattern>')
    w('<marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" '
      'markerHeight="5" orient="auto-start-reverse">'
      '<path d="M0,1 L10,5 L0,9 z" fill="#000"/></marker>')
    w('</defs>')
    w('<rect x="0" y="0" width="%d" height="%d" fill="#fff"/>' % (W, Hc))

    # ---------------- 主视图：外形（矩形 + 两端倒角）
    w('<text x="%.1f" y="%.1f" font-size="15" fill="#000" '
      'text-anchor="middle">主视图</text>' % (cx1, top1 + L + 76))
    right_pts = [(X1(ro), Y1(z)) for z, ro, ri in rows]
    left_pts = [(X1(-ro), Y1(z)) for z, ro, ri in rows][::-1]
    d = 'M ' + ' L '.join('%.2f,%.2f' % p for p in right_pts)
    d += ' L ' + ' L '.join('%.2f,%.2f' % p for p in left_pts) + ' Z'
    w('<path d="%s" fill="none" stroke="#000" stroke-width="1.6"/>' % d)
    w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
      'stroke-width="0.7" stroke-dasharray="14,3,2,3"/>'
      % (cx1, Y1(zmin) - 18, cx1, Y1(zmax) + 18))
    # 竖直剖切线 A-A（过轴线）+ 两端箭头（指向右）+ 字母 A（不加粗短画）
    w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
      'stroke-width="0.8" stroke-dasharray="16,3,2,3"/>'
      % (cx1, Y1(zmin) - 34, cx1, Y1(zmax) + 34))
    for ye in (Y1(zmin) - 34, Y1(zmax) + 34):
        w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
          'stroke-width="1.0" marker-end="url(#ar)"/>'
          % (cx1, ye, cx1 + 44, ye))
        w('<text x="%.1f" y="%.2f" font-size="16" fill="#000" '
          'text-anchor="start">A</text>' % (cx1 + 50, ye + 6))

    # 水平剖切线：键槽/径向孔所在轴向位置各一条（B-B、C-C…），无则取中部
    z_mid = 0.5 * (zmin + zmax)
    cut_zs = []
    for a in actions or []:
        if a.get('type') not in ('mill_keyway', 'radial_hole'):
            continue
        zz = abs_z(a, zmin, zmax)
        if zz is None or zz < zmin + 1.0 or zz > zmax - 1.0:
            continue
        if all(abs(zz - c) > 2.5 for c in cut_zs):
            cut_zs.append(zz)
    if not cut_zs:
        cut_zs = [z_mid]
    cut_zs.sort()
    cut_zs = cut_zs[:4]
    cut_letters = 'BCDE'[:len(cut_zs)]
    for letter, zz in zip(cut_letters, cut_zs):
        r_cut = min(rows, key=lambda r: abs(r[0] - zz))[1]
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="0.8" stroke-dasharray="16,3,2,3"/>'
          % (X1(-r_cut) - 34, Y1(zz), X1(r_cut) + 34, Y1(zz)))
        for xe in (X1(-r_cut) - 34, X1(r_cut) + 34):
            w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
              'stroke-width="1.0" marker-end="url(#ar)"/>'
              % (xe, Y1(zz), xe, Y1(zz) + 40))
            w('<text x="%.2f" y="%.2f" font-size="16" fill="#000" '
              'text-anchor="middle">%s</text>' % (xe, Y1(zz) + 58, letter))

    # 主视图：+X 侧油孔（虚线矩形，穿过壁厚）
    holes = [a for a in actions or [] if a.get('type') == 'radial_hole']
    hole_zs = []
    for h in holes:
        try:
            ang = float(h.get('angle_deg') or 0.0)
            off = float(h.get('center_offset') or 0.0)
            dia = float(h.get('dia') or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(math.cos(math.radians(ang)) - 1.0) > 0.2:
            continue
        zh = (zmax + off) if h.get('z_ref') == 'right_face' else (zmin + off)
        hole_zs.append((zh, dia))
        # 剖视图是主视图向右转 90° 的结果 → 孔在主视图上呈正中的圆
        r_c = dia / 2.0 * s
        w('<circle cx="%.2f" cy="%.2f" r="%.2f" fill="none" stroke="#000" '
          'stroke-width="1.2"/>' % (cx1, Y1(zh), r_c))
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="0.6" stroke-dasharray="10,2,2,2"/>'
          % (cx1 - r_c - 6, Y1(zh), cx1 + r_c + 6, Y1(zh)))
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="0.6" stroke-dasharray="10,2,2,2"/>'
          % (cx1, Y1(zh) - r_c - 6, cx1, Y1(zh) + r_c + 6))
        # φ 引注
        lx, ly = cx1 + r_c + 46, Y1(zh) - 26
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="0.55" marker-end="url(#ar)"/>'
          % (lx, ly, cx1 + r_c * 0.72, Y1(zh) - r_c * 0.72))
        w('<text x="%.2f" y="%.2f" font-size="12" fill="#000">φ%s</text>'
          % (lx + 4, ly - 4, fmt(dia)))

    # 主视图总长（竖向尺寸，左侧）
    x_dim = cx1 - D / 2 - 42
    w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
      'stroke-width="0.6" marker-start="url(#ar)" marker-end="url(#ar)"/>'
      % (x_dim, Y1(zmin), x_dim, Y1(zmax)))
    for zz in (zmin, zmax):
        w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
          'stroke-width="0.45"/>'
          % (x_dim - 8, Y1(zz), cx1 - D / 2 + 4, Y1(zz)))
    w('<text x="%.1f" y="%.2f" font-size="12" fill="#000" '
      'text-anchor="middle" transform="rotate(-90 %.1f %.2f)">%s</text>'
      % (x_dim - 8, 0.5 * (Y1(zmin) + Y1(zmax)), x_dim - 8,
         0.5 * (Y1(zmin) + Y1(zmax)), fmt(L_mm)))

    # 外径（横向上方）
    y_phi = Y1(zmin) - 62
    dim_h(w, X1(-rmax), X1(rmax), y_phi, 2 * rmax, above=True)

    # 孔位（竖向，右侧，从下端面量）
    for zh, dia in hole_zs:
        xd = X1(rmax) + 56
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="0.6" marker-start="url(#ar)" marker-end="url(#ar)"/>'
          % (xd, Y1(zh), xd, Y1(zmax)))
        for zz in (zh, zmax):
            w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
              'stroke-width="0.45"/>'
              % (X1(rmax) + 6, Y1(zz), xd + 8, Y1(zz)))
        w('<text x="%.2f" y="%.2f" font-size="12" fill="#000" '
          'text-anchor="middle" transform="rotate(-90 %.2f %.2f)">%s</text>'
          % (xd - 6, 0.5 * (Y1(zh) + Y1(zmax)), xd - 6,
             0.5 * (Y1(zh) + Y1(zmax)), fmt(abs(zh - zmax))))

    # ---------------- A-A 全剖（主视图竖直剖切：内部挖空的矩形）
    w('<text x="%.1f" y="%.1f" font-size="15" fill="#000" '
      'text-anchor="middle">A-A 剖视图</text>' % (cx3, top3 + L + 78))
    for pts in loops:
        dd = 'M ' + ' L '.join('%.2f,%.2f' % (X3(x), Y3(z)) for x, z in pts) + ' Z'
        w('<path d="%s" fill="url(#h45)" stroke="#000" stroke-width="1.6"/>'
          % dd)
    for z_end in (zmin, zmax):
        r_end = max((ro for z, ro, ri in rows if abs(z - z_end) <= 1e-6),
                    default=rmax)
        w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
          'stroke-width="1.6"/>'
          % (X3(-r_end), Y3(z_end), X3(r_end), Y3(z_end)))
    w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
      'stroke-width="0.7" stroke-dasharray="14,3,2,3"/>'
      % (cx3, Y3(zmin) - 16, cx3, Y3(zmax) + 16))

    # A-A 各段直径（Φ）：三条拉开固定高度；槽的 Φ 放到下方、箭头接触槽壁
    out_d = []
    for dia, zc in labeled_diameters(rows, 'out'):
        dia = round(dia * 2.0) / 2.0
        if dia not in out_d:
            out_d.append(dia)
    in_d = []
    if has_bore:
        for dia, zc in labeled_diameters(rows, 'in'):
            dia = round(dia * 2.0) / 2.0
            if dia not in in_d:
                in_d.append(dia)
    _base = min((ri for z, ro, ri in rows if ri > 0.05), default=0.0) \
        if has_bore else 0.0
    _gmax = max((ri for z, ro, ri in rows if ri > _base + 0.3),
                default=0.0) if has_bore else 0.0
    groove_d = round(2.0 * _gmax * 2.0) / 2.0 if _gmax > 0 else None
    placements = []
    if has_bore:
        if out_d:
            placements.append((max(out_d), zmin + 0.55 * L_mm, True))
        if in_d:
            bore_d = min(in_d)
            placements.append((bore_d, zmin + 0.15 * L_mm, False))
            others = [d for d in in_d if d != bore_d]
            if others:
                placements.append((max(others), zmin + 0.85 * L_mm, True))
        elif groove_d:
            placements.append((groove_d, zmin + 0.85 * L_mm, True))
    else:
        # 实心件：各段外径逐个标出（同径只标一次，相邻过近跳过）
        seen = []
        for dia, zc in labeled_diameters(rows, 'out'):
            dia = round(dia, 1)
            if dia in seen:
                continue
            if any(abs(zc - z2) < 14.0 for _, z2, _ in placements):
                continue
            seen.append(dia)
            placements.append((dia, zc, True))
        if placements:
            # 顶端第一条文字放到线下方（避免压到剖视图上边线）；最末一条放下方
            dia, zc, _ = placements[0]
            if zc - zmin < 20.0:
                placements[0] = (dia, zc, False)
            dia, zc, _ = placements[-1]
            if len(placements) > 1 and zmax - zc > 20.0:
                placements[-1] = (dia, zc, False)
    for dia, zc, above in placements:
        r_ = dia / 2.0
        yy = Y3(zc)
        if 2 * r_ * s < 40:
            # 直径太窄，文字放到尺寸线右侧，避免压住剖面轮廓
            w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
              'stroke-width="0.6" marker-start="url(#ar)" '
              'marker-end="url(#ar)"/>' % (X3(-r_), yy, X3(r_), yy))
            w('<text x="%.2f" y="%.2f" font-size="12" fill="#000">Φ%s</text>'
              % (X3(r_) + 6, yy - 4, fmt(dia)))
        else:
            dim_h(w, X3(-r_), X3(r_), yy, dia, above=above)

    # A-A 内部台阶深度：内槽的位置和宽度
    if has_bore:
        base_r = min(ri for z, ro, ri in rows if ri > 0.05)
        # 内槽：连续区间（阈值 0.3，排除孔口倒角的过渡段），取最长一段
        runs, cur = [], []
        for z, ro, ri in rows:
            if ri > base_r + 0.3:
                cur.append(z)
            elif cur:
                runs.append((cur[0], cur[-1]))
                cur = []
        if cur:
            runs.append((cur[0], cur[-1]))
        runs = [r for r in runs if r[1] - r[0] >= 2.0]
        if runs:
            zg0, zg1 = max(runs, key=lambda r: r[1] - r[0])
            xd = cx3 + D / 2 + 44
            def snap(v):
                return fmt(round(v * 2.0) / 2.0)
            for a, b, label in ((zmin, zg0, snap(zg0 - zmin)),
                                (zg0, zg1, snap(zg1 - zg0)),
                                (zg1, zmax, snap(zmax - zg1))):
                if b - a < 0.2:
                    continue
                w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" stroke="#000" '
                  'stroke-width="0.6" marker-start="url(#ar)" '
                  'marker-end="url(#ar)"/>'
                  % (xd, Y3(a), xd, Y3(b)))
                for zz in (a, b):
                    w('<line x1="%.1f" y1="%.2f" x2="%.1f" y2="%.2f" '
                      'stroke="#000" stroke-width="0.45"/>'
                      % (cx3 + D / 2 + 4, Y3(zz), xd + 8, Y3(zz)))
            for a, b, label in ((zmin, zg0, snap(zg0 - zmin)),
                                (zg0, zg1, snap(zg1 - zg0)),
                                (zg1, zmax, snap(zmax - zg1))):
                if b - a < 0.2:
                    continue
                w('<text x="%.1f" y="%.2f" font-size="12" fill="#000" '
                  'text-anchor="middle" transform="rotate(-90 %.1f %.2f)">%s</text>'
                  % (xd - 6, 0.5 * (Y3(a) + Y3(b)), xd - 6,
                     0.5 * (Y3(a) + Y3(b)), label))

    # ---------------- 横向全剖视图（按剖切位置逐张：B-B、C-C…）
    secs = []
    for letter, zz in zip(cut_letters, cut_zs):
        faces = cross_section(step_path, zz)
        if faces:
            secs.append((letter, zz, faces))
    if secs:
        rr_sec = 86.0 if len(secs) <= 2 else 70.0
        gap_sec = 2 * rr_sec + 56
        x_start = 1450.0 - rr_sec - (len(secs) - 1) * gap_sec
        r_sec_max = max(max(math.hypot(x, y) for x, y in loop)
                        for _, _, fs in secs for loop, _ in fs)
        k = rr_sec / max(r_sec_max, 1e-6)
        for i, (letter, zz, fs) in enumerate(secs):
            cxs = x_start + i * gap_sec
            cys = cy4

            def draw_loop(w_, lp, fill, sw=1.4):
                dd = 'M ' + ' L '.join(
                    '%.2f,%.2f' % (cxs + x * k, cys + y * k)
                    for x, y in lp) + ' Z'
                w_('<path d="%s" fill="%s" stroke="#000" stroke-width="%.1f"/>'
                   % (dd, fill, sw))

            r_o_mm = 0.0
            for outer, inners in fs:
                r_o_mm = max(r_o_mm,
                             max(math.hypot(x, y) for x, y in outer))
                draw_loop(w, outer, 'url(#h45d)')
                for lp in inners:
                    draw_loop(w, lp, '#fff')
            r_o = r_o_mm * k
            for dx1, dy1, dx2, dy2 in ((-rr_sec - 16, 0, rr_sec + 16, 0),
                                       (0, -rr_sec - 16, 0, rr_sec + 16)):
                w('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="#000" '
                  'stroke-width="0.7" stroke-dasharray="12,3,2,3"/>'
                  % (cxs + dx1, cys + dy1, cxs + dx2, cys + dy2))
            w('<text x="%.1f" y="%.1f" font-size="15" fill="#000" '
              'text-anchor="middle">%s-%s 剖视图</text>'
              % (cxs, cys + rr_sec + 78, letter, letter))
            dim_h(w, cxs - r_o, cxs + r_o, cys - rr_sec - 24, 2 * r_o_mm,
                  above=True)
            # 内孔（同心近圆环）直径
            inner_d = None
            for _, inners in fs:
                for lp in inners:
                    rad = [math.hypot(x, y) for x, y in lp]
                    r_lo, r_hi = min(rad), max(rad)
                    ccx = sum(x for x, y in lp) / len(lp)
                    ccy = sum(y for x, y in lp) / len(lp)
                    if (math.hypot(ccx, ccy) < 0.15 * max(r_o_mm, 1e-6)
                            and r_hi - r_lo < 0.08 * max(r_hi, 1e-6)):
                        inner_d = 2 * r_lo
                        break
                if inner_d:
                    break
            if inner_d is None:
                # 单环截面（径向孔把圆环切成 C 形时）按内弧推定内径
                for outer, inners in fs:
                    if inners:
                        continue
                    rad = [math.hypot(x, y) for x, y in outer]
                    r_lo, r_hi = min(rad), max(rad)
                    if r_hi - r_lo > 0.5:
                        band = r_lo + 0.05 * (r_hi - r_lo)
                        frac = sum(1 for q in rad if q <= band) / float(len(rad))
                        if frac >= 0.08:
                            inner_d = 2 * r_lo
                            break
            if inner_d:
                dim_h(w, cxs - 0.5 * inner_d * k, cxs + 0.5 * inner_d * k,
                      cys + rr_sec + 24, inner_d, above=False)
            # 切到径向孔时，孔宽引注
            for h in holes:
                try:
                    ang = float(h.get('angle_deg') or 0.0)
                    off = float(h.get('center_offset') or 0.0)
                    hdia = float(h.get('dia') or 0.0)
                except (TypeError, ValueError):
                    continue
                zh = (zmax + off) if h.get('z_ref') == 'right_face' \
                    else (zmin + off)
                if abs(zh - zz) > 0.6 or hdia <= 0:
                    continue
                ca, sa = math.cos(math.radians(ang)), math.sin(math.radians(ang))
                tx_, ty_ = cxs + ca * r_o, cys - sa * r_o
                lx_ = cxs + ca * 0.55 * rr_sec
                ly_ = cys - rr_sec - 34
                w('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="#000" '
                  'stroke-width="0.55" marker-end="url(#ar)"/>'
                  % (lx_, ly_, tx_, ty_))
                w('<text x="%.2f" y="%.2f" font-size="12" fill="#000">φ%s</text>'
                  % (lx_ + 2, ly_ - 6, fmt(hdia)))
                break

    # ---------------- 标题栏（右下角）
    bw, bh = 430, 76
    bx, by = W - bw - 30, Hc - bh - 30
    w('<rect x="%d" y="%d" width="%d" height="%d" fill="#fff" stroke="#000" '
      'stroke-width="1.6"/>' % (bx, by, bw, bh))
    w('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#000" '
      'stroke-width="0.7"/>' % (bx, by + 38, bx + bw, by + 38))
    w('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#000" stroke-width="0.7"/>'
      % (bx + 200, by, bx + 200, by + bh))
    cn = part_label.split('_')[0]

    def cell(x, y, label, value, size=13):
        w('<text x="%d" y="%d" font-size="11" fill="#555">%s</text>'
          % (x, y, esc(label)))
        w('<text x="%d" y="%d" font-size="%d" fill="#000">%s</text>'
          % (x + 46, y, size, esc(value)))

    cell(bx + 12, by + 25, '图名', cn, 14)
    cell(bx + 214, by + 25, '图号', '01')
    cell(bx + 12, by + 63, '单位', 'mm')
    cell(bx + 214, by + 63, '工序号', '%s %s' % (op_no, op_name))

    w('</svg>')
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('\n'.join(o))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('part')
    ap.add_argument('--run', required=True)
    ap.add_argument('--out', default=None)
    args = ap.parse_args()

    run_dir = args.run if os.path.isabs(args.run) else os.path.join(ROOT, args.run)
    replay = os.path.join(run_dir, 'replay')
    ops_json = os.path.join(run_dir, '%s.operations.json' % args.part)
    out_dir = args.out or os.path.join(ROOT, 'out', 'drawings', args.part)

    ops = {}
    if os.path.isfile(ops_json):
        with open(ops_json, encoding='utf-8') as fh:
            for op in json.load(fh).get('ops') or []:
                ops[str(op.get('no'))] = op

    steps = {}
    for p in glob.glob(os.path.join(replay, 'op_*.step')):
        steps[os.path.basename(p)[3:-5]] = p
    if not steps:
        print('没有 op_*.step：%s' % replay)
        return 1

    made = 0
    for no in sorted(steps, key=lambda s: int(s) if s.isdigit() else 0):
        op = ops.get(no) or {}
        ok = build_drawing(no, op.get('name') or '', steps[no],
                           op.get('actions') or [], args.part,
                           os.path.join(out_dir, 'op_%s.svg' % no))
        if ok:
            made += 1
            print('写出 %s' % os.path.relpath(
                os.path.join(out_dir, 'op_%s.svg' % no), ROOT))
    print('共 %d 张' % made)
    return 0


if __name__ == '__main__':
    sys.exit(main())
