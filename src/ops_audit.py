# -*- coding: utf-8 -*-
"""operations.json 的零依赖审计：结构、工序对齐、文本出处。

放在 geokernel/replay 之外，是因为 agent 跑在 .venv（没有 FreeCAD），
而重演跑在 FreeCAD 的 python.exe；两边必须用同一份契约检查，不能让
「agent 说通过、重演说不通过」。

只查 JSON 与原文，不读 STEP、不造几何。
"""
import re

TOL_MM = 0.1   # 与 geokernel.TOL_MM 一致；本模块不依赖 FreeCAD

# 每种动作的必填字段（与 operations.schema.json 的字段表一致；schema 不写
# oneOf，所以按 type 的必填项在这里查）。
REQUIRED = {
    'turn_outer': ('dia', 'z_ref', 'from', 'to'),
    'turn_taper': ('dia_start', 'dia_end', 'z_ref', 'from', 'to'),
    'turn_arc': ('dia_start', 'dia_end', 'radius', 'z_ref', 'from', 'to'),
    'fillet_outer': ('dia', 'shoulder_dia', 'radius', 'z_ref'),
    'turn_eccentric': ('dia', 'offset_y', 'z_ref', 'from', 'to'),
    'mill_hex': ('across_flats', 'z_ref', 'from', 'to'),
    'mill_flats': ('across_flats', 'z_ref', 'from', 'to'),
    'mill_keyway': ('dia', 'depth', 'width', 'z_ref', 'from', 'to'),
    'hob_gear': ('module', 'teeth', 'pressure_angle_deg', 'tip_dia',
                 'root_dia', 'z_ref', 'from', 'to'),
    'face_end': ('side', 'target_length'),
    'drill': ('dia',),
    'bore': ('dia',),
    'groove_inner': ('dia', 'bore_dia', 'width', 'z_ref', 'center_offset'),
    'chamfer_outer': ('dia', 'c', 'z_ref'),
    'chamfer_inner': ('dia', 'c', 'z_ref'),
    'countersink': ('dia', 'dia_max', 'angle_deg', 'z_ref'),
    'radial_hole': ('dia', 'depth', 'z_ref', 'center_offset'),
}

# 标为 source=text 时，必须能在原文里找到的「主参数」。from/to 是相对端面的
# 偏置（由文本长度推出），不在此列；bore_dia 之类也常由文本推算。
PRIMARY = {
    'turn_outer': ('dia',),
    'turn_taper': ('dia_start', 'dia_end'),
    'turn_arc': ('dia_start', 'dia_end', 'radius'),
    'fillet_outer': ('radius',),
    'turn_eccentric': ('dia', 'offset_y'),
    'mill_hex': ('across_flats',),
    'mill_flats': ('across_flats',),
    'mill_keyway': ('dia', 'depth', 'width'),
    'hob_gear': ('module', 'teeth', 'tip_dia', 'root_dia'),
    'face_end': ('target_length',),
    'drill': ('dia',),
    'bore': ('dia',),
    'groove_inner': ('dia', 'width'),
    'chamfer_outer': ('dia', 'c'),
    'chamfer_inner': ('dia', 'c'),
    'countersink': ('dia', 'dia_max', 'angle_deg'),
    'radial_hole': ('dia', 'depth'),
}


# 动作词表之外的做法。2026-11-07 起词表补了平面铣削（铣六方 / 铣两扁 /
# 铣键槽）与偏心车削，原文里的「铣」不再自动判超出范围；这里只留确实没有
# 动作能表达的成形工艺。原文里出现这些动词，就说明本序要做的事不在词表里：
# 只登记、不生成动作，整件判 out_of_scope —— 「没覆盖」必须是显式结论，
# 不能伪装成一次生成（此前的错法是拿 turn_outer 把整段车小来「近似」铣，
# 输出轴 run3 的键槽被车成一圈台阶，末态少 13 万 mm3）。
UNSUPPORTED_VERBS = (
    ('插齿', '插齿（齿轮成形）'),
    ('磨齿', '磨齿（齿面精加工）'),
    ('拉削', '拉削（花键 / 键槽成形）'),
    ('电火花', '电火花加工'),
)


def unsupported_reason(text):
    """本序原文含动作词表之外的动词时返回说明，否则 None。

    只认词，不认上下文：把「本序已铣好」这类引用误判成超出范围，是保守的
    失败方式（少做一件，不会做错一件）；漏判后让模型自由发挥才是危险的。
    """
    for verb, what in UNSUPPORTED_VERBS:
        if verb in (text or ''):
            return ('原文含「%s」，对应%s，不在词表的动作里；本序不生成动作，'
                    '本件判 out_of_scope（记录为未覆盖，不冒充已重演）'
                    % (verb, what))
    return None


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
        # unsupported 是「本序落在动作词表之外」的显式声明，不是可以随手
        # 挂的空动作：既然没生成动作，实体就不动，kind 必须是 neutral，
        # 且必须写明理由；理由不能单独出现（那是无标记的声明）。
        if 'unsupported' in op and not isinstance(op['unsupported'], bool):
            errors.append('工序 %s：unsupported 必须是布尔值' % no)
        if op.get('unsupported'):
            if actions:
                errors.append('工序 %s 标了 unsupported，不应有 actions' % no)
            if kind != 'neutral':
                errors.append('工序 %s 标了 unsupported，kind 必须是 neutral'
                              '（本序不改变实体）' % no)
            if not op.get('unsupported_reason'):
                errors.append('工序 %s 标了 unsupported，必须写 '
                              'unsupported_reason' % no)
        elif op.get('unsupported_reason'):
            errors.append('工序 %s 写了 unsupported_reason 但没标 '
                          'unsupported=true' % no)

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
            if (typ in ('chamfer_outer', 'chamfer_inner', 'countersink')
                    and act.get('z_ref') == 'absolute'):
                errors.append('%s：倒角 / 坡口必须用端面引用，不能写绝对 z'
                              % where)
            if typ in ('turn_taper', 'turn_arc'):
                try:
                    d1 = float(act.get('dia_start'))
                    d2 = float(act.get('dia_end'))
                except (TypeError, ValueError):
                    d1 = d2 = None
                if d1 is not None and abs(d1 - d2) <= TOL_MM:
                    errors.append('%s：两端直径相同（φ%.3f），应改用 turn_outer'
                                  % (where, d1))
            if typ == 'turn_arc':
                try:
                    r = float(act.get('radius'))
                except (TypeError, ValueError):
                    r = None
                if r is not None and r <= 0:
                    errors.append('%s：圆弧半径必须 > 0，实际 %r' % (where, r))
    return errors


def check_zref_signs(operations):
    """端面相对坐标的符号：left_face 向材料内为正，right_face 向材料内为负。

    倒头之后模型最容易把「左端 / 右端」和当前实体的 ZMin / ZMax 混起来，写出
    `left_face, from=0, to=-15` 这种整段在端面外侧的范围。重演要到布尔运算才
    报「不相交」，反馈太晚；这里先按符号拦下。
    """
    errors = []
    for op in operations.get('ops', []):
        for k, act in enumerate(op.get('actions') or [], 1):
            if act.get('type') not in SPAN_ACTIONS:
                continue
            ref = act.get('z_ref')
            try:
                a = float(act.get('from'))
                b = float(act.get('to'))
            except (TypeError, ValueError):
                continue
            if ref == 'left_face':
                bad = a <= TOL_MM and b <= TOL_MM
            elif ref == 'right_face':
                bad = a >= -TOL_MM and b >= -TOL_MM
            else:
                continue
            if not bad:
                continue
            errors.append(
                '工序 %s 动作 %d（%s）：z_ref=%s 但 from=%.3f, to=%.3f 全在'
                '端面外侧。left_face 的偏移向材料内为**正**、right_face 向材料内'
                '为**负**；倒头后按当前自由端重选 z_ref，不要沿用手册里的'
                '「左端 / 右端」字样'
                % (op.get('no'), k, act.get('type'), ref, a, b))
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
            # out_of_scope 工序的动作没生成，实体不动，kind 只能写 neutral；
            # plan 里它是 removal（原文确实要去除材料）。两者都对，不比较。
            if key == 'kind' and a.get('unsupported'):
                continue
            if p.get(key) != a.get(key):
                errors.append('工序 %s 的 %s 不一致：plan=%r operations=%r'
                              % (p.get('no'), key, p.get(key), a.get(key)))
    return errors


def check_text_alignment(operations, lines):
    """盲解析用：工序号 / 名称只能按原文行对齐，不读 exp/plans。

    原文行的版式见 src/write_plan.py：前 4 字符是左对齐工序号，紧接工序名，
    再用空格补齐到内容列。工序名是中文、不含空格，取第 5 字符起的第一个词即可。
    这里只查原文里确实有的信息；kind 是标注答案，盲解析不拿它做反馈。
    """
    ops = operations.get('ops', [])
    errors = []
    if len(ops) != len(lines):
        errors.append('工序条数不一致：原文 %d 行，operations %d'
                      % (len(lines), len(ops)))
    for i, (line, op) in enumerate(zip(lines, ops), 1):
        body = line.rstrip('\r\n')
        no = body[:4].strip()
        rest = body[4:].strip()
        name = rest.split()[0] if rest else ''
        if op.get('no') != no:
            errors.append('第 %d 条工序号不一致：原文 %r operations %r'
                          % (i, no, op.get('no')))
        if op.get('name') != name:
            errors.append('第 %d 条工序名不一致：原文 %r operations %r'
                          % (i, name, op.get('name')))
    return errors


