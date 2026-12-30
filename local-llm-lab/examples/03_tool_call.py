"""单次工具闭环：模型提出调用，Python 执行，再把结果交回模型。"""
import json
import sys
from urllib.request import Request, ProxyHandler, build_opener

URL = 'http://127.0.0.1:8000/v1/chat/completions'


# 这是实际被执行的 Python 工具。
def add(a, b):
    return a + b


# Schema 告诉模型：工具叫什么、做什么、接收哪些参数。
TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'add',
        'description': '计算两个整数的和。',
        'parameters': {
            'type': 'object',
            'properties': {
                'a': {'type': 'integer'},
                'b': {'type': 'integer'},
            },
            'required': ['a', 'b'],
            'additionalProperties': False,
        },
    },
}]


def ask_model(messages, tool_choice):
    payload = {
        'model': 'agent-lab',
        'messages': messages,
        'tools': TOOLS,
        'tool_choice': tool_choice,
        'temperature': 0,
        'max_tokens': 256,
        'stream': False,
    }
    request = Request(
        URL,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    opener = build_opener(ProxyHandler({}))
    with opener.open(request, timeout=180) as response:
        result = json.load(response)
    return result['choices'][0]['message']


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    messages = [
        {'role': 'system', 'content': '计算加法时必须调用 add 工具。收到工具结果后用中文回答。'},
        {'role': 'user', 'content': '请用工具计算 125 加 337。'},
    ]

    # 第一次请求：让模型根据问题决定工具调用。
    message = ask_model(messages, tool_choice='auto')
    calls = message.get('tool_calls') or []
    if not calls:
        raise ValueError('模型没有调用工具：' + json.dumps(message, ensure_ascii=False))
    print('模型返回的工具调用：')
    print(json.dumps(calls, ensure_ascii=False, indent=2))

    # 完整保留 assistant 的调用消息，再追加每个工具的结果。
    messages.append(message)
    for call in calls:
        function = call['function']
        if function['name'] != 'add':
            raise ValueError('工具不在允许列表中。')
        arguments = json.loads(function['arguments'])
        if not isinstance(arguments, dict) or set(arguments) != {'a', 'b'}:
            raise ValueError('工具参数必须恰好包含 a 和 b。')
        if not all(type(value) is int for value in arguments.values()):
            raise ValueError('a 和 b 必须是整数。')

        # 模型提供参数，程序在这里执行真正的函数。
        value = add(**arguments)
        print('Python 执行结果：', value)
        messages.append({
            'role': 'tool',
            'tool_call_id': call['id'],
            'content': json.dumps({'result': value}),
        })

    # 第二次请求：已有计算结果，让模型生成最终回答。
    final_message = ask_model(messages, tool_choice='none')
    print('模型最终回答：', final_message.get('content'))


if __name__ == '__main__':
    main()
