"""One call to the Ollama vision model - through LangChain (ChatOllama), with transport retry and logging.

EXTRACTION_ENGINE=httpx switches back to the direct HTTP call (same payload), e.g. for a quick rollback.
Returns the same shape as Ollama's /api/chat so vlm.py does not care which engine answered.
"""
from __future__ import annotations

import logging
import time

import httpx

log = logging.getLogger("clearmatch.extraction")

try:
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_ollama import ChatOllama
    from pydantic import PrivateAttr
except ImportError:                                  # the app must still start before `pip install`
    ChatOllama = None
else:
    class _QwenChatOllama(ChatOllama):
        """qwen3-vl often returns its whole answer in Ollama's `thinking` field even with think=False.
        ChatOllama throws that field away when reasoning=False, so it is collected here."""

        _thinking: list = PrivateAttr(default_factory=list)

        def _create_chat_stream(self, messages, stop=None, **kwargs):
            for part in super()._create_chat_stream(messages, stop, **kwargs):
                if not isinstance(part, str):
                    self._thinking.append((part.get("message") or {}).get("thinking") or "")
                yield part


class ModelUnreachable(ConnectionError):
    """Ollama cannot be reached - trying a smaller prompt would not help."""


def _data_url(image_b64: str) -> str:
    kind = "jpeg" if image_b64.startswith("/9j/") else "png"
    return f"data:image/{kind};base64,{image_b64}"


def _langchain(cfg, prompt, images, num_predict, fmt, system) -> dict:
    llm = _QwenChatOllama(model=cfg.model_vlm, base_url=cfg.ollama_url.rstrip("/"), temperature=0,
                     num_ctx=cfg.num_ctx, num_predict=num_predict, reasoning=False, keep_alive="30m",
                     format=fmt, client_kwargs={"timeout": cfg.vlm_timeout, "trust_env": False})
    messages = [SystemMessage(content=system)] if system else []
    messages.append(HumanMessage(content=[{"type": "text", "text": prompt}]
                                 + [{"type": "image_url", "image_url": _data_url(i)} for i in images]))
    msg = llm.invoke(messages)
    meta = msg.response_metadata or {}
    content = msg.content if isinstance(msg.content, str) else "".join(
        p.get("text", "") if isinstance(p, dict) else str(p) for p in msg.content)
    return {"message": {"content": content, "thinking": "".join(llm._thinking)},
            "done_reason": meta.get("done_reason"), "prompt_eval_count": meta.get("prompt_eval_count"),
            "eval_count": meta.get("eval_count")}


def _direct(cfg, prompt, images, num_predict, fmt, system) -> dict:
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": prompt, "images": images})
    payload = {"model": cfg.model_vlm, "messages": messages, "stream": False, "think": False, "keep_alive": "30m",
               "options": {"temperature": 0, "num_ctx": cfg.num_ctx, "num_predict": num_predict}}
    if fmt:
        payload["format"] = fmt
    r = httpx.post(f"{cfg.ollama_url.rstrip('/')}/api/chat", json=payload, timeout=cfg.vlm_timeout, trust_env=False)
    r.raise_for_status()
    return r.json()


def _transient(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(exc, (ConnectionError, httpx.ConnectError, httpx.RemoteProtocolError)) or status in (502, 503, 504)


def chat(cfg, prompt: str, images: list[str], num_predict: int, fmt=None, system: str | None = None) -> dict:
    """fmt: None, "json" or a JSON-schema dict. Connection problems are retried; a read timeout is not."""
    engine = _langchain if cfg.extraction_engine == "langchain" and ChatOllama is not None else _direct
    if cfg.extraction_engine == "langchain" and ChatOllama is None:
        log.warning("langchain-ollama is not installed - using the direct Ollama call (pip install -r requirements.txt)")
    for attempt in range(cfg.llm_max_retries + 1):
        started = time.monotonic()
        try:
            data = engine(cfg, prompt, images, num_predict, fmt, system)
        except Exception as exc:
            log.warning("model call failed (try %d/%d, %.1fs): %s: %s", attempt + 1, cfg.llm_max_retries + 1,
                        time.monotonic() - started, type(exc).__name__, exc)
            if not _transient(exc):
                raise
            if attempt >= cfg.llm_max_retries:
                raise ModelUnreachable(f"Ollama not reachable at {cfg.ollama_url}: {exc}") from exc
            time.sleep(cfg.llm_retry_wait * (attempt + 1))
            continue
        used = data.get("prompt_eval_count") or 0
        log.info("model call ok: %.1fs, images=%d, prompt_tokens=%s, answer_tokens=%s, done=%s, format=%s",
                 time.monotonic() - started, len(images), used or "?", data.get("eval_count") or "?",
                 data.get("done_reason"), "schema" if isinstance(fmt, dict) else fmt or "none")
        if used and used + num_predict > cfg.num_ctx:
            log.warning("prompt (%d tokens) + answer budget (%d) exceeds NUM_CTX=%d - input may be cut; "
                        "raise NUM_CTX or lower IMAGE_LONG_SIDE", used, num_predict, cfg.num_ctx)
        return data
    raise AssertionError("unreachable")
