"""在 Ubuntu 的 download-venv 中运行，下载官方已量化的 7B AWQ 模型。"""
import json
import os
from pathlib import Path

LAB_ROOT = Path(os.environ.get('LAB_ROOT', '/opt/agent-lab'))
MODEL_ID = 'Qwen/Qwen2.5-7B-Instruct-AWQ'
MODEL_DIR = LAB_ROOT / 'models' / 'Qwen2.5-7B-Instruct-AWQ-ModelScope'

# 复用已有的下载环境；这些设置要在导入下载库之前生效。
os.environ.setdefault('MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS', '8')
os.environ.setdefault('MODELSCOPE_DOWNLOAD_PARALLEL_THRESHOLD_MB', '64')
os.environ.setdefault('MODELSCOPE_DOWNLOAD_INTRA_CLOUD', 'false')
os.environ.setdefault('MODELSCOPE_CACHE', str(LAB_ROOT / 'cache' / 'modelscope'))
os.environ['NO_PROXY'] = os.environ.get('NO_PROXY', '') + ',modelscope.cn,.modelscope.cn,.aliyuncs.com'
os.environ['no_proxy'] = os.environ['NO_PROXY']

from modelscope_hub import HubApi, TqdmCallback


def main():
    print('下载模型：', MODEL_ID, flush=True)
    print('保存目录：', MODEL_DIR, flush=True)
    print('权重约 5.57 GB，下载结束前请保持窗口开启。', flush=True)
    model_path = Path(HubApi().download_repo(
        MODEL_ID,
        repo_type='model',
        local_dir=MODEL_DIR,
        allow_patterns=['*.safetensors', '*.json', '*.txt', 'LICENSE', 'README.md'],
        max_workers=4,
        progress_callbacks=[TqdmCallback],
    ))

    config = json.loads((model_path / 'config.json').read_text(encoding='utf-8'))
    quant = config.get('quantization_config', {})
    if quant.get('quant_method') != 'awq' or quant.get('bits') != 4:
        raise SystemExit('下载目录中的配置不是预期的 AWQ INT4 模型。')
    index = json.loads((model_path / 'model.safetensors.index.json').read_text(encoding='utf-8'))
    shards = sorted(set(index['weight_map'].values()))
    for name in shards:
        file = model_path / name
        if not file.is_file() or file.stat().st_size == 0:
            raise SystemExit(f'权重分片缺失或为空：{file}')
        print(f'权重分片：{name}，{file.stat().st_size:,} 字节')
    print('量化配置：', json.dumps(quant, ensure_ascii=False))
    print('下载完成：', model_path)


if __name__ == '__main__':
    main()
