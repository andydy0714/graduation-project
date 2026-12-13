# -*- coding: utf-8 -*-
"""最小闭环：读工艺规程 -> 调几何工具 -> 输出结构化 JSON -> 契约校验。

    .venv\\Scripts\\python.exe agent\\minimal_loop.py 铜套
    .venv\\Scripts\\python.exe agent\\minimal_loop.py 铜套 --blind
    .venv\\Scripts\\python.exe agent\\minimal_loop.py 铜套 --ops --replay
    .venv\\Scripts\\python.exe agent\\minimal_loop.py 铜套 --ops --dry-run

三种模式：
  plan（默认） 输出 process_plan.json；缺失尺寸可调 probe_finished_geometry，
               这是 W6 的「解析 + 几何查询」口径。
  --blind      输出 process_plan.json，但**只给毛坯几何**；原文没给的最终尺寸
               只能记 pending。用来区分「真读懂了文本」和「从成品量出来的」。
  --ops        输出 operations.json（隐含 --blind），交给 src/replay.py
               从毛坯逐步布尔减、写中间 STEP，最后才与成品比对。

agent 本体跑在 .venv（标准 Python + smolagents），不往 FreeCAD 里装包；
几何查询由 agent/geo_probe.py 在 FreeCAD 的 python.exe 子进程里完成。

硬约束：提示词里只放规则（kb/）与契约（src/*.schema.json），绝不放
exp/plans/、exp/operations/ 或 data/README.md 里的答案。--ops 与 --blind
模式不注册成品探针；运行后还会断言 TOOL_CALLS 里没有 probe_finished_geometry。
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
KB = os.path.join(ROOT, 'kb')
SRC = os.path.join(ROOT, 'src')
SCHEMA_PLAN = os.path.join(SRC, 'process_plan.schema.json')
SCHEMA_OPS = os.path.join(SRC, 'operations.schema.json')
FREECAD_PY = os.environ.get('FREECAD_PY', r'D:\FreeCAD 1.1\bin\python.exe')

sys.path.insert(0, SRC)
from plan_schema import load as load_json, validate  # noqa: E402
import ops_audit  # noqa: E402

from smolagents import OpenAIServerModel, ToolCallingAgent, tool  # noqa: E402

TOOL_CALLS = []


def read_text(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def part_folder(name):
    """按完整名或子串定位 data/ 下的工件目录。"""
    cands = [d for d in sorted(os.listdir(DATA))
             if os.path.isdir(os.path.join(DATA, d))]
    for d in cands:
        if name == d:
            return d
    hits = [d for d in cands if name in d]
    if len(hits) == 1:
        return hits[0]
    raise ValueError('工件名 %r 不唯一或不存在；可选：%s' % (name, ', '.join(cands)))


# ---------------------------------------------------------------- 工具

@tool
def list_parts() -> str:
    """列出 data/ 下所有可用工件名及各自工艺规程的行数。"""
    items = []
    for d in sorted(os.listdir(DATA)):
        path = os.path.join(DATA, d, '工艺规程.txt')
        if os.path.isfile(path):
            items.append({'part': d, 'ops_lines': len(read_text(path).splitlines())})
    return json.dumps(items, ensure_ascii=False)


@tool
def read_process_text(part: str) -> str:
    """读取指定工件的工艺规程原文（逐字）。返回 JSON：part / text / plan_sha1。

    Args:
        part: 工件文件夹名，用 list_parts 返回的完整名字；解析必须以这份原文为准。
    """
    folder = part_folder(part)
    raw = open(os.path.join(DATA, folder, '工艺规程.txt'), 'rb').read()
    TOOL_CALLS.append('read_process_text(%s)' % folder)
    return json.dumps({
        'part': folder,
        'text': raw.decode('utf-8'),
        'plan_sha1': hashlib.sha1(raw).hexdigest(),
    }, ensure_ascii=False)


def _probe(part, stage):
    proc = subprocess.run(
        [FREECAD_PY, os.path.join(ROOT, 'agent', 'geo_probe.py'),
         part, '--stage', stage],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    if proc.returncode != 0:
        return {'error': (proc.stderr or proc.stdout).strip()[-2000:]}
    return json.loads(proc.stdout)


@tool
def probe_blank_geometry(part: str) -> str:
    """查询毛坯 STEP 的实测几何：外径、内孔、总长、端面位置。

    这是盲解析唯一允许的几何输入。用返回的 part_file 作为 operations.stock。

    Args:
        part: 工件文件夹名，用 list_parts 返回的完整名字。
    """
    folder = part_folder(part)
    TOOL_CALLS.append('probe_blank_geometry(%s)' % folder)
    return json.dumps(_probe(folder, 'blank'), ensure_ascii=False)


@tool
def probe_finished_geometry(part: str) -> str:
    """查询成品 STEP 的实测几何：包围盒、圆柱面/圆锥面/平面清单。

    只用于「文本缺值、必须从留出成品量取」的解析口径；盲解析与 operations
    模式不得注册本工具。

    Args:
        part: 工件文件夹名，用 list_parts 返回的完整名字。
    """
    folder = part_folder(part)
    TOOL_CALLS.append('probe_finished_geometry(%s)' % folder)
    return json.dumps(_probe(folder, 'finished'), ensure_ascii=False)


def make_entity_tools(state):
    """按当前实体生成一组只读测量工具（逐序 agent 专用）。

    模型拿不准「某段现在多长、端面在哪」时可以先量再写，而不是凭记忆推。
    只读当前实体（本序之前的真实状态），不触碰成品 STEP。
    """
    state = state or {}
    zmin = state.get('z_min')
    zmax = state.get('z_max')
    cyls = []
    for c in state.get('cylinders') or []:
        try:
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
        except (KeyError, TypeError, ValueError):
            continue

    @tool
    def list_segments() -> str:
        """列出当前实体（本序之前）的全部圆柱段：直径、绝对 z 区间、长度、两端偏移。"""
        TOOL_CALLS.append('list_segments()')
        rows = []
        for d, a, b in cyls:
            rows.append({'dia': round(d, 3), 'from': round(a, 3),
                         'to': round(b, 3), 'length': round(b - a, 3),
                         'left_face_offset': round(a - zmin, 3) if zmin is not None else None,
                         'right_face_offset': round(a - zmax, 3) if zmax is not None else None})
        return json.dumps({'z_min': zmin, 'z_max': zmax,
                           'length': round(zmax - zmin, 3) if zmin is not None else None,
                           'segments': rows}, ensure_ascii=False)

    @tool
    def measure_dia(dia: float) -> str:
        """查询当前实体中某个直径的轴向区间（可多次调用）。

        Args:
            dia: 要查询的直径（mm），例如 30。
        """
        TOOL_CALLS.append('measure_dia(%s)' % dia)
        hits = [{'from': round(a, 3), 'to': round(b, 3),
                 'length': round(b - a, 3),
                 'left_face_offset': round(a - zmin, 3) if zmin is not None else None}
                for d, a, b in cyls if abs(d - float(dia)) <= 0.3]
        return json.dumps({'dia': dia, 'segments': hits}, ensure_ascii=False)

    @tool
    def measure_face(side: str) -> str:
        """查询当前实体某一端面的位置和该处外径。

        Args:
            side: 'left' 或 'right'（对应 -Z / +Z 端）。
        """
        TOOL_CALLS.append('measure_face(%s)' % side)
        if zmin is None or zmax is None:
            return json.dumps({'error': '当前没有实体状态'}, ensure_ascii=False)
        z = float(zmin) if side.lower().startswith('l') else float(zmax)
        dia = None
        for d, a, b in cyls:
            if a - 0.3 <= z <= b + 0.3:
                dia = d
                break
        return json.dumps({'side': side, 'z': round(z, 3),
                           'outer_dia': dia,
                           'total_length': round(float(zmax) - float(zmin), 3),
                           'left_face': zmin, 'right_face': zmax},
                          ensure_ascii=False)

    return [list_segments, measure_dia, measure_face]


# ---------------------------------------------------------------- 提示词

BLIND_RULE = (
    '盲解析模式：不得查询成品 STEP，也不得读取 exp/ 下的任何参照答案。\n'
    '原文没给的最终尺寸、倒角 C 值、角向位置等，一律按规则记 pending；'
    '毛坯几何只能用于确定 stock 与装夹基准，不能拿来冒充成品尺寸。\n'
)


def build_plan_task(part, schema_text, rules_text, blind):
    if blind:
        probe_step = ('2. 调用 probe_blank_geometry 查询毛坯实测几何；'
                      '不要查询成品；\n')
        extra = BLIND_RULE
        source_rule = (
            '- 原文直接给出的数值 source 写 "text"；粗加工目标由毛坯减余量得到的写 '
            '"blank_minus_allowance"；原文没给的最终尺寸写 "pending" 并在 note '
            '说明缺什么；盲解析不得使用 "geometry"；\n')
    else:
        probe_step = ('2. 调用 probe_blank_geometry 查询毛坯几何，'
                      '再调用 probe_finished_geometry 查询成品实测几何；\n')
        extra = ''
        source_rule = (
            '- 原文直接给出的数值 source 写 "text"；粗加工目标由毛坯减余量得到的写 '
            '"blank_minus_allowance"；原文没给、必须从成品量取的写 "geometry"，'
            'must_call_tool 为 true 并在 note 说明部位；两者都补不出写 "pending"；\n')
    return (
        '你是机加工工艺规程解析助手。工件：%s。\n\n'
        '步骤：\n'
        '1. 调用 read_process_text 读取该件工艺规程原文；\n'
        '%s'
        '3. 输出一个符合下面 schema 的 process_plan JSON。\n\n'
        '硬性要求：\n'
        '- ops 的条数、顺序必须与原文逐行一致；\n'
        '- 原文每行的版式是「工序号 + 空格 + 工序名称 + 空格 + 工序内容」。'
        'no 只填工序号，name 只填工序名称，text 只填工序内容'
        '（从名称之后开始逐字照抄，**不含**行首编号与名称）；\n'
        '- part 与 plan_sha1 用 read_process_text 的返回值；\n'
        '- bodies 必须为空数组 []；\n'
        '%s'
        '- tol 按 [下偏差, 上偏差] 顺序填写；\n'
        '- 不建模项只按规则填进 not_modeled，不要编造原文没有的数值；\n'
        '- 最终答案只给 JSON 字符串（不要 markdown 围栏、不要解释），交给 final_answer。\n\n'
        '%s\n'
        '解析规则：\n%s\n\n'
        'JSON Schema：\n%s'
    ) % (part, probe_step, source_rule, extra, rules_text, schema_text)


OPS_PROVENANCE = '''\
盲解析（本任务）：只能读工艺规程原文和毛坯几何，不得查询成品 STEP，
不得读 exp/ 下的参照答案。

几何取值：
- 重演按**名义尺寸**建：φ 后的数、括号外的长度。括号内公差只写进 note，
  不要加到 dia / target_length 上——成品模型按名义尺寸建，叠加公差会差一个公差量。
- 螺纹段按名义大径建光杆（M20 → φ20）时，直径 20 来自原文的螺纹代号，**source 写
  "text"**；R1 决定"不建牙型"（形状口径是规则），不改变"数值在原文里"这件事。
  R9 的坯料外径 φ19.7~19.85 只是工艺中间尺寸，写进 note，不要因此把整条动作
  标成 assumption。
- 缺值按 R1–R13 判：
  * 由原文几个数能推出的（槽底 = 孔径 + 2×拉深量、径向孔深 = (外径-内径)/2、
    槽位与孔位同轴）→ source="derived"，note 写推导式；
  * 规则/常规能补的（原文提到倒角但没给 C 值时按 C1、油孔角向 +X、
    后续要求贯通的孔）→ source="assumption" + assumption 引用，note 写依据；
    scope 见下；
  * 规则没覆盖、只能猜的（无依据的轴向位置、无依据的孔径）→
    source="pending"，note 写缺什么；未知数值填 null（schema 允许），不要编占位值。
  * "见平即可 / 见光即可"且该分句没有数字：**不要生成 face_end**。它只要求
    车光，不负责把总长提前做到成品值；不要给它编一个 target_length，也不要留
    pending + target_length=null 的占位（pending 会让重演跳过，末态结论变成
    incomplete）。成品总长只由原文明确写「保证总长 / 总长 L」的工序达到；不要
    为了凑后面的总长，在中间序先加一条 face_end。这条**只适用于没有几何含义的
    端面见平**；锥面、槽、孔等真实特征缺尺寸时必须保留动作，source="pending"、
    缺的字段写 null，不能因为怕 skipped 就删掉整个特征（删掉等于谎报「原文没有
    这个特征」）。
- 倒角按端面逐缘检查：一个端面有外圆缘、内孔缘两条；文本写"倒角 / 并倒角 /
  未注倒角"时两端都要检查，不要只倒一端。缺 C 值按 C1 建，scope="visual"。
  **原文写了「其余未注 C1 / 未注倒角 C1」这类已经给出 C 值的句子时，C=1 来自
  原文，这些缘的 source 写 "text"**；只有原文通篇没提倒角、按 R21 补 C1 时才是
  assumption（`exp/标注规范.md` 对「左端外圆 C2，其余未注 C1」的标注就是 text）。
  倒角只能倒**本序已经车到的缘**：先写 turn_outer 把外圆车到 dia，再写
  chamfer_outer；外圆还是毛坯尺寸时提前倒角，重演会报"外圆还没车到该尺寸"。
- 倒角属于最终轮廓：如果后续工序还要把同一处外圆 / 内孔车到更小 / 更大直径，
  **或该端面后续还要再车**，本序不要倒这条缘——它会被后续车削 / 车端面切掉。
  等外圆、内孔和端面都到最终位置后再倒，并且精车那一序要把两端的外圆缘、
  内孔缘都检查一遍，不要只倒当前夹持端。
- 原文提到倒角（含技术要求里的"未注倒角"）时，精车外圆到**最终直径**的
  那一序，倒角覆盖两端外圆缘：即使文本只在"精车另一端面并倒角"里提到一端，
  另一端的外圆缘也在本序刚达到最终直径，必须一起倒，否则成品会留一个尖角。
  内孔精镗到最终孔径的那一序同理，两端内孔缘都要检查。判断"最终直径"看
  后续序有没有再车小/镗大；没有就是最终。**原文通篇没有倒角要求时，不要
  自行补倒角**——盲解析读不到成品，补了就是猜，位置和数量都可能与图纸不符。
- 每一序文本里的"倒角"至少落实**本序已经到最终尺寸**的缘：本序刚把内孔
  镗到最终孔径，就把该端内孔缘倒掉；外圆还要在后续序精车，外圆缘才留到
  精车后。不要把所有倒角都推迟到最后一序——那会让本序的中间 STEP 缺少
  文本要求的倒角。反过来，已经倒过的缘不要重复倒（重演会报"没有内孔/外圆"）。
- 同一端面本序既要 `face_end` 又要倒角时，**先 `face_end` 把端面车到成品
  位置，再写 `chamfer_*`**。在还要车掉的余量上倒角会被后续车削整条切掉，
  末态就少一条倒角，而重演不会报错（动作本身合法）。判断顺序看端面目标：
  本序 face_end 的 target_length 就是该端成品位置。
- "保证总长"车哪一端：优先车**图纸基准端**（后续孔、槽以该端面标注距离的
  那一端），让基准面先到成品位置；另一端留给"精车另一端面"。端面车错一端，
  所有以该端面为基准的槽 / 孔都会整体偏一个余量。
- 特征标注"距某端面 X"指的是**成品**端面。以端面为基准的内槽 / 径向孔，
  要放在该端面**最后一次车削之后**：后续序若还要 face_end 同一端，特征会
  随端面整体偏一个余量，而重演不会报错。要么本序先把该端面车到成品位置，
  要么把特征写到那次车端面之后；不要靠"加余量"硬补，静态查不出补偿对不对。
- 「倒头 / 调头」表示装夹端翻转：后续描述的"左端 / 右端"以**当前实体**为准，
  z_ref 要按翻转后的自由端重选，不能沿用倒头前的端面。拿不准时先看上一序
  加工的是哪一端，本序的自由端就是另一端；并在 note 写明本序装夹哪端。
- 「用 φX 螺纹及螺纹端面锁紧定位 / 以 φX 端面定位」与「以 φX 定位夹紧」同义：
  φX 段所在的那一端是**夹持端**，本序的 turn / taper / face_end 全部写在另一端。
- 精车外圆没写长度（如"精车外圆至 φ39"）表示车全长，from/to 要覆盖当前
  全长，不要只写靠某一端的 20mm。
- 槽 / 径向孔的轴向位置按图纸基准（通常是某个端面到该特征的距离）算，
  不要用当前长度的中点倒推。
- 文本说「注意孔与润滑槽的相对位置 / 同轴」时，槽中心与径向孔中心取同一
  轴向坐标：孔位由「距某端面 X」给出，槽中心就用同一个 X、同一个 z_ref；
  不要因为槽宽 24 就把槽在总长里居中。
- 一个动作的 source 取它**最不确定**的来源：有 assumption → assumption；
  否则有 derived → derived；全是原文直给 → text。只要用了假设，动作上必须写
  assumption:"A#"，不能只写在 note 里。
- **assumption 字段只属于 action**；工序对象只允许 no / name / kind / actions
  （以及下面「超出动作词表」里的 unsupported / unsupported_reason）。
  不要写 `"ops": [{"no": 4, "assumption": "A4.2", ...}]`，也不要给 kind 或
  actions 顶层加 assumption——那会直接触发 schema 的「未定义字段」。
- **超出动作词表**：词表已覆盖回转车削、平面铣削（铣六方 / 铣两扁 / 铣键槽）、
  偏心轴颈、滚齿与台阶根部圆角。原文要求铣削时**不再是超出范围**：按 R32–R34
  用 mill_hex / mill_flats / mill_keyway 建，也不许拿 turn_outer 把整段车小来
  「近似」铣（那会在轴上留整圈台阶）。只有原文要求插齿、磨齿、拉削、电火花时
  才算超出：这一序写成
  `{"no": "10", "name": "插齿", "kind": "neutral", "actions": [],
    "unsupported": true, "unsupported_reason": "原文含「插齿」…"}`
  （kind 必须 neutral，actions 必须空），整件按 out_of_scope 判；工序名/原文
  对不上的 unsupported 会被审计打回，这是防「做不出来就标超出范围」的后门。
  攻螺纹、线切割不适用这一条：成品模型本来就不含牙型，按 R1–R4 写 neutral；
  滚齿若原文给出了齿轮基本参数，则用 hob_gear 建齿廓（见下），没有参数时按 R2
  记 neutral。
- 提交前逐条机械自检：source 不是 pending 的动作，必填数值字段必须都是数字，
  不能为 null。null 只属于 pending。所以「见平即可」这类没有数值、又不改变几何的
  动作，**整条省略**；不要用 pending 占位（会变成未执行动作，结论 incomplete）。
- assumption 的 scope：
  execution  不影响成品几何（如"按通孔处理"），默认执行；
  geometry   影响几何（如油孔角向），重演需 --apply-geometry；
  visual     只影响外观/未注倒角（如 C1），重演需 --apply-visual。
- 钻孔/镗孔原文只给直径、没给深度：若后续精镗要求贯通，用 through=true 并写
  execution 假设；不要自己编一个深度还标成 text。
- 含"拉深…槽"的工序整条 kind 记 quasi_removal，不是 removal。
'''

OPS_HELP = '''\
动作词表（只能从这里选 type；字段名必须与 schema 一致）：
  turn_outer    车外圆   dia, z_ref, from, to
  turn_taper    车锥面   dia_start(from 端), dia_end(to 端), z_ref, from, to
  turn_arc      R 圆弧过渡 dia_start(from 端), dia_end(to 端), radius(R), z_ref,
                           from, to（from/to 括住整个过渡段，含较小直径的直段）
  fillet_outer  台阶根部圆角 dia(小圆柱), shoulder_dia(台阶端面外径), radius(R),
                           side(+Z 小圆柱在端面 +Z 侧 / -Z), z_ref[, at]
  turn_eccentric 车偏心轴颈 dia, offset_y(+Y 偏心量), z_ref, from, to
  mill_hex      铣六方   across_flats(对边宽), z_ref, from, to
  mill_flats    铣两扁   across_flats(对边宽), z_ref, from, to
  mill_keyway   铣键槽   dia(该段轴径), depth(槽深), width(槽宽), z_ref, from, to
  hob_gear      滚齿     module, teeth, pressure_angle_deg, tip_dia, root_dia,
                           z_ref, from, to
  face_end      车端面   side(+Z/-Z), target_length
  drill         钻孔     dia, through=true；或 dia, z_ref, from, to
  bore          镗孔     同 drill
  groove_inner  内孔槽   dia(槽底), bore_dia, width, z_ref, center_offset
  chamfer_outer 外圆倒角 dia(外圆), c(倒角值), z_ref
  chamfer_inner 内孔倒角 dia(孔径), c, z_ref
  countersink   坡口/锪孔 dia(孔径), dia_max(坡口最大直径), angle_deg(锥角全角), z_ref
  radial_hole   径向孔   dia, depth, z_ref, center_offset, angle_deg, start_dia

坐标约定：Z 为工件轴。z_ref = right_face 时偏移从当前右端面向材料内为负；
left_face 时从左端面向右为正。能写成端面相对坐标就不要写绝对 z——毛坯在
模型里居中，绝对坐标会随装夹变化。每一步的端面由重演引擎按当前实体算。

符号自检（每写一个 turn_outer / turn_taper 都要看）：left_face 的 from/to
不能两个都 <= 0；right_face 的 from/to 不能两个都 >= 0。整段落在端面外侧
时，重演会报「与实体不相交」。「倒头 / 调头」只改变哪一端是自由端，不旋转
模型坐标；倒头后按**当前实体的 ZMin / ZMax** 重选 z_ref，不要沿用手册文字里
的「左端 / 右端」字样，也不要把同一序的动作混用 left_face 与 right_face
还配错符号。
  虚构示例（只示意符号，不是任何一件数据集）：毛坯 z=0..40，先夹右端，
  left_face 车 φ30 的 0..6、φ40 的 6..13；倒头夹 φ30 后车右端到总长 36，
  再车右端 φ25：face_end +Z target_length=36，turn_outer φ25 可写
  left_face 13..36，或等价的 right_face -23..0；不要写成 left_face 13..-23。

几处容易写错的通用口径：
- 外圆上的环形槽用 turn_outer：dia 写槽底直径，from/to 只覆盖槽宽，z_ref 写基准端面。
  groove_inner 只用于内孔槽；把外圆槽写成 groove_inner 会切出一个内腔，不是外圆槽。
- 退刀槽没给轴向位置时放在两段直径的台阶处（R26）：先看相邻段有没有被原文点名
  长度（「保外圆 φX 总长 L」「φX 外圆处长度 L」），槽必须放在该段之外，不能把
  它的长度吃掉；两段都没点名时优先放较大直径段一侧。不要 pending 跳过。
- 「粗车外圆至 φA，长 L1；继续车外圆至 φB，长 L2」是**同一自由端**的两刀：
  第二刀紧接第一刀向材料内延伸，不是换到另一端。left_face 时写 0..L1、
  L1..L1+L2；right_face 时写 -L1..0、-(L1+L2)..-L1。
- 「倒头夹已加工外圆 φA」表示本序加工**另一端**：上一序已把一端车到 φA，
  本序就车剩下的另一端；不要把上一序那一端再车一遍，也不要因为倒头就交换
  坐标轴的左右。先按当前实体算出另一端还剩多长，再用 face_end 和 turn_outer
  把它做到总长/目标直径。
- 「以 φX 外圆定位夹紧（垫铜皮）」同样是**夹具信息**：本序夹住已经车好的
  φX 段，加工的是另一端。先回看 φX 是哪一序、在哪一端车出来的；被夹住的
  那一端不是本序的自由端，本序的 turn_outer / turn_taper 应写在另一端。
  不要因为句中先说「φX」就把本序动作写到 φX 所在端。
- 文本写「车…锥度」时用 turn_taper，锥面是一个独立特征，不要拆成多段 turn_outer
  （拆段会在锥面上留下台阶）。dia_start 对应 from 端、dia_end 对应 to 端；from/to
  写反时两个直径也要跟着换。原文只给一端直径时，另一端取该处当前外径，标 derived
  并在 note 写推导；锥面的起止 / 长度 / 角度原文没给、又推不出来时按 R15 记 pending，
  不要自己编一个角度或长度。**pending 也要保留 turn_taper 这条动作本身**（缺的
  from/to 写 null），不要删掉；删掉等于把锥面这个特征从工艺里抹掉。
- 锥面长度不能拿相邻段凑：同一序里 φX 段的长度、工件总长、槽宽都不是锥面长度。
  只有原文明确写「锥面长 / 锥度比 / 角度」或能从两个明确坐标点直接相减时，才写
  derived；否则 pending，并在 note 写「原文未给锥面长度/角度」。
- 原文写「R5 连接圆弧 / 圆弧过渡」时用 turn_arc，不要用 turn_taper 或多段 turn_outer
  近似（近似会在弧面上留台阶）。dia_start/dia_end 是 from/to 两端的直径，radius 是
  圆弧半径；from/to 括住**整个过渡段**，圆弧自动贴住较大直径那一端，剩下的小直径
  部分就是直段（例：过渡段轴向 5 = 2mm 直段 + 3mm R5 圆弧，from/to 跨度写 5 即可）。
  R 值原文没给、过渡段长度又推不出来时按 R15 记 pending。
- 原文写「R1 / R2 根部圆角」「与 φX 连接处车 R」时，用 fillet_outer：dia 是相邻的
  小圆柱直径，shoulder_dia 是台阶端面外径，radius 是 R 值，side 表示小圆柱在端面
  哪一侧（台阶根部朝向），z_ref/at 定位台阶端面。**圆角是保留材料**：相邻小圆柱的
  车削必须停在切点（端面 ± radius），把根部月牙余料留给圆角动作；整段先车到 φdia
  再倒圆，根部已无料，重演会报「根部没有料可倒圆」。不要用 turn_arc（那是两段外圆
  之间的凸过渡），也不要拆成锥面（弧上留台阶）。
- 原文写「铣六方 41×41 / 铣成六方」时用 mill_hex：across_flats 是对边宽，z_ref/from/to
  给六方段的轴向范围。对角圆 = 对边宽 / √3，只是校核，不写进动作。六方角向（本实现
  取扁面法向 +X）原文通常不给，属于角向约定：动作标 assumption（scope=geometry）。
- 原文写「铣两扁 / 铣扁平 / 对边 X」时用 mill_flats：across_flats 是对边宽，
  z_ref/from/to 是扁面的轴向范围。扁面法向 ±X 同样是角向约定，按 assumption 记。
- 原文写「铣键槽 / 键槽宽 b 深 t」时用 mill_keyway：dia 是该处轴径，depth 是槽深，
  width 是槽宽，z_ref/from/to 是键槽全长的轴向范围（含两端半圆头）。本实现把键槽
  开在 +X 侧、用 A 型圆头；原文只给宽深、不给角向，这条角向约定标 assumption
  （scope=geometry）。不要用 turn_outer / groove_inner 代替。
- 原文写「车偏心轴颈 / 偏心 φd 偏 e」时用 turn_eccentric：dia 是偏心颈直径，
  offset_y 是偏心量（+Y 方向），z_ref/from/to 给偏心段的轴向范围。
- 原文写「滚齿 / 插齿」并且给出齿轮基本参数（模数 m、齿数 z、压力角 α、齿顶圆、齿根圆）
  时，用 hob_gear 在本序生成齿廓；齿坯外径必须已经在本序之前精车到齿顶圆，from/to
  是齿宽的轴向范围。原文只有「滚齿」没有参数（成品模型本来不含齿廓）时仍按 R2 记
  neutral、不写动作。缺 m/z/α/齿顶圆/齿根圆时按 R15 记 pending；α 不得默认 20°，
  齿顶圆 = m(z+2) 只能作为校核，不能把推算值标成 text。
  **齿宽 = 图样/工序给的齿宽，通常就是工件总长；端面倒角（C1/C2）在齿宽的两端各吃掉
  一圈，但齿宽不因此缩短。** 不要把 from/to 缩到「倒角之后还剩的 φ齿顶圆柱面」——
  缩进去会在两端各留一圈没滚齿的光环，齿根圆、倒角锥面都会对不上；滚齿动作要覆盖
  0..总长（以当前端面为基准）。
- 「倒六方左 / 右端面 30°角（端面处 R18.5，倒锥轴向宽 3.3）」倒的是**六方段自己的
  端面**，不是工件端面：锥面一头在该六方端面上（R18.5），另一头到六方对角圆
  （对边宽 / √3，对边宽取「铣六方 42」的那个数），轴向宽 3.3。z_ref 仍用工件端面，
  偏移 = 六方端面到该工件端面的距离（由同序已车的螺纹长 + 槽宽等推出）。工件两端
  各一条，分别写在描述左 / 右六方端面的那一序；把第一条放到工件端面（偏移 0）会
  在零件端头多出一圈锥面、六方根部反而没有倒锥（接头 run3 工序 2 就是这样）。
- 「保证长度为 X」不带「总长」时，X 是本序成形的那一整段**从加工端面量起**的长度，
  同序的切槽算在这段里：φ8 螺纹段 + 宽 2 的 φ6.5 切槽，保证长度 10.5 → φ8 车
  8.5、槽占 8.5..10.5，不是 φ8 车 10.5、槽再往外排。同理「保证总长 X 及尺寸 L」
  里的 L 是本序点名特征（如六方段、偏心部分）的轴向长度，不是总长余量。
- 锥管螺纹 / 外圆锥面的大端朝**材料内**、小端朝**自由端**（板牙从自由端套入），
  C 倒角倒在小端外圆缘上：「锥面长 16、保证锥螺纹长 15、倒角 C1」表示 16−15=1
  是端部倒角段——锥面占距端面 1..17，0..1 是 φ小端圆柱、在其上倒 C1。
- 毛坯是非回转截面（六方钢 / 方料）时，**原文没点名直径的段保持毛坯截面**：不要
  为了给槽找台阶或「统一外圆」把六方杆身车成某个圆柱（会铣掉六方的六个面）；槽
  的台阶就是「六方 → 点名小直径」这种截面变化。已经在六方料上的杆身也不再铣六方。
- **后续要铣六方的段落，在铣之前保持毛坯外圆**（六方是从不小于对角圆 AF/cos30°
  的圆柱上铣出来的）：本序只能倒它端面的 30° 锥、开几毫米宽的退刀槽，不要把这段
  「先车小」。也不要为了「给后续工序准备坯料 / 留余量」多写车削——**本序只做原文
  这一序点名的特征**。接头 run7 工序 3 把 z=17..40 的 φ50 六方段整段车成 φ21.27
  （自称「为铣六方 42 和锥螺纹准备坯料」），六方没了，体积 −58.8%。
- 「保外圆 φX 总长为 L」「车 φX 外圆处长度尺寸为 L」指**该 φX 段**的长度，不是
  工件总长；只有原文写「工件总长 / <零件名>总长」（如「保证××总长为 L」）时，
  face_end 的 target_length
  才取总长。段长只体现在 turn_outer 的 from/to 上，**不要为段长单独加一条
  face_end**：`face_end target_length=10` 会把整根轴切到 10mm。车端面只会让总长
  变小，后面的工序不可能再把总长从 10 改回 30。中间序的当前总长由上一序决定；
  不要为了让后面的「保证总长」好写，提前把成品总长加到当前序上。
- 有工艺凸台时，"距端面 X"按凸台根部的**有效端面**理解；凸台用 turn_outer 车出：
  right_face 时 from=-凸台长、to=0（向材料内为负），left_face 时 from=0、to=凸台长。
  凸台上的倒角随凸台切除，成品上没有，不建模。
- 两端凸台要分别切：先 face_end 到「终长 + 另一端凸台长」，再 face_end 到终长；
  两个 target 都写终长会从一端一次切掉两个凸台的长度。
- 文本给了 C 值（如 C2）就用该值倒最终外圆/内孔缘；粗车序倒的角若被后续磨面切小，
  在最后一道加工该端面的工序之后按同值补倒；只有完全没给 C 值才用未注 C1。
- 倒角 / 内倒角 / 坡口的 z_ref 只用来选**在哪个端面**倒（left_face = ZMin 端，
  right_face = ZMax 端），不是量长度用的坐标基准：右端面的倒角写 right_face，即使
  同一序的 turn_outer 是用 left_face 偏移写的，也不要为了「凑到 z=100」给倒角写
  left_face——算子会真的倒到左端，再倒第二次时端面外径已被第一个倒角削掉 C，报
  「与端面处当前外径不符」。
- turn_outer 只能把直径车小：dia 比该段的当前外径大时，刀具体整段落在实体外，
  重演记成零去除（不报错，只在末态体积/圆柱面上露馅）。所以螺纹段一开始就按
  名义大径车（R9：M20 → φ20），不要先车 φ19.7、再在后面某序写「车到 φ20」——
  那一步什么也切不掉。
- 原文写「倒坡口 120° / 锪孔 / 控制坡口最大直径 φX」时用 countersink：dia 是
  原孔径、dia_max 是坡口最大直径、angle_deg 是锥角**全角**（120° 就写 120，不是
  半角）；深度由这三个数自动算出。不要用一段 turn_outer 把孔口扩大来代替——那会
  留下一个成品上没有的台阶，锥面也配对不上。
- 同一特征在粗/精工序出现两个距离（如 4.5 与 4），差值就是端面余量；"磨端面保证
  尺寸 X" 若 X 小于总长且对应某特征，X 是该特征到端面的距离，不是总长。
- 「距端面 X 处切槽，槽宽 W」里的 X 是端面到槽**近壁**的距离，不是槽心：槽占
  X..X+W。right_face 时 from=-(X+W)、to=-X；left_face 时 from=X、to=X+W。
  这一刀若在端面磨削之前切，两个偏移都要加上该端面的磨削余量。只有原文明确写
  「槽中心距端面 X」或 R17 的孔槽同轴给出中心时才按槽心算。
- 槽必须留在原文写「切槽 / 拉深 / 润滑槽」的那一序，不要为了避开端面余量把它
  挪到后面的磨序；以后端面还要车时，按 R18 先车端面或补偿，不是换序。
- 同一端面在多道磨序出现时，按各自的约束分别算去除量：一道「保证特征距离 X」
  只去掉特征差值（如 4.5−4=0.5），另一道「保证总长 L」再磨到总长；不要把
  总余量全放在一道，否则中间态总长不对。
- 中心孔 A2/A2.5/B2.5 只定位，按 R3 不写 drill 动作；写了中间态会多出一个成品
  上没有的孔。
- 「外圆车至 φX」没写长度时，覆盖**当前全长**（一端面到另一端面），不要只车有效
  长度或中间一段；原文给了长度（如"长 20mm"）或写"接上序 / 接工序 N"时按原文
  范围。只车一段会在未车处留下一圈毛坯，后续磨外圆虽能去掉，中间态不对。

来源（source）：
  text       原文直接给了这个数；
  derived    由原文几个数推出（必须在 note 写推导式）；
  assumption 规则/常识补的（必须引用 assumptions 里的 id，并写 scope）；
  pending    缺值且不该猜，必须写 note 说明缺什么；重演跳过。

毛坯已经达到某道工序的目标尺寸时（如毛坯内孔/外圆已经是粗车尺寸、端面已经
是总长）：该道次仍按原文保留，给动作加 "allow_empty": true，note 写明"毛坯
已到尺寸，本刀不改变几何"；不要删掉这道工序，也不要因为它切不到料就改成
pending 或编一个别的尺寸。

kind 判据（几何是否改变）：
  neutral       热处理/划线/检验/入库/下料/锻造/探伤/标记，或独立成序的中心孔；
  quasi_removal "拉深…润滑槽"这类文本按成形描述、几何上按去除表达的工序；
  removal       其余改变几何的工序。

格式样例（虚构零件，只示意字段，不是任何一件数据集的答案）：
{
  "assumptions": [{"id": "A1", "text": "原文未给孔深，按通孔处理", "scope": "execution"}],
  "ops": [
    {"no": "1", "name": "下料", "kind": "neutral", "actions": []},
    {"no": "2", "name": "车", "kind": "removal", "actions": [
      {"type": "turn_outer", "dia": 30, "z_ref": "right_face",
       "from": -40, "to": 0, "source": "text", "note": "车外圆至 φ30"},
      {"type": "drill", "dia": 10, "through": true,
       "source": "assumption", "assumption": "A1", "note": "通孔"}
    ]}
  ]
}
'''


def build_ops_task(part, schema_text, rules_text, blank_info):
    blank_line = json.dumps(blank_info, ensure_ascii=False) if blank_info else '（先调用 probe_blank_geometry）'
    return (
        '你是机加工工艺规程解析助手。工件：%s。\n\n'
        '任务：只根据工艺规程原文和**毛坯**几何，输出一份可执行的 operations JSON。'
        '这份 JSON 会被确定性重演器逐步布尔减，先写中间 STEP，最后才与留出成品比对；'
        '所以不要输出建模脚本，也不要调用任何成品几何。\n\n'
        '步骤：\n'
        '1. 调用 read_process_text 读取原文；\n'
        '2. 调用 probe_blank_geometry 读取毛坯几何；\n'
        '3. 输出符合下面 schema 的 operations JSON。\n\n'
        '%s\n'
        '%s\n'
        '硬性要求：\n'
        '- ops 的条数、顺序、no、name、kind 必须与原文逐行一致；\n'
        '- neutral 工序 actions 必须是 []；removal / quasi_removal 至少一个 action；\n'
        '- 每个 action 的 source 必须是 text/derived/assumption/pending 之一；'
        'assumption 必须引用 assumptions 里的 id；\n'
        '- 毛坯实测值可以用于确定 stock、装夹基准和第一刀的起点，但**不能**把毛坯'
        '尺寸写成成品尺寸；\n'
        '- stock 填 probe_blank_geometry 返回的 part_file（如 毛坯_X.step）；\n'
        '- schema_version / part / plan_sha1 可以由 harness 回填；ops 与 assumptions 必须完整；\n'
        '- **只输出 schema 定义的字段**：action 只准写 type 和该 type 列出的参数'
        '（外加 source/note/allowed 等 schema 明列的通用字段）。不要自造解释字段'
        '（如 kind_note、reason、comment）；要解释就写进 note。\n'
        '- 最终答案只给 JSON 字符串（不要 markdown 围栏、不要解释），交给 final_answer。\n\n'
        '毛坯几何（上一轮工具结果）：\n%s\n\n'
        '解析规则：\n%s\n\n'
        'JSON Schema：\n%s'
    ) % (part, OPS_PROVENANCE, OPS_HELP, blank_line, rules_text, schema_text)


# ---------------------------------------------------------------- 结果检查

def extract_json(text):
    text = text.strip()
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    a, b = text.find('{'), text.rfind('}')
    if a < 0 or b < a:
        raise ValueError('回复里找不到 JSON 对象')
    return json.loads(text[a:b + 1])


def plan_byte_check(obj, src_lines):
    """B 项：按 src/write_plan.py 的版式逐行还原，必须与原文逐字节一致。"""
    rebuilt = []
    for o in obj.get('ops', []):
        name = o.get('name', '')
        rebuilt.append('%-4s' % o.get('no', '') + name
                       + ' ' * (8 - 2 * len(name)) + o.get('text', ''))
    return rebuilt == src_lines, rebuilt


def print_byte_diff(rebuilt, src_lines):
    for i, (a, b) in enumerate(zip(rebuilt, src_lines), 1):
        if a != b:
            print('    首个差异在第 %d 行：' % i)
            print('      还原：%r' % a[:100])
            print('      原文：%r' % b[:100])
            break
    if len(rebuilt) != len(src_lines):
        print('    行数不同：还原 %d，原文 %d' % (len(rebuilt), len(src_lines)))


# ---------------------------------------------------------------- 试跑与修表

def _fmt(x):
    if x is None:
        return '?'
    return ('%.3f' % x).rstrip('0').rstrip('.')


def format_state(s):
    if not s:
        return '（无状态）'
    return ('体积 %.3f mm3，z=%.3f..%.3f（长 %.3f），'
            '左端 端面处外径 %s / 内径 %s，右端 端面处外径 %s / 内径 %s'
            % (s['volume'], s['z_min'], s['z_max'], s['length'],
               _fmt(s['left_outer_dia']), _fmt(s['left_inner_dia']),
               _fmt(s['right_outer_dia']), _fmt(s['right_inner_dia'])))


def format_dryrun_feedback(dry):
    """把 replay --no-oracle 的报告压成模型能直接用的修表说明。

    只含上一版 JSON 自己重演出来的状态，不含成品 STEP 的任何信息。
    """
    lines = ['试跑结论：失败 %d 条，跳过 %d 条，空操作 %d 条。'
             % (dry['failed_count'], dry['skipped_count'], dry['no_op_count'])]
    failed = [a for a in dry['actions'] if a.get('status') == 'error']
    if failed:
        lines.append('')
        lines.append('失败动作（必须修正）：')
    for a in failed:
        lines.append('- 工序 %s 第 %s 条 %s：%s'
                     % (a['op_no'], a['action_index'], a['action'].get('type'),
                        json.dumps(a['action'], ensure_ascii=False)))
        lines.append('  错误：%s' % a.get('error'))
        lines.append('  执行到这里时：%s' % format_state(a.get('state')))

    skipped = [a for a in dry['actions'] if a.get('status') == 'skipped']
    if skipped:
        lines.append('')
        lines.append('未执行动作（pending 可以保留，但要确认它不是几何必需的）：')
    for a in skipped:
        lines.append('- 工序 %s 第 %s 条 %s：%s'
                     % (a['op_no'], a['action_index'], a['action'].get('type'),
                        a.get('reason')))

    lines.append('')
    lines.append('逐序状态（上一版 JSON 重演后的真实实体）：')
    for op in dry['ops']:
        lines.append('- 工序 %s %s：%s'
                     % (op['no'], op['name'], format_state(op.get('state'))))

    final = (dry.get('final') or {}).get('state')
    if final and final.get('cylinders'):
        lines.append('')
        lines.append('末态圆柱面（直径，轴向 from..to）：')
        lines.append('  ' + '；'.join(
            'φ%s %.3f..%.3f' % (_fmt(c['dia']), c['from'], c['to'])
            for c in final['cylinders']))
    return '\n'.join(lines)


def build_ops_repair_task(base_task, prev_obj, feedback, round_no):
    return (
        '%s\n\n'
        '=== 修表第 %d 轮 ===\n'
        '上一版 operations 已从毛坯试跑过（**没有**使用成品 STEP）。'
        '报告如下：\n\n%s\n\n'
        '上一版 operations JSON：\n%s\n\n'
        '请只修正报告指出的动作，输出**完整**的新版 operations JSON。\n'
        '修表原则：\n'
        '- **工序骨架由原文决定，不许新增、拆分、合并或重排**：原文一序就只能'
        '是一条工序，工序号与工序名必须与原文逐行一致。不要为了把「倒六方」'
        '单独放一刀就写出 3 和 3b，也不要把动作挪到别的工序号上——那会立刻报'
        '「工序条数/工序号不一致」，而且后面所有端面坐标都跟着错。\n'
        '- 报告里的「执行到这里时」是错误发生前的真实实体；z_ref 必须按这个'
        '实体重选，尤其注意「倒头」后自由端已经换了。\n'
        '- 「布尔差没有去除材料」通常是端面/坐标写反、目标尺寸已经达到，'
        '或刀具体落在实体外；若确认是毛坯已到该道次的目标尺寸，给该动作加 '
        'allow_empty:true（不要删动作、不要改尺寸）。\n'
        '- 「外圆/内孔还没车到该尺寸」是工序顺序错了：先车到尺寸，再倒角。\n'
        '- 「目标总长大于当前」是 side 或 target_length 写反了。\n'
        '- 若中途某序 face_end 的 target_length 明显小于原文总长（例如原文\n'
        '  总长 30、某段长 10，却写了 target_length=10），先检查是不是把\n'
        '  「某段长」当成工件总长；这会把后面的整根轴一次截短，后续所有\n'
        '  端面相对坐标都跟着错。\n'
        '- 同一工序里有一条动作失败时，整条工序的端面/坐标系都要复核，'
        '不要只改失败的那一条——同一序里写反的 face_end 不会报错，但会把'
        '后续所有端面相对坐标整体带偏。\n'
        '- 报告没报错不等于数值对：对照原文写明的总长、直径、槽位/孔位，'
        '逐序核对 report 里的长度和端面处直径；发现偏差就改。\n'
        '- 「距端面 X 处切槽，宽 W」里 X 是端面到槽**近壁**的距离，不是槽心：'
        'right_face 时 from=-(X+W)、to=-X；别把 X 当中心再加减半个槽宽。\n'
        '- 同一端面有多道磨序时按各自约束分余量：一道保证特征距离（如 4.5→4，'
        '只去 0.5），另一道保证总长（如 120）；不要把所有余量放在一道。\n'
        '- 不要为了消除报错而删掉原文要求的动作，也不要编造原文没有的数值；'
        '缺值仍按规则 pending。\n'
        '- 若报「未定义字段」：把多余字段整个删掉，不要改成 null；'
        '解释性内容只能写进 note。\n'
        '- 若某动作是 pending 且「见平/见光即可」没有尺寸：整条删掉，'
        '不要留下未执行动作；它本来就不改变几何。\n'
        '- 只输出 JSON 字符串，不要 markdown 围栏、不要解释。'
    ) % (base_task, round_no, feedback,
         json.dumps(prev_obj, ensure_ascii=False, indent=2))


def parse_text_ops(text):
    """把工艺规程逐行切成 no / name / text 骨架（与 write_plan 的版式一致）。

    逐序生成时骨架由 harness 持有，模型不再负责抄全文；这样也不会因为
    「工序号/名称/内容」抄错而污染后续的实体状态。
    """
    ops = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = re.match(r'^(\d+)\s+(\S+)\s+(.*)$', line)
        if not m:
            raise ValueError('无法切分工序行：%r' % line)
        ops.append({'no': m.group(1), 'name': m.group(2),
                    'text': m.group(3), 'line': line})
    return ops


def format_blank_state(blank):
    """把 probe_blank_geometry 的结果压成逐序提示词里的初始实体摘要。"""
    if not blank or blank.get('error'):
        return '（毛坯几何不可用）'
    z = blank.get('bbox_z_mm') or [None, None]
    lines = ['毛坯：体积 %.3f mm3，z=%s..%s（长 %s）'
             % (blank.get('volume_mm3') or 0.0,
                _fmt(z[0]), _fmt(z[1]), _fmt(blank.get('bbox_mm', {}).get('z')))]
    cyls = blank.get('cylinders') or []
    if cyls:
        lines.append('毛坯圆柱面：' + '；'.join(
            'φ%s %s..%s' % (_fmt(c.get('dia_mm')),
                            _fmt(c.get('from_mm')), _fmt(c.get('to_mm')))
            for c in cyls))
    return '\n'.join(lines)


def blank_state_dict(blank):
    """把 probe_blank_geometry 的结果转成 state_snapshot 同形的字典。"""
    z = (blank or {}).get('bbox_z_mm') or [None, None]
    cyls = (blank or {}).get('cylinders') or []
    left = right = None
    for c in cyls:
        if z[0] is not None and abs(c.get('from_mm', 0) - z[0]) <= 0.2:
            left = c.get('dia_mm')
        if z[1] is not None and abs(c.get('to_mm', 0) - z[1]) <= 0.2:
            right = c.get('dia_mm')
    return {
        'volume': (blank or {}).get('volume_mm3'),
        'z_min': z[0], 'z_max': z[1],
        'length': ((z[1] - z[0]) if z[0] is not None and z[1] is not None
                   else None),
        'left_outer_dia': left, 'right_outer_dia': right,
        'cylinders': [
            {'dia': c.get('dia_mm'), 'from': c.get('from_mm'),
             'to': c.get('to_mm')} for c in cyls],
        'cones': [],
    }


def _advance_face_ends(zmin, zmax, act):
    """按 face_end 的 target_length 推进当前实体两端，返回新的 (zmin, zmax)。

    同一序里先车端面、再按 left_face/right_face 写 turn 时，turn 的偏移是相对
    **车完之后的**端面算的。用 state_before 的两端去换算会把端面车掉的量漏掉，
    run37 工序 3 的 φ33 段因此多算了 3mm，检查没拦住。这里按动作顺序模拟。
    """
    if act.get('type') != 'face_end':
        return zmin, zmax
    if zmin is None or zmax is None:
        return zmin, zmax
    try:
        target = float(act.get('target_length'))
    except (TypeError, ValueError):
        return zmin, zmax
    side = act.get('side')
    if target <= 0 or target > (zmax - zmin) + 0.3:
        return zmin, zmax
    if side == '-Z':
        return zmax - target, zmax
    if side == '+Z':
        return zmin, zmin + target
    return zmin, zmax


def _clamped_end(op_text, state):
    """从原文和当前实体判断夹持端，返回 (原文片段, φX, 'left_face'|'right_face')。

    夹持端判断不出来（φX 不在实体上、或两端都有同径）时返回 None。
    """
    # 直径前的 φ 必须是匹配的一部分：`[^。；;]{0,12}` 会把 "φ2" 一起吃掉，
    # 只剩个位数字（run40 工序 3 就因此把 φ24 读成 φ4，整条夹持端检查失效）。
    m = (re.search(r'以\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,20}定位夹紧',
                   op_text or '')
         or re.search(r'倒头夹[^。；;]{0,12}?φ\s*(\d+(?:\.\d+)?)',
                      op_text or '')
         # 「用 M8 螺纹及螺纹端面锁紧定位」：螺纹那端就是夹持端（调整偏心轴
         # run7 把偏心段写到 M8 端上，端面也切在夹持端，整件反过来）。
         or re.search(r'用\s*M\s*(\d+(?:\.\d+)?)\s*螺纹[^。；;]{0,10}锁紧定位',
                      op_text or '')
         or re.search(r'夹[^。；;]{0,8}?φ\s*(\d+(?:\.\d+)?)'
                      r'[^。；;]{0,8}?外圆', op_text or ''))
    if not m:
        return None
    dia = float(m.group(1))
    zmin, zmax = state.get('z_min'), state.get('z_max')
    ends = set()

    def near(a, b):
        return a is not None and b is not None and abs(a - b) <= 0.3

    if near(state.get('left_outer_dia'), dia):
        ends.add('left_face')
    if near(state.get('right_outer_dia'), dia):
        ends.add('right_face')
    for c in state.get('cylinders') or []:
        if not near(c.get('dia'), dia):
            continue
        if zmin is None or zmax is None:
            continue
        mid = 0.5 * (zmin + zmax)
        c_from, c_to = c.get('from'), c.get('to')
        if c_from is None or c_to is None:
            continue
        ends.add('left_face' if (c_from + c_to) / 2.0 <= mid
                 else 'right_face')
    if len(ends) != 1:
        return None
    return m.group(0), dia, next(iter(ends))


def check_clamped_end(op_text, actions, state):
    """逐序状态检查：原文以 φX 定位夹紧时，本序动作不能写在 φX 所在端。

    run33 的工序 5：当前实体右端是 φ20，原文「以 φ20 定位夹紧」，模型却
    继续把 φ18 / 锥面写到 right_face，夹持端和自由端混了。R24 只写在提示词里
    时模型仍会违反；逐序模式手里有真实状态，可以直接按状态判。
    """
    found = _clamped_end(op_text, state)
    if not found:
        return []
    matched, dia, clamped = found
    free = 'right_face' if clamped == 'left_face' else 'left_face'
    cur_min, cur_max = state.get('z_min'), state.get('z_max')
    bad = []
    for k, act in enumerate(actions or [], 1):
        typ = act.get('type')
        if typ == 'face_end':
            if {'+Z': 'right_face', '-Z': 'left_face'}.get(
                    act.get('side')) == clamped:
                bad.append((k, typ))
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, act)
            continue
        if typ in ('chamfer_outer', 'chamfer_inner'):
            # 倒角的 z_ref 只定「朝哪一侧的缘」，中间台阶上的倒角也这么写；
            # 只有倒在该端**外缘**（直径 = 该端外径）才算写到夹持端。
            if act.get('z_ref') != clamped:
                continue
            try:
                cdia = float(act.get('dia'))
            except (TypeError, ValueError):
                cdia = None
            outer = _face_outer_dia(
                state, '-Z' if clamped == 'left_face' else '+Z')
            if cdia is None or (outer is not None
                                and abs(cdia - float(outer)) <= 0.3):
                bad.append((k, typ))
            continue
        if typ == 'groove_inner':
            try:
                off = float(act.get('center_offset'))
            except (TypeError, ValueError):
                continue
            if cur_min is None or cur_max is None:
                continue
            zc = (cur_min + off if act.get('z_ref') == 'left_face'
                  else cur_max - off if act.get('z_ref') == 'right_face'
                  else None)
            if zc is None:
                continue
            if ((clamped == 'left_face' and zc <= cur_min + 1.0)
                    or (clamped == 'right_face' and zc >= cur_max - 1.0)):
                bad.append((k, typ))
            continue
        if typ not in ('turn_outer', 'turn_taper', 'turn_arc', 'turn_eccentric',
                       'mill_hex', 'mill_flats', 'mill_keyway') \
                or act.get('allow_empty'):
            continue
        try:
            a, b = float(act.get('from')), float(act.get('to'))
        except (TypeError, ValueError):
            continue
        ref = act.get('z_ref')
        if cur_min is None or cur_max is None:
            continue
        if ref == 'left_face':
            a, b = cur_min + a, cur_min + b
        elif ref == 'right_face':
            a, b = cur_max + a, cur_max + b
        else:
            continue
        lo, hi = min(a, b), max(a, b)
        # 只有真的切到夹持端面附近才算写到夹持端；从左端面起 15mm 处车
        # φ33→φ30 仍是自由端内部的加工，不能因为 z_ref=left_face 就误报。
        if ((clamped == 'left_face' and lo <= cur_min + 1.0)
                or (clamped == 'right_face' and hi >= cur_max - 1.0)):
            bad.append((k, typ))
    if not bad:
        return []
    faces = [k for k, t in bad if t == 'face_end']
    hint = ''
    if faces:
        # 车端面写到夹持端时，把正确的一刀直接算出来：目标总长只能靠自由端
        # 端面实现，新端面位置 = 另一端的 z ∓ target。
        if clamped == 'left_face':
            hint = ('要让总长变成 L，应写 face_end +Z target_length=L：新右端面'
                    ' = 当前 z_min + L = %s + L，当前右端面是 z=%s，从右端'
                    '车掉的量 = 当前总长 − L。写 -Z 会切掉夹持端已加工的 '
                    'φ%.3f 基准，后续所有相对端面的尺寸整体错位'
                    % (_fmt(state.get('z_min')), _fmt(state.get('z_max')), dia))
        else:
            hint = ('要让总长变成 L，应写 face_end -Z target_length=L：新左端面'
                    ' = 当前 z_max − L = %s − L，当前左端面是 z=%s，从左端'
                    '车掉的量 = 当前总长 − L。写 +Z 会切掉夹持端已加工的 '
                    'φ%.3f 基准，后续所有相对端面的尺寸整体错位'
                    % (_fmt(state.get('z_max')), _fmt(state.get('z_min')), dia))
    return [
        '工序原文「%s」表明 φ%.3f 在%s，本序应加工另一端（%s），但动作 %s '
        '写在了夹持端（%s）。夹住的那端不是自由端（R24）。%s'
        % (matched, dia, '左端' if clamped == 'left_face' else '右端',
           '右端' if free == 'right_face' else '左端',
           ', '.join('第 %d 条 %s' % b for b in bad),
           'left_face / -Z' if clamped == 'left_face' else 'right_face / +Z',
           hint)
    ]


def check_future_diameter_preserved(future_text, actions, state):
    """后续工序还要用到的直径段，本序不能先整段车掉。

    run35 工序 3：原文说「车另一端各部，外圆为 φ21」，模型把左端 0..23 全车成
    φ21，连 φ33 段也吃掉了；工序 4 还要「将 φ33 车至 φ30」，于是只剩 1mm 的
    φ33，重演报「目标 φ30 不小于刀具外径」。当前实体上有 φ33 段、后续原文又
    提到 φ33 时，本序的 turn_outer 就不能覆盖它超过一个槽宽。
    """
    if not state:
        return []
    dias = set()
    for m in re.finditer(r'φ\s*(\d+(?:\.\d+)?)', future_text or ''):
        dias.add(float(m.group(1)))
    if not dias:
        return []
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return []
    errors = []
    for k, act in enumerate(actions or [], 1):
        if act.get('type') == 'face_end':
            zmin, zmax = _advance_face_ends(zmin, zmax, act)
            continue
        if act.get('type') != 'turn_outer' or act.get('allow_empty'):
            continue
        target = act.get('dia')
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            continue
        try:
            a, b = float(act.get('from')), float(act.get('to'))
        except (TypeError, ValueError):
            continue
        ref = act.get('z_ref')
        if ref == 'left_face':
            a, b = zmin + a, zmin + b
        elif ref == 'right_face':
            a, b = zmax + a, zmax + b
        lo, hi = min(a, b), max(a, b)
        for c in state.get('cylinders') or []:
            d = c.get('dia')
            if not isinstance(d, (int, float)) or isinstance(d, bool):
                continue
            # 车外圆的刀具体内径就是目标直径，半径 ≤ 目标半径的圆柱面整段
            # 落在刀具里侧，切不到。run30 齿圈工序 7：内孔 φ550 被当成外圆
            # 段，要求本序 φ615 外圆车削避开它，5 轮修表都无解——错在这项
            # 检查没区分内孔和比目标还细的外圆段。
            if float(d) <= float(target) + 0.3:
                continue
            # 与端部内径吻合的圆柱面是内孔，外圆车削同样去不掉它。
            inner = (state.get('left_inner_dia'), state.get('right_inner_dia'))
            if any(isinstance(v, (int, float)) and not isinstance(v, bool)
                   and abs(float(d) - float(v)) <= 0.3 for v in inner):
                continue
            if not any(abs(float(d) - v) <= 0.3 for v in dias):
                continue
            c_from, c_to = c.get('from'), c.get('to')
            if c_from is None or c_to is None:
                continue
            overlap = min(hi, c_to) - max(lo, c_from)
            # 接刀/过渡区允许 2.5mm；再往里就是真的把后续还要用的直径段
            # 吃掉了。连杆螺钉工序后仍要车 φ52 头，参照链的 φ37 车削在过渡处
            # 压进去 2mm 是正常的（再收 0.5 的旧阈值会误报）。
            if overlap > 2.5:
                errors.append(
                    '第 %d 条 turn_outer 把 φ%.3f 段车成 φ%.3f，覆盖了其中 '
                    '%.3f mm；但后续工序原文还提到 φ%.3f，这一段必须先保留。'
                    '执行到这条动作时左端面 z=%s、右端面 z=%s，φ%.3f 段在'
                    '绝对 z=%s..%s，即 left_face 偏移 %s..%s（right_face 偏移 '
                    '%s..%s）。turn 的 from/to 要整段落在该区间之外：从左端起'
                    '刀就写 to ≤ %s，从右端起刀就写 from ≥ %s'
                    % (k, float(d), float(target), overlap, float(d),
                       _fmt(zmin), _fmt(zmax), float(d),
                       _fmt(c_from), _fmt(c_to),
                       _fmt(c_from - zmin), _fmt(c_to - zmin),
                       _fmt(c_from - zmax), _fmt(c_to - zmax),
                       _fmt(c_from - zmin), _fmt(c_to - zmax)))
                break
    return errors


def check_grind_turn_allowance(op_text, op_name, actions, state_before):
    """磨序的 turn_outer 只磨余量：区间里当前直径要已经在目标 +1.2mm 以内。

    输出轴 run8 工序 7：模型把绝对 z 当成 left_face 偏移写磨削区间（218..295
    实际是 228..305），三条磨削都落在错的位置上——φ60 磨到了中段 φ70/φ73/φ80.8
    的材料上、φ80 磨掉了 φ90 的凸缘、φ60 又磨掉了右端 φ70 段，末态 φ73 与
    φ80.8 各留一截。磨削是去 0.2~0.8mm 余量的工序，区间里当前直径比目标大
    1mm 以上就说明磨的不是那段。
    """
    if not state_before:
        return []
    # 只看工序名：精车序的原文里常写「留磨削余量 0.8」，那不是本序在磨。
    if '磨' not in (op_name or ''):
        return []
    zmin, zmax = state_before.get('z_min'), state_before.get('z_max')
    if zmin is None or zmax is None:
        return []
    cyls = []
    for c in state_before.get('cylinders') or []:
        if not all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to')):
            continue
        cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
    errors = []
    for k, dia, lo, hi in _collect_turns(actions, state_before):
        if hi - lo <= 0.2:
            continue
        worst = None
        for cd, a, b in cyls:
            if min(hi, b) - max(lo, a) <= 0.3:
                continue
            if cd > dia + 1.2 and (worst is None or cd > worst[0]):
                worst = (cd, max(lo, a), min(hi, b))
        if worst is None:
            continue
        errors.append(
            '本序第 %d 条 turn_outer 要把绝对 z %.3f..%.3f 磨到 φ%g，但这段里'
            '当前外径是 φ%g（绝对 z %.3f..%.3f）。磨序只磨 0.2~1mm 的余量，'
            '区间里当前直径比目标大 %g 就是磨的位置写错了：磨削区间要按**当前'
            '实体**已有的「φ%g + 余量」段写，left_face 偏移 = 绝对 z − %.3f。'
            % (k, lo, hi, dia, worst[0], worst[1], worst[2],
               worst[0] - dia, dia, float(zmin)))
    # 锥面同理：磨序磨的是已有锥面的余量。整段锥面都落在**同一段圆柱**内部、
    # 且这段圆柱的直径正好等于锥面大端，就是把锥面定位到圆柱中段去了。
    # 活塞杆 run8 工序 20：1:20 锥段在 left_face 965..1025，模型写成 195..255
    # ——φ49.9 段（大端 φ50.04）的起点往里 60mm，等于在成品段中间挖个锥。
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_taper':
            continue
        try:
            d0, d1 = float(a['dia_start']), float(a['dia_end'])
        except (KeyError, TypeError, ValueError):
            continue
        span = _abs_span(a, zmin, zmax)
        if not span:
            continue
        ends = []
        for z in span:
            hits = [(cd, x, y) for cd, x, y in cyls if x - 0.3 <= z <= y + 0.3]
            ends.append(max(hits) if hits else None)
        lo_end, hi_end = ends
        if not lo_end or not hi_end:
            continue
        if (abs(lo_end[0] - hi_end[0]) > 0.1
                or abs(lo_end[1] - hi_end[1]) > 0.5
                or abs(lo_end[2] - hi_end[2]) > 0.5):
            continue
        if abs(lo_end[0] - max(d0, d1)) > 0.5:
            continue
        errors.append(
            '本序第 %d 条 turn_taper（φ%g→φ%g，绝对 z %.3f..%.3f）整段都落在'
            '同一段 φ%g 圆柱（绝对 z %.3f..%.3f）内部，而且锥面大端正好等于'
            '这段圆柱的直径——锥面定位到成品段的中段去了。锥面的两端必须各接'
            '一个特征（另一段圆柱的端面、倒角后的端面），磨序应当磨在**当前'
            '实体**已有的那条锥面上（left_face 偏移 = 绝对 z − %.3f）。'
            % (k, d0, d1, span[0], span[1], lo_end[0], lo_end[1], lo_end[2],
               float(zmin)))
    return errors


def check_grind_face_amount(op_text, op_name, actions, state_before):
    """磨序只能磨掉余量级的端面量（≤0.5mm），不能用 face_end 改总长。

    连杆螺钉 run4 工序 13：「磨削 φ34.5 至 φ34，同时磨削 φ45 右端面，保证尺寸
    15mm」——15 是 φ45 头部的长度，磨的是头部那个台阶面，不是整件端面。模型
    写成 face_end -Z 到 185，总长从 190 缩到 185，体积差 6.7%。
    磨削余量是零点几毫米（柱塞工序 10「磨右端面保证尺寸 4」磨掉 0.5），
    磨序里动到几毫米的端面一定读错了对象。
    """
    if not state_before:
        return []
    body = op_text or ''
    # 只看工序名：精车序原文里常写「留磨量 0.5」，那不是本序在磨。
    # 连杆螺钉 run9 工序 11（精车）就因为这个误判被当成磨序，连带反馈写成
    # 「是磨序」，模型以为是端面语义问题，越修越偏。
    if '磨' not in (op_name or ''):
        return []
    faces = [a for a in (actions or [])
             if a.get('type') == 'face_end'
             and a.get('source') != 'pending' and not a.get('allow_empty')]
    if not faces:
        return []
    try:
        before = float(state_before.get('length'))
        zmin = float(state_before.get('z_min'))
        zmax = float(state_before.get('z_max'))
    except (TypeError, ValueError):
        return []
    for a in actions or []:
        zmin, zmax = _advance_face_ends(zmin, zmax, a)
    after = zmax - zmin
    if abs(after - before) <= 0.5:
        return []
    return [
        '工序原文「%s」是磨序，但 face_end 把总长从 %g 改成了 %g（%.3f mm）'
        '——磨削只磨余量，端面一次不会动这么多。原文这里说的多半是**某个'
        '台肩面**（例如「磨 φ45 右端面，保证尺寸 15mm」磨的是 φ45 头部那个'
        '台阶面，不是整件端面）：用该直径段的车削/磨削去改那一段的尺寸，'
        '不要写改总长的 face_end。'
        % (body.strip()[:24], before, after, abs(after - before))
    ]


def check_named_feature_width(op_text, actions):
    """原文「φD × w」里的 w 是**该特征的轴向长度**，不是口径。

    调整偏心轴 run10 工序 4：原文「保证总长 33mm 及 17(+0.1/-0.3)mm，
    φ12mm × 0.5mm、5mm 钻 M4…」，清根环带是 φ12 宽 0.5（绝对 z 17..17.5）；
    模型写成 turn_outer φ12 跨度 5.5（17..22.5），把后面 5mm 的六方段
    一起车成 φ12——截面在 17.5..22.5 全错，那段的六方扁面整片消失。

    只在**本序确实车了这个直径**时才比：`φD×w` 也可能描述下料棒料
    （「下料 φ50×340」）或工艺凸台（「φ8×10」，本序不车），没有对应的
    turn_* 动作就跳过，不臆测。
    """
    body = op_text or ''
    errors = []
    seen = set()
    for m in re.finditer(
            r'(?<![\d.])(\d+(?:\.\d+)?)\s*[×xX*]\s*φ?\s*(\d+(?:\.\d+)?)'
            r'|φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*[×xX*]\s*(\d+(?:\.\d+)?)',
            body):
        if m.group(1) is not None:
            # 「2×φ6.5」是「两条 φ6.5」，不是「φ6.5 长 2」
            continue
        dia, width = float(m.group(3)), float(m.group(4))
        key = (round(dia, 3), round(width, 3))
        if key in seen:
            continue
        seen.add(key)
        if not 0.2 <= width <= 2000.0:
            continue
        hits = []
        for k, a in enumerate(actions or [], 1):
            if a.get('type') not in ('turn_outer', 'turn_eccentric',
                                     'turn_taper', 'groove'):
                continue
            d = a.get('dia')
            frm, to = a.get('from'), a.get('to')
            if not isinstance(d, (int, float)) or isinstance(d, bool):
                continue
            if not (isinstance(frm, (int, float))
                    and isinstance(to, (int, float))):
                continue
            if abs(float(d) - dia) > 0.3:
                continue
            hits.append((k, float(frm), float(to)))
        if not hits:
            continue
        if any(abs(hi - lo - width) <= 0.5 for _, lo, hi in hits):
            continue
        k, lo, hi = hits[0]
        errors.append(
            '原文「%s」里的 %g 是 **φ%g 这一段的轴向长度**（宽 %g），'
            '不是把 φ%g 车到别处去。第 %d 条车削写的是 %s..%s（跨度 %.3f，'
            '比原文长了 %.3f）——多车的这段会把后面的台阶段整个车成 φ%g。'
            '按原文把这条车削的跨度改成 %g，其余长度留给相邻的台阶/六方段。'
            % (body[m.start():m.end()].strip(), width, dia, width, dia,
               k, _fmt(lo), _fmt(hi), hi - lo, abs(hi - lo - width),
               dia, width))
    return errors


def check_fillet_shoulder(actions):
    """R36：`fillet_outer` 的 dia 是根部小圆柱，shoulder_dia 是台阶大直径。

    连杆螺钉 run8 工序 11：两处 R1 写成 dia=34.5、shoulder_dia=30，两个字段
    对调，重演报「R1 圆角要求台阶端面至少到 φ36.5，比 shoulder_dia=φ30 还大」。
    """
    probs = []
    for a in (actions or []):
        if a.get('type') != 'fillet_outer':
            continue
        try:
            dia = float(a['dia'])
            shoulder = float(a['shoulder_dia'])
        except (KeyError, TypeError, ValueError):
            continue
        if shoulder > dia + 0.1:
            continue
        probs.append(
            'fillet_outer：dia=φ%g 是**根部小圆柱**直径，shoulder_dia=φ%g '
            '应是**台阶端面的大直径**（必须大于 φ%g）。你把两个字段写反了'
            '（R36）；改成 dia=φ%g、shoulder_dia=φ%g。'
            % (dia, shoulder, dia, shoulder, dia))
    return probs


def check_fillet_side(actions, state_before):
    """`fillet_outer` 的 side 要指向根部小圆柱那一侧，不能写反。

    连杆螺钉 run17 工序 11：两处台阶根部 R1 写成 side='+Z'，而 φ30 小圆柱
    在 -Z 侧、+Z 侧是本序车出的 φ34.5。重演在 z=49.900 取样得到 φ34.500，
    报「不是要倒圆角的 φ30.000」，两条圆角失败，φ30 一直车到台阶、末态
    多出 44/69 长的圆柱，体积 +6.65%。
    判据：按本序动作模拟出各 turn 的轴向区间，在台阶两侧各取一点，看
    声明的那一侧是不是小圆柱；若不是、另一侧才是，就是 side 写反。
    """
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    cur_min, cur_max = float(zmin), float(zmax)
    turns, fillets = [], []
    for k, a in enumerate(actions or [], 1):
        t = a.get('type')
        if t == 'face_end' and a.get('source') != 'pending':
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, a)
            continue
        if t == 'turn_outer' and not a.get('allow_empty'):
            try:
                d = float(a.get('dia'))
            except (TypeError, ValueError):
                continue
            span = _abs_span(a, cur_min, cur_max)
            if span:
                turns.append((d, span[0], span[1]))
            continue
        if t != 'fillet_outer':
            continue
        ref = a.get('z_ref')
        base = (cur_min if ref == 'left_face'
                else cur_max if ref == 'right_face' else None)
        if base is None:
            continue
        try:
            z_face = base + float(a.get('at', 0.0))
            radius = float(a.get('radius'))
            dia = float(a.get('dia'))
            shoulder = float(a.get('shoulder_dia'))
        except (TypeError, ValueError):
            continue
        if shoulder <= dia + 0.1:
            continue
        fillets.append((k, z_face, radius, dia, shoulder,
                        a.get('side', '+Z'), ref, base))

    def covered(d, z):
        return any(abs(dd - d) <= 0.3 and lo - 0.3 <= z <= hi + 0.3
                   for dd, lo, hi in turns)

    errors = []
    for k, z_face, radius, dia, shoulder, side, ref, base in fillets:
        # 台阶上的圆角：本序 φdia 小圆柱与 φshoulder 大圆柱之间会留 2R 的
        # 空档，圆角的台阶面应写在这个空档中点，side 指向小圆柱一侧。
        pair = None
        for dd, lo, hi in turns:
            if abs(dd - dia) > 0.3:
                continue
            for de, lo2, hi2 in turns:
                if abs(de - shoulder) > 0.3:
                    continue
                if 0.0 <= lo2 - hi <= 2.5:
                    mid, want_side = 0.5 * (hi + lo2), '-Z'
                elif 0.0 <= lo - hi2 <= 2.5:
                    mid, want_side = 0.5 * (hi2 + lo), '+Z'
                else:
                    continue
                if pair is None or abs(mid - z_face) < abs(pair[0] - z_face):
                    pair = (mid, want_side)
        if pair is not None:
            mid, want_side = pair
            if abs(z_face - mid) <= 0.6 and side == want_side:
                continue
            errors.append(
                '本序第 %d 条 fillet_outer（根部 φ%g，台阶 φ%g）：台阶面要'
                '写在本序 φ%g 与 φ%g 两段车削之间的空档中点，即绝对 z=%.3f'
                '（%s 偏移 %.3f）、side=%s（小圆柱在 %s 侧）。你写的是绝对 '
                'z=%.3f（%s 偏移 %.3f）、side=%s，重演会取到另一段的直径而'
                '报「不是要倒圆角的 φ%g」。'
                % (k, dia, shoulder, dia, shoulder, mid, ref, mid - base,
                   want_side, want_side, z_face, ref, z_face - base, side,
                   dia))
            continue
        sign = 1.0 if side == '+Z' else -1.0
        probe = z_face + sign * (radius + 0.2)
        if covered(dia, probe):
            continue
        if not covered(shoulder, probe):
            continue
        other = '-Z' if side == '+Z' else '+Z'
        errors.append(
            '本序第 %d 条 fillet_outer（根部 φ%g，台阶 φ%g）写在台阶 '
            'z=%.3f、side=%s；但台阶 %s 侧是本序车出的 φ%g，%s 侧才是 φ%g '
            '小圆柱——side 写反了。把 side 改成 %s，并让 φ%g 车削停在切点 '
            'z=%.3f，根部 R%g 的料留给圆角动作。'
            % (k, dia, shoulder, z_face, side, side, shoulder, other, dia,
               other, dia, z_face + (-1.0 if sign > 0 else 1.0) * radius,
               radius))
    return errors


def check_fillet_root_material(actions, state_before):
    """根部圆角那块料不能被相邻小圆柱整段车到台阶。

    fillet_outer 车掉的是「不带半径直接车过去会切掉的那块」，所以相邻小圆柱
    的车削必须停在切点 z_face ± R，根部 R 长的一段留毛坯。连杆螺钉 run10
    工序 11 连着 6 版都把 φ30 车到台阶（例如「φ30 从 137 起」），三处 R1/R2
    全被重演判空刀，退回去改的反馈只说「停下来」，模型每次只挪一点；直接按
    动作算数、给出该退到哪个 z，才不会来回打转。
    """
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    cur_min, cur_max = float(zmin), float(zmax)
    turns = []
    fillets = []
    for k, a in enumerate(actions or [], 1):
        t = a.get('type')
        if t == 'face_end' and a.get('source') != 'pending':
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, a)
            continue
        if t == 'turn_outer' and not a.get('allow_empty'):
            try:
                dia = float(a.get('dia'))
            except (TypeError, ValueError):
                continue
            span = _abs_span(a, cur_min, cur_max)
            if span:
                turns.append((k, dia, span[0], span[1]))
            continue
        if t != 'fillet_outer':
            continue
        ref = a.get('z_ref')
        if ref == 'left_face':
            base = cur_min
        elif ref == 'right_face':
            base = cur_max
        else:
            continue
        try:
            z_face = base + float(a.get('at'))
            radius = float(a.get('radius'))
            dia = float(a.get('dia'))
        except (TypeError, ValueError):
            continue
        sign = 1.0 if a.get('side', '+Z') == '+Z' else -1.0
        fillets.append((k, z_face, sign, radius, dia))
    errors = []
    for k, z_face, sign, radius, dia in fillets:
        probe = z_face + sign * (radius + 0.2)
        mid = z_face + sign * radius * 0.5
        adj = [t for t in turns
               if abs(t[1] - dia) <= 0.1 and t[2] - 0.3 <= probe <= t[3] + 0.3]
        if not adj:
            errors.append(
                '本序第 %d 条 fillet_outer（根部 φ%g，台阶 z=%.3f）：z=%.3f '
                '附近没有 φ%g 的圆柱，倒不出这个根部圆角。先用 turn_outer '
                '把这条小圆柱车到 φ%g（覆盖 z=%.3f 一侧），再倒 R%g。'
                % (k, dia, z_face, probe, dia, dia, probe, radius))
            continue
        for tk, td, lo, hi in adj:
            if lo - 0.3 <= mid <= hi + 0.3:
                errors.append(
                    '本序第 %d 条 turn_outer 把 φ%g 一直车到台阶 z=%.3f，根部 '
                    'R%g 那块料被一起车掉了（第 %d 条 fillet_outer 因此是空刀）。'
                    '把这条 turn_outer 靠台阶那一端退到切点 z=%.3f，根部 '
                    'R%g 留给 fillet_outer；另一端的长度按原文保持不变。'
                    % (tk, td, z_face, radius, k, z_face + sign * radius,
                       radius))
    return errors


def _drawing_dia_specs(text):
    """图样上的直径公差写法（φ50(-0.025/0)、φ20(+0.4/+0.3)）→ (名义, 原串)。"""
    specs = []
    for m in re.finditer(
            r'φ\s*(\d+(?:\.\d+)?)\s*[（(]\s*([+-]?\d+(?:\.\d+)?)'
            r'\s*/\s*([+-]?\d+(?:\.\d+)?)\s*[)）]', text or ''):
        specs.append((float(m.group(1)), m.group(0)))
    return specs


def _plain_dia_values(text):
    """原文里所有 φ 数字（φ47mm、φ50 段、φ47.34 等），当锥面端部名义值用。"""
    return [float(m.group(1))
            for m in re.finditer(r'φ\s*(\d+(?:\.\d+)?)', text or '')]


def _allowance_values(op_text):
    """本序原文「直径方向留加工余量 1mm / 留磨量 0.08~0.10mm /
    留精磨量 0.04 ~ 0.05mm」里的余量值（「余量」和「量」两种写法都有）。"""
    vals = []
    for m in re.finditer(
            r'留\s*(?:加工)?\s*(?:磨削|精磨|磨)?\s*余?量\s*(\d+(?:\.\d+)?)'
            r'(?:\s*[~～-]\s*(\d+(?:\.\d+)?))?', op_text or ''):
        vals.append(float(m.group(1)))
        if m.group(2):
            vals.append(float(m.group(2)))
    return vals


def check_below_nominal_dia(src_text, actions, state_before, op_text=''):
    """车 / 磨只能去料：切到图样名义值以下，后面再也回不到成品尺寸。

    活塞杆 run8 工序 14：原文「φ50(-0.025/0)×770 留磨量 0.08~0.10mm」，
    模型把 φ50 磨成 φ49.9——把「留磨量」理解成「多切掉 0.1」。后续工序 23
    「精磨 φ50 至图样尺寸」变成空切，末态那段整段小 0.1：包围盒 25.5 对 25、
    φ50 圆柱一条都配不上，只有体积差 0.6% 看着还行。
    留磨量一定是**多留料**（φ50.1）；前序已按名义值车到位、本序没有余量可
    磨时，就不要写这条动作。

    同一方向错误还有 1mm 量级：活塞杆 run9 工序 11「φ50 × 770，直径方向
    留加工余量 1mm」被写成车到 φ49，整条链后面所有 φ50 段都小 1mm。所以
    本序原文给出余量 A 时，把「正好切到 名义−A」也当作方向反了。
    """
    specs = _drawing_dia_specs(src_text)
    if not specs:
        return []
    allowances = _allowance_values(op_text)
    errors = []
    for k, dia, lo, hi in _collect_turns(actions, state_before or {}):
        near = min(specs, key=lambda s: abs(s[0] - dia))
        gap = near[0] - dia
        # 只认「明显就是这一段」的情形：差 0.5mm 以上的多半是另一段小直径
        # （调整偏心轴的 φ6.5 与图样 φ8 差 1.5，不是同一段）。
        # 下限 0.03：半精磨「留精磨量 0.04~0.05」时模型正好切到名义 −0.05
        # （活塞杆 run19 工序 19 写 φ49.95），差值是 0.05，刚好卡在旧阈值上。
        hit = 0.03 < gap <= 0.5
        allow = None
        if not hit and allowances and gap > 0:
            # 原文写了余量 A，而这刀正好切到「名义 − A」→ 余量加反了方向。
            # gap ≤ 0 是「多留料」（名义 + A），本来就对，不能再报。
            for a in allowances:
                if abs(gap - a) <= 0.5:
                    allow, hit = a, True
                    break
        if not hit:
            continue
        errors.append(
            '本序第 %d 条 turn_outer 把绝对 z %.3f..%.3f 车/磨到 φ%g，但图样'
            '这一段是 %s（名义 φ%g）。切削只能去料：切到名义值以下 %.3f mm，'
            '后面再写「磨到 φ%g」只会是空切，末态整段小 %.3f。留磨量 / 加工'
            '余量是**多留料**（应为 φ%g），不是从名义值里减掉；如果前序已经'
            '按名义值车到位、本序没有余量可磨，就把这条动作删掉。'
            % (k, lo, hi, dia, near[1], near[0], gap, near[0], gap,
               round(near[0] + (allow if allow else 0.1), 3)))
    # 锥面两端同理：模型对「留磨量」也是从两端各减一点。活塞杆 run18 工序
    # 15/20/24 把 1:20 锥面写成 49.8→46.8、49.7→46.7，一路磨到 φ50/φ47
    # 以下，最终锥面比图样小 0.2、φ50 与锥面接缝处剩一圈 23.5mm² 的环面。
    plain = sorted({s[0] for s in specs} | set(_plain_dia_values(src_text)))
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_taper':
            continue
        try:
            ends = [float(a['dia_start']), float(a['dia_end'])]
        except (KeyError, TypeError, ValueError):
            continue
        span = _abs_span(a, zmin, zmax) if zmin is not None else None
        for d in ends:
            nom = min(plain, key=lambda v: abs(v - d))
            gap = nom - d
            if not 0.03 < gap <= 0.5:
                continue
            errors.append(
                '本序第 %d 条 turn_taper 的 φ%g 端比原文名义 φ%g 小了 %.3f mm'
                '（绝对 z %s）。切削只能去料，锥面磨到名义值以下就再也回不到'
                '图样尺寸；留磨量是**多留料**，这一端应为 φ%g 而不是 φ%g。'
                '如果前序已把这段锥面车到名义值、本序没有余量可磨，就把这条'
                '动作删掉（空动作），不要靠改小直径表示磨削。'
                % (k, d, nom, gap,
                   ('%.3f..%.3f' % span) if span else '未给出',
                   round(nom + (max(allowances) if allowances else 0.1), 3), d))
    return errors


def check_offset_units(actions, state_before):
    """left_face / right_face 偏移不是绝对 z：端面车掉后 z_min / z_max 不在 0。

    活塞杆 run8 工序 17：实体摘要里 φ36 槽在绝对 z 70..77（z_min=-30，即
    left_face 100..107），模型把绝对坐标原样写进 left_face，在 φ39 螺纹段
    中间又切了一条槽，末态多一个 φ36 环、螺纹段短 30。
    判据：动作的 from/to 数值恰好是实体里**同直径**段的绝对 z，而按 z_ref
    换算后的区间对不上任何同直径段——就是把绝对坐标当偏移写了。
    """
    if not state_before:
        return []
    try:
        zmin = float(state_before.get('z_min'))
        zmax = float(state_before.get('z_max'))
    except (TypeError, ValueError):
        return []
    if abs(zmin) <= 1e-6 and abs(zmax) <= 1e-6:
        return []
    cyls = []
    for c in state_before.get('cylinders') or []:
        if all(isinstance(c.get(k), (int, float))
               for k in ('dia', 'from', 'to')):
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_outer':
            continue
        ref = a.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        try:
            dia = float(a.get('dia'))
            raw = sorted((float(a.get('from')), float(a.get('to'))))
        except (TypeError, ValueError):
            continue
        span = _abs_span(a, zmin, zmax)
        if not span or abs(span[0] - raw[0]) < 1e-6:
            continue

        def at(sp):
            return [c for c in cyls
                    if abs(c[0] - dia) <= 0.05
                    and abs(c[1] - sp[0]) <= 0.5
                    and abs(c[2] - sp[1]) <= 0.5]
        hit = at(raw)
        if not hit or at(span):
            continue
        base = zmin if ref == 'left_face' else zmax
        errors.append(
            '本序第 %d 条 turn_outer 写的是 %s 偏移 %g..%g，换算成绝对 z 是'
            ' %.3f..%.3f；但实体里 φ%g 段实际在绝对 z %.3f..%.3f。你写的'
            '数值正好是该段的**绝对坐标**——你把它原样当偏移写了。现在左端面'
            ' z=%.3f、右端面 z=%.3f，%s 偏移 = 绝对 z − %.3f，正确写法是 '
            '%g..%g。'
            % (k, ref, raw[0], raw[1], span[0], span[1], dia, hit[0][1],
               hit[0][2], zmin, zmax, ref, base, raw[0] - base,
               raw[1] - base))
    return errors


def check_hex_stock_enough(actions, state_before):
    """铣六方/两扁的轴向区间里，当前外径必须够大，否则那一刀切不到料。

    活塞杆 run3 工序 22：六方段长 68 是对的，但位置写成绝对 z 70..138——
    那一段当前是工序 17 车好的 φ39 螺纹段（成品尺寸），对边 41 的六方
    要 φ47.34 的圆柱才切得动，70..100 一刀切不到，末态那里仍是 φ39/φ48
    整圆，六方整段没出来（体积 +1920、截面在六方段全错）。
    """
    if not state_before:
        return []
    zmin, zmax = state_before.get('z_min'), state_before.get('z_max')
    if zmin is None or zmax is None:
        return []
    # 摘要里的圆柱既可能是外圆也可能是内孔（φ15 通孔），按端面内径把孔排掉；
    # 端点正好落在锥面上时该处没有圆柱，样本记「未知」跳过，不当成缺料。
    bore = max(state_before.get('left_inner_dia') or 0,
               state_before.get('right_inner_dia') or 0)
    cyls = [(float(c.get('dia')), float(c.get('from')), float(c.get('to')))
            for c in (state_before.get('cylinders') or [])
            if isinstance(c.get('dia'), (int, float))
            and float(c['dia']) > bore + 0.3]
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') not in ('mill_hex', 'mill_flats'):
            continue
        af = a.get('across_flats')
        if not isinstance(af, (int, float)) or isinstance(af, bool):
            continue
        span = _abs_span(a, zmin, zmax)
        if not span:
            continue
        lo, hi = min(span), max(span)
        if hi - lo < 0.5:
            continue
        # 铣两扁是两条平行面，对边量的是**剩余厚度**，只要求直径 ≥ 对边；
        # 铣六方是对边内切的正六边形，要外接圆 ≥ 对边/cos30°。
        if a.get('type') == 'mill_flats':
            need = float(af)
        else:
            need = float(af) / math.cos(math.radians(30.0))
        thin = []
        for z in (lo + 0.5, (lo + hi) / 2.0, hi - 0.5):
            hits = [d for d, x, y in cyls if x - 0.3 <= z <= y + 0.3]
            if not hits:
                continue
            cur = max(hits)
            if cur < need - 0.4:
                thin.append('z=%.1f 处 φ%g' % (z, cur))
        if not thin:
            continue
        errors.append(
            '第 %d 条 %s（对边 %g，需要不小于对角圆 φ%g 的圆柱）落在绝对 z '
            '%.3f..%.3f，但当前这段是 %s——那一刀根本切不到料，六方/两扁'
            '在末态不会出现。先按原文尺寸链把六方段定到正确位置（该段在铣'
            '之前要保持毛坯外圆，R49），再看当前实体摘要里那一段的直径。'
            % (k, a.get('type'), af, need, lo, hi, '、'.join(thin)))
    return errors


def check_hex_flats_as_dia(future_text, actions):
    """六方的对边尺寸不是外圆直径：别把该端车成 φAF 再去铣六方。

    接头 run6 工序 3：后续原文是「铣六方尺寸为 42mm」，模型在工序 3 把
    右端 19..36.7 车成 φ42。六方的对边 42 对应外接圆 φ48.497（42/cos30°），
    车成 φ42 正好是六方的**内切**圆，随后铣六方一点料都切不到——末态在
    19..36.7 还是 φ42 圆柱，体积 -4.5%、截面在六方段全错。
    """
    body = future_text or ''
    if '六方' not in body:
        return []
    m = re.search(r'六方[^。；;\n]{0,12}?(\d+(?:\.\d+)?)\s*(?:mm)?', body)
    if not m:
        return []
    af = float(m.group(1))
    if not 3.0 <= af <= 400.0:
        return []
    circ = af / math.cos(math.radians(30.0))
    probs = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_outer':
            continue
        dia = a.get('dia')
        if not isinstance(dia, (int, float)) or isinstance(dia, bool):
            continue
        if abs(float(dia) - af) > 0.4:
            continue
        probs.append(
            '后续工序原文写「%s」：%g 是六方的**对边距**，不是外圆直径。'
            '第 %d 条 turn_outer 把 %s 偏移 %s..%s 车成 φ%g，正好等于六方的'
            '内切圆（外接圆 φ%.3f = %g/cos30°），后面铣六方就切不到料了。'
            '六方段不要先车小圆：这一端要留毛坯（或留到不小于 φ%.3f 的余量），'
            '六方交给铣削成形。'
            % (m.group(0).strip(), af, k, a.get('z_ref'), a.get('from'),
               a.get('to'), float(dia), circ, af, circ))
    return probs


def _stock_diameter(blank_info):
    """毛坯圆柱面里的最大直径；毛坯没有圆柱面（六方料等）时返回 None。"""
    dias = [c.get('dia_mm') for c in (blank_info or {}).get('cylinders') or []
            if isinstance(c.get('dia_mm'), (int, float))]
    return max(dias) if dias else None


def check_residual_blank_ring(state_before, state_after, actions,
                              stock_dia=None):
    """本序车完、车端面后，两段已车外圆之间不应再夹着一条毛坯直径环带。

    run36 工序 3：先按旧左端面车 φ21 0..15.5，再 face_end 到 32（车掉 3mm）。
    新端面到 13 是 φ21，13..15.5 却还是毛坯 φ35，右边才是 φ30。重演不报错，
    末态多一圈 φ35。正确做法是先车端面、再按新端面写 turn，或把 turn 的 to
    加上车掉的端面余量。

    "毛坯直径"必须取**毛坯**的直径（run48 工序 5 的 φ30 是零件本身的台阶，
    中间夹着一条 φ30 是应该保留的；按"本序前最大直径"取会把 φ30 误当毛坯）。
    """
    if not state_before or not state_after:
        return []
    if not any(a.get('type') == 'face_end'
               and not a.get('allow_empty')
               and a.get('source') != 'pending' for a in (actions or [])):
        return []
    if stock_dia is None:
        before_dias = [c.get('dia') for c in (state_before.get('cylinders') or [])
                       if isinstance(c.get('dia'), (int, float))]
        if not before_dias:
            return []
        stock_dia = max(before_dias)
    blank = float(stock_dia)
    cyls = [c for c in (state_after.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    errors = []
    for c in cyls:
        if abs(float(c['dia']) - float(blank)) > 0.3:
            continue
        length = float(c['to']) - float(c['from'])
        if length <= 0.5:
            continue
        left = any(float(o['dia']) < float(blank) - 0.3
                   and float(o['to']) <= float(c['from']) + 0.3
                   for o in cyls if o is not c)
        right = any(float(o['dia']) < float(blank) - 0.3
                    and float(o['from']) >= float(c['to']) - 0.3
                    for o in cyls if o is not c)
        if left and right:
            errors.append(
                '执行后 z=%.3f..%.3f 还留着一条毛坯直径 φ%.3f 的环带（长 '
                '%.3f），两侧都已经是更小的已车外圆。本序执行后两端是 '
                'z=%.3f..%.3f；若本序同时有 face_end，不要把 turn 按旧端面'
                '写完再车端面：先 face_end 把端面定到成品位置，再按这个新'
                '端面换算 turn 的 from/to；或者把 turn 的 to 加上车掉的端面'
                '余量，把这条环带覆盖掉'
                % (float(c['from']), float(c['to']), float(c['dia']), length,
                   float(state_after.get('z_min') or 0.0),
                   float(state_after.get('z_max') or 0.0)))
    return errors


def _cone_radius_at(cone, z):
    """圆锥在轴向位置 z 处的半径；state 里只存 mid 半径与半角。"""
    try:
        r_mid = float(cone['radius_mid'])
        ang = math.radians(float(cone['semi_angle_deg']))
        z_mid = (float(cone['from']) + float(cone['to'])) / 2.0
    except (KeyError, TypeError, ValueError):
        return None
    return r_mid + math.tan(ang) * (z - z_mid)


def _segment_span(cyl, cones, zmin, zmax):
    """圆柱段的轴向区间，把贴端面的倒角锥面算进该段。

    名义「φ20 段长 10」量的是从端面到台肩的距离：端面倒了 C1 之后，圆柱面
    本身只剩 9（run45 工序 4 因此被误判为把 φ20 车短了，模型反过来把段长
    改成 9/8 去凑）。只有贴着零件端面的锥面、且在相接端半径等于该圆柱半径
    时才把它的轴向长度并进来；中间的锥面（如 φ18→φ15）不算。
    """
    lo, hi = float(cyl.get('from', 0)), float(cyl.get('to', 0))
    half = float(cyl.get('dia', 0)) / 2.0
    for cone in cones or []:
        try:
            c_lo, c_hi = float(cone['from']), float(cone['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if (zmin is not None and abs(c_hi - lo) <= 0.3
                and abs(c_lo - zmin) <= 0.3):
            r = _cone_radius_at(cone, c_hi)
            if r is not None and abs(r - half) <= 0.3:
                lo = c_lo
        if (zmax is not None and abs(c_lo - hi) <= 0.3
                and abs(c_hi - zmax) <= 0.3):
            r = _cone_radius_at(cone, c_lo)
            if r is not None and abs(r - half) <= 0.3:
                hi = c_hi
    return lo, hi


def check_named_segment_length(op_text, state_after, state_before=None):
    """原文点名「保外圆 φX 总长 L / 车 φX 外圆处长度 L」时，执行后该段要留 L。

    run35 工序 5 若把 φ30 段也车成 φ18，`φ30 外圆处长度 5` 就不存在了；
    静态检查只能看到动作字段，看不到执行后还剩多长，逐序状态可以直接量。
    """
    if not state_after:
        return []
    body = op_text or ''
    patterns = [
        # 连杆螺钉工序 11：「保证连杆螺钉头部 φ45mm 长 15.1mm 总长 190mm」。
        # run10 把头部 φ45 一直留成毛坯的 27mm，φ30/φ34/φ30 各段都从 27
        # 起算（33.5..77、77..137、137..189），整条链偏移，体积 +7.8%。
        r'头部\s*φ?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*长\s*(\d+(?:\.\d+)?)',
        r'保\s*外圆\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,20}?总长'
        r'[^。；;]{0,8}?(\d+(?:\.\d+)?)',
        r'车\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,16}?外圆处长度'
        r'[^。；;]{0,8}?(\d+(?:\.\d+)?)',
        # run60 工序 2：「粗车外圆尺寸至 φ24mm，长度为 8」这种写法没被覆盖，
        # 模型把 φ24 一刀车了 18mm、完全没车 φ33，后面整条链基于错实体失配。
        # 直径取「至」后面的目标直径，不能取「车外圆」后面那个原始直径。
        r'车\s*外圆[^。；;]{0,12}?至\s*φ?\s*(\d+(?:\.\d+)?)'
        r'[^。；;]{0,16}?长度[^。；;]{0,6}?(\d+(?:\.\d+)?)',
    ]
    errors = []
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    cones = state_after.get('cones') or []
    # 一序里可能同时点名叫长几段（「至 φ24 长 8。继续至 φ33 长 9」），
    # 每个句式都要全部取出来；按 (直径, 段长) 去重，避免「保外圆」与
    # 「车外圆…至…长度」两个句式对同一段各报一次。
    matches, seen = [], set()
    for pat in patterns:
        for m in re.finditer(pat, body):
            key = (round(float(m.group(1)), 3), round(float(m.group(2)), 3))
            if key in seen:
                continue
            seen.add(key)
            matches.append(m)
    for m in matches:
        dia, target = float(m.group(1)), float(m.group(2))
        segs = [c for c in (state_after.get('cylinders') or [])
                if isinstance(c.get('dia'), (int, float))
                and abs(float(c['dia']) - dia) <= 0.3]
        total = 0.0
        for c in segs:
            lo, hi = _segment_span(c, cones, zmin, zmax)
            total += max(0.0, hi - lo)
        # 头部 φ45 的端部 C1 倒角是从这段里切掉的（φ45 段实测 14、名义
        # 15.1），下差放宽到一个倒角；上差不放宽，多留了照样报。
        under = 1.5 if m.group(0).startswith('头部') else 0.3
        if -under <= total - target <= 0.3:
            continue
        detail = ', '.join(
            '绝对 z %.3f..%.3f（left_face 偏移 %.3f..%.3f）'
            % (float(c['from']), float(c['to']),
               float(c['from']) - float(zmin) if zmin is not None else 0.0,
               float(c['to']) - float(zmin) if zmin is not None else 0.0)
            for c in segs) or '不存在'
        # run51 工序 4：模型把 φ18 退刀槽放进 φ20 点名段 8..10，φ20 只剩 8，
        # 连修两版都不知道差在哪。段从某个端面起量时，直接把「点名段范围内
        # 夹着的其它直径」列出来，指出是哪条动作切进来了。
        intrusion = ''
        for face_z, sign in ((zmin, 1.0), (zmax, -1.0)):
            if face_z is None:
                continue
            touch = False
            for c in segs:
                lo, hi = _segment_span(c, cones, zmin, zmax)
                if sign > 0 and abs(lo - face_z) <= 0.3:
                    touch = True
                elif sign < 0 and abs(hi - face_z) <= 0.3:
                    touch = True
            if not touch:
                continue
            span_lo, span_hi = sorted((face_z, face_z + sign * target))
            intr = []
            for c in state_after.get('cylinders') or []:
                if not isinstance(c.get('dia'), (int, float)):
                    continue
                if abs(float(c['dia']) - dia) <= 0.3:
                    continue
                a, b = float(c['from']), float(c['to'])
                if b > span_lo + 0.05 and a < span_hi - 0.05:
                    intr.append('φ%.3f（绝对 z %.3f..%.3f）'
                                % (float(c['dia']), a, b))
            if intr:
                intrusion = ('；这段本应从端面 %.3f 起连续 %.3f 到 %.3f，'
                             '中间却夹着 %s——是它的车削切进了点名段，'
                             '把这条动作挪到 %.3f 之外（槽、倒角这类特征不能'
                             '占用点名长度）'
                             % (face_z, target, face_z + sign * target,
                                '、'.join(intr),
                                span_hi if sign > 0 else span_lo))
            break
        # run58 工序 5：点名段 φ30 在零件中部、不贴端面，上面的提示不触发，
        # 模型只知道「段长 3 ≠ 5」，连修两版都在段内挪刀。用上一序的真实
        # 区间算出被吃掉的子区间，再点名本序新增的窄圆柱（槽），反馈才可执行。
        if not intrusion and state_before:
            before_all = [c for c in (state_before.get('cylinders') or [])
                          if all(isinstance(c.get(k), (int, float))
                                 for k in ('dia', 'from', 'to'))]
            before_segs = [c for c in before_all
                           if abs(float(c['dia']) - dia) <= 0.3]
            for c in segs:
                lo, hi = _segment_span(c, cones, zmin, zmax)
                near = [b for b in before_segs
                        if float(b['to']) > lo - 0.05
                        and float(b['from']) < hi + 0.05]
                if not near:
                    continue
                blo = min(float(b['from']) for b in near)
                bhi = max(float(b['to']) for b in near)
                lost, cur = [], blo
                if lo - cur > 0.05:
                    lost.append((cur, lo))
                cur = max(cur, min(hi, bhi))
                if bhi - cur > 0.05:
                    lost.append((cur, bhi))
                if not lost:
                    continue
                eaters = []
                for c2 in state_after.get('cylinders') or []:
                    if not all(isinstance(c2.get(k), (int, float))
                               for k in ('dia', 'from', 'to')):
                        continue
                    if abs(float(c2['dia']) - dia) <= 0.3:
                        continue
                    a2, b2 = float(c2['from']), float(c2['to'])
                    ov = sum(max(0.0, min(b2, k2) - max(a2, k1))
                             for k1, k2 in lost)
                    if ov <= 0.1:
                        continue
                    # 上一序就有的同直径圆柱不算本序切进点名段的
                    pre = any(
                        abs(float(b['dia']) - float(c2['dia'])) <= 0.3
                        and sum(max(0.0, min(float(b['to']), k2)
                                    - max(float(b['from']), k1))
                                for k1, k2 in lost) > 0.1
                        for b in before_all)
                    if pre:
                        continue
                    eaters.append('φ%.3f（绝对 z %.3f..%.3f）'
                                  % (float(c2['dia']), a2, b2))
                if eaters:
                    lost_text = '、'.join('%.3f..%.3f' % (k1, k2)
                                         for k1, k2 in lost)
                    side, edge = (('+Z', bhi)
                                  if lost[-1][1] >= bhi - 0.3
                                  else ('-Z', blo))
                    intrusion = (
                        '；上一序 φ%.3f 段是 %.3f..%.3f（长 %.3f），本序后只剩 '
                        '%.3f..%.3f，段内 %s 被 %s 占掉——是本序新增的窄圆柱'
                        '切进了点名段。把这条动作整体移到 z=%.3f 之外（%s 侧）：'
                        'φ%.3f 段保持 %.3f..%.3f 完整，槽/台阶从 %.3f 起刀'
                        % (dia, blo, bhi, bhi - blo, lo, hi, lost_text,
                           '、'.join(eaters), edge, side, dia, blo, bhi, edge))
                break
        if segs:
            head = ('工序原文「%s」要求 φ%.3f 段长 %.3f，执行后该直径的圆柱'
                    '总长是 %.3f；本序车削把这一段吃掉或改短了。当前实体 '
                    'φ%.3f 段：%s。turn 的 from/to 只覆盖它之外的余量，'
                    '保留原文要求的段长'
                    % (m.group(0), dia, target, total, dia, detail))
        else:
            head = ('工序原文「%s」要求 φ%.3f 段长 %.3f，执行后实体里没有 φ%.3f '
                    '的圆柱——前一序也没有，本序必须自己车出这一段。请按原文'
                    '补一条 turn_outer dia=%.3f，范围覆盖该段余料'
                    % (m.group(0), dia, target, dia, dia))
        errors.append(head + intrusion)

    # 「φ15mm 平头长 1.5mm」：平头是从自由端面量起的短圆柱，长度必须正好。
    # run44 工序 5 把平头写成 1.0（29..30），锥面跟着整体右移 0.5，试跑
    # 完全合法，末态才发现锥面/圆柱位置差。
    m = re.search(r'φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*平头\s*长\s*(?:为|是)?\s*'
                  r'(\d+(?:\.\d+)?)', body)
    if m:
        dia, target = float(m.group(1)), float(m.group(2))
        zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
        segs = [c for c in (state_after.get('cylinders') or [])
                if isinstance(c.get('dia'), (int, float))
                and abs(float(c['dia']) - dia) <= 0.3]
        ok = False
        for c in segs:
            lo, hi = _segment_span(c, cones, zmin, zmax)
            if abs((hi - lo) - target) > 0.3:
                continue
            touches = ((zmin is not None and abs(lo - zmin) <= 0.3)
                       or (zmax is not None and abs(hi - zmax) <= 0.3))
            if touches:
                ok = True
                break
        if not ok:
            got = ', '.join('%.3f..%.3f（长 %.3f）'
                            % (float(c.get('from', 0)), float(c.get('to', 0)),
                               float(c.get('to', 0)) - float(c.get('from', 0)))
                            for c in segs) or '不存在'
            # run49 工序 5：锥面写成 -1.5(φ18)..-5(φ15)，方向反了且没建平头，
            # 模型连修四版都没加 φ15 圆柱。找出锥面的 φX 端离最近端面多远，
            # 直接给出平头起点应该在的位置（锥面的 φX 端必须贴着平头内端）。
            hint = ''
            for cone in cones:
                try:
                    c_lo, c_hi = float(cone['from']), float(cone['to'])
                except (KeyError, TypeError, ValueError):
                    continue
                r_lo, r_hi = _cone_radius_at(cone, c_lo), _cone_radius_at(cone, c_hi)
                if r_lo is None or r_hi is None:
                    continue
                near = [z for z, r in ((c_lo, r_lo), (c_hi, r_hi))
                        if abs(2 * r - dia) <= 0.3]
                if not near or zmin is None or zmax is None:
                    continue
                z_x = near[0]
                face_z = (zmax if (zmax - z_x) <= (z_x - zmin) else zmin)
                gap = abs(face_z - z_x)
                expect = (face_z - target) if face_z == zmax else (face_z + target)
                hint = ('；当前锥面 %.3f..%.3f 的 φ%.3f 端在 z=%.3f，离最近'
                        '端面 z=%.3f 还有 %.3f。原文的 φ%.3f 平头从端面量起'
                        '长 %.3f，所以锥面的 φ%.3f 端应落在 z=%.3f（紧贴平头'
                        '内端），贴端面到该位置之间是 φ%.3f 的圆柱。'
                        '你的锥面方向/位置与原文相反：from 端和 to 端的直径'
                        '配反了，先按新端面把平头圆柱放到 0..%.3f（left_face'
                        '）或 %.3f..0（right_face），锥面再从平头内端向外过渡'
                        % (c_lo, c_hi, dia, z_x, face_z, gap, dia, target, dia,
                           expect, dia, target, -target))
                break
            errors.append(
                '工序原文「%s」要求 φ%.3f 平头长 %.3f，执行后贴着端面的 '
                'φ%.3f 圆柱是 %s。平头从自由端面量起，长度要正好 %.3f；'
                '相邻锥面的起点随平头长度一起移动，不要按别的数凑%s'
                % (m.group(0), dia, target, dia, got, target, hint))

    # 「锥面长 3.5mm」：锥面的轴向长度直接可量。
    m = re.search(r'锥面\s*长\s*(?:为|是)?\s*(\d+(?:\.\d+)?)', body)
    if m:
        target = float(m.group(1))
        cones = [c for c in (state_after.get('cones') or [])
                 if isinstance(c.get('from'), (int, float))
                 and isinstance(c.get('to'), (int, float))]
        if cones and not any(
                abs((float(c['to']) - float(c['from'])) - target) <= 0.3
                for c in cones):
            got = ', '.join('%.3f..%.3f（长 %.3f）'
                            % (float(c['from']), float(c['to']),
                               float(c['to']) - float(c['from']))
                            for c in cones)
            errors.append(
                '工序原文「%s」要求锥面轴向长 %.3f，执行后的锥面是 %s。'
                'turn_taper 的 from/to 要按这个长度确定，两端直径分别落在'
                ' from 端和 to 端' % (m.group(0), target, got))
    return errors


def _head_face_of(dia, state, zmin, zmax):
    """φdia 头部圆柱靠零件端面的那个端面（若贴着倒角锥面，取锥面的外端）。

    连杆螺钉的头部端面在 zmin 外侧 1mm 处（φ45 圆柱从 -9 起，倒角锥面
    -10..-9）；只取圆柱端面会把整条链算偏 1mm，起点检查跟着误报。
    """
    best = None
    for c in (state or {}).get('cylinders') or []:
        try:
            cd = float(c['dia'])
            frm, to = float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(cd - dia) > 0.3:
            continue
        at_min = abs(frm - zmin) <= abs(to - zmax)
        z = frm if at_min else to
        if best is None:
            best = (z, at_min)
        elif (abs(z - zmin) if at_min else abs(z - zmax)) < (
                abs(best[0] - zmin) if best[1] else abs(best[0] - zmax)):
            best = (z, at_min)
    if best is None:
        return None, 0.0
    z, at_min = best
    sign = 1.0 if at_min else -1.0
    for cone in (state or {}).get('cones') or []:
        try:
            a, b = float(cone['from']), float(cone['to'])
        except (KeyError, TypeError, ValueError):
            continue
        for end, other in ((a, b), (b, a)):
            if abs(end - z) > 0.3 or abs(other - z) > 3.0:
                continue
            if (other < z) == at_min:
                return other, sign
    return z, sign


def text_dimension_chain(op_text, src_text, state):
    """从原文尺寸链算出各段圆柱的绝对区间与圆角位置（供 harness 回填动作）。

    返回 (segments, fillets)：
      segments = [(dia, abs_from, abs_to)] —— 圆柱面区间
      fillets  = [(z_face_abs, side, radius, small_dia, shoulder_dia)]
    没有完整的「头部 + φM 段长 + 两侧段长 + R」时返回 ([], [])。
    """
    if '两侧' not in (op_text or ''):
        return [], []
    state = state or {}
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return [], []
    m_head = re.search(r'头部\s*φ?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*长\s*'
                       r'(\d+(?:\.\d+)?)', src_text or '')
    m_boss = re.search(r'工艺凸台[^。；;]{0,26}?φ\s*(\d+(?:\.\d+)?)'
                       r'[^。；;]{0,12}?[×xX]\s*(\d+(?:\.\d+)?)', src_text or '')
    m_seg = re.search(r'φ\s*(\d+(?:\.\d+)?)[^。；;]{0,10}?段长\s*'
                      r'(\d+(?:\.\d+)?)', src_text or '')
    m_side = re.search(r'两侧\s*φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*(?:圆柱)?\s*段',
                       src_text or '')
    sides = [float(x) for x in re.findall(r'一侧长\s*(\d+(?:\.\d+)?)', src_text or '')]
    rr = [float(x) for x in re.findall(r'车\s*R\s*(\d+(?:\.\d+)?)', src_text or '')]
    if not (m_head and m_seg and m_side and len(sides) >= 2 and len(rr) >= 2):
        return [], []
    head_d, head_l = float(m_head.group(1)), float(m_head.group(2))
    face, sign = _head_face_of(head_d, state, float(zmin), float(zmax))
    if face is None:
        # 头部圆柱在前序没车出来（前序试跑失败）时，退回用左端面当头部端面，
        # 至少把链排布出来；否则回填静默跳过（run71 就是这样）。
        face, sign = float(zmin), 1.0
    boss_l = float(m_boss.group(2)) if m_boss else 0.0
    # 头部端面在「凸台根部」，不是 φ45 现有的圆柱端面。原文写的
    # 「头部 φ45 长 15mm」是从凸台根部起算；若前序只车了 φ45 的一部分
    # （run75 工序 10 车成 5..17，留下 -2.5..5 的 φ48 环），
    # _head_face_of 会取 5 当端面，整条链偏 7.5。这里优先认凸台根部。
    boss_found = False
    if m_boss and boss_l:
        bd = float(m_boss.group(1))
        for c in state.get('cylinders') or []:
            try:
                d, a, b = float(c['dia']), float(c['from']), float(c['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(d - bd) > 0.3 or abs((b - a) - boss_l) > 0.6:
                continue
            if sign > 0 and abs(a - float(zmin)) <= 0.8:
                face, boss_found = b, True
            elif sign < 0 and abs(b - float(zmax)) <= 0.8:
                face, boss_found = a, True
    # 成品端面在凸台根部内侧还有一段工艺余量（毛坯 210 = 成品 190 +
    # 两端 φ25×7.5 凸台 + 两端各 2.5 余量）。原文写「根部内侧 X」时取 X，
    # 否则按毛坯/成品总长和凸台长度反算。凸台没建出来时也要用它定基准。
    allow = 0.0
    if m_boss and boss_l:
        m_in = re.search(r'根部内侧\s*(\d+(?:\.\d+)?)', src_text or '')
        if m_in:
            allow = float(m_in.group(1))
        else:
            m_total = re.search(r'成品总长\s*(\d+(?:\.\d+)?)', op_text or '')
            if m_total:
                allow = max(0.0, (float(zmax) - float(zmin)
                                  - float(m_total.group(1))
                                  - 2.0 * boss_l) / 2.0)
    # 凸台没做出来（run76 工序 10 把 φ45 一直车到毛坯端面），不能信 φ45
    # 现在的端面：头部基准退回「毛坯端面 + 凸台 + 余量」。若 φ45 已经覆盖
    # 了成品头部那一段，就说明基准是对的，不要动。
    if m_boss and not boss_found:
        anchor = (float(zmin) + boss_l + allow) if sign > 0 \
            else (float(zmax) - boss_l - allow)
        lo, hi = sorted((anchor, anchor + sign * head_l))
        covered = False
        for c in state.get('cylinders') or []:
            try:
                cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(cd - head_d) <= 0.3 and a <= lo + 0.3 and b >= hi - 0.3:
                covered = True
                break
        if not covered:
            # 下面 finish_face = face + sign*allow，所以这里先退掉余量
            face = anchor - sign * allow
    finish_face = face + sign * allow
    side_d = float(m_side.group(1))
    mid_d, mid_l = float(m_seg.group(1)), float(m_seg.group(2))
    # 本序若写「留磨量 X」，这一段是中间尺寸（名义 + X），不是名义值
    m_allow = re.search(r'留磨量\s*(\d+(?:\.\d+)?)', op_text or '')
    if m_allow:
        mid_d += float(m_allow.group(1))
    r_head, r_mid = rr[0], rr[1]
    z0 = finish_face + sign * (head_l + r_head)
    # 头部圆柱也要回填：前序若没车满 15mm（run75 只车了 12），
    # 只回填 φ30/φ34 会留下 φ48 环，端面倒角整条失败。
    # 凸台以外的余量段也一并车到头部直径（op10 的「凸台以外车至 φ45」）。
    segs = [(head_d, face, finish_face + sign * head_l),
            (side_d, z0, z0 + sign * sides[0])]
    fillets = [(finish_face + sign * head_l, '+Z' if sign > 0 else '-Z',
                r_head, side_d, head_d)]
    z = z0 + sign * sides[0]
    z += sign * 2.0 * r_mid
    segs.append((mid_d, z, z + sign * mid_l))
    fillets.append((z0 + sign * (sides[0] + r_mid),
                    '-Z' if sign > 0 else '+Z', r_mid, side_d, mid_d))
    z = z + sign * mid_l + sign * 2.0 * r_mid
    segs.append((side_d, z, z + sign * sides[1]))
    fillets.append((z - sign * r_mid, '+Z' if sign > 0 else '-Z',
                    r_mid, side_d, mid_d))
    # 末端还有 C1 倒角时，最后一段圆柱要车到成品端面（不是到 189 就停），
    # 否则端面切完还剩一圈 1mm 的 φ35（run77 螺纹端 189..190）。
    m_total = re.search(r'成品总长\s*(\d+(?:\.\d+)?)', src_text or '')
    m_c = re.search(r'倒角\s*C\s*(\d+(?:\.\d+)?)', src_text or '')
    if m_total and m_c:
        goal = finish_face + sign * float(m_total.group(1))
        last_d, last_a, last_b = segs[-1]
        gap = abs(last_b - goal)
        if 0.0 < gap <= float(m_c.group(1)) + 1.5:
            segs[-1] = (last_d, last_a, goal)
    return [(d, min(a, b), max(a, b)) for d, a, b in segs], fillets


def _boss_spec(text, src_text):
    """原文里的工艺凸台（直径, 长度），如 φ25×7.5。"""
    for t in (text, src_text):
        m = re.search(r'工艺凸台[^。；;]{0,26}?φ\s*(\d+(?:\.\d+)?)'
                      r'[^。；;]{0,12}?[×xX]\s*(\d+(?:\.\d+)?)', t or '')
        if m:
            return float(m.group(1)), float(m.group(2))
    return None


def _allowance_of(src_text):
    """成品端面距凸台根部内侧的工艺余量（连杆螺钉 2.5）。"""
    m = re.search(r'根部内侧\s*(\d+(?:\.\d+)?)', src_text or '')
    return float(m.group(1)) if m else None


def _clamp_free_end(op_text, state):
    """按「夹(紧) φD」找到夹持端，返回自由端 'left'/'right'（找不到给 None）。"""
    body = op_text or ''
    m = re.search(r'夹(?:紧)?\s*φ\s*(\d+(?:\.\d+)?)', body)
    if not m:
        # 另一种写法：「以 φ20(+0.4/+0.3)mm 外圆定位夹紧」「夹紧 φ48 外圆」
        tol = r'(?:\s*\([^)]*\))?\s*(?:mm)?'
        m = re.search(r'φ\s*(\d+(?:\.\d+)?)' + tol + r'[^。；;]{0,10}?夹紧',
                      body)
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if not m or zmin is None or zmax is None:
        return None
    d = float(m.group(1))
    mid_all = (float(zmin) + float(zmax)) / 2.0
    best = None
    for c in state.get('cylinders') or []:
        try:
            cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(cd - d) > 0.3:
            continue
        mid = (a + b) / 2.0
        if best is None or abs(mid - mid_all) > abs(best - mid_all):
            best = mid
    if best is None:
        return None
    return 'right' if abs(best - float(zmin)) < abs(best - float(zmax)) else 'left'


def _has_boss_at(state, dia, length, end):
    zmin, zmax = state.get('z_min'), state.get('z_max')
    for c in state.get('cylinders') or []:
        try:
            cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(cd - dia) > 0.3 or abs((b - a) - length) > 0.6:
            continue
        if end == 'left' and abs(a - float(zmin)) <= 0.8:
            return True
        if end == 'right' and abs(b - float(zmax)) <= 0.8:
            return True
    return False


def _boss_action_present(actions, dia, length, end):
    for a in actions:
        if a.get('type') != 'turn_outer':
            continue
        try:
            ad = float(a.get('dia'))
        except (TypeError, ValueError):
            continue
        if abs(ad - dia) > 0.3:
            continue
        try:
            frm, to = float(a.get('from')), float(a.get('to'))
        except (TypeError, ValueError):
            continue
        if end == 'left' and a.get('z_ref') == 'left_face' \
                and to <= length + 0.5 and frm >= -0.5:
            return True
        if end == 'right' and a.get('z_ref') == 'right_face' \
                and frm >= -length - 0.5 and to <= 0.5:
            return True
    return False


def _head_spec(op_text):
    """本序原文里的头部圆柱（直径, 长度），如「头部 φ45…长 15」。"""
    m = re.search(r'头部\s*φ\s*(\d+(?:\.\d+)?)[^。；;]{0,16}?长\s*'
                  r'(\d+(?:\.\d+)?)', op_text or '')
    if not m:
        return None
    return float(m.group(1)), float(m.group(2))


def _dia_at(state, z):
    """当前实体在 z 处的最外层外圆直径（找不到返回 None）。"""
    best = None
    for c in (state or {}).get('cylinders') or []:
        try:
            cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if a - 0.3 <= float(z) <= b + 0.3 and (best is None or cd > best):
            best = cd
    return best


def _covered_at(state, dia, lo, hi):
    """当前实体是否已经有一整段 φdia 圆柱盖住 [lo, hi]（不用再车）。"""
    for c in (state or {}).get('cylinders') or []:
        try:
            cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(cd - float(dia)) <= 0.3 and a <= lo + 0.3 and b >= hi - 0.3:
            return True
    return False


def _abs_span(action, zmin, zmax):
    """把 turn_outer 的 from/to 换算成绝对区间（换算不了返回 None）。"""
    try:
        frm, to = float(action.get('from')), float(action.get('to'))
    except (TypeError, ValueError):
        return None
    ref = action.get('z_ref')
    if ref == 'left_face':
        frm, to = float(zmin) + frm, float(zmin) + to
    elif ref == 'right_face':
        frm, to = float(zmax) + frm, float(zmax) + to
    elif ref != 'absolute':
        return None
    return min(frm, to), max(frm, to)


def fix_shoulder_chamfers(obj, src_text):
    """有尺寸链的工件：中段直径的「台阶倒角」只允许 harness 回填的那两条。

    模型常自己再写 φ34 C1，但 at 写在 φ34 圆柱中段（run88 的 130/71），
    刀切在圆柱中间把 φ34 劈成两截、肩部反而留 φ35 环。判据：带 at 的
    chamfer_outer、直径 ≈ 中段名义/中段+留磨量、note 不含 harness → 删。
    返回删除条数。
    """
    text = src_text or ''
    if '两侧' not in text:
        return 0
    m_mid = re.search(r'φ\s*(\d+(?:\.\d+)?)\s*\([^)]*\)\s*mm\s*处留磨量',
                      text)
    if not m_mid:
        return 0
    mid = float(m_mid.group(1))
    dias = (mid, mid + 0.5)
    dropped = 0
    for op in obj.get('ops') or []:
        acts = []
        for a in op.get('actions') or []:
            if (a.get('type') == 'chamfer_outer'
                    and a.get('at') is not None
                    and a.get('dia') is not None
                    and any(abs(float(a['dia']) - d) <= 0.3 for d in dias)
                    and 'harness' not in (a.get('note') or '')):
                dropped += 1
                continue
            acts.append(a)
        op['actions'] = acts
    return dropped


def fix_chamfer_order(obj):
    """把「先倒角、后面还要车同一端面」的端面倒角搬到最后一次 face_end 之后。

    与 check_chamfer_order 同一判据：倒的是端面缘（无 at）、同端后面还有
    face_end、且之后没有重倒同直径同端的倒角。搬到那次 face_end 所在工序的
    末尾（该序的车削都做完再倒），at 清空。返回移动条数。
    """
    ops = obj.get('ops') or []

    def side_of(a):
        ref = a.get('z_ref')
        if ref == 'left_face':
            return '-Z'
        if ref == 'right_face':
            return '+Z'
        return None

    moved = 0
    for i, op in enumerate(ops):
        keep = []
        for a in op.get('actions') or []:
            typ = a.get('type')
            if typ not in ('chamfer_outer', 'chamfer_inner')                     or a.get('at') is not None:
                keep.append(a)
                continue
            side = side_of(a)
            if side is None:
                keep.append(a)
                continue
            later = [j for j in range(i + 1, len(ops))
                     if any(x.get('type') == 'face_end' and x.get('side') == side
                            for x in ops[j].get('actions') or [])]
            if not later:
                keep.append(a)
                continue
            last = later[-1]
            redone = any(
                x.get('type') == typ and side_of(x) == side
                and abs(float(x.get('dia') or 0) - float(a.get('dia') or 0)) <= 0.3
                for j in range(last + 1, len(ops))
                for x in ops[j].get('actions') or [])
            if redone:
                keep.append(a)
                continue
            dest = ops[last].setdefault('actions', [])
            new = dict(a)
            new.pop('at', None)
            new['source'] = 'derived'
            new['note'] = ((a.get('note') or '')
                           + '（按倒角顺序：移到最后一次 face_end 之后重倒）')
            dest.append(new)
            moved += 1
        op['actions'] = keep
    return moved


def fill_chain_actions(op_obj, op_text, src_text, state_before):
    """把原文能算出来的坐标回填进本序动作：模型写类型/直径，位置由 harness 定。

    回填四块（都不读成品，只按原文数字和当前实体）：
      1. 尺寸链各段圆柱与段间圆角（工序 11 的 φ30/φ34.5/φ30 + R2/R1）；
      2. 工艺凸台本体：原文说「车工艺凸台 φ25×7.5」而实体上没有时补一条；
      2b. 头部圆柱：从凸台根部起、含端面余量，车到原文头长（run76 工序 10
          把头部 5..15 车成 φ35，后面任何回填都补不回来）；
      3. 铣凸台的 face_end 目标：每端去掉「凸台 7.5 + 余量 2.5」= 10mm。
    其余动作（倒角、槽、孔）仍用模型给的。返回 (obj, notes)。
    """
    state_before = state_before or {}
    # 复制每个 dict：回填会原地改 side/target/depth，若与调用方的对象共用，
    # 调用方用 `newop['actions'] != op['actions']` 判断改动时永远相等，
    # 改动静默丢失（run78 端面写反、铜套贯通孔误改都是这个原因）。
    acts = [dict(a) for a in op_obj.get('actions') or []]
    zmin = state_before.get('z_min')
    zmax = state_before.get('z_max')
    notes = []
    boss = _boss_spec(op_text, src_text)
    allow = _allowance_of(src_text) or 0.0
    # 2. 工艺凸台本体
    if boss and zmin is not None and '车工艺凸台' in (op_text or ''):
        end = _clamp_free_end(op_text, state_before)
        if end and not _has_boss_at(state_before, boss[0], boss[1], end) \
                and not _boss_action_present(acts, boss[0], boss[1], end):
            if end == 'left':
                acts.append({'type': 'turn_outer', 'dia': boss[0],
                             'z_ref': 'left_face', 'from': 0.0,
                             'to': boss[1], 'source': 'derived',
                             'note': 'harness 按原文回填工艺凸台 φ%g×%g（贴左端面）'
                                     % (boss[0], boss[1])})
            else:
                acts.append({'type': 'turn_outer', 'dia': boss[0],
                             'z_ref': 'right_face', 'from': -boss[1],
                             'to': 0.0, 'source': 'derived',
                             'note': 'harness 按原文回填工艺凸台 φ%g×%g（贴右端面）'
                                     % (boss[0], boss[1])})
            notes.append('补工艺凸台 φ%g×%g（%s 端）'
                         % (boss[0], boss[1], '左' if end == 'left' else '右'))
    # 2b. 头部圆柱（含端面余量），模型落在成品头部区间里的车削丢掉
    head = _head_spec(op_text)
    if head and boss and zmin is not None and '车工艺凸台' in (op_text or ''):
        end = _clamp_free_end(op_text, state_before)
        if end in ('left', 'right'):
            if end == 'left':
                root = float(zmin) + boss[1]
                head_face = root + allow
                lo, hi = root, head_face + head[1]
            else:
                root = float(zmax) - boss[1]
                head_face = root - allow
                lo, hi = head_face - head[1], root
            fin_lo, fin_hi = sorted((head_face, head_face + head[1]))
            keep, dropped_head = [], 0
            for a in acts:
                if a.get('type') == 'turn_outer':
                    sp = _abs_span(a, zmin, zmax)
                    if sp and min(sp[1], fin_hi) - max(sp[0], fin_lo) > 0.3:
                        dropped_head += 1
                        continue
                keep.append(a)
            acts = keep
            ref = 'left_face' if end == 'left' else 'right_face'
            base = float(zmin) if end == 'left' else float(zmax)
            acts.append({'type': 'turn_outer', 'dia': head[0],
                         'z_ref': ref, 'from': round(lo - base, 3),
                         'to': round(hi - base, 3), 'source': 'derived',
                         'note': 'harness 按原文回填头部 φ%g×%g（含端面余量）'
                                 % (head[0], head[1])})
            notes.append('回填头部 φ%g×%g（丢弃模型落在头部区间里的 %d 条车削）'
                         % (head[0], head[1], dropped_head))
    # 2b'. 径向贯通孔要超钻 1mm：depth 刚好等于该处外径时，孔壁在出口
    # 处贴着曲面收口，断面多出约 0.3mm（run77 的 φ6 孔就配不上）；参照链
    # 取「外径 + 1」超钻。原文没给孔深、注里写明贯通时才改。
    for a in acts:
        if a.get('type') != 'radial_hole':
            continue
        try:
            d0, sd = float(a.get('depth')), float(a.get('start_dia'))
        except (TypeError, ValueError):
            continue
        # 只有「深度刚好取成该处外径」才是模型按贯通处理的那一类；
        # depth 明显小于外径是真实的浅孔（铜套 op6 深 2），不能改。
        if abs(d0 - sd) <= 0.5:
            a['depth'] = round(sd + 1.0, 3)
            a['source'] = 'derived'
            notes.append('贯通孔深 %.3f → %.3f（外径 + 1 超钻）'
                         % (d0, a['depth']))
    # 2c. 两扁的轴向范围覆盖整个头部（含端面 C1 倒角）。模型常写成从
    # 倒角之后开始（run77 写成 1..15），0..1 的倒角整圈留下，X 方向到
    # ±22.5 而成品是 ±21（每侧 9.1 mm³、包围盒差 1.5）。
    hs = _head_spec(src_text)
    if hs and zmin is not None:
        for a in acts:
            if a.get('type') != 'mill_flats':
                continue
            at_min = None
            for c in state_before.get('cylinders') or []:
                try:
                    cd, ca, cb = (float(c['dia']), float(c['from']),
                                  float(c['to']))
                except (KeyError, TypeError, ValueError):
                    continue
                if abs(cd - hs[0]) > 0.3:
                    continue
                at_min = abs(ca - float(zmin)) <= abs(cb - float(zmax))
                break
            if at_min is None:
                continue
            ref = a.get('z_ref') or 'left_face'
            base = float(zmin) if ref == 'left_face' else float(zmax)
            lo = float(zmin) if at_min else float(zmax) - hs[1]
            hi = lo + hs[1]
            nf, nt = round(lo - base, 3), round(hi - base, 3)
            if a.get('from') != nf or a.get('to') != nt:
                old = (a.get('from'), a.get('to'))
                a['from'], a['to'] = nf, nt
                a['source'] = 'derived'
                notes.append('两扁轴向 %s..%s → %s..%s（覆盖整个头部，含倒角）'
                             % (old[0], old[1], nf, nt))
    # 2d. 磨后重倒 φ34 段两端的 C1：原文「φ34 段两端倒角 C1」在磨序里，
    # 磨削把 φ34.5 缩到 φ34，倒角要在磨后的 φ34 上重倒一次，肩部才干净
    # （参照链 op13 就是这么做的；只在工序 11 倒会留下 r17..r17.25 的一圈）。
    m_grind = re.search(r'磨\s*φ\s*(\d+(?:\.\d+)?)[^。；;]{0,12}?至'
                        r'[^。；;]{0,8}?φ\s*(\d+(?:\.\d+)?)', op_text or '')
    m_c2 = re.search(r'倒角\s*C\s*(\d+(?:\.\d+)?)', op_text or '')
    m_chain2 = re.search(r'(?m)^[^\n]*两侧[^\n]*$', src_text or '')
    if m_grind and m_c2 and m_chain2 and zmin is not None:
        gd = float(m_grind.group(2))
        gc = float(m_c2.group(1))
        _s3, fil3 = text_dimension_chain(m_chain2.group(0), src_text,
                                         state_before)
        if len(fil3) == 3:
            specs3 = []
            for z_face, fside in ((fil3[1][0], fil3[1][1]),
                                  (fil3[2][0], fil3[2][1])):
                if fside == '-Z':
                    specs3.append(('left_face', round(z_face - float(zmin), 3)))
                else:
                    specs3.append(('right_face',
                                   round(z_face - float(zmax), 3)))
            acts[:] = [a for a in acts
                       if not (a.get('type') == 'chamfer_outer'
                               and a.get('source') == 'derived'
                               and a.get('at') is not None
                               and abs(float(a.get('dia') or 0) - gd) <= 0.3
                               and any(a.get('z_ref') == r
                                       and abs(float(a['at']) - v) <= 0.5
                                       for r, v in specs3))]
            for zref, atv in specs3:
                acts.append({'type': 'chamfer_outer', 'dia': gd, 'c': gc,
                             'z_ref': zref, 'at': atv, 'source': 'derived',
                             'note': 'harness 按原文回填磨后 φ%g 肩部倒角 C%g'
                                     % (gd, gc)})
            notes.append('磨后重倒 φ%g 肩部 C%g ×2' % (gd, gc))
    # 3. 铣凸台的 face_end 目标：当前总长 − (凸台 + 余量)
    if boss and zmin is not None and '铣' in (op_text or '') \
            and '凸台' in (op_text or ''):
        cut = boss[1] + allow
        for a in acts:
            if a.get('type') != 'face_end':
                continue
            new_target = round((float(zmax) - float(zmin)) - cut, 3)
            old = a.get('target_length')
            if old is None or abs(float(old) - new_target) > 1e-6:
                a['target_length'] = new_target
                a['source'] = 'derived'
                notes.append('face_end 目标 %.3f → %.3f（当前总长 %.3f − 凸台 %.3f − 余量 %.3f）'
                             % (float(old) if old is not None else -1.0,
                                new_target, float(zmax) - float(zmin),
                                boss[1], allow))
            # 端面倒角的直径要对齐「切完之后」本端面的外径：螺纹端 φ30、
            # 头部端 φ45。模型常照抄 φ34.5/φ34（run77 工序 14/15 两条
            # 倒角就是这么失败的）。
            side = a.get('side')
            # 本序是螺纹端还是头部端：靠近凸台根部的一圈外径能区分
            # （螺纹端相邻是 φ30，头部端是 φ45）。run78 工序 14 把螺纹端
            # 写在 -Z，两刀都从左端切，头部被削掉 20mm。
            d_lo = _dia_at(state_before, float(zmin) + boss[1] + 5.0)
            d_hi = _dia_at(state_before, float(zmax) - boss[1] - 5.0)
            if d_lo is not None and d_hi is not None and abs(d_lo - d_hi) > 1.0:
                thread_side = '+Z' if d_hi < d_lo else '-Z'
                if '螺纹' in (op_text or ''):
                    want = thread_side
                else:
                    want = '-Z' if thread_side == '+Z' else '+Z'
                if a.get('side') != want:
                    a['side'] = want
                    a['source'] = 'derived'
                    notes.append('face_end 端面 %s → %s（螺纹端在 %s）'
                                 % (side, want, '右' if thread_side == '+Z' else '左'))
                side = want
            probe_z = (float(zmax) - cut - 0.5) if side == '+Z' \
                else (float(zmin) + cut + 0.5)
            # 端面外径优先从原文尺寸链来（螺纹端 = 链上最后一段 φ30、
            # 头部端 = 链上第一段 φ45），比按实体取样稳：实体在工序 10/11
            # 没走完时 189..190 还是 φ35，取样会得到错的 φ35。
            m_chain2 = re.search(r'(?m)^[^\n]*两侧[^\n]*$', src_text or '')
            segs2, _fil2 = text_dimension_chain(
                m_chain2.group(0), src_text, state_before) if m_chain2 \
                else ([], [])
            if len(segs2) == 4:
                end_d = segs2[-1][0] if side == '+Z' else segs2[0][0]
            else:
                end_d = _dia_at(state_before, probe_z)
            if end_d:
                seen = set()
                out = []
                for c in acts:
                    if c.get('type') != 'chamfer_outer' or c.get('at') is not None:
                        out.append(c)
                        continue
                    try:
                        cd = float(c.get('dia'))
                    except (TypeError, ValueError):
                        out.append(c)
                        continue
                    key = (c.get('z_ref'), c.get('type'))
                    if key in seen:
                        # 模型偶尔在同一端写两条端面倒角，第二条必是空刀
                        notes.append('丢弃重复的端面倒角 φ%g（%s）'
                                     % (cd, c.get('z_ref')))
                        continue
                    seen.add(key)
                    if abs(cd - end_d) > 0.3:
                        c['dia'] = end_d
                        c['source'] = 'derived'
                        notes.append('倒角直径 φ%g → 本端面外径 φ%g' % (cd, end_d))
                    out.append(c)
                acts[:] = out
            # 肩部 φ34.5 的 C1 本应在这里补，但 op13 磨削后台阶处是 φ34，
            # 在 φ34.5 上倒会报「当前外径 φ34 不符」；在 φ34 上倒只能切掉
            # 一半环。要精确只能按手工参照链的做法把这两条倒角放工序 11
            # （磨削前、φ34.5 上），而那需要工序 9/10 有 2.5 端面余量的
            # face_end 做基准，否则 check_chamfer_order 无法判定。本轮先不补。
            break
    # 2d'. 孔径没给深度、也没写 through 的 drill/bore，按通孔（铜套原文只写
    # 「钻孔 φ30」「内孔至 φ35」，深度全书未给；参照链按 A1 通孔处理）。
    for a in acts:
        if a.get('type') not in ('bore', 'drill'):
            continue
        if a.get('depth') is not None or a.get('through') is True:
            continue
        # 有的写法用 from/to 表示孔深（接头 φ15 深 60、偏心轴 φ3.3 深 12），
        # 那也是给了深度，不能当通孔。
        if a.get('from') is not None and a.get('to') is not None:
            continue
        a['through'] = True
        a['source'] = 'derived'
        notes.append('φ%g 孔按通孔（原文未给深度）' % float(a.get('dia') or 0))
    # 2f''. 空刀槽：窄环（宽 ≤ 10）在当前实体上已经是目标直径，说明这个槽
    # 前面某序已经提前开出来了（活塞杆工序 12 把 φ36 槽带到 100..107，工序 17
    # 的「切槽 7mm × φ36」就必然是空刀）。这是真实工艺，不是错误，标
    # allow_empty，免得结论被拖成 incomplete。
    for a in acts:
        if a.get('type') != 'turn_outer' or a.get('allow_empty')                 or zmin is None:
            continue
        try:
            gd = float(a.get('dia'))
            gf, gt = float(a.get('from')), float(a.get('to'))
        except (TypeError, ValueError):
            continue
        if abs(gt - gf) > 10.0:
            continue
        ref = a.get('z_ref')
        if ref == 'left_face':
            base = float(zmin)
        elif ref == 'right_face':
            base = float(zmax)
        else:
            continue
        cur = _dia_at(state_before, base + (gf + gt) / 2.0)
        if cur is not None and cur <= gd + 0.3:
            a['allow_empty'] = True
            a['source'] = 'derived'
            notes.append('φ%g 窄环已是目标直径（%.2f），标 allow_empty' % (gd, cur))
    # 2e''. 1:20 锥度与螺纹根部切槽（只补缺失）
    if zmin is not None:
        rt = _ratio_taper_span(op_text, src_text, state_before)
        if rt:
            db, ds, zref, frm, to = rt
            # 已有的 1:20 锥面也按原文重写区间/直径：多道磨削各写一段会把
            # 锥面切成几截（活塞杆 run27 末态在 994..1013 留下三段锥面，
            # 体积 +1128mm³），统一成 965..1025 一整段。
            hit = False
            for a in acts:
                if a.get('type') != 'turn_taper':
                    continue
                hit = True
                a['dia_start'], a['dia_end'] = db, ds
                a['z_ref'], a['from'], a['to'] = zref, frm, to
                a['source'] = 'derived'
                a['note'] = ('harness 按原文回填 1:20 锥段 φ%g→φ%g（%s %g..%g）'
                             % (db, ds, zref, frm, to))
            if not hit:
                acts.append({'type': 'turn_taper', 'dia_start': db, 'dia_end': ds,
                             'z_ref': zref, 'from': frm, 'to': to,
                             'source': 'derived',
                             'note': 'harness 按原文回填 1:20 锥段 φ%g→φ%g（%s %g..%g）'
                                     % (db, ds, zref, frm, to)})
                notes.append('补 1:20 锥段 φ%g→φ%g' % (db, ds))
            else:
                notes.append('按原文重写 1:20 锥段 φ%g→φ%g（%s %g..%g）'
                             % (db, ds, zref, frm, to))
        gr = _thread_groove_span(op_text, src_text, state_before)
        if gr and not any(a.get('type') == 'turn_outer'
                          and abs(float(a.get('dia') or 0) - gr[0]) <= 0.3
                          and a.get('from') is not None
                          and abs(min(float(a['from']), float(a['to']))
                                  - min(gr[2], gr[3])) <= 0.5
                          and abs(max(float(a['from']), float(a['to']))
                                  - max(gr[2], gr[3])) <= 0.5
                          for a in acts):
            gd, zref, frm, to = gr
            acts.append({'type': 'turn_outer', 'dia': gd, 'z_ref': zref,
                         'from': frm, 'to': to, 'source': 'derived',
                         'note': 'harness 按原文回填螺纹根部切槽 φ%g（%s %g..%g）'
                                 % (gd, zref, frm, to)})
            notes.append('补切槽 φ%g（%s %g..%g）' % (gd, zref, frm, to))
    # 2e'. 缺失键槽补位（只补没有 mill_keyway 的序）
    if zmin is not None:
        kw = _keyway_specs(op_text, state_before)
        if kw and not any(a.get('type') == 'mill_keyway' for a in acts):
            for dia, w, depth, lo, hi in kw:
                acts.append({'type': 'mill_keyway', 'dia': dia, 'depth': depth,
                             'width': w, 'z_ref': 'left_face',
                             'from': round(lo - float(zmin), 3),
                             'to': round(hi - float(zmin), 3),
                             'source': 'derived',
                             'note': 'harness 按原文回填键槽：φ%g 段 %g 长、深 %g、宽 %g'
                                     % (dia, round(hi - lo, 3), depth, w)})
                notes.append('补键槽 φ%g 段（%g..%g）' % (dia, lo, hi))
    # 2e. 缺失特征补位：六方 / 锥段。只补模型没写的，已有动作一律不动——
    # 手检参照链里这些动作是对的，覆盖反而有风险。
    if zmin is not None:
        hx = _hex_span(op_text, src_text, state_before)
        if hx and not any(a.get('type') == 'mill_hex' for a in acts):
            w, zref, frm, to = hx
            acts.append({'type': 'mill_hex', 'across_flats': w,
                         'z_ref': zref, 'from': frm, 'to': to,
                         'source': 'derived',
                         'note': 'harness 按原文回填六方：对边 %g、%s 偏移 %g..%g'
                                 % (w, zref, frm, to)})
            notes.append('补六方 %g（%s %g..%g）' % (w, zref, frm, to))
        tp = _taper_span(op_text, state_before)
        if tp and not any(a.get('type') == 'turn_taper' for a in acts):
            d_in, d_out, zref, frm, to = tp
            acts.append({'type': 'turn_taper', 'dia_start': d_in,
                         'dia_end': d_out, 'z_ref': zref,
                         'from': frm, 'to': to, 'source': 'derived',
                         'note': 'harness 按原文回填锥段 φ%g→φ%g（%s %g..%g）'
                                 % (d_in, d_out, zref, frm, to)})
            notes.append('补锥段 φ%g→φ%g（%s %g..%g）'
                         % (d_in, d_out, zref, frm, to))
    # 1. 尺寸链
    segs, fillets = text_dimension_chain(op_text, src_text, state_before)
    if not segs:
        if notes:
            op_obj = dict(op_obj)
            op_obj['actions'] = [dict(a) for a in acts]
        return op_obj, notes
    chain_d = {round(d, 2) for d, _, _ in segs}
    # 圆角按「小圆直径 + 半径」认成同一个特征：模型写的位置不对时整条丢掉、
    # 由 harness 在正确位置重写。留着两条会一条成功一条失败，结论被判成
    # incomplete（run75 工序 11 叠了 12 条，其中 9 条失败）。
    gen_f = {(round(float(small), 2), round(float(radius), 2))
             for _, _, radius, small, _ in fillets}
    no_face = '不车端面' in (op_text or '')
    kept, dropped, dropped_face, dropped_f = [], 0, 0, 0
    for a in acts:
        if (a.get('type') == 'turn_outer'
                and isinstance(a.get('dia'), (int, float))
                and round(float(a['dia']), 2) in chain_d):
            dropped += 1
            continue
        if a.get('type') == 'fillet_outer':
            try:
                key = (round(float(a.get('dia')), 2),
                       round(float(a.get('radius')), 2))
            except (TypeError, ValueError):
                key = None
            if key in gen_f:
                dropped_f += 1
                continue
        # 原文明确「本序不车端面」时，模型额外加的 face_end 会把左/右端面
        # 挪掉，回填的链偏移就跟着整体错位（run69 的 +5）。
        if no_face and a.get('type') == 'face_end':
            dropped_face += 1
            continue
        kept.append(a)
    for d, lo, hi in segs:
        # 已经是这段直径并整段盖住（典型是头部 φ45 在上一序刚车过），
        # 再车一刀会是空刀，重演判「没有去除材料」把结论拖成 incomplete。
        if _covered_at(state_before, d, lo, hi):
            continue
        kept.append({'type': 'turn_outer', 'dia': d, 'z_ref': 'left_face',
                     'from': round(lo - zmin, 3), 'to': round(hi - zmin, 3),
                     'source': 'derived',
                     'note': 'harness 按原文尺寸链回填（%.3f..%.3f）'
                             % (lo, hi)})
    added_f = 0
    for z_face, side, radius, small, shoulder in fillets:
        added_f += 1
        kept.append({'type': 'fillet_outer', 'dia': small,
                     'shoulder_dia': shoulder, 'radius': radius,
                     'side': side, 'z_ref': 'left_face',
                     'at': round(z_face - zmin, 3), 'source': 'derived',
                     'note': 'harness 按尺寸链回填的段间圆角'})
    # φ34.5 两个肩部倒角 C1：R1 圆弧只切到 φ32，肩面到 φ34.5 之间还剩
    # 1mm 的环（每处约 106.5 mm³，run77 的残留误差就是它）。原文的
    # 「φ34 段两端倒角 C1」切的就是这两个肩；和手工参照链一样放在工序 11、
    # 磨削前在 φ34.5 上倒。check_chamfer_order 现在能用毛坯总长算累计
    # 去除量（70/130 ≥ 20），不会再误报。
    m_c = re.search(r'倒角\s*C\s*(\d+(?:\.\d+)?)', src_text or '')
    added_c = 0
    if m_c and len(segs) == 4 and len(fillets) == 3:
        c_val = float(m_c.group(1))
        mid_d = segs[2][0]
        # 倒角要倒的是 φ34.5 这一段的两端：R1 圆角的小圆柱在哪一侧，
        # φ34.5 就在另一侧，z_ref 要取 φ34.5 那一端，否则探针会量到
        # 相邻的 φ30 上（run77 第一版就是 120 处报了「当前外径 φ30」）。
        specs = []
        for z_face, fside in ((fillets[1][0], fillets[1][1]),
                              (fillets[2][0], fillets[2][1])):
            if fside == '-Z':
                specs.append(('left_face', round(z_face - zmin, 3)))
            else:
                specs.append(('right_face', round(z_face - zmax, 3)))
        kept = [a for a in kept
                if not (a.get('type') == 'chamfer_outer'
                        and a.get('at') is not None
                        and abs(float(a.get('dia') or 0) - mid_d) <= 0.3
                        and any(a.get('z_ref') == r
                                and abs(float(a['at']) - v) <= 0.5
                                for r, v in specs))]
        for zref, atv in specs:
            added_c += 1
            kept.append({'type': 'chamfer_outer', 'dia': mid_d, 'c': c_val,
                         'z_ref': zref, 'at': atv,
                         'source': 'derived',
                         'note': 'harness 按原文回填 φ%g 台阶肩部倒角 C%g'
                                 % (mid_d, c_val)})
    op_obj = dict(op_obj)
    # 每个 dict 都复制一份：原地改 side/target 时若还共用同一个 dict，
    # 调用方用 `newop['actions'] != op['actions']` 判断「有没有改动」会
    # 永远相等，回填结果静默丢失（run78 工序 14 端面写反就是这种）。
    op_obj['actions'] = [dict(a) for a in kept]
    note = ('链上 %d 条车削、%d 条圆角由 harness 回填（丢弃模型写的 %d 条车削）'
            % (len(segs), added_f, dropped))
    if dropped_f:
        note += '、%d 条同特征圆角' % dropped_f
    if dropped_face:
        note += '；按原文「本序不车端面」丢弃 %d 条 face_end' % dropped_face
    notes.append(note)
    return op_obj, notes


def check_side_segment_lengths(op_text, actions, state_before):
    """「……两侧 φD 段：靠 X 一侧长 A、Y 一侧长 B」时，φD 的圆柱长度是 A/B。

    连杆螺钉 run15 工序 11：原文「φ34 段长 58mm，其两侧 φ30 段：靠 φ45
    头部一侧长 42mm、螺纹端一侧长 68mm，R2、R1 过渡计入相邻段」。模型把
    「R2、R1 计入」理解成「从 42 里扣掉 R2+R1」，φ30 只车了 39、后面只车了
    67，整条链从 φ34 起右移 3.9mm；体积差 −94mm³（0.06%）、截面 0.00%，
    只有圆柱/平面配不上。R2/R1 是段与段之间额外的过渡区（成品 φ30 圆柱
    17..59、φ34 圆柱 61..119、φ30 圆柱 121..189），不是从点名长度里扣。
    """
    body = op_text or ''
    if '两侧' not in body:
        return []
    # 允许「两侧 φ30 段」和「两侧 φ30 圆柱段」两种写法：文本改写后带
    # 「圆柱」二字曾让这条检查整段失效（run44 之后的所有轮都没被拦住）。
    m = re.search(r'两侧\s*φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*(?:圆柱)?\s*段',
                  body)
    if not m:
        return []
    dia = float(m.group(1))
    want = [float(x) for x in re.findall(
        r'一侧长\s*(\d+(?:\.\d+)?)', body)]
    if len(want) < 2:
        return []
    spans = [(k, hi - lo) for k, d, lo, hi in
             _collect_turns(actions, state_before or {})
             if abs(d - dia) <= 0.3]
    errors = []
    left = list(spans)
    missing = []
    for w in want:
        # 容差 1.2：段与段之间留 R1 的 1mm 余料、或把段车到端面多 1mm，
        # 都在合理范围；run15 那种把 R2+R1 从 42 里扣掉（39）才要报。
        hit = next((s for s in left if abs(s[1] - w) <= 1.2), None)
        if hit:
            left.remove(hit)
        else:
            missing.append(w)
    # 位置链：段长对了还不够，起点必须按「头部 → R2 → 段 → 2R → 段 …」
    # 依次排开。run18 段长只差 1mm（41/58/68，容差内通过），但每段都提前
    # 1mm，末态在三个台阶处各留一圈 1mm 的 φ35（体积 +1949mm³、包围盒 0、
    # 截面 0.00%，只有圆柱/平面配不上）。
    chain = ''
    pos_err = ''
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    mh = re.search(r'头部\s*φ?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*长\s*'
                   r'(\d+(?:\.\d+)?)', body)
    mm_mid = re.search(r'φ\s*(\d+(?:\.\d+)?)[^。；;]{0,10}?段长\s*'
                       r'(\d+(?:\.\d+)?)', body)
    rr = [float(x) for x in re.findall(r'车\s*R\s*(\d+(?:\.\d+)?)', body)]
    turns = _collect_turns(actions, state_before or {})
    if (zmin is not None and zmax is not None and mh and mm_mid
            and len(rr) >= 2):
        head_dia, head_len = float(mh.group(1)), float(mh.group(2))
        face, sign = _head_face_of(head_dia, state_before, zmin, zmax)
        if face is not None:
            r_head, r_mid = rr[0], rr[1]
            mid_dia, mid_len = float(mm_mid.group(1)), float(mm_mid.group(2))
            z = face + sign * (head_len + r_head)
            exp = [(dia, z, z + sign * want[0])]
            z = z + sign * (want[0] + 2.0 * r_mid)
            exp.append((mid_dia, z, z + sign * mid_len))
            z = z + sign * (mid_len + 2.0 * r_mid)
            exp.append((dia, z, z + sign * want[1]))
            chain = ('；按这句排出来的链是：'
                     + '、'.join('φ%g 绝对 z %.3f..%.3f（left_face 偏移 '
                                '%.3f..%.3f）' % (d, lo, hi, lo - zmin, hi - zmin)
                                for d, lo, hi in exp)
                     + '（头部 %.1f 之后先让 R%g，台阶两侧各让 R%g）'
                     % (head_len, r_head, r_mid))
            bad = []
            for i, (d, lo, hi) in enumerate(exp):
                cand = [t for t in turns if abs(t[1] - d) <= 0.3]
                if not cand:
                    continue
                got = min(cand, key=lambda t: abs(t[2] - lo))
                tags = []
                if abs(got[2] - lo) > 0.6:
                    tags.append('起点 %.3f（应 %.3f）' % (got[2], lo))
                # 最后一段的远端可能一路车到工艺凸台端面，不强行对齐
                if i < len(exp) - 1 and abs(got[3] - hi) > 0.6:
                    tags.append('终点 %.3f（应 %.3f）' % (got[3], hi))
                if tags:
                    bad.append('φ%g 现在 %s' % (d, '、'.join(tags)))
            if bad:
                pos_err = ('；位置也不对：' + '；'.join(bad)
                           + '。不要先把 R 从点名长度里扣掉——按上面的链写 '
                           'from/to')
    if not missing and not pos_err:
        return []
    errors.append(
        '原文「%s」：φ%g 段在两侧的长分别是 %s mm，这是**圆柱本身的长度**，'
        'R2/R1 圆角是两侧额外的过渡区，不要从点名长度里扣掉。本序 φ%g 的'
        '车削跨度是 %s。请把两侧 φ%g 段分别车成 %s 长，段与段之间留出 '
        'R2/R1 的过渡位置%s%s'
        % (m.group(0), dia, '、'.join('%g' % w for w in want), dia,
           '、'.join('%.3f' % s for _, s in spans) or '不存在', dia,
           '、'.join('%g' % w for w in want), chain, pos_err))
    return errors


_SEG_CHAMFER = re.compile(
    r'φ\s*(\d+(?:\.\d+)?)[^。；;]{0,10}?段[^。；;]{0,24}?倒角\s*[Cc]\s*'
    r'(\d+(?:\.\d+)?)')


def check_segment_chamfers(op_text, full_text, op_name, actions, state_before):
    """「φD 段两端…端面倒角 C」要在该段两端各倒一条，磨后按名义直径重倒。

    连杆螺钉 工序 11「φ34 段两端根部车 R1、端面倒角 C1」：两端的 45° 倒角
    落在 φ34 段与两侧 φ30 的台阶上，成品里是 60..61 / 119..120 两个锥面。
    模型只在本序给 φ25 端面倒了角，这两条一直没建；工序 13 把 φ34.5 磨到
    φ34 后也没有按新直径重倒（R47），末态缺两个锥面、台阶处各留一圈 φ35。
    """
    # 只在磨序查：段长/圆角在做外圆的那一序成形，倒角随磨到名义直径一起
    # 重倒（R47）。精车序写不写在参照链里两种都有，不能硬卡。
    if '磨' not in (op_name or ''):
        return []
    found = [(float(m.group(1)), float(m.group(2)))
             for m in _SEG_CHAMFER.finditer(full_text or '')]
    if not found:
        return []
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    champs = []
    for a in actions or []:
        if a.get('type') != 'chamfer_outer' or a.get('source') == 'pending':
            continue
        ref = a.get('z_ref')
        base = zmin if ref == 'left_face' else zmax if ref == 'right_face' else None
        if base is None:
            continue
        try:
            champs.append((float(a.get('dia')),
                           base + float(a.get('at', 0.0))))
        except (TypeError, ValueError):
            continue
    errors = []
    seen = set()
    for dia, c in found:
        if dia in seen:
            continue
        seen.add(dia)
        for _, d, lo, hi in _collect_turns(actions, state_before or {}):
            if abs(d - dia) > 0.6:
                continue
            # 倒角切在段端面外那一圈空档里（和 R 圆角共用同一个台阶面）：
            # 下端 at = lo - c（材料在 +Z 侧，z_ref 取 left_face），上端
            # at = hi + c（材料在 -Z 侧，z_ref 必须取 right_face——用
            # left_face 时刀具体往 +Z 探，取到的是另一段 φ30，重演会报
            # 「外倒角 φ34 与端面内 1mm 处 φ30 不符」，run29 工序 13 就
            # 是照了旧提示在 at=120 上写 left_face 才一直不收敛）。
            for end, at, ref, base in ((lo, lo - c, 'left_face', zmin),
                                       (hi, hi + c, 'right_face', zmax)):
                if any(abs(cd - d) <= 0.6 and abs(cz - at) <= 0.8
                       for cd, cz in champs):
                    continue
                errors.append(
                    '原文「φ%g 段…端面倒角 C%g」要求 φ%g 段两端各一条 C%g 倒角，'
                    '切在段端面外那一圈台阶空档里。本序 φ%g 段（绝对 z '
                    '%.3f..%.3f）的%s端缺倒角：用 chamfer_outer(dia=%g, c=%g, '
                    'z_ref=%s, at=%.3f)（绝对 z=%.3f）。磨序把留磨尺寸磨到 '
                    'φ%g 后要按 φ%g 重倒（R47）'
                    % (dia, c, dia, c, d, lo, hi,
                       '下' if end == lo else '上', d, c, ref, at - base, at,
                       dia, dia))
    return errors


def check_chamfer_before_future_face(op_text, future_text, actions):
    """后续还有面车/铣凸台时，本序不要倒端面上的角——会被整条切掉。

    连杆螺钉 run37（temperature 0）：工序 11/12 在螺纹端面倒了 C1，后面
    工序 14「铣螺纹一端工艺凸台、与端面平齐」还要面车该端，倒角被切掉；
    整链契约报 5 条「倒角先倒、后续 face_end 再车该端面」，修表 10 轮
    也改不出来。倒角要推迟到最后一次面车之后。
    """
    body = op_text or ''
    future = future_text or ''
    # 只认真正的端面加工写法；「车另一端各部：自左端面…」这类是引用端面，
    # 不是面车（输出轴参照链 op5 曾被误报）。
    # 只盯「后续要铣掉工艺凸台」这一种：它必然面车该端，而且模型在早期
    # 工序看不到这一点。「车端面」类的先后由整链契约 check_chamfer_order
    # 负责（调整偏心轴参照链 op3 的倒角会被后续工序按新直径重倒，不是错）。
    if not re.search(r'铣[^。；;]{0,24}凸台', future):
        return []
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'chamfer_outer' or a.get('source') == 'pending':
            continue
        try:
            at = float(a.get('at', 0.0) or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        if abs(at) > 0.6:
            continue
        ref = a.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        m = re.search(r'铣[^。；;]{0,24}凸台', future)
        hint = ('后续原文「%s」' % m.group(0)) if m else '后续还有面车'
        errors.append(
            '本序第 %d 条 chamfer_outer 倒在本端面上，但%s还要车/铣该端面，'
            '这条倒角会被整条切掉（末态少一条倒角，重演不报错）。把倒角'
            '推迟到最后一次面车之后的那一序，本序不要倒'
            % (k, hint))
    return errors


def check_boss_creation(op_text, actions, state_before=None):
    """原文「车工艺凸台…φDmm × Lmm」要在该端真车出这个凸台。

    连杆螺钉 run34（temperature 0）工序 10：原文「车工艺凸台（中心孔部分）
    φ25mm × 7.5mm，尺寸 φ48mm 车至 φ45mm」，模型只车了 φ45 0..15、没建
    φ25 凸台；工序 15「铣另一端工艺凸台」的 face_end 因此切进头部 7.5mm，
    末态 φ45 只剩 6.5、整件 −6.6%。凸台是中间态，但必须先做出来（R19），
    否则后续切除工序无料可切、直接吃掉头部。
    """
    body = op_text or ''
    m = re.search(r'车\s*工艺凸台[^。；;]{0,24}?φ\s*(\d+(?:\.\d+)?)'
                  r'(?:[^。；;]{0,10}?[×xX]\s*(\d+(?:\.\d+)?)'
                  r'|[^。；;]{0,10}?长\s*(\d+(?:\.\d+)?))', body)
    if not m:
        return []
    dia = float(m.group(1))
    width = float(m.group(2) or m.group(3))
    # 凸台是贴着本端面车出来的小颈，必须真切（allow_empty 的空动作不算，
    # run41 工序 10 就在右端写了一条 allow_empty 的 φ25 应付检查），并且
    # 要和本序更大直径的车削相邻——只在对端写一条、离头部很远也不算。
    turns = [(d, lo, hi)
             for _, d, lo, hi in _collect_turns(actions, state_before or {})]
    if not turns:
        return []
    for d, lo, hi in turns:
        if abs(d - dia) > 0.3 or abs((hi - lo) - width) > 0.6:
            continue
        near = [t for t in turns if t[0] > dia + 5.0
                and (abs(t[1] - hi) <= 1.0 or abs(t[2] - lo) <= 1.0)]
        if near:
            return []
    return ['原文「%s」要求在这一端车出 φ%g×%g 的工艺凸台，本序没有对应的 '
            'turn_outer。凸台是中间态但要真做出来（R19）：写成 turn_outer'
            '(dia=%g, 该端面偏移 0..%g)；不建的话后面「铣工艺凸台」的 '
            'face_end 无料可切，会直接切进头部'
            % (m.group(0), dia, width, dia, width)]


def check_grind_must_act(op_text, op_name, kind, actions, state_before):
    """磨序不能写成 neutral：当前实体还有留磨段时必须磨到名义直径。

    连杆螺钉 run67 工序 13（磨 φ34.5 至 φ34）被写成 neutral、无动作，
    末态留着 φ34.5（圆柱配不上）。判据：原文「磨 φA … 至 φB」且当前实体
    还有 φA 段，本序就必须有 dia=φB 的车削。
    """
    if '磨' not in (op_name or ''):
        return []
    m = re.search(r'磨\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,16}?至\s*'
                  r'(?:图样要求\s*)?φ?\s*(\d+(?:\.\d+)?)', op_text or '')
    if not m:
        return []
    src_d, dst_d = float(m.group(1)), float(m.group(2))
    cyls = []
    for c in (state_before or {}).get('cylinders') or []:
        try:
            cyls.append(float(c['dia']))
        except (KeyError, TypeError, ValueError):
            continue
    has_allow = any(abs(d - src_d) <= 0.3 for d in cyls)
    if not has_allow:
        return []
    done = any(a.get('type') == 'turn_outer'
               and isinstance(a.get('dia'), (int, float))
               and abs(float(a['dia']) - dst_d) <= 0.3
               for a in actions or [])
    if done and kind != 'neutral':
        return []
    return ['当前实体还有 φ%g 的留磨段，本序（磨）必须把它磨到 φ%g：'
            'kind 写 removal，并写一条 turn_outer(dia=%g, 覆盖该段全长)；'
            '写成 neutral/空动作会让留磨尺寸留在成品里'
            % (src_d, dst_d, dst_d)]


_NEUTRAL_PROCS = ('下料', '锻造', '热处理', '划线', '检验', '入库')


def check_neutral_process_ops(op_name, kind, actions):
    """下料/锻造/热处理/划线/检验/入库 不是去除工序：必须 neutral、无动作。

    连杆螺钉 run61 工序 1（下料）被写成 removal + 一条 φ41→φ37 车削，
    触发“后续还提到 φ41”的检查，每轮都报 1 条错、跑满 11 轮才放弃。
    """
    name = op_name or ''
    if not any(w in name for w in _NEUTRAL_PROCS):
        return []
    if kind == 'neutral' and not [a for a in (actions or [])
                                  if isinstance(a, dict)]:
        return []
    return ['本序（%s）不是去除工序：kind 写 neutral、actions 为空；'
            '毛坯和材料状态由 data 里的毛坯 STEP 给定，不要在本序写车削'
            % name]


def check_empty_turn_lie(op_text, actions, state_before):
    """标了 allow_empty 的车削，如果实体在该区间还有料，就是假空动作。

    连杆螺钉 run53 工序 10 把 φ25 凸台、φ45 头部三条车削全标成
    allow_empty（以为毛坯已经是目标尺寸），头部根本没车出来、整件偏 7.5。
    判据只看当前实体：该区间中心还有比目标直径大的圆柱 → 这一刀是真实
    去料，不能标 allow_empty。
    """
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    cyls = []
    for c in state_before.get('cylinders') or []:
        try:
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
        except (KeyError, TypeError, ValueError):
            continue
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_outer' or not a.get('allow_empty'):
            continue
        try:
            d = float(a.get('dia'))
        except (TypeError, ValueError):
            continue
        span = _abs_span(a, zmin, zmax)
        if not span:
            continue
        lo, hi = span
        big = None
        for cd, a0, b0 in cyls:
            mid = 0.5 * (a0 + b0)
            if lo - 0.1 <= mid <= hi + 0.1 and cd > d + 0.3:
                big = cd if big is None else max(big, cd)
        if big is None:
            continue
        errors.append(
            '本序第 %d 条 turn_outer 标了 allow_empty，但当前实体在 %.1f..%.1f'
            ' 还有 φ%g 的料（目标是 φ%g）——这一刀是真实去料，去掉 '
            'allow_empty' % (k, lo, hi, big, d))
    return errors


def check_boss_face_side(op_text, actions, state_before, src_text=None, op_name=None):
    """铣凸台的面车只能切在**有凸台的那一端**，目标长度 = 当前总长 − 凸台长。

    连杆螺钉 run43 工序 15：左端凸台已被工序 14 切掉，模型又对 -Z 端面车
    到 190，把 φ45 头部连同有效长度切掉 12.5（末态 φ45 只剩 1.5、−6.6%）。
    判据：面车前看当前实体两端有没有凸台（贴端面、直径明显小于相邻段的
    短圆柱），没有凸台的那一端不能面车；有凸台时 target 必须是总长 − 凸台长。
    """
    body = op_text or ''
    # 只有「铣/切除凸台」这一序才只能在凸台端面车；「车工艺凸台」那一序
    # 同时还要把另一端面车到长度（柱塞 op4、连杆螺钉参照链 op10 都是如此）。
    if '工艺凸台' not in body:
        return []
    if op_name is not None:
        if '铣' not in (op_name or ''):
            return []
    elif not re.search(r'铣|切除|切去|切掉', body):
        return []
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    total = float(zmax) - float(zmin)
    cyls = []
    for c in state_before.get('cylinders') or []:
        try:
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
        except (KeyError, TypeError, ValueError):
            continue
    big = max([d for d, _, _ in cyls], default=0.0)
    ends = {}
    for cd, frm, to in cyls:
        # 只有「明显比主体细」的短端段才算工艺凸台；φ45 头部贴端面不算。
        if big > 0 and cd > 0.8 * big:
            continue
        if abs(frm - float(zmin)) <= 0.6:
            ends.setdefault('-Z', (cd, abs(to - frm)))
        elif abs(to - float(zmax)) <= 0.6:
            ends.setdefault('+Z', (cd, abs(to - frm)))
    # 「螺纹一端」必须是有螺纹的那一端：端部主外径等于螺纹直径（φ30），
    # 不是 φ45 头部。run61 工序 14 把 -Z（φ45 端）面车到 190，头部被切。
    m_thread = re.search(r'车螺纹部分至\s*φ\s*(\d+(?:\.\d+)?)',
                         src_text or '') or re.search(r'M\s*(\d+(?:\.\d+)?)',
                                                      src_text or '')
    thread_dia = float(m_thread.group(1)) if m_thread else None

    def _end_main_dia(side):
        edge = float(zmin) if side == '-Z' else float(zmax)
        cands = [d for d, aa, bb in cyls
                 if abs(aa - edge) <= 40 or abs(bb - edge) <= 40]
        return max(cands) if cands else None

    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'face_end' or a.get('source') == 'pending':
            continue
        side = a.get('side')
        if side not in ('+Z', '-Z'):
            continue
        if '螺纹一端' in body and thread_dia:
            md = _end_main_dia(side)
            if md is not None and abs(md - thread_dia) > 0.6:
                other = '+Z' if side == '-Z' else '-Z'
                errors.append(
                    '本序是「螺纹一端」的凸台：该端主外径应为 φ%g；'
                    '本序第 %d 条 face_end 写到了 %s 端（主外径 φ%g），'
                    '那是另一端。螺纹端在 %s 端，只切那一端的凸台'
                    % (thread_dia, k, side, md, other))
                continue
        if side not in ends:
            errors.append(
                '本序第 %d 条 face_end 在 %s 端，但当前实体这一端没有工艺凸台'
                '（两端凸台：%s）。面车会直接切进有效长度；凸台在另一端，'
                '把 face_end 换到有凸台的那一端'
                % (k, '右(+Z)' if side == '+Z' else '左(-Z)',
                   '、'.join('%s φ%g×%.3f' % (s, d, ln)
                            for s, (d, ln) in ends.items()) or '无'))
    return errors


def check_boss_cut_order(op_text, actions, state_before, src_text=None, op_name=None):
    """铣凸台一次只能切本端：把总长切到 L 时，另一端不能还有凸台。

    连杆螺钉 run63：工序 14 对 +Z 面车到 190，一次把两端的 7.5 都算在
    右端；工序 15 再对 -Z 车到 190 已无料可切，左端 φ25×7.5 凸台留在
    成品长度以内（末态 φ45 只有 14、左端多一段 φ25）。
    """
    body = op_text or ''
    if '工艺凸台' not in body:
        return []
    if op_name is not None:
        if '铣' not in (op_name or ''):
            return []
    elif not re.search(r'铣|切除|切去|切掉', body):
        return []
    m_total = re.search(r'总长\s*(\d+(?:\.\d+)?)', src_text or '')
    if not m_total:
        return []
    want = float(m_total.group(1))
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    cyls = []
    for c in state_before.get('cylinders') or []:
        try:
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
        except (KeyError, TypeError, ValueError):
            continue
    big = max([d for d, _, _ in cyls], default=0.0)

    def boss_at(side):
        edge = float(zmin) if side == '-Z' else float(zmax)
        for d, a, b in cyls:
            if big > 0 and d > 0.8 * big:
                continue
            if abs(a - edge) <= 0.6 or abs(b - edge) <= 0.6:
                return d, abs(b - a)
        return None

    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'face_end' or a.get('allow_empty'):
            continue
        side = a.get('side')
        if side not in ('+Z', '-Z'):
            continue
        tgt = a.get('target_length')
        if not isinstance(tgt, (int, float)) or abs(float(tgt) - want) > 0.5:
            continue
        other = '-Z' if side == '+Z' else '+Z'
        b = boss_at(other)
        if b:
            errors.append(
                '本序第 %d 条 face_end 把总长切到 %g，但另一端（%s）还有 '
                'φ%g×%g 的工艺凸台——这一序只能切本端（%s 端）的凸台，'
                '目标应是「当前总长 − %g」；另一端的凸台留给另一道铣凸台'
                '工序。否则那 %g 会留在成品长度以内（run63 就是这样，'
                'φ45 只有 14）'
                % (k, want, other, b[0], b[1], side, b[1], b[1]))
    return errors


def check_boss_face_end(op_text, actions, state_before, src_text=None,
                        future_text='', op_name=None):
    """原文「铣…工艺凸台，与…平齐」时，本序必须用 face_end 把凸台切掉。

    连杆螺钉 run21 工序 14/15 都写成 kind=neutral、没有动作：φ25×7.5 的
    工艺凸台留到末态，包围盒差 7.5mm、体积多 900mm³ 左右。凸台是中间态
    （R7），成品里没有；两端凸台分两序各切一次（R20），用 face_end 切到
    凸台根部即可，不要求真的用铣削动作。
    最后一次铣凸台之后总长要回到成品总长（连杆螺钉 run47 工序 15 切到
    195，留下 5mm 凸台、包围盒差 5）。
    """
    body = op_text or ''
    if '工艺凸台' not in body:
        return []
    if op_name is not None:
        if '铣' not in (op_name or ''):
            return []
    elif '铣' not in body:
        return []
    if any(a.get('type') == 'face_end' and a.get('source') != 'pending'
           for a in (actions or [])):
        # 铣凸台只会切掉总长之外的那一段：任何一序的 target 都不能小于
        # 成品总长（run54 工序 14/15 连切成 182.5/175，直接吃进有效长度）。
        if src_text:
            zmin0 = (state_before or {}).get('z_min')
            zmax0 = (state_before or {}).get('z_max')
            if zmin0 is not None and zmax0 is not None:
                for a in actions or []:
                    if a.get('type') != 'face_end' or a.get('allow_empty'):
                        continue
                    tgt = a.get('target_length')
                    if isinstance(tgt, (int, float)) and abs(
                            float(tgt) - (float(zmax0) - float(zmin0))) < 0.5:
                        return ['本序第 %s 条 face_end 的 target_length 等于'
                                '当前总长 %.3f（空操作）：铣凸台必须真切掉'
                                '本端凸台（目标 = 当前总长 − 凸台长）'
                                % (a.get('type'), float(tgt))]
            m = re.search(r'总长\s*(\d+(?:\.\d+)?)', src_text)
            if m:
                want = float(m.group(1))
                for a in actions or []:
                    if a.get('type') != 'face_end' or a.get('allow_empty'):
                        continue
                    tgt = a.get('target_length')
                    if not isinstance(tgt, (int, float)):
                        continue
                    if float(tgt) < want - 0.5:
                        return ['原文「%s」是铣凸台（凸台在总长之外），切完总长'
                                '不能小于 %g；本序 target_length=%.3f，会切进'
                                '有效长度 %.3f'
                                % (body[:40], want, float(tgt),
                                   want - float(tgt))]
                    if (not re.search(r'铣[^。；;]{0,24}凸台', future_text or '')
                            and abs(float(tgt) - want) > 0.5):
                        return ['原文「%s」是最后一次铣凸台，切完总长必须回到 '
                                '%g；本序 target_length=%.3f，会留下 %.3f 的'
                                '凸台（包围盒差同样多）'
                                % (body[:40], want, float(tgt),
                                   float(tgt) - want)]
        return []
    hint = ''
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if zmin is not None and zmax is not None:
        cur = float(zmax) - float(zmin)
        stub = ''
        for c in (state_before or {}).get('cylinders') or []:
            try:
                cd, frm, to = float(c['dia']), float(c['from']), float(c['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(frm - zmin) <= 0.5 or abs(to - zmax) <= 0.5:
                stub = ('当前实体%s端有一个 φ%g 的凸台（长 %.3f）；'
                        % ('小 z' if abs(frm - zmin) <= 0.5 else '大 z',
                           cd, abs(to - frm)))
                break
        hint = ('本序之前实体总长 %.3f。%sface_end 的 target_length 取'
                '「当前总长 − 该端凸台长」，两端凸台分两序各切一次（R20）'
                % (cur, stub))
    return ['原文「%s」要求铣掉工艺凸台，但本序没有 face_end。工艺凸台是'
            '中间态（R7），成品里不存在：用 face_end 把该端面切到凸台根部。'
            '%s。写成 neutral / 空动作会让凸台留到末态，包围盒和体积都会'
            '差一截' % (body[:60], hint)]


def check_flats_present(op_text, actions):
    """原文「铣 φX 处 Wmm 尺寸」要建两扁（mill_flats，across_flats=W）。"""
    body = op_text or ''
    m = re.search(r'铣\s*φ\s*(\d+(?:\.\d+)?)\s*mm?\s*处\s*'
                  r'(\d+(?:\.\d+)?)\s*mm?\s*尺寸', body)
    if not m:
        return []
    dia, across = float(m.group(1)), float(m.group(2))
    for a in actions or []:
        if a.get('type') != 'mill_flats':
            continue
        try:
            af = float(a.get('across_flats'))
        except (TypeError, ValueError):
            continue
        if abs(af - across) <= 0.3:
            return []
    return ['原文「%s」要在 φ%g 处铣出对边 %g 的扁面，本序没有 mill_flats'
            '（across_flats=%g）。写成 neutral 会让两扁缺失，末态 φ%g 段还是'
            '整圆（平面、体积都对不上）'
            % (m.group(0), dia, across, across, dia)]


def check_radial_holes(op_text, actions, state_before=None):
    """原文「钻 N×φD 孔」要有 N 条 radial_hole/drill 动作（pending 不算）。"""
    body = op_text or ''
    m = re.search(r'钻\s*(\d+)\s*[×xX]\s*φ?\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    n, dia = int(m.group(1)), float(m.group(2))
    errs = []
    zmin = (state_before or {}).get('z_min')
    zmax = (state_before or {}).get('z_max')
    if state_before and zmin is not None and zmax is not None:
        for a in actions or []:
            if a.get('type') != 'radial_hole' or a.get('source') == 'pending':
                continue
            ref = a.get('z_ref')
            base = zmax if ref == 'right_face' else zmin if ref == 'left_face' else None
            if base is None:
                continue
            try:
                z = float(base) + float(a.get('center_offset', 0.0))
                sd = float(a.get('start_dia'))
                depth = float(a.get('depth'))
            except (TypeError, ValueError):
                continue
            local = None
            for c in state_before.get('cylinders') or []:
                try:
                    cd, frm, to = float(c['dia']), float(c['from']), float(c['to'])
                except (KeyError, TypeError, ValueError):
                    continue
                if frm - 0.5 <= z <= to + 0.5:
                    local = cd
                    break
            if local is None:
                continue
            if abs(sd - local) > 0.5:
                errs.append(
                    '原文「%s」的径向孔在绝对 z=%.3f 处，该处外径是 φ%g，'
                    'start_dia 要写 φ%g（你写了 φ%g，孔从错误的外圆起钻）'
                    % (m.group(0), z, local, local, sd))
            if depth < local - 0.5:
                errs.append(
                    '原文「%s」没给孔深，按贯通处理：绝对 z=%.3f 处外径 φ%g，'
                    'depth 至少要 %.3f（你写了 %.3f，孔只钻到一半）'
                    % (m.group(0), z, local, local, depth))
    got, angles = 0, []
    for a in actions or []:
        if a.get('type') not in ('radial_hole', 'drill'):
            continue
        if a.get('source') == 'pending':
            continue
        try:
            d = float(a.get('dia'))
        except (TypeError, ValueError):
            continue
        if abs(d - dia) <= 0.3:
            got += 1
            try:
                angles.append(float(a.get('angle_deg', 0.0)) % 360.0)
            except (TypeError, ValueError):
                angles.append(0.0)
    if got >= n:
        # 同一轴线上的两条孔（相差 180°）其实就是一条贯通孔，原文的
        # 「2×φD」应该是两个不同方位的孔；角向未给时按互相垂直的 0°/90°
        # 约定，并把这个约定写进 assumption（不写就是隐含假设）。
        same_axis = any(
            min(abs(angles[i] - angles[j]),
                360.0 - abs(angles[i] - angles[j])) > 170.0
            for i in range(len(angles)) for j in range(i + 1, len(angles)))
        if same_axis:
            errs.append(
                '原文「%s」两条 φ%g 孔写在同一条轴线上（方位 %s），合起来'
                '就是一条贯通孔——「N×」是 N 个孔，不是一条孔的两个方向。'
                '角向原文未给时按互相垂直取 0° 与 90°，并在 assumption 里'
                '写明这个约定'
                % (m.group(0), dia,
                   '、'.join('%g°' % a for a in angles)))
        return errs
    errs.append(
        '原文「%s」要钻 %d 个 φ%g 的孔，本序只有 %d 条径向孔动作'
        '（pending 不算：pending 的孔不执行，成品里就是缺孔）。孔位按'
        '原文给的「孔轴线距右端面 X」定轴向，角向原文未给时取值写进 '
        'assumption；每条孔的直径都要对到 φ%g'
        % (m.group(0), n, dia, got, dia))
    return errs


def check_future_named_segment(future_text, state_after):
    """后续工序点名了某直径的段长时，本序不能把它提前车短。

    run39 工序 4：后续工序 5 写「车 φ30 外圆处长度 5」，本序把 φ30 只留了
    2.5mm（turn 的 to 写成了绝对 z 而不是左端面偏移），工序 5 已经无料可车。
    只要该直径在本序执行后已经存在，就必须已经有后续点名的那段长度。
    """
    if not state_after or not future_text:
        return []
    patterns = [
        r'保\s*外圆\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,20}?总长'
        r'[^。；;]{0,8}?(\d+(?:\.\d+)?)',
        r'车\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,16}?外圆处长度'
        r'[^。；;]{0,8}?(\d+(?:\.\d+)?)',
        # run60 工序 2：「粗车外圆尺寸至 φ24mm，长度为 8」这种写法没被覆盖，
        # 模型把 φ24 一刀车了 18mm、完全没车 φ33，后面整条链基于错实体失配。
        # 直径取「至」后面的目标直径，不能取「车外圆」后面那个原始直径。
        r'车\s*外圆[^。；;]{0,12}?至\s*φ?\s*(\d+(?:\.\d+)?)'
        r'[^。；;]{0,16}?长度[^。；;]{0,6}?(\d+(?:\.\d+)?)',
    ]
    errors = []
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    cones = state_after.get('cones') or []
    for pat in patterns:
        for m in re.finditer(pat, future_text):
            dia, target = float(m.group(1)), float(m.group(2))
            segs = [c for c in (state_after.get('cylinders') or [])
                    if isinstance(c.get('dia'), (int, float))
                    and abs(float(c['dia']) - dia) <= 0.3]
            if not segs:
                # 该直径到后续工序才出现，本序还没建，不能要求它已在。
                continue
            total = 0.0
            for c in segs:
                lo, hi = _segment_span(c, cones, zmin, zmax)
                total += max(0.0, hi - lo)
            if total >= target - 0.3:
                continue
            errors.append(
                '后续工序原文「%s」要求 φ%.3f 段长 %.3f，但本序执行后该直径'
                '只剩 %.3f mm。本序不能提前把它车短：turn_outer 的 from/to '
                '要正好落在 φ%.3f 段的两个端面上，后续再按原文加工'
                % (m.group(0), dia, target, total, dia))
    return errors


def check_future_head_length(future_text, state_after):
    """后续工序点名「头部 φD 长 L」时，本序执行后头部不能还留着毛坯厚度。

    连杆螺钉 run12/run13 工序 10：原文只写「尺寸 φ48mm 车至图样尺寸 φ45mm」，
    模型把整个 27mm 的毛坯头都车成 φ45；工序 11 才写「保证头部 φ45mm 长
    15.1mm」，于是 φ30/φ34/φ30 整条链从 27 起算、全部右移约 12mm，体积
    +3.1%（run13）/ +7.8%（run10）。毛坯头 27 与成品头 15.1 之间的那 11.9，
    必须在做头部的这一序随 φ45 一起车到杆部直径，否则后面没有任何一序会
    再碰这段。
    """
    if not state_after or not future_text:
        return []
    m = re.search(r'头部\s*φ?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*长\s*'
                  r'(\d+(?:\.\d+)?)', future_text)
    if not m:
        return []
    dia, target = float(m.group(1)), float(m.group(2))
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None:
        return []
    cones = state_after.get('cones') or []
    segs = [c for c in (state_after.get('cylinders') or [])
            if isinstance(c.get('dia'), (int, float))
            and abs(float(c['dia']) - dia) <= 0.3]
    if not segs:
        return []
    total = 0.0
    detail = []
    for c in segs:
        lo, hi = _segment_span(c, cones, zmin, zmax)
        total += max(0.0, hi - lo)
        detail.append('绝对 z %.3f..%.3f' % (lo, hi))
    if total <= target + 0.3:
        return []
    # 头部贴着哪个端面：离它最近的端面就是头部端面
    lo0 = min(_segment_span(c, cones, zmin, zmax)[0] for c in segs)
    hi0 = max(_segment_span(c, cones, zmin, zmax)[1] for c in segs)
    at_left = abs(lo0 - zmin) <= abs(hi0 - zmax)
    cut = zmin + target if at_left else zmax - target
    return [
        '后续工序原文「%s」要求头部 φ%g 只保留 %g mm，本序执行后 φ%g 还有 '
        '%.3f mm（%s）。毛坯头比成品头厚的那 %.3f mm 必须在本序随头部一起'
        '车到杆部直径；否则下一序的 φ30/φ34 各段全部从毛坯头端面起算，'
        '整条链右移 %.3f。把本序 φ%g 的车削截到距%s端面 %g mm 处（绝对 '
        'z=%.3f），并把该位置以后的头部材料车到杆部直径。'
        % (m.group(0), dia, target, dia, total, '；'.join(detail),
           total - target, total - target, dia,
           '左' if at_left else '右', target, cut)]


def check_named_segment_offset(op_text, state_after):
    """原文给「自距 X 端面 N mm 处起」时，该特征必须真的从那个位置开始。

    活塞杆 run7 工序 11：「车 φ50 × 770mm（该段自距右端面 125mm 处起 770mm）」，
    模型按 60 螺纹 + 60 锥段 = 120 起算，把 φ50 放在距右端面 120 处，整段右移
    5mm；长度 770 本身对，段长检查通过，位置却没人查，于是锥面、退刀槽、
    螺纹全部跟着错位。
    """
    if not state_after:
        return []
    body = op_text or ''
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None:
        return []
    # 只查「自距…处起」这种明确给起点的写法；「自右端面起 φ60、φ70…」是
    # 连续段清单，起点就是端面本身，不需要位置检查。
    pat = (r'自距\s*(左|右)端面\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*处起'
           r'(?:[、，,]?\s*长\s*(\d+(?:\.\d+)?)\s*mm|'
           r'\s*(\d+(?:\.\d+)?)\s*mm)?')
    cyls = [(float(c['from']), float(c['to']), float(c.get('dia', 0.0)))
            for c in (state_after.get('cylinders') or [])
            if isinstance(c.get('from'), (int, float))
            and isinstance(c.get('to'), (int, float))]
    marks = set()
    for c in (state_after.get('cylinders') or []):
        for key in ('from', 'to'):
            if isinstance(c.get(key), (int, float)):
                marks.add(float(c[key]))
    for c in (state_after.get('cones') or []):
        for key in ('from', 'to'):
            if isinstance(c.get(key), (int, float)):
                marks.add(float(c[key]))
    errors = []
    for m in re.finditer(pat, body):
        side, off = m.group(1), float(m.group(2))
        want = (zmax - off) if side == '右' else (zmin + off)
        if not any(abs(x - want) <= 0.3 for x in marks):
            near = sorted(marks, key=lambda x: abs(x - want))[:3]
            errors.append(
                '原文「%s」：本序执行后，%s端面往里 %g mm 处（绝对 z=%.3f）'
                '应该有一个直径突变的端点，但最近的端点在 %s。点名段的起点必须'
                '按原文给的偏移落位，不能用其它尺寸相加去凑。'
                % (m.group(0), side, off, want,
                   '、'.join('z=%.3f' % x for x in near) or '无'))
            continue
        # 给了段长时，这一段必须真的是一整段同直径圆柱。活塞杆 run18 工序 12
        # 「六方段自距左端面 117mm 处起、长 68mm」：模型在 117 处确实有一个
        # 端点，但那是它自己插的锥面末端，六方坯 φ48 从 127 才开始、到 195
        # 结束，整段六方连锥面往右挪了 10mm，末态少一条 7.57° 锥面、φ50
        # 接缝挪到 195，锥面/环面/体积全不对。
        length = None
        for g in (3, 4):
            try:
                if m.group(g):
                    length = float(m.group(g))
            except (TypeError, ValueError):
                pass
        if not length:
            continue
        # 「自距右端面 N 处起 L」是从右端面往 −z 量，左端面的往 +z 量。
        end = (want - length) if side == '右' else (want + length)
        lo, hi = (end, want) if end < want else (want, end)
        if any(abs(a - lo) <= 0.5 and abs(b - hi) <= 0.5
               for a, b, _ in cyls):
            continue
        span = sorted((a, b, d) for a, b, d in cyls
                      if min(b, hi) - max(a, lo) > 0.5)
        errors.append(
            '原文「%s」：本序执行后绝对 z %.3f..%.3f 必须是一整段同直径的'
            '圆柱（长 %g），现在是 %s。点名特征（六方坯）要占满原文给的'
            '「起点..起点+长」这一段，连接锥面放在它之后，不能挤在起点上'
            '把整段往后推。'
            % (m.group(0), lo, hi, length,
               '、'.join('z %.3f..%.3f 有 φ%g' % s for s in span) or '这里没有圆柱'))
    return errors


def check_total_length(op_text, actions, state_after):
    """原文写「保证总长 L」时，本序执行后总长必须真的到 L。

    run34 工序 3：原文「保证总长为 32mm」，模型只车了 φ21 外圆，没有车端面，
    总长仍是毛坯 35；静态检查没有发现，直到工序 5 才一次切掉 5mm，所有以
    端面为基准的长度整体偏 3mm。逐序手里有执行后的真实状态，可以直接判。
    """
    if not state_after:
        return []
    length = state_after.get('length')
    if length is None:
        return []
    body = op_text or ''
    m = (re.search(r'保证[^。；;]{0,12}(?:定位销轴|工件|零件)?总长'
                   r'[^。；;]{0,8}?(\d+(?:\.\d+)?)', body)
         or re.search(r'(?:定位销轴|工件|零件)总长'
                      r'[^。；;]{0,8}?(\d+(?:\.\d+)?)', body)
         # 盘/环类零件的「总长」写成总厚 / 厚度尺寸（齿圈工序 5–7）
         or re.search(r'保证[^。；;]{0,8}(?:总厚度?|厚度(?:尺寸|为))'
                      r'[^。；;]{0,8}?(\d+(?:\.\d+)?)', body))
    if not m:
        return []
    target = float(m.group(1))
    if abs(float(length) - target) <= 0.2:
        return []
    faces = [a for a in (actions or [])
             if a.get('type') == 'face_end'
             and a.get('source') != 'pending']
    hint = ('本序没有可执行的 face_end，车外圆不会改变总长'
            if not faces else
            '本序有 face_end，但执行后总长仍未到目标')
    return [
        '工序原文「%s」要求总长 %.3f，执行后总长是 %.3f；%s。'
        '总长只能由车端面改变，请在本序把相应端面车到 %.3f（并检查后续'
        '工序的端面基准是否随之移动）'
        % (m.group(0), target, float(length), hint, target)
    ]


def _diameter_edges(state):
    """实体上所有直径突变处的绝对 z（圆柱/锥面的起止点，去掉两端面）。"""
    zmin, zmax = state.get('z_min'), state.get('z_max')
    vals = []
    for key in ('cylinders', 'cones'):
        for seg in state.get(key) or []:
            for k in ('from', 'to'):
                try:
                    vals.append(float(seg[k]))
                except (KeyError, TypeError, ValueError):
                    pass
    edges = []
    for v in sorted(vals):
        if zmin is not None and abs(v - float(zmin)) <= 0.05:
            continue
        if zmax is not None and abs(v - float(zmax)) <= 0.05:
            continue
        if edges and abs(v - edges[-1]) <= 0.05:
            continue
        edges.append(v)
    return edges


def check_face_dimension(op_text, actions, state_after):
    """本序只车一个端面、「保证尺寸 X」时，执行后该端面到某个直径突变处
    必须正好是 X。

    run62（柱塞 run26 的影子）工序 10：「磨右端面保证尺寸 4」说的是槽近壁
    到右端面的距离。模型把 target_length 写成 120.5——那是端面该到的 z
    坐标；加工后总长应为 120.6-0.5=120.1。体积、包围盒全对，只有槽整体
    偏 0.4，末态圆柱/平面配不上。X 既不是总长，也不是端面的 z。
    """
    if not state_after:
        return []
    faces = [a for a in (actions or [])
             if a.get('type') == 'face_end'
             and a.get('source') != 'pending'
             and not a.get('allow_empty')]
    if len(faces) != 1:
        return []
    others = [a for a in (actions or [])
              if a.get('type') != 'face_end'
              and a.get('source') != 'pending']
    if others:
        return []
    body = op_text or ''
    m = re.search(r'保证[^。；;]{0,6}?尺寸\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    clause = body[max(0, m.start() - 20):m.end() + 12]
    if re.search(r'总长|总厚|厚度', clause):
        return []
    target = float(m.group(1))
    side = faces[0].get('side')
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None or side not in ('+Z', '-Z'):
        return []
    zmin, zmax = float(zmin), float(zmax)
    length = zmax - zmin
    if target >= length - 0.5:
        return []          # X 不小于总长时不是「端面到特征」
    face_z = zmax if side == '+Z' else zmin
    edges = _diameter_edges(state_after)
    if not edges:
        return []
    dist = sorted((abs(e - face_z), e) for e in edges)
    if any(abs(d - target) <= 0.12 for d, _ in dist):
        return []
    d, edge = min(dist, key=lambda t: abs(t[0] - target))
    # 该端面按原文应停在哪里：特征位置 ± X（朝端面外侧）
    want_z = edge + target if side == '+Z' else edge - target
    want_len = (want_z - zmin) if side == '+Z' else (zmax - want_z)
    return [
        '工序原文「%s」的 %g 是%s端面到某个直径变化处的距离，不是总长、'
        '也不是端面的 z 坐标。执行后 %s 端面在 z=%.3f，直径变化处到它的距离是 '
        '%s；最近的一处是 %.3f，差 %+.3f。若这一处就是要保的特征，端面应停在 '
        'z=%.3f，即 face_end 的 target_length（加工后总长）= %.3f，而不是端面'
        '坐标本身。'
        % (m.group(0), target, '右' if side == '+Z' else '左',
           '右' if side == '+Z' else '左', face_z,
           '、'.join('%.3f' % x for x, _ in dist[:4]), d, d - target,
           want_z, want_len)
    ]


def _face_outer_dia(state, side):
    """端面处的外圆名义直径。

    端面倒了角时，`left/right_outer_dia` 是**倒角后的端面边缘**直径（φ20 倒
    C2 后是 16），不是外圆直径。这里先找贴端面的倒角锥面，再取它内侧相接的
    圆柱直径。
    """
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return None
    face = float(zmax) if side == '+Z' else float(zmin)
    tol = 0.2
    cyls = [c for c in (state.get('cylinders') or [])
            if isinstance(c.get('dia'), (int, float))]

    def _touching(z):
        return [c for c in cyls
                if (abs(float(c.get('to', 1e9)) - z) <= tol
                    or abs(float(c.get('from', 1e9)) - z) <= tol)]

    touches = list(_touching(face))
    # 端面有倒角时，外圆在倒角锥面的内侧；内孔圆柱可能直接通到端面
    # （盘/环类零件），所以两边的圆柱都要算，取最大直径。
    for cone in state.get('cones') or []:
        try:
            cf, ct = float(cone['from']), float(cone['to'])
        except (KeyError, TypeError, ValueError):
            continue
        inner = ct if abs(cf - face) <= tol else (
            cf if abs(ct - face) <= tol else None)
        if inner is None:
            continue
        touches.extend(_touching(inner))
    if not touches:
        return None
    return max(float(c['dia']) for c in touches)


def _face_inner_dia(state, side):
    """端面处的内孔直径（没有内孔返回 None）。"""
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return None
    face = float(zmax) if side == '+Z' else float(zmin)
    tol = 0.2
    outer = _face_outer_dia(state, side)
    if outer is None:
        return None
    inner = []
    for c in state.get('cylinders') or []:
        try:
            dia, lo, hi = float(c['dia']), float(c['from']), float(c['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if dia >= outer - 1.0:
            continue
        if abs(hi - face) <= tol or abs(lo - face) <= tol:
            inner.append(dia)
            continue
        for cone in state.get('cones') or []:
            try:
                cf, ct = float(cone['from']), float(cone['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if not (abs(ct - face) <= tol or abs(cf - face) <= tol):
                continue
            if abs(hi - cf) <= tol or abs(lo - ct) <= tol:
                inner.append(dia)
                break
    return min(inner) if inner else None


def check_chamfer_coverage(op_text, actions, state_after):
    """原文写「其余未注 C1」时，本序执行后两端的外圆缘和内孔缘都要有倒角。

    齿圈 run27 工序 7：「各部倒角：左端外圆 C2，其余未注 C1」。模型把内孔
    倒角又倒在 +Z 同一端（工序 6 已倒过），左端内孔缘仍是直角——体积只差
    0.04%、平面全对，只有圆柱 1/2、圆锥 3/4 能看出来。倒角是最终轮廓的一部分，
    哪一端车过、哪一端的缘都要倒，不能只倒刚车的那端。
    """
    body = op_text or ''
    if '未注' not in body or not state_after:
        return []
    m = re.search(r'未注\s*C\s*(\d+(?:\.\d+)?)', body)
    cval = float(m.group(1)) if m else 1.0
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None:
        return []
    errors = []
    for side, cn, ref in (('+Z', '右', 'right_face'), ('-Z', '左', 'left_face')):
        face = float(zmax) if side == '+Z' else float(zmin)
        outer = _face_outer_dia(state_after, side)
        inner = _face_inner_dia(state_after, side)
        if outer is None:
            continue
        cones = []
        for cone in state_after.get('cones') or []:
            try:
                cf, ct = float(cone['from']), float(cone['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(ct - face) <= 0.2:
                r = _cone_radius_at(cone, ct)
            elif abs(cf - face) <= 0.2:
                r = _cone_radius_at(cone, cf)
            else:
                continue
            if r is not None:
                cones.append(r)
        # 按「离哪个缘更近」认领：外倒角 C2 与未注 C1 的半径都靠近外圆
        have_outer = any(abs(r - outer / 2.0) < abs(r - (inner or 0) / 2.0)
                         for r in cones)
        have_inner = (inner is None or
                      any(abs(r - inner / 2.0) <= abs(r - outer / 2.0)
                          for r in cones))
        missing = []
        if not have_outer:
            missing.append('外圆缘 C%g（chamfer_outer，dia=%.3f，z_ref=%s）'
                           % (cval, outer, ref))
        if not have_inner:
            missing.append('内孔缘 C%g（chamfer_inner，dia=%.3f，z_ref=%s）'
                           % (cval, inner, ref))
        if missing:
            errors.append(
                '原文写「其余未注 C1」，倒角属于最终轮廓：执行后%s端（z=%.3f）'
                '缺少 %s。倒角要覆盖两端的每个缘，不能只倒本序刚车的那一端。'
                % (cn, face, '、'.join(missing)))
    return errors


def check_other_face(op_text, actions, prefix):
    """原文写「精车另一端面 / 车另一端面」时，本序必须车与上一序相反的一端。

    run13 工序 5：「精车另一端面并倒角，保证总长 34」被写成 +Z，与工序 4 车的
    是同一端；工序 4 的内槽锚在 +Z 基准上，末态契约检查才报「后续 face_end 还
    要车该端面」。逐序阶段手里有前序动作，可以直接判。
    """
    body = op_text or ''
    if '另一端面' not in body:
        return []
    prev_side = None
    for o in reversed(prefix or []):
        # 「车一端面见平即可」是见平工序，可能一刀没切；它不能拿来定「另一端」。
        # 接头工序 2 见平写成 face_end +Z（target 58 = 毛坯长，零去除），工序 3
        # 的 +Z 其实是另一端的刀，参照链在这里被误判过。
        if '见平' in (o.get('text') or ''):
            continue
        for a in reversed(o.get('actions') or []):
            if (a.get('type') == 'face_end'
                    and a.get('source') != 'pending'
                    and not a.get('allow_empty')
                    and a.get('side') in ('+Z', '-Z')):
                prev_side = a.get('side')
                break
        if prev_side:
            break
    if prev_side not in ('+Z', '-Z'):
        # 上一序是「见平即可」这种不改变总长的工序时，face_end 里读不出端别；
        # 但它车出来的特征是有基准的：z_ref=left_face 的特征全在 -Z 端。
        # 接头 run9 工序 3：工序 2 的 φ27/φ22/倒锥全锚在 left_face，本序「倒头
        # 车另一端面保证总长 57」却把 face_end 写成 -Z，于是从已车好的螺纹端
        # 切掉 1mm、再在新端面上倒 C1，φ27 只剩 14（成品 15），左端整体缩 1mm。
        for o in reversed(prefix or []):
            refs = [a.get('z_ref') for a in (o.get('actions') or [])
                    if a.get('type', '').startswith('turn_')
                    and a.get('z_ref') in ('left_face', 'right_face')]
            if not refs:
                continue
            left = refs.count('left_face')
            right = refs.count('right_face')
            if left != right:
                prev_side = '-Z' if left > right else '+Z'
            break
    if prev_side not in ('+Z', '-Z'):
        return []
    want = '-Z' if prev_side == '+Z' else '+Z'
    faces = [a for a in (actions or [])
             if a.get('type') == 'face_end'
             and a.get('source') != 'pending']
    sides = [a.get('side') for a in faces]
    if want in sides and prev_side not in sides:
        return []
    if not faces:
        return [
            '原文写「另一端面」：本序必须车上一序那个端面的对面（%s 端），但本序'
            '没有可执行的 face_end。总长只能由车端面改变。' % want]
    return [
        '原文写「另一端面」：上一序车的是 %s 端，本序必须车 %s 端，但本序的 '
        'face_end 写成了 %s。倒头和装夹换了，坐标系不转；把 face_end 的 side、'
        '以及以该端为基准的 turn_outer 的 z_ref/from/to 一起换到 %s。'
        % (prev_side, want, '、'.join(str(s) for s in sides), want)
    ]


def check_groove_cone_ends(op_text, actions):
    """原文「槽底 φA 过渡到 φB」时，过渡锥的两端直径必须就是 A 和 B。

    活塞杆 run20 工序 12：原文是「φ36 退刀槽与六方段之间由长 10mm 的锥面
    过渡（槽底 φ36 过渡到 φ47.34）」，槽在锥之前。模型把锥面写成 φ40→φ36
    放在 100..110、退刀槽挪到 110..117，等于把锥和槽对调；表面看六方仍从
    117 起、段长都对，实际左端链整段错位——φ50 段被顶到 200、1:20 锥面
    挪到 970，末态 φ51 环带、φ39 长 102.5、槽在 110..117 全错。
    判据：原文给了过渡锥两端直径，动作里就必须有一条两端对得上的
    turn_taper；对不上就是槽/锥位置或直径被改写了。
    """
    body = op_text or ''
    m = re.search(r'槽底\s*φ?\s*(\d+(?:\.\d+)?)\s*过渡到\s*φ?\s*(\d+(?:\.\d+)?)',
                  body)
    if not m:
        return []
    d0, d1 = float(m.group(1)), float(m.group(2))
    for a in actions or []:
        if a.get('type') != 'turn_taper':
            continue
        try:
            e0, e1 = float(a['dia_start']), float(a['dia_end'])
        except (KeyError, TypeError, ValueError):
            continue
        if ((abs(e0 - d0) <= 0.3 and abs(e1 - d1) <= 0.3)
                or (abs(e0 - d1) <= 0.3 and abs(e1 - d0) <= 0.3)):
            return []
    return [
        '原文「%s」：过渡锥必须从槽底 φ%g 走到 φ%g（10mm 长，φ%g 端贴六方段'
        '起点 117，即 107..117）。本序没有一条 turn_taper 的两端对得上这'
        '两个直径——退刀槽和过渡锥的先后/直径被改写了。左端链按原文锚点排：'
        '螺纹 100 → 退刀槽 7（100..107）→ 过渡锥 10（107..117，φ%g→φ%g）'
        '→ 六方坯 117..185 → 六方-φ50 锥 185..195。'
        % (m.group(0), d0, d1, d1, d0, d1)
    ]


def check_named_cone_present(op_text, actions):
    """原文括号里给了「锥面长 L，两端 φA、φB」时，本序必须有这条锥面。

    活塞杆 run21 工序 12：「并车六方与 φ50 连接的锥度（锥面长 10mm，六方端
    φ47.34mm、φ50 端 φ50mm）」。模型修表时删掉了 185..195 这条锥，六方与
    φ50 段之间剩一条 φ55 毛坯环带；其余各段都对，体积只差 0.26%，包围盒
    差 2.5（半径 27.5 对 25）——不逐面比对根本看不出来。
    判据：括号里出现锥面长/锥段长，并且括号内恰好两个不同 φ 值时，这两个
    就是锥面两端，动作里必须有两端对得上的 turn_taper（顺序不限）。
    """
    body = op_text or ''
    errors = []
    seen = set()
    for m in re.finditer(r'[（(]([^（()）]{0,80}?锥[面段]长[^（()）]{0,80}?)'
                         r'[)）]', body):
        clause = m.group(1)
        vals = sorted({round(float(x), 3)
                       for x in re.findall(r'φ\s*(\d+(?:\.\d+)?)', clause)})
        if len(vals) != 2 or tuple(vals) in seen:
            continue
        seen.add(tuple(vals))
        d0, d1 = vals
        # 本序写了「留加工余量 A」时，中间锥面的两端是名义 + A（活塞杆工序
        # 11 的参照链就写 φ51→φ48），两种口径都算对得上。
        pairs = [(d0, d1), (d1, d0)]
        for al in _allowance_values(body):
            pairs += [(d0 + al, d1 + al), (d1 + al, d0 + al)]
        hit = False
        for a in actions or []:
            if a.get('type') != 'turn_taper':
                continue
            try:
                e0, e1 = float(a['dia_start']), float(a['dia_end'])
            except (KeyError, TypeError, ValueError):
                continue
            if any(abs(e0 - p0) <= 0.3 and abs(e1 - p1) <= 0.3
                   for p0, p1 in pairs):
                hit = True
                break
        if hit:
            continue
        errors.append(
            '原文「%s」：锥面两端是 φ%g 与 φ%g，本序动作里没有一条两端对得'
            '上的 turn_taper。这条锥面不能省——省掉之后两侧的已车外圆之间'
            '会剩下一条毛坯环带，末态多一个 φ毛坯 的圆柱和一圈环面（活塞杆'
            ' run21 工序 12 就漏了六方→φ50 的 10mm 锥，185..195 剩 φ55）。'
            'dia_start/dia_end 按括号里给的 φ%g、φ%g 写，from/to 按锥面轴向'
            '区间写。'
            % (m.group(1), d0, d1, d0, d1))
    return errors


_NOOP_NOTE = re.compile(r'不改变几何|无料可切|无需车削|不会去除|空切')


def check_noop_note_flag(actions):
    """note 里自己写了「不改变几何 / 无料可切」，动作就必须带 allow_empty。

    活塞杆 run22 工序 17：第二条 turn_outer 把退刀槽 100..107 再车一遍 φ36，
    note 写着「本刀不改变几何」，但没写 allow_empty。重演照常造刀做布尔，
    去除量 0 → 「布尔差没有去除材料」，动作算未执行，整件结论从 exact 退成
    incomplete（末态几何其实完全正确：体积差 1.96mm³、圆柱/平面/圆锥全配对）。
    空切不是错误，只要显式标出来；判据不需要几何，只看动作自己的 note。
    """
    errors = []
    for k, act in enumerate(actions or [], 1):
        if not isinstance(act, dict) or act.get('allow_empty'):
            continue
        note = act.get('note') or ''
        if not _NOOP_NOTE.search(note):
            continue
        errors.append(
            '本序第 %d 条 %s 的 note 写了「不改变几何 / 无料可切」，但动作'
            '没带 "allow_empty": true。重演会照常造刀做布尔，去除量 0 就报'
            '「布尔差没有去除材料」，这条算未执行动作，整件结论从 exact/'
            'exact_with_assumptions 退化成 incomplete。要么加 '
            '"allow_empty": true，要么把这条动作删掉。'
            % (k, act.get('type')))
    return errors


def _groove_specs(text):
    """「切槽 7mm × φ36mm」「切槽 φ36×7」里的 (槽宽, 槽底直径)。"""
    specs = []
    for m in re.finditer(r'切槽[^。；;]{0,20}', text or ''):
        nums = re.findall(r'(φ\s*)?(\d+(?:\.\d+)?)\s*(?:mm)?', m.group(0))
        if len(nums) < 2:
            continue
        phi = [float(v) for p, v in nums if p]
        plain = [float(v) for p, v in nums if not p]
        if phi and plain:
            specs.append((plain[0], phi[0]))
        elif len(phi) >= 2:
            specs.append((phi[1], phi[0]))
    return specs


def check_groove_cut_early(op_text, future_text, actions):
    """退刀槽只在原文写「切槽 W × φD」的那一序切，前序提到槽只是引用位置。

    活塞杆 run23 工序 12 原文「φ36 退刀槽与六方段之间由长 10mm 的锥面过渡
    （槽底 φ36 过渡到 φ47.34）」——这是说明锥面小端落在槽底，不是本序切槽；
    模型为了让锥面有起点，按工序 17 的「切槽 7mm×φ36mm」把槽提前开到
    100..107。工序 17 再切同一条槽时去除量 0，重演报「布尔差没有去除材料」，
    末态几何全对也只能判 incomplete（run22/run23 都是这样）。
    """
    body = op_text or ''
    if '槽' not in body or _groove_specs(body):
        return []
    # 本序自己写了「φD×W」形状的槽（不一定是「切槽」二字），就是真在切槽
    if re.search(r'槽[^。；;]{0,10}[×xX*]', body) or re.search(
            r'[×xX*][^。；;]{0,10}槽', body):
        return []
    specs = _groove_specs(future_text or '')
    if not specs:
        return []
    errors = []
    for k, act in enumerate(actions or [], 1):
        if (not isinstance(act, dict) or act.get('type') != 'turn_outer'
                or act.get('allow_empty')):
            continue
        try:
            dia = float(act.get('dia'))
            lo = float(act.get('from'))
            hi = float(act.get('to'))
        except (TypeError, ValueError):
            continue
        width = abs(hi - lo)
        for gw, gd in specs:
            if abs(dia - gd) > 0.3 or abs(width - gw) > 0.6:
                continue
            errors.append(
                '本序原文只说「%s」，并没有写本序切槽；真正的「切槽 %g × '
                'φ%g」在后面那一序。本序第 %d 条 turn_outer 已经把 φ%g 宽 %g '
                '提前开到槽的位置上，后面再切同一条槽时去除量是 0，重演会报'
                '「布尔差没有去除材料」，整件结论退成 incomplete。锥面小端'
                '落在槽底 φ%g 上是对的，但槽本身留给写「切槽」的那一序：本序'
                '只把锥面车到 φ%g，不要先开退刀槽。'
                % (body[:40], gw, gd, k, dia, width, gd, gd))
            break
    return errors


def check_removal_has_actions(op_name, kind, actions):
    """去除工序不能一条动作都没有。

    活塞杆 run23 工序 19「半精磨 φ50×770，留精磨量 0.04~0.05」写成
    kind=removal、actions=[]：逐序检查当时不看这一条，装配后 ops_audit 报
    「工序 19 是 removal，但没有任何 action」，整版 JSON 被打回重写，重写
    时把本来对的工序 17 也改坏了。要么按原文的余量写一条 derived 动作，要么
    如果前面已经车到名义尺寸、本序确实不去料，就写 kind=neutral（或在
    空动作上标 allow_empty），不能留一个空的去除工序。
    """
    if kind not in ('removal', 'quasi_removal'):
        return []
    if [a for a in (actions or []) if isinstance(a, dict)]:
        return []
    return ['本序（%s）是去除工序，但 actions 为空。要么按原文写本序要加工的'
            '动作；要么前面已经加工到本序的目标尺寸、本序确实不去料，就把 '
            'kind 写成 neutral（或在空动作上标 "allow_empty": true），空的'
            '去除工序装配后会被静态检查打回。' % (op_name or '?')]


def check_undercut_reuse(op_text, actions, state_before):
    """原文「切槽 W × φD」的槽当前实体里已经有了，就对到它，别再开一条。

    活塞杆 run19 工序 17「车左端螺纹 M39×2-6g，切槽 7mm × φ36mm，倒角 C2」：
    工序 12 已经在 left_face 100..107（绝对 z 124..131）车出了 7mm 的 φ36
    退刀槽——螺纹的车刀退刀槽就贴在那里。模型把切槽理解成「在螺纹外端再切
    一条」，写成 left_face 0..7，左端螺纹整段被车成 φ36、倒角 C2 也倒在小
    径上；末态端面 0..7 是 φ36 环槽、φ39 只剩 7..100，ref 的 φ39 是 2..100，
    端部锥面、圆柱、环面对不上（体积只差 0.22%，要靠逐面比对才看得到）。

    判据：原文给了槽宽 W 与槽底 φD，而当前实体里正好有宽 ≈W 的 φD 段；
    本序若又写一条 φD、宽 ≈W 的 turn_outer，且它与已有那段不重叠，就是把
    退刀槽开到了别处。原文另有「距端面 X 处切槽」时不管（由
    check_groove_position 负责定位）。
    """
    body = op_text or ''
    if '切槽' not in body:
        return []
    if re.search(r'距[^。；;]{0,8}端面', body):
        return []
    m = (re.search(r'切槽\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*[×xX*]\s*'
                   r'φ?\s*(\d+(?:\.\d+)?)', body)
         or re.search(r'切槽\s*φ?\s*(\d+(?:\.\d+)?)\s*[×xX*]\s*'
                      r'(\d+(?:\.\d+)?)', body))
    if not m:
        return []
    gw, gd = float(m.group(1)), float(m.group(2))
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    existing = []
    for c in (state_before or {}).get('cylinders') or []:
        if not all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to')):
            continue
        if (abs(float(c['dia']) - gd) <= 0.3
                and abs((float(c['to']) - float(c['from'])) - gw) <= 0.6):
            existing.append((float(c['from']), float(c['to'])))
    if not existing:
        return []
    errors = []
    for k, dia, lo, hi in _collect_turns(actions, state_before):
        if abs(dia - gd) > 0.3 or abs((hi - lo) - gw) > 0.6:
            continue
        if any(min(hi, b) - max(lo, a) > 0.5 for a, b in existing):
            continue
        near = min(existing, key=lambda e: min(abs(lo - e[0]), abs(lo - e[1])))
        errors.append(
            '原文「%s」：当前实体里已经有宽 %g 的 φ%g 退刀槽在绝对 z '
            '%.3f..%.3f（left_face 偏移 %.3f..%.3f；right_face 偏移 '
            '%.3f..%.3f），螺纹的车刀退刀槽就贴在这一段，本序应当对到它'
            '（已经车好就写空动作）。本序第 %d 条 turn_outer 把 φ%g 车在'
            '绝对 z %.3f..%.3f，在这条槽之外又开了一条：螺纹段被切短、'
            '端面附近的倒角也落到小径上了。'
            % (m.group(0), gw, gd, near[0], near[1],
               near[0] - zmin, near[1] - zmin,
               near[0] - zmax, near[1] - zmax,
               k, gd, lo, hi))
    return errors


def check_groove_position(op_text, all_text, state_after):
    """原文「距右/左端面 X 处切槽 φD×W」时，执行后槽近壁到该端面必须正好是 X。

    有工艺凸台时 X 从**凸台根部的有效端面**量（R19）；凸台切除后它才是成品
    端面。run28 工序 3 把槽放在物理右端面 13..16，近壁到凸台根部只有 3.0，
    成品是 4.5：体积、包围盒、倒角全对，槽整体偏 1.5，末态圆柱/平面才露馅。
    """
    body = op_text or ''
    if '槽' not in body:
        return []
    m = re.search(r'距[^。；;]{0,8}?(右|左)端面[^。；;]{0,10}?(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    side_cn, pos = m.group(1), float(m.group(2))
    g = re.search(r'切槽\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,6}?'
                  r'[×xX*]\s*(\d+(?:\.\d+)?)', body)
    if not g:
        return []
    gdia, gw = float(g.group(1)), float(g.group(2))
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None:
        return []
    zmin, zmax = float(zmin), float(zmax)
    face = zmax if side_cn == '右' else zmin
    face_name = '右端面（%s）' % ('凸台根部' if '凸台' in (all_text or '')
                                  else '物理端面')
    # 有效端面：有工艺凸台时取贴端面那段短圆柱的内端
    cyls = [c for c in (state_after.get('cylinders') or [])
            if isinstance(c.get('dia'), (int, float))]
    touching = [c for c in cyls
                if abs(float(c.get('to', 1e9)) - face) <= 0.2
                or abs(float(c.get('from', 1e9)) - face) <= 0.2]
    if touching and '凸台' in (all_text or ''):
        boss = max(touching, key=lambda c: abs(float(c.get('to', 0)) -
                                               float(c.get('from', 0))))
        root = (float(boss['from']) if abs(float(boss.get('to', 1e9)) - face) <= 0.2
                else float(boss['to']))
        if abs(root - face) <= 25.0 and abs(root - face) > 0.2:
            face = root
            face_name = '凸台根部（有效端面，z=%.3f）' % face
    grooves = [c for c in cyls
               if abs(float(c['dia']) - gdia) <= 0.3
               and abs(float(c.get('to', 0)) - float(c.get('from', 0))) <= gw + 1.0]
    if not grooves:
        return []
    dists = []
    for c in grooves:
        lo, hi = float(c['from']), float(c['to'])
        near = hi if abs(hi - face) <= abs(lo - face) else lo
        dists.append((abs(near - face), near, lo, hi))
    if any(abs(d - pos) <= 0.3 for d, _, _, _ in dists):
        return []
    d, near, lo, hi = min(dists, key=lambda t: abs(t[0] - pos))
    return [
        '工序原文「%s」把槽定在距%s端面 %g（R10：X 是槽**近壁**到端面的距离）；'
        '执行后槽在绝对 z %.3f..%.3f，近壁到%s只有 %.3f，差 %+.3f。'
        '槽要整体%s移 %.3f。'
        % (m.group(0), side_cn, pos, lo, hi, face_name, d, d - pos,
           '向' + ('内' if d < pos else '外'),
           abs(d - pos))
    ]


def check_guaranteed_length(op_text, actions):
    """原文「保证长度为 X」（不带「总长」）时，本序成形段从加工端面量到
    同序切槽远端必须正好是 X（R38）。

    调整偏心轴 run3 工序 3：原文「车螺纹外径 φ8 及切槽 2×φ6.5，保证长度
    为 10.5」。模型把 10.5 当成 φ8 那一段的长度，槽排到 10.5..12.5；正确
    是 φ8 占 0..8.5、槽占 8.5..10.5，槽远端正好 10.5。错读时试跑照样
    成功（槽也是合法去除），只有端头多出 2mm 圆柱才在末态暴露。
    """
    body = op_text or ''
    m = re.search(r'保证长度[为至]?\s*(\d+(?:\.\d+)?)', body)
    if not m or '切槽' not in body:
        return []
    target = float(m.group(1))
    turns = [a for a in (actions or [])
             if a.get('type') == 'turn_outer'
             and a.get('z_ref') in ('left_face', 'right_face')
             and isinstance(a.get('from'), (int, float))
             and isinstance(a.get('to'), (int, float))
             and isinstance(a.get('dia'), (int, float))]
    if len(turns) < 2:
        return []
    # 槽 = 本序直径最小的那段车削（切槽的槽底直径小于被车的轴径）。
    groove = min(turns, key=lambda a: float(a['dia']))
    lo, hi = sorted(float(x) for x in (groove['from'], groove['to']))
    width = hi - lo
    far = max(abs(lo), abs(hi))
    if abs(far - target) <= 0.15:
        return []
    return [
        '工序原文「%s」的 %g 是从本序加工端面量到**同序切槽远端**的长度（'
        'R38），不是某一段车削的长度。你的槽（φ%g）在 %s 偏移 %.3f..%.3f，'
        '远端到端面 %.3f，差 %+.3f。正确写法：被车的那段占 0..%.3f，槽占 '
        '%.3f..%g（槽宽 %g），槽远端正好落在 %.3f。'
        % (m.group(0), target, float(groove['dia']),
           'left_face' if groove.get('z_ref') == 'left_face' else 'right_face',
           lo, hi, far, far - target,
           target - width, target - width, target, width, target)
    ]


def check_hex_end_taper(op_text, actions, all_text):
    """原文「倒六方…端面 30°角」时，锥面要倒到六方对角圆（R37）。

    锥面一头在六方端面（直径 = 2×R18.5 = 37），另一头到六方对角圆
    = 对边宽/√3（对边宽取全文「铣六方 42」里的 42）。接头 run3 工序 2 把
    它写成工件端面 0..3.3、外端取毛坯 φ50，端头多出一圈锥面、六方根部
    没有倒锥；工序 3 的右端倒锥整条漏掉。
    """
    body = op_text or ''
    if '倒六方' not in body:
        return []
    m_r = re.search(r'端面处\s*R\s*(\d+(?:\.\d+)?)', body)
    if not m_r:
        return []          # 没给端面半径，推不出内端直径
    r_face = float(m_r.group(1))
    m_ac = re.search(r'铣六方[^0-9]{0,8}(\d+(?:\.\d+)?)', all_text or '')
    # 对角圆**直径** = 2 × 对边宽/√3（42 → 48.497），不是半径。
    diag = (2.0 * float(m_ac.group(1)) / math.sqrt(3.0)) if m_ac else None
    tapers = [a for a in (actions or [])
              if a.get('type') == 'turn_taper'
              and isinstance(a.get('dia_start'), (int, float))
              and isinstance(a.get('dia_end'), (int, float))]
    want_in = 2.0 * r_face
    if not tapers:
        return [
            '原文「%s」要求倒六方端面 30°：本序必须有一条 `turn_taper`，'
            '从六方端面的 φ%.3f 倒到六方对角圆 φ%s，轴向宽按原文。'
            % (body.strip(), want_in,
               '%.3f' % diag if diag else '（对边宽/√3）')
        ]
    for t in tapers:
        d0, d1 = float(t['dia_start']), float(t['dia_end'])
        pair = sorted((d0, d1))
        in_ok = abs(pair[0] - want_in) <= 0.25
        out_ok = (diag is None) or abs(pair[1] - diag) <= 0.25
        if in_ok and out_ok:
            return []
    d0, d1 = float(tapers[0]['dia_start']), float(tapers[0]['dia_end'])
    return [
        '原文「倒六方…端面 30°角（端面处 R%.3f）」的锥面要从六方端面的 '
        'φ%.3f 倒到**六方对角圆** φ%s（R37：对角圆 = 对边宽/√3，对边宽取'
        '「铣六方 %s」），不是倒到毛坯外径。你写的锥面是 φ%.3f→φ%.3f。'
        '另外这条锥面的位置应在六方段自己的端面上，不是工件端面偏移 0。'
        % (r_face, want_in, '%.3f' % diag if diag else '（对边宽/√3）',
           m_ac.group(1) if m_ac else '?', d0, d1)
    ]


def check_taper_thread_end(op_text, actions):
    """原文给「大端 φA、小端 φB」的锥管螺纹时，小端必须靠加工自由端（R39）。

    板牙从自由端套入，所以锥面靠端面一端的直径是小端。接头 run3 工序 3 把
    大端 φ21.8 写在 from=0（端面一侧），小端在材料内，C1 就倒到了 φ21.8 的
    粗坯上，重演报「外圆还没车到该尺寸」。
    """
    body = op_text or ''
    if '锥螺纹' not in body:
        return []
    m = re.search(r'大端\s*φ\s*(\d+(?:\.\d+)?)[^。；;]{0,12}?'
                  r'小端\s*φ\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    big, small = float(m.group(1)), float(m.group(2))
    for a in (actions or []):
        if a.get('type') != 'turn_taper':
            continue
        d0, d1 = a.get('dia_start'), a.get('dia_end')
        f, t = a.get('from'), a.get('to')
        if not all(isinstance(x, (int, float)) for x in (d0, d1, f, t)):
            continue
        if a.get('z_ref') not in ('left_face', 'right_face'):
            continue
        if not (abs(sorted((d0, d1))[0] - small) <= 0.3
                and abs(sorted((d0, d1))[1] - big) <= 0.3):
            continue
        near_dia = d0 if abs(f) <= abs(t) else d1
        if abs(near_dia - small) <= 0.3:
            return []
        return [
            '原文「大端 φ%g、小端 φ%g」的锥管螺纹，小端要朝**加工自由端**'
            '（R39：板牙从自由端套入，倒角 C1 也倒在小端外圆缘上）。你的锥面'
            '在 %s 偏移 %g..%g，靠端面一端的直径是 φ%g。把 from/to 与 '
            'dia_start/dia_end 一起换过来。'
            % (big, small, a.get('z_ref'), f, t, near_dia)
        ]
    return []


def check_taper_turn_overlap(op_text, actions):
    """同一序里锥面段上不要再叠一条整段外圆车削：料先被车掉，锥面切不动。

    接头 run5 工序 3：先写 φ37 圆柱 -20..-17、又写倒六方锥面 -17..-20.3，
    再写 φ21.8 圆柱 -16.9..0、又写锥管螺纹锥面 -1..-17。两条圆柱都把锥面
    要吃的料先车掉了，重演报「turn_taper 布尔差没有去除材料」，倒角检查也
    跟着报「端面内 1.0 处外径 φ21.8」——一条多余圆柱带出两处失败。锥面
    本身就是成形刀，不需要先车一段同名圆柱。
    """
    probs = []
    tapers = [a for a in (actions or []) if a.get('type') == 'turn_taper'
              and isinstance(a.get('from'), (int, float))
              and isinstance(a.get('to'), (int, float))]
    turns = [a for a in (actions or []) if a.get('type') == 'turn_outer'
             and isinstance(a.get('from'), (int, float))
             and isinstance(a.get('to'), (int, float))]
    for t in tapers:
        ta, tb = sorted((float(t['from']), float(t['to'])))
        t_lo = min(float(t.get('dia_start') or 0.0),
                   float(t.get('dia_end') or 0.0))
        for u in turns:
            if u.get('z_ref') != t.get('z_ref'):
                continue
            # 只有把料车到锥面**最小直径以下**的圆柱才会让锥面切不到料；
            # 等于大端的整段圆柱是正常的粗车余量（定位销轴工序 5：φ18 段
            # 里再切 φ18→φ15 锥面）。
            if float(u.get('dia') or 0.0) > t_lo + 0.05:
                continue
            ua, ub = sorted((float(u['from']), float(u['to'])))
            if ub <= ta + 1e-6 or ua >= tb - 1e-6:
                continue
            # 圆柱只有落在锥面以外的部分才合法（锥面够不到的端部面圈）；
            # 把这段算出来直接点名，模型常把「端面 1mm 短圆柱」写成整段。
            left = []
            if ua < ta - 1e-6:
                left.append((ua, min(ub, ta)))
            if ub > tb + 1e-6:
                left.append((max(ua, tb), ub))
            if left:
                keep = ('圆柱只应保留锥面够不到的那一段：%s；其余都要删掉。'
                        '按此改写成 {"type": "turn_outer", "dia": %g, '
                        '"z_ref": "%s", "from": %g, "to": %g}，锥面保持原样。'
                        % ('、'.join('偏移 %g..%g' % (a, b) for a, b in left),
                           float(u.get('dia') or 0), t.get('z_ref'),
                           left[0][0], left[0][1]))
            else:
                keep = '这条圆柱整条都要删掉，锥面自己就能把这段料从大端切到小端。'
            probs.append(
                '工序原文「%s」：本序锥面（%s 偏移 %g..%g，φ%g→φ%g）上又叠了'
                '一条 φ%g 的圆柱车削 %g..%g。锥面本身就是成形刀，圆柱会先把'
                '这段料整圈车掉，锥面就切不到料（试跑报「布尔差没有去除材料」），'
                '同一端面的倒角也会按圆柱的外径判错。正确写法是：**锥面直接'
                '落在当前毛坯/圆柱上**（它能从大端一直切到小端，不需要先粗车'
                '整段）；只有锥面覆盖不到的端部短段（例如距端面 1mm 的那一圈）'
                '才再写一条短圆柱，且排在锥面**之后**。%s'
                % ((op_text or '').strip()[:24], t.get('z_ref'), ta, tb,
                   float(t.get('dia_start') or 0), float(t.get('dia_end') or 0),
                   float(u.get('dia') or 0), ua, ub, keep))
    return probs


def check_chamfer_last_on_face(op_text, actions):
    """倒角必须写在**该端最后一次车削之后**，否则端面处的实际外径还没到。

    接头 run5 工序 3：动作次序是 φ21.27 圆柱 → 倒角 C1 → 锥管螺纹锥面
    （-1..-17）。倒角执行时该端面往里 1mm 还是 φ21.8（锥面还没切），
    重演报「外倒角 φ21.27 与端面内 1.0 处当前外径 φ21.8 不符」。锥面/车削
    要排在倒角前面：先成形轮廓，再倒这条缘。
    """
    acts = actions or []
    probs = []
    for i, a in enumerate(acts):
        if a.get('type') not in ('chamfer_outer', 'chamfer_inner'):
            continue
        ref = a.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        later = [b for b in acts[i + 1:]
                 if b.get('z_ref') == ref
                 and b.get('type') in ('turn_outer', 'turn_taper', 'turn_arc',
                                       'turn_eccentric')]
        if not later:
            continue
        probs.append(
            '工序原文「%s」：倒角写在了第 %d 条，后面还有 %d 条会改变这端'
            '外径的切削（%s）。倒角要按**最终**外径倒，必须排在它们之后'
            '（先车/锥出轮廓，再倒端面这条缘）。现在的次序执行时端面往里'
            '还是旧直径，试跑会报「外倒角 φX 与端面内 1.0 处当前外径不符」。'
            % ((op_text or '').strip()[:24], i + 1, len(later),
               '、'.join('%s(%s %s..%s)' % (b.get('type'), b.get('z_ref'),
                                            b.get('from'), b.get('to'))
                        for b in later)))
    return probs


def check_taper_ratio(op_text, actions, state_before):
    """原文给了锥度（1:20）时，锥面动作的直径变化必须对得上。

    设计上的锥度是逐序反复削出来的：每次只磨去余量，直径变化会比名义 3mm
    小一点，但**斜率**不变。活塞杆 run12 工序 15（粗磨 1:20 锥度）被写成
    「φ48.17→φ48.05，left_face 955..965」——10mm 里只变 0.12，等于 1:83，
    还把 φ50 段从 965 切到了 955，末态多出一张锥面和一圈环面。原文的 1:20
    是唯一能把它钉死的依据：Δ直径 应当 = 锥段长 ÷ 20。
    """
    body = op_text or ''
    m = re.search(r'1\s*[:：]\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    ratio = float(m.group(1))
    if ratio < 2:
        return []
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_taper':
            continue
        try:
            d0, d1 = float(a['dia_start']), float(a['dia_end'])
        except (KeyError, TypeError, ValueError):
            continue
        span = _abs_span(a, zmin, zmax) if zmin is not None else None
        if span is None:
            try:
                length = abs(float(a.get('to')) - float(a.get('from')))
            except (TypeError, ValueError):
                continue
        else:
            length = span[1] - span[0]
        if length <= 0.5:
            continue
        want = length / ratio
        got = abs(d0 - d1)
        if abs(got - want) <= 0.25 * want + 0.1:
            continue
        errors.append(
            '本序第 %d 条 turn_taper 在 %.3f mm 长度里从 φ%g 变到 φ%g（变化 '
            '%.3f），得不出原文的 1:%g 锥度（这段应当变化 %.3f，即锥度 '
            '1:%.0f）。锥面必须按原文的锥度写：dia_start/dia_end 的差等于'
            '锥段长 ÷ %g。'
            % (k, length, d0, d1, got, ratio, want, length / got if got else 0,
               ratio))
    return errors


def check_grind_taper_span(op_text, op_name, actions, state_before):
    """磨锥序只能磨当前实体里那条已有的锥面，位置不能自己挪。

    活塞杆 run17 工序 15（粗磨 1:20 锥度）：当前实体锥面在 left_face
    965..1025（绝对 z 989..1049），模型把 turn_taper 写到 left_face
    905..948.6——差 60mm，磨出来的是 φ50 段中段一条新锥面，原锥面一点没
    动，末态在 905/926/948 留一串台阶面、体积差 2.2%。
    判据：磨序里的 turn_taper 必须与当前实体某条锥面的轴向区间对齐
    （端点差 ≤2mm）。实体里没有锥面时不管（可能是本序自己成形锥面）。
    """
    if '磨' not in (op_name or ''):
        return []
    zmin, zmax = (state_before or {}).get('z_min'), (state_before or {}).get('z_max')
    if zmin is None or zmax is None:
        return []
    cones = []
    for c in (state_before or {}).get('cones') or []:
        try:
            a, b = float(c['from']), float(c['to'])
            rmid = float(c['radius_mid'])
            tan_s = math.tan(math.radians(float(c['semi_angle_deg'])))
        except (KeyError, TypeError, ValueError):
            continue
        if b - a < 2.0:
            continue
        cones.append((a, b, rmid, tan_s, c))
    if not cones:
        return []
    errors = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_taper':
            continue
        span = _abs_span(a, zmin, zmax)
        if span is None:
            continue
        if any(abs(span[0] - c[0]) <= 2.0 and abs(span[1] - c[1]) <= 2.0
               for c in cones):
            continue
        c = min(cones, key=lambda c: min(abs(span[0] - c[0]),
                                         abs(span[0] - c[1])))
        ca, cb, rmid, tan_s, _ = c
        d_a = 2.0 * (rmid + tan_s * (ca - 0.5 * (ca + cb)))
        d_b = 2.0 * (rmid + tan_s * (cb - 0.5 * (ca + cb)))
        big_end = ('z=%s 端 φ%s' % (_fmt(ca), _fmt(d_a))
                   if d_a >= d_b else 'z=%s 端 φ%s' % (_fmt(cb), _fmt(d_b)))
        small_end = ('z=%s 端 φ%s' % (_fmt(cb), _fmt(d_b))
                     if d_a >= d_b else 'z=%s 端 φ%s' % (_fmt(ca), _fmt(d_a)))
        errors.append(
            '本序第 %d 条 turn_taper 写在绝对 z %.3f..%.3f，但当前实体的'
            '锥面在绝对 z %.3f..%.3f（left_face 偏移 %s..%s；right_face '
            '偏移 %s..%s，大端 %s、小端 %s）。磨序只磨已有锥面，'
            'from/to 必须对到这条锥面上：z_ref=left_face 时写 %s..%s，'
            'z_ref=right_face 时写 %s..%s；直径沿用大端→小端。'
            % (k, span[0], span[1], ca, cb,
               _fmt(ca - zmin), _fmt(cb - zmin),
               _fmt(ca - zmax), _fmt(cb - zmax), big_end, small_end,
               _fmt(ca - zmin), _fmt(cb - zmin),
               _fmt(ca - zmax), _fmt(cb - zmax)))
    return errors


def check_grind_segment_span(op_text, op_name, actions, state_before):
    """磨去一段余量时，磨削必须覆盖这条余量段的全长。

    连杆螺钉 run14 工序 13：当前实体 φ34.5 在绝对 z 46.5..104.5
    （left_face 偏移 56.5..114.5，left_face=-10），模型把绝对 z 和
    left_face 偏移混着用，磨 φ34 写成 left_face 56.5..104.5（绝对
    46.5..94.5），靠右端 10mm 仍是 φ34.5。末态体积只差 6.9mm³（0.00%）、
    截面 0.00%，但 φ34 只有 48 长、旁边多一段 φ34.5，圆柱和平面全配不上。
    判据：磨序里 dia=D 的车削，若与当前实体里 dia=D+0.02..D+1 的余量段
    有交叠，就必须把那条余量段两端都盖住（端点差 ≤1mm）。
    """
    if '磨' not in (op_name or ''):
        return []
    if not state_before:
        return []
    zmin, zmax = state_before.get('z_min'), state_before.get('z_max')
    if zmin is None or zmax is None:
        return []
    cyls = [(float(c['dia']), float(c['from']), float(c['to']))
            for c in (state_before.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    errors = []
    for k, dia, lo, hi in _collect_turns(actions, state_before):
        for d, a, b in cyls:
            if not 0.02 < d - dia <= 1.0:
                continue
            if min(hi, b) - max(lo, a) <= 1.0:
                continue
            if lo <= a + 1.0 and hi >= b - 1.0:
                continue
            miss_lo = max(0.0, lo - a)
            miss_hi = max(0.0, b - hi)
            miss = ('靠小 z 端 %.3f' % miss_lo if miss_lo > miss_hi
                    else '靠大 z 端 %.3f' % miss_hi)
            errors.append(
                '本序磨 φ%g 时，当前实体里 φ%g 的那段余量在绝对 z %.3f..%.3f'
                '（left_face 偏移 %s..%s，left_face=%.3f；right_face 偏移 '
                '%s..%s）。本序第 %d 条只覆盖绝对 z %.3f..%.3f，漏掉%s mm，'
                '那一段磨完仍是 φ%g，末态 φ%g 的长度和位置都对不上。磨这条'
                '余量要整段盖住：z_ref=left_face 时写 %s..%s。'
                % (dia, d, a, b,
                   _fmt(a - zmin), _fmt(b - zmin), float(zmin),
                   _fmt(a - zmax), _fmt(b - zmax),
                   k, lo, hi, miss, d, dia,
                   _fmt(a - zmin), _fmt(b - zmin)))
    return errors


def check_taper_big_end_shoulder(op_text, actions):
    """锥面朝里张开的大端要接毛坯/六方，里侧不能再车一条更小的外圆。

    接头 run6 工序 2：原文「倒六方左端面 30°角（端面处 R18.5mm，倒锥轴向宽
    3.3mm），切槽 3mm×φ22mm」——倒锥贴六方端面（19..22.3，φ37→φ48.5），
    φ22 切槽在它**外侧**贴 M27 螺纹端面（16..19）。模型把两者对调：锥面
    写到 16..19.3、φ22 写到 19.3..22.3。φ22 把刚张开的锥面大端又挖掉，末态
    在 19..36.7 只剩 φ42 圆柱，六方铣不出，体积差 4.5%。
    锥面大端是靠毛坯/六方那一侧的，那一侧不允许再出现更小的车削。
    """
    acts = actions or []
    probs = []
    for t in acts:
        if t.get('type') != 'turn_taper':
            continue
        ref = t.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        try:
            frm, to = float(t['from']), float(t['to'])
            ds, de = float(t['dia_start']), float(t['dia_end'])
        except (KeyError, TypeError, ValueError):
            continue
        inward = 1.0 if ref == 'left_face' else -1.0
        pf, pt = frm * inward, to * inward
        big_dia = max(ds, de)
        big_p = pt if de > ds else pf
        # 只有大端朝里（锥面由小张开到大、紧挨毛坯）才有可能被里侧车削挖空；
        # 定位销轴工序 5 的 φ18→φ15 是往轴颈方向收小，不适用。
        if big_p < max(pf, pt) - 1e-6 or abs(de - ds) <= 1e-6:
            continue
        for u in acts:
            if u is t or u.get('type') != 'turn_outer':
                continue
            if u.get('z_ref') != ref:
                continue
            try:
                u0, u1 = float(u['from']) * inward, float(u['to']) * inward
                ud = float(u['dia'])
            except (KeyError, TypeError, ValueError):
                continue
            ulo, uhi = min(u0, u1), max(u0, u1)
            if ulo < big_p - 0.05 or ud >= big_dia - 0.3:
                continue
            width = uhi - ulo
            hint = ('如果这段小外圆其实是**切槽**，它要贴在锥面小端那一侧的'
                    '特征端面上，不是锥面大端')
            probs.append(
                '工序原文「%s」：锥面（%s 偏移 %g..%g，φ%g→φ%g）的大端 φ%g '
                '朝里、直接接毛坯/六方，但你把第 %d 条 turn_outer 写在了它'
                '里侧（%s 偏移 %g..%g 车成 φ%g，宽 %.3f）。执行时这条会把刚'
                '张开的锥面大端整圈挖掉，末态锥面/六方都对不上。%s。'
                % ((op_text or '').strip()[:24], ref, min(frm, to), max(frm, to),
                   ds, de, big_dia, acts.index(u) + 1, ref,
                   min(float(u['from']), float(u['to'])),
                   max(float(u['from']), float(u['to'])), ud, width, hint))
    return probs


def check_arc_is_fillet(op_text, actions):
    """「根部 / 台阶连接处」的 R 是内凹根部圆角，用 fillet_outer 而不是 turn_arc。

    连杆螺钉 run9 工序 11：「φ45 与 φ30 连接处车 R2，φ34 段两端根部车 R1」，
    模型写成三条 turn_arc。turn_arc 是两段外圆之间的**凸**弧，半径必须 ≥ 径向
    差的一半，R2 过渡 φ30→φ45 在几何上不可能，三条全部造刀具体失败，末态
    R 圆角一个都没有（成品这 3 处 R 是 100 个 32 段折线锥面）。
    """
    body = op_text or ''
    if '根部' not in body and '连接处' not in body:
        return []
    probs = []
    for k, a in enumerate(actions or [], 1):
        if a.get('type') != 'turn_arc':
            continue
        try:
            ds, de = float(a['dia_start']), float(a['dia_end'])
            r = float(a['radius'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(ds - de) <= 1e-6:
            continue
        probs.append(
            '第 %d 条 turn_arc（φ%g→φ%g，R%g）：原文这里是**根部 / 台阶连接处**'
            '的内凹圆角（R36），不是两段外圆之间的凸弧。凸弧半径推不出来那么大'
            '（φ%g→φ%g 至少需要 R%g），现在的 R%g 造刀具体时会直接报错，'
            'R 圆角整处丢失。改用 fillet_outer：dia=φ%g（根部小圆柱）、'
            'shoulder_dia=φ%g（台阶端面外径）、radius=%g、side 按小圆柱在端面'
            '哪一侧，相邻小圆柱的车削停在切点（端面 ± R），根部这块料留给'
            '圆角动作。'
            % (k, ds, de, r, ds, de, abs(ds - de) / 4.0, r,
               min(ds, de), max(ds, de), r))
    return probs


def check_taper_big_end_adjacent(op_text, actions, state_before):
    """锥面大端要接上同直径的圆柱段：不能空一段，也不能把大小端写反。

    活塞杆 run8 工序 11：1:20 锥段在 right_face -125..-65，大端 φ50 接
    φ50(-0.025/0) 段（-895..-125）。第一版 φ50 段写成 -890..-120、锥面
    -120..-60，接上了但 φ50 段长度不对；照「自距右端面 125 处起 770」改成
    -895..-125 后锥面没跟着挪，935..940 留下一圈毛坯，末态锥面整体偏 5mm。
    锥面大端是这条锥面的定位基准：圆柱段端点动到哪里，大端就跟到哪里。
    """
    if not state_before:
        return []
    zmin, zmax = state_before.get('z_min'), state_before.get('z_max')
    if zmin is None or zmax is None:
        return []
    spans = []
    for a in actions or []:
        sp = _abs_span(a, zmin, zmax)
        if sp:
            spans.append(sp)
    probs = []
    for t in actions or []:
        if t.get('type') != 'turn_taper':
            continue
        try:
            d0, d1 = float(t['dia_start']), float(t['dia_end'])
        except (KeyError, TypeError, ValueError):
            continue
        tspan = _abs_span(t, zmin, zmax)
        if not tspan:
            continue
        big, small = max(d0, d1), min(d0, d1)
        if big - small < 0.3:
            continue
        t_ends = [(tspan[0], d0 if float(t['from']) <= float(t['to']) else d1),
                  (tspan[1], d1 if float(t['from']) <= float(t['to']) else d0)]
        rev_in_op = False
        for u in actions or []:
            if u is t or u.get('type') != 'turn_outer':
                continue
            try:
                ud = float(u['dia'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(ud - big) > 0.5:
                continue
            uspan = _abs_span(u, zmin, zmax)
            if not uspan:
                continue
            # 相接（端点重合）：接 φ大端 的那一端必须是大端
            touching = [(z, dz) for z, dz in t_ends
                        if min(abs(z - uspan[0]), abs(z - uspan[1])) <= 0.5]
            if touching:
                if abs(touching[0][1] - small) < 0.1:
                    rev_in_op = True
                    probs.append(
                        '工序原文「%s」：锥面（φ%g→φ%g）接上了 φ%g 圆柱段，'
                        '但接在 φ%g 段那一端的是**小端** φ%g。锥面大端必须贴'
                        '同直径的圆柱段、小端朝自由端；把 dia_start/dia_end '
                        '或 from/to 对调过来。'
                        % ((op_text or '').strip()[:24], d0, d1, ud,
                           ud, touching[0][1]))
                break
            # 不重叠：两者之间若空着一段、又没有别的动作填，就会留一圈毛坯
            if tspan[1] <= uspan[0] + 1e-6:
                gap = (tspan[1], uspan[0])
            elif uspan[1] <= tspan[0] + 1e-6:
                gap = (uspan[1], tspan[0])
            else:
                continue
            if gap[1] - gap[0] <= 0.5 or gap[1] - gap[0] > 6.0:
                continue
            covered = any(
                sp != tspan and sp != uspan
                and min(gap[1], sp[1]) - max(gap[0], sp[0])
                >= gap[1] - gap[0] - 0.5
                for sp in spans)
            if covered:
                continue
            probs.append(
                '工序原文「%s」：锥面（φ%g→φ%g，绝对 z %.3f..%.3f）的大端'
                ' φ%g 要贴同直径的 φ%g 圆柱段（绝对 z %.3f..%.3f），但你写的'
                '两者之间空了 %.1f mm，又没有别的动作填这段——这一圈会留成'
                '毛坯/旧外圆，末态锥面与台阶一起偏。把锥面的 from/to 挪到与'
                '圆柱段端面相接。'
                % ((op_text or '').strip()[:24], d0, d1, tspan[0], tspan[1],
                   big, ud, uspan[0], uspan[1], gap[1] - gap[0]))
        if not rev_in_op:
            # 相邻圆柱不一定在本序动作里：磨锥序常常只写一条 taper，
            # 要拿当前实体去比。活塞杆 run11 工序 24 就是只写了
            # 「right_face -125..-65，dia_start=47、dia_end=50」——大端 φ50
            # 朝自由端，小端接在 φ50 段上，磨完锥面方向整个是反的（体积、
            # 包围盒、截面积都察觉不到：线性锥的 ∫πr²dz 与大小端对调无关）。
            for c in state_before.get('cylinders') or []:
                try:
                    cd = float(c.get('dia'))
                    cfrom, cto = float(c.get('from')), float(c.get('to'))
                except (TypeError, ValueError):
                    continue
                if abs(cd - big) > 0.5:
                    continue
                for z, dz in t_ends:
                    if min(abs(z - cfrom), abs(z - cto)) > 0.5:
                        continue
                    if abs(dz - big) <= 0.1:
                        continue
                    probs.append(
                        '工序原文「%s」：锥面（φ%g→φ%g，绝对 z %.3f..%.3f）'
                        '接在 φ%g 圆柱段（绝对 z %.3f..%.3f）上的那一端是'
                        '**小端** φ%g——锥面方向反了，大端 φ%g 落在自由端，'
                        '末态锥面从 φ%g 段先掉到 φ%g 再涨回 φ%g，中间多一圈'
                        '台阶环面；体积/包围盒/截面积都看不出来。把 '
                        'dia_start/dia_end 对调（大端φ%g 贴 φ%g 段端面 '
                        'z=%.3f）。'
                        % ((op_text or '').strip()[:24], d0, d1, tspan[0],
                           tspan[1], cd, cfrom, cto, dz, big, cd, small,
                           big, big, cd,
                           cfrom if abs(z - cfrom) <= 0.5 else cto))
                    break
    return probs


def check_rechamfer_after_resize(op_text, actions, state_before):
    """把已倒过角的外圆改小后，这一端要按新直径重新倒角。

    输出轴 run6 工序 7：工序 5 在右端面按 φ60.8 倒了 C2（锥面 378..380），
    工序 7 磨 φ60 时只车到 378、也没补倒角，378..380 就留着 φ60.8 的锥面——
    末态在 z=378 多一个 75.9mm² 的环面、圆锥配对差 0.4。倒角属于**最终**尺寸，
    改小外径后必须在同一端按新直径重倒。
    """
    if not state_before:
        return []
    acts = actions or []
    try:
        zmin = float(state_before.get('z_min'))
        zmax = float(state_before.get('z_max'))
    except (TypeError, ValueError):
        return []
    probs = []
    for side, ref, face in (('-Z', 'left_face', zmin), ('+Z', 'right_face', zmax)):
        prev = None
        for cone in state_before.get('cones') or []:
            try:
                c_lo, c_hi = float(cone['from']), float(cone['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(c_hi - face) <= 0.3:
                r = _cone_radius_at(cone, c_lo)
            elif abs(c_lo - face) <= 0.3:
                r = _cone_radius_at(cone, c_hi)
            else:
                continue
            if r is not None and (prev is None or r * 2 > prev):
                prev = r * 2
        if prev is None:
            continue
        for u in acts:
            # 按**绝对轴向范围**认领这条缘：从另一端起刀的 turn 一样能切到
            # 这一端的倒角（run6 工序 7 的磨 φ60 就是从 left_face 起的刀）。
            if u.get('type') != 'turn_outer':
                continue
            try:
                ud = float(u['dia'])
            except (KeyError, TypeError, ValueError):
                continue
            if ud > prev - 0.2:
                continue
            span = _abs_span(u, zmin, zmax)
            if span is None:
                continue
            if min(abs(span[0] - face), abs(span[1] - face)) > 4.0:
                continue                     # 离端面太远，不是这条缘
            if any(c.get('type') == 'chamfer_outer' and c.get('z_ref') == ref
                   and isinstance(c.get('dia'), (int, float))
                   and abs(float(c['dia']) - ud) <= 0.3 for c in acts):
                continue
            probs.append(
                '工序原文「%s」：本序把 %s 端的外圆改成了 φ%g（原 φ%g 在这一端'
                '已经倒过角）。改小直径后原来的倒角锥面成了大一圈的环带，'
                '末态会多出一个环面、圆锥对不上。这一端要按新直径补 '
                'chamfer_outer（dia=%g，z_ref=%s，倒角值抄原文），外圆一直车到'
                '端面——倒角属于最终尺寸。'
                % ((op_text or '').strip()[:24], '右' if ref == 'right_face'
                   else '左', ud, prev, ud, ref))
    return probs


def check_keyway_span(op_text, actions, state_before):
    """键槽的轴向起止按「该段 + 两端留量 / 居中」算，不能用近似值。

    输出轴 run5 工序 10：note 里算对了「φ80 段 247..325，两端各留 5.5 →
    252.5..319.5」，JSON 却写成 252..319（φ54.4 段同样 7..80 写成 6..79）。
    少 0.5 的两处键槽在体积上只差 279 mm³，靠圆柱配对才看出来。
    """
    body = op_text or ''
    if '键槽' not in body:
        return []
    state = state_before or {}
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return []
    zmin, zmax = float(zmin), float(zmax)
    # 一处键槽可能不止一个：「φ54.4 段键槽长 73…沿该段居中；φ80 段键槽长
    # 67…两端各留 5.5」，按分句各自取长度与留量，不能把最后一句套到全部。
    clauses = []
    for part in re.split(r'[；;]', body):
        if '键槽' not in part:
            continue
        m_d = re.search(r'φ\s*(\d+(?:\.\d+)?)\s*段', part)
        m_l = re.search(r'键槽长\s*(\d+(?:\.\d+)?)', part)
        if not m_l:
            continue
        clauses.append({
            'dia': float(m_d.group(1)) if m_d else None,
            'len': float(m_l.group(1)),
            'marg': (float(re.search(r'两端各留\s*(\d+(?:\.\d+)?)',
                                     part).group(1))
                     if '两端各留' in part else None),
            'center': '居中' in part,
            'text': part.strip(),
        })
    if not clauses:
        return []
    probs = []
    for a in (actions or []):
        if a.get('type') != 'mill_keyway':
            continue
        ref = a.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        try:
            dia = float(a.get('dia'))
            f, t = float(a.get('from')), float(a.get('to'))
        except (TypeError, ValueError):
            continue
        base = zmin if ref == 'left_face' else zmax
        a0, a1 = sorted((base + f, base + t))
        sec = []
        for c in state.get('cylinders') or []:
            try:
                cd = float(c.get('dia'))
                c0, c1 = sorted((float(c.get('from')), float(c.get('to'))))
            except (TypeError, ValueError):
                continue
            if abs(cd - dia) <= 0.3 and (c1 - c0) >= (a1 - a0) - 1.0:
                sec.append((c0, c1))
        if not sec:
            continue
        c0, c1 = max(sec, key=lambda p: p[1] - p[0])
        # 「该段」按**名义段**量：贴端面那端的倒角（C2）算在段长里，不进
        # 圆柱面本身。输出轴 φ54.4×85 的圆柱面只有 83（两端 C2 吃掉 2），
        # 参照链把 73 键槽居中在名义 85 段上（6..79），按圆柱面居中会差 1mm。
        c0, c1 = _segment_span({'dia': dia, 'from': c0, 'to': c1},
                               state.get('cones'), zmin, zmax)
        cl = next((c for c in clauses
                   if c['dia'] is not None and abs(c['dia'] - dia) <= 0.3),
                  None)
        if cl is None:
            cands = [c for c in clauses if c['dia'] is None]
            cl = cands[0] if len(cands) == 1 else None
        if cl is None:
            continue
        if cl['marg'] is not None:
            m = cl['marg']
            want = (c0 + m, c1 - m)
            how = '两端各留 %g' % m
        elif cl['center']:
            start = c0 + ((c1 - c0) - cl['len']) / 2.0
            want = (start, start + cl['len'])
            how = '沿该段居中，长 %g' % cl['len']
        else:
            continue
        if abs(a0 - want[0]) <= 0.15 and abs(a1 - want[1]) <= 0.15:
            continue
        probs.append(
            '工序原文「%s」：φ%g 段在当前实体里是 %.3f..%.3f（长 %.3f），'
            '按「%s」键槽应占 %.3f..%.3f，你写成了 %.3f..%.3f（差 %+.3f / '
            '%+.3f）。键槽起止要按该段两端算，不要取整或按上一版的段位置'
            '照抄。'
            % (cl['text'][:24], dia, c0, c1, c1 - c0, how,
               want[0], want[1], a0, a1, a0 - want[0], a1 - want[1])
        )
    return probs


def check_tap_hole(op_text, actions):
    """「攻螺纹 M<Y>」只建底孔，不要把螺纹大径再钻/镗成一个孔（R1）。

    调整偏心轴 run6 工序 4：原文「钻 M4 螺纹底孔 φ3.3mm，深 12mm，攻螺纹
    M4，深 8mm」，模型先钻 φ3.3×12，又补了一条 φ4×8 —— 孔壁多出一圈，
    末态体积 +1128 mm³（52.7%）。内螺纹不建牙型（R1），底孔就已经是成品
    孔径，攻螺纹不改变几何（R14），不该再有 φ4 的动作。
    """
    body = op_text or ''
    m = re.search(r'(?:攻|车)螺纹\s*M\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    nominal = float(m.group(1))
    m_b = re.search(r'底孔\s*φ\s*(\d+(?:\.\d+)?)', body)
    probs = []
    for a in (actions or []):
        if a.get('type') not in ('drill', 'bore'):
            continue
        dia = a.get('dia')
        if not isinstance(dia, (int, float)):
            continue
        if abs(float(dia) - nominal) > 0.05:
            continue
        if m_b and abs(float(dia) - float(m_b.group(1))) <= 0.05:
            continue
        probs.append(
            '工序原文「%s」是「%s」的内螺纹：按 R1 螺纹不建牙型、按 R14 攻螺纹'
            '不再改变几何，成品里只有底孔 φ%s。你又写了一条 φ%g 的 %s——'
            '会在孔壁外多切一圈，看不出错但体积和截面都超。删掉这条，'
            '只留底孔动作（深度按底孔深）。'
            % (body.strip()[:40], m.group(0),
               '%.1f' % float(m_b.group(1)) if m_b else '底孔',
               float(dia), a.get('type')))
    return probs


def check_eccentric_ring(op_text, actions):
    """偏心段里不能再有「比偏心直径大的短车削」：那里没有台阶可退刀。

    调整偏心轴 run6 工序 4：偏心段 -17..0（贴自由端），φ12 清根环带却又写在
    -13..-12.5，落在偏心段里面——偏心车削会把这段外径全部车掉，环带切不出
    台阶；成品环带在偏心段**之外**（17..17.5）。凡是同一序里 turn_eccentric
    覆盖的轴向范围，都不能再放直径更大的 turn_outer。
    """
    eccs = [a for a in (actions or [])
            if a.get('type') == 'turn_eccentric']
    if not eccs:
        return []
    probs = []
    for ecc in eccs:
        ref = ecc.get('z_ref')
        a, b = ecc.get('from'), ecc.get('to')
        if not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
            continue
        lo, hi = sorted((float(a), float(b)))
        ecc_dia = float(ecc.get('dia') or 0.0)
        for t in (actions or []):
            if t is ecc or t.get('type') != 'turn_outer':
                continue
            if t.get('z_ref') != ref:
                continue
            f, h = t.get('from'), t.get('to')
            if not (isinstance(f, (int, float)) and isinstance(h, (int, float))):
                continue
            tlo, thi = sorted((float(f), float(h)))
            if thi <= lo + 1e-6 or tlo >= hi - 1e-6:
                continue
            if float(t.get('dia') or 0.0) <= ecc_dia + 0.05:
                # 同心车削也吃料：重演是去料，先车同心 φ8 就把偏心体切掉一半。
                # run8 工序 4 偏心 -17..0 上又叠了同心 φ8 -17..0，末态截面只剩
                # 两个 φ8 圆相交的透镜（体积 -12.8%，z=5.5 截面 25.88 vs 41.71）。
                probs.append(
                    '工序原文「%s」：偏心段（φ%g，%s 偏移 %g..%g）上又写了一条'
                    '同心 φ%g 车削 %g..%g。重演是**去料**——同心 φ%g 先把偏心体'
                    '整圈车掉一半，偏心车削再切剩下的，末态截面只剩两圆相交的'
                    '透镜。偏心段只能由 turn_eccentric 一次车出，删掉同心那条。'
                    % ((op_text or '').strip()[:40], ecc_dia, ref, lo, hi,
                       float(t.get('dia') or 0.0), tlo, thi,
                       float(t.get('dia') or 0.0)))
                continue
            width = thi - tlo
            if abs(lo) < 1e-6:              # 端面在 lo 一侧，环带往 hi 外侧
                out_lo, out_hi = hi, hi + width
            else:
                out_lo, out_hi = lo - width, lo
            probs.append(
                '工序原文「%s」：偏心段（φ%g，%s 偏移 %g..%g）里面不能再放'
                'φ%g 的车削 %g..%g——偏心车削已经把这段外径整圈车掉，那里'
                '没有台阶，环带切不出。台阶处的清根环 / 退刀槽要放在偏心段'
                '**之外**（%g..%g 那一侧）。'
                % ((op_text or '').strip()[:40], ecc_dia, ref, lo, hi,
                   float(t.get('dia') or 0.0), tlo, thi, out_lo, out_hi))
    return probs


def check_eccentric_length(op_text, actions):
    """偏心段长度就是原文点名的那个尺寸，环带/退刀槽不能从它里面切（R26）。

    调整偏心轴 run5 工序 4：原文「保证总长 33mm 及 17(+0.1/-0.3)」，17 是
    偏心段的净长；模型写 0..16.5、把 φ12 清根环带塞进 16.5..17，偏心段短了
    0.5，成品是 0..17 + 17..17.5。动作全部可执行、体积只差一点点，只有
    圆柱/平面配对能看出来（ref 在 17.5 有端面、cand 在 16.5）。

    判据只看净长，不看它贴在哪个面：run9 把偏心颈写成 10.5..32（净长 21.5，
    从夹持端的 φ6.5 槽一直车到自由端面），整段六方被吃掉，体积 −23.8%。
    原来只在偏心段贴 0 时才量净长，这种写法的 span 是能直接算的。
    """
    eccs = [a for a in (actions or [])
            if a.get('type') == 'turn_eccentric']
    if not eccs:
        return []
    ecc = eccs[-1]
    frm, to = ecc.get('from'), ecc.get('to')
    if not (isinstance(frm, (int, float)) and isinstance(to, (int, float))):
        return []
    body = op_text or ''
    named = None
    m = re.search(r'保证总长[^0-9]{0,6}\d+(?:\.\d+)?\s*(?:mm)?\s*及\s*'
                  r'(?:尺寸)?\s*(\d+(?:\.\d+)?)', body)
    if m:
        named = float(m.group(1))
    if named is None:
        m = re.search(r'偏心(?:部分|轴颈)[^0-9]{0,8}φ?\s*\d+(?:\.\d+)?'
                      r'[^。；;]{0,24}?长\s*(\d+(?:\.\d+)?)', body)
        if m:
            named = float(m.group(1))
    if named is None:
        return []
    span = abs(float(to) - float(frm))
    if abs(span - named) <= 0.1:
        return []
    ref = ecc.get('z_ref') or 'left_face'
    return [
        '工序原文「%s…」里的 %g 是**偏心段净长**（R26/R38）：偏心颈从自由端面'
        '量要正好占 %g，清根环带 / 退刀槽放在它**之外**，其余长度留给六方段。'
        '你现在偏心的轴向范围是 %s %g..%g（净长 %.3f，%s %.3f）——'
        '偏心只在自由端面一侧车 %g 长。'
        % (body.strip()[:24], named, named, ref, float(frm), float(to), span,
           '长了' if span > named else '短了', abs(span - named), named)
    ]


def check_eccentric_attachments(op_text, actions):
    """偏心段上的孔 / 端面倒角必须跟着偏心轴线走（R42）。

    调整偏心轴 run4 工序 4：车偏心 φ8（offset_y=2）后，从偏心端面钻 M4 底孔
    φ3.3 深 12，却写在主轴上（offset_y=0）；又在同一个偏心端面按主轴补了一条
    φ12 C1。前者的孔和偏心外圆错位，后者的锥面绕主轴回转、削掉偏心颈侧面。
    两处都合法可执行，体积差只有 -2.48 mm³（0.12%）、包围盒和截面全对，
    靠圆柱/圆锥配对才认出来。
    """
    eccs = [a for a in (actions or [])
            if a.get('type') == 'turn_eccentric']
    if not eccs:
        return []
    ecc = eccs[-1]
    ox = float(ecc.get('offset_x') or 0.0)
    oy = float(ecc.get('offset_y') or 0.0)
    if abs(ox) < 1e-9 and abs(oy) < 1e-9:
        return []
    ref = ecc.get('z_ref')
    frm = ecc.get('from')
    to = ecc.get('to')
    # 偏心段要贴在 z_ref 那个端面上，偏心端面才是这一端的外圆缘。
    if not (isinstance(frm, (int, float)) and abs(float(frm)) < 1e-6):
        return []
    ecc_dia = float(ecc.get('dia') or 0.0)
    probs = []
    for a in (actions or []):
        typ = a.get('type')
        if typ in ('drill', 'bore', 'countersink'):
            if a.get('z_ref') != ref:
                continue          # 孔在另一端，不属偏心端面
            ax = float(a.get('offset_x') or 0.0)
            ay = float(a.get('offset_y') or 0.0)
            if abs(ax - ox) > 1e-6 or abs(ay - oy) > 1e-6:
                probs.append(
                    '工序原文「%s」：本序先车偏心段 φ%g（offset_x=%g、'
                    'offset_y=%g），%s φ%g 的孔是钻在**偏心颈端面**上的，'
                    '孔轴必须随偏心轴线（R42），现在写成了主轴 offset_x=%g、'
                    'offset_y=%g——孔和偏心外圆错位，末态会有半个孔的本体'
                    '留在成品位置外。把 offset 补成与 turn_eccentric 一致。'
                    % ((op_text or '').strip()[:40], ecc_dia, ox, oy,
                       {'drill': '钻', 'bore': '镗',
                        'countersink': '沉头'}.get(typ, typ),
                       float(a.get('dia') or 0.0), ax, ay))
        elif typ == 'chamfer_outer' and a.get('z_ref') == ref:
            dia = float(a.get('dia') or 0.0)
            if abs(dia - ecc_dia) > 0.25:
                probs.append(
                    '工序原文「%s」：本序车出的是偏心 φ%g 的轴颈，这一端的'
                    '外圆缘是**偏心圆**，不能按主轴倒 φ%g 的角（R42）——'
                    '`chamfer_outer` 的锥面绕主轴回转，会把偏心颈侧面削掉'
                    '一块，成品多一个圆锥面。若原文本序没写这一端的倒角，'
                    '就不要造；确要倒偏心颈的缘，`dia` 必须是 φ%g。'
                    % ((op_text or '').strip()[:40], ecc_dia, dia, ecc_dia))
    return probs


def check_grind_chamfer(op_text, all_text, actions, state_after):
    """磨序车端面后，该端外圆缘的倒角必须在本序补回（R21）。

    run27 工序 10/11 都是「磨…端面」，只写了 face_end，没补倒角；成品右端
    有 C2，末态右端是直角（圆锥 1/2、圆柱 2/3 未配对，体积 +117）。倒角值
    取自全过程原文（工序 3/4 的「倒角 C2」）；带 φD 的倒角条款只对同直径的
    端缘生效，不带直径的视为该端外缘。
    """
    if not state_after or '磨' not in (op_text or ''):
        return []
    faces = [a for a in (actions or [])
             if a.get('type') == 'face_end'
             and a.get('source') != 'pending'
             and not a.get('allow_empty')]
    if not faces:
        return []
    cvals = []
    for m in re.finditer(r'([^。；;]{0,14}?)倒角\s*[Cc]\s*(\d+(?:\.\d+)?)',
                         all_text or ''):
        cvals.append((m.group(1), float(m.group(2))))
    if not cvals:
        return []
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    if zmin is None or zmax is None:
        return []
    champs = []
    for a in actions or []:
        if a.get('type') == 'chamfer_outer' and a.get('source') != 'pending':
            try:
                champs.append(float(a.get('dia')))
            except (TypeError, ValueError):
                pass
    errors = []
    for f in faces:
        side = f.get('side')
        if side == '+Z':
            outer, face_cn, ref = _face_outer_dia(state_after, '+Z'), '右', 'right_face'
        elif side == '-Z':
            outer, face_cn, ref = _face_outer_dia(state_after, '-Z'), '左', 'left_face'
        else:
            continue
        if outer is None:
            continue
        cval = None
        for pre, c in cvals:
            d = re.search(r'φ\s*(\d+(?:\.\d+)?)', pre)
            if d is None or abs(float(d.group(1)) - float(outer)) <= 0.3:
                cval = c
                break
        if cval is None:
            continue
        if any(abs(d - float(outer)) <= 0.3 for d in champs):
            continue
        errors.append(
            '本序原文是磨序，车端面把%s端重新切出来，原来的倒角随之被切掉；'
            '全过程原文给的倒角是 C%g。按 R21 在本序 face_end 之后用 '
            'chamfer_outer（dia=%.3f，z_ref=%s）把 C%g 补回，否则成品该端'
            '没有倒角。'
            % (face_cn, cval, float(outer), ref, cval))
    return errors


def _abs_span(act, zmin, zmax):
    """把一条带 from/to 的动作换成绝对 z 区间；算不出来就返回 None。"""
    try:
        a, b = float(act.get('from')), float(act.get('to'))
    except (TypeError, ValueError):
        return None
    ref = act.get('z_ref')
    if ref == 'left_face':
        a, b = zmin + a, zmin + b
    elif ref == 'right_face':
        a, b = zmax + a, zmax + b
    elif ref != 'absolute':
        return None
    return (min(a, b), max(a, b))


def _union_spans(spans):
    out = []
    for lo, hi in sorted(spans):
        if out and lo <= out[-1][1] + 1e-6:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _uncovered(a, b, spans):
    """[a, b] 里没被 spans 覆盖的区间（忽略 <0.05mm 的缝）。"""
    cur, gaps = a, []
    for lo, hi in _union_spans(spans):
        if hi <= cur + 1e-6:
            continue
        if lo > cur + 0.05:
            gaps.append((cur, min(lo, b)))
        cur = max(cur, hi)
        if cur >= b - 1e-6:
            break
    if cur < b - 0.05:
        gaps.append((cur, b))
    return [g for g in gaps if g[1] - g[0] > 0.05]


def _outer_dia_at(cyls, z, tol=0.3):
    for dia, a, b in cyls:
        if a - tol <= z <= b + tol:
            return dia
    return None


def _collect_turns(actions, state):
    """按动作顺序模拟 face_end，返回本序所有 turn 的 (序号, dia, lo, hi)。"""
    zmin, zmax = state.get('z_min'), state.get('z_max')
    turns = []
    if zmin is None or zmax is None:
        return turns
    cur_min, cur_max = zmin, zmax
    for k, act in enumerate(actions or [], 1):
        if act.get('type') == 'face_end' and act.get('source') != 'pending':
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, act)
            continue
        if act.get('type') != 'turn_outer' or act.get('allow_empty'):
            continue
        try:
            dia = float(act.get('dia'))
        except (TypeError, ValueError):
            continue
        span = _abs_span(act, cur_min, cur_max)
        if span is None:
            continue
        turns.append((k, dia, span[0], span[1]))
    return turns


def check_turn_target(op_text, actions, state):
    """逐序状态检查：车削必须切到原文说的那段材料。

    run52 工序 4 两版都错在同一处：原文「将尺寸 φ33mm 车至图样尺寸 φ30mm」，
    第 2 版把 φ30 写在 left_face 17..32（那里是刚车好的 φ21），试跑报
    「布尔差没有去除材料」；第 3 版改成 12..32 就静默通过，可 φ33 段的
    9.5..14.5 根本没被任何车削碰到——车出来的 φ30 不在原文说的位置。
    这里做两件事：①点名「车削区间里最大直径 ≤ 目标直径」的空切；
    ②把原文的 φA→φB 落回当前实体的 φA 段，要求本序车削覆盖整段。

    2026-11-07：A 必须紧贴「车至」才成立。输出轴「φ70mm × 20mm 车至尺寸，
    其中 φ54.4…」曾被误绑成 φ70→φ54.4，模型据此把左端整段车成 φ54.4。
    「φA × 长度」是分段描述，不是 φA 车到 φB 的直径换算。
    """
    if not state:
        return []
    zmin = state.get('z_min')
    if zmin is None or state.get('z_max') is None:
        return []
    cyls = [(float(c['dia']), float(c['from']), float(c['to']))
            for c in (state.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    turns = _collect_turns(actions, state)
    errors = []
    # 螺纹牙型不建（R1–R4），「车螺纹 M30」落成一条 φ30 车削，这一段往往
    # 本来就是 φ30：那是标注螺纹段，不是空切。
    thread_dias = [float(x) for x in
                   re.findall(r'M\s*(\d+(?:\.\d+)?)', op_text or '')]

    for k, dia, lo, hi in turns:
        if any(abs(dia - t) <= 0.3 for t in thread_dias):
            continue
        local = [(d, a, b) for d, a, b in cyls
                 if b > lo + 0.05 and a < hi - 0.05]
        if not local:
            continue
        maxd = max(d for d, _, _ in local)
        # 0.05 是磨/精车的余量级车削（活塞杆工序 23 把 φ50.05 车到 φ50），
        # 不算空切；只有等于当前直径才真的切不动。
        if maxd <= dia + 0.01:
            where = '、'.join('φ%s（绝对 z %s..%s）'
                              % (_fmt(d), _fmt(a), _fmt(b))
                              for d, a, b in local)
            errors.append(
                '本序第 %d 条 turn_outer 车 φ%s，覆盖绝对 z %s..%s；这段当前是 '
                '%s，最大直径不超过 φ%s——这一刀不会去除任何材料，车不出 φ%s。'
                '请把 from/to 对到原文要车的那一段（看上面的当前实体分段）。'
                % (k, _fmt(dia), _fmt(lo), _fmt(hi), where,
                   _fmt(maxd), _fmt(dia)))

    for m in re.finditer(
            r'φ\s*(\d+(?:\.\d+)?)(?:\s*\([^)]*\))?\s*(?:mm)?\s*车至'
            r'[^φ。；;]{0,14}?φ\s*(\d+(?:\.\d+)?)', op_text or ''):
        A, B = float(m.group(1)), float(m.group(2))
        # 端面先车掉一段时，state 里的圆柱坐标要按车完后的两端截齐再比对；
        # 否则被车掉的那一截会被算成「没覆盖」（连杆螺钉工序 10：φ48 头部
        # 一端被端面吃掉、另一端车成 φ25 工艺凸台，整段其实都处理过了）。
        cur_min, cur_max = zmin, float(state.get('z_max'))
        for act in actions or []:
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, act)
        spans_a = [(max(a, cur_min), min(b, cur_max)) for d, a, b in cyls
                   if abs(d - A) <= 0.3 and min(b, cur_max) > max(a, cur_min)]
        if not spans_a:
            continue
        covers = [(lo, hi) for _, d, lo, hi in turns if d < A - 0.05]
        gaps = []
        for a, b in spans_a:
            gaps.extend(_uncovered(a, b, covers))
        if gaps:
            gtext = '、'.join(
                '绝对 z %s..%s（left_face 偏移 %s..%s）'
                % (_fmt(a), _fmt(b), _fmt(a - zmin), _fmt(b - zmin))
                for a, b in gaps)
            errors.append(
                '原文「%s」要求把当前 φ%s 段整段车到 φ%s；当前 φ%s 在绝对 z %s，'
                '本序车削没有覆盖 %s，那里仍是 φ%s。请让本序的车削覆盖整段 '
                'φ%s（from/to 按上面的 left_face 偏移写，别把整段留到下一序）。'
                % (m.group(0), _fmt(A), _fmt(B), _fmt(A),
                   '、'.join('%s..%s' % (_fmt(a), _fmt(b))
                             for a, b in spans_a),
                   gtext, _fmt(A), _fmt(A)))
        if not any(abs(d - B) <= 0.3 for _, d, _, _ in turns):
            errors.append(
                '原文「%s」要求把 φ%s 车到 φ%s，但本序没有任何目标直径为 φ%s '
                '的车削。请补一条 turn_outer dia=%s，覆盖当前 φ%s 段。'
                % (m.group(0), _fmt(A), _fmt(B), _fmt(B), _fmt(B), _fmt(A)))
    return errors


def check_chamfer_edge(actions, state):
    """逐序状态检查：外倒角必须倒在本序能形成的 φX 缘上。

    run52 工序 4 第 4 版：模型怕倒角被切掉，把 φ20 车削写成 1..10，端面到
    1mm 之间留了一圈 φ24，chamfer_outer φ20 执行时报「端面处当前外径 φ24
    不符」。算子报得没错，但没说清怎么改。这里提前把「端面处外径」与「本序
    是否有车到 φX 且覆盖端面的动作」对上，直接指出 from 要写到偏移 0。
    """
    if not state:
        return []
    zmin, zmax = state.get('z_min'), state.get('z_max')
    if zmin is None or zmax is None:
        return []
    cyls = [(float(c['dia']), float(c['from']), float(c['to']))
            for c in (state.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    turns = _collect_turns(actions, state)
    cur_min, cur_max = zmin, zmax
    errors = []
    for k, act in enumerate(actions or [], 1):
        typ = act.get('type')
        if typ == 'face_end' and act.get('source') != 'pending':
            cur_min, cur_max = _advance_face_ends(cur_min, cur_max, act)
            continue
        if typ != 'chamfer_outer':
            continue
        try:
            dia, c = float(act.get('dia')), float(act.get('c'))
        except (TypeError, ValueError):
            continue
        ref = act.get('z_ref')
        if ref not in ('left_face', 'right_face'):
            continue
        if act.get('at') not in (None, 0, 0.0):
            continue
        face = cur_min if ref == 'left_face' else cur_max
        reached = False
        nearest = None
        for kk, d, lo, hi in turns:
            if abs(d - dia) > 0.3:
                continue
            if ref == 'left_face':
                if lo <= face + 0.3:
                    reached = True
                elif nearest is None or lo < nearest[0]:
                    nearest = (lo, hi, kk)
            else:
                if hi >= face - 0.3:
                    reached = True
                elif nearest is None or hi > nearest[1]:
                    nearest = (lo, hi, kk)
        if reached:
            continue
        cur = _outer_dia_at(cyls, face)
        if cur is None:
            # 端面被上一序倒过角：圆柱从 face+C 才开始，直接取圆柱会落空。
            # 段的外圆名义直径仍是倒角内侧那一条（输出轴 run7 工序 8：
            # 左端实体写作「φ55.2 绝对 z 12..95」，模型把 12 当成段起点，
            # 磨削写 2..87，整条 φ54.4 段连同台阶右移 2mm）。
            cur = _face_outer_dia(state, '+Z' if ref == 'right_face' else '-Z')
        if cur is None or abs(cur - dia) <= 0.3:
            continue
        if cur > dia + 0.3:
            msg = ('本序第 %d 条 chamfer_outer 在%s端面给 φ%s 倒 C%s，但该端面'
                   '当前外径是 φ%s，φ%s 的缘还不存在。'
                   % (k, '左' if ref == 'left_face' else '右',
                      _fmt(dia), _fmt(c), _fmt(cur), _fmt(dia)))
            if nearest:
                off = (nearest[0] - face if ref == 'left_face'
                       else nearest[1] - face)
                msg += ('本序的 φ%s 车削从%s端面偏移 %s 处开始（绝对 z %s），'
                        '端面到那里之间还是 φ%s。车削要从端面偏移 0 起整段车到 '
                        'φ%s，倒角是车完 φ%s 后再在端面这条边上切；留一圈 φ%s '
                        '会让倒角找不到 φ%s 缘。'
                        % (_fmt(dia), '左' if ref == 'left_face' else '右',
                           _fmt(off), _fmt(nearest[0] if ref == 'left_face'
                                           else nearest[1]),
                           _fmt(cur), _fmt(dia), _fmt(dia), _fmt(cur),
                           _fmt(dia)))
            else:
                msg += ('本序没有把该端面车到 φ%s 的动作；先车到 φ%s 再倒角。'
                        % (_fmt(dia), _fmt(dia)))
            errors.append(msg)
        else:
            msg = ('本序第 %d 条 chamfer_outer 在%s端面给 φ%s 倒 C%s，但该端面'
                   '当前外径只有 φ%s，比倒角直径还小——车削只能减小直径，'
                   'φ%s 这条缘不存在，倒角无处可倒。'
                   % (k, '左' if ref == 'left_face' else '右',
                      _fmt(dia), _fmt(c), _fmt(cur), _fmt(dia)))
            # 这条倒角多半是在内部台阶缘上（φD 段与更细一段的交界），不是
            # 零件端面：连杆螺钉 run12 工序 11 两条 φ34.5 倒角都漏了 at，被
            # 当成端面倒角打回，模型不知道 at 怎么算，六轮都改不出来。
            shoulder = None
            for d, lo, hi in cyls:
                if abs(d - dia) > 0.3:
                    continue
                if ref == 'right_face':
                    if lo >= face - 0.3:
                        continue
                    z = hi
                else:
                    if hi <= face + 0.3:
                        continue
                    z = lo
                if shoulder is None or abs(z - face) < abs(shoulder - face):
                    shoulder = z
            if shoulder is not None:
                off = shoulder - (cur_min if ref == 'left_face' else cur_max)
                msg += ('如果这条倒角其实在 φ%s 段的台阶端面（绝对 z %s，%s端面'
                        '偏移 %s），就把这条动作写成 "at": %s——at 是台阶相对 '
                        'z_ref 的轴向位置；端面倒角不能写在没有 φ%s 缘的零件'
                        '端面上。'
                        % (_fmt(dia), _fmt(shoulder),
                           '左' if ref == 'left_face' else '右', _fmt(off),
                           _fmt(off), _fmt(dia)))
            errors.append(msg)
    return errors


def check_relief_groove_shoulder(op_text, state_before, state_after):
    """逐序状态检查：未注位置的退刀槽必须贴在真实的台阶上。

    run54 工序 5：原文「切退刀槽 φ16mm×2mm」没给位置，模型按 R26 说「放在
    台阶处」，实际写在绝对 z 20.5..22.5——那里上一序是连续 φ21，两侧没有
    直径变化；成品把槽放在 φ30 与 φ18 的交界（φ30 侧）。体积、包围盒、
    圆锥全对，只有圆柱/平面逐面配对露馅。
    原文自己给了「距…X」的位置时不判（位置是文本事实）。
    """
    body = op_text or ''
    if '退刀槽' not in body:
        return []
    for clause in re.split(r'[。；;]', body):
        if '退刀槽' not in clause:
            continue
        if re.search(r'距[^。；;]{0,14}?\d', clause) \
                or re.search(r'\d[^。；;]{0,4}?处', clause):
            return []
    m = re.search(r'退刀槽\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,10}?'
                  r'[×xX*]\s*(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    dia, width = float(m.group(1)), float(m.group(2))
    if not state_before or not state_after:
        return []

    def cyls(state):
        return sorted(
            [{'dia': float(c['dia']), 'from': float(c['from']),
              'to': float(c['to'])}
             for c in (state.get('cylinders') or [])
             if all(isinstance(c.get(k), (int, float))
                    for k in ('dia', 'from', 'to'))],
            key=lambda c: c['from'])

    def adjacent_dia(state, z, groove):
        """槽某一端**另一侧**的直径：跳过槽自身，按相邻段在端点处取值。

        不能直接取 z±0.2 处的直径——0.3mm 的容差会把槽自己的圆柱面算进来
        （run55 第一次加检查时，槽右端 22.7 仍返回 φ16，检查失效）。
        """
        for c in state.get('cylinders') or []:
            try:
                a, b, d = float(c['from']), float(c['to']), float(c['dia'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(a - groove['from']) <= 1e-6 \
                    and abs(b - groove['to']) <= 1e-6:
                continue
            if abs(a - z) <= 0.35 or abs(b - z) <= 0.35:
                return d
        for c in state.get('cones') or []:
            try:
                a, b = float(c['from']), float(c['to'])
                rmid = float(c['radius_mid'])
                semi = math.radians(float(c['semi_angle_deg']))
            except (KeyError, TypeError, ValueError):
                continue
            if abs(a - z) <= 0.35 or abs(b - z) <= 0.35:
                return 2.0 * (rmid + math.tan(semi) * (z - 0.5 * (a + b)))
        return None

    grooves = [c for c in cyls(state_after)
               if abs(c['dia'] - dia) <= 0.3
               and c['to'] - c['from'] <= width + 1.0]
    # 台阶按**执行后**的实体列（本序车出的相邻直径差也算），否则工序内部
    # 造出台阶的槽（定位销轴 op4 的 φ18 槽在 φ20 与 φ30 之间）会被误报。
    cs_a = cyls(state_after)
    steps = []
    for c1, c2 in zip(cs_a, cs_a[1:]):
        if abs(c1['dia'] - dia) <= 0.3 or abs(c2['dia'] - dia) <= 0.3:
            continue    # 槽自身两侧的边不算「台阶」
        # 窄环（≤4mm）本身就是别的槽/退刀槽，它的两面墙不是可依附的台阶
        if c1['to'] - c1['from'] <= 4.0 or c2['to'] - c2['from'] <= 4.0:
            continue
        if abs(c1['to'] - c2['from']) <= 0.3 \
                and abs(c1['dia'] - c2['dia']) > 0.3:
            steps.append((c2['from'], c1['dia'], c2['dia']))
    step_text = '、'.join('绝对 z %s（φ%s/φ%s）'
                          % (_fmt(z), _fmt(d1), _fmt(d2))
                          for z, d1, d2 in steps) or '（没有）'
    errors = []
    for g in grooves:
        left = adjacent_dia(state_after, g['from'], g)
        right = adjacent_dia(state_after, g['to'], g)
        if left is None or right is None:
            continue
        if abs(left - right) <= 0.3:
            errors.append(
                '原文写「切退刀槽 φ%s×%s」但没给轴向位置（R26）；执行后槽在'
                '绝对 z %s..%s，这个位置两侧都是 φ%s——没有直径变化，不是'
                '台阶。退刀槽是刀具退出的让位槽，必须贴在台阶处，并落在本序'
                '车削区间的一个端点上。执行后实体里的台阶：%s。'
                '宽度 %s 不变，把槽移到台阶处。'
                % (_fmt(dia), _fmt(width), _fmt(g['from']), _fmt(g['to']),
                   _fmt(left), step_text, _fmt(width)))
            break
    return errors


def check_taper_flat(op_text, state_after):
    """逐序状态检查：锥面贴平头那一端的直径必须等于平头直径。

    run54 工序 5：原文「φ15mm 平头长 1.5mm」，第 2 版把 turn_taper 写成
    dia_start=15、dia_end=18（z_ref=right_face，from 是材料内侧、to 是端面
    侧），锥面贴平头的一端成了 φ18，整个锥面方向反了；体积不变、圆锥比对
    也没报（按面积/半径中点配对），只有逐面圆柱/平面配对露馅。
    R23/R27 都要求 from/to 与 dia_start/dia_end 一起换，这里直接量执行后
    的锥面端部直径。
    """
    body = op_text or ''
    if '平头' not in body or ('锥' not in body):
        return []
    m = re.search(r'φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*平头'
                  r'[^。；;]{0,10}?(\d+(?:\.\d+)?)', body)
    if not m:
        return []
    fdia, flen = float(m.group(1)), float(m.group(2))
    if not state_after:
        return []
    zmin, zmax = state_after.get('z_min'), state_after.get('z_max')
    cyls = [c for c in (state_after.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    flats = [c for c in cyls
             if abs(float(c['dia']) - fdia) <= 0.3
             and abs((float(c['to']) - float(c['from'])) - flen) <= 0.5
             and (abs(float(c['from']) - zmin) <= 0.3
                  or abs(float(c['to']) - zmax) <= 0.3)]
    if not flats:
        return []
    errors = []
    for f in flats:
        is_left = abs(float(f['from']) - zmin) <= 0.3
        face_z = float(f['to']) if is_left else float(f['from'])
        for c in state_after.get('cones') or []:
            try:
                a, b = float(c['from']), float(c['to'])
                rmid = float(c['radius_mid'])
                semi = math.radians(float(c['semi_angle_deg']))
            except (KeyError, TypeError, ValueError):
                continue
            if abs(a - face_z) > 0.5 and abs(b - face_z) > 0.5:
                continue
            r_end = rmid + math.tan(semi) * (face_z - 0.5 * (a + b))
            d_end = 2.0 * r_end
            if abs(d_end - fdia) > 0.3:
                errors.append(
                    '原文「φ%smm 平头长 %smm」要求锥面贴平头的一端是 φ%s；'
                    '执行后该端锥面直径是 φ%s——锥面方向或 dia_start/dia_end '
                    '与 from/to 配反了（R23/R27）。z_ref=right_face 时 from '
                    '在材料内侧、to 在端面侧，靠端面一端的直径必须写在 '
                    'dia_end；z_ref=left_face 时相反。'
                    % (_fmt(fdia), _fmt(flen), _fmt(fdia), _fmt(d_end)))
                break
    return errors


def per_op_checks(op, prefix, future_text, src_text, state_before,
                  state_after, blank_info):
    """一序的全套静态检查（逐序生成与整链修表共用同一份）。

    逐序生成时每序都要过这一串；整链修表是模型把 JSON 整份重写，以前只走
    schema/契约 + 试跑反馈，几何类检查全漏。活塞杆 run11 工序 24 就是修表
    阶段把 1:20 锥面大小端写反的：体积、包围盒、截面积都看不出来（线性锥
    的 ∫πr²dz 与大小端对调无关），末态只多一圈台阶环面。
    """
    text = op.get('text') or ''
    acts = op.get('actions') or []
    errs = []
    errs += check_clamped_end(text, acts, state_before or {})
    errs += check_future_diameter_preserved(future_text, acts,
                                            state_before or {})
    errs += check_turn_target(text, acts, state_before or {})
    errs += check_chamfer_edge(acts, state_before or {})
    errs += check_other_face(text, acts, prefix)
    errs += check_guaranteed_length(text, acts)
    errs += check_hex_end_taper(text, acts, src_text)
    errs += check_taper_thread_end(text, acts)
    errs += check_eccentric_attachments(text, acts)
    errs += check_eccentric_length(text, acts)
    errs += check_eccentric_ring(text, acts)
    errs += check_tap_hole(text, acts)
    errs += check_segment_chamfers(text, src_text, op.get('name'), acts,
                                   state_before or {})
    errs += check_boss_creation(text, acts, state_before or {})
    errs += check_empty_turn_lie(text, acts, state_before or {})
    errs += check_boss_face_side(text, acts, state_before or {}, src_text,
                                op.get('name'))
    errs += check_boss_face_end(text, acts, state_before or {}, src_text,
                                future_text, op.get('name'))
    errs += check_boss_cut_order(text, acts, state_before or {}, src_text,
                                op.get('name'))
    errs += check_flats_present(text, acts)
    errs += check_radial_holes(text, acts, state_before or {})
    errs += check_taper_turn_overlap(text, acts)
    errs += check_chamfer_before_future_face(text, future_text, acts)
    errs += check_chamfer_last_on_face(text, acts)
    errs += check_keyway_span(text, acts, state_before or {})
    errs += check_undercut_reuse(text, acts, state_before or {})
    errs += check_noop_note_flag(acts)
    errs += check_groove_cut_early(text, future_text, acts)
    errs += check_removal_has_actions(op.get('name'), op.get('kind'), acts)
    errs += check_neutral_process_ops(op.get('name'), op.get('kind'), acts)
    errs += check_grind_must_act(text, op.get('name'), op.get('kind'), acts,
                                  state_before or {})
    errs += check_groove_cone_ends(text, acts)
    errs += check_named_cone_present(text, acts)
    errs += check_taper_big_end_shoulder(text, acts)
    errs += check_taper_ratio(text, acts, state_before or {})
    errs += check_taper_big_end_adjacent(text, acts, state_before or {})
    errs += check_arc_is_fillet(text, acts)
    errs += check_rechamfer_after_resize(text, acts, state_before or {})
    errs += check_hex_flats_as_dia(future_text, acts)
    errs += check_named_feature_width(text, acts)
    errs += check_side_segment_lengths(text, acts, state_before or {})
    errs += check_hex_stock_enough(acts, state_before or {})
    errs += check_fillet_shoulder(acts)
    errs += check_fillet_side(acts, state_before or {})
    errs += check_fillet_root_material(acts, state_before or {})
    errs += check_offset_units(acts, state_before or {})
    errs += check_below_nominal_dia(src_text, acts, state_before or {}, text)
    errs += check_grind_face_amount(text, op.get('name'), acts,
                                    state_before or {})
    errs += check_grind_turn_allowance(text, op.get('name'), acts,
                                       state_before or {})
    errs += check_grind_taper_span(text, op.get('name'), acts,
                                   state_before or {})
    errs += check_grind_segment_span(text, op.get('name'), acts,
                                     state_before or {})
    if state_after:
        errs += check_total_length(text, acts, state_after)
        errs += check_named_segment_length(text, state_after, state_before)
        errs += check_named_segment_offset(text, state_after)
        errs += check_future_named_segment(future_text, state_after)
        errs += check_future_head_length(future_text, state_after)
        errs += check_residual_blank_ring(
            state_before, state_after, acts,
            stock_dia=_stock_diameter(blank_info))
        errs += check_relief_groove_shoulder(text, state_before, state_after)
        errs += check_taper_flat(text, state_after)
        errs += check_face_dimension(text, acts, state_after)
        errs += check_grind_chamfer(text, src_text, acts, state_after)
        errs += check_groove_position(text, src_text, state_after)
        errs += check_chamfer_coverage(text, acts, state_after)
    return errs


def per_op_static_errors(obj, dry, src_text):
    """按试跑出来的逐序实体，对整条链再跑一遍 `per_op_checks`。"""
    ops = obj.get('ops') or []
    states = [o.get('state') for o in (dry.get('ops') or [])]
    if not ops or not states:
        return []
    text_ops = parse_text_ops(src_text)
    stock_state = states[0] or {}
    blank_info = {
        'bbox_z_mm': [stock_state.get('z_min'), stock_state.get('z_max')],
        'volume_mm3': stock_state.get('volume'),
        'cylinders': [{'dia_mm': c.get('dia'), 'from_mm': c.get('from'),
                       'to_mm': c.get('to')}
                      for c in stock_state.get('cylinders') or []],
    }
    findings = []
    prefix = []
    for i, op in enumerate(ops):
        src = text_ops[i] if i < len(text_ops) else {}
        op = dict(op)
        op['text'] = src.get('text') or ''
        future = '\n'.join(t['text'] for t in text_ops[i + 1:])
        before = states[i - 1] if i > 0 else stock_state
        after = states[i] if i < len(states) else None
        for e in per_op_checks(op, prefix, future, src_text, before, after,
                               blank_info):
            findings.append('工序 %s：%s' % (op.get('no'), e))
        prefix = prefix + [op]
    return findings


def format_dry_state(dry):
    """把 replay --no-oracle 的末态压成下一序的当前实体摘要。"""
    state = (dry or {}).get('final', {}).get('state')
    if not state:
        return '（没有拿到执行后的实体状态）'
    return format_state(state)


def format_segments(state, future_text, op_text):
    """把当前实体按段列出来，并标注后续还要用的直径与夹持端。

    run38-run42 反复出现同一类错误：模型把φ33 段的绝对 z 当成 left_face
    偏移，或把 φ33/φ35 的位置搞反，导致本该保留的段被车掉。这里不替模型
    做决定，只把它必须用到的三个事实并排摆出来：每段的绝对 z、两端面偏移、
    后续原文是否还提到该直径；夹持端也按 R24 直接标出。

    run50 工序 5：段头写成「φ21 14.5..29.5（left_face 偏移 17..32）」，模型
    把前面的绝对 z 14.5 当成 left_face 偏移抄进去。现在绝对区间也显式标
    「绝对 z」，不再出现裸数字。

    φA→φB 的标签同样只认紧贴「车至」的 A（2026-11-07 输出轴误绑，见
    check_turn_target）。
    """
    if not state:
        return ''
    zmin, zmax = state.get('z_min'), state.get('z_max')
    future_dias = set()
    for m in re.finditer(r'φ\s*(\d+(?:\.\d+)?)', future_text or ''):
        future_dias.add(float(m.group(1)))
    pairs = []
    for m in re.finditer(
            r'φ\s*(\d+(?:\.\d+)?)(?:\s*\([^)]*\))?\s*(?:mm)?\s*车至'
            r'[^φ。；;]{0,14}?φ\s*(\d+(?:\.\d+)?)', op_text or ''):
        pairs.append((float(m.group(1)), float(m.group(2)), m.group(0)))
    named = {}
    for src in (op_text or '', future_text or ''):
        for pat in (
                r'保\s*外圆\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,20}?总长'
                r'[^。；;]{0,8}?(\d+(?:\.\d+)?)',
                r'车\s*φ?\s*(\d+(?:\.\d+)?)[^。；;]{0,16}?外圆处长度'
                r'[^。；;]{0,8}?(\d+(?:\.\d+)?)'):
            for m in re.finditer(pat, src):
                named[float(m.group(1))] = float(m.group(2))
    lines = []
    if zmin is not None and zmax is not None:
        lines.append(
            '坐标口径：左端面 z=%s，右端面 z=%s；left_face 偏移 o → 绝对 '
            'z=%s+o，right_face 偏移 o → 绝对 z=%s+o。face_end(target) 后：'
            '+Z 新右端面 = z_min+target，-Z 新左端面 = z_max-target。'
            % (_fmt(zmin), _fmt(zmax), _fmt(zmin), _fmt(zmax)))
    found = _clamped_end(op_text, state)
    clamp_note = ''
    if found:
        _, cdia, cend = found
        free_side = '+Z（右端面）' if cend == 'left_face' else '-Z（左端面）'
        clamp_note = ('；本序夹持端为%s（夹 φ%s），自由端是另一端。夹持端是'
                      '已加工基准，本序不能车；若本序要让总长变小，只能车自由端'
                      ' %s' % ('左端' if cend == 'left_face' else '右端',
                               _fmt(cdia), free_side))
    lines.append('当前实体分段（从左到右）%s：' % clamp_note)
    cyls = [c for c in (state.get('cylinders') or [])
            if all(isinstance(c.get(k), (int, float))
                   for k in ('dia', 'from', 'to'))]
    cyls.sort(key=lambda c: float(c['from']))
    max_dia = max((float(c['dia']) for c in cyls), default=None)
    for c in cyls:
        dia = float(c['dia'])
        a, b = float(c['from']), float(c['to'])
        text = 'φ%s（绝对 z %s..%s' % (_fmt(dia), _fmt(a), _fmt(b))
        if zmin is not None and zmax is not None:
            text += '；left_face 偏移 %s..%s；right_face 偏移 %s..%s' % (
                _fmt(a - zmin), _fmt(b - zmin), _fmt(a - zmax), _fmt(b - zmax))
        text += '）'
        tags = []
        named_len = next((v for k, v in named.items()
                          if abs(dia - k) <= 0.3), None)
        for A, B, phrase in pairs:
            if abs(dia - A) <= 0.3:
                tags.append('【本序原文「%s」：这一段本序要整段车到 φ%s】'
                            % (phrase, _fmt(B)))
        if named_len is not None:
            tags.append('【原文点名 φ%s 段长 %s，本序必须完整保留】'
                        % (_fmt(dia), _fmt(named_len)))
        elif any(abs(dia - v) <= 0.3 for v in future_dias):
            tags.append('【后续原文还提到 φ%s，本序必须保留这一段】' % _fmt(dia))
        if found and abs(dia - found[1]) <= 0.3:
            tags.append('【夹持端所在段】')
        elif max_dia is not None and abs(dia - max_dia) <= 0.3:
            tags.append('【当前最大直径段】')
        lines.append('- ' + text + ''.join(tags))
    cones = state.get('cones') or []
    for c in cones:
        try:
            a, b = float(c['from']), float(c['to'])
            rmid = float(c['radius_mid'])
            tan_s = math.tan(math.radians(float(c['semi_angle_deg'])))
        except (KeyError, TypeError, ValueError):
            lines.append('- 圆锥面 半角%s° r_mid=%s %s..%s'
                         % (_fmt(c.get('semi_angle_deg')),
                            _fmt(c.get('radius_mid')),
                            _fmt(c.get('from')), _fmt(c.get('to'))))
            continue
        # 只报当前实体自己的几何：两端直径按 r_mid + tan(半角)·Δz 算出来，
        # 磨锥序要写 turn_taper 的位置和大小端都摆在同一行里。活塞杆 run13
        # 工序 15 拿到「圆锥面 半角-1.43° r_mid=24.25 989..1049」后，把锥面
        # 挪到 left_face 195..255（φ50 段中段），磨出一条 1:83 的假锥面。
        d_a = 2.0 * (rmid + tan_s * (a - 0.5 * (a + b)))
        d_b = 2.0 * (rmid + tan_s * (b - 0.5 * (a + b)))
        text = ('- 圆锥面（绝对 z %s..%s' % (_fmt(a), _fmt(b)))
        if zmin is not None and zmax is not None:
            text += ('；left_face 偏移 %s..%s；right_face 偏移 %s..%s'
                     % (_fmt(a - zmin), _fmt(b - zmin),
                        _fmt(a - zmax), _fmt(b - zmax)))
        text += ('）：z=%s 端 φ%s，z=%s 端 φ%s'
                 % (_fmt(a), _fmt(d_a), _fmt(b), _fmt(d_b)))
        if abs(d_a - d_b) > 0.1:
            big = ('z=%s 端 φ%s 是大端' % (_fmt(a), _fmt(d_a))
                   if d_a > d_b else 'z=%s 端 φ%s 是大端' % (_fmt(b), _fmt(d_b)))
            text += '（%s）' % big
        lines.append(text)
    return '\n'.join(lines)


def format_ops_done(prefix, flags=None):
    if not prefix:
        return '（还没有生成任何工序）'
    flags = flags or {}
    lines = []
    for o in prefix:
        line = ('- 工序 %s %s [%s]：%s'
                % (o.get('no'), o.get('name'), o.get('kind'),
                   ', '.join(a.get('type', '?')
                             for a in o.get('actions') or []) or '无动作'))
        flag = flags.get(str(o.get('no')))
        if flag:
            line += ' ' + flag
        lines.append(line)
    return '\n'.join(lines)


def build_dimension_facts(op_text, src_text, state):
    """把原文已给数字的**加减**算好，作为事实表放进逐序提示。

    模型反复错在算术上（42 扣掉圆角变 39、凸台占进总长、面车少 7.5），
    而不是读不懂原文。这里只做原文数字的确定性推导：总长、头部+凸台、
    分段链、孔位相对端面。解析（选动作、判装夹端、处理未给量）仍由模型做。
    没有可推导的段落时返回空串。
    """
    state = state or {}
    zmin, zmax = state.get('z_min'), state.get('z_max')
    body = op_text or ''
    src = src_text or ''
    lines = []

    m_total = re.search(r'总长\s*(\d+(?:\.\d+)?)', src)
    m_head = re.search(r'头部\s*φ?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*长\s*'
                       r'(\d+(?:\.\d+)?)', src)
    m_boss = re.search(r'工艺凸台[^。；;]{0,26}?φ\s*(\d+(?:\.\d+)?)'
                       r'[^。；;]{0,12}?[×xX]\s*(\d+(?:\.\d+)?)', src)
    m_seg = re.search(r'φ\s*(\d+(?:\.\d+)?)[^。；;]{0,10}?段长\s*'
                      r'(\d+(?:\.\d+)?)', src)
    sides = [float(x) for x in re.findall(r'一侧长\s*(\d+(?:\.\d+)?)', src)]
    m_side_dia = re.search(r'两侧\s*φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*段', src)
    rr = [float(x) for x in re.findall(r'车\s*R\s*(\d+(?:\.\d+)?)', src)]

    if m_total:
        lines.append('- 成品总长 %s（原文「保证总长」）' % m_total.group(1))
    if m_head:
        lines.append('- 头部 φ%s 长 %s' % (m_head.group(1), m_head.group(2)))
    if m_boss:
        lines.append('- 工艺凸台 φ%s×%s 是**中间态、在成品总长之外**：'
                     '铣掉后总长才回到成品值'
                     % (m_boss.group(1), m_boss.group(2)))

    # 当前实体两端的凸台（明显比主体细的短端段）
    cyls = []
    for c in state.get('cylinders') or []:
        try:
            cyls.append((float(c['dia']), float(c['from']), float(c['to'])))
        except (KeyError, TypeError, ValueError):
            continue
    if cyls and zmin is not None and zmax is not None:
        big = max(d for d, _, _ in cyls)
        for d, a, b in cyls:
            if big <= 0 or d > 0.8 * big:
                continue
            side = '左(-Z)' if abs(a - zmin) <= 0.6 else (
                '右(+Z)' if abs(b - zmax) <= 0.6 else None)
            if side:
                lines.append('- 当前实体 %s 端有 φ%g×%g 凸台（绝对 z %.1f..%.1f）'
                             % (side, d, b - a, a, b))
        if m_total:
            lines.append('- 当前实体总长 %.3f；最后一次铣凸台后必须回到 %s'
                         % (float(zmax) - float(zmin), m_total.group(1)))

    # 分段链：头部 + R2 + 段长 + 2R 空档
    if (m_head and m_seg and len(sides) >= 2 and len(rr) >= 2
            and zmin is not None and zmax is not None):
        face, sign = _head_face_of(float(m_head.group(1)), state,
                                   float(zmin), float(zmax))
        if face is not None:
            boss_len = float(m_boss.group(2)) if m_boss else 0.0
            # 头部端面若还带着凸台，成品头端面在凸台根部
            for d, a, b in cyls:
                if boss_len and abs(d - float(m_boss.group(1))) <= 0.3 \
                        and abs(abs((b - a) if sign > 0 else (a - b))
                                - boss_len) <= 0.6:
                    face = b if sign > 0 and abs(a - face) < 0.8 else \
                        a if sign < 0 and abs(b - face) < 0.8 else face
            z = face + sign * (float(m_head.group(2)) + rr[0])
            side_d = float(m_side_dia.group(1)) if m_side_dia else 0.0
            exp = [(side_d, z, z + sign * sides[0])]
            z = z + sign * (sides[0] + 2.0 * rr[1])
            mid_d, mid_l = float(m_seg.group(1)), float(m_seg.group(2))
            exp.append((mid_d, z, z + sign * mid_l))
            z = z + sign * (mid_l + 2.0 * rr[1])
            exp.append((side_d, z, z + sign * sides[1]))
            lines.append('- 分段链（harness 按原文 + R2/R1 空档算出，绝对 z 与 '
                         'left_face 偏移）：')
            for d, a, b in exp:
                lines.append('    φ%g：%.1f..%.1f（left_face 偏移 %.1f..%.1f，'
                             '长 %.1f）'
                             % (d, a, b, a - zmin, b - zmin, abs(b - a)))
            lines.append('  **直接照抄上面的 from/to**：R2/R1 的空档已经含在'
                         '相邻区间之间，不要再把圆角从段长里扣掉（run51 把 '
                         '42 写成 40、run44 把终点提前 2mm，都是重复扣 R2）')

    # 孔位：距某端面 X
    m_hole = re.search(r'孔轴线距\s*(右|左)端面\s*(\d+(?:\.\d+)?)', body)
    if m_hole and zmin is not None and zmax is not None:
        side = 'right' if m_hole.group(1) == '右' else 'left'
        base = float(zmax) if side == 'right' else float(zmin)
        off = float(m_hole.group(2))
        z_hole = base - off if side == 'right' else base + off
        lines.append('- 孔轴线距%s端面 %s：按当前实体该端面 z=%.1f 算，'
                     '孔轴绝对 z=%.1f；该端面若之后还要面车，须等面车后再钻'
                     % ('右' if side == 'right' else '左', m_hole.group(2),
                        base, z_hole))

    if not lines:
        return ''
    return ('【尺寸链事实（由 harness 按原文数字算出，不是成品几何；'
            '与原文理解冲突时以原文为准）】\n' + '\n'.join(lines))


TEMPLATE_LIB = """【动作模板（模板模式：先选最接近的模板，再把尖括号里的参数按原文填上；
模板本身规定了动作顺序，不要自己改顺序）】
T1 端部凸台+头部：turn_outer(dia=<凸台φ>, z_ref=<本端面>, from=0, to=<凸台长>)
   → turn_outer(dia=<头部φ>, from=<凸台长>, to=<凸台长+头部长>)
   → turn_outer(dia=<杆部φ>, from=<凸台长+头部长>, to=<到本端总长>)。
   凸台在成品总长之外；面车留到铣凸台工序；本序不要在凸台端面倒角。
T2 分段车削链：turn_outer(φA, from=a0, to=a0+LA) → fillet_outer(R<r>, at=<段端>)
   → turn_outer(φB, from=..., to=...) → fillet_outer(...) → turn_outer(φC, ...)。
   段长是圆柱面长度，圆角占段间空档，不从段长里扣。
T3 磨段+两端倒角：turn_outer(dia=<名义φ>, 覆盖当前<留磨φ>全段)
   → chamfer_outer(dia=<名义φ>, c=<C>, z_ref=left_face, at=<该段下端外 1mm>)
   → chamfer_outer(dia=<名义φ>, c=<C>, z_ref=right_face, at=<该段上端外 1mm>)。
T4 铣凸台面车：face_end(side=<该端>, target_length=<成品总长>)
   → chamfer_outer(dia=<该端外径>, c=<C>, z_ref=<该端面>)。
T5 铣扁/径向孔：mill_flats(across_flats=<W>, z_ref=<端面>, from=0, to=<该段长>)；
   radial_hole(dia=<φ>, depth=<贯通长度>, z_ref=<基准端面>, center_offset=<-X>, angle_deg=<0/90>)。
"""


def part_hint_text(part, op_no=None):
    """工件级人工提示（data/<工件>/提示.md），按工序分段注入。

    文件可以用 `## 工序 10` 分节：总则（第一处节标题之前的文字）每次都
    带上，另外只附当前工序那一节，避免模型一次要记八条。没有分节时整份
    注入。文件不存在时返回空串，不影响其他工件。
    """
    path = os.path.join(DATA, part, '提示.md')
    if not os.path.isfile(path):
        return ''
    try:
        with open(path, encoding='utf-8') as fh:
            body = fh.read().strip()
    except OSError:
        return ''
    if '##' not in body:
        return body
    general, sections, cur = [], {}, None
    for line in body.splitlines():
        m = re.match(r'^##\s*工序\s*(\S+)\s*$', line.strip())
        if m:
            cur = m.group(1)
            sections[cur] = []
            continue
        if cur is None:
            general.append(line)
        else:
            sections[cur].append(line)
    out = [ln for ln in general if ln.strip()]
    if op_no is not None and str(op_no) in sections:
        out.append('## 工序 %s' % op_no)
        out.extend(ln for ln in sections[str(op_no)] if ln.strip())
    return '\n'.join(out)


def build_step_task(part, text, op, prefix, state_text, segments_text,
                    rules_text, schema_text, op_flags=None, facts_text='',
                    templates=False, use_hint=True):
    hint = part_hint_text(part, op.get('no')) if use_hint else ''
    hint_block = ('【本工件人工提示（依据图样整理，逐条核对，优先于你自己的推导）】\n'
                  + hint + '\n\n') if hint else ''
    template_block = (TEMPLATE_LIB + '\n\n') if templates else ''
    return (
        '你是机加工工艺规程解析助手。工件：%s。\n'
        '本任务采用**逐序生成**：harness 已按原文切好工序骨架，并按上一序的'
        '真实重演结果给出当前实体；你只负责当前这一序。\n\n'
        '完整工艺规程原文（只读，不要改写）：\n%s\n\n'
        '已生成的工序：\n%s\n\n'
        '当前实体（上一序执行后的真实状态，来自从毛坯的确定性重演；'
        '**不是成品**）：\n%s\n\n'
        '%s\n\n'
        '当前要生成的工序：\n%s\n\n'
        '只输出当前这一序的 JSON，格式：\n'
        '{"kind": "neutral|removal|quasi_removal", "actions": [...], '
        '"assumptions": [...]}\n'
        '不要输出完整 operations，不要输出其他工序。\n'
        'assumptions 的 id 用 A1、A2…（harness 会加本序前缀）；'
        'action 的 assumption 只能引用本序 assumptions 里的 id。\n\n'
        '逐序要求：\n'
        '- 只按当前实体的 ZMin / ZMax 选 z_ref；不要凭上一版或整份计划的'
        '想象选端面。当前实体摘要里的两端直径和圆柱面就是判断自由端的依据。\n'
        '- 本序的 actions 必须在当前实体上可执行；先车到尺寸再倒角，'
        '槽/孔/倒角不要锚在后续还会被车掉的端面上。\n'
        '- 原文「见平/见光即可」且该分句没有数字时，不要生成 face_end；'
        '成品总长只由原文明确写「保证总长」的工序达到。\n'
        '- 「保外圆 φX 总长为 L」是**该段长度**，不是工件总长；段长写进 '
        'turn_outer 的 from/to，不要为它把工件车到 L。原文这一序若另有'
        '「车端面」，只有两种情况合法：①这刀不改变总长（端面已在成品位置，'
        '用 allow_empty），②先 face_end 定出新端面、之后的 turn 全部按新端面'
        '从 0 重算。把 face_end 写在 turn 之后必错：它会把刚车到 L 的 φX 段'
        '切短。默认按①处理，成品总长留给后续写「保证总长」的工序。\n'
        '- 原文以 φX 定位夹紧 / 倒头夹 φX / 用 φX 螺纹及螺纹端面锁紧定位时，先看'
        '当前实体 φX 在左端还是右端：夹住的那端不是自由端，本序动作必须写在'
        '另一端。\n'
        '- 后续原文还会提到的直径段（如后续写「将 φ33 车至 φ30」）本序必须先'
        '保留：先看当前实体 φ33 的 from/to，本序车削只覆盖它之外的余量段，'
        '不要把整段 φ33 先车成 φ21。\n'
        '- 原文写「将 φA 车至 φB」时，φA 指当前实体上的一整段：本序的车削要'
        '覆盖这段的全部轴向范围（可分成几刀），最终这里不残留 φA；目标 φB 的'
        'turn 要落在这段上，且该区间当前最大直径必须大于 φB，否则这一刀空切。'
        '本序若把更大的 φY 车成 φX 再倒 C，车削要从端面偏移 0 起覆盖到端面，'
        '留一圈 φY 会让倒角找不到 φX 缘。\n'
        '- 原文点名「保外圆 φX 总长 L / 车 φX 外圆处长度 L」时，执行后必须还'
        '能量到一段 φX、长度 L；不要把 φX 段一起吃进更小的直径。\n'
        '- 原文「锥面长 L」「φX 平头长 L」这类相邻特征都从同一个端面依次量：'
        '贴着端面的短圆柱按平头长度放，锥面紧挨着它、轴向长按原文，两段长度'
        '相加才是从该端面到锥面起点的距离。平头长度是原数，不要取整或按别'
        '的数凑。**锥面靠端面一端的直径必须等于平头直径**（端面 → 平头 φX'
        ' → 锥面从 φX 过渡到大直径 → 大端）；把大直径写在靠端面一侧就是'
        '方向反了，from 端/ to 端与 dia_start/ dia_end 要一起换。\n'
        '- 若当前实体**已经有** φX 段，「车 φX 外圆处长度 L」只是要求保留这段'
        '长度 L，本序不要再写一条 target=φX 的 turn_outer：车削只能减小直径，'
        '不能把更小的 φY 车回 φX。只有当前实体没有 φX、且外侧材料比 φX 大时，'
        '才需要车出这段。\n'
        '- 原文写「保证总长 L」时先看当前实体总长：已经等于 L 就不要写 '
        'face_end（端面不动）；只有大于 L 才车自由端把总长做到 L，小于 L '
        '说明前面某序车多了，不能靠加料补。\n'
        '- face_end 的 target_length 是**加工后的总长**，不是端面的 z 坐标：'
        '+Z 车端面后新右端面 = 当前 z_min + target，-Z 后新左端面 = 当前 '
        'z_max − target。例：z=-2.5..32.5（长 35）、target 32 → 新右端面在 '
        '29.5，不是 32.0；后续 turn 的偏移必须按这个新端面换算。\n'
        '- 本序同时有 face_end 和同端 turn 时，先写 face_end 再写 turn；若先'
        '车外圆后车端面，turn 的 from/to 是按旧端面算的，必须把车掉的端面'
        '余量补进 to，否则新端面到 turn 终点之间会留下一条毛坯直径环带。\n'
        '- 缺值按规则记 pending；pending 动作保留，缺的字段写 null。\n'
        '- 可以用 list_segments / measure_dia / measure_face 查询当前实体的'
        '真实几何（只读）；某段长度或端面位置拿不准时先查再写。\n'
        '- 只输出 schema 定义的字段，不要自造 reason/comment 等字段。\n\n'
        '%s\n\n%s\n\n%s%s%s解析规则：\n%s\n\nJSON Schema：\n%s'
    ) % (part, text, format_ops_done(prefix, op_flags), state_text,
         segments_text,
         (facts_text + '\n\n') if facts_text else '',
         template_block,
         hint_block,
         op['line'], OPS_PROVENANCE, OPS_HELP, rules_text, schema_text)


def build_step_repair_task(base_task, prev_data, feedback, round_no):
    return (
        '%s\n\n'
        '=== 本序修表第 %d 轮 ===\n'
        '上一版本序 JSON 已在本序当前实体上试跑过（**没有**使用成品 STEP）。'
        '报告如下：\n\n%s\n\n'
        '上一版本序 JSON：\n%s\n\n'
        '只修正当前这一序，输出**完整**的 {"kind", "actions", "assumptions"}；'
        '不要输出其他工序，不要重写已经通过的前序。\n'
        '若报告指出坐标/端面问题，按「执行到这里时」的实体重选 z_ref；'
        '不要为了让总长凑成后面的值而多写 face_end。\n'
    ) % (base_task, round_no, feedback,
         json.dumps(prev_data, ensure_ascii=False, indent=2))


def normalize_step_output(text, op):
    """解析单序输出，并把 assumptions 的 id 加上工序前缀，避免跨序撞名。"""
    data = extract_json(text)
    if isinstance(data, dict) and isinstance(data.get('ops'), list):
        hit = [o for o in data['ops'] if str(o.get('no')) == str(op['no'])]
        if not hit:
            raise ValueError('输出里没有工序 %s' % op['no'])
        data = hit[0]
    if not isinstance(data, dict):
        raise ValueError('单序输出必须是 JSON 对象')
    actions = data.get('actions')
    if not isinstance(actions, list):
        raise ValueError('单序输出缺少 actions 数组')
    assumptions = data.get('assumptions') or []
    if not isinstance(assumptions, list):
        raise ValueError('assumptions 必须是数组')
    mapping, renamed = {}, []
    for i, a in enumerate(assumptions, 1):
        if not isinstance(a, dict):
            raise ValueError('assumption 必须是对象')
        old = str(a.get('id') or ('A%d' % i))
        new = 'A%s.%d' % (op['no'], i)
        mapping[old] = new
        b = dict(a)
        b['id'] = new
        renamed.append(b)
    for act in actions:
        if isinstance(act, dict) and act.get('assumption') in mapping:
            act['assumption'] = mapping[act['assumption']]
    return {
        'no': op['no'], 'name': op['name'],
        'kind': data.get('kind'), 'actions': actions,
    }, renamed


def run_dryrun(folder, ops_path, out_dir):
    """从毛坯试跑（不读成品）；返回 dryrun.json 内容，失败返回 None。"""
    dry_dir = os.path.join(out_dir, 'dryrun')
    cmd = [FREECAD_PY, os.path.join(SRC, 'replay.py'), folder,
           '--ops', ops_path, '--out', dry_dir,
           '--apply-all', '--keep-going', '--no-oracle', '--no-plan']
    print('\n=== 试跑（不含成品）===')
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')
    print(proc.stdout.strip())
    dry_path = os.path.join(dry_dir, 'dryrun.json')
    if not os.path.isfile(dry_path):
        print(proc.stderr.strip()[-2000:])
        return None
    return load_json(dry_path)


def make_agent(tool_list, max_steps):
    api_key = (os.environ.get('DEEPSEEK_API_KEY')
               or os.environ.get('ANTHROPIC_AUTH_TOKEN'))
    if not api_key:
        raise SystemExit('没有 API key：请设置 DEEPSEEK_API_KEY'
                         '（或沿用 ANTHROPIC_AUTH_TOKEN）')
    # 采样温度可由环境变量固定：同一份提示词反复跑时，高温会让模型在
    # 工序 9/10 这种状态复杂的地方随机改定装夹端，同一套检查有时全对、
    # 有时整链偏移（连杆螺钉 run21 与 run32 的差别）。AGENT_TEMPERATURE
    # 不设时保持服务端默认。
    extra = {}
    if os.environ.get('AGENT_TEMPERATURE'):
        extra['temperature'] = float(os.environ['AGENT_TEMPERATURE'])
    model = OpenAIServerModel(
        # 这个 key 的用量页显示实际跑的是 deepseek-flash；但模型名必须写
        # deepseek-chat：显式写 deepseek-flash 会进「思考模式」，服务端拒绝
        # 工具调用的 tool_choice（400 Thinking mode does not support this
        # tool_choice），纯对话测试才可用 flash 这个名字。AGENT_MODEL 可覆盖
        # 成 deepseek-v4-pro，但换模型要在论文里记录。
        model_id=os.environ.get('AGENT_MODEL', 'deepseek-chat'),
        api_base=os.environ.get('AGENT_API_BASE', 'https://api.deepseek.com/v1'),
        api_key=api_key,
        max_tokens=8192,
        **extra,
    )
    return ToolCallingAgent(
        tools=tool_list,
        model=model,
        max_steps=max_steps,
        verbosity_level=1,
    )


# ---------------------------------------------------------------- 主流程

def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    ap = argparse.ArgumentParser(description='最小闭环 / 盲解析 / operations 生成')
    ap.add_argument('part', nargs='?', default='铜套', help='工件名或子串')
    ap.add_argument('--ops', action='store_true',
                    help='输出 operations.json（隐含 --blind，不注册成品探针）')
    ap.add_argument('--blind', action='store_true',
                    help='process_plan 盲解析：只给毛坯几何')
    ap.add_argument('--dry-run', action='store_true',
                    help='只打印提示词与工具清单，不调用模型')
    ap.add_argument('--out', help='输出目录（默认 out/agent_demo 或 out/blind）')
    ap.add_argument('--replay', action='store_true',
                    help='--ops 完成后立即调用 src/replay.py（--apply-all）')
    ap.add_argument('--answer', help='离线答案 JSON 路径；给出则不调用模型（用于回归测试）')
    ap.add_argument('--max-steps', type=int, default=None,
                    help='agent 最大步数（ops 默认 24，plan 默认 14）')
    ap.add_argument('--repair', type=int, default=0,
                    help='--ops 试跑失败时，把报告回给模型修表的轮数（默认 0；'
                         '每轮都从毛坯重演，不读成品）')
    ap.add_argument('--fill-chain', action='store_true',
                    help='尺寸链模式：原文能给出完整链时，链上圆柱/圆角的坐标由'
                         'harness 回填，模型只写类型、直径和其他特征')
    ap.add_argument('--templates', action='store_true',
                    help='逐序提示里加入通用动作模板（凸台/分段/磨倒角/铣凸台/孔），'
                         '模型按模板填参数')
    ap.add_argument('--no-hint', action='store_true',
                    help='忽略 data/<工件>/提示.md 的人工提示（对照实验用）')
    ap.add_argument('--audit-repair', type=int, default=0,
                    help='链级审计-修复轮数：试跑通过后，把逐序检查的'
                         '期望/实测差异回给模型，只改不达标的工序（盲解析）')
    ap.add_argument('--stepwise', action='store_true',
                    help='--ops 逐序生成：harness 按原文切工序骨架，每序只让模型'
                         '写当前序，并用 replay --upto 回填真实实体状态；'
                         '最后仍组装成同一份 operations.json 跑全量检查')
    args = ap.parse_args()

    if args.stepwise and not args.ops:
        ap.error('--stepwise 必须与 --ops 一起用')
    if args.stepwise and args.answer:
        ap.error('--stepwise 不能与 --answer 一起用')

    folder = part_folder(args.part)
    stage = 'ops' if args.ops else 'plan'
    blind = args.ops or args.blind
    out_dir = args.out or os.path.join(ROOT, 'out', 'blind' if blind else 'agent_demo')
    os.makedirs(out_dir, exist_ok=True)

    schema_path = SCHEMA_OPS if stage == 'ops' else SCHEMA_PLAN
    schema_text = read_text(schema_path)
    rules_text = (read_text(os.path.join(KB, '解析规则.md')) + '\n\n'
                  + read_text(os.path.join(KB, '术语与省略写法.md')))

    blank_info = _probe(folder, 'blank') if stage == 'ops' or blind else {}
    if stage == 'ops':
        task = build_ops_task(folder, schema_text, rules_text, blank_info)
        tool_list = [list_parts, read_process_text, probe_blank_geometry]
    else:
        task = build_plan_task(folder, schema_text, rules_text, blind)
        tool_list = [list_parts, read_process_text, probe_blank_geometry]
        if not blind:
            tool_list.append(probe_finished_geometry)

    if args.dry_run:
        print('=== dry-run：%s / %s / blind=%s ===' % (folder, stage, blind))
        print('已注册工具：%s' % ', '.join(t.name for t in tool_list))
        print('成品探针：%s' % ('未注册' if blind else '已注册'))
        if args.stepwise:
            print('逐序模式：每序骨架由 harness 切分，提示词在运行时按序生成')
        print('\n--- 提示词 ---\n%s' % task)
        return 0

    suffix = 'operations.json' if stage == 'ops' else 'process_plan.json'
    stage_name = 'operations' if stage == 'ops' else 'process_plan'
    raw_path = os.path.join(out_dir, folder + '.raw.txt')
    out_path = os.path.join(out_dir, folder + '.' + suffix)
    schema = load_json(schema_path)
    src_text = read_text(os.path.join(DATA, folder, '工艺规程.txt'))
    src_lines = src_text.splitlines()
    raw_bytes = open(os.path.join(DATA, folder, '工艺规程.txt'), 'rb').read()

    def fill_envelope(o):
        # 信封字段属于登记信息，不由模型“解析”得到，运行时统一回填。
        o['schema_version'] = '1.0'
        o['part'] = folder
        o['plan_sha1'] = hashlib.sha1(raw_bytes).hexdigest()
        if stage == 'ops':
            o.setdefault('frame',
                         {'unit': 'mm', 'axis': 'Z', 'z_positive': 'right'})
            if not o.get('stock'):
                o['stock'] = (blank_info or {}).get('part_file') or ''
        return o

    def check_obj(o):
        schema_errors = validate(o, schema)
        extra_errors, notes = [], []
        rebuilt = None
        # 盲解析的硬断言：成品探针一次都不许出现。
        if blind and any(c.startswith('probe_finished_geometry')
                         for c in TOOL_CALLS):
            extra_errors.append('盲解析模式调用了 probe_finished_geometry')
        if stage == 'ops':
            extra_errors.extend(ops_audit.check_structure(o))
            extra_errors.extend(ops_audit.check_zref_signs(o))
            # 盲解析：工序号/名称只按原文行对齐，不读 exp/plans 的参照答案。
            extra_errors.extend(ops_audit.check_text_alignment(o, src_lines))
            extra_errors.extend(
                ops_audit.check_unsupported_ops(o, src_lines))
            notes.append('盲解析：工序号/名称按原文行对齐（不读 exp/plans）')
            text = read_text(os.path.join(DATA, folder, '工艺规程.txt'))
            extra_errors.extend(ops_audit.audit_text_sources(o, text))
            extra_errors.extend(
                ops_audit.check_relative_positions(o, text))
            extra_errors.extend(ops_audit.check_chamfer_order(o))
            extra_errors.extend(
                ops_audit.check_chamfer_end_diameter(o))
            extra_errors.extend(ops_audit.check_features_after_facing(o))
            extra_errors.extend(
                ops_audit.check_taper_feature(o, src_lines))
            extra_errors.extend(
                ops_audit.check_feature_stays_in_op(o, src_lines))
            extra_errors.extend(ops_audit.check_face_lengths(o))
            extra_errors.extend(ops_audit.check_segment_face(o, src_lines))
            extra_errors.extend(
                ops_audit.check_groove_on_boss(o))
            extra_errors.extend(
                ops_audit.check_face_sides(o, src_lines))
            extra_errors.extend(
                ops_audit.check_groove_kind(o, src_lines))
            extra_errors.extend(ops_audit.check_center_holes(o, src_lines))
            extra_errors.extend(ops_audit.check_see_flat_faces(o, src_lines))
        else:
            b_ok, rebuilt = plan_byte_check(o, src_lines)
            if not b_ok:
                extra_errors.append('B 原文还原不一致')
            else:
                notes.append('B 原文还原一致')
        return schema_errors, extra_errors, notes, rebuilt

    def write_attempt(text, o, n):
        apath = os.path.join(out_dir, '%s.%s.attempt%d.json'
                             % (folder, stage_name, n))
        rpath = os.path.join(out_dir, '%s.raw.attempt%d.txt' % (folder, n))
        with open(rpath, 'w', encoding='utf-8') as fh:
            fh.write(text)
        with open(apath, 'w', encoding='utf-8') as fh:
            json.dump(o, fh, ensure_ascii=False, indent=2)
        return apath

    def repair_next(o, feedback, attempt):
        """把试跑/校验报告回给模型，返回下一版回复文本。"""
        print('\n=== 修表第 %d 轮 ===' % attempt)
        repair_agent = make_agent(tool_list, args.max_steps or 24)
        result = repair_agent.run(
            build_ops_repair_task(task, o, feedback, attempt))
        return (result if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False))

    # ------------------------------------------------------------ 逐序生成
    def check_prefix(ops_list, assumptions_list):
        """只检查已经生成的工序前缀；跨后续序的倒角/特征检查留到最终全量。"""
        cand = fill_envelope({'assumptions': assumptions_list,
                              'ops': ops_list})
        lines = src_lines[:len(ops_list)]
        errs = validate(cand, schema)
        errs += ops_audit.check_structure(cand)
        errs += ops_audit.check_zref_signs(cand)
        errs += ops_audit.check_text_alignment(cand, lines)
        errs += ops_audit.audit_text_sources(cand, src_text)
        errs += ops_audit.check_relative_positions(cand, src_text)
        errs += ops_audit.check_taper_feature(cand, lines)
        errs += ops_audit.check_feature_stays_in_op(cand, lines)
        errs += ops_audit.check_face_lengths(cand)
        errs += ops_audit.check_segment_face(cand, lines)
        errs += ops_audit.check_chamfer_end_diameter(cand)
        errs += ops_audit.check_groove_on_boss(cand)
        errs += ops_audit.check_face_sides(cand, lines)
        errs += ops_audit.check_groove_kind(cand, lines)
        errs += ops_audit.check_center_holes(cand, lines)
        errs += ops_audit.check_see_flat_faces(cand, lines)
        return errs

    def run_partial(ops_list, assumptions_list, op_no):
        """用 replay --no-oracle --upto 从毛坯重演前缀，拿真实执行后状态。"""
        partial = fill_envelope({'assumptions': assumptions_list,
                                 'ops': ops_list})
        pdir = os.path.join(out_dir, 'stepwise', 'op_%s' % op_no)
        os.makedirs(pdir, exist_ok=True)
        ppath = os.path.join(pdir, 'partial.json')
        with open(ppath, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(partial, fh, ensure_ascii=False, indent=2)
        cmd = [FREECAD_PY, os.path.join(SRC, 'replay.py'), folder,
               '--ops', ppath, '--out', pdir,
               '--apply-all', '--keep-going', '--no-oracle', '--no-plan',
               '--skip-static', '--upto', str(op_no)]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding='utf-8', errors='replace')
        dry_path = os.path.join(pdir, 'dryrun.json')
        if not os.path.isfile(dry_path):
            print(proc.stdout.strip()[-2000:])
            print(proc.stderr.strip()[-2000:])
            return None
        return load_json(dry_path)

    step_failed_ops = []   # 逐序未收敛的工序号，整链修表时只回这几序的错误

    def run_stepwise():
        print('\n=== 逐序生成：%s ===' % folder)
        parsed = parse_text_ops(src_text)
        step_dir = os.path.join(out_dir, 'stepwise')
        os.makedirs(step_dir, exist_ok=True)
        prefix, assumptions, states = [], [], []
        state_text = format_blank_state(blank_info)
        failed_ops = step_failed_ops
        unsupported_ops = []
        op_flags = {}       # 未收敛工序的提示：下一序必须知道实体里到底有没有它

        for idx, op in enumerate(parsed):
            print('\n--- 工序 %s %s ---' % (op['no'], op['name']))
            future_text = '\n'.join(x['line'] for x in parsed[idx + 1:])
            state_before = (states[-1]['state'] if states
                            else blank_state_dict(blank_info))
            reason = ops_audit.unsupported_reason(op['text'])
            if reason:
                # A 方案：本序落在动作词表之外，模型一次都不调。交给它只会
                # 换来一条「近似的」turn_outer——键槽被整段车小，重演的结果
                # 从「超出范围」变成「差 13 万 mm3 的错答案」，更难发现。
                # 这里登记成空动作工序，实体不动，把决定权交给最终判定。
                print('  超出动作词表：%s' % reason)
                op_obj = {'no': op['no'], 'name': op['name'],
                          'kind': 'neutral', 'actions': [],
                          'unsupported': True,
                          'unsupported_reason': reason}
                op_flags[op['no']] = (
                    '【超出动作词表：本序**没有执行**，当前实体里不包含'
                    '本序特征（%s）；后续工序不要试图补它】' % op['name'])
                states.append({'no': op['no'], 'state': state_before})
                with open(os.path.join(step_dir, 'op_%s.state.json' % op['no']),
                          'w', encoding='utf-8', newline='\n') as fh:
                    json.dump({'no': op['no'], 'unsupported': True,
                               'reason': reason, 'state': state_before},
                              fh, ensure_ascii=False, indent=2)
                with open(os.path.join(step_dir, 'op_%s.json' % op['no']),
                          'w', encoding='utf-8', newline='\n') as fh:
                    json.dump(op_obj, fh, ensure_ascii=False, indent=2)
                unsupported_ops.append(op['no'])
                prefix.append(op_obj)
                continue
            step_task = build_step_task(
                folder, src_text, op, prefix, state_text,
                format_segments(state_before, future_text, op['text']),
                rules_text, schema_text, op_flags,
                build_dimension_facts(op['text'], src_text, state_before),
                templates=args.templates, use_hint=not args.no_hint)
            last_data, last_text, feedback = None, None, ''
            last_dry = None
            accepted = None
            best_try = None          # 本序最好一版的“静态错误+试跑失败”数
            best_payload = None
            no_improve = 0
            rounds = max(1, args.repair + 1)
            step_tools = tool_list + make_entity_tools(state_before)
            for n in range(1, rounds + 1):
                if n == 1:
                    ag = make_agent(step_tools, args.max_steps or 8)
                    result = ag.run(step_task)
                else:
                    ag = make_agent(step_tools, args.max_steps or 8)
                    result = ag.run(build_step_repair_task(
                        step_task, last_data or {}, feedback, n - 1))
                text = (result if isinstance(result, str)
                        else json.dumps(result, ensure_ascii=False))
                rpath = os.path.join(
                    step_dir, 'op_%s.raw.attempt%d.txt' % (op['no'], n))
                with open(rpath, 'w', encoding='utf-8') as fh:
                    fh.write(text)
                try:
                    op_obj, new_assumps = normalize_step_output(text, op)
                except Exception as exc:
                    feedback = ('本序输出无法解析为单序 JSON：%s\n'
                                '只输出 {"kind", "actions", "assumptions"}。'
                                % exc)
                    last_data, last_text = {}, text
                    print('  第 %d 轮：%s' % (n, feedback))
                    continue

                if args.fill_chain:
                    op_obj, fill_notes = fill_chain_actions(
                        op_obj, op['text'], src_text, state_before or {})
                    for _n in fill_notes:
                        print('  ' + _n)

                candidate = prefix + [op_obj]
                all_assumps = assumptions + new_assumps
                static = check_prefix(candidate, all_assumps)
                state_before = (states[-1]['state'] if states
                                else blank_state_dict(blank_info))
                static += check_clamped_end(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_future_diameter_preserved(
                    future_text, op_obj.get('actions'), state_before or {})
                static += check_turn_target(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_chamfer_edge(
                    op_obj.get('actions'), state_before or {})
                static += check_other_face(
                    op['text'], op_obj.get('actions'), prefix)
                static += check_guaranteed_length(
                    op['text'], op_obj.get('actions'))
                static += check_hex_end_taper(
                    op['text'], op_obj.get('actions'), src_text)
                static += check_taper_thread_end(
                    op['text'], op_obj.get('actions'))
                static += check_eccentric_attachments(
                    op['text'], op_obj.get('actions'))
                static += check_eccentric_length(
                    op['text'], op_obj.get('actions'))
                static += check_eccentric_ring(
                    op['text'], op_obj.get('actions'))
                static += check_tap_hole(
                    op['text'], op_obj.get('actions'))
                static += check_segment_chamfers(
                    op['text'], src_text, op.get('name'),
                    op_obj.get('actions'), state_before or {})
                static += check_boss_creation(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_empty_turn_lie(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_boss_face_side(
                    op['text'], op_obj.get('actions'), state_before or {},
                    src_text, op.get('name'))
                static += check_boss_face_end(
                    op['text'], op_obj.get('actions'), state_before or {},
                    src_text, future_text, op.get('name'))
                static += check_boss_cut_order(
                    op['text'], op_obj.get('actions'), state_before or {},
                    src_text, op.get('name'))
                static += check_flats_present(
                    op['text'], op_obj.get('actions'))
                static += check_radial_holes(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_taper_turn_overlap(
                    op['text'], op_obj.get('actions'))
                static += check_chamfer_before_future_face(
                    op['text'], future_text, op_obj.get('actions'))
                static += check_chamfer_last_on_face(
                    op['text'], op_obj.get('actions'))
                static += check_keyway_span(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_undercut_reuse(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_noop_note_flag(op_obj.get('actions'))
                static += check_groove_cut_early(
                    op['text'], future_text, op_obj.get('actions'))
                static += check_removal_has_actions(
                    op.get('name'), op_obj.get('kind'),
                    op_obj.get('actions'))
                static += check_neutral_process_ops(
                    op.get('name'), op_obj.get('kind'),
                    op_obj.get('actions'))
                static += check_grind_must_act(
                    op['text'], op.get('name'), op_obj.get('kind'),
                    op_obj.get('actions'), state_before or {})
                static += check_groove_cone_ends(
                    op['text'], op_obj.get('actions'))
                static += check_named_cone_present(
                    op['text'], op_obj.get('actions'))
                static += check_taper_big_end_shoulder(
                    op['text'], op_obj.get('actions'))
                static += check_taper_ratio(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_taper_big_end_adjacent(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_arc_is_fillet(
                    op['text'], op_obj.get('actions'))
                static += check_rechamfer_after_resize(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_hex_flats_as_dia(
                    future_text, op_obj.get('actions'))
                static += check_named_feature_width(
                    op['text'], op_obj.get('actions'))
                static += check_side_segment_lengths(
                    op['text'], op_obj.get('actions'), state_before or {})
                static += check_hex_stock_enough(
                    op_obj.get('actions'), state_before or {})
                static += check_fillet_shoulder(op_obj.get('actions'))
                static += check_fillet_side(
                    op_obj.get('actions'), state_before or {})
                static += check_fillet_root_material(
                    op_obj.get('actions'), state_before or {})
                static += check_offset_units(
                    op_obj.get('actions'), state_before or {})
                static += check_below_nominal_dia(
                    src_text, op_obj.get('actions'), state_before or {},
                    op['text'])
                static += check_grind_face_amount(
                    op['text'], op.get('name'), op_obj.get('actions'),
                    state_before or {})
                static += check_grind_turn_allowance(
                    op['text'], op.get('name'), op_obj.get('actions'),
                    state_before or {})
                static += check_grind_taper_span(
                    op['text'], op.get('name'), op_obj.get('actions'),
                    state_before or {})
                static += check_grind_segment_span(
                    op['text'], op.get('name'), op_obj.get('actions'),
                    state_before or {})
                dry = run_partial(candidate, all_assumps, op['no'])
                last_dry = dry
                if dry is not None and dry.get('failed_count') == 0:
                    state_after = (dry.get('final') or {}).get('state')
                    static += check_total_length(
                        op['text'], op_obj.get('actions'), state_after)
                    static += check_named_segment_length(
                        op['text'], state_after, state_before)
                    static += check_named_segment_offset(
                        op['text'], state_after)
                    static += check_future_named_segment(
                        future_text, state_after)
                    static += check_future_head_length(
                        future_text, state_after)
                    static += check_residual_blank_ring(
                        state_before, state_after, op_obj.get('actions'),
                        stock_dia=_stock_diameter(blank_info))
                    static += check_relief_groove_shoulder(
                        op['text'], state_before, state_after)
                    static += check_taper_flat(op['text'], state_after)
                    static += check_face_dimension(
                        op['text'], op_obj.get('actions'), state_after)
                    static += check_grind_chamfer(
                        op['text'], src_text, op_obj.get('actions'),
                        state_after)
                    static += check_groove_position(
                        op['text'], src_text, state_after)
                    static += check_chamfer_coverage(
                        op['text'], op_obj.get('actions'), state_after)
                apath = os.path.join(
                    step_dir, 'op_%s.attempt%d.json' % (op['no'], n))
                with open(apath, 'w', encoding='utf-8', newline='\n') as fh:
                    json.dump({'kind': op_obj.get('kind'),
                               'actions': op_obj.get('actions'),
                               'assumptions': new_assumps},
                              fh, ensure_ascii=False, indent=2)

                if not static and dry is not None \
                        and dry.get('failed_count') == 0:
                    accepted = (op_obj, new_assumps, dry)
                    last_data, last_text = op_obj, text
                    print('  第 %d 轮：通过（总长 %s，圆柱 %d 条）'
                          % (n, _fmt((dry.get('final', {}).get('state') or {})
                                     .get('length')),
                             len((dry.get('final', {}).get('state') or {})
                                 .get('cylinders') or [])))
                    break

                # 连续两轮没有变好就停：模型常在两版之间来回（改一处坏
                # 一处），把 11 轮跑满既慢又不会更好。保留最好的一版。
                score_now = len(static) + (dry.get('failed_count', 0)
                                           if dry is not None else 10 ** 6)
                if best_try is None or score_now < best_try:
                    best_try = score_now
                    best_payload = (op_obj, new_assumps, dry, text)
                    no_improve = 0
                else:
                    no_improve += 1
                if no_improve >= 2:
                    print('  连续两轮没有变好（%d 条），停止重试' % score_now)
                    if best_payload is not None:
                        last_data = {'kind': best_payload[0].get('kind'),
                                     'actions': best_payload[0].get('actions'),
                                     'assumptions': best_payload[1]}
                        last_text = best_payload[3]
                        last_dry = best_payload[2]
                    break

                parts = []
                if static:
                    parts.append('静态校验错误（必须修正）：\n'
                                 + '\n'.join('- ' + e for e in static))
                if dry is not None:
                    parts.append(format_dryrun_feedback(dry))
                else:
                    parts.append('本序前缀试跑未能生成 dryrun.json；'
                                 '先检查 schema/字段，再检查坐标。')
                feedback = '\n\n'.join(parts)
                last_data = {'kind': op_obj.get('kind'),
                             'actions': op_obj.get('actions'),
                             'assumptions': new_assumps}
                last_text = text
                print('  第 %d 轮：静态 %d 错，试跑失败 %s'
                      % (n, len(static),
                         '?' if dry is None else dry.get('failed_count')))

            if accepted is None:
                failed_ops.append(op['no'])
                print('  工序 %s 未收敛；保留最后一版，交给最终全量检查' % op['no'])
                if last_data is None:
                    op_obj = {'no': op['no'], 'name': op['name'],
                              'kind': None, 'actions': []}
                    new_assumps = []
                else:
                    op_obj = {'no': op['no'], 'name': op['name'],
                              'kind': last_data.get('kind'),
                              'actions': last_data.get('actions') or []}
                    new_assumps = last_data.get('assumptions') or []
                assumptions.extend(new_assumps)
                # run51：工序 4 四轮都没收敛，harness 仍把这一版放进 prefix，
                # 但 states 不推进——下一序的提示词一边列着工序 4 的动作，一边
                # 给的是工序 3 的实体，模型按错误实体乱车，整条链报废。
                # 最后一版若能执行（试跑 0 失败），就按它推进实体并标明「未收敛
                # 但已执行」；不能执行就明确告诉下一序实体里没有这一序。
                if last_dry is not None and last_dry.get('failed_count') == 0:
                    state_text = format_dry_state(last_dry)
                    states.append({
                        'no': op['no'],
                        'state': (last_dry.get('final') or {}).get('state')})
                    with open(os.path.join(
                            step_dir, 'op_%s.state.json' % op['no']),
                            'w', encoding='utf-8', newline='\n') as fh:
                        json.dump({'no': op['no'], 'unconverged': True,
                                   'state': (last_dry.get('final') or {})
                                   .get('state')},
                                  fh, ensure_ascii=False, indent=2)
                    op_flags[op['no']] = (
                        '【未收敛：没通过检查，但动作已执行；当前实体已包含'
                        '本序结果，不要按「理想结果」推坐标】')
                    print('  未收敛但可执行：按最后一版推进实体状态')
                else:
                    op_flags[op['no']] = (
                        '【未收敛且**没有执行**：当前实体里不包含本序动作，'
                        '不要按这一行推坐标】')
                    print('  未收敛且不可执行：实体状态停在本序之前')
            else:
                op_obj, new_assumps, dry = accepted
                assumptions.extend(new_assumps)
                state_text = format_dry_state(dry)
                states.append({'no': op['no'],
                               'state': (dry.get('final') or {}).get('state')})
                with open(os.path.join(step_dir, 'op_%s.state.json' % op['no']),
                          'w', encoding='utf-8', newline='\n') as fh:
                    json.dump({'no': op['no'],
                               'state': (dry.get('final') or {}).get('state')},
                              fh, ensure_ascii=False, indent=2)
            prefix.append(op_obj)
            with open(os.path.join(step_dir, 'op_%s.json' % op['no']),
                      'w', encoding='utf-8', newline='\n') as fh:
                json.dump(op_obj, fh, ensure_ascii=False, indent=2)

        obj = fill_envelope({'assumptions': assumptions, 'ops': prefix})
        with open(os.path.join(step_dir, 'assembled.json'), 'w',
                  encoding='utf-8', newline='\n') as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        print('\n=== 逐序生成结束 ===')
        print('  工序 %d，失败未收敛 %d%s'
              % (len(prefix), len(failed_ops),
                 ('：' + ', '.join(failed_ops)) if failed_ops else ''))
        if unsupported_ops:
            print('  超出动作词表（未生成动作，判 out_of_scope）：%s'
                  % ', '.join(unsupported_ops))
        print('  组装：%s'
              % os.path.relpath(os.path.join(step_dir, 'assembled.json'), ROOT))
        return json.dumps(obj, ensure_ascii=False)

    if args.stepwise:
        answer = run_stepwise()
    elif args.answer:
        print('=== 离线答案：%s ===' % os.path.relpath(args.answer, ROOT))
        answer = read_text(args.answer)
    else:
        max_steps = args.max_steps or (24 if stage == 'ops' else 14)
        agent = make_agent(tool_list, max_steps)

        print('=== 运行 agent：%s / %s / blind=%s ===' % (folder, stage, blind))
        result = agent.run(task)
        answer = (result if isinstance(result, str)
                  else json.dumps(result, ensure_ascii=False))

    attempt = 0
    audit_used = 0
    current_text = answer
    obj = None
    final_dry = None
    final_schema_errors, final_extra_errors, final_notes = [], [], []
    final_rebuilt = None
    # 修表可能越修越差（模型会把整份计划重写、拆出 3b 这种工序），记下静态
    # 错误最少的一版，最后回退到它，别无条件采用最后一版。
    best = None
    attempt_path = None

    while True:
        attempt += 1
        final_dry = None
        try:
            obj = fill_envelope(extract_json(current_text))
        except Exception as exc:
            print('\n=== 第 %d 轮 ===' % attempt)
            print('  回复无法解析为 JSON：%s' % exc)
            if stage == 'ops' and attempt <= args.repair and not args.answer:
                current_text = repair_next(
                    {}, '上一轮回复无法解析为 JSON：%s\n'
                        '请只输出一个完整 JSON 对象。' % exc, attempt)
                continue
            return 1

        _moved_ch = fix_chamfer_order(obj)
        if _moved_ch:
            print('  倒角顺序：%d 条端面倒角移到最后一次 face_end 之后'
                  % _moved_ch)
        _dropped_ch = fix_shoulder_chamfers(obj, src_text)
        if _dropped_ch:
            print('  肩部倒角：删除 %d 条写错位置的 φ34 段倒角' % _dropped_ch)
        schema_errors, extra_errors, notes, rebuilt = check_obj(obj)
        attempt_path = write_attempt(current_text, obj, attempt)
        with open(out_path, 'w', encoding='utf-8') as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        with open(raw_path, 'w', encoding='utf-8') as fh:
            fh.write(current_text)

        final_schema_errors = schema_errors
        final_extra_errors = extra_errors
        final_notes = notes
        final_rebuilt = rebuilt

        n_err = len(schema_errors) + len(extra_errors)
        if best is None:
            # 先占一个位置：这一版可能连试跑都过不了，真正的好坏等试跑
            # 出来再按 score=(试跑失败数, 静态错误数) 比。
            best = {'n_err': n_err, 'score': (10 ** 6, n_err), 'obj': obj,
                    'text': current_text, 'path': attempt_path,
                    'attempt': attempt, 'schema': list(schema_errors),
                    'extra': list(extra_errors), 'notes': list(notes),
                    'rebuilt': rebuilt}

        print('\n=== 第 %d 轮结果 ===' % attempt)
        print('  工序数：%d（原文 %d 行）'
              % (len(obj.get('ops', [])), len(src_lines)))
        print('  schema 错误：%d' % len(schema_errors))
        for e in schema_errors:
            print('    ' + e)
        print('  契约错误：%d' % len(extra_errors))
        for e in extra_errors:
            print('    ' + e)
        for n in notes:
            print('  ' + n)
        print('  本轮 JSON：%s' % os.path.relpath(attempt_path, ROOT))

        all_static = schema_errors + extra_errors
        if all_static:
            if stage == 'ops' and attempt <= args.repair and not args.answer:
                feedback = ('静态校验错误（必须修正）：\n'
                            + '\n'.join('- ' + e for e in all_static)
                            + '\n请修正后输出完整的 operations JSON。')
                current_text = repair_next(obj, feedback, attempt)
                continue
            break

        if stage == 'ops':
            final_dry = run_dryrun(folder, attempt_path, out_dir)
            if final_dry is None:
                break
            # 修表后也回填：整链重写会丢掉逐序阶段的坐标回填（run70 工序 11
            # 从 24.5..66.5 退回 22.5..64.5）。这里用试跑得到的逐序状态，
            # 对本版表再回填一次，重写文件后重新试跑（最多两次，状态会随
            # 链移动而变化）。
            if args.fill_chain and not args.answer:
                for _it in range(2):
                    states = [x.get('state') for x in (final_dry.get('ops') or [])]
                    text_ops = parse_text_ops(src_text)
                    changed = False
                    for i, _op in enumerate(obj.get('ops') or []):
                        before = (states[i - 1] if i > 0
                                  else (states[0] if states else {}))
                        _t = text_ops[i]['text'] if i < len(text_ops) else ''
                        newop, _notes = fill_chain_actions(
                            _op, _t, src_text, before or {})
                        if newop.get('actions') != (_op.get('actions') or []):
                            _op['actions'] = newop.get('actions')
                            changed = True
                    if not changed:
                        break
                    with open(attempt_path, 'w', encoding='utf-8',
                              newline='\n') as fh:
                        json.dump(obj, fh, ensure_ascii=False, indent=2)
                    d2 = run_dryrun(folder, attempt_path, out_dir)
                    if d2 is None:
                        break
                    final_dry = d2
                    print('  回填后重新试跑：失败 %d 条'
                          % final_dry.get('failed_count', 0))
            # 逐序检查在整链修表里只**计数**、不写进反馈：试过把整串错误
            # 塞给模型（活塞杆 run12-run15），它每次整份重写、把本来对的
            # 工序改坏，四次全是新错法。逐序生成阶段每条都过这套检查，
            # 组装件原样就是逐序结果；整链修表只该修「试跑失败」的动作。
            # 例外：逐序**没收敛**的那几序，它们的检查错误在修表里没人管
            # （连杆螺钉 run14 工序 13 的磨削跨度、run15/16 工序 11 的段长
            # 都是这样漏到末态），所以只把这几序的错误回给模型。
            op_static = per_op_static_errors(obj, final_dry, src_text)
            unconv = [e for e in op_static
                      if any(e.startswith('工序 %s：' % no)
                             for no in step_failed_ops)]
            score = (len(op_static) + int(final_dry['failed_count']), n_err)
            # 一版没有变好就停：模型修一处会顺手把别的工序重写坏（活塞杆
            # run16 修工序 15/17 的空刀，把工序 20/24 的锥面大小端又写反
            # 了），接着从这一版往下修只会越走越偏。
            if best['attempt'] != attempt and score >= best['score']:
                print('  本轮没有变好（%d 条），停止修表，回退到第 %d 轮'
                      % (score[0], best['attempt']))
                break
            if score < best['score']:
                best = {'n_err': n_err, 'score': score, 'obj': obj,
                        'text': current_text, 'path': attempt_path,
                        'attempt': attempt, 'schema': list(schema_errors),
                        'extra': list(extra_errors), 'notes': list(notes),
                        'rebuilt': rebuilt}
            need_dry_fix = final_dry['failed_count'] > 0
            if not need_dry_fix and not unconv and not op_static:
                break
            if need_dry_fix and attempt <= args.repair and not args.answer:
                feedback = format_dryrun_feedback(final_dry)
                if unconv:
                    feedback += ('\n\n逐序未收敛工序的静态检查错误（必须修正；'
                                 '只改这些工序，其他工序保持原样）：\n'
                                 + '\n'.join('- ' + e for e in unconv))
                current_text = repair_next(obj, feedback, attempt)
                continue
            # 链级审计-修复：试跑已通过，但逐序检查（期望来自规程文本、
            # 实测来自当前实体）还有差异；只把这些工序回给模型，避免整份
            # 重写把对的工序改坏。
            if (op_static and audit_used < args.audit_repair
                    and not args.answer):
                audit_used += 1
                print('  链级审计：%d 条差异，第 %d 轮修复'
                      % (len(op_static), audit_used))
                feedback = ('逐序审计（期望来自规程文本与尺寸链，实测来自当前实体；'
                            '只修改下面列出的工序，其他工序保持原样）：\n'
                            + '\n'.join('- ' + e for e in op_static))
                current_text = repair_next(obj, feedback, attempt)
                continue
            break
        break

    # 修表越修越差时回退到最好的一版（stepwise 的组装件是第 1 轮，自然参与
    # 比较）：先比「试跑失败数 + 逐序检查错误数」，再比静态错误数。回退后按
    # 回退的那一版重新试跑，试跑报告与写出文件一致。
    if best is not None and best['attempt'] != attempt:
        print('\n=== 回退到最好的一版 ===')
        print('  第 %d 轮：试跑失败 %s 条、静态错误 %d 条；最后一轮（第 %d 轮）'
              '静态错误 %d 条；改用第 %d 轮的 JSON'
              % (best['attempt'],
                 '?' if best['score'][0] >= 10 ** 6 else best['score'][0],
                 best['n_err'], attempt,
                 len(final_schema_errors) + len(final_extra_errors),
                 best['attempt']))
        obj = best['obj']
        with open(out_path, 'w', encoding='utf-8') as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        with open(raw_path, 'w', encoding='utf-8') as fh:
            fh.write(best['text'])
        final_schema_errors = best['schema']
        final_extra_errors = best['extra']
        final_notes = best['notes']
        final_rebuilt = best['rebuilt']
        if stage == 'ops':
            final_dry = run_dryrun(folder, best['path'], out_dir)

    print('\n=== 工具调用轨迹 ===')
    for call in TOOL_CALLS:
        print('  ' + call)
    print('\n=== 最终结果 ===')
    print('  模式：%s（blind=%s）' % (stage, blind))
    print('  尝试轮数：%d（修表上限 %d 轮）' % (attempt, args.repair))
    print('  schema 错误：%d' % len(final_schema_errors))
    for e in final_schema_errors:
        print('    ' + e)
    print('  契约错误：%d' % len(final_extra_errors))
    for e in final_extra_errors:
        print('    ' + e)
    for n in final_notes:
        print('  ' + n)
    if (stage != 'ops' and final_extra_errors
            and final_extra_errors[0] == 'B 原文还原不一致'):
        print_byte_diff(final_rebuilt, src_lines)
    print('  写出：%s' % os.path.relpath(out_path, ROOT))
    print('  原始回复：%s' % os.path.relpath(raw_path, ROOT))

    if stage == 'ops':
        if final_dry is None:
            print('  试跑：未能生成 dryrun.json')
        else:
            print('  试跑：失败 %d 条，跳过 %d 条'
                  % (final_dry['failed_count'], final_dry['skipped_count']))
            for r in final_dry['actions']:
                if r.get('status') == 'error':
                    print('    工序 %s 第 %s 条 %s：%s'
                          % (r['op_no'], r['action_index'],
                             r['action'].get('type'), r.get('error')))
            print('  试跑报告：%s'
                  % os.path.relpath(
                      os.path.join(out_dir, 'dryrun', 'dryrun.json'), ROOT))

    replay_errors = []
    if args.replay:
        if stage != 'ops':
            replay_errors.append('--replay 只能与 --ops 一起用')
        else:
            replay_dir = os.path.join(out_dir, 'replay')
            # --keep-going 保证失败处也能留下中间 STEP 供查看，
            # --strict 让几何不一致仍以非零退出（不能因为「跑完了」就算通过）。
            cmd = [FREECAD_PY, os.path.join(SRC, 'replay.py'), folder,
                   '--ops', out_path, '--out', replay_dir,
                   '--apply-all', '--keep-going', '--strict', '--no-plan']
            print('\n=== 重演（含成品比对）===')
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding='utf-8', errors='replace')
            print(proc.stdout.strip())
            if proc.returncode != 0:
                print(proc.stderr.strip()[-2000:])
                replay_errors.append('replay 退出码 %d' % proc.returncode)

    ok = (not final_schema_errors and not final_extra_errors
          and not replay_errors)
    if stage == 'ops':
        ok = ok and final_dry is not None and final_dry['failed_count'] == 0
    return 0 if ok else 1




def _ratio_taper_span(op_text, src_text, state):
    """1:20 锥度：锥段长 L、小端 φS、φ大 段自距X端面 N 起、余量 A。

    活塞杆工序 11「1:20 的锥度（锥段长 60，位于 φ50 段与右端螺纹之间，
    φ50 端接 φ50 段，小端 φ47）+ 自距右端面 125 起」→ 大端 125 处 φ50+A、
    小端 65 处 φ47+A。磨序只写「1:20 锥度，留磨量 X」，参数从原文取。
    返回 (dia_big, dia_small, z_ref, from, to) 或 None。
    """
    body = op_text or ''
    if not re.search(r'1\s*[:：]\s*\d+', body):
        return None
    zmin, zmax = (state or {}).get('z_min'), (state or {}).get('z_max')
    if zmin is None:
        return None
    m_len = (re.search(r'锥段长\s*(\d+(?:\.\d+)?)', body)
             or re.search(r'锥段长\s*(\d+(?:\.\d+)?)', src_text or ''))
    m_small = (re.search(r'小端\s*φ\s*(\d+(?:\.\d+)?)', body)
               or re.search(r'小端\s*φ\s*(\d+(?:\.\d+)?)', src_text or ''))
    m_from = re.search(r'自距(左|右)端面\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*处起',
                       src_text or '')
    if not (m_len and m_small and m_from):
        return None
    length = float(m_len.group(1))
    small = float(m_small.group(1))
    n = float(m_from.group(2))
    # 1:20 的定义本身就是大端 = 小端 + 锥段长/20，不要再去原文里抓 φ 值
    # （会抓到「棒料 φ80mm × 760mm」这种毛坯行）。
    big = small + length / float(re.search(r'1\s*[:：]\s*(\d+)', body).group(1))
    allow = 0.0
    m_allow = re.search(r'加工余量\s*(\d+(?:\.\d+)?)', body)
    m_grind = re.search(r'留(?:精磨)?(?:磨量|余量)\s*(\d+(?:\.\d+)?)'
                        r'(?:\s*~\s*(\d+(?:\.\d+)?))?', body)
    if m_allow:
        allow = float(m_allow.group(1))
    elif m_grind:
        # 「留精磨余量 0.04 ~ 0.05」取上界，与参照链一致
        allow = float(m_grind.group(2) or m_grind.group(1))
    big += allow
    small += allow
    left = m_from.group(1) == '左'
    base = float(zmin) if left else float(zmax)
    sign = 1.0 if left else -1.0
    # 大端在距端面 N 处，小端在 N-L 处
    frm = round(sign * n, 3)
    to = round(sign * (n - length), 3)
    return (round(big, 3), round(small, 3),
            'left_face' if left else 'right_face', frm, to)


def _thread_groove_span(op_text, src_text, state):
    """螺纹根部切槽：切槽 W × φD，位置 = 该端螺纹长 L 起、向内 W。

    活塞杆工序 16「车右端螺纹 M39×2-6g，切槽 5mm × φ36mm」+ 工序 11 的
    「右端 M39...长 60」→ right_face -65..-60。返回 (dia, z_ref, from, to)。
    """
    body = op_text or ''
    m_g = re.search(r'切槽\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*[×x]\s*'
                    r'φ\s*(\d+(?:\.\d+)?)', body)
    if not m_g:
        return None
    m_side = re.search(r'车(左|右)端螺纹', body)
    zmin, zmax = (state or {}).get('z_min'), (state or {}).get('z_max')
    if not m_side or zmin is None:
        return None
    side = m_side.group(1)
    m_l = None
    for m in re.finditer(r'(左|右)端[^。；;]{0,30}?M\d+[^。；;]{0,12}?'
                         r'长\s*(\d+(?:\.\d+)?)', src_text or ''):
        if m.group(1) == side:
            m_l = m
            break
    if not m_l:
        return None
    width = float(m_g.group(1))
    dia = float(m_g.group(2))
    thread_len = float(m_l.group(2))
    left = side == '左'
    sign = 1.0 if left else -1.0
    frm = round(sign * thread_len, 3)
    to = round(sign * (thread_len + width), 3)
    return (dia, 'left_face' if left else 'right_face', frm, to)


def _keyway_specs(op_text, state):
    """键槽：宽度 + 每段（直径、长度、深度、居中/两端各留），段位置取当前实体。

    输出轴工序 10「铣 18 键槽两处：φ54.4 段键槽长 73、深 6.9、沿该段居中；
    φ80 段键槽长 67、深 7.0、两端各留 5.5」→ φ80 段 257..335 → 262.5..329.5。
    返回 [(dia, width, depth, abs_lo, abs_hi)]。
    """
    body = op_text or ''
    if '键槽' not in body:
        return []
    m_w = re.search(r'铣\s*(\d+(?:\.\d+)?)\s*(?:\([^)]*\))?\s*mm\s*键槽', body)
    zmin = (state or {}).get('z_min')
    if not m_w or zmin is None:
        return []
    width = float(m_w.group(1))
    specs = []
    pat = (r'φ\s*(\d+(?:\.\d+)?)\s*段键槽长\s*(\d+(?:\.\d+)?)\s*mm'
           r'[、，,]\s*深\s*(\d+(?:\.\d+)?)\s*mm[、，,]?\s*([^；;。]*)')
    for m in re.finditer(pat, body):
        dia, length, depth = float(m.group(1)), float(m.group(2)), float(m.group(3))
        tail = m.group(4)
        seg = None
        for c in (state or {}).get('cylinders') or []:
            try:
                cd, a, b = float(c['dia']), float(c['from']), float(c['to'])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(cd - dia) <= 0.3:
                seg = (a, b)
                break
        if seg is None:
            continue
        if '居中' in tail:
            lo = seg[0] + (seg[1] - seg[0] - length) / 2.0
            hi = lo + length
        else:
            m_k = re.search(r'各留\s*(\d+(?:\.\d+)?)', tail)
            if m_k:
                lo = seg[0] + float(m_k.group(1))
                hi = seg[1] - float(m_k.group(1))
            else:
                lo, hi = seg[0], seg[0] + length
        specs.append((dia, width, depth, round(lo, 3), round(hi, 3)))
    return specs


def _hex_span(op_text, src_text, state):
    """六方：对边宽 + 段长 + 起点（起点常在另一序的原文里）。

    活塞杆工序 22「铣六方至图样尺寸 41mm × 41mm，六方段长 68mm」+ 工序 12
    「六方段自距左端面 117mm 处起」→ 117..185。返回
    (across_flats, z_ref, from, to) 或 None。
    """
    if '六方' not in (op_text or ''):
        return None
    m_w = re.search(r'铣六方[^。；;]{0,16}?(\d+(?:\.\d+)?)\s*(?:mm)?\s*'
                    r'[×xX]\s*(\d+(?:\.\d+)?)', op_text or '')
    if not m_w:
        m_w = re.search(r'铣六方[^。；;]{0,16}?(\d+(?:\.\d+)?)', op_text or '')
    m_l = re.search(r'六方段长\s*(\d+(?:\.\d+)?)', src_text or op_text or '')
    m_s = re.search(r'六方段自距(左|右)端面\s*(\d+(?:\.\d+)?)',
                    src_text or '')
    zmin, zmax = (state or {}).get('z_min'), (state or {}).get('z_max')
    if not (m_w and m_l and m_s) or zmin is None:
        return None
    w = float(m_w.group(1))
    length = float(m_l.group(1))
    start = float(m_s.group(2))
    left = m_s.group(1) == '左'
    base = float(zmin) if left else float(zmax)
    sign = 1.0 if left else -1.0
    return (w, 'left_face' if left else 'right_face',
            round(start, 3), round(start + length, 3))


def _taper_span(op_text, state):
    """锥段：锥面长 + 直径对（大端/小端，或 A→B）+ 锚点（平头/自由端）。

    返回 (dia_inner, dia_outer, z_ref, from, to) 或 None；dia_inner 是
    靠材料内侧的一端，dia_outer 靠端面的一端。
    """
    body = op_text or ''
    m_len = re.search(r'锥(?:面|段)长\s*(\d+(?:\.\d+)?)', body)
    if not m_len:
        return None
    length = float(m_len.group(1))
    zmin, zmax = (state or {}).get('z_min'), (state or {}).get('z_max')
    if zmin is None:
        return None
    d_big = re.search(r'大端\s*φ\s*(\d+(?:\.\d+)?)', body)
    d_small = re.search(r'小端\s*φ\s*(\d+(?:\.\d+)?)', body)
    m_tip = (re.search(r'小头\s*φ\s*(\d+(?:\.\d+)?)', body)
             or re.search(r'φ\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*平头', body))
    m_flat = re.search(r'平头长\s*(\d+(?:\.\d+)?)', body)
    off = float(m_flat.group(1)) if m_flat else 0.0
    # 锚点：先按「夹 φD」找自由端；找不到就用「端面处直径 ≈ 小端/小头」认
    end = _clamp_free_end(op_text, state)
    if end is None and (d_small or m_tip):
        target = float((d_small or m_tip).group(1))
        for side, zz in (('left', float(zmin)), ('right', float(zmax))):
            near = _dia_at(state, zz - 0.5 if side == 'left' else zz + 0.5)
            if near is not None and abs(near - target) <= 1.0:
                end = side
                break
    if end is None:
        return None
    sign = 1.0 if end == 'left' else -1.0
    base = float(zmin) if end == 'left' else float(zmax)
    inner = sign * (off + length)   # 靠材料内侧的一端（z_ref 偏移）
    outer = sign * off              # 靠端面的一端
    if d_big and d_small:
        d_in, d_out = float(d_big.group(1)), float(d_small.group(1))
    elif m_tip:
        # 端面侧直径已知（小头），内侧直径取原文「外圆至 φD」或实体内侧
        d_out = float(m_tip.group(1))
        m_inner = re.search(r'外圆至\s*φ\s*(\d+(?:\.\d+)?)', body)
        if m_inner:
            d_in = float(m_inner.group(1))
        else:
            d_in = _dia_at(state, base + sign * (off + length + 0.5))
        if d_in is None:
            return None
    else:
        return None
    return (d_in, d_out,
            'left_face' if end == 'left' else 'right_face',
            round(inner, 3), round(outer, 3))


if __name__ == '__main__':
    sys.exit(main())

