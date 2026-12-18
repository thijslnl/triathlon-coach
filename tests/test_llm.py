"""Testscript voor de LLM-laag na het uitfaseren van Ollama.

Gebruik:  python tests/test_llm.py

Geen netwerk: ``anthropic.Anthropic`` wordt vervangen door een nep-client die
de verzoeken vastlegt. Test dat elke taak (ook de voormalige Ollama-taken)
naar Claude gaat, dat per-taak overrides werken, dat een oude config met
``ollama``/``routing`` nog werkt, en dat de screenshot als image-blok met het
juiste mediatype meegaat.
"""

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))


import base64
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

from tricoach import body
from tricoach.config import load_config
from tricoach.llm import anthropic_client
from tricoach.llm.router import LLMRouter

GESLAAGD, GEFAALD = [], []
VERZOEKEN: list[dict] = []
ANTWOORD = {"tekst": "ok", "stop": "end_turn"}
# Optioneel: een reeks stop_reasons voor opeenvolgende aanroepen (afgekapt-test).
STOP_REEKS: list[str] = []


def check(naam: str, voorwaarde: bool, toelichting: str = "") -> None:
    if voorwaarde:
        GESLAAGD.append(naam)
        print(f"  ✅ {naam}" + (f" — {toelichting}" if toelichting else ""))
    else:
        GEFAALD.append(naam)
        print(f"  ❌ {naam}" + (f" — {toelichting}" if toelichting else ""))


class _NepStream:
    def __init__(self, bericht):
        self.bericht = bericht

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.bericht


class _NepMessages:
    def stream(self, **kwargs):
        VERZOEKEN.append(kwargs)
        stop = STOP_REEKS.pop(0) if STOP_REEKS else ANTWOORD["stop"]
        tekst = "" if stop == "max_tokens" else ANTWOORD["tekst"]
        return _NepStream(SimpleNamespace(
            content=[SimpleNamespace(type="text", text=tekst)],
            stop_reason=stop,
            usage=SimpleNamespace(input_tokens=11, output_tokens=7),
        ))


class _NepClient:
    def __init__(self, *a, **k):
        self.messages = _NepMessages()


def _setup() -> Path:
    anthropic_client.anthropic.Anthropic = _NepClient
    os.environ.setdefault("ANTHROPIC_API_KEY", "test")
    return Path(tempfile.mkdtemp(prefix="tricoach_llm_test_"))


def test_alle_taken_naar_claude() -> None:
    print("\n== Alle taken naar Claude Sonnet 5.5 ==")
    mem = _setup()
    router = LLMRouter(load_config(), mem)
    taken = ["session_summary", "qa_simple", "qa_complex", "advice", "trends",
             "feedback", "body_trend", "body_extract", "nutrition_note"]
    for taak in taken:
        VERZOEKEN.clear()
        router.ask(taak, "vraag", system="sys")
        check(f"{taak} → claude-sonnet-5-5", VERZOEKEN[0]["model"] == "claude-sonnet-5-5",
              VERZOEKEN[0]["model"])
    log = (mem / "llm_log.md").read_text(encoding="utf-8")
    check("gelogd als anthropic", "— anthropic (claude-sonnet-5-5) — taak: session_summary" in log)
    check("geen ollama meer in het log", "ollama" not in log)


def test_overrides_en_oude_config() -> None:
    print("\n== Per-taak overrides; oude config met ollama/routing ==")
    mem = _setup()
    cfg = {"llm": {
        "ollama": {"host": "http://x:11434", "model": "gemma4:12b"},
        "routing": {"qa_simple": "ollama", "advice": "anthropic"},
        "anthropic": {"model": "claude-sonnet-5-5", "max_tokens": 1234,
                      "task_models": {"advice": "claude-opus-5"},
                      "task_max_tokens": {"advice": 8000}},
    }}
    router = LLMRouter(cfg, mem)
    VERZOEKEN.clear()
    router.ask("qa_simple", "vraag")
    check("oude routing 'ollama' wordt genegeerd → Claude",
          VERZOEKEN[0]["model"] == "claude-sonnet-5-5" and VERZOEKEN[0]["max_tokens"] == 1234)
    router.ask("advice", "vraag")
    check("task_models/task_max_tokens override",
          VERZOEKEN[1]["model"] == "claude-opus-5" and VERZOEKEN[1]["max_tokens"] == 8000)
    check("geen system-veld als er geen system is", "system" not in VERZOEKEN[0])


