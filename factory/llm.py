"""Minimal OpenAI-compatible chat client with retries, token/latency stats and JSON validation."""
import json
import logging
import os
import re
import time

import requests
from pydantic import BaseModel, ValidationError

LOG = logging.getLogger("factory")
STATS = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "latency_sec": 0.0, "estimated": 0}
TIMEOUT = int(os.getenv("LLM_TIMEOUT_SEC", "900"))  # whole reply must arrive in time: ~12-15 tokens/s on shared GPUs
PROMPT_DIR = None  # set by run.py: every prompt + reply is saved here (factory-logs/<run>/llm/)


def chat(messages: list[dict], temperature: float = 0.1, tag: str = "chat") -> str:
    url = os.environ["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {os.getenv('LLM_API_KEY', '')}"}
    body = {"model": os.environ["LLM_MODEL"], "messages": messages, "temperature": temperature}
    for attempt in range(4):
        start = time.time()
        try:
            r = requests.post(url, json=body, headers=headers, timeout=TIMEOUT)
            r.raise_for_status()
            data = r.json()
            content = data["choices"][0]["message"]["content"] or ""
            break
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            LOG.warning("LLM attempt %d failed: %s", attempt + 1, e)
            if attempt == 3:
                raise RuntimeError(f"LLM call failed after 4 attempts: {e}") from e
            time.sleep(int(os.getenv("LLM_RETRY_SEC", "10")) * (attempt + 1))  # 502/503 = GPU busy: wait 10s, 20s, 30s
    latency = time.time() - start
    usage = data.get("usage") or {}
    if usage.get("prompt_tokens") is None:
        STATS["estimated"] += 1
    STATS["calls"] += 1
    STATS["prompt_tokens"] += usage.get("prompt_tokens") or sum(len(m["content"]) for m in messages) // 4
    STATS["completion_tokens"] += usage.get("completion_tokens") or len(content) // 4
    STATS["latency_sec"] = round(STATS["latency_sec"] + latency, 2)
    LOG.info("llm call #%d [%s] %.1fs prompt~%s completion~%s", STATS["calls"], tag, latency,
             usage.get("prompt_tokens", "est"), usage.get("completion_tokens", "est"))
    if PROMPT_DIR:
        PROMPT_DIR.mkdir(parents=True, exist_ok=True)
        log = "".join(f"## {m['role']}\n\n{m['content']}\n\n" for m in messages) + f"## reply ({latency:.1f}s)\n\n{content}\n"
        (PROMPT_DIR / f"{STATS['calls']:04d}-{tag}.md").write_text(log, encoding="utf-8")
    return content


def extract_json(text: str) -> str:
    """Strip <think> blocks and ``` fences, then cut to the outermost JSON object."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start != -1 and end > start else text


def chat_json(messages: list[dict], model: type[BaseModel], tag: str = "chat") -> BaseModel:
    schema = json.dumps(model.model_json_schema())
    msgs = messages + [{"role": "user", "content":
                        f"Respond with ONLY a JSON object (no prose, no fences) matching this JSON schema:\n{schema}"}]
    for attempt in range(2):
        raw = chat(msgs, tag=tag)
        try:  # strict=False: accept raw newlines/tabs inside strings, a common slip of smaller models
            return model.model_validate(json.loads(extract_json(raw), strict=False))
        except (ValidationError, ValueError) as e:
            LOG.warning("invalid JSON from LLM (attempt %d): %s", attempt + 1, str(e)[:300])
            if attempt == 1:
                raise RuntimeError(f"LLM returned invalid JSON twice: {e}") from e
            msgs = msgs + [{"role": "assistant", "content": raw},
                           {"role": "user", "content": f"That JSON was invalid:\n{e}\nReturn ONLY the corrected JSON object."}]
