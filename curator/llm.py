"""Optional local LLM (Ollama) used to read messy audiobook folder/file names."""

from __future__ import annotations

import json
import logging

import requests

from .config import cfg

log = logging.getLogger("curator.llm")


def enabled() -> bool:
    return bool(cfg.ollama_url and cfg.ollama_model)


def ask_json(system: str, user: str, timeout: float = 180) -> dict | None:
    if not enabled():
        return None
    try:
        r = requests.post(f"{cfg.ollama_url}/api/chat", timeout=timeout, json={
            "model": cfg.ollama_model, "stream": False, "format": "json", "think": False,
            "options": {"temperature": 0, "num_ctx": 8192},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        })
        r.raise_for_status()
        return json.loads(r.json()["message"]["content"])
    except Exception as e:
        log.warning("LLM call failed: %s", e)
        return None
