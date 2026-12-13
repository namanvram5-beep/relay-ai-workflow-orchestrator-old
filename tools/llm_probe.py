#!/usr/bin/env python3
"""Standalone check that an OpenAI-compatible model endpoint really answers.

    python tools/llm_probe.py --base-url http://127.0.0.1:11434/v1 --model qwen2.5:1.5b
"""

import argparse
import json
import time

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
ap.add_argument("--model", default="qwen2.5:1.5b")
ap.add_argument("--api-key", default="ollama")
ap.add_argument("--timeout", type=float, default=300)
a = ap.parse_args()

prompt = 'Reply with only this JSON object and nothing else: {"ok": true}'
for i in (1, 2):  # the first call includes model load time
    t = time.time()
    try:
        r = httpx.post(f"{a.base_url.rstrip('/')}/chat/completions", timeout=a.timeout,
                       headers={"Authorization": f"Bearer {a.api_key}"},
                       json={"model": a.model, "temperature": 0, "messages": [{"role": "user", "content": prompt}]})
        body = r.json()
        content = body["choices"][0]["message"]["content"]
        print(f"call {i}: {time.time() - t:.1f}s status={r.status_code} model={body.get('model')} "
              f"usage={json.dumps(body.get('usage'))} content={content!r}")
    except Exception as e:
        print(f"call {i}: FAILED after {time.time() - t:.1f}s: {type(e).__name__}: {e}")
