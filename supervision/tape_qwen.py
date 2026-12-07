"""Qwen VL reads the tape, with the same prompt set the eval was scored on.

The local reader in ``supervision.tape_reader`` measures geometry: blade,
ladder, numbers, clip. This module asks a vision-language model the question the
crew actually asks -- "what does the blade say at the measurement point?" -- and
returns the answer in the verdict shape the tape endpoints already speak, so
``views.py`` can choose an engine without a second response contract.

The harness (prompt text, provider resolution, reply parser) is
``tools/qwen_tape.py``, loaded by path rather than copied: one prompt set, one
parser, and this reader answers with the prompt the field set was scored with.
``docs/TAPE_STUDIO.md`` is the rig; the harness is the same one.

The stored-photo route does not trust one answer. ``supervision.tape_lock``
applies the app's viewfinder rule -- three readings that agree within 15 mm
before a number counts -- to three looks at the same photo (``LOOKS``), because
one model answer is one frame's worth of evidence. The views' note says which
looks agreed, and a photo whose looks disagree comes back low-confidence rather
than as a number nobody checked.

Provider order, which is what makes "is it using Qwen?" answerable:

1. ``TAPE_PROVIDER`` when set (``qwen`` / ``openrouter`` / ``gemini``).
2. DashScope (``QWEN_API_KEY`` / ``DASHSCOPE_API_KEY``) when a key exists.
3. OpenRouter (``OPENROUTER_API_KEY``) -- it serves
   ``qwen/qwen3-vl-235b-a22b-instruct`` and is the route this checkout has a
   key for.
4. The harness's own ``auto`` (``AI_MEASURE_LLM_*`` override, then Gemini).

The CV reader stays the fallback: with no key at all the endpoint measures with
``tape_reader`` exactly as before, instead of answering "no API key" to a crew
standing in a trench. ``TAPE_ENGINE=qwen`` forces the model and answers 503
when no key is configured; ``TAPE_ENGINE=local`` keeps the CV reader even on a
host that has one.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import os
import threading
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
HARNESS = BACKEND / 'tools' / 'qwen_tape.py'

# v10 is the prompt this checkout measures with. The known field photo
# 20261124_140554 does not read 1041 mm at its pen cap: the cap sits at 37 in
# (94 cm), and 1041 mm is the 41 in / 104.06 cm mark about four inches past it,
# with no marker on it. That truth was corrected in the eval set's
# stamp-meta.json on 2026-12-02 (940 mm at the cap).
#
# Scored 2026-12-02 on the 12 labelled Eval_Set photos with this adapter and
# OpenRouter (qwen/qwen3-vl-235b-a22b-instruct): v10 5/12 ok, median error
# 38 mm; v13 4/12 ok, median error 398 mm. v13's unit bug is fixed (1030 mm on
# the 104 cm annotation photo, 414 mm on 41 cm), but its metre-mark rule makes
# it read past the pen cap (1016 mm on 140554) and it is 0.7-3.5 m out on five
# annotation photos. So v10 stays the default; v13 remains selectable with
# TAPE_PROMPT.
#
# v14 adds two field rules that v13 lacked: choose the blade the marker actually
# touches when a frame holds a second tape, a rule or a level, and read the
# blade where it crosses a rod or a wooden stick standing BEHIND it at that
# object's lowest point in the photo, not its middle or top. v15 adds that a
# metre mark and any bare anchor are ruler marks, never the answer. Scored
# 2026-12-02 on the same 12 labelled photos: v14 2/12 (median 303 mm), v15
# 2/12 (median 644 mm), against v10's 5/12 (median 38 mm) - so neither replaces
# v10 either. Six of the ten misses are the same point-location failures v10
# and v13 make (2000 and 1950 mm against a 500 and a 460 mm truth, 4800 against
# 1310, 482 against 1230), which no wording about blades or markers changes: the
# model reads a different part of the blade. The blade and lowest-point rules
# are correct field procedure, not a measured improvement.
PROMPT = os.getenv('TAPE_PROMPT', 'tape-v10')

# Optional cost control: without it the harness's own model is used.
MODEL = (os.getenv('TAPE_MODEL') or '').strip()

MAX_EDGE = 2000
JPEG_QUALITY = 90

# The viewfinder's lock compares frames that differ in framing and encode. A
# stored photo is one frame, so `supervision.tape_lock` asks the model three
# times, each look at a slightly different encode and scale -- the variation a
# second frame would have carried. The first look is the size the field numbers
# were measured at; the others are close enough to keep the digits legible.
LOOKS = ((MAX_EDGE, JPEG_QUALITY), (MAX_EDGE, 78), (1800, 86))

# One read at a time: a phone original peaks above 200 MB while it is resized
# and the free host has little to spare, so two concurrent reads would OOM it.
_READ_LOCK = threading.Lock()
_harness = None


def harness():
    """The tape harness module, loaded once and cached."""
    global _harness
    if _harness is None:
        spec = importlib.util.spec_from_file_location('qwen_tape', HARNESS)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _harness = module
    return _harness


def _env_or_file(name: str) -> str:
    """A provider key from the process, then from the repo's literal ``.env``."""
    value = (os.getenv(name) or '').strip()
    if value:
        return value
    try:
        return (harness()._env_file_key(name) or '').strip()
    except Exception:                                   # noqa: BLE001 - no key is not fatal
        return ''


