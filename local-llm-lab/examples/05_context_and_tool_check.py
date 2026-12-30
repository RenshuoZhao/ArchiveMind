"""Check turn-based history trimming and ten addition tool-call cases.

Run against the existing vLLM server. Only AutoTokenizer is loaded locally;
no model weights are loaded by this client. --offline-only skips API requests.
The long conversation is a synthetic fixture, not observed model output.
"""
import argparse
import copy
import json
import sys
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


TOOLS = [{'type': 'function', 'function': {
    'name': 'add', 'description': '计算两个整数的和。',
    'parameters': {'type': 'object', 'properties': {
        'a': {'type': 'integer'}, 'b': {'type': 'integer'}},
        'required': ['a', 'b'], 'additionalProperties': False},
}}]
SYSTEM = ('需要计算新的加法时必须调用 add 工具。已有工具结果时直接使用，不要重复调用。'
          '收到工具结果后，只输出结果的十进制数字，不要解释，不要添加标点。')
CASES = [(125, 337), (1, 2), (0, 0), (-8, 13), (-12, -30),
         (999, 1), (100000, 234), (65536, 32768), (9, 90), (2048, 4096)]


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def validate_history(messages):
    """Reject missing, duplicate, unmatched or interrupted tool responses."""
    pending = set()
    seen = set()
    for message in messages:
        role = message['role']
        if role == 'tool':
            call_id = message.get('tool_call_id')
            if call_id not in pending:
                raise ValueError('存在没有对应调用或重复返回的 tool 消息。')
            pending.remove(call_id)
        else:
            if pending:
                raise ValueError('工具调用尚未收到全部结果，就出现了下一条非 tool 消息。')
            if role == 'assistant':
                for call in message.get('tool_calls') or []:
                    call_id = call.get('id')
                    if not isinstance(call_id, str) or not call_id or call_id in seen:
                        raise ValueError('工具调用 ID 缺失或重复。')
                    seen.add(call_id)
                    pending.add(call_id)
    if pending:
        raise ValueError('历史末尾存在缺少返回结果的工具调用。')
    return len(seen)


def trim_history(messages, count_tokens, input_budget, keep_last_turns=2):
    """Keep system messages and newest turns; remove whole oldest turns only.

    With keep_last_turns=2 and a final user query, the previous complete tool
    round and the current question cannot be removed. Oversized protected turns
    raise an error instead of being silently split or sent over the limit.
    """
    validate_history(messages)
    if keep_last_turns < 2:
        raise ValueError('至少保留最近一个完整轮次和当前问题。')
    systems = []
    groups = []
    for message in messages:
        if message['role'] == 'system' and not groups:
            systems.append(message)
        elif message['role'] == 'user':
            groups.append([message])
        elif groups:
            if message['role'] == 'system':
                raise ValueError('本示例要求系统指令位于历史开头。')
            groups[-1].append(message)
        else:
            raise ValueError('系统指令后必须从 user 消息开始。')
    removed = 0
    while True:
        candidate = systems + [message for group in groups for message in group]
        if count_tokens(candidate) <= input_budget:
            validate_history(candidate)
            return candidate, removed
        if len(groups) <= keep_last_turns:
            raise ValueError('当前问题和必须保留的完整轮次仍然超限；需要缩短输入或另做历史摘要。')
        groups.pop(0)
        removed += 1


def make_synthetic_history():
    messages = [{'role': 'system', 'content': SYSTEM}]
    for index in range(20):
        a, b = 100 + index, 200 + index
        call_id = f'synthetic_call_{index:02d}'
        messages.extend([
            {'role': 'user', 'content':
             '历史资料：模型逐个生成 token，工具调用及返回结果应完整保留。\n' * 8
             + f'请调用 add 计算 {a} 加 {b}。'},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': call_id, 'type': 'function', 'function': {
                    'name': 'add', 'arguments': json.dumps({'a': a, 'b': b})}}]},
            {'role': 'tool', 'tool_call_id': call_id,
             'content': json.dumps({'result': a + b})},
            {'role': 'assistant', 'content': str(a + b)},
        ])
    messages.append({'role': 'user', 'content':
                     '最近一轮工具返回的 result 是多少？只输出数字，不要重新计算。'})
    return messages


