"""Client voor de Anthropic API — sinds 29-09-2026 het enige LLM van de app.

Het lokale Ollama-model (gemma) is uitgefaseerd; alle taken, ook de korte
observaties en het uitlezen van een weegschaal-screenshot, gaan naar Claude.

De API-key komt uit de environment variable ANTHROPIC_API_KEY — nooit
hardcoden. De SDK leest die zelf; wij geven alleen een duidelijke foutmelding
als hij ontbreekt.
"""

import os
from dataclasses import dataclass

import anthropic


@dataclass
class LLMReply:
    """Antwoord van een model, met tokenaantallen voor het log."""

    text: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass
class ImageInput:
    """Een afbeelding als base64 (zonder regelafbrekingen) plus mediatype."""

    data: str
    media_type: str = "image/png"


# Bovengrens voor de automatische tweede poging bij een afgekapt antwoord.
MAX_TOKENS_CEILING = 32000


class AnthropicError(RuntimeError):
    """Anthropic API niet beschikbaar of aanroep mislukt."""


def chat(
    model: str,
    prompt: str,
    system: str | None = None,
    max_tokens: int = 2000,
    images: list[ImageInput] | None = None,
) -> LLMReply:
    """Stuur één prompt (optioneel met afbeeldingen) naar de Anthropic API."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise AnthropicError(
            "ANTHROPIC_API_KEY is niet gezet. Zet hem in .env en herstart de app."
        )

    if images:
        # Afbeeldingen vóór de tekst: zo leest Claude de vraag met het beeld al in context.
        content: str | list = [
            {"type": "image",
             "source": {"type": "base64", "media_type": im.media_type, "data": im.data}}
            for im in images
        ] + [{"type": "text", "text": prompt}]
    else:
        content = prompt

    client = anthropic.Anthropic()
    kwargs = {"system": system} if system else {}
    messages = [{"role": "user", "content": content}]
    try:
        response = _stream(client, model, messages, max_tokens, kwargs)
        in_tok, uit_tok = response.usage.input_tokens, response.usage.output_tokens
        # Sonnet 5(.5) denkt adaptief mee; bij een grote context kan het denkwerk het
        # hele plafond opmaken, waarna er geen (of afgekapte) tekst overblijft.
        # Dat gaf sinds augustus geregeld een leeg feedbackvak. Eén nieuwe
        # poging met dubbel plafond; lukt dat niet, dan een duidelijke fout.
        if response.stop_reason == "max_tokens" and max_tokens < MAX_TOKENS_CEILING:
            response = _stream(client, model, messages,
                               min(max_tokens * 2, MAX_TOKENS_CEILING), kwargs)
            in_tok += response.usage.input_tokens
            uit_tok += response.usage.output_tokens
    except anthropic.APIError as e:
        raise AnthropicError(f"Anthropic API-aanroep mislukt: {e}") from e

    if response.stop_reason == "refusal":
        raise AnthropicError("Claude weigerde dit verzoek (stop_reason: refusal).")
    if response.stop_reason == "max_tokens":
        raise AnthropicError(
            "Het antwoord liep tegen het tokenplafond aan en is afgekapt; verhoog "
            "llm.anthropic.task_max_tokens voor deze taak in config.yaml.")
    text = "".join(b.text for b in response.content if b.type == "text")
    if not text.strip():
        raise AnthropicError("Claude gaf een leeg antwoord.")
    return LLMReply(text=text.strip(), prompt_tokens=in_tok, completion_tokens=uit_tok)


def _stream(client, model: str, messages: list, max_tokens: int, kwargs: dict):
    """Eén aanroep via streaming: bij een hoog plafond voorkomt dat HTTP-
    time-outs (de SDK weigert grote non-streaming verzoeken)."""
    with client.messages.stream(model=model, max_tokens=max_tokens,
                                messages=messages, **kwargs) as stream:
        return stream.get_final_message()
