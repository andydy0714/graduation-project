# -*- coding: utf-8 -*-
"""最小闭环：读工艺规程 -> 调几何工具 -> 输出 process_plan JSON -> schema 校验。

    .venv\\Scripts\\python.exe agent\\minimal_loop.py 铜套

- agent 本体跑在 .venv（标准 Python + smolagents），不往 FreeCAD 里装包；
- 几何查询由 agent/geo_probe.py 在 FreeCAD 的 python.exe 子进程里完成；
- 提示词里只放规则（kb/）与契约（src/process_plan.schema.json），
  绝不放 exp/plans/ 或 data/README.md 里的答案。
"""
import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
KB = os.path.join(ROOT, 'kb')
OUT = os.path.join(ROOT, 'out', 'agent_demo')
SCHEMA_PATH = os.path.join(ROOT, 'src', 'process_plan.schema.json')
FREECAD_PY = os.environ.get('FREECAD_PY', r'D:\FreeCAD 1.1\bin\python.exe')

sys.path.insert(0, os.path.join(ROOT, 'src'))
from plan_schema import load as load_json, validate  # noqa: E402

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


@tool
def probe_finished_geometry(part: str) -> str:
    """查询指定工件成品 STEP 的实测几何：包围盒、全部圆柱面（轴向/直径/起止）
    与 Z 向端面位置。原文没给的尺寸必须调用本工具量取，不得猜。

    Args:
        part: 工件文件夹名，用 list_parts 返回的完整名字。
    """
    folder = part_folder(part)
    TOOL_CALLS.append('probe_finished_geometry(%s)' % folder)
    proc = subprocess.run(
        [FREECAD_PY, os.path.join(ROOT, 'agent', 'geo_probe.py'), folder],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    if proc.returncode != 0:
        return json.dumps({'error': (proc.stderr or proc.stdout).strip()[-2000:]},
                          ensure_ascii=False)
    return proc.stdout


# ---------------------------------------------------------------- 提示词

def build_task(part, schema_text, rules_text):
    return (
        '你是机加工工艺规程解析助手。工件：%s。\n\n'
        '步骤：\n'
        '1. 调用 read_process_text 读取该件工艺规程原文；\n'
        '2. 调用 probe_finished_geometry 查询成品实测几何；\n'
        '3. 输出一个符合下面 schema 的 process_plan JSON。\n\n'
        '硬性要求：\n'
        '- ops 的条数、顺序必须与原文逐行一致；\n'
        '- 原文每行的版式是「工序号 + 空格 + 工序名称 + 空格 + 工序内容」。'
        'no 只填工序号，name 只填工序名称，text 只填工序内容'
        '（从名称之后开始逐字照抄，**不含**行首编号与名称）；\n'
        '- part 与 plan_sha1 用 read_process_text 的返回值；\n'
        '- bodies 必须为空数组 []；\n'
        '- 原文直接给出的数值 source 写 "text"；原文没给、必须从成品量取的写 "geometry"，'
        'must_call_tool 为 true 并在 note 说明部位；两者都补不出写 "pending"；\n'
        '- tol 按 [下偏差, 上偏差] 顺序填写；\n'
        '- 不建模项只按规则填进 not_modeled，不要编造原文没有的数值；\n'
        '- 最终答案只给 JSON 字符串（不要 markdown 围栏、不要解释），交给 final_answer。\n\n'
        '解析规则：\n%s\n\n'
        'JSON Schema：\n%s'
    ) % (part, rules_text, schema_text)


# ---------------------------------------------------------------- 主流程

def extract_json(text):
    text = text.strip()
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    a, b = text.find('{'), text.rfind('}')
    if a < 0 or b < a:
        raise ValueError('回复里找不到 JSON 对象')
    return json.loads(text[a:b + 1])


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    part = sys.argv[1] if len(sys.argv) > 1 else '铜套'
    folder = part_folder(part)

    api_key = os.environ.get('DEEPSEEK_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')
    if not api_key:
        raise SystemExit('没有 API key：请设置 DEEPSEEK_API_KEY（或沿用 ANTHROPIC_AUTH_TOKEN）')
    model = OpenAIServerModel(
        model_id=os.environ.get('AGENT_MODEL', 'deepseek-chat'),
        api_base=os.environ.get('AGENT_API_BASE', 'https://api.deepseek.com/v1'),
        api_key=api_key,
        max_tokens=8192,
    )
    agent = ToolCallingAgent(
        tools=[list_parts, read_process_text, probe_finished_geometry],
        model=model,
        max_steps=14,
        verbosity_level=1,
    )

    schema_text = read_text(SCHEMA_PATH)
    rules_text = (read_text(os.path.join(KB, '解析规则.md')) + '\n\n'
                  + read_text(os.path.join(KB, '术语与省略写法.md')))
    task = build_task(folder, schema_text, rules_text)

    print('=== 运行 agent：%s ===' % folder)
    result = agent.run(task)
    answer = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    os.makedirs(OUT, exist_ok=True)
    raw_path = os.path.join(OUT, folder + '.raw.txt')
    with open(raw_path, 'w', encoding='utf-8') as fh:
        fh.write(answer)

    obj = extract_json(answer)

    # 信封字段属于登记信息，不由模型“解析”得到，运行时统一回填。
    raw = open(os.path.join(DATA, folder, '工艺规程.txt'), 'rb').read()
    obj['schema_version'] = '1.0'
    obj['part'] = folder
    obj['plan_sha1'] = hashlib.sha1(raw).hexdigest()

    schema = load_json(SCHEMA_PATH)
    errors = validate(obj, schema)

    out_path = os.path.join(OUT, folder + '.process_plan.json')
    with open(out_path, 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)

    n_ops = len(obj.get('ops', []))
    src_lines = read_text(os.path.join(DATA, folder, '工艺规程.txt')).splitlines()
    n_lines = len(src_lines)

    # B 项：按 src/write_plan.py 的版式逐行还原，必须与原文逐字节一致。
    rebuilt = []
    for o in obj.get('ops', []):
        name = o.get('name', '')
        rebuilt.append('%-4s' % o.get('no', '') + name
                       + ' ' * (8 - 2 * len(name)) + o.get('text', ''))
    b_ok = rebuilt == src_lines

    print('\n=== 工具调用轨迹 ===')
    for call in TOOL_CALLS:
        print('  ' + call)
    print('\n=== 结果 ===')
    print('  工序数：%d（原文 %d 行）' % (n_ops, n_lines))
    print('  schema 错误：%d' % len(errors))
    for e in errors:
        print('    ' + e)
    print('  B 原文还原：%s' % ('一致' if b_ok else '不一致'))
    if not b_ok:
        for i, (a, b) in enumerate(zip(rebuilt, src_lines), 1):
            if a != b:
                print('    首个差异在第 %d 行：' % i)
                print('      还原：%r' % a[:100])
                print('      原文：%r' % b[:100])
                break
        if len(rebuilt) != len(src_lines):
            print('    行数不同：还原 %d，原文 %d' % (len(rebuilt), len(src_lines)))
    print('  写出：%s' % os.path.relpath(out_path, ROOT))
    print('  原始回复：%s' % os.path.relpath(raw_path, ROOT))
    return 0 if (not errors and b_ok) else 1


if __name__ == '__main__':
    sys.exit(main())