def check_unsupported_ops(operations, lines):
    """out_of_scope 声明的双向核对（A 方案，2026-11-07）。

    1) 原文里有词表外动词的工序，必须标 unsupported——否则重演会去执行一条
       模型硬编的动作（输出轴 run3：键槽被 turn_outer 车成一圈台阶），错得
       沉默，末态只差一个「体积不对」；
    2) 标了 unsupported 的工序，原文必须真有那个动词——否则这是个后门：把
       每一道做不出来的工序都标成「超出范围」，件件 out_of_scope，就再也没
       人查了。
    """
    ops = operations.get('ops', [])
    errors = []
    if len(ops) != len(lines):
        return errors      # 条数不一致由 check_text_alignment 报
    for i, (line, op) in enumerate(zip(lines, ops), 1):
        reason = unsupported_reason(_op_body(line))
        if reason and not op.get('unsupported'):
            errors.append(
                '工序 %s（原文第 %d 行）含动作词表外的动词，但没标 '
                'unsupported：不要用 turn_outer 硬逼近铣削，应写 '
                '{"kind":"neutral","actions":[],"unsupported":true,'
                '"unsupported_reason":"..."}，整件按 out_of_scope 判'
                % (op.get('no'), i))
        elif op.get('unsupported') and not reason:
            errors.append(
                '工序 %s 标了 unsupported，但原文没有词表外动词：这个标记只能'
                '用于真正超出动作词表的工序，不能用来跳过难做的工序'
                % op.get('no'))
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


def check_relative_positions(operations, text):
    """文本要求「孔与槽相对位置 / 同轴」时，两者的轴向坐标必须一致。

    典型写法：「钻 φ5 油孔，孔轴线距某端面 17mm。注意孔与润滑槽的相对位置。」
    孔位给了数、槽位没给数；槽中心必须取同一个数，不能按当前长度中点自行居中。
    多个槽时，每个孔至少要和一个槽同轴，不要求所有槽都同轴。
    """
    if not ('槽' in text and '孔' in text):
        return []
    if not any(word in text for word in ('相对位置', '同轴', '对齐')):
        return []
    grooves, holes = [], []
    for op in operations.get('ops', []):
        for k, act in enumerate(op.get('actions', []), 1):
            if act.get('source') == 'pending':
                continue
            if act.get('type') == 'groove_inner':
                grooves.append((op.get('no'), k, act))
            elif act.get('type') == 'radial_hole':
                holes.append((op.get('no'), k, act))
    if not grooves or not holes:
        return []

    errors = []
    for hno, hk, hole in holes:
        ho = hole.get('center_offset')
        hz = hole.get('z_ref')
        if not isinstance(ho, (int, float)):
            continue
        same_ref = [g for g in grooves if g[2].get('z_ref') == hz]
        if not same_ref:
            errors.append(
                '工序 %s 径向孔用 z_ref=%r，但内槽用 %r：文本要求孔与槽'
                '相对位置，两者必须用同一端面引用'
                % (hno, hz, sorted({g[2].get('z_ref') for g in grooves})))
            continue
        offsets = [g[2].get('center_offset') for g in same_ref]
        if any(isinstance(go, (int, float))
               and abs(float(go) - float(ho)) <= TOL_MM for go in offsets):
            continue
        gno = same_ref[0][0]
        errors.append(
            '工序 %s 径向孔 center_offset=%.3f 与工序 %s 内槽 '
            'center_offset=%s 不一致：文本要求孔与槽相对位置，'
            '槽中心必须取孔位的同一轴向坐标'
            % (hno, float(ho), gno,
               ', '.join('%.3f' % float(o) for o in offsets
                         if isinstance(o, (int, float)))))
    return errors


def _flat_actions(operations):
    """把所有工序的动作摊平成 (工序下标, 动作下标, 工序号, 动作) 序列。"""
    out = []
    for oi, op in enumerate(operations.get('ops', [])):
        for ai, act in enumerate(op.get('actions') or []):
            out.append((oi, ai, op.get('no'), act))
    return out


# 带 z_ref + from/to 轴向跨度的动作。端面相对坐标的符号规则对它们都一样。
SPAN_ACTIONS = ('turn_outer', 'turn_taper', 'turn_arc', 'turn_eccentric',
                'mill_hex', 'mill_flats', 'mill_keyway')
SIDES = {'left_face': '-Z', 'right_face': '+Z'}
SIDE_NAMES = {'-Z': '左端(-Z)', '+Z': '右端(+Z)'}


def _same_dia(a, b):
    """两个直径是否同一条缘；字段缺失或非数值时交给 schema/结构检查。"""
    if a is None or b is None:
        return True
    try:
        return abs(float(a) - float(b)) <= TOL_MM
    except (TypeError, ValueError):
        return True


def _later_faces(flat, k, side):
    """k 之后所有「会真正车该端面」的 face_end 下标。"""
    return [j for j in range(k + 1, len(flat))
            if flat[j][3].get('type') == 'face_end'
            and flat[j][3].get('side') == side
            and flat[j][3].get('source') != 'pending'
            and flat[j][3].get('target_length') is not None]


def _is_boss_turn(act):
    """turn_outer 是否像工艺凸台：短、从端面起、向材料内。"""
    if act.get('type') != 'turn_outer':
        return False
    try:
        a = float(act.get('from'))
        b = float(act.get('to'))
    except (TypeError, ValueError):
        return False
    if abs(b - a) > 30.0:
        return False
    z = act.get('z_ref')
    if z == 'right_face':
        return abs(b) <= TOL_MM and a < -TOL_MM
    if z == 'left_face':
        return abs(a) <= TOL_MM and b > TOL_MM
    return False


def _length_before(flat, k):
    """k 之前最后一次 face_end 的目标总长；没有则 None。"""
    cur = None
    for j in range(k):
        a = flat[j][3]
        if a.get('type') != 'face_end':
            continue
        tl = a.get('target_length')
        if isinstance(tl, (int, float)) and not isinstance(tl, bool):
            cur = float(tl)
    return cur


def _boss_chamfer(flat, k, op, act):
    """倒角是否倒在一个「之后会被整段切掉」的工艺凸台上。

    判据：同一序有同直径、从端面起、长度 <= 30 的 turn_outer；且该端面之后
    还有 face_end，累计去除量不小于凸台长度（凸台连同倒角一起被切走）。
    只按「同序有更大外圆」会把工序 4 那种主外圆在上一序车好的凸台漏掉。
    """
    dia = act.get('dia')
    side = SIDES.get(act.get('z_ref'))
    turns = [a for a in (op.get('actions') or [])
             if a.get('type') == 'turn_outer']
    boss = None
    for a in turns:
        if (_is_boss_turn(a) and _same_dia(dia, a.get('dia'))
                and a.get('z_ref') == act.get('z_ref')):
            boss = a
            break
    if boss is None:
        return False
    length = abs(float(boss['to']) - float(boss['from']))
    # 先要求本端之后真的还有一次 face_end：没有同端车端面，就不存在「凸台
    # 连同倒角一起被切掉」。run34 工序 4 的 φ20 主外圆从右端面起 10mm，
    # 被判成凸台，正是因为旧逻辑在 cur is None 时跳过了这一步。
    later = []
    for j in range(k + 1, len(flat)):
        a = flat[j][3]
        if (a.get('type') == 'face_end' and a.get('side') == side
                and a.get('source') != 'pending'):
            tl = a.get('target_length')
            if isinstance(tl, (int, float)) and not isinstance(tl, bool):
                later.append(float(tl))
    if not later:
        return False
    cur = _length_before(flat, k)
    if cur is None:
        # 这一序之前还没写过 face_end（如工序 3 之前）：退回「同序还有更大的
        # 主外圆」判据；只用于缺初始长度、但本端后续确实要车端面的情形。
        return any(isinstance(a.get('dia'), (int, float))
                   and not isinstance(a.get('dia'), bool)
                   and isinstance(dia, (int, float))
                   and float(a['dia']) > float(dia) + TOL_MM for a in turns)
    return cur - min(later) >= length - TOL_MM


def _chamfer_depth(act):
    """倒角缘离所引端面的距离（向材料内为正，mm）。

    chamfer_outer/chamfer_inner 的 `at` 是绝对 z 偏置（不是相对端面签名的
    正负）：left_face 向材料内是 +z，right_face 向材料内是 -z。没写 at 就是
    倒在该端面上，深度 0。
    """
    side = SIDES.get(act.get('z_ref'))
    at = act.get('at')
    if side is None or not isinstance(at, (int, float)) or isinstance(at, bool):
        return 0.0
    return float(at) if side == '-Z' else -float(at)