def provider() -> str:
    """Which endpoint this reader calls, never guessing from a model name."""
    explicit = (os.getenv('TAPE_PROVIDER') or '').strip().lower()
    if explicit in ('qwen', 'dashscope'):
        return 'qwen'
    if explicit in ('openrouter', 'gemini', 'auto'):
        return explicit
    if _env_or_file('DASHSCOPE_API_KEY') or _env_or_file('QWEN_API_KEY'):
        return 'qwen'
    if _env_or_file('OPENROUTER_API_KEY'):
        return 'openrouter'
    return 'auto'


def config():
    """(provider, url, key, model), or None when no endpoint can be resolved.

    The Qwen routes are resolved here, not by the harness's ``config()``: the
    harness treats ``AI_MEASURE_LLM_URL``/``_MODEL`` as an override for every
    provider, so a checkout whose explicit override is Gemini would ask
    OpenRouter for ``gemini-3.5-flash-lite`` and call the Gemini URL with an
    OpenRouter key. A key and an endpoint have to stay paired.
    """
    name = provider()
    try:
        qwen = harness()
        if name == 'openrouter':
            key = _env_or_file('OPENROUTER_API_KEY')
            url = (os.getenv('OPENROUTER_BASE_URL') or '').strip() or qwen.OPENROUTER_URL
            return 'openrouter', url, key, MODEL or qwen.OPENROUTER_MODEL
        if name == 'qwen':
            key = (
                _env_or_file('DASHSCOPE_API_KEY')
                or _env_or_file('QWEN_API_KEY')
                or _env_or_file('AI_MEASURE_LLM_API_KEY')
            )
            url = (os.getenv('QWEN_BASE_URL') or '').strip() or qwen.QWEN_URL
            model = (
                MODEL
                or (os.getenv('QWEN_MODEL') or '').strip()
                or qwen.QWEN_MODEL
            )
            return 'qwen', url, key, model
        return qwen.config(name)
    except Exception:                                   # noqa: BLE001 - a refusal, not a 500
        return None


def key_available() -> bool:
    """True when an endpoint and a key are configured for the harness."""
    resolved = config()
    return bool(resolved and resolved[2])


def engine() -> str:
    """``qwen`` or ``local``, from ``TAPE_ENGINE`` and the configured key."""
    choice = (os.getenv('TAPE_ENGINE') or 'auto').strip().lower()
    if choice == 'local':
        return 'local'
    if choice == 'qwen':
        return 'qwen'
    return 'qwen' if key_available() else 'local'


def prepare(
    data: bytes, *, max_edge: int = MAX_EDGE, quality: int = JPEG_QUALITY
) -> bytes:
    """EXIF-correct, cap the long edge, encode JPEG.

    ``FeaturePhoto.MAX_BYTES`` is 10 MB, so a 4K original has to be resized
    before it is attached, not after. 2000 px is the harness's own MAX_EDGE:
    that is the size the field numbers were measured at.
    """
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert('RGB')
    image.thumbnail((max_edge, max_edge))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=quality)
    return buffer.getvalue()


def _data_url(data: bytes, look: int = 0) -> str:
    """One look at the photo as a data URL, from ``LOOKS``."""
    max_edge, quality = LOOKS[look % len(LOOKS)]
    return 'data:image/jpeg;base64,' + base64.b64encode(
        prepare(data, max_edge=max_edge, quality=quality)
    ).decode('ascii')


