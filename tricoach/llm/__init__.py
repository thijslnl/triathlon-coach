"""LLM-laag: alle taken gaan naar de Anthropic API (Ollama uitgefaseerd 29-09-2026).

Gebruik: maak één ``LLMRouter`` (zie ``router.py``) en stel vragen per taak::

    router = LLMRouter(config, memory_dir)
    antwoord = router.ask("session_summary", prompt)

Het model staat in config.yaml onder ``llm.anthropic.model``; per taak afwijken
kan met ``task_models`` en ``task_max_tokens``.
Elke aanroep wordt gelogd in memory/llm_log.md.
"""

from tricoach.llm.router import LLMRouter

__all__ = ["LLMRouter"]