def _later_face_removal(flat, k, side, stock_len=None):
    """k 之后该端被 face_end 累计车掉的长度；推不出时返回 None。

    只靠 target_length 相邻差：第一个 face_end 的去除量 = 它之前的
    target_length - 它自己的。k 之前没有 face_end 时，用毛坯总长当起点
    （连杆螺钉的方案把 2.5 端面余量留到工序 14/15 才去，工序 13 的倒角
    之前没有任何 face_end，否则这里的「无法确定」会误报）。
    """
    prev = _length_before(flat, k)
    if prev is None and stock_len is not None:
        prev = float(stock_len)
    total = 0.0
    for j in range(k + 1, len(flat)):
        a = flat[j][3]
        if a.get('type') != 'face_end' or a.get('source') == 'pending':
            continue
        tl = a.get('target_length')
        if not isinstance(tl, (int, float)) or isinstance(tl, bool):
            continue
        if prev is None:
            return None
        # 另一端车端面也会缩短总长，先更新 prev；只有本端的那次才计入
        # 本端向材料内的累计去除量。
        cut = max(prev - float(tl), 0.0)
        if a.get('side') == side:
            total += cut
        prev = float(tl)
    return total


def _end_dia_from_action(act, side):
    """本动作在该端面上留下的外径；不覆盖端面或不是外圆车削时返回 None。"""
    typ = act.get('type')
    if act.get('allow_empty'):
        return None
    if typ == 'turn_outer':
        dia = act.get('dia')
        if not isinstance(dia, (int, float)) or isinstance(dia, bool):
            return None
        try:
            a, b = float(act.get('from')), float(act.get('to'))
        except (TypeError, ValueError):
            return None
        if act.get('z_ref') == 'left_face' and abs(a) <= TOL_MM:
            return float(dia)
        if act.get('z_ref') == 'right_face' and abs(b) <= TOL_MM:
            return float(dia)
        return None
    if typ == 'turn_taper':
        try:
            a, b = float(act.get('from')), float(act.get('to'))
        except (TypeError, ValueError):
            return None
        if act.get('z_ref') == 'left_face' and abs(a) <= TOL_MM:
            v = act.get('dia_start')
        elif act.get('z_ref') == 'right_face' and abs(b) <= TOL_MM:
            v = act.get('dia_end')
        else:
            return None
        return float(v) if isinstance(v, (int, float)) else None
    if typ == 'turn_arc':
        # 圆弧过渡只有一端可能落在端面上（过渡段本身通常不贴端面）；
        # 落在端面时，端面处留下的是该端的直径。
        try:
            a, b = float(act.get('from')), float(act.get('to'))
        except (TypeError, ValueError):
            return None
        if act.get('z_ref') == 'left_face' and abs(min(a, b)) <= TOL_MM:
            v = act.get('dia_start') if a <= b else act.get('dia_end')
        elif act.get('z_ref') == 'right_face' and abs(max(a, b)) <= TOL_MM:
            v = act.get('dia_end') if b >= a else act.get('dia_start')
        else:
            return None
        return float(v) if isinstance(v, (int, float)) else None
    return None


def check_chamfer_end_diameter(operations):
    """倒角直径必须等于本序最后一条覆盖该端面的车削留下的外径。

    run34 工序 5：左端先车 φ18（0..3.5），随后又车 φ15 平头（0..1.5），
    端面处实际是 φ15，却仍加了一条 chamfer_outer φ18；静态检查看不出来，
    试跑才报「外倒角 φ18 与端面处当前外径 φ15 不符」。这条检查把它前移。
    """
    errors = []
    for op in operations.get('ops', []):
        acts = op.get('actions') or []
        latest = {'-Z': None, '+Z': None}
        for k, act in enumerate(acts):
            typ = act.get('type')
            side = (act.get('side') if typ == 'face_end'
                    else SIDES.get(act.get('z_ref')))
            if typ == 'face_end' and side:
                # 本端重新车了端面：此前覆盖端面的车削已经被切掉，端面处
                # 直径要由这之后的动作重新确定；没有就跳过。
                latest[side] = None
                continue
            if typ in ('turn_outer', 'turn_taper', 'turn_arc'):
                dia = _end_dia_from_action(act, side)
                if dia is not None:
                    latest[side] = dia
                continue
            if typ != 'chamfer_outer' or side is None:
                continue
            # 只查倒在端面上的倒角：端面处的车削决定这条缘的外径。写在
            # at≠0 处的是内部台阶缘（如凸台根部的 φ45 端面），那里的直径
            # 由该 z 的外圆决定，静态看不出，交给重演的几何比对。
            if _chamfer_depth(act) > TOL_MM:
                continue
            dia = act.get('dia')
            end_dia = latest[side]
            if (end_dia is None or not isinstance(dia, (int, float))
                    or isinstance(dia, bool)):
                continue
            if abs(float(dia) - end_dia) <= TOL_MM:
                continue
            errors.append(
                '工序 %s 动作 %d：chamfer_outer φ%.3f 写在%s，但本序最后一条'
                '覆盖该端面的车削把端面处外径做成 φ%.3f；倒角必须与本端实际'
                '外径同径（先车到 φ%.3f 再倒，或不要倒这条缘）。如果这条倒角'
                '其实在内部台阶缘（如 φ34.5 段与 φ30 的交界）而不是零件端面，'
                '就补上 "at": <该台阶相对 z_ref 的轴向位置>，静态检查按台阶缘的'
                '几何去比对（连杆螺钉 run12 工序 11 两条 φ34.5 倒角都漏了 at，'
                '被当成端面倒角打回）'
                % (op.get('no'), k + 1, float(dia),
                   '左端' if side == '-Z' else '右端', end_dia, float(dia)))
    return errors


def check_chamfer_order(operations, stock_len=None):
    """倒角排在本端最后一次 face_end 之前：端面车削会把倒角整条切掉。

    这是重演查不出来的错：先 chamfer 再 face_end，两个动作本身都合法、布尔也都
    有交，但车端面把刚倒的角连余量一起车走了，末态少一条倒角，体积差正好是
    一个倒角。同一序和后续序都算——只要本序之后还要车同一端面，就必须等那次
    face_end 之后（或同序先 face_end）再倒。
    若最后一次 face_end 之后又重新倒过同一条缘（同类型、同端、同直径），不算错。
    凸台上的倒角随凸台切除，成品没有；按 R19 不应建模，单独报出来。
    """
    flat = _flat_actions(operations)
    errors = []
    for k, (_, ai, ono, act) in enumerate(flat):
        if act.get('type') not in ('chamfer_outer', 'chamfer_inner'):
            continue
        side = SIDES.get(act.get('z_ref'))
        if side is None:
            continue
        op = operations['ops'][flat[k][0]]
        if _boss_chamfer(flat, k, op, act):
            errors.append(
                '工序 %s 动作 %d：φ%.3f 是同一序的工艺凸台（短、从端面起，'
                '小于同序主外圆），凸台上的倒角会随凸台切除，成品上没有，'
                '按 R19 不建模；只倒最终外圆缘'
                % (ono, ai + 1, float(act.get('dia'))))
            continue
        faces = _later_faces(flat, k, side)
        if not faces:
            continue
        last_face = faces[-1]
        dia = act.get('dia')
        redone = any(
            a.get('type') == act.get('type')
            and a.get('z_ref') == act.get('z_ref')
            and _same_dia(dia, a.get('dia'))
            for _, _, _, a in flat[last_face + 1:])
        if redone:
            continue
        # 倒角写在离端面 depth 的内部台阶上（工艺凸台根部之类）：只有后续
        # 累计车掉的长度越过 depth，这条缘才会被整条切走；没越过就与端面
        # 车削无关。取不到累计去除量时按原来的保守方式报。
        depth = _chamfer_depth(act)
        if depth > TOL_MM:
            removal = _later_face_removal(flat, k, side, stock_len)
            if removal is not None and depth >= removal - TOL_MM:
                continue
        fno, fai = flat[last_face][2], flat[last_face][1] + 1
        errors.append(
            '工序 %s 动作 %d（%s）先倒了%s，但后续工序 %s 动作 %d 的 face_end '
            '还要车该端面%s，之后没有重新倒这条缘：车端面会把倒角整条切掉，'
            '末态少一条倒角而重演不会报错。把这条倒角放到那次 face_end 之后'
            '（先车端面到成品位置，再倒角）'
            % (ono, ai + 1, act.get('type'), SIDE_NAMES[side], fno, fai,
               ('（该缘在端面内 %.3f 处，车端面累计去除 %s）'
                % (depth, '%.3f' % removal if removal is not None
                   else '无法确定'))
               if depth > TOL_MM else ''))
    return errors


