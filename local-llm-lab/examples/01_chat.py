"""普通请求：向已启动的本地 vLLM 服务发送一个问题。"""
import json
import sys
from urllib.request import Request, ProxyHandler, build_opener

URL = 'http://127.0.0.1:8000/v1/chat/completions'


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    # model 必须对应启动 vLLM 时的 --served-model-name。
    payload = {
        'model': 'agent-lab',
        'messages': [
            {'role': 'system', 'content': '请用简洁的中文回答。'},
            {'role': 'user', 'content': '你好，请用一句话介绍自己。'},
        ],
        'temperature': 0,
        'max_tokens': 128,
        'stream': False,
    }

    # JSON 转成 UTF-8 字节，通过 HTTP POST 发给本机服务。
    request = Request(
        URL,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    # 本机接口直连，避免代理转发 127.0.0.1。
    opener = build_opener(ProxyHandler({}))
    with opener.open(request, timeout=180) as response:
        result = json.load(response)

    print('模型回答：', result['choices'][0]['message']['content'])
    print('Token 用量：', result.get('usage'))


if __name__ == '__main__':
    main()
