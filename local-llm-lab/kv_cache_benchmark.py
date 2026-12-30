"""Compare Transformers generate() with and without KV Cache.

Timing includes prefill and generation. This is not a decode-only or vLLM
benchmark. Stop the vLLM service before running this script on the 6GB GPU.
"""
import argparse
import gc
import json
from pathlib import Path
import statistics
import time

import torch
import transformers
from transformers import AutoModelForCausalLM, AutoTokenizer, GenerationConfig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', default='/opt/agent-lab/models/Qwen2.5-1.5B-Instruct-ModelScope')
    parser.add_argument('--prompt-tokens', type=int, default=512)
    parser.add_argument('--new-tokens', type=int, default=64)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--output')
    args = parser.parse_args()
    if min(args.prompt_tokens, args.new_tokens, args.repeats) < 1:
        parser.error('Token counts and repeats must be positive.')
    if not torch.cuda.is_available():
        raise SystemExit('CUDA is unavailable. Run inside the prepared Ubuntu environment.')
    free_bytes, _ = torch.cuda.mem_get_info()
    if free_bytes < 4 * 1024**3:
        raise SystemExit('Less than 4GiB GPU memory is free. Stop vLLM before this experiment.')

    tokenizer = AutoTokenizer.from_pretrained(args.model_dir, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        args.model_dir, torch_dtype=torch.float16,
        attn_implementation='sdpa', local_files_only=True,
    ).to('cuda').eval()
    if args.prompt_tokens + args.new_tokens > model.config.max_position_embeddings:
        raise SystemExit('Prompt plus output exceeds the model context limit.')

    # A fixed synthetic token sequence controls input length for both settings.
    # KVCache中输入的一直都是这句话，不断重复的token ID序列
    seed = tokenizer.encode('这是一个用于比较自回归推理速度的固定输入。', add_special_tokens=False)
    token_ids = (seed * (args.prompt_tokens // len(seed) + 1))[:args.prompt_tokens]
    input_ids = torch.tensor([token_ids], device='cuda', dtype=torch.long)
    attention_mask = torch.ones_like(input_ids)
    pad_id = tokenizer.pad_token_id
    if pad_id is None:
        pad_id = tokenizer.eos_token_id

    def run(use_cache):
        # Equal min/max prevents early EOS from changing the amount of work.
        config = GenerationConfig(
            use_cache=use_cache, do_sample=False, num_beams=1,
            min_new_tokens=args.new_tokens, max_new_tokens=args.new_tokens,
            eos_token_id=tokenizer.eos_token_id, pad_token_id=pad_id,
        )
        gc.collect()
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
        started = time.perf_counter()
        with torch.inference_mode():
            output = model.generate(
                input_ids=input_ids, attention_mask=attention_mask,
                generation_config=config,
            )
        torch.cuda.synchronize()
        elapsed = time.perf_counter() - started
        peak = torch.cuda.max_memory_allocated() / 1024**3
        generated = output[0, args.prompt_tokens:].cpu().tolist()
        if len(generated) != args.new_tokens:
            raise RuntimeError('Generated length differs from the requested fixed length.')
        return {'use_cache': use_cache, 'seconds': elapsed,
                'output_tokens': len(generated),
                'end_to_end_tokens_per_second': len(generated) / elapsed,
                'peak_allocated_gib_including_weights': peak}, generated

    print('Warming up both settings; warmup is excluded from results.', flush=True)
    for flag in (False, True):
        run(flag)

    trials = []
    first_outputs = {}
    for repetition in range(args.repeats):
        # Alternate order to reduce a consistent first/second-run advantage.
        order = (False, True) if repetition % 2 == 0 else (True, False)
        for flag in order:
            row, generated = run(flag)
            row['trial'] = repetition + 1
            trials.append(row)
            first_outputs.setdefault(flag, generated)
            print(json.dumps(row), flush=True)

    summary = {}
    for flag in (False, True):
        rows = [row for row in trials if row['use_cache'] == flag]
        seconds = statistics.median(row['seconds'] for row in rows)
        summary[str(flag)] = {
            'median_seconds': seconds,
            'end_to_end_tokens_per_second': args.new_tokens / seconds,
            'peak_allocated_gib_including_weights': max(
                row['peak_allocated_gib_including_weights'] for row in rows),
        }
    result = {
        'model_dir': args.model_dir,
        'gpu': torch.cuda.get_device_name(0),
        'torch': torch.__version__, 'transformers': transformers.__version__,
        'prompt_tokens': args.prompt_tokens, 'new_tokens': args.new_tokens,
        'repeats': args.repeats,
        'timing_scope': 'Full generate(), including prefill and generation',
        'summary': summary,
        'speedup': summary['False']['median_seconds'] / summary['True']['median_seconds'],
        'first_trial_generated_tokens_equal': first_outputs[False] == first_outputs[True],
        'trials': trials,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if args.output:
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
