"""Compare first-use and repeated prefixes through an already running vLLM API.

Only the Python standard library is needed. All requests use prefix caching;
this experiment does not disable the per-request decoding KV cache.
"""
import argparse
import csv
import json
import re
import statistics
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def parse_metrics(raw):
    pattern = re.compile(
        r'^vllm:prefix_cache_(queries|hits)_total(?:\{[^}]*\})?'
        r'\s+([0-9.eE+-]+)(?:\s|$)'
    )
    values = {}
    for line in raw.splitlines():
        match = pattern.match(line)
        if match:
            key, value = match.groups()
            values[key] = values.get(key, 0.0) + float(value)
    if set(values) != {'queries', 'hits'}:
        raise ValueError('未找到前缀缓存指标；请确认 vLLM 版本和 /metrics 输出。')
    return values


def read_metrics(opener, base):
    with opener.open(base + '/metrics', timeout=30) as response:
        raw = response.read().decode('utf-8')
    return raw, parse_metrics(raw)


def stream_request(opener, base, model, prompt, max_tokens):
    payload = {
        'model': model,
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0,
        'max_tokens': max_tokens,
        'stream': True,
        'stream_options': {'include_usage': True},
    }
    request = Request(
        base + '/v1/chat/completions',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    first = None
    parts = []
    usage = None
    finish_reason = None
    done = False
    started = time.perf_counter()
    with opener.open(request, timeout=180) as response:
        for raw_line in response:
            line = raw_line.decode('utf-8').strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                done = True
                break
            chunk = json.loads(data)
            if chunk.get('error'):
                raise ValueError(str(chunk['error']))
            if chunk.get('usage'):
                usage = chunk['usage']
            for choice in chunk.get('choices', []):
                if choice.get('finish_reason'):
                    finish_reason = choice['finish_reason']
                content = choice.get('delta', {}).get('content')
                if content:
                    if first is None:
                        first = time.perf_counter() - started
                    parts.append(content)
    elapsed = time.perf_counter() - started
    if not done or first is None or usage is None:
        raise ValueError('未收到完整流式正文和 token 用量，本次数据不纳入比较。')
    return {
        'first_content_seconds': first,
        'total_seconds': elapsed,
        'prompt_tokens': usage['prompt_tokens'],
        'completion_tokens': usage['completion_tokens'],
        'finish_reason': finish_reason,
        'text': ''.join(parts),
        'usage': usage,
    }


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--model', default='agent-lab-7b')
    parser.add_argument('--pairs', type=int, default=5)
    parser.add_argument('--output-dir', default='results/7b_fp16')
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error('--pairs 必须大于 0')
    base = args.base_url.rstrip('/')
    # This is a direct connection to the server; local proxy settings are ignored.
    opener = build_opener(ProxyHandler({}))
    folder = Path(args.output_dir) / (
        'prefix_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6]
    )
    folder.mkdir(parents=True, exist_ok=False)
    print('结果目录：', folder.resolve(), flush=True)
    print('预热一次，然后开始测量。实验期间请勿向该服务发送其他推理请求。', flush=True)
    warmup = stream_request(opener, base, args.model, '用一个词打个招呼。', 8)
    save_json(folder / 'warmup.json', warmup)
    time.sleep(1)
    read_metrics(opener, base)
    records = []
    print('组别 | 条件 | 输入token | 输出token | 查询增量 | 命中增量 | 首段正文秒 | 总秒', flush=True)
    for pair in range(1, args.pairs + 1):
        # A new ID near the start prevents the long document from being reused
        # across different pairs. The system/chat template may still be shared.
        prompt = (
            '资料编号：' + uuid.uuid4().hex + '\n'
            + '资料：自回归模型逐个生成 token；KV Cache 保存历史 token 的 Key 和 Value。\n' * 30
            + '请用一句中文概括资料内容，不要提及资料编号。'
        )
        (folder / f'pair_{pair:02d}_prompt.txt').write_text(prompt, encoding='utf-8')
        for phase, label in [('new_prefix', '新前缀'), ('repeat_prefix', '重复')]:
            stem = f'pair_{pair:02d}_{phase}'
            before_raw, before = read_metrics(opener, base)
            (folder / (stem + '_before.txt')).write_text(before_raw, encoding='utf-8')
            row = stream_request(opener, base, args.model, prompt, 32)
            # Collection is outside the request timer. Wait for stats delivery.
            time.sleep(1)
            after_raw, after = read_metrics(opener, base)
            (folder / (stem + '_after.txt')).write_text(after_raw, encoding='utf-8')
            queries = after['queries'] - before['queries']
            hits = after['hits'] - before['hits']
            if queries <= 0 or hits < 0 or hits > queries:
                raise ValueError('计数器增量异常，请检查服务重启、指标更新或其他请求干扰。')
            row.update(pair=pair, phase=phase, prefix_queries_delta=queries,
                       prefix_hits_delta=hits, prefix_hit_rate=hits / queries,
                       metrics_before=before, metrics_after=after)
            records.append(row)
            save_json(folder / 'requests.json', records)
            print(f'{pair:4} | {label:4} | {row["prompt_tokens"]:9} | '
                  f'{row["completion_tokens"]:9} | {queries:8.0f} | {hits:8.0f} | '
                  f'{row["first_content_seconds"]:10.4f} | {row["total_seconds"]:.4f}', flush=True)
    fresh = [r['first_content_seconds'] for r in records if r['phase'] == 'new_prefix']
    repeated = [r['first_content_seconds'] for r in records if r['phase'] == 'repeat_prefix']
    new_median = statistics.median(fresh)
    repeat_median = statistics.median(repeated)
    summary = {
        'model': args.model, 'base_url': base, 'pairs': args.pairs,
        'design': 'APC enabled for both conditions; new prefix then identical repeated request',
        'timing': 'HTTP client time to first nonempty content; not pure GPU prefill/decode time',
        'new_prefix_median_first_content_seconds': new_median,
        'repeat_prefix_median_first_content_seconds': repeat_median,
        'median_first_content_time_ratio': new_median / repeat_median,
        'reuse_detected_in_all_pairs': all(
            records[i + 1]['prefix_hits_delta'] > records[i]['prefix_hits_delta']
            for i in range(0, len(records), 2)
        ),
    }
    save_json(folder / 'summary.json', summary)
    fields = ['pair', 'phase', 'prompt_tokens', 'completion_tokens',
              'prefix_queries_delta', 'prefix_hits_delta', 'prefix_hit_rate',
              'first_content_seconds', 'total_seconds', 'finish_reason']
    with (folder / 'measurements.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(records)
    print(f'\n新前缀首次正文耗时中位数：{new_median:.4f} 秒')
    print(f'重复请求首次正文耗时中位数：{repeat_median:.4f} 秒')
    print(f'首次正文耗时比（新前缀/重复）：{new_median / repeat_median:.2f}')
    print('每组重复请求都出现更多缓存命中：', summary['reuse_detected_in_all_pairs'])
    print('已保存 CSV、JSON、输入文本和每次请求前后的原始指标。')


if __name__ == '__main__':
    try:
        main()
    except HTTPError as error:
        print(error.read().decode('utf-8', errors='replace'), file=sys.stderr)
        raise SystemExit(1)
