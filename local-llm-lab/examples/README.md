# Local LLM Minimal Examples

Self-contained Python scripts illustrating model download, OpenAI-compatible chat, SSE streaming, tool-calling loops, and Prefix Caching verification without hidden framework wrappers.

| Script | Purpose | Dependencies |
| --- | --- | --- |
| `00_download_model.py` | Download `Qwen2.5-1.5B-Instruct` via ModelScope | `modelscope-hub` |
| `00_download_7b_awq.py` | Download 7B AWQ quantized weights | `modelscope-hub` |
| `01_chat.py` | Basic non-streaming `/v1/chat/completions` request | Python stdlib only |
| `02_stream.py` | SSE streaming delta parsing with TTFT & throughput timing | Python stdlib only |
| `03_tool_call.py` | Function schema declaration, tool execution, and second-turn synthesis | Python stdlib only |
| `04_prefix_cache.py` | Cold vs. warm repeated-prefix TTFT comparison | Python stdlib only |
| `05_context_and_tool_check.py` | Multi-turn context window & tool-calling stability probe | Python stdlib only |

## Running

Start the local vLLM server (`bash ../serve.sh`, listening on `http://127.0.0.1:8000`), then run from `local-llm-lab/`:

```bash
python examples/01_chat.py
python examples/02_stream.py
python examples/03_tool_call.py
python examples/04_prefix_cache.py
```
