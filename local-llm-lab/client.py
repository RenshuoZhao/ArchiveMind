"""Chat with the local model; uses only the Python standard library."""
import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def request(base_url, payload):
    host = urllib.parse.urlsplit(base_url).hostname
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if host in {'127.0.0.1', 'localhost', '::1'}
              else urllib.request.build_opener())
    return opener.open(
        urllib.request.Request(
            base_url.rstrip('/') + '/chat/completions',
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        ),
        timeout=180,
    )


def chat(args):
    payload = {
        'model': args.model,
        'messages': [{'role': 'user', 'content': args.prompt}],
        'temperature': 0,
        'max_tokens': args.max_tokens,
        'stream': args.stream,
    }
    if not args.stream:
        with request(args.base_url, payload) as response:
            result = json.load(response)
        print(result['choices'][0]['message'].get('content') or '')
        print('usage:', result.get('usage'), file=sys.stderr)
        if result['choices'][0].get('finish_reason') == 'length':
            print('Output reached --max-tokens; increase it for a longer answer.', file=sys.stderr)
        return
    payload['stream_options'] = {'include_usage': True}
    started = time.perf_counter()
    first_content = None
    usage = None
    finish_reason = None
    with request(args.base_url, payload) as response:
        for raw_line in response:
            line = raw_line.decode('utf-8').strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            chunk = json.loads(data)
            if chunk.get('usage'):
                usage = chunk['usage']
            for choice in chunk.get('choices', []):
                if choice.get('finish_reason'):
                    finish_reason = choice['finish_reason']
                content = choice.get('delta', {}).get('content')
                if content:
                    if first_content is None:
                        first_content = time.perf_counter() - started
                    print(content, end='', flush=True)
    print()
    elapsed = time.perf_counter() - started
    print(json.dumps({'first_content_seconds': first_content,
                      'total_seconds': elapsed, 'finish_reason': finish_reason,
                      'usage': usage}), file=sys.stderr)
    if finish_reason == 'length':
        print('Output reached --max-tokens; increase it for a longer answer.', file=sys.stderr)


def tool_demo(args):
    tools = [{'type': 'function', 'function': {
        'name': 'add',
        'description': 'Add two numbers. Use this tool for addition requests.',
        'parameters': {'type': 'object', 'properties': {
            'a': {'type': 'number'}, 'b': {'type': 'number'}},
            'required': ['a', 'b'], 'additionalProperties': False},
    }}]
    messages = [
        {'role': 'system', 'content': '计算加法时必须调用 add 工具。收到工具结果后用中文回答。'},
        {'role': 'user', 'content': '请用工具计算 125 加 337。'},
    ]
    payload = {'model': args.model, 'messages': messages, 'tools': tools,
               'tool_choice': 'auto', 'temperature': 0, 'max_tokens': 256,
               'stream': False}
    with request(args.base_url, payload) as response:
        result = json.load(response)
    message = result['choices'][0]['message']
    calls = message.get('tool_calls') or []
    if not calls:
        raise ValueError('The model did not call the tool: ' + json.dumps(message, ensure_ascii=False))
    messages.append(message)
    for call in calls:
        function = call['function']
        if function['name'] != 'add':
            raise ValueError('Unexpected tool name')
        values = json.loads(function['arguments'])
        if not isinstance(values, dict) or set(values) != {'a', 'b'}:
            raise ValueError('Arguments must contain exactly a and b')
        if not all(type(x) in (int, float) and math.isfinite(x) for x in values.values()):
            raise ValueError('Arguments must be finite numbers')
        observation = {'result': values['a'] + values['b']}
        print('tool:', function['name'], values, '->', observation)
        messages.append({'role': 'tool', 'tool_call_id': call['id'],
                         'content': json.dumps(observation)})
    payload['tool_choice'] = 'none'
    with request(args.base_url, payload) as response:
        final = json.load(response)
    print(final['choices'][0]['message'].get('content') or '')


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', default='http://127.0.0.1:8000/v1')
    parser.add_argument('--model', default='agent-lab')
    parser.add_argument('--prompt', default='请写一段100字左右的短文，鼓励刚开始学习编程的人。')
    parser.add_argument('--stream', action='store_true')
    parser.add_argument('--max-tokens', type=int, default=512)
    parser.add_argument('--tool-demo', action='store_true')
    args = parser.parse_args()
    try:
        if args.tool_demo:
            tool_demo(args)
        else:
            chat(args)
    except urllib.error.HTTPError as error:
        print(error.read().decode('utf-8', errors='replace'), file=sys.stderr)
        raise SystemExit(1)
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
