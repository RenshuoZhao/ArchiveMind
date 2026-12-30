"""Concurrent vLLM Prefix Cache & TTFT throughput benchmark over OpenAI-compatible SSE."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

DEFAULT_SYSTEM_PREFIX = (
    "你是企业人事档案合规核验助手（ArchiveMind）。严格遵守以下系统规则：\n"
    + "\n".join(
        f"[规则-{i:02d}] 只依据本次工具返回与生效制度条款作答；严禁猜测同名人员编号，"
        "业务时间与系统记录时间必须区分并遵循左闭右开半开区间 [valid_from, valid_to)；"
        "遇到越权、过期或缺失证明材料时必须显式拒答或提示需人工补充核验，禁止编造结论或来源编号。"
        for i in range(1, 56)
    )
)


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


async def stream_once(
    client: httpx.AsyncClient,
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    disable_thinking: bool,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if disable_thinking:
        body["chat_template_kwargs"] = {"enable_thinking": False}

    t0 = time.perf_counter()
    first_token_at: float | None = None
    usage: dict[str, Any] = {}
    chunks = 0
    try:
        async with client.stream("POST", "chat/completions", json=body) as resp:
            if resp.status_code != 200:
                text = (await resp.aread()).decode("utf-8", "replace")[:300]
                return {"ok": False, "status_code": resp.status_code, "error": text}
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                payload = json.loads(raw)
                if isinstance(payload.get("usage"), dict) and payload["usage"]:
                    usage = payload["usage"]
                choices = payload.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    if any(delta.get(k) for k in ("content", "reasoning_content", "tool_calls")):
                        chunks += 1
                        if first_token_at is None:
                            first_token_at = time.perf_counter()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    total_s = time.perf_counter() - t0
    ttft_s = (first_token_at - t0) if first_token_at is not None else total_s
    comp_tokens = int(usage.get("completion_tokens") or chunks or 0)
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    cached_tokens = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    decode_s = max(1e-6, total_s - ttft_s)
    tpot_ms = (decode_s * 1000.0 / max(1, comp_tokens - 1)) if comp_tokens > 1 else 0.0
    return {
        "ok": True,
        "ttft_ms": round(ttft_s * 1000.0, 2),
        "e2e_ms": round(total_s * 1000.0, 2),
        "tpot_ms": round(tpot_ms, 2),
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": comp_tokens,
    }


def _summarize_runs(rows: list[dict[str, Any]], wall_s: float) -> dict[str, Any]:
    ok_rows = [r for r in rows if r.get("ok")]
    ttfts = [r["ttft_ms"] for r in ok_rows]
    e2es = [r["e2e_ms"] for r in ok_rows]
    tpots = [r["tpot_ms"] for r in ok_rows if r["tpot_ms"] > 0]
    total_comp = sum(r["completion_tokens"] for r in ok_rows)
    total_prompt = sum(r["prompt_tokens"] for r in ok_rows)
    total_cached = sum(r["cached_tokens"] for r in ok_rows)
    return {
        "requests": len(rows),
        "ok": len(ok_rows),
        "failed": len(rows) - len(ok_rows),
        "wall_seconds": round(wall_s, 3),
        "req_per_sec": round(len(ok_rows) / max(1e-6, wall_s), 2),
        "aggregate_output_tok_per_sec": round(total_comp / max(1e-6, wall_s), 2),
        "ttft_p50_ms": round(statistics.median(ttfts), 2) if ttfts else 0.0,
        "ttft_p95_ms": _pct(ttfts, 95),
        "e2e_p50_ms": round(statistics.median(e2es), 2) if e2es else 0.0,
        "e2e_p95_ms": _pct(e2es, 95),
        "tpot_p50_ms": round(statistics.median(tpots), 2) if tpots else 0.0,
        "avg_prompt_tokens": round(total_prompt / len(ok_rows), 1) if ok_rows else 0.0,
        "avg_cached_tokens": round(total_cached / len(ok_rows), 1) if ok_rows else 0.0,
        "cache_hit_ratio": round(total_cached / max(1, total_prompt), 4) if ok_rows and total_prompt else 0.0,
        "errors": [r.get("error") or r.get("status_code") for r in rows if not r.get("ok")][:3],
    }


async def run_benchmark(
    *,
    base_url: str,
    model: str,
    api_key: str,
    system_prefix: str,
    max_tokens: int,
    concurrencies: tuple[int, ...],
    requests_per_level: int,
    disable_thinking: bool,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        headers=headers,
        timeout=httpx.Timeout(timeout_s, connect=10.0),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        # 1. Cold (unique prefix per request) vs Warm (shared prefix) at concurrency=1
        cold_rows = []
        for idx in range(3):
            row = await stream_once(
                client,
                model=model,
                system_prompt=f"[COLD-RUN-{time.time_ns()}-{idx}]\n" + system_prefix,
                user_prompt=f"请简述第 {idx + 1} 号工单（唯一编号 CLD-{idx}）需要核验的日期口径。",
                max_tokens=max_tokens,
                disable_thinking=disable_thinking,
            )
            cold_rows.append(row)

        # Prime shared prefix once, then measure 4 warm cache-hit requests
        await stream_once(
            client,
            model=model,
            system_prompt=system_prefix,
            user_prompt="请预热并说明同名员工查询的基本步骤。",
            max_tokens=max_tokens,
            disable_thinking=disable_thinking,
        )
        warm_rows = []
        t_warm0 = time.perf_counter()
        for idx in range(4):
            warm_rows.append(
                await stream_once(
                    client,
                    model=model,
                    system_prompt=system_prefix,
                    user_prompt=f"员工编号 {1030 + idx} 调岗后如何核验权限回收与有效区间？",
                    max_tokens=max_tokens,
                    disable_thinking=disable_thinking,
                )
            )
        warm_summary = _summarize_runs(warm_rows, time.perf_counter() - t_warm0)
        cold_summary = _summarize_runs(cold_rows, sum(r.get("e2e_ms", 0.0) for r in cold_rows) / 1000.0)

        ttft_reduction = 0.0
        if cold_summary["ttft_p50_ms"] > 0:
            ttft_reduction = round(
                (cold_summary["ttft_p50_ms"] - warm_summary["ttft_p50_ms"]) / cold_summary["ttft_p50_ms"], 4
            )

        # 2. Multi-concurrency shared-prefix load test
        concurrency_levels = []
        for level in concurrencies:
            total_reqs = max(level, requests_per_level)
            sem = asyncio.Semaphore(level)

            async def _task(idx: int) -> dict[str, Any]:
                async with sem:
                    return await stream_once(
                        client,
                        model=model,
                        system_prompt=system_prefix,
                        user_prompt=f"请对员工 {2000 + idx} 的调岗申报（批次 B-{idx}）给出合规核查要点。",
                        max_tokens=max_tokens,
                        disable_thinking=disable_thinking,
                    )

            t0 = time.perf_counter()
            rows = await asyncio.gather(*(_task(i) for i in range(total_reqs)))
            wall = time.perf_counter() - t0
            concurrency_levels.append({"concurrency": level, **_summarize_runs(rows, wall)})

        return {
            "base_url": base_url,
            "model": model,
            "max_tokens": max_tokens,
            "disable_thinking": disable_thinking,
            "cold_unique_prefix": cold_summary,
            "warm_shared_prefix": warm_summary,
            "ttft_p50_reduction_ratio": ttft_reduction,
            "concurrency_scaling": concurrency_levels,
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="OpenAI-compatible /v1 URL, e.g. http://<vllm-host>:18005/v1")
    parser.add_argument("--model", required=True, help="Served model ID")
    parser.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", ""), help="Bearer token")
    parser.add_argument("--max-tokens", type=int, default=128)
    parser.add_argument("--concurrencies", default="1,4,8,16")
    parser.add_argument("--requests-per-level", type=int, default=16)
    parser.add_argument("--disable-thinking", action="store_true")
    parser.add_argument("--prompt-file", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    system_prefix = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else DEFAULT_SYSTEM_PREFIX
    concurrencies = tuple(int(x.strip()) for x in args.concurrencies.split(",") if x.strip())
    report = asyncio.run(
        run_benchmark(
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            system_prefix=system_prefix,
            max_tokens=args.max_tokens,
            concurrencies=concurrencies,
            requests_per_level=args.requests_per_level,
            disable_thinking=args.disable_thinking,
        )
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")


if __name__ == "__main__":
    main()
