"""The viewfinder's lock rule, applied to one stored photo.

The app's live screen (``FTTH_SURVEY_APP/fibre-mobile/lib/api/tapeLock.ts``)
never trusts a single frame: it polls the reader and settles only when
``LOCK_FRAMES`` readings in a row agree within ``LOCK_TOLERANCE_MM``. That is
the method the crew confirmed reads near-accurately in the field, and it is not
the app doing the imaging -- it is a rule about when one answer is evidence.

A stored photo is one frame, so the stored-photo route applies the same rule to
three independent looks at the same image (``tape_qwen.LOOKS``): one model
answer is one frame's worth of evidence, and the number the engineer saves
should have survived the agreement test the overlay applies. A refused look
clears the run and a jump cannot lock on the looks before it, exactly as in the
TypeScript -- the shutter's number and the overlay's locked number must be
decided the same way.
"""

from __future__ import annotations

import math
import time

# The app's contract, mirrored: three frames that agree within 15 mm lock.
LOCK_FRAMES = 3
LOCK_TOLERANCE_MM = 15.0

# One look per refused frame, but bounded: the viewfinder polls for ever, a
# request cannot. Past this the answer is the best-supported reading, marked
# low-confidence with the spread in its note.
MAX_READS = LOCK_FRAMES + 2

# The app aborts a stored-photo read after 120 s (``TAPE_TIMEOUT_MS``). Three
# reads of a field photo take ~70 s at the median, but a loaded host can spend
# 50 s on one, so the lock stops asking before the client gives up: a
# low-confidence number beats a timeout that loses the read.
BUDGET_S = 100.0


def next_lock(
    streak: list[float],
    mm: float | None,
    *,
    frames: int = LOCK_FRAMES,
    tolerance: float = LOCK_TOLERANCE_MM,
) -> tuple[list[float], dict | None]:
    """One look of the lock rule: (streak, lock), lock set on the agreeing look.

    ``mm`` is a usable reading, or None for a look the reader refused. A
    refusal clears the run, so the looks that lock are consecutive; a jump
    keeps the streak but cannot lock until the last ``frames`` agree again.
    """
    if mm is None or not math.isfinite(mm):
        return [], None
    nxt = (list(streak) + [float(mm)])[-frames:]
    if len(nxt) < frames:
        return nxt, None
    if max(nxt) - min(nxt) > tolerance:
        return nxt, None
    return nxt, {'mm': float(mm), 'frames': len(nxt)}


def _reading_mm(reading: dict) -> float | None:
    if not reading.get('usable'):
        return None
    try:
        mm = float(reading.get('reading_mm'))
    except (TypeError, ValueError):
        return None
    return mm if math.isfinite(mm) else None


def read_locked(
    read_once,
    *,
    frames: int = LOCK_FRAMES,
    tolerance: float = LOCK_TOLERANCE_MM,
    max_reads: int = MAX_READS,
    budget_s: float | None = None,
) -> tuple[dict, dict | None]:
    """Read until ``frames`` usable answers agree, or the looks run out.

    ``read_once(look)`` returns one reader verdict (the shape
    ``tape_qwen.read_bytes`` returns); ``look`` is the index of the look, so the
    caller can vary the encode or the scale the way a new frame would. Returns
    ``(reading, lock)``: ``reading`` is what the endpoint should answer with,
    ``lock`` the agreement summary (None when the looks never agreed).
    """
    streak: list[float] = []
    readings: list[dict] = []
    last: dict | None = None
    started = time.monotonic()

    for look in range(max(1, max_reads)):
        if look and budget_s is not None and time.monotonic() - started >= budget_s:
            break
        reading = read_once(look)
        last = reading
        readings.append(reading)
        streak, lock = next_lock(
            streak, _reading_mm(reading), frames=frames, tolerance=tolerance
        )
        if lock:
            locked = dict(reading)
            locked['lock'] = {
                **lock,
                'reads': [
                    mm for mm in (_reading_mm(row) for row in readings) if mm is not None
                ],
            }
            return locked, locked['lock']

    usable = [_reading_mm(row) for row in readings]
    usable = [mm for mm in usable if mm is not None]
    if not usable:
        # Nothing was read at all: answer with the last refusal, which carries
        # the stage and the reason the frame could not be read.
        return last or {'usable': False, 'stage': 'reader', 'reason': 'no reading'}, None

    # The rule did not lock, but a refusal is not the answer it earns: a look
    # one reading divides the others, so the reading with the most support is
    # the best this photo has, handed over marked low-confidence.
    _, _, best_mm = max(
        (
            sum(1 for other in usable if abs(other - mm) <= tolerance),
            index,
            mm,
        )
        for index, mm in enumerate(usable)
    )
    # The reading that owns the supported value, not the last one, is the one
    # the endpoint should show.
    owner = next(
        reading for reading in reversed(readings) if _reading_mm(reading) == best_mm
    )
    best = dict(owner)
    spread = f'{min(usable):g}-{max(usable):g}'
    note = (
        f'{len(usable)} looks at this photo did not agree within {tolerance:g} mm '
        f'(read {spread} mm), so the most-supported reading is given as a best '
        'effort'
    )
    best['low_confidence'] = True
    best['confidence'] = 'low'
    best['confidence_note'] = (
        f'{best["confidence_note"]}; {note}' if best.get('confidence_note') else note
    )
    best['lock'] = None
    return best, None
