"""Compatibility shim for the old single-shot model call.

The real work now lives in :mod:`board_agent.providers` (multi-provider) and
:mod:`board_agent.agent` (tool-calling loop).  This module keeps the previous
``infer(system, prompt, images)`` entry point working for external callers; the
Harness runner is still patched out and no host tool is ever exposed.
"""
from .providers import DshProvider, ProviderError


def infer(system, prompt, images):
    try:
        provider = DshProvider()
    except ProviderError as exc:
        raise RuntimeError(str(exc)) from exc
    turn = provider.complete(
        system,
        [{"role": "user", "text": prompt,
          "images": [item["data"] if isinstance(item, dict) else item
                     for item in (images or [])]}],
        [])
    return turn["text"]
