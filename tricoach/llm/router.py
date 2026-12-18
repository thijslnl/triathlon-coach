"""Eén aanspreekpunt voor alle LLM-taken; alles gaat naar Claude (Anthropic).

Tot 29-09-2026 routeerde dit per taak tussen het lokale Ollama-model (gemma)
en Anthropic. Ollama is uitgefaseerd: elke taak gaat nu naar het standaard-
model uit ``llm.anthropic.model`` (Claude Sonnet 5.5), tenzij er per taak een
ander model (``task_models``) of plafond (``task_max_tokens``) is ingesteld.
De taaknamen (session_summary, qa_simple, body_trend, ...) blijven bestaan
voor precies die overrides en voor het log.

Een oude config met ``llm.ollama`` of ``llm.routing`` werkt nog; die secties
worden genegeerd.

Elke aanroep — succesvol of niet — wordt gelogd in memory/llm_log.md.
"""

from pathlib import Path

from tricoach.llm import anthropic_client
from tricoach.llm.anthropic_client import ImageInput
from tricoach.llm.log import log_call

PROVIDER = "anthropic"


class LLMRouter:
    """Eén aanspreekpunt voor alle LLM-vragen, met per-taak overrides."""

    def __init__(self, config: dict, memory_dir: Path):
        self.config = config["llm"]
        self.memory_dir = memory_dir

    def model_for(self, task: str) -> str:
        """Het model voor deze taak: een per-taak override
        (``anthropic.task_models``) of anders het standaardmodel."""
        cfg = self.config["anthropic"]
        return cfg.get("task_models", {}).get(task, cfg["model"])

    def _max_tokens(self, task: str) -> int:
        # Sonnet 5(.5) denkt standaard adaptief mee en besteedt daar een deel van
        # het budget aan, dus lange taken (advies, feedback) krijgen ruimer.
        cfg = self.config["anthropic"]
        return cfg.get("task_max_tokens", {}).get(task, cfg.get("max_tokens", 2000))

    def ask(self, task: str, prompt: str, system: str | None = None) -> str:
        """Stuur een prompt naar het model voor deze taak en log alles."""
        model = self.model_for(task)
        reply = anthropic_client.chat(
            model=model, prompt=prompt, system=system,
            max_tokens=self._max_tokens(task),
        )
        log_call(
            self.memory_dir, PROVIDER, model, task,
            prompt=(f"[system] {system}\n\n[user] {prompt}" if system else prompt),
            response=reply.text,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
        )
        return reply.text

    def ask_with_images(
        self, task: str, prompt: str, images: list[ImageInput], system: str | None = None
    ) -> str:
        """Zoals ``ask``, maar met afbeeldingen erbij (bijv. een weegschaal-
        screenshot). Wordt net als elke aanroep gelogd."""
        model = self.model_for(task)
        reply = anthropic_client.chat(
            model=model, prompt=prompt, system=system,
            max_tokens=self._max_tokens(task), images=images,
        )
        beeld = f"[+{len(images)} afbeelding(en)]"
        log_call(
            self.memory_dir, PROVIDER, model, task,
            prompt=(f"[system] {system}\n\n[user] {prompt}\n\n{beeld}"
                    if system else f"{prompt}\n\n{beeld}"),
            response=reply.text,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
            routing_note="met afbeelding(en)",
        )
        return reply.text
