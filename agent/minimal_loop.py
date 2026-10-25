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
- 缺值按 R1–R13 判：
  * 由原文几个数能推出的（槽底 = 孔径 + 2×拉深量、径向孔深 = (外径-内径)/2、
    槽位与孔位同轴）→ source="derived"，note 写推导式；
  * 规则/常规能补的（未注倒角 C1、油孔角向 +X、后续要求贯通的孔）→
    source="assumption" + assumption 引用，note 写依据；scope 见下；
  * 规则没覆盖、只能猜的（"见平即可"却要目标长度、无依据的轴向位置）→
    source="pending"，note 写缺什么；未知数值填 null（schema 允许），不要编占位值。
  * "见平即可"且句中无数：它不改变几何，可以省略该 action；若保留痕迹，
    source="pending" + target_length=null。不要写成 assumption。
- 倒角按端面逐缘检查：一个端面有外圆缘、内孔缘两条；文本写"倒角 / 并倒角 /
  未注倒角"时两端都要检查，不要只倒一端。缺 C 值按 C1 建，scope="visual"。
- 一个动作的 source 取它**最不确定**的来源：有 assumption → assumption；
  否则有 derived → derived；全是原文直给 → text。只要用了假设，动作上必须写
  assumption:"A#"，不能只写在 note 里。
- 提交前逐条机械自检：source 不是 pending 的动作，必填数值字段必须都是数字，
  不能为 null。null 只属于 pending。所以「见平即可」这类没有数值的动作，
  source 只能写 pending（或整条省略），不能写 text/derived/assumption。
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
  face_end      车端面   side(+Z/-Z), target_length
  drill         钻孔     dia, through=true；或 dia, z_ref, from, to
  bore          镗孔     同 drill
  groove_inner  内孔槽   dia(槽底), bore_dia, width, z_ref, center_offset
  chamfer_outer 外圆倒角 dia(外圆), c(倒角值), z_ref
  chamfer_inner 内孔倒角 dia(孔径), c, z_ref
  radial_hole   径向孔   dia, depth, z_ref, center_offset, angle_deg, start_dia

坐标约定：Z 为工件轴。z_ref = right_face 时偏移从当前右端面向材料内为负；
left_face 时从左端面向右为正。能写成端面相对坐标就不要写绝对 z——毛坯在
模型里居中，绝对坐标会随装夹变化。每一步的端面由重演引擎按当前实体算。