def _verdict(**overrides) -> dict:
    """A refusal-shaped verdict; callers override whatever they know."""
    base = {
        'usable': False,
        'stage': None,
        'reason': None,
        'reading_mm': None,
        'unit': 'mm',
        'reference_face': None,
        'label': None,
        'divisions_to_face': None,
        # The model answers about the whole frame, so there is no second
        # resolution to confirm a band: the reader reports the tape it saw.
        'blade_confirmed': True,
        'confidence': None,
        'low_confidence': False,
        'confidence_note': None,
        'model_confidence': None,
        'numbers': None,
        'notes': '',
        'caption': None,
        'engine': 'qwen_vl',
        'elapsed_ms': None,
        'model': None,
        'prompt': None,
        'provider': None,
        'clip': {'blade_confirmed': True, 'tape_angle_deg': None},
    }
    base.update(overrides)
    return base


def read_bytes(
    data: bytes, *, hint: str = '', prompt: str | None = None, look: int = 0
) -> dict:
    """Read one frame. ``data`` is raw photo bytes, ``hint`` a dimension label.

    ``look`` picks the encode from ``LOOKS``: look 0 is the canonical read, the
    others are the extra looks ``supervision.tape_lock`` compares against it.
    """
    if not data:
        return _verdict(stage='photo', reason='the photo is empty')

    resolved = config()
    if resolved is None:
        return _verdict(
            stage='provider',
            reason=(
                'no vision endpoint is configured: set QWEN_API_KEY or '
                'DASHSCOPE_API_KEY (or OPENROUTER_API_KEY / AI_MEASURE_LLM_*)'
            ),
        )
    provider_name, url, key, model = resolved
    if not key:
        return _verdict(
            stage='provider',
            provider=provider_name,
            reason=f'no API key for provider {provider_name}',
        )

    qwen = harness()
    name = prompt or PROMPT
    if name not in qwen.PROMPTS:
        return _verdict(
            stage='config',
            provider=provider_name,
            reason=f'unknown prompt {name!r}',
        )

    model = MODEL or model
    try:
        image_url = _data_url(data, look)
    except Exception as error:                          # noqa: BLE001 - a bad photo is a refusal
        return _verdict(
            stage='photo',
            provider=provider_name,
            reason=f'could not decode the photo: {error}',
        )

    with _READ_LOCK:
        try:
            reply, elapsed_ms = qwen.ask(
                url, key, model, image_url, hint, qwen.PROMPTS[name]
            )
        except qwen.ProviderError as error:
            # A busy model or an exhausted key is a refusal with a reason, not
            # a 500: the crew gets "try again" instead of a broken screen.
            return _verdict(
                stage='provider',
                provider=provider_name,
                reason=str(error),
                model=model,
                prompt=name,
            )
        except Exception as error:                      # noqa: BLE001 - one frame must not 500
            return _verdict(
                stage='provider',
                provider=provider_name,
                reason=str(error),
                model=model,
                prompt=name,
            )

    parsed = qwen.parse(reply)
    if parsed is None:
        return _verdict(
            stage='vision',
            provider=provider_name,
            reason='the model did not answer with JSON',
            notes=reply[:400],
            elapsed_ms=elapsed_ms,
            model=model,
            prompt=name,
        )

    reading_mm = parsed.get('answer_mm')
    if reading_mm is None or parsed.get('tape_visible') is False:
        return _verdict(
            stage='vision',
            provider=provider_name,
            reason=parsed.get('note') or 'the tape was not readable in this frame',
            numbers=parsed.get('numbers'),
            notes=parsed.get('note') or '',
            caption=parsed.get('caption'),
            model_confidence=parsed.get('confidence'),
            elapsed_ms=elapsed_ms,
            model=model,
            prompt=name,
        )

    reading_mm = float(reading_mm)
    if reading_mm <= 0:
        # A tape cannot read at or below zero: that is a misread, not a short
        # measurement (the CV reader's gate has the same rule).
        return _verdict(
            stage='reading',
            provider=provider_name,
            reason='the model read at or before the tape zero',
            numbers=parsed.get('numbers'),
            elapsed_ms=elapsed_ms,
            model=model,
            prompt=name,
        )

    confidence = parsed.get('confidence')
    try:
        confidence = round(float(confidence), 2)
    except (TypeError, ValueError):
        confidence = None
    low = confidence is not None and confidence < 0.5

    return _verdict(
        usable=True,
        reading_mm=reading_mm,
        unit='mm',
        numbers=parsed.get('numbers'),
        # The endpoint's clip summary speaks 'high'/'low'; the model's own
        # number is kept beside it for the form's confidence field.
        confidence='low' if low else 'high',
        low_confidence=low,
        confidence_note=(
            'the model reported low confidence in this read' if low else None
        ),
        model_confidence=confidence,
        notes=parsed.get('note') or '',
        caption=parsed.get('caption'),
        elapsed_ms=elapsed_ms,
        model=model,
        prompt=name,
        provider=provider_name,
    )
