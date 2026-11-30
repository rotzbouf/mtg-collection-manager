"""Shared OCR → Scryfall card resolution pipeline.

Used by both the Discord bot (cogs/scan.py) and the desktop scanner widget
so the resolution logic lives in exactly one place.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
from typing import TYPE_CHECKING, Optional

from core.sanitize import sanitize_text

if TYPE_CHECKING:
    from core.scanner.debug import ScanTrace
    from core.scryfall import ScryfallClient

logger = logging.getLogger(__name__)

# Minimum fuzzy-match ratio to call a name "confirmed" on top of a collector hit
_NAME_CONFIRM_RATIO = 0.55
# Minimum ratio to accept an autocomplete candidate as an OCR correction
_AUTOCORRECT_MIN_RATIO = 0.65


def _run_ocr_sync(image_bytes: bytes) -> tuple[Optional[str], dict]:
    """Run name OCR and footer OCR sequentially in a worker thread.

    EasyOCR is not thread-safe for concurrent calls, so both extractions
    are serialised inside the same thread invocation.
    """
    from core import scanner as sc

    extracted_name = sc.extract_name(image_bytes)
    collector_info = sc.extract_collector_info(image_bytes) or {}
    return extracted_name, collector_info


def _run_ocr_sync_traced(
    image_bytes: bytes,
) -> tuple[Optional[str], dict, "ScanTrace"]:
    """Like _run_ocr_sync but activates a shared ScanTrace for the whole call."""
    from core import scanner as sc
    from core.scanner.debug import _current_trace, ScanTrace, SCAN_DEBUG_LOG

    trace = ScanTrace()
    token = _current_trace.set(trace)
    try:
        extracted_name = sc.extract_name(image_bytes)
        trace.extracted_name = extracted_name
        collector_info = sc.extract_collector_info(image_bytes) or {}
    finally:
        _current_trace.reset(token)

    trace.log()
    if SCAN_DEBUG_LOG:
        trace.write_to_file(SCAN_DEBUG_LOG)
    return extracted_name, collector_info, trace


def _fuzzy_ratio(a: str, b: str) -> float:
    """Case-fold and normalise both strings before sequence matching."""
    a_n = sanitize_text(a, max_len=200).lower()
    b_n = sanitize_text(b, max_len=200).lower()
    return difflib.SequenceMatcher(None, a_n, b_n).ratio()


async def _autocomplete_correct(
    scryfall: "ScryfallClient", ocr_name: str
) -> Optional[str]:
    """Find the closest real card name for a noisy OCR string via Scryfall autocomplete.

    Tries the full OCR text, then drops the last word (often garbled), then the
    first word alone.  Scores every returned candidate with _fuzzy_ratio and
    returns the best one if it clears _AUTOCORRECT_MIN_RATIO, else None.
    """
    words = ocr_name.split()
    prefixes: list[str] = [ocr_name]
    if len(words) > 1:
        prefixes.append(" ".join(words[:-1]))  # last word is most error-prone
    if words:
        prefixes.append(words[0])              # first word is usually cleanest

    best_name: Optional[str] = None
    best_ratio = 0.0
    seen: set[str] = set()

    for prefix in prefixes:
        prefix = prefix.strip()
        if len(prefix) < 3:
            continue
        for candidate in await scryfall.autocomplete(prefix):
            if candidate in seen:
                continue
            seen.add(candidate)
            ratio = _fuzzy_ratio(ocr_name, candidate)
            if ratio > best_ratio:
                best_ratio = ratio
                best_name = candidate

    if best_name and best_ratio >= _AUTOCORRECT_MIN_RATIO:
        return best_name
    return None


async def _resolve_from_ocr_results(
    scryfall: "ScryfallClient",
    extracted_name: Optional[str],
    collector_info: dict,
) -> tuple[Optional[dict], str, list[str], Optional[str], dict]:
    """Scryfall resolution given already-extracted OCR results.

    Shared by resolve_scan and resolve_scan_traced to avoid running OCR twice.
    """
    # ── Collector match (exact set + number → Scryfall) ───────────────────
    collector_card: Optional[dict] = None
    collector_lang_fallback = False
    if collector_info.get("set_code") and collector_info.get("collector_number"):
        clang = collector_info.get("language") or "en"
        collector_card = await scryfall.get_by_collector(
            collector_info["set_code"], collector_info["collector_number"], clang
        )
        if not collector_card and clang != "en":
            collector_card = await scryfall.get_by_collector(
                collector_info["set_code"], collector_info["collector_number"], "en"
            )
            if collector_card:
                collector_lang_fallback = True

    # ── OCR name match (only when collector lookup failed) ────────────────
    ocr_card: Optional[dict] = None
    ocr_lang = "unknown"
    ocr_lang_fallback = False
    corrected_name: Optional[str] = None
    if extracted_name and not collector_card:
        set_hint = collector_info.get("set_code")
        ocr_card, ocr_lang = await scryfall.resolve_card(
            extracted_name, set_code=set_hint
        )
        if not ocr_card and set_hint:
            ocr_card, ocr_lang = await scryfall.resolve_card(extracted_name)
        if not ocr_card:
            corrected_name = await _autocomplete_correct(scryfall, extracted_name)
            if corrected_name:
                logger.debug("OCR autocorrect: %r → %r", extracted_name, corrected_name)
                ocr_card, ocr_lang = await scryfall.resolve_card(
                    corrected_name, set_code=set_hint
                )
        # resolve_card always tries German first; if it returned "en" the
        # German lookup failed and English was used as a fallback.
        if ocr_card and ocr_lang == "en":
            ocr_lang_fallback = True

    footer_lang = collector_info.get("language")
    method_parts: list[str] = []

    if collector_card:
        detected_lang = footer_lang or "en"
        set_info = (
            f'{collector_info["set_code"]} #{collector_info["collector_number"]}'
        )
        method_parts.append(f"collector [{set_info}]")
        if collector_lang_fallback:
            method_parts.append(f"lang fallback: {clang} → en")
        if extracted_name:
            en = collector_card.get("name_en", "")
            de = collector_card.get("name_de") or collector_card.get("printed_name", "")
            ratio = max(
                _fuzzy_ratio(extracted_name, en),
                _fuzzy_ratio(extracted_name, de) if de else 0.0,
            )
            if ratio >= _NAME_CONFIRM_RATIO:
                method_parts.append(
                    f'name confirmed: "{extracted_name}" ({ratio:.0%})'
                )
            else:
                logger.debug(
                    "Collector/name mismatch: OCR=%r vs %r (ratio=%.2f)",
                    extracted_name, en, ratio,
                )
                method_parts.append(
                    f'OCR: "{extracted_name}" (differs {ratio:.0%})'
                )
        return collector_card, detected_lang, method_parts, extracted_name, collector_info

    if ocr_card:
        detected_lang = footer_lang or (ocr_lang if ocr_lang != "unknown" else "en")
        if corrected_name:
            method_parts.append(
                f'OCR [{ocr_lang}]: "{extracted_name}" → autocorrected to "{corrected_name}"'
            )
        else:
            method_parts.append(f'OCR [{ocr_lang}]: "{extracted_name}"')
        if ocr_lang_fallback:
            method_parts.append("lang fallback: de → en")
        if footer_lang:
            method_parts.append(f"lang: {footer_lang} (footer)")
        return ocr_card, detected_lang, method_parts, extracted_name, collector_info

    return None, "en", [], extracted_name, collector_info


async def resolve_scan(
    scryfall: "ScryfallClient",
    image_bytes: bytes,
) -> tuple[Optional[dict], str, list[str], Optional[str], dict]:
    """Full scan pipeline: OCR then Scryfall lookup.

    Returns a 5-tuple:
        card           — resolved Scryfall card dict, or None on failure
        detected_lang  — language code ('en', 'de', …)
        method_parts   — human-readable list of how the match was made
        extracted_name — raw OCR name string (may be None)
        collector_info — dict with set_code, collector_number, language keys
    """
    extracted_name, collector_info = await asyncio.to_thread(
        _run_ocr_sync, image_bytes
    )
    logger.debug("OCR name: %r  footer: %s", extracted_name, collector_info)
    return await _resolve_from_ocr_results(scryfall, extracted_name, collector_info)


async def resolve_scan_traced(
    scryfall: "ScryfallClient",
    image_bytes: bytes,
) -> tuple[Optional[dict], str, list[str], Optional[str], dict, "ScanTrace"]:
    """Full scan pipeline, same as resolve_scan but also returns a ScanTrace.

    The 6th element is the ScanTrace capturing OCR confidence and all
    processing steps for this scan.  Set SCAN_DEBUG_LOG=<path> to also
    append a JSON-lines record to a file.
    """
    from core.scanner import ScanTrace  # noqa: F401 — type annotation only

    extracted_name, collector_info, trace = await asyncio.to_thread(
        _run_ocr_sync_traced, image_bytes
    )
    logger.info(
        "Scan OCR: name=%r  footer=%s  engine=%s  conf=%.2f",
        extracted_name, collector_info, trace.engine, trace.name_confidence,
    )
    card, detected_lang, method_parts, _n, _f = await _resolve_from_ocr_results(
        scryfall, extracted_name, collector_info
    )
    return card, detected_lang, method_parts, extracted_name, collector_info, trace


def no_match_message(extracted_name: Optional[str], collector_info: dict) -> str:
    """Human-readable reason why a scan produced no card match."""
    from core import scanner as sc

    if not sc.ocr_available():
        return "OCR not available. Use the manual name field or `/add` instead."
    if collector_info.get("set_code") and collector_info.get("collector_number"):
        return (
            f'Collector info read ({collector_info["set_code"]} '
            f'#{collector_info["collector_number"]}) but no Scryfall match. '
            f"Enter the name manually."
        )
    if extracted_name:
        return (
            f'Could not match **"{extracted_name}"** on Scryfall. '
            f"Enter the name manually."
        )
    return "Could not read the card. Enter the name manually."