def check_features_after_facing(operations):
    """内槽 / 径向孔以端面为基准时，该端面后续不能再车。

    特征位置写成「距某端面 X」，就锚定在当时的端面上。后续序若还有同一端的
    face_end，端面会再移动一个余量，特征跟着偏；重演只按 JSON 执行，不会报错，
    只有末态比对才看得出（截面/圆柱位置整体偏移）。补偿余量虽然可行，但静态
    查不出补偿得对不对，所以统一要求：特征放到该端面最后一次车削之后。
    """
    flat = _flat_actions(operations)
    errors = []
    for k, (_, ai, ono, act) in enumerate(flat):
        if act.get('type') not in ('groove_inner', 'radial_hole'):
            continue
        side = SIDES.get(act.get('z_ref'))
        if side is None:
            continue
        faces = _later_faces(flat, k, side)
        if not faces:
            continue
        j = faces[0]
        fno, fai, face = flat[j][2], flat[j][1] + 1, flat[j][3]
        tl = face.get('target_length')
        tl_txt = ('%.3f' % tl if isinstance(tl, (int, float))
                  and not isinstance(tl, bool) else repr(tl))
        errors.append(
            '工序 %s 动作 %d（%s）以%s为基准，但后续工序 %s 动作 %d 的 '
            'face_end 还要车该端面（目标总长 %s）：端面会再移动，特征位置'
            '跟着偏，重演不会报错。把这条动作放到最后一次车该端面之后，或先在'
            '本序之前把该端面车到成品位置'
            % (ono, ai + 1, act.get('type'), SIDE_NAMES[side], fno, fai,
               tl_txt))
    return errors


GROOVE_WORDS = ('切槽', '车槽', '拉深', '润滑槽', '油槽', '内槽', '外圆槽',
                '退刀槽')


def _line_text(line):
    """原文行去掉前 4 字符工序号后的内容（含工序名）。"""
    return line.rstrip('\r\n')[4:].strip()


def _op_body(line):
    """原文行去掉工序号与工序名，只留内容——与 parse_text_ops 的 text 一致。

    unsupported 的触发判定必须与 harness 逐序生成时看的字符串完全相同，
    否则「harness 触发、检查不认」或反过来，会互相打脸。
    """
    parts = _line_text(line).split(None, 1)
    return parts[1] if len(parts) > 1 else ''


def _wants_groove(line):
    """原文这一序是否明确要求**切**槽；键槽是铣削特征，不算。

    只提到槽还不够：铜套工序 6 写「钻 φ5 油孔……注意孔与润滑槽的相对位置」，
    这是引用了前面已切好的槽，不是在本序切槽。要求槽词附近有加工动词。
    """
    body = _line_text(line).replace('键槽', '')
    if not any(word in body for word in GROOVE_WORDS):
        return False
    # 加工动词必须与槽词相邻（≤12 字），不能整行共现：活塞杆工序 12 的
    # 「φ36 退刀槽与六方段之间由长 10mm 的锥面过渡」只是几何描述，真正
    # 切槽在工序 17「切槽 7mm × φ36」；整行有「车」就报会把参照链打回。
    for m in re.finditer('|'.join(GROOVE_WORDS), body):
        head = body[max(0, m.start() - 12):m.start()]
        if any(v in head for v in ('切', '拉', '加工', '开')):
            return True
    return False


def _is_isolated_outer_groove(act, siblings=None):
    """turn_outer 是否像一条外圆槽：窄、两端都不在端面上。

    外圆槽在 JSON 里只能用 turn_outer 表达（没有 groove_outer），所以不能只看
    动作类型。整段外圆从 -L..0、台阶从 0..x 都有一端落在端面上；槽是中间一段
    两端都离端面有距离的窄环。

    `siblings` 用于排除「多刀粗车」：同一序先车 φ24、再向外车 φ33 时，φ33 段
    两端也不在端面上，但它是更大的台阶，不是槽。给了 siblings 就要求这段窄环
    被同序一条更大直径的外圆**包住**（范围包含它），才按槽处理；不传 siblings
    则保持纯几何判断（`check_groove_on_boss` 需要这个宽松口径）。
    """
    # allow_empty 的窄环也算「槽在这里」：它只是空刀（前序已把槽开出来），
    # 位置仍然在原文点名的这一序（活塞杆工序 17 的 φ36 槽）。
    if act.get('type') != 'turn_outer':
        return False
    try:
        a = float(act.get('from'))
        b = float(act.get('to'))
        dia = float(act.get('dia'))
    except (TypeError, ValueError):
        return False
    width = abs(b - a)
    # 外圆退刀槽通常只有 1–3mm；数据集里最宽的槽是 7mm（活塞杆）。
    # 8mm 及以上的中间段更可能是台阶/轴颈，不能仅凭「两端都不在端面上」
    # 就当成被挪走的槽。run58 定位销轴 op5 把 φ18 轴颈拆成 -13..-5（正好
    # 8mm，两端都没贴端面），旧阈值写成 >8.0 把它误判成槽，并连带让
    # op5~op9 因前缀错误始终不收敛——边界要按注释的本意取 >=8。
    if width < TOL_MM or width >= 8.0 - TOL_MM:
        return False
    z = act.get('z_ref')
    if z == 'right_face':
        if not (a < -TOL_MM and b < -TOL_MM):
            return False
    elif z == 'left_face':
        if not (a > TOL_MM and b > TOL_MM):
            return False
    else:
        return False
    if siblings is None:
        return True
    lo, hi = min(a, b), max(a, b)
    for other in siblings:
        if other is act or other.get('type') != 'turn_outer':
            continue
        if other.get('z_ref') != z:
            continue
        try:
            oa = float(other.get('from'))
            ob = float(other.get('to'))
            od = float(other.get('dia'))
        except (TypeError, ValueError):
            continue
        olo, ohi = min(oa, ob), max(oa, ob)
        touches = (abs(olo - hi) <= TOL_MM or abs(ohi - lo) <= TOL_MM
                   or abs(olo - lo) <= TOL_MM or abs(ohi - hi) <= TOL_MM)
        if touches and od < dia - TOL_MM:
            # 紧贴一个**更细**的相邻段：这是多刀粗车/台阶（先车 φ24 再向外
            # 车 φ33 时，φ33 段紧贴 φ24），不是切进大圆柱的独立槽。
            return False
    # 同序没有更细的相邻段：按槽处理（含被挪到磨序的槽）。
    return True


def _mentions_dia(line, act):
    """原文这一序是否明确写了该动作的直径（如「磨削两轴径 φ20 和 φ18」）。

    磨序里的窄环可能只是磨削轴径，不是被搬来的外圆槽。原文如果直接点了这个
    直径，就不能只凭几何形状判成槽。
    """
    try:
        dia = float(act.get('dia'))
    except (TypeError, ValueError):
        return False
    body = _line_text(line)
    return any(abs(float(m.group(1)) - dia) <= TOL_MM
               for m in re.finditer(r'φ\s*(\d+(?:\.\d+)?)', body))


def _is_narrow_turn(act):
    """turn_outer 是否是窄环（<=8mm），不要求两端都离端面。"""
    # allow_empty 的窄环也算「槽在这里」：它只是空刀（前序已把槽开出来），
    # 位置仍然在原文点名的这一序（活塞杆工序 17 的 φ36 槽）。
    if act.get('type') != 'turn_outer':
        return False
    try:
        a = float(act.get('from'))
        b = float(act.get('to'))
    except (TypeError, ValueError):
        return False
    return TOL_MM <= abs(b - a) <= 8.0


def check_feature_stays_in_op(operations, lines):
    """槽必须留在原文写到槽的那一序，不能为了避开端面余量挪到后面的磨序。

    run16：原文工序 3 写「距右端面 4.5mm 处切槽」，模型把槽挪到工序 10 的磨
    端面之后。末态可以凑对，但工序 3–9 的中间态都没有槽，和工艺规程不符。
    反方向也查：某一序原文没写切槽，却出现槽动作，说明特征被搬了家。
    """
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        if op.get('kind') not in ('removal', 'quasi_removal'):
            continue
        body = _line_text(line)
        wants = _wants_groove(line)
        acts = op.get('actions') or []
        # 原文要切槽时只要求「有窄槽动作」：模型可能把槽贴在端面上，位置
        # 由重演去判；不要因为槽位不对就报「没有槽动作」，那会把模型推向
        # 把槽挪到别的工序。原文没写切槽时才用严格的隔离槽判据抓搬家。
        has = any(a.get('type') == 'groove_inner'
                  or _is_narrow_turn(a) for a in acts)
        # 原文直接点了这个直径（如磨序「磨削两轴径 φ20 和 φ18」）时，窄环就是
        # 本序要磨的轴径，不是从别的工序搬来的槽；run34 工序 7 曾被误报。
        moved = any(a.get('type') == 'groove_inner'
                    or (_is_isolated_outer_groove(a, acts)
                        and not _mentions_dia(line, a)) for a in acts)
        if wants and not has:
            errors.append(
                '工序 %s（%s）：原文写「%s」，但本序没有槽动作。槽必须留在'
                '原文这一序，不要为了避开端面余量挪到后面的磨序'
                % (op.get('no'), op.get('name'), body))
        elif moved and not wants:
            errors.append(
                '工序 %s（%s）：本序原文没有写切槽，却出现了槽动作。槽被从'
                '原文那一序挪走了；把它放回原文写「切槽 / 拉深 / 润滑槽」的工序'
                % (op.get('no'), op.get('name')))
    return errors