def numeric_answer_matches(text, expected):
    try:
        value = Decimal(text.strip())
        return value.is_finite() and value == Decimal(expected)
    except (InvalidOperation, AttributeError):
        return False


def request_json(opener, base, model, messages, choice='auto', new_tokens=128):
    body = {'model': model, 'messages': messages, 'tools': TOOLS,
            'tool_choice': choice, 'temperature': 0, 'max_tokens': new_tokens,
            'stream': False}
    request = Request(base.rstrip('/') + '/v1/chat/completions',
                      data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json'})
    with opener.open(request, timeout=180) as response:
        return json.load(response)


def check_tools(ask, on_case=None):
    rows = []
    for index, (a, b) in enumerate(CASES, 1):
        row = {'case': index, 'a': a, 'b': b, 'expected': a + b,
               'format_passed': False, 'arguments_passed': False,
               'closure_passed': False}
        messages = [{'role': 'system', 'content': SYSTEM},
                    {'role': 'user', 'content': f'请调用 add 工具计算 {a} 加 {b}。'}]
        row['request_messages'] = copy.deepcopy(messages)
        try:
            first = ask(messages)
            row['first_response'] = first
            message = first['choices'][0]['message']
            calls = message.get('tool_calls') or []
            if message.get('role') != 'assistant' or len(calls) != 1:
                raise ValueError('本用例要求 assistant 返回恰好一个工具调用。')
            call = calls[0]
            function = call.get('function', {})
            if call.get('type') != 'function' or function.get('name') != 'add':
                raise ValueError('工具名称或类型不符合定义。')
            if not isinstance(call.get('id'), str) or not call['id']:
                raise ValueError('工具调用 ID 缺失。')
            values = json.loads(function['arguments'])
            if (not isinstance(values, dict) or set(values) != {'a', 'b'}
                    or any(type(value) is not int for value in values.values())):
                raise ValueError('参数必须恰好包含整数 a、b。')
            row['format_passed'] = True
            row['arguments_passed'] = sorted(values.values()) == sorted([a, b])
            if not row['arguments_passed']:
                raise ValueError('调用参数与题目不一致。')
            result = values['a'] + values['b']
            row['executed_result'] = result
            messages.extend([message, {'role': 'tool', 'tool_call_id': call['id'],
                                        'content': json.dumps({'result': result})}])
            validate_history(messages)
            row['followup_messages'] = copy.deepcopy(messages)
            final = ask(messages, choice='none')
            row['final_response'] = final
            answer = final['choices'][0]['message']
            row['closure_passed'] = (not answer.get('tool_calls')
                                     and numeric_answer_matches(answer.get('content'), a + b)
                                     and final['choices'][0].get('finish_reason') != 'length')
            if not row['closure_passed']:
                row['error'] = '最终回答未满足只输出正确结果数字的规则。'
        except HTTPError as error:
            row['error_type'] = 'HTTPError'
            row['error'] = error.read().decode('utf-8', errors='replace')
        except Exception as error:
            row['error_type'] = type(error).__name__
            row['error'] = str(error)
        rows.append(row)
        if on_case:
            on_case(rows)
        print(f'{index:2}: {a} + {b} | 格式={row["format_passed"]} '
              f'参数={row["arguments_passed"]} 闭环={row["closure_passed"]}', flush=True)
    return rows


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', default='/root/autodl-tmp/agent-lab/models/Qwen2.5-7B-Instruct')
    parser.add_argument('--model', default='agent-lab-7b')
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--max-model-len', type=int, default=2048)
    parser.add_argument('--output-dir', default='results/7b_fp16')
    parser.add_argument('--offline-only', action='store_true')
    args = parser.parse_args()
    new_tokens, margin = 64, 32
    budget = args.max_model_len - new_tokens - margin
    if budget < 1:
        parser.error('上下文上限不足以预留输出和安全余量。')
    from transformers import AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(args.model_dir, local_files_only=True)

    def count_tokens(messages):
        normalized = copy.deepcopy(messages)
        # HF templates expect argument objects; the HTTP API uses JSON strings.
        for message in normalized:
            for call in message.get('tool_calls') or []:
                arguments = call['function']['arguments']
                if isinstance(arguments, str):
                    call['function']['arguments'] = json.loads(arguments)
        return len(tokenizer.apply_chat_template(
            normalized, tools=TOOLS, tokenize=True, add_generation_prompt=True))

    folder = Path(args.output_dir) / (
        'checks_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6])
    folder.mkdir(parents=True, exist_ok=False)
    print('结果目录：', folder.resolve(), flush=True)
    original = make_synthetic_history()
    before = count_tokens(original)
    trimmed, removed = trim_history(original, count_tokens, budget)
    after = count_tokens(trimmed)
    recent_tool = next(message for message in reversed(original) if message['role'] == 'tool')
    context = {
        'history_source': 'synthetic fixture, not observed model-generated history',
        'max_model_len': args.max_model_len, 'reserved_output_tokens': new_tokens,
        'safety_margin_tokens': margin, 'input_budget_tokens': budget,
        'before_tokens': before, 'after_tokens': after, 'removed_turns': removed,
        'before_complete_tool_calls': validate_history(original),
        'after_complete_tool_calls': validate_history(trimmed),
        'system_preserved': trimmed[0] == original[0],
        'current_question_preserved': trimmed[-1] == original[-1],
        'latest_tool_result_preserved': recent_tool in trimmed,
        'server_verified': False,
    }
    if before <= budget or removed == 0:
        raise ValueError('测试历史没有触发裁剪，请增加构造历史的长度。')
    save_json(folder / 'history_before.json', original)
    save_json(folder / 'history_after.json', trimmed)
    save_json(folder / 'context.json', context)
    print(f'裁剪前 {before} token → 裁剪后 {after} token，删除 {removed} 个完整旧轮次。')
    print('最近完整工具调用链、系统指令和当前问题已保留。', flush=True)
    if args.offline_only:
        print('离线检查完成；尚未验证模型推理，也未运行工具调用用例。')
        return

    opener = build_opener(ProxyHandler({}))
    def ask(messages, choice='auto', new_tokens=128):
        return request_json(opener, args.base_url, args.model, messages, choice, new_tokens)

    response = ask(trimmed, new_tokens=new_tokens)
    save_json(folder / 'context_response.json', response)
    answer = response['choices'][0]['message']
    expected = json.loads(recent_tool['content'])['result']
    server_prompt_tokens = response['usage']['prompt_tokens']
    context.update(
        server_verified=True, server_prompt_tokens=server_prompt_tokens,
        server_budget_passed=server_prompt_tokens + new_tokens <= args.max_model_len,
        expected_answer=expected, actual_answer=answer.get('content'),
        answer_passed=(not answer.get('tool_calls')
                       and numeric_answer_matches(answer.get('content'), expected)
                       and response['choices'][0].get('finish_reason') != 'length'),
    )
    save_json(folder / 'context.json', context)
    print('裁剪后的请求已被服务接受；读取最近工具结果回答正确：', context['answer_passed'], flush=True)
    rows = check_tools(ask, lambda records: save_json(folder / 'tool_cases.json', records))
    summary = {'model': args.model, 'context': context, 'tool_cases': len(rows),
               'tools': TOOLS, 'temperature': 0, 'max_tool_response_tokens': 128,
               'scope': 'Ten fixed integer addition cases; strict numeric final answers; not a general tool benchmark'}
    for key in ('format_passed', 'arguments_passed', 'closure_passed'):
        summary[key + '_count'] = sum(row[key] for row in rows)
        summary[key + '_rate'] = sum(row[key] for row in rows) / len(rows)
    save_json(folder / 'summary.json', summary)
    print('\n工具调用测试（10个固定用例）：')
    for key, label in [('format_passed', '格式'), ('arguments_passed', '参数'), ('closure_passed', '完整闭环')]:
        print(f'{label}：{summary[key + "_count"]}/{len(rows)}')
    print('全部原始请求历史与模型响应已保存。')


if __name__ == '__main__':
    try:
        main()
    except HTTPError as error:
        print(error.read().decode('utf-8', errors='replace'), file=sys.stderr)
        raise SystemExit(1)