def test_screenshot_met_vision() -> None:
    print("\n== Screenshot-extractie via Claude vision ==")
    mem = _setup()
    router = LLMRouter(load_config(), mem)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    ANTWOORD["tekst"] = 'Hier: {"weight_kg": 80.4, "fat_pct": "18,5", "waist_cm": 85, "onzin": 1}'
    VERZOEKEN.clear()
    uit = body.extract_from_screenshot(router, png)
    inhoud = VERZOEKEN[0]["messages"][0]["content"]
    check("afbeelding vóór de tekst", inhoud[0]["type"] == "image" and inhoud[-1]["type"] == "text")
    check("base64 + image/png", inhoud[0]["source"] == {
        "type": "base64", "media_type": "image/png",
        "data": base64.b64encode(png).decode("ascii")})
    check("alleen weegschaalvelden, geen buikomtrek of onzin",
          uit == {"weight_kg": 80.4}, f"{uit}")
    VERZOEKEN.clear()
    body.extract_from_screenshot(router, jpg)
    check("JPEG → image/jpeg",
          VERZOEKEN[0]["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg")
    try:
        body.extract_from_screenshot(router, b"GIF89a....")
        check("onbekend formaat geweigerd", False)
    except ValueError:
        check("onbekend formaat geweigerd", True)
    check("gelogd met afbeelding",
          "[+1 afbeelding(en)]" in (mem / "llm_log.md").read_text(encoding="utf-8"))
    ANTWOORD["tekst"] = "ok"


def test_fouten() -> None:
    print("\n== Foutafhandeling ==")
    mem = _setup()
    router = LLMRouter(load_config(), mem)
    ANTWOORD["stop"] = "refusal"
    try:
        router.ask("advice", "vraag")
        check("refusal → AnthropicError", False)
    except anthropic_client.AnthropicError:
        check("refusal → AnthropicError", True)
    ANTWOORD["stop"] = "end_turn"
    sleutel = os.environ.pop("ANTHROPIC_API_KEY")
    try:
        router.ask("advice", "vraag")
        check("zonder API-key → duidelijke fout", False)
    except anthropic_client.AnthropicError as e:
        check("zonder API-key → duidelijke fout", ".env" in str(e))
    finally:
        os.environ["ANTHROPIC_API_KEY"] = sleutel
    print("  -- afgekapt antwoord (max_tokens) --")
    VERZOEKEN.clear()
    STOP_REEKS[:] = ["max_tokens", "end_turn"]
    tekst = router.ask("feedback", "vraag")
    check("afgekapt → tweede poging met dubbel plafond lukt",
          tekst == "ok" and [v["max_tokens"] for v in VERZOEKEN] == [16000, 32000],
          f"{[v['max_tokens'] for v in VERZOEKEN]}")
    log = (mem / "llm_log.md").read_text(encoding="utf-8")
    check("tokens van beide pogingen in het log", "prompt 22, antwoord 14" in log)
    VERZOEKEN.clear()
    STOP_REEKS[:] = ["max_tokens", "max_tokens"]
    try:
        router.ask("feedback", "vraag")
        check("twee keer afgekapt → duidelijke fout i.p.v. leeg vak", False)
    except anthropic_client.AnthropicError as e:
        check("twee keer afgekapt → duidelijke fout i.p.v. leeg vak", "afgekapt" in str(e))
    ANTWOORD["tekst"] = "   "
    try:
        router.ask("advice", "vraag")
        check("leeg antwoord → fout", False)
    except anthropic_client.AnthropicError:
        check("leeg antwoord → fout", True)
    ANTWOORD["tekst"] = "ok"
    from tricoach.llm.observations import SYSTEM  # noqa: F401 — import blijft werken
    check("observatie-module importeert zonder ollama_client", True)


def main() -> int:
    print("LLM-laag (alleen Claude) — tests")
    for test in (test_alle_taken_naar_claude, test_overrides_en_oude_config,
                 test_screenshot_met_vision, test_fouten):
        test()
    print(f"\n{'=' * 60}")
    print(f"{len(GESLAAGD)} geslaagd, {len(GEFAALD)} gefaald")
    for naam in GEFAALD:
        print(f"  ❌ {naam}")
    return 1 if GEFAALD else 0


if __name__ == "__main__":
    sys.exit(main())