def _dimensionless_see_flat(body):
    """返回原文里没有尺寸的「见平 / 见光」分句；没有则 None。

    只在分句内看数字：'端面见平即可' 是无数条款；'见平后保证总长 30' 里的
    30 属于另一个分句，不能拿来给见平条款补 target_length。
    """
    for clause in re.split(r'[。；;，,]', body):
        if ('见平' in clause or '见光' in clause) and not re.search(r'\d', clause):
            return clause.strip()
    return None


def check_see_flat_faces(operations, lines):
    """「见平 / 见光即可」且该分句没有尺寸时，本序不应生成 face_end。

    run32：工序 2 原文只写「端面见平即可」，模型却补了一条
    `face_end -Z target_length=30`，把总长从 35 切到 30；下一序又要求
    「保证总长 32」，总长反而变大，整条链的端面坐标全部错位。

    见平条款本身没有尺寸含义，只要求车光；它不负责把总长提前做到成品值。
    只有同一序另有明确写「保证总长 / 总长 L」的分句时，才允许有 face_end。
    """
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        body = _line_text(line)
        clause = _dimensionless_see_flat(body)
        if not clause:
            continue
        # pending 是「缺值、不执行」的显式声明，不是给见平条款编尺寸；
        # 参照链里允许保留 pending 占位。这里只抓非 pending 的 face_end。
        faces = [a for a in (op.get('actions') or [])
                 if a.get('type') == 'face_end'
                 and a.get('source') != 'pending']
        if not faces:
            continue
        has_total = bool(
            re.search(r'总长[^。；;，,]{0,12}\d', body)
            or re.search(r'(?:保证|保)[^。；;，,]{0,8}(?:总长|长度尺寸)'
                         r'[^。；;，,]{0,8}\d', body))
        if has_total:
            continue
        errors.append(
            '工序 %s（%s）：原文「%s」没有给出尺寸，本序不应生成 face_end。'
            '见平/见光只要求车光，不负责把总长提前做到成品值；请删掉这条 '
            'face_end，成品总长由原文明确写「保证总长」的工序达到'
            % (op.get('no'), op.get('name'), clause))
    return errors


def check_segment_face(operations, lines):
    """原文在说「某一段的长度」时，face_end 只能放在这一序的最前面。

    run33：工序 4 原文「车端面，保外圆 φ20 总长为 10」说的是 φ20 这一段
    长 10，不是工件总长；模型补了一条 `face_end +Z target_length=30`，而且
    写在 turn 之后，把刚车到 10 的 φ20 段又切短，实际只剩 8。run51 同一件
    又犯一次，并在被这条规则提示「不要车端面」后反而把 φ20 缩到 8：只堵
    不疏，模型没有合法出路。

    合法写法有两种：①端面已在成品位置，face_end 带 allow_empty，不改几何；
    ②本序确实要动总长（余量就在自由端），face_end 写在**所有车削动作之前**，
    定出新端面后 turn 全部按新端面从 0 重算、段长仍为 L。只有「turn 之后
    再车端面」才必然切短已车好的段，这里只卡这一种。
    """
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        body = _line_text(line)
        seg = (re.search(r'保\s*外圆[^。；;]{0,30}(?:总长|长度)', body)
               or re.search(r'车[^。；;]{0,12}外圆处长度', body))
        if not seg:
            continue
        whole = (re.search(r'保证[^。；;]{0,12}(?:定位销轴|工件|零件)?总长', body)
                 or re.search(r'(?:定位销轴|工件|零件)总长', body))
        if whole:
            continue
        acts = op.get('actions') or []
        face_idx = [i for i, a in enumerate(acts)
                    if a.get('type') == 'face_end'
                    and a.get('source') != 'pending'
                    and not a.get('allow_empty')]
        if not face_idx:
            continue
        first_cut = next((i for i, a in enumerate(acts)
                          if a.get('type') != 'face_end'
                          and a.get('source') != 'pending'), len(acts))
        if not any(i > first_cut for i in face_idx):
            continue
        errors.append(
            '工序 %s（%s）：原文「%s」说的是某一**段**的长度，不是工件总长。'
            '本序的 face_end 写在车削动作之后：它会把刚车到 L 的 φX 段再切短。'
            '要么删掉这刀（端面不动，段长从当前端面量），要么把 face_end 挪到'
            '本序最前面、之后的 turn 全部按新端面从 0 重算。'
            % (op.get('no'), op.get('name'), seg.group(0)))
    return errors


def check_face_lengths(operations):
    """face_end.target_length 是车完后的**工件总长**，不是某一段长度。

    总长只会随车端面变小，不会回升，也不会先车到 10 再回到 30。run28/29：
    原文「保外圆 φ20 总长为 10」被写成 `face_end -Z target_length=10`，等于
    把整根轴车到 10mm；后面的工序又写总长 30，总长反而变大。这里用两条
    不变量卡住：任何一刀的总长不能小于成品总长，也不能大于上一刀后的总长。
    """
    errors = []
    faces = []
    for op in operations.get('ops', []):
        for act in op.get('actions') or []:
            if act.get('type') != 'face_end':
                continue
            if act.get('source') == 'pending':
                continue
            tl = act.get('target_length')
            if isinstance(tl, (int, float)) and not isinstance(tl, bool):
                faces.append((op.get('no'), float(tl)))
    if not faces:
        return errors
    # 最后一刀车端面后的总长就是成品总长；中间的总长只会比它大。
    finished = faces[-1][1]
    prev = None
    prev_ono = None
    seen_short = False
    for ono, tl in faces:
        if tl < finished - TOL_MM:
            errors.append(
                '工序 %s：face_end target_length=%.3f 小于成品总长 %.3f。'
                'target_length 是车完后的工件总长，不是某一段的长度；'
                '「保外圆 φX 总长为 L」这类段长约束不要用 face_end 表达，'
                '否则会把整根轴车短'
                % (ono, tl, finished))
            seen_short = True
            prev = tl
            prev_ono = ono
            continue
        if seen_short:
            # 已经指出更早的一刀把总长写短了，后面的正常值不再重复报。
            continue
        if prev is not None and tl > prev + TOL_MM:
            errors.append(
                '工序 %s：face_end target_length=%.3f 大于工序 %s 之后的总长 '
                '%.3f。车端面只会让总长变小；先检查工序 %s 是否多写了一条'
                ' face_end（原文「见平/见光即可」且该分句没有尺寸时，本序不应'
                '有 face_end；成品总长只由原文明确写「保证总长」的工序达到），'
                '或把段长当成了总长'
                % (ono, tl, prev_ono, prev, prev_ono))
        if prev is None or tl < prev:
            prev = tl
            prev_ono = ono
    return list(dict.fromkeys(errors))


def check_taper_feature(operations, lines):
    """原文写「锥度 / 锥面」时，本序必须有 turn_taper；反方向也查。

    run31：模型怕 pending 产生 skipped，把「车小头 φ15mm 处锥度」整条动作删了，
    于是试跑 0 失败、0 跳过，看起来最干净，实际把锥面这个特征从工艺里抹掉了。
    槽有 check_feature_stays_in_op，锥面也要有同样的「特征不能被删/搬家」检查。
    """
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        if op.get('kind') not in ('removal', 'quasi_removal'):
            continue
        body = _line_text(line)
        wants = '锥' in body
        has = any(a.get('type') == 'turn_taper'
                  for a in (op.get('actions') or []))
        if wants and not has:
            errors.append(
                '工序 %s（%s）：原文写「%s」，但本序没有 turn_taper 动作。'
                '锥面是独立特征（R23），缺尺寸时保留动作并标 pending，'
                '不能把整条删掉' % (op.get('no'), op.get('name'), body))
        elif has and not wants:
            errors.append(
                '工序 %s（%s）：本序原文没有写锥度 / 锥面，却出现 turn_taper'
                % (op.get('no'), op.get('name')))
    return errors


