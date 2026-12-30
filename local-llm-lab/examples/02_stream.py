"""流式请求：逐段读取 vLLM 返回的 SSE 数据。"""
import json
import sys
import time
from urllib.request import Request, ProxyHandler, build_opener

URL = 'http://127.0.0.1:8000/v1/chat/completions'


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    payload = {
        'model': 'agent-lab',
        'messages': [{'role': 'user', 'content': '请写一段100字左右的学习编程建议。'}],
        'temperature': 0,
        'max_tokens': 512,
        'stream': True,
        'stream_options': {'include_usage': True},
    }
    request = Request(
        URL,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    opener = build_opener(ProxyHandler({}))
    started = time.perf_counter()
    first_content_seconds = None
    finish_reason = None
    usage = None

    with opener.open(request, timeout=180) as response:
        # SSE 每个事件以 data: 开头；正文在 choices[].delta.content 中。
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
                    if first_content_seconds is None:
                        first_content_seconds = time.perf_counter() - started
                    print(content, end='', flush=True)

    print('\n')
    print('首次非空正文耗时（秒）：', first_content_seconds)
    print('总耗时（秒）：', time.perf_counter() - started)
    print('结束原因：', finish_reason)
    print('Token 用量：', usage)
    if finish_reason == 'length':
        print('回答达到 max_tokens 上限；增加上限时也要满足总上下文限制。')


if __name__ == '__main__':
    main()