来源（source）：
  text       原文直接给了这个数；
  derived    由原文几个数推出（必须在 note 写推导式）；
  assumption 规则/常识补的（必须引用 assumptions 里的 id，并写 scope）；
  pending    缺值且不该猜，必须写 note 说明缺什么；重演跳过。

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
    args = ap.parse_args()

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
        print('\n--- 提示词 ---\n%s' % task)
        return 0

    if args.answer:
        print('=== 离线答案：%s ===' % os.path.relpath(args.answer, ROOT))
        answer = read_text(args.answer)
    else:
        api_key = (os.environ.get('DEEPSEEK_API_KEY')
                   or os.environ.get('ANTHROPIC_AUTH_TOKEN'))
        if not api_key:
            raise SystemExit('没有 API key：请设置 DEEPSEEK_API_KEY'
                             '（或沿用 ANTHROPIC_AUTH_TOKEN）')
        model = OpenAIServerModel(
            model_id=os.environ.get('AGENT_MODEL', 'deepseek-chat'),
            api_base=os.environ.get('AGENT_API_BASE', 'https://api.deepseek.com/v1'),
            api_key=api_key,
            max_tokens=8192,
        )
        agent = ToolCallingAgent(
            tools=tool_list,
            model=model,
            max_steps=args.max_steps or (24 if stage == 'ops' else 14),
            verbosity_level=1,
        )

        print('=== 运行 agent：%s / %s / blind=%s ===' % (folder, stage, blind))
        result = agent.run(task)
        answer = (result if isinstance(result, str)
                  else json.dumps(result, ensure_ascii=False))

    suffix = 'operations.json' if stage == 'ops' else 'process_plan.json'
    raw_path = os.path.join(out_dir, folder + '.raw.txt')
    out_path = os.path.join(out_dir, folder + '.' + suffix)
    with open(raw_path, 'w', encoding='utf-8') as fh:
        fh.write(answer)

    obj = extract_json(answer)

    # 信封字段属于登记信息，不由模型“解析”得到，运行时统一回填。
    raw_bytes = open(os.path.join(DATA, folder, '工艺规程.txt'), 'rb').read()
    obj['schema_version'] = '1.0'
    obj['part'] = folder
    obj['plan_sha1'] = hashlib.sha1(raw_bytes).hexdigest()
    if stage == 'ops':
        obj.setdefault('frame', {'unit': 'mm', 'axis': 'Z', 'z_positive': 'right'})
        if not obj.get('stock'):
            obj['stock'] = (blank_info or {}).get('part_file') or ''

    schema = load_json(schema_path)
    errors = validate(obj, schema)

    src_lines = read_text(os.path.join(DATA, folder, '工艺规程.txt')).splitlines()
    extra_errors, notes = [], []

    # 盲解析的硬断言：成品探针一次都不许出现。
    if blind and any(c.startswith('probe_finished_geometry') for c in TOOL_CALLS):
        extra_errors.append('盲解析模式调用了 probe_finished_geometry')

    if stage == 'ops':
        extra_errors.extend(ops_audit.check_structure(obj))
        plan_path = os.path.join(ROOT, 'exp', 'plans', folder, 'process_plan.json')
        if os.path.isfile(plan_path):
            plan = load_json(plan_path)
            extra_errors.extend(ops_audit.check_alignment(obj, plan))
            notes.append('已按 exp/plans/%s/process_plan.json 对齐 no/name/kind' % folder)
        else:
            notes.append('没有参照 process_plan，跳过对齐检查')
        extra_errors.extend(ops_audit.audit_text_sources(
            obj, read_text(os.path.join(DATA, folder, '工艺规程.txt'))))
    else:
        b_ok, rebuilt = plan_byte_check(obj, src_lines)
        if not b_ok:
            extra_errors.append('B 原文还原不一致')
        else:
            notes.append('B 原文还原一致')

    with open(out_path, 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)

    print('\n=== 工具调用轨迹 ===')
    for call in TOOL_CALLS:
        print('  ' + call)
    print('\n=== 结果 ===')
    print('  模式：%s（blind=%s）' % (stage, blind))
    print('  工序数：%d（原文 %d 行）' % (len(obj.get('ops', [])), len(src_lines)))
    print('  schema 错误：%d' % len(errors))
    for e in errors:
        print('    ' + e)
    print('  契约错误：%d' % len(extra_errors))
    for e in extra_errors:
        print('    ' + e)
    for n in notes:
        print('  ' + n)
    if stage != 'ops' and extra_errors and extra_errors[0] == 'B 原文还原不一致':
        print_byte_diff(rebuilt, src_lines)
    print('  写出：%s' % os.path.relpath(out_path, ROOT))
    print('  原始回复：%s' % os.path.relpath(raw_path, ROOT))

    if args.replay:
        if stage != 'ops':
            extra_errors.append('--replay 只能与 --ops 一起用')
        else:
            replay_dir = os.path.join(out_dir, 'replay')
            # --keep-going 保证失败处也能留下中间 STEP 供查看，
            # --strict 让几何不一致仍以非零退出（不能因为「跑完了」就算通过）。
            cmd = [FREECAD_PY, os.path.join(SRC, 'replay.py'), folder,
                   '--ops', out_path, '--out', replay_dir,
                   '--apply-all', '--keep-going', '--strict']
            print('\n=== 重演 ===')
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding='utf-8', errors='replace')
            print(proc.stdout.strip())
            if proc.returncode != 0:
                print(proc.stderr.strip()[-2000:])
                extra_errors.append('replay 退出码 %d' % proc.returncode)

    return 0 if (not errors and not extra_errors) else 1


if __name__ == '__main__':
    sys.exit(main())