def check_groove_on_boss(operations):
    """外圆槽不能落在比它更细的工艺凸台段内。

    典型错法：文本「距右端面 4.5 处切槽 φ17」，右端有 φ8×10 工艺凸台；把
    4.5 按**物理**端面算，槽就落在 0..10 的凸台段里。槽底 φ17 比凸台 φ8 粗，
    刀具体整段在实体外。正确口径（R19）：4.5 是凸台根部**有效端面**向内，
    以物理端面为 z_ref 时要加凸台长，槽应在 14.5..17.5。
    """
    errors = []
    for op in operations.get('ops', []):
        acts = op.get('actions') or []
        grooves = [a for a in acts if _is_isolated_outer_groove(a)]
        if not grooves:
            continue
        for g in grooves:
            z = g.get('z_ref')
            try:
                gdia = float(g.get('dia'))
                gf = float(g.get('from'))
                gt = float(g.get('to'))
            except (TypeError, ValueError):
                continue
            boss = []
            for a in acts:
                if a is g or a.get('type') != 'turn_outer':
                    continue
                if a.get('z_ref') != z:
                    continue
                try:
                    bdia = float(a.get('dia'))
                    bf = float(a.get('from'))
                    bt = float(a.get('to'))
                except (TypeError, ValueError):
                    continue
                if bdia < gdia - TOL_MM:
                    boss.append((bdia, bf, bt))
            if not boss:
                continue
            lo = min(b[1] for b in boss)
            hi = max(b[2] for b in boss)
            # 凸台必须连着该端面；否则只是别处的细段。
            if z == 'right_face' and hi < -TOL_MM:
                continue
            if z == 'left_face' and lo > TOL_MM:
                continue
            if lo - TOL_MM <= gf and gt <= hi + TOL_MM:
                bid = boss[0][0]
                errors.append(
                    '工序 %s 动作 %d：槽 φ%.3f 的轴向范围 %.3f..%.3f 落在 '
                    'φ%.3f 工艺凸台段（%.3f..%.3f）内；槽底比凸台粗，刀具体'
                    '切不到料。R19：「距端面 X」是凸台根部有效端面，以物理端面'
                    '为 z_ref 时偏移要加凸台长度，槽应整体移到凸台段以外'
                    % (op.get('no'),
                       acts.index(g) + 1, gdia, gf, gt, bid, lo, hi))
    return errors


def check_face_sides(operations, lines):
    """原文说「两端」都要切除时，face_end 必须一 +Z 一 -Z。

    两端凸台分别切除时，若两个 face_end 都写 +Z，会从同一端连切两次：一端
    切进有效轴段、另一端凸台留着。动作本身都合法，重演不报错，只有末态/
    后续倒角（倒到 φ8 凸台上）才暴露。
    """
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        body = _line_text(line)
        # 只认「两端/两面」： 「两侧」常指某一段的两侧（连杆螺钉工序 11
        # 「φ34 段…其两侧 φ30 段」），不是“两个端面都要切”；把它算进来会
        # 要求本序有两个 face_end，反而把正确写法打回（run72）。
        # 「两端/两面」必须与「凸台/切除」在**同一分句附近**出现，才是
        # “两个端面都要切”。只看整行共现会被「φ34 段两端根部车 R1 …
        # 两个工艺凸台」这类句子误判（连杆螺钉 run72/73）。
        if not (re.search(r'(两端|两面)[^。；;]{0,10}?(凸台|切除|切去|切掉)',
                          body)
                or re.search(r'(凸台|切除|切去|切掉)[^。；;]{0,10}?(两端|两面)',
                             body)):
            continue
        sides = [a.get('side') for a in (op.get('actions') or [])
                 if a.get('type') == 'face_end']
        if not sides:
            errors.append(
                '工序 %s（%s）：原文说「两端」切除，但本序没有 face_end；'
                '两个端面各要一次 face_end' % (op.get('no'), op.get('name')))
        elif not {'+Z', '-Z'}.issubset(set(sides)):
            errors.append(
                '工序 %s（%s）：原文说「两端」切除，但 %d 个 face_end 的 '
                'side 是 %s；必须一 +Z 一 -Z，否则会从同一端连切两次，'
                '另一端凸台留着' % (op.get('no'), op.get('name'), len(sides),
                                     ', '.join(map(str, sides))))
    return errors


def check_groove_kind(operations, lines):
    """groove_inner 只能用在原文写到内孔的工序；外圆槽必须用 turn_outer。

    只靠运算符的运行时报错不够早：模型会自己编一个 bore_dia（把 φ17 外圆槽
    写成 bore_dia=16 的「内槽」），动作看起来合法，实际在实心件内部切出一圈
    封闭空腔。静态先按原文判断这一序有没有内孔。
    """
    errors = []
    bore_words = ('内孔', '内圆', '孔壁', '孔径', '镗孔', '套筒内')
    for line, op in zip(lines, operations.get('ops', [])):
        body = _line_text(line)
        if any(word in body for word in bore_words):
            continue
        for k, act in enumerate(op.get('actions') or [], 1):
            if act.get('type') != 'groove_inner':
                continue
            errors.append(
                '工序 %s 动作 %d：本序原文没有内孔，却用了 groove_inner。'
                'groove_inner 只能切在已有内孔上；外圆上的环形槽用 '
                'turn_outer(dia=槽底直径, from/to 只覆盖槽宽)'
                % (op.get('no'), k))
    return errors


def check_center_holes(operations, lines):
    """中心孔只定位，不建几何（R3）：原文写中心孔的工序不应有 drill 动作。"""
    errors = []
    for line, op in zip(lines, operations.get('ops', [])):
        if '中心孔' not in _line_text(line):
            continue
        for k, act in enumerate(op.get('actions') or [], 1):
            if act.get('type') != 'drill':
                continue
            dia = act.get('dia')
            note = str(act.get('note') or '')
            small = (isinstance(dia, (int, float)) and not isinstance(dia, bool)
                     and float(dia) <= 3.5)
            if small or '中心孔' in note:
                errors.append(
                    '工序 %s 动作 %d：原文的「中心孔」只作定位，按 R3 不建几何，'
                    '不要写 drill 动作；写了会让中间态多出一个成品上没有的孔'
                    % (op.get('no'), k))
    return errors


# ---------------------------------------------------------------- 自检

