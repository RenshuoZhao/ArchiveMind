"""在 Ubuntu 的 download-venv 中运行：用 Python 下载模型。"""
import os

# 在导入下载库之前配置大文件分片下载。
os.environ.setdefault('MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS', '8')
os.environ.setdefault('MODELSCOPE_DOWNLOAD_PARALLEL_THRESHOLD_MB', '64')
os.environ.setdefault('MODELSCOPE_DOWNLOAD_INTRA_CLOUD', 'false')
os.environ.setdefault('MODELSCOPE_CACHE', '/opt/agent-lab/cache/modelscope')
os.environ['NO_PROXY'] = os.environ.get('NO_PROXY', '') + ',modelscope.cn,.modelscope.cn,.aliyuncs.com'
os.environ['no_proxy'] = os.environ['NO_PROXY']

from modelscope_hub import HubApi, TqdmCallback

MODEL_ID = 'Qwen/Qwen2.5-1.5B-Instruct'
MODEL_DIR = '/opt/agent-lab/models/Qwen2.5-1.5B-Instruct-ModelScope'


def main():
    api = HubApi()
    model_path = api.download_repo(
        MODEL_ID,
        repo_type='model',
        local_dir=MODEL_DIR,
        ignore_patterns=['*.bin', '*.pt', '*.pth'],
        max_workers=4,
        progress_callbacks=[TqdmCallback],
    )
    print('模型下载目录：', model_path)


if __name__ == '__main__':
    main()