def _selftest():
    """在内存里构造 10 个变异体，要求每个都报出预期错误（R16：检查要能失败）。"""
    import copy
    import json
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ops_path = os.path.join(root, 'exp', 'operations', '铜套_TongTao.operations.json')
    plan_path = os.path.join(root, 'exp', 'plans', '铜套_TongTao', 'process_plan.json')
    text_path = os.path.join(root, 'data', '铜套_TongTao', '工艺规程.txt')
    zhu_ops_path = os.path.join(root, 'exp', 'operations', '柱塞_ZhuSai.operations.json')
    zhu_text_path = os.path.join(root, 'data', '柱塞_ZhuSai', '工艺规程.txt')
    pin_ops_path = os.path.join(
        root, 'exp', 'operations', '定位销轴_DingWeiXiaoZhou.operations.json')
    pin_text_path = os.path.join(
        root, 'data', '定位销轴_DingWeiXiaoZhou', '工艺规程.txt')
    with open(ops_path, encoding='utf-8') as fh:
        base = json.load(fh)
    with open(plan_path, encoding='utf-8') as fh:
        plan = json.load(fh)
    with open(text_path, encoding='utf-8') as fh:
        text = fh.read()
    with open(zhu_ops_path, encoding='utf-8') as fh:
        zhu_base = json.load(fh)
    with open(zhu_text_path, encoding='utf-8') as fh:
        zhu_text = fh.read()
    with open(pin_ops_path, encoding='utf-8') as fh:
        pin_base = json.load(fh)
    with open(pin_text_path, encoding='utf-8') as fh:
        pin_text = fh.read()

    def audit(obj):
        return (check_structure(obj) + check_zref_signs(obj)
                + check_alignment(obj, plan)
                + check_text_alignment(obj, text.splitlines())
                + audit_text_sources(obj, text)
                + check_relative_positions(obj, text)
                + check_chamfer_order(obj)
                + check_chamfer_end_diameter(obj)
                + check_features_after_facing(obj)
                + check_taper_feature(obj, text.splitlines())
                + check_feature_stays_in_op(obj, text.splitlines())
                + check_face_lengths(obj)
                + check_segment_face(obj, text.splitlines())
                + check_groove_on_boss(obj)
                + check_face_sides(obj, text.splitlines())
                + check_groove_kind(obj, text.splitlines())
                + check_center_holes(obj, text.splitlines())
                + check_see_flat_faces(obj, text.splitlines()))

    def audit_zhu(obj):
        return (check_structure(obj) + check_zref_signs(obj)
                + check_text_alignment(obj, zhu_text.splitlines())
                + audit_text_sources(obj, zhu_text)
                + check_relative_positions(obj, zhu_text)
                + check_chamfer_order(obj)
                + check_chamfer_end_diameter(obj)
                + check_features_after_facing(obj)
                + check_taper_feature(obj, zhu_text.splitlines())
                + check_feature_stays_in_op(obj, zhu_text.splitlines())
                + check_face_lengths(obj)
                + check_segment_face(obj, zhu_text.splitlines())
                + check_groove_on_boss(obj)
                + check_face_sides(obj, zhu_text.splitlines())
                + check_groove_kind(obj, zhu_text.splitlines())
                + check_center_holes(obj, zhu_text.splitlines())
                + check_see_flat_faces(obj, zhu_text.splitlines()))

    def audit_pin(obj):
        return (check_structure(obj) + check_zref_signs(obj)
                + check_text_alignment(obj, pin_text.splitlines())
                + audit_text_sources(obj, pin_text)
                + check_relative_positions(obj, pin_text)
                + check_chamfer_order(obj)
                + check_chamfer_end_diameter(obj)
                + check_features_after_facing(obj)
                + check_taper_feature(obj, pin_text.splitlines())
                + check_feature_stays_in_op(obj, pin_text.splitlines())
                + check_face_lengths(obj)
                + check_segment_face(obj, pin_text.splitlines())
                + check_groove_on_boss(obj)
                + check_face_sides(obj, pin_text.splitlines())
                + check_groove_kind(obj, pin_text.splitlines())
                + check_center_holes(obj, pin_text.splitlines())
                + check_see_flat_faces(obj, pin_text.splitlines()))

    def first_action(obj, typ):
        for op in obj['ops']:
            for act in op.get('actions', []):
                if act.get('type') == typ:
                    return op, act
        raise AssertionError('没找到动作 %s' % typ)

    cases = []

    def add(name, obj, expects, fn=None):
        cases.append((name, obj, expects, fn or audit))

    add('基线：参照 operations 零错误', base, [])
    add('基线：柱塞参照链零错误', zhu_base, [], audit_zhu)
    add('基线：定位销轴参照链零错误', pin_base, [], audit_pin)

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    act['dia'] = 999.0
    add('把 999 标成 text', m, ['标为 text，但原文没有这个数值'])

    m = copy.deepcopy(base)
    m['ops'][1]['kind'] = 'neutral'
    add('有动作却标 neutral', m, ['neutral，不应有 actions'])

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    del act['dia']
    add('turn_outer 缺 dia', m, ['缺字段 dia'])

    m = copy.deepcopy(base)
    _, act = first_action(m, 'turn_outer')
    act['source'] = 'assumption'
    act['assumption'] = 'A9'
    add('引用不存在的假设 A9', m, ['assumption 必须指向已有 id'])

    m = copy.deepcopy(base)
    _, act = first_action(m, 'groove_inner')
    act['center_offset'] = -16.0
    add('槽中心偏离孔位 1mm', m,
        ['槽中心必须取孔位的同一轴向坐标'])

    # 把工序 4 的 face_end 挪到 chamfer_inner 之后：倒角会被本序车端面车掉。
    def move_face_after_chamfer(obj):
        op = next(o for o in obj['ops'] if o.get('no') == '4')
        face = next(a for a in op['actions'] if a.get('type') == 'face_end')
        cham = next(a for a in op['actions']
                    if a.get('type') == 'chamfer_inner')
        op['actions'].remove(face)
        op['actions'].insert(op['actions'].index(cham) + 1, face)
        return op, face, cham

    m = copy.deepcopy(base)
    move_face_after_chamfer(m)
    add('倒角排在同端车端面之前', m,
        ['车端面会把倒角整条切掉'])

    # 车完端面后重新倒同一条缘：中间态是对的，不算错。
    m = copy.deepcopy(base)
    op, face, cham = move_face_after_chamfer(m)
    again = copy.deepcopy(cham)
    op['actions'].insert(op['actions'].index(face) + 1, again)
    add('车端面后重新倒角', m, [])

    # 槽锚在右端面，右端面在本序之后还要车：槽的位置会整体偏一个余量。
    m = copy.deepcopy(base)
    op4 = next(o for o in m['ops'] if o.get('no') == '4')
    face4 = next(a for a in op4['actions'] if a.get('type') == 'face_end')
    op4['actions'].remove(face4)
    op4['actions'].append(face4)
    add('槽排在同端车端面之前', m,
        ['以右端(+Z)为基准'])

    m = copy.deepcopy(base)
    op4 = next(o for o in m['ops'] if o.get('no') == '4')
    op4['name'] = '粗车' if op4['name'] != '粗车' else '精车'
    add('工序名与原文不符', m, ['工序名不一致'])

    # 柱塞：把工序 3 的外圆槽挪到工序 10（磨右端面，原文没有切槽）。
    m = copy.deepcopy(zhu_base)
    op3 = next(o for o in m['ops'] if o.get('no') == '3')
    op10 = next(o for o in m['ops'] if o.get('no') == '10')
    groove = next(a for a in op3['actions']
                  if a.get('type') == 'turn_outer'
                  and abs(float(a.get('to', 0)) - float(a.get('from', 0))) <= 40
                  and float(a.get('to', 0)) < 0)
    op3['actions'].remove(groove)
    op10['actions'].append(groove)
    add('外圆槽挪到未写切槽的磨序', m,
        ['本序原文没有写切槽', '槽必须留在原文这一序'], audit_zhu)

    # 柱塞：把中心孔 A2.5 建成 drill（R3 不建）。
    m = copy.deepcopy(zhu_base)
    op3 = next(o for o in m['ops'] if o.get('no') == '3')
    op3['actions'].append({
        'type': 'drill', 'dia': 2.5, 'z_ref': 'right_face',
        'from': -1.0, 'to': 0.0, 'source': 'assumption',
        'assumption': 'A1', 'note': '中心孔 A2.5，只定位'})
    add('中心孔建成 drill 动作', m,
        ['中心孔', 'R3'], audit_zhu)

    # 柱塞：把外圆槽写成内槽，并自己编一个 bore_dia=16。
    m = copy.deepcopy(zhu_base)
    op3 = next(o for o in m['ops'] if o.get('no') == '3')
    for i, a in enumerate(op3['actions']):
        if a.get('type') == 'turn_outer' and a.get('dia') == 17:
            op3['actions'][i] = {
                'type': 'groove_inner', 'dia': 17.0, 'bore_dia': 16.0,
                'width': 3.0, 'z_ref': 'right_face',
                'center_offset': -16.0, 'source': 'derived',
                'note': '外圆槽误写成内槽'}
            break
    add('外圆槽写成 groove_inner', m,
        ['本序原文没有内孔', '外圆上的环形槽用'], audit_zhu)

    # 柱塞：给工序 3 的 φ8 工艺凸台倒 C2（凸台会被切掉，成品没有）。
    m = copy.deepcopy(zhu_base)
    op3 = next(o for o in m['ops'] if o.get('no') == '3')
    op3['actions'].append({
        'type': 'chamfer_outer', 'dia': 8.0, 'c': 2.0,
        'z_ref': 'right_face', 'source': 'text',
        'note': '凸台端部 C2'})
    add('给工艺凸台倒角', m, ['工艺凸台', 'R19'], audit_zhu)

    # 柱塞：两端凸台的两个 face_end 都写成 +Z，会从同一端连切两次。
    m = copy.deepcopy(zhu_base)
    op9 = next(o for o in m['ops'] if o.get('no') == '9')
    faces = [a for a in op9['actions'] if a.get('type') == 'face_end']
    faces[-1]['side'] = '+Z'
    add('两端凸台都从同一端切', m, ['「两端」切除', '一 +Z 一 -Z'], audit_zhu)

    # 柱塞：把 4.5 按物理右端面算，槽落进 0..10 的 φ8 凸台段。
    m = copy.deepcopy(zhu_base)
    op3 = next(o for o in m['ops'] if o.get('no') == '3')
    for a in op3['actions']:
        if a.get('type') == 'turn_outer' and a.get('dia') == 17:
            a['from'], a['to'] = -7.5, -4.5
    add('槽落进更细的工艺凸台段', m, ['落在', '工艺凸台段'], audit_zhu)

    # turn_taper：dia_start/dia_end 是必填主参数；缺 dia_end 必须在结构检查
    # 就报出来，不能等到重演时才发现刀具体只有一端直径。
    taper_ok = {'ops': [{'no': '5', 'name': '精车', 'kind': 'removal', 'actions': [{
        'type': 'turn_taper', 'dia_start': 18.0, 'dia_end': 15.0,
        'z_ref': 'right_face', 'from': -5.0, 'to': 0.0, 'source': 'text'}]}]}
    add('turn_taper 字段齐全', taper_ok, [], check_structure)

    taper_bad = copy.deepcopy(taper_ok)
    del taper_bad['ops'][0]['actions'][0]['dia_end']
    add('turn_taper 缺 dia_end', taper_bad, ['缺字段 dia_end'], check_structure)

    taper_sign = copy.deepcopy(taper_ok)
    taper_sign['ops'][0]['actions'][0].update(
        {'z_ref': 'left_face', 'from': 0.0, 'to': -5.0})
    add('left_face 写成负偏移', taper_sign, ['全在', '向材料内'],
        check_zref_signs)

    taper_equal = copy.deepcopy(taper_ok)
    taper_equal['ops'][0]['actions'][0]['dia_end'] = 18.0
    add('锥面两端直径相同', taper_equal, ['应改用 turn_outer'],
        check_structure)

    # face_end target_length 是工件总长：先车到 100 再回到成品 120 不可能。
    m = copy.deepcopy(zhu_base)
    op4 = next(o for o in m['ops'] if o.get('no') == '4')
    face4 = next(a for a in op4['actions'] if a.get('type') == 'face_end')
    face4['target_length'] = 100.0
    add('把段长 100 写成工件总长', m,
        ['小于成品总长', '不是某一段的长度'], audit_zhu)

    m = copy.deepcopy(zhu_base)
    op10 = next(o for o in m['ops'] if o.get('no') == '10')
    face10 = next(a for a in op10['actions'] if a.get('type') == 'face_end')
    face10['target_length'] = 130.6
    add('车端面后总长反而变大', m,
        ['大于工序 9 之后的总长', '多写了一条'], audit_zhu)

    # run32：工序 2 原文「端面见平即可」没有尺寸，模型却补了 face_end。
    m = copy.deepcopy(pin_base)
    op2 = next(o for o in m['ops'] if o.get('no') == '2')
    op2['actions'].append({
        'type': 'face_end', 'side': '-Z', 'target_length': 30.0,
        'source': 'derived', 'note': '见平即可，先取成品总长 30'})
    add('见平条款没有尺寸却加车端面', m,
        ['没有给出尺寸', '不应生成 face_end'], audit_pin)

    # run33：工序 4 的「保外圆 φ20 总长为 10」是段长，模型却加 face_end 改总长。
    m = copy.deepcopy(pin_base)
    op4 = next(o for o in m['ops'] if o.get('no') == '4')
    op4['actions'].append({
        'type': 'face_end', 'side': '+Z', 'target_length': 30.0,
        'source': 'assumption', 'assumption': 'A2',
        'note': '把右端面车到 30'})
    add('把段长条款写成车端面', m,
        ['说的是某一**段**的长度', '不是工件总长'], audit_pin)

    # run51 教训：同一句话，face_end 放在 turn **之前**是合法写法——先定新
    # 端面，再按新端面从 0 车出段长 L。只堵「turn 之后再车端面」，不能把
    # 这条合法出路也堵死，否则模型没有可收敛的写法。
    m = copy.deepcopy(pin_base)
    op4 = next(o for o in m['ops'] if o.get('no') == '4')
    op4['actions'].insert(0, {
        'type': 'face_end', 'side': '-Z', 'target_length': 30.0,
        'source': 'assumption', 'assumption': 'A2',
        'note': '先车自由端端面定新基准，段长按新端面量'})
    bad = check_segment_face(m, pin_text.splitlines())
    if bad:
        raise AssertionError('face_end 在 turn 之前被误报：%r' % bad)
    print('%-34s %s' % ('段长序 face_end 在前不误报', 'PASS'))

    # run34 工序 5：左端最后车成 φ15，却仍倒 φ18 的外圆角。
    chamfer_wrong_end = {'ops': [{
        'no': '5', 'name': '精车', 'kind': 'removal',
        'actions': [
            {'type': 'face_end', 'side': '-Z', 'target_length': 30.0,
             'source': 'text'},
            {'type': 'turn_outer', 'dia': 18.0, 'z_ref': 'left_face',
             'from': 0.0, 'to': 3.5, 'source': 'text'},
            {'type': 'turn_outer', 'dia': 15.0, 'z_ref': 'left_face',
             'from': 0.0, 'to': 1.5, 'source': 'text'},
            {'type': 'turn_taper', 'dia_start': 15.0, 'dia_end': 18.0,
             'z_ref': 'left_face', 'from': 1.5, 'to': 5.0,
             'source': 'derived'},
            {'type': 'chamfer_outer', 'dia': 18.0, 'c': 1.0,
             'z_ref': 'left_face', 'source': 'assumption'},
        ]}]}
    add('端面已车成 φ15 却倒 φ18 角', chamfer_wrong_end,
        ['最后一条覆盖该端面的车削', 'φ15.000'],
        lambda o: check_chamfer_end_diameter(o))

    # run33 工序 7：磨序里一条 allow_empty 的窄 turn_outer 被当成「槽搬家」。
    # 空操作不切除材料，不能按外圆槽处理。
    no_groove_line = ['7   磨    以两中心孔定位装夹工件，磨削两轴径至图样尺寸']
    allow_empty_turn = {'ops': [{
        'no': '7', 'name': '磨', 'kind': 'removal',
        'actions': [{'type': 'turn_outer', 'dia': 18.0,
                     'z_ref': 'right_face', 'from': -7.0, 'to': -3.0,
                     'allow_empty': True}]}]}
    add('磨序的空操作窄环不算槽', allow_empty_turn, [],
        lambda o: check_feature_stays_in_op(o, no_groove_line))

    # 原文写锥度但模型把 turn_taper 删了（run31 的实际错法）。
    taper_line = ['5   精车    车小头 φ15mm 处锥度']
    missing_taper = {'ops': [{'no': '5', 'name': '精车', 'kind': 'removal',
                              'actions': [{'type': 'turn_outer', 'dia': 18.0}]}]}
    add('原文写锥度但删了锥面动作', missing_taper,
        ['没有 turn_taper'], lambda o: check_taper_feature(o, taper_line))

    extra_taper = {'ops': [{'no': '5', 'name': '精车', 'kind': 'removal',
                            'actions': [{'type': 'turn_taper'}]}]}
    add('原文没写锥度却出现锥面', extra_taper,
        ['没有写锥度'], lambda o: check_taper_feature(
            o, ['5   精车    车外圆至 φ18mm']))

    # R30 的双向核对。两个方向都要能失败，否则这个标记要么被漏用
    # （词表外的工序硬编成车），要么变成后门（难工序一律标超出范围）。
    # 2026-11-07 词表扩到 17 个动作后，铣削已在词表内，正例换成插齿。
    out_lines = ['1   下料    棒料 φ90 × 400',
                 '2   插齿    插齿 18 齿']
    out_unmarked = {'ops': [
        {'no': '1', 'name': '下料', 'kind': 'neutral', 'actions': []},
        {'no': '2', 'name': '插齿', 'kind': 'neutral', 'actions': []}]}
    add('词表外工序没标 unsupported', out_unmarked,
        ['含动作词表外的动词，但没标'],
        lambda o: check_unsupported_ops(o, out_lines))

    out_marked = {'ops': [
        {'no': '1', 'name': '下料', 'kind': 'neutral', 'actions': []},
        {'no': '2', 'name': '插齿', 'kind': 'neutral', 'actions': [],
         'unsupported': True, 'unsupported_reason': '原文含「插齿」'}]}
    add('词表外工序标了 unsupported（正例）', out_marked, [],
        lambda o: check_unsupported_ops(o, out_lines))

    # 铣削已经在词表里：标 unsupported 反而是后门。
    mill_lines = ['1   下料    棒料 φ90 × 400',
                  '2   铣      铣 18mm 键槽一处']
    mill_marked = {'ops': [
        {'no': '1', 'name': '下料', 'kind': 'neutral', 'actions': []},
        {'no': '2', 'name': '铣', 'kind': 'neutral', 'actions': [],
         'unsupported': True, 'unsupported_reason': '铣削做不出来'}]}
    add('铣削已入词表却标 unsupported（后门）', mill_marked,
        ['但原文没有词表外动词'],
        lambda o: check_unsupported_ops(o, mill_lines))

    no_out_lines = ['1   下料    棒料 φ90 × 400',
                    '2   车      车外圆至 φ80']
    not_out_marked = {'ops': [
        {'no': '1', 'name': '下料', 'kind': 'neutral', 'actions': []},
        {'no': '2', 'name': '车', 'kind': 'neutral', 'actions': [],
         'unsupported': True, 'unsupported_reason': '做不出来'}]}
    add('没词表外动词却标 unsupported（后门）', not_out_marked,
        ['但原文没有词表外动词'],
        lambda o: check_unsupported_ops(o, no_out_lines))

    marked_with_actions = copy.deepcopy(out_marked)
    marked_with_actions['ops'][1]['actions'] = [{'type': 'turn_outer'}]
    add('unsupported 工序还留动作', marked_with_actions,
        ['不应有 actions'], lambda o: check_structure(o))

    ok = 0
    for name, obj, expects, fn in cases:
        errs = fn(obj)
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
    ap.add_argument('--selftest', action='store_true', help='跑 10 个变异体')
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
    errors = (check_structure(ops)
              + check_text_alignment(ops, text.splitlines())
              + audit_text_sources(ops, text)
              + check_relative_positions(ops, text)
              + check_chamfer_order(ops)
              + check_chamfer_end_diameter(ops)
              + check_features_after_facing(ops)
              + check_taper_feature(ops, text.splitlines())
              + check_feature_stays_in_op(ops, text.splitlines())
              + check_face_lengths(ops)
              + check_segment_face(ops, text.splitlines())
              + check_groove_on_boss(ops)
              + check_face_sides(ops, text.splitlines())
              + check_groove_kind(ops, text.splitlines())
              + check_center_holes(ops, text.splitlines())
              + check_see_flat_faces(ops, text.splitlines()))
    if args.plan:
        with open(args.plan, encoding='utf-8') as fh:
            errors += check_alignment(ops, json.load(fh))
    for e in errors:
        print('[ERROR] %s' % e)
    print('错误 %d 个' % len(errors))
    return 0 if not errors else 1


if __name__ == '__main__':
    raise SystemExit(main())
