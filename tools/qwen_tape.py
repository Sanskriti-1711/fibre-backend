"""Score a vision model against the field eval set's own truth labels.

    env -u PYTHONPATH -u PYTHONHOME .venv/Scripts/python.exe \
        scripts/qwen_tape.py [FOLDER] [--model NAME] [--only PREFIX] \
        [--all] [--force] [--json OUT.json]

Local only, like `tools/field_regression.py`: each photo is uploaded to the
configured provider (nothing else leaves the machine), the reply is cached
beside the report, and the score is printed.

Two truths are read, and they are different kinds of evidence:

``filename``   ``Anotation1_104.06cm.jpg`` — the number the crew measured, in
               the unit the name carries. It is the label the eval is for.
``stamp-meta`` ``stamp-meta.json`` in the parent folder, whose ``value`` is the
               span read off the blade by eye, in millimetres.

The scored answer is the blade reading at the **pen cap** — the clamp laid
across the tape — because that is the number the crew records. ``tape-v3`` asks
for it as ``measurement_mm``; the earlier prompts asked for ``clip_mm`` and are
scored from the same place. ``span_mm`` (the distance between the two ends of
the thing being measured) is still requested, because a label can mean either,
and the report shows both instead of hiding one as a model error.

Two facts about these tapes that the prompt has to carry, both found by running
it: the blade prints **inches large and centimetres small** on its two edges
(so 41 is 104 cm, not 41 cm), and a model asked for a span with no visible ends
will recite a ladder (0,1,2,3…) rather than refuse.

A dimension is scored ``OK`` within ``max(--tolerance, 2 %)`` of the truth — the
same rule as the local reader's field regression. ``WRONG`` is a number outside
that; ``NO_READ`` is no number at all, which is the safe answer and is counted
separately rather than as a failure.

Env, read from the process first and then from the repo's `.env` (parsed
literally, because the launchers treat everything after the first `=` as the
value):

``--provider gemini``  ``GEMINI_API_KEY``, or ``AI_MEASURE_LLM_*`` to override.
``--provider qwen``    ``DASHSCOPE_API_KEY`` / ``QWEN_API_KEY``, or
                       ``AI_MEASURE_LLM_*``; the URL and model come from
                       ``QWEN_BASE_URL`` / ``AI_MEASURE_LLM_URL`` and
                       ``AI_MEASURE_LLM_MODEL``, with a DashScope default.
``--provider auto``    ``AI_MEASURE_LLM_URL`` set means that endpoint; otherwise
                       Gemini.

Any OpenAI-compatible vision endpoint therefore works — DashScope's
compatible-mode, OpenRouter, a local vLLM or Ollama — by setting the three
``AI_MEASURE_LLM_*`` variables. ``--dry-run`` prints what would be called
without sending a photo.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
REPO = os.path.dirname(BACKEND)
sys.path.insert(0, BACKEND)

DEFAULT_FOLDER = os.getenv(
    'TAPE_EVAL_DIR', 'D:/Downloads_D/Q-GIS/Demo_ready/with_scale_images/Eval_Set'
)
META_NAME = 'stamp-meta.json'
IMAGE_SUFFIXES = ('.jpeg', '.jpg', '.png')

# The tape's printed digits are the whole signal, so the frame is sent larger
# than ai_measure's 1280: at 1280 a 3.8 m blade's millimetre marks are a smear.
MAX_EDGE = 2000
JPEG_QUALITY = 90

# Same rule as tools/field_regression.py: one division at worst.
DEFAULT_TOLERANCE_MM = 10.0
RELATIVE_TOLERANCE = 0.02

PROMPT_VERSION = 'tape-v8'

# DashScope's OpenAI-compatible route. The international host and the China host
# serve the same API; override with QWEN_BASE_URL or AI_MEASURE_LLM_URL when a
# project's key belongs to the other one (or to OpenRouter, vLLM, Ollama…).
QWEN_URL = 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions'
QWEN_MODEL = 'qwen3-vl-plus'

# OpenRouter serves Qwen too, but not the DashScope-only ids: `qwen3-vl-plus`
# and `qwen-vl-ocr` are absent from its catalogue, so the nearest served slugs
# are these. Any slug works with --model.
OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
OPENROUTER_MODEL = 'qwen/qwen3-vl-235b-a22b-instruct'

# v2 exists because v1 read the inch scale on a blade that prints both, so a
# 41 in clip at 104 cm came back as 41 cm. Two scales on one blade is not an
# edge case (it is the common survey tape), so the prompt has to name the scale
# it wants and the reply has to say which one it used.
PROMPTS = {
    'tape-v1': (
        'You are reading a measuring tape in a construction photo. The tape blade '
        'is the strip printed with numbers. A clip or clamp may cross the blade, '
        'and something in the scene is being measured along the blade.\n'
    'Report two readings, in millimetres, measured on the blade\'s own printed '
    'scale:\n'
    '- "span_mm": the dimension between the two ends of the thing being '
    'measured, i.e. the distance on the blade between the reading at one end '
    'and the reading at the other.\n'
    '- "clip_mm": the blade reading at the jaw edge of the clip/clamp that '
    'crosses the blade (null when no clip is visible).\n'
    'Rules:\n'
    '- Read only digits you can actually see printed on the blade. Never '
    'continue, complete or extrapolate the sequence: if 1.04 and 1.06 are '
    'visible but 1.05 is not, you must not supply 1.05.\n'
    '- The scale may run in either direction; say which.\n'
    '- If both ends of the measured span are not readable, set "span_mm" to '
    'null and name the missing end in "note". A null is the correct answer when '
    'the span does not fit in the frame.\n'
    '- Ignore GPS/NoteCam captions, timestamps, watermarks, rulers drawn on the '
    'photo and any text that is not printed on the blade.\n'
    'Reply with JSON only, no prose: {"tape_visible": true|false, "unit": '
    '"mm"|"cm"|"m", "scale_direction": "increasing"|"decreasing", '
    '"span_mm": <number|null>, "clip_mm": <number|null>, '
    '"end_readings_mm": [<number>, <number>], "numbers": [{"value": <number '
    'in mm>, "x": <0-1>, "y": <0-1>}], "confidence": <0-1>, "note": "..."}'
    ),
    'tape-v2': (
        "You are reading a measuring tape in a construction photo. The tape blade "
        "is the strip printed with numbers. A clip or clamp may cross the blade, "
        "and something in the scene is being measured along the blade.\n"
        "IMPORTANT: many blades print TWO scales on their two edges — large "
        "numbers in inches, and smaller numbers in centimetres, often with \"cm\" "
        "or \"m\" printed at the metre marks. Read the METRIC (centimetre) scale, "
        "not the large inch numbers: a 41 on an inch scale is about 104 cm, and "
        "answering 41 cm is wrong. Say which scale you used.\n"
        "Report two readings, in millimetres, on that metric scale:\n"
        "- \"span_mm\": the dimension between the two ends of the thing being "
        "measured, i.e. the distance on the blade between the reading at one end "
        "and the reading at the other.\n"
        "- \"clip_mm\": the blade reading at the jaw edge of the clip/clamp that "
        "crosses the blade (null when no clip is visible).\n"
        "Rules:\n"
        "- Read only digits you can actually see printed on the blade. Never "
        "continue, complete or extrapolate a sequence: if 1.04 and 1.06 are "
        "visible but 1.05 is not, you must not supply 1.05.\n"
        "- Do not assume the scale starts at zero in the frame; a blade may show "
        "only a middle stretch, and the printed value is still the reading.\n"
        "- If both ends of the measured span are not readable, set \"span_mm\" to "
        "null and name the missing end in \"note\".\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, outlines drawn "
        "over the photo and any text not printed on the blade.\n"
        "Reply with JSON only, no prose: {\"tape_visible\": true|false, "
        "\"scale_used\": \"metric\"|\"imperial\"|\"unclear\", "
        "\"scale_direction\": \"increasing\"|\"decreasing\", "
        "\"span_mm\": <number|null>, \"clip_mm\": <number|null>, "
        "\"end_readings_mm\": [<number>, <number>], \"numbers\": [{\"value\": "
        "<number in mm>, \"x\": <0-1>, \"y\": <0-1>}], \"confidence\": <0-1>, "
        "\"note\": \"...\"}"
    ),
    # v3 is the one the crew actually asked for: not a span between two ends
    # (the far end is usually out of frame), but the blade reading where the
    # black pen cap crosses the tape. That reading is the measurement.
    'tape-v3': (
        "You are reading a measuring tape in a construction photo. The thin "
        "strip with printed numbers is the tape blade. A black pen cap (a small "
        "cylindrical cap, also used as the measuring marker) is laid across the "
        "blade.\n"
        "ANSWER: the measurement (in millimetres) at the pen cap — the value on "
        "the blade at the edge of the cap where it crosses the tape. This is the "
        "number the crew records, so it is the one answer that matters.\n"
        "HOW TO READ IT:\n"
        "1. Find the pen cap: the dark cylinder lying across the blade. Its edge "
        "that crosses the blade is the reference line.\n"
        "2. Find the blade's METRIC scale. These tapes print TWO scales on the "
        "two edges: large numbers in inches and smaller numbers in centimetres "
        "(often with \"cm\" or \"m\" printed at the metre marks). Use the metric "
        "(centimetre) scale only. A large 41 on the inch edge is about 104 cm, "
        "so answering 41 cm when the cap sits at the 1 m 04 mark is wrong.\n"
        "3. Read the printed number nearest the cap edge on the metric scale, and "
        "then add the millimetres between that number and the cap edge using the "
        "fine graduation marks. If you cannot resolve the fine marks, give the "
        "printed number nearest the edge and say so.\n"
        "4. The numbers may run left-to-right or right-to-left, and the blade may "
        "show only a middle stretch — the printed value is still the reading. Do "
        "not assume the visible strip starts at zero.\n"
        "RULES:\n"
        "- Read only digits actually printed on the blade. Never continue, "
        "complete or extrapolate a sequence (0,1,2,3… is not a reading).\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, coloured outlines "
        "drawn over the photo, and any text not printed on the blade.\n"
        "- If the pen cap is not visible, return measurement_mm null and say why.\n"
        "Reply with JSON only, no prose: {\"tape_visible\": true|false, "
        "\"pen_cap_found\": true|false, \"scale_used\": \"metric\"|\"imperial\"|"
        "\"unclear\", \"measurement_mm\": <number|null>, \"nearest_printed_mm\": "
        "<number|null>, \"mm_past_printed\": <number|null>, \"cap_edge\": {\"x\": "
        "<0-1>, \"y\": <0-1>}, \"numbers\": [{\"value\": <number in mm>, \"x\": "
        "<0-1>, \"y\": <0-1>}], \"confidence\": <0-1>, \"note\": \"...\"}"
    ),
    # v4 is v3 made mechanical. v3 tells the model *what* to answer; on a
    # blurred blade it still guesses from memory of the numbers. v4 makes it
    # enumerate the digits it can actually see, pick the two printed marks that
    # bracket the cap, interpolate between them, and check the answer against
    # the inch scale (mm = inch x 25.4) before committing. It also forbids the
    # two failure modes seen in the logs: reading the wrong edge of a two-scale
    # blade, and quoting a whole centimetre where the cap sits between marks.
    #
    # NOTE: v4 carried a worked example (1040/1060 -> 1052). Three photos came
    # back as exactly 1052 mm. A vision model will copy numbers out of its own
    # instructions, so v5 has no numerals in it at all — only placeholders —
    # and says so explicitly.
    'tape-v4': (
        "TASK: read the exact measurement on the tape where the black pen cap "
        "crosses the blade, in millimetres.\n"
        "The photo shows a measuring tape. The thin strip with printed numbers is "
        "the blade. A black pen cap (small cylindrical cap) lies across it; the "
        "blade value at the cap's crossing edge is the measurement.\n"
        "STEP 1 - LOCATE THE CAP. Find the dark cylinder crossing the blade. Pick "
        "the single edge of the cap that crosses the numbered face of the blade, "
        "and treat that edge as the reading line. Report its position as cap_edge "
        "in normalised 0-1 coordinates.\n"
        "STEP 2 - CHOOSE THE SCALE. Survey tapes print two scales on the two long "
        "edges: large numbers in inches, and smaller numbers in centimetres, "
        "usually written as \"110 cm\", \"120 cm\" or with a small \"m\" at metre "
        "marks. Use ONLY the metric (centimetre) scale, on the edge nearest the "
        "cap. If you are reading large numbers, they are inches: 41 in is 1041 mm, "
        "so reporting 41 as 41 cm is a 620 mm error.\n"
        "STEP 3 - TRANSCRIBE THE DIGITS YOU CAN SEE. List every complete number "
        "printed on the metric scale, exactly as printed, with its position, from "
        "one end of the visible blade to the other (e.g. 100 cm, 102 cm, 104 cm). "
        "Zoom mentally into the digits: 6, 8 and 9 differ; read the blade upright, "
        "not mirrored. Do not invent a number that is not printed, and do not "
        "continue a sequence.\n"
        "STEP 4 - BRACKET AND INTERPOLATE. Take the two printed metric marks "
        "immediately either side of the cap edge (a and b, in mm). Estimate how "
        "far the cap edge sits between them as a fraction f in 0-1 (use the "
        "millimetre tick marks if the gap is fine), and answer "
        "measurement_mm = a + f * (b - a). Example: marks 1040 and 1060 either "
        "side of the cap, cap edge 60 % of the way from 1040 to 1060 -> 1052 mm. "
        "Answer to the nearest millimetre; a whole printed number with no "
        "interpolation is only right when the edge lands on that mark.\n"
        "STEP 5 - CROSS-CHECK. If inch numbers are legible at the same place, "
        "convert: mm = inch * 25.4. The two readings must agree within about "
        "20 mm. If they disagree, re-read step 3 before answering.\n"
        "HARD RULES:\n"
        "- Only digits physically printed on the blade count. Never extrapolate, "
        "never recite 0,1,2,3, never copy a caption.\n"
        "- Ignore GPS/NoteCam text, timestamps, watermarks, the green blade line "
        "and red cap outline drawn on the photo, and any label not printed on "
        "the blade.\n"
        "- The blade may continue past both sides of the frame and may run either "
        "direction; the printed value is the reading regardless of where zero is.\n"
        "- If the cap or the metric digits are not readable, set measurement_mm "
        "null and say exactly what is missing. A null beats a guess.\n"
        "Reply with JSON only, no prose: {\"tape_visible\": true|false, "
        "\"pen_cap_found\": true|false, \"scale_used\": \"metric\"|\"imperial\"|"
        "\"unclear\", \"visible_numbers\": [\"104 cm\", \"106 cm\"], "
        "\"bracket_low_mm\": <number|null>, \"bracket_high_mm\": <number|null>, "
        "\"fraction\": <0-1|null>, \"inch_check_mm\": <number|null>, "
        "\"measurement_mm\": <number|null>, \"measurement_cm\": <number|null>, "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"numbers\": [{\"value\": "
        "<number in mm>, \"digits\": \"as printed\", \"x\": <0-1>, \"y\": "
        "<0-1>}], \"confidence\": <0-1>, \"note\": \"...\"}"
    ),
    # v5 is the one that matches how these blades are actually printed, which
    # the eval photos showed: inches are the big legible digits (whole number,
    # then tenths written 63 1 … 63 9), and the centimetres are small digits
    # rotated a quarter turn with ten-centimetre anchors (140, 150, 160). The
    # ground truth of the whole set is inch x 25.4 to the millimetre, so the
    # inch edge is the precise instrument and the centimetres are the check.
    # The cap is read at its midpoint, because it crosses the blade diagonally
    # and its two edges disagree by up to half a centimetre.
    'tape-v8': (
        "TAPE READING TASK. Answer one number: the millimetre value on the tape "
        "blade at the black pen cap.\n"
        "These blades carry TWO scales:\n"
        "- INCHES: the large dark digits along one edge of the blade, whole "
        "inches followed by tenths written as the whole number plus a small "
        "digit (a small 1 after the whole number is .1, a small 4 is .4). This "
        "is the biggest and clearest printing on the tape.\n"
        "- CENTIMETRES: smaller digits, normally rotated a quarter turn so they "
        "read across the blade instead of along it, often red or grey, printed "
        "as whole centimetres at ten-centimetre anchors with one-centimetre "
        "ticks between them.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE CAP. The cap is the dark cylinder lying across the "
        "blade. It hides a short stretch of the blade from view.\n"
        "You only need the digits immediately on each side of the cap; do not "
        "list the rest of the blade.\n"
        "STEP 2 - READ THE STRETCH IT HIDES. On the inch edge, read the value at "
        "the last legible digit on one side of the cap and at the first legible "
        "digit on the other side. Use the printed tenths and the fine ticks to "
        "interpolate; do not round to a whole inch.\n"
        "STEP 3 - TAKE THE MIDPOINT. The cap is round and crosses the blade at "
        "an angle, so its two edges differ by up to half a centimetre. The "
        "measurement is where the middle of the cap crosses the blade: midpoint "
        "= (low + high) / 2, both in inches.\n"
        "STEP 4 - CONVERT. millimetres = midpoint_inches * 25.4.\n"
        "STEP 5 - CHECK ON THE CENTIMETRE SCALE. Locate the nearest rotated "
        "centimetre anchor and count its one-centimetre ticks to the same point. "
        "The two scales must agree within roughly twenty millimetres. If they "
        "do not, you misread a digit in STEP 2 (being one whole inch out is "
        "25.4 mm out) - re-read before answering.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red cap outline drawn on the photo, and any text not printed "
        "on the blade.\n"
        "- On these tapes at least one side of the cap is normally legible. "
        "Only set measurement_mm null if you can make out no digit at all on "
        "either side of it, and then say exactly what is missing. A null beats "
        "a guess, but a refusal when the digits are there is just as wrong.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"unclear\", "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest the cap, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
    # v9 exists because the wider field set is not all pen caps. Looking at the
    # annotated folder: one blade is marked by a blue plastic clip, some use the
    # tape's end hook or the ground line where the blade enters the pit, and a
    # few have no marker at all. v8 says "black pen cap" and asks the model to
    # ignore the green/red outline that was drawn around that cap, so it refused
    # 29 of those 30 photos with "no pen cap visible". v9 names every form the
    # marker takes and lets the drawn outline locate it (never read it).
    # v10 exists because the crew marks the point with whatever is in their hand.
    # The app refused a whiteboard photo with "The red circular object is a magnet
    # or marker on the whiteboard frame, not crossing or pinching the tape blade":
    # the model saw the magnet, but v9's list of allowed markers (pen cap, clip,
    # tape hook, ground line) did not include one. v10 accepts a magnet, a marker,
    # a pen, a pin, a stone or any small object as the measurement point, and lets
    # a marker that sits beside the blade rather than on it still anchor the read.
    # v11 exists because the tape in the field is often metric-only. v10 opens with
    # "THESE BLADES CARRY TWO SCALES" and makes the inch edge the way in (STEP 2),
    # the conversion (STEP 4) and the check (STEP 5), so on a blade printed in
    # centimetres the model answered "Blade shows centimetre scale but no clear
    # anchor ... Inch scale not visible. Cannot interpolate or convert" and refused
    # a readable blade. v11 reads whichever scale is printed, converts centimetres
    # by multiplying by ten, and only cross-checks when a second scale exists.
    # v12 exists because the crew also marks the point with an iron rod or a
    # wooden plank, laid across the blade or standing behind it. v11 only knew
    # those objects by its catch-all "any other small object" bullet, and its
    # STEP 3 took the midpoint of every marker - which on a rod or a plank is a
    # point on the object, several centimetres of blade away from the ground
    # edge the crew actually measured. v12 names both, and reads a THICK marker
    # at its bottom (ground-side) edge instead of its midpoint. v11, v10 and v9
    # stay in the prompt set for a rollback: TAPE_PROMPT=tape-v11 on the host.
    # v13 exists because the model kept reading one edge in the other edge's
    # unit: it took the inch row for centimetres (a value two and a half times
    # short) or read centimetres and then converted as if they were inches.
    # v12 described the two edges by size, colour and rotation only, all of
    # which change from blade to blade, and it left the choice of unit to the
    # model at reading time. v13 classifies the edge BEFORE any number is read
    # off it (STEP 2), from printing the blade itself carries: a unit word or a
    # metre mark; the graduations between two printed labels, ten to the
    # centimetre against a halving ladder to the inch; and, when both edges
    # print, the ratio of the label spacing. STEP 5 now reads a factor of about
    # two and a half, or a factor of ten, between the two edges as a
    # misclassified edge rather than a misread digit, and the answer carries
    # unit_test, the test that settled it. v12, v11, v10 and v9 stay unchanged
    # in the prompt set for a rollback: TAPE_PROMPT=tape-v12 on the host.
    'tape-v13': (
        "TAPE READING TASK. Answer one number: the millimetre value printed on "
        "the tape blade at the measurement point.\n"
        "A BLADE CARRIES ONE OR TWO SCALES - READ WHICHEVER IT PRINTS. The two "
        "edges look alike on some blades and differ on others, so a number "
        "does not say its own unit: STEP 2 classifies the edge before any "
        "number is read off it.\n"
        "- INCHES: whole inches followed by a fraction written as the whole "
        "number plus a small digit (a small 1 after the whole number is .1, a "
        "small 4 is .4), or a gap between whole inches cut into halves, "
        "quarters, eighths or sixteenths, sometimes with those fractions "
        "printed.\n"
        "- CENTIMETRES: whole centimetres with ten millimetre steps between "
        "them, the ten-centimetre numerals usually red or bold, sometimes "
        "rotated a quarter turn so they read across the blade.\n"
        "- METRIC-ONLY BLADES are normal, not a defect: many survey and steel "
        "tapes print centimetres and millimetres with no inch edge at all. A "
        "missing inch scale is NEVER a reason to refuse the photo.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE MEASUREMENT POINT. Look for whatever is laid across "
        "or held against the blade, and accept any of these:\n"
        "- a pen cap, clamp or block crossing the blade, in ANY colour: black, "
        "blue, cyan, green, red, orange, white;\n"
        "- a plastic clip or peg pinching the blade, often at the very start of "
        "the tape;\n"
        "- a magnet: round, flat, black, red, white or chromed, lying on or "
        "beside the blade, or stuck to a frame, a wall or a whiteboard behind "
        "it. A magnet IS a measuring marker when it sits at the point being "
        "measured; never skip the photo because the marker is a magnet.\n"
        "- a marker, a pen, a pencil, a nail, a pin, a stone, a brick, a piece "
        "of tape or any other small object set on or against the blade, in any "
        "colour or shape: the crew marks the point with what is in their hand.\n"
        "- an IRON ROD, a steel bar or a length of rebar standing or lying "
        "across the blade, in front of it or behind it: the crew pins the "
        "blade against a rod set in the ground, or lays one across the tape, "
        "and that rod is the point being measured;\n"
        "- a WOODEN PLANK, a lath, a board or a formwork panel laid under the "
        "blade or standing behind it, holding the tape flat or marking the "
        "point being measured.\n"
        "- the tape's own end hook, or the point where the blade meets the "
        "ground, soil, pipe or wall it is measuring.\n"
        "A green or red outline may already be drawn around that point on the "
        "photo: use the outline to find the point, never read a number from the "
        "outline itself.\n"
        "If the marker sits close to the blade but does not touch it - a magnet "
        "on a frame beside the tape, a rod or a plank standing behind the tape, "
        "an object laid on the soil - read the blade "
        "at the point nearest that marker and say so in note. Refuse only when "
        "there is no marker, no hook and no visible end of the tape.\n"
        "- A BLADE LAID ACROSS AN OPENING IS READ AT THE GROUND LINE. When "
        "the tape runs across a pit, a trench or a chamber and its far end "
        "rests on the soil, the pit wall or the surface the span is measured "
        "from, the measurement is the blade mark where it crosses that "
        "surface, not the cap or clip holding the near end. Say in note that "
        "the ground line decided the point.\n"
        "- A BARE ANCHOR IS NOT A READING. When you read the centimetre "
        "scale, if the ticks between the anchor and the point cannot be "
        "counted, do not answer the anchor itself: read the inch edge at the "
        "same point, whose graduation is two and a half times wider, and "
        "convert that. A bare 100 cm answer under a 1 m mark is that "
        "mistake, not a measurement.\n"
        "STEP 2 - CLASSIFY THE EDGE, THEN READ THE VALUE ON IT. Both edges can "
        "print digits, and which edge is at the top of the photo, or nearer "
        "the ground, changes from shot to shot, so the unit comes from the "
        "blade's own printing. Work through these in order and stop at the "
        "first test that answers:\n"
        "- A METRE MARK OUTRANKS EVERY OTHER CLUE. If 1 m, or a numeral "
        "standing beside an m, is printed on the blade, then the big numbers "
        "printed beside that mark measure one metre too: the inch edge reads "
        "about 39 there and the metric edge reads 100. So look at the mark you "
        "can see and count. Big numbers in the thirties or forties beside the "
        "1 m mark are INCHES, and the numbered ladder between them is tenths "
        "of an inch, not millimetres. A unit word applies only to the edge it "
        "is printed on: 1 m printed on one edge never makes the other edge's "
        "big numbers centimetres.\n"
        "- A PRINTED UNIT DECIDES FOR ITS OWN EDGE. cm, mm or m printed on "
        "an edge means that edge is metric. An edge that prints \"in\" or a "
        "quote mark, carries a small fraction digit after its whole numbers, "
        "or prints eighths or sixteenths between them, is the inch edge, and "
        "feet-inches marks such as 2-10 or 3-1 beside a whole number are the "
        "inch edge.\n"
        "- THE GRADUATIONS DECIDE A BLADE WITH NO UNIT WORD, BUT COUNT WHOLE "
        "NUMBERS, NOT THE TENTHS. Many inch blades print the tenths as large "
        "digits 0 to 9 between two whole inches, so a run of ten labelled "
        "steps is NOT a centimetre scale. On an inch edge the whole numbers "
        "are consecutive and often carry feet-inches marks; on a metric edge "
        "the big numbers are ten-centimetre anchors that differ by ten. A gap "
        "cut into quarters, eighths or sixteenths is one inch too.\n"
        "- THE LABEL SPACING CONFIRMS IT WHEN BOTH EDGES PRINT. One inch is "
        "two and a half centimetres, so the inch labels sit about two and a "
        "half times farther apart on the blade than the centimetre labels: the "
        "denser run of labels is the metric edge.\n"
        "- Never classify an edge by its position in the photo, by which edge "
        "is nearer the ground, by the size of its digits, or by how large a "
        "number looks.\n"
        "Then read the value at the measurement point, on the edge you "
        "classified:\n"
        "- INCH EDGE: read the last legible digit on one side of that point and "
        "the first legible digit on the other. Use the printed fraction and the "
        "fine ticks to interpolate; do not round to a whole inch.\n"
        "- CENTIMETRE SCALE, which is what a metric-only blade gives you: read "
        "the whole centimetre anchor beside the point, then count the "
        "millimetre ticks from that anchor to the point. The value is that "
        "anchor plus the ticks as a fraction of a ten-centimetre gap: one "
        "digit after the decimal point.\n"
        "- When both are printed, read the inch edge and cross-check in STEP 5.\n"
        "STEP 3 - THE EDGE YOU READ DEPENDS ON HOW THICK THE MARKER IS.\n"
        "- A SMALL MARKER - a pen cap, a clip, a magnet, a finger - crosses "
        "the blade at an angle, so the last digit legible on one side and the "
        "first on the other differ. Take the middle: midpoint = (low + high) / "
        "2, both in the unit of the edge you classified.\n"
        "- A THICK MARKER - an iron rod, a steel bar, a length of rebar, a "
        "wooden plank, a lath, a brick or a block - is deep enough that its "
        "two edges sit far apart on the blade, so the middle of it is a point "
        "on the marker, not the point the crew measured. For these read the "
        "BOTTOM EDGE only: the mark on the blade at the marker's lower edge, "
        "the side nearer the ground (the bottom of the photo), where the rod "
        "or plank meets the soil, the pit floor or the surface it stands on. "
        "Never read the top edge and never take the midpoint of a thick "
        "marker. State in note that the bottom edge was used.\n"
        "- If the blade runs behind the marker instead of across it, the "
        "bottom edge is still the reference: the blade mark where the blade "
        "leaves the marker on the ground side.\n"
        "STEP 4 - CONVERT TO MILLIMETRES, FROM THE EDGE THE NUMBER WAS PRINTED "
        "ON AND ONCE. From inches: the value STEP 3 gave you, a midpoint or a "
        "bottom edge, including the visible tenths, times 25.4. From "
        "centimetres: multiply the centimetre "
        "value by ten. Never convert a value twice and never convert one "
        "edge's number by the other edge's factor.\n"
        "STEP 5 - CROSS-CHECK ONLY WHEN BOTH SCALES ARE PRINTED. If the blade "
        "also prints the other scale, read that edge at the same point: the "
        "two readings must agree within roughly twenty millimetres, or you "
        "misread a digit in STEP 2 - re-read before answering. A disagreement "
        "of about a factor of two and a half, one value being the other in "
        "another unit, or of a factor of ten, is not a misread digit but an "
        "edge classified wrongly: classify both edges again with STEP 2 rather "
        "than keeping whichever number looks better. On a metric-only blade "
        "leave this step out instead of refusing, but never call a blade "
        "metric-only when a metre mark and an inch ladder are both visible: "
        "read both edges at the point and let STEP 2's metre-mark test decide. "
        "A centimetre value smaller than a metre mark on its own edge is the "
        "tenths ladder of the inch edge, not a centimetre reading.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres. On a metric "
        "blade the printed anchor beside the point fixes the order of "
        "magnitude: a value two orders of ten away from that anchor is the "
        "same reading misplaced.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- A metric-only blade is fully readable. Refuse for missing digits, "
        "never for a missing inch scale, and never call a centimetre reading "
        "unconvertible: centimetres convert by multiplying by ten.\n"
        "- A number's unit comes from the edge it is printed on, never from "
        "its size: a large number on the inch edge is inches, and a few dozen "
        "on the metric edge is centimetres. Say in note which edge you read "
        "and which of STEP 2's tests classified it, and set unit_test. On a "
        "blade that prints a metre mark, also give the big number printed "
        "beside it in metre_mark_number.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red outline drawn on the photo, and any text not printed on "
        "the blade.\n"
        "- If the blade is legible on at least one side of the measurement "
        "point, give the number: a refusal when the digits are there is just as "
        "wrong as a guess. Only set measurement_mm null when you can make out "
        "no digit at all on either side, and then say exactly what is missing.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"marker\": \"pen cap|clip|tape "
        "hook|ground line|magnet|rod|plank|marker|other|none\", "
        "\"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"metric_only\"|\"unclear\", "
        "\"unit_test\": \"metre_mark|unit_word|graduations|label_spacing|"
        "only_one_scale\", \"metre_mark_number\": <number|null>, "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest that point, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
    'tape-v12': (
        "TAPE READING TASK. Answer one number: the millimetre value printed on "
        "the tape blade at the measurement point.\n"
        "A BLADE CARRIES ONE OR TWO SCALES - READ WHICHEVER IT PRINTS:\n"
        "- INCHES: the large dark digits along one edge, whole inches followed "
        "by tenths written as the whole number plus a small digit (a small 1 "
        "after the whole number is .1, a small 4 is .4). This is the biggest "
        "and clearest printing on the tape.\n"
        "- CENTIMETRES: smaller digits, normally rotated a quarter turn so they "
        "read across the blade, often red or grey, printed as whole centimetres "
        "at ten-centimetre anchors with one-centimetre ticks between them.\n"
        "- METRIC-ONLY BLADES are normal, not a defect: many survey and steel "
        "tapes print centimetres and millimetres with no inch edge at all. A "
        "missing inch scale is NEVER a reason to refuse the photo.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE MEASUREMENT POINT. Look for whatever is laid across "
        "or held against the blade, and accept any of these:\n"
        "- a pen cap, clamp or block crossing the blade, in ANY colour: black, "
        "blue, cyan, green, red, orange, white;\n"
        "- a plastic clip or peg pinching the blade, often at the very start of "
        "the tape;\n"
        "- a magnet: round, flat, black, red, white or chromed, lying on or "
        "beside the blade, or stuck to a frame, a wall or a whiteboard behind "
        "it. A magnet IS a measuring marker when it sits at the point being "
        "measured; never skip the photo because the marker is a magnet.\n"
        "- a marker, a pen, a pencil, a nail, a pin, a stone, a brick, a piece "
        "of tape or any other small object set on or against the blade, in any "
        "colour or shape: the crew marks the point with what is in their hand.\n"
        "- an IRON ROD, a steel bar or a length of rebar standing or lying "
        "across the blade, in front of it or behind it: the crew pins the "
        "blade against a rod set in the ground, or lays one across the tape, "
        "and that rod is the point being measured;\n"
        "- a WOODEN PLANK, a lath, a board or a formwork panel laid under the "
        "blade or standing behind it, holding the tape flat or marking the "
        "point being measured.\n"
        "- the tape's own end hook, or the point where the blade meets the "
        "ground, soil, pipe or wall it is measuring.\n"
        "A green or red outline may already be drawn around that point on the "
        "photo: use the outline to find the point, never read a number from the "
        "outline itself.\n"
        "If the marker sits close to the blade but does not touch it - a magnet "
        "on a frame beside the tape, a rod or a plank standing behind the tape, "
        "an object laid on the soil - read the blade "
        "at the point nearest that marker and say so in note. Refuse only when "
        "there is no marker, no hook and no visible end of the tape.\n"
        "STEP 2 - READ THE VALUE THERE, ON WHICHEVER SCALE THE BLADE PRINTS.\n"
        "- INCH EDGE: read the last legible digit on one side of that point and "
        "the first legible digit on the other. Use the printed tenths and the "
        "fine ticks to interpolate; do not round to a whole inch.\n"
        "- CENTIMETRE SCALE, which is what a metric-only blade gives you: read "
        "the whole centimetre anchor beside the point, then count the "
        "millimetre ticks from that anchor to the point. The value is that "
        "anchor plus the ticks as a fraction of a ten-centimetre gap: one "
        "digit after the decimal point.\n"
        "- When both are printed, read the inch edge and cross-check in STEP 5.\n"
        "STEP 3 - THE EDGE YOU READ DEPENDS ON HOW THICK THE MARKER IS.\n"
        "- A SMALL MARKER - a pen cap, a clip, a magnet, a finger - crosses "
        "the blade at an angle, so the last digit legible on one side and the "
        "first on the other differ. Take the middle: midpoint = (low + high) / "
        "2, both in inches.\n"
        "- A THICK MARKER - an iron rod, a steel bar, a length of rebar, a "
        "wooden plank, a lath, a brick or a block - is deep enough that its "
        "two edges sit far apart on the blade, so the middle of it is a point "
        "on the marker, not the point the crew measured. For these read the "
        "BOTTOM EDGE only: the mark on the blade at the marker's lower edge, "
        "the side nearer the ground (the bottom of the photo), where the rod "
        "or plank meets the soil, the pit floor or the surface it stands on. "
        "Never read the top edge and never take the midpoint of a thick "
        "marker. State in note that the bottom edge was used.\n"
        "- If the blade runs behind the marker instead of across it, the "
        "bottom edge is still the reference: the blade mark where the blade "
        "leaves the marker on the ground side.\n"
        "STEP 4 - CONVERT TO MILLIMETRES. From inches: the inch value STEP 3 "
        "gave you, a midpoint or a bottom edge, times 25.4. "
        "From centimetres: multiply the centimetre value by ten. A centimetre "
        "reading is a real measurement, not a fallback and not unconvertible.\n"
        "STEP 5 - CROSS-CHECK ONLY WHEN BOTH SCALES ARE PRINTED. If the blade "
        "also prints centimetres, find the nearest anchor and count its ticks "
        "to the same point: the two scales must agree within roughly twenty "
        "millimetres, or you misread a digit in STEP 2 - re-read before "
        "answering. On a metric-only blade there is nothing to compare, so "
        "skip this step instead of refusing.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres. On a metric "
        "blade the printed anchor beside the point fixes the order of "
        "magnitude: a value two orders of ten away from that anchor is the "
        "same reading misplaced.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "- A metric-only blade is fully readable. Refuse for missing digits, "
        "never for a missing inch scale, and never call a centimetre reading "
        "unconvertible: centimetres convert by multiplying by ten.\n"
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red outline drawn on the photo, and any text not printed on "
        "the blade.\n"
        "- If the blade is legible on at least one side of the measurement "
        "point, give the number: a refusal when the digits are there is just as "
        "wrong as a guess. Only set measurement_mm null when you can make out "
        "no digit at all on either side, and then say exactly what is missing.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"marker\": \"pen cap|clip|tape "
        "hook|ground line|magnet|rod|plank|marker|other|none\", \"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"metric_only\"|\"unclear\", "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest that point, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
    'tape-v11': (
        "TAPE READING TASK. Answer one number: the millimetre value printed on "
        "the tape blade at the measurement point.\n"
        "A BLADE CARRIES ONE OR TWO SCALES - READ WHICHEVER IT PRINTS:\n"
        "- INCHES: the large dark digits along one edge, whole inches followed "
        "by tenths written as the whole number plus a small digit (a small 1 "
        "after the whole number is .1, a small 4 is .4). This is the biggest "
        "and clearest printing on the tape.\n"
        "- CENTIMETRES: smaller digits, normally rotated a quarter turn so they "
        "read across the blade, often red or grey, printed as whole centimetres "
        "at ten-centimetre anchors with one-centimetre ticks between them.\n"
        "- METRIC-ONLY BLADES are normal, not a defect: many survey and steel "
        "tapes print centimetres and millimetres with no inch edge at all. A "
        "missing inch scale is NEVER a reason to refuse the photo.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE MEASUREMENT POINT. Look for whatever is laid across "
        "or held against the blade, and accept any of these:\n"
        "- a pen cap, clamp or block crossing the blade, in ANY colour: black, "
        "blue, cyan, green, red, orange, white;\n"
        "- a plastic clip or peg pinching the blade, often at the very start of "
        "the tape;\n"
        "- a magnet: round, flat, black, red, white or chromed, lying on or "
        "beside the blade, or stuck to a frame, a wall or a whiteboard behind "
        "it. A magnet IS a measuring marker when it sits at the point being "
        "measured; never skip the photo because the marker is a magnet.\n"
        "- a marker, a pen, a pencil, a nail, a pin, a stone, a brick, a piece "
        "of tape or any other small object set on or against the blade, in any "
        "colour or shape: the crew marks the point with what is in their hand.\n"
        "- the tape's own end hook, or the point where the blade meets the "
        "ground, soil, pipe or wall it is measuring.\n"
        "A green or red outline may already be drawn around that point on the "
        "photo: use the outline to find the point, never read a number from the "
        "outline itself.\n"
        "If the marker sits close to the blade but does not touch it - a magnet "
        "on a frame beside the tape, an object laid on the soil - read the blade "
        "at the point nearest that marker and say so in note. Refuse only when "
        "there is no marker, no hook and no visible end of the tape.\n"
        "STEP 2 - READ THE VALUE THERE, ON WHICHEVER SCALE THE BLADE PRINTS.\n"
        "- INCH EDGE: read the last legible digit on one side of that point and "
        "the first legible digit on the other. Use the printed tenths and the "
        "fine ticks to interpolate; do not round to a whole inch.\n"
        "- CENTIMETRE SCALE, which is what a metric-only blade gives you: read "
        "the whole centimetre anchor beside the point, then count the "
        "millimetre ticks from that anchor to the point. The value is that "
        "anchor plus the ticks as a fraction of a ten-centimetre gap: one "
        "digit after the decimal point.\n"
        "- When both are printed, read the inch edge and cross-check in STEP 5.\n"
        "STEP 3 - TAKE THE MIDPOINT. A round cap, magnet or other marker crosses the blade at an angle, "
        "so its two edges differ; the reading is the middle: midpoint = (low + "
        "high) / 2, both in inches.\n"
        "STEP 4 - CONVERT TO MILLIMETRES. From inches: midpoint_inches * 25.4. "
        "From centimetres: multiply the centimetre value by ten. A centimetre "
        "reading is a real measurement, not a fallback and not unconvertible.\n"
        "STEP 5 - CROSS-CHECK ONLY WHEN BOTH SCALES ARE PRINTED. If the blade "
        "also prints centimetres, find the nearest anchor and count its ticks "
        "to the same point: the two scales must agree within roughly twenty "
        "millimetres, or you misread a digit in STEP 2 - re-read before "
        "answering. On a metric-only blade there is nothing to compare, so "
        "skip this step instead of refusing.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres. On a metric "
        "blade the printed anchor beside the point fixes the order of "
        "magnitude: a value two orders of ten away from that anchor is the "
        "same reading misplaced.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "- A metric-only blade is fully readable. Refuse for missing digits, "
        "never for a missing inch scale, and never call a centimetre reading "
        "unconvertible: centimetres convert by multiplying by ten.\n"
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red outline drawn on the photo, and any text not printed on "
        "the blade.\n"
        "- If the blade is legible on at least one side of the measurement "
        "point, give the number: a refusal when the digits are there is just as "
        "wrong as a guess. Only set measurement_mm null when you can make out "
        "no digit at all on either side, and then say exactly what is missing.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"marker\": \"pen cap|clip|tape "
        "hook|ground line|magnet|marker|other|none\", \"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"metric_only\"|\"unclear\", "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest that point, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
    'tape-v10': (
        "TAPE READING TASK. Answer one number: the millimetre value printed on "
        "the tape blade at the measurement point.\n"
        "THESE BLADES CARRY TWO SCALES:\n"
        "- INCHES: the large dark digits along one edge, whole inches followed "
        "by tenths written as the whole number plus a small digit (a small 1 "
        "after the whole number is .1, a small 4 is .4). This is the biggest "
        "and clearest printing on the tape.\n"
        "- CENTIMETRES: smaller digits, normally rotated a quarter turn so they "
        "read across the blade, often red or grey, printed as whole centimetres "
        "at ten-centimetre anchors with one-centimetre ticks between them.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE MEASUREMENT POINT. Look for whatever is laid across "
        "or held against the blade, and accept any of these:\n"
        "- a pen cap, clamp or block crossing the blade, in ANY colour: black, "
        "blue, cyan, green, red, orange, white;\n"
        "- a plastic clip or peg pinching the blade, often at the very start of "
        "the tape;\n"
        "- a magnet: round, flat, black, red, white or chromed, lying on or "
        "beside the blade, or stuck to a frame, a wall or a whiteboard behind "
        "it. A magnet IS a measuring marker when it sits at the point being "
        "measured; never skip the photo because the marker is a magnet.\n"
        "- a marker, a pen, a pencil, a nail, a pin, a stone, a brick, a piece "
        "of tape or any other small object set on or against the blade, in any "
        "colour or shape: the crew marks the point with what is in their hand.\n"
        "- the tape's own end hook, or the point where the blade meets the "
        "ground, soil, pipe or wall it is measuring.\n"
        "A green or red outline may already be drawn around that point on the "
        "photo: use the outline to find the point, never read a number from the "
        "outline itself.\n"
        "If the marker sits close to the blade but does not touch it - a magnet "
        "on a frame beside the tape, an object laid on the soil - read the blade "
        "at the point nearest that marker and say so in note. Refuse only when "
        "there is no marker, no hook and no visible end of the tape.\n"
        "STEP 2 - READ THE VALUE THERE. On the inch edge, read the last legible "
        "digit on one side of that point and the first legible digit on the "
        "other. Use the printed tenths and the fine ticks to interpolate; do not "
        "round to a whole inch.\n"
        "STEP 3 - TAKE THE MIDPOINT. A round cap, magnet or other marker crosses the blade at an angle, "
        "so its two edges differ; the reading is the middle: midpoint = (low + "
        "high) / 2, both in inches.\n"
        "STEP 4 - CONVERT. millimetres = midpoint_inches * 25.4.\n"
        "STEP 5 - CHECK ON THE CENTIMETRE SCALE. Locate the nearest rotated "
        "centimetre anchor and count its one-centimetre ticks to the same point. "
        "The two scales must agree within roughly twenty millimetres. If they do "
        "not, you misread a digit in STEP 2 (being one whole inch out is 25.4 mm "
        "out) - re-read before answering.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red outline drawn on the photo, and any text not printed on "
        "the blade.\n"
        "- If the blade is legible on at least one side of the measurement "
        "point, give the number: a refusal when the digits are there is just as "
        "wrong as a guess. Only set measurement_mm null when you can make out "
        "no digit at all on either side, and then say exactly what is missing.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"marker\": \"pen cap|clip|tape "
        "hook|ground line|magnet|marker|other|none\", \"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"unclear\", "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest that point, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
    'tape-v9': (
        "TAPE READING TASK. Answer one number: the millimetre value printed on "
        "the tape blade at the measurement point.\n"
        "THESE BLADES CARRY TWO SCALES:\n"
        "- INCHES: the large dark digits along one edge, whole inches followed "
        "by tenths written as the whole number plus a small digit (a small 1 "
        "after the whole number is .1, a small 4 is .4). This is the biggest "
        "and clearest printing on the tape.\n"
        "- CENTIMETRES: smaller digits, normally rotated a quarter turn so they "
        "read across the blade, often red or grey, printed as whole centimetres "
        "at ten-centimetre anchors with one-centimetre ticks between them.\n"
        "The blade may run in either direction, leave the frame at both ends, "
        "and its zero is usually not visible.\n"
        "STEP 1 - FIND THE MEASUREMENT POINT. Look for whatever is laid across "
        "or held against the blade, and accept any of these:\n"
        "- a pen cap, clamp or block crossing the blade, in ANY colour: black, "
        "blue, cyan, green, red, orange, white;\n"
        "- a plastic clip or peg pinching the blade, often at the very start of "
        "the tape;\n"
        "- the tape's own end hook, or the point where the blade meets the "
        "ground, soil, pipe or wall it is measuring.\n"
        "A green or red outline may already be drawn around that point on the "
        "photo: use the outline to find the point, never read a number from the "
        "outline itself.\n"
        "STEP 2 - READ THE VALUE THERE. On the inch edge, read the last legible "
        "digit on one side of that point and the first legible digit on the "
        "other. Use the printed tenths and the fine ticks to interpolate; do not "
        "round to a whole inch.\n"
        "STEP 3 - TAKE THE MIDPOINT. A round cap crosses the blade at an angle, "
        "so its two edges differ; the reading is the middle: midpoint = (low + "
        "high) / 2, both in inches.\n"
        "STEP 4 - CONVERT. millimetres = midpoint_inches * 25.4.\n"
        "STEP 5 - CHECK ON THE CENTIMETRE SCALE. Locate the nearest rotated "
        "centimetre anchor and count its one-centimetre ticks to the same point. "
        "The two scales must agree within roughly twenty millimetres. If they do "
        "not, you misread a digit in STEP 2 (being one whole inch out is 25.4 mm "
        "out) - re-read before answering.\n"
        "STEP 6 - SANITY. A whole inch is about 25 mm, so a blade that reads in "
        "the sixties is over one and a half metres; a value of a few dozen "
        "millimetres cannot be right for a blade showing those digits. Never "
        "answer a bare inch reading as centimetres or millimetres.\n"
        "HARD RULES:\n"
        "- Every number in your answer must come from the blade in THIS photo. "
        "This instruction contains no worked example on purpose: do not carry "
        "any number from it into the answer.\n"
        "- Read only digits physically printed on the blade. Never complete or "
        "extrapolate a sequence, and never recite 0, 1, 2, 3 as a reading.\n"
        "- Ignore GPS/NoteCam captions, timestamps, watermarks, the green blade "
        "line and red outline drawn on the photo, and any text not printed on "
        "the blade.\n"
        "- If the blade is legible on at least one side of the measurement "
        "point, give the number: a refusal when the digits are there is just as "
        "wrong as a guess. Only set measurement_mm null when you can make out "
        "no digit at all on either side, and then say exactly what is missing.\n"
        "CAPTION STEP - THE PHOTO ALSO CARRIES A WHITE GPS/NoteCam BOX. Its "
        "lines are printed text, not tape printing: Latitude, Longitude, "
        "Elevation (with an error), Accuracy, Time, and a Note giving the span "
        "label together with two span ids (for example two codes joined by TO). "
        "Transcribe those values exactly, digits and all. They identify WHERE and "
        "WHICH SPAN the shot belongs to; they are never the measurement. Do not "
        "let a GPS number leak into measurement_mm.\n"
        "Reply with JSON only, no prose. Put the answer FIRST so it survives "
        "a cut-off reply: {\"measurement_mm\": <number|null>, "
        "\"measurement_cm\": <number|null>, \"marker\": \"pen cap|clip|tape "
        "hook|ground line|none\", \"midpoint_in\": <number|null>, "
        "\"cap_low_in\": <number|null>, \"cap_high_in\": <number|null>, "
        "\"inch_mm\": <number|null>, \"cm_anchor_mm\": <number|null>, "
        "\"tape_visible\": true|false, \"pen_cap_found\": true|false, "
        "\"scale_used\": \"inch_then_cm\"|\"cm\"|\"unclear\", "
        "\"cap_edge\": {\"x\": <0-1>, \"y\": <0-1>}, \"visible_numbers\": "
        "[at most six entries, the digits nearest that point, as printed], "
        "\"confidence\": <0-1>, \"caption\": {\"latitude\": <number|null>, "
        "\"longitude\": <number|null>, \"elevation\": \"<as printed>\", "
        "\"accuracy_m\": <number|null>, \"captured_at\": \"<as printed>\", "
        "\"span_note\": \"<as printed>\", \"span_from\": \"<id as printed>\", "
        "\"span_to\": \"<id as printed>\"}, \"note\": \"...\"}"
    ),
}


# v14 exists because two things were still missing from v13, both reported from
# the field. (1) A frame can hold more than one printed strip - a second tape,
# a folding rule, a level, a label, pencil marks on the timber - and v13 never
# said which one is the measurement, so the nearest or clearest strip could win.
# (2) v13 names a rod, a steel bar and a wooden plank, but its thick-marker rule
# ends at "the blade mark where it leaves the marker", which a rod standing
# BEHIND the blade does not answer: the crew reads the blade where it crosses
# that rod's LOWEST point in the photo, the end at the ground or pit floor, not
# the rod's middle and not its top. v14 states both and reports blade_choice.
# v13, v12, v11, v10 and v9 stay unchanged for a rollback.
def _v14(base: str) -> str:
    """v13 plus blade selection and the lowest point of a rod behind the tape."""
    edits = [
        (
            'The blade may run in either direction, leave the frame at both ends, ',
            'PICK THE RIGHT BLADE FIRST. A photo can hold more than one printed '
            'strip: a second tape held by someone else, a folding rule, a ruler, '
            'a spirit level, a printed label, or the pencil marks on the timber. '
            'Read only the tape blade the measurement point is on - the blade the '
            'marker pins, crosses or stands behind, and the blade that runs to '
            'the thing being measured. A second tape lying nearby, or nearer the '
            'camera, is NOT the measurement: ignore it. The back of a tape is not '
            'a blade either: a strip with a brand name and no graduations is the '
            'reverse side, so read the printed face. If two blades both pass the '
            'marker, read the one the marker actually touches and name that '
            'choice in blade_choice.\n'
            'The blade may run in either direction, leave the frame at both ends, ',
        ),
        (
            'If the blade runs behind the marker instead of across it, the ',
            'A ROD, STICK OR PLANK BEHIND THE BLADE: the tape often passes in '
            'FRONT of a rod or a wooden stick standing in the pit. That object is '
            'the marker, and its LOWEST POINT in the photo - the end that meets '
            'the ground, the soil or the pit floor - is the reading line, never '
            'its middle and never its top. Read the blade mark where the blade '
            'passes that lowest point, and say in note that the lowest point '
            'decided it. If the object\'s bottom is out of frame, use its lowest '
            'visible point and say that the true bottom was not in frame. The '
            'same holds for a rod lying across the blade: the blade mark at the '
            'rod\'s lowest edge is the reading. If the blade is bent, kinked or '
            'doubled over the marker, read the flat printed run beside the '
            'marker, never the fold.\n'
            'If the blade runs behind the marker instead of across it, the ',
        ),
    ]
    for anchor, replacement in edits:
        if anchor not in base:
            raise ValueError(f'tape-v14: anchor not found: {anchor!r}')
        base = base.replace(anchor, replacement, 1)

    schema = '"marker": "pen cap|clip|tape '
    if schema not in base:
        raise ValueError('tape-v14: the reply schema moved')
    return base.replace(
        schema,
        '"blade_choice": "the only blade|the blade the marker touches|other", '
        + schema,
        1,
    )


PROMPTS['tape-v14'] = _v14(PROMPTS['tape-v13'])


# v15 exists because v14's scored notes show the metre-mark rule being used as a
# POINT instead of a unit clue: on three photos the answer was the 1 m / 100 cm
# mark itself (1000 mm) while the marker sat further along the blade, and on two
# more a bare anchor was answered with no ticks added. v13 already warned about
# a bare centimetre anchor, but scoped the warning to a centimetre scale and
# never said the 1 m mark is an anchor too. v15 says both, and adds the sanity
# check that caught none of these reads: small whole numbers beside the point
# are inches, so an answer in the hundreds of centimetres is the unit misread.
def _v15(base: str) -> str:
    """v14 with the metre mark demoted from point to signpost."""
    edits = [
        (
            "never makes the other edge's big numbers centimetres.\n",
            "never makes the other edge's big numbers centimetres. The metre mark "
            'is a signpost for the unit, never the measurement point: the answer '
            'is the blade value at the marker, and the metre mark\'s own value, '
            '100 cm or 1000 mm, is never the answer.\n',
        ),
        (
            '- A BARE ANCHOR IS NOT A READING. When you read the centimetre ',
            '- A BARE ANCHOR IS NOT A READING - THE 1 m MARK IS AN ANCHOR TOO. '
            'Any printed anchor, 40 cm, 100 cm or 1 m, is a ruler mark, not a '
            'measurement: when the marker sits beyond it, the answer includes the '
            'ticks up to the marker and is never the anchor alone. When you read '
            'the centimetre ',
        ),
        (
            'same reading misplaced.\n',
            'same reading misplaced. If the only digits beside the point are '
            'small whole numbers in the teens or twenties, that edge is the inch '
            'edge: those are inches, so an answer in the hundreds of centimetres '
            'is the unit misread by a factor of ten.\n',
        ),
    ]
    for anchor, replacement in edits:
        if anchor not in base:
            raise ValueError(f'tape-v15: anchor not found: {anchor!r}')
        base = base.replace(anchor, replacement, 1)
    return base


PROMPTS['tape-v15'] = _v15(PROMPTS['tape-v14'])


def tol(truth_mm: float, tolerance_mm: float) -> float:
    return max(tolerance_mm, abs(truth_mm) * RELATIVE_TOLERANCE)


# ── truth ────────────────────────────────────────────────────────────────


_NAME = re.compile(r'(\d+(?:\.\d+)?)\s*(cm|mm)\b', re.IGNORECASE)


def truth_from_name(name: str) -> float | None:
    """The millimetres an `Anotation…_<value><unit>` filename carries."""
    for value, unit in _NAME.findall(name):
        mm = float(value) * (10.0 if unit.lower() == 'cm' else 1.0)
        if 1.0 <= mm <= 100_000.0:
            return round(mm, 2)
    return None


def _stem(name: str) -> str:
    lowered = name.lower()
    for suffix in sorted(IMAGE_SUFFIXES, key=len, reverse=True):
        if lowered.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _bare(name: str) -> str:
    """`name` with every trailing image suffix removed ("a.jpg.jpeg" -> "a").

    Not `os.path.splitext`: these files are timestamped, and splitext reads the
    minute in "WhatsApp ... 12.48.12.jpeg" as an extension, which made every
    photo from the same minute overwrite the one before it.
    """
    out = name
    while True:
        stem = _stem(out)
        if stem == out:
            return out
        out = stem


def truth_from_meta(folder: str) -> dict[str, dict]:
    """`stamp-meta.json` as {stem: entry}, or {} when it is not there."""
    for candidate in (folder, os.path.dirname(os.path.abspath(folder))):
        path = os.path.join(candidate, META_NAME)
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as handle:
                meta = json.load(handle)
            return {
                _stem(key): value
                for key, value in meta.items()
                if isinstance(value, dict)
            }
    return {}


def scored(path: str, folder: str, meta: dict) -> tuple[float | None, str, str]:
    """(truth_mm, source, dimension) for one photo."""
    name = os.path.basename(path)
    entry = meta.get(_stem(name)) or {}
    if isinstance(entry.get('value'), (int, float)):
        unit = str(entry.get('unit') or 'mm').lower()
        mm = float(entry['value']) * (10.0 if unit == 'cm' else 1.0)
        return mm, 'stamp-meta', str(entry.get('dimension') or '')
    mm = truth_from_name(name)
    if mm is not None:
        return mm, 'filename', ''
    return None, '', ''


# ── provider ─────────────────────────────────────────────────────────────


def _env_file_key(name: str) -> str:
    """`name` from the repo's `.env`, parsed literally, or ''."""
    path = os.path.join(REPO, '.env')
    try:
        with open(path, encoding='utf-8') as handle:
            for line in handle:
                if not line.startswith(name + '='):
                    continue
                return line.split('=', 1)[1].strip()
    except OSError:
        return ''
    return ''


def config(provider: str = 'auto') -> tuple[str, str, str, str] | None:
    """(provider, url, key, model) for the endpoint this run will call.

    `ai_measure._vision_config()` prefers ``OPENAI_API_KEY`` over every other
    key, and a host that has one would send this harness's model names to
    OpenAI — which answers 404 "model not found" for every photo and reads
    exactly like a broken model. So the provider is resolved here, explicitly.

    ``auto`` means: a configured ``AI_MEASURE_LLM_URL`` is the endpoint, and
    otherwise Gemini. That is what makes the same harness run against Gemini,
    DashScope/Qwen, OpenRouter, vLLM or Ollama with three env vars.
    """
    explicit_url = (os.getenv('AI_MEASURE_LLM_URL') or '').strip()
    explicit_key = (os.getenv('AI_MEASURE_LLM_API_KEY') or '').strip()
    explicit_model = (os.getenv('AI_MEASURE_LLM_MODEL') or '').strip()

    if provider == 'auto':
        # This copy runs outside the app it was written for, so the OpenRouter
        # key in the repo's `.env` leads; the other endpoints stay reachable.
        if explicit_url:
            provider = 'compatible'
        elif (os.getenv('OPENROUTER_API_KEY') or '').strip() or _env_file_key(
            'OPENROUTER_API_KEY'
        ):
            provider = 'openrouter'
        elif (
            (os.getenv('DASHSCOPE_API_KEY') or os.getenv('QWEN_API_KEY') or '').strip()
            or _env_file_key('DASHSCOPE_API_KEY')
            or _env_file_key('QWEN_API_KEY')
        ):
            provider = 'qwen'
        else:
            provider = 'gemini'

    if provider == 'gemini':
        key = explicit_key or (os.getenv('GEMINI_API_KEY') or '').strip() or _env_file_key(
            'GEMINI_API_KEY'
        )
        try:
            from supervision import ai_measure  # the app this harness came from

            url = explicit_url or ai_measure.GEMINI_VISION_URL
        except Exception:
            url = explicit_url or (os.getenv('GEMINI_VISION_URL') or '').strip()
        if not url:
            raise RuntimeError(
                'the gemini provider has no endpoint in this repo: set '
                'AI_MEASURE_LLM_URL (or GEMINI_VISION_URL), or pass '
                '--provider openrouter'
            )
        model = explicit_model or 'gemini-3-flash-preview'
        return 'gemini', url, key, model

    # qwen / any OpenAI-compatible vision endpoint
    if provider == 'openrouter':
        key = (
            explicit_key
            or (os.getenv('OPENROUTER_API_KEY') or '').strip()
            or _env_file_key('OPENROUTER_API_KEY')
        )
        url = (
            explicit_url
            or (os.getenv('OPENROUTER_BASE_URL') or '').strip()
            or OPENROUTER_URL
        )
        return 'openrouter', url, key, explicit_model or OPENROUTER_MODEL

    key = (
        explicit_key
        or (os.getenv('DASHSCOPE_API_KEY') or '').strip()
        or (os.getenv('QWEN_API_KEY') or '').strip()
        or _env_file_key('DASHSCOPE_API_KEY')
        or _env_file_key('QWEN_API_KEY')
    )
    url = (
        explicit_url
        or (os.getenv('QWEN_BASE_URL') or '').strip()
        or QWEN_URL
    )
    model = explicit_model or QWEN_MODEL
    return 'qwen', url, key, model


def data_url(path: str) -> str | None:
    try:
        from PIL import Image, ImageOps

        image = ImageOps.exif_transpose(Image.open(path)).convert('RGB')
        image.thumbnail((MAX_EDGE, MAX_EDGE))
        buffer = io.BytesIO()
        image.save(buffer, format='JPEG', quality=JPEG_QUALITY)
    except Exception:
        return None
    return 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def ask(
    url: str, key: str, model: str, image_url: str, hint: str, prompt: str
) -> tuple[str, int]:
    """One chat-completions call. Returns (reply text, elapsed ms)."""
    import requests

    text = prompt + (f'\nThe element being measured is a {hint}.' if hint else '')
    payload = {
        'model': model,
        'messages': [
            {
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': text},
                    {'type': 'image_url', 'image_url': {'url': image_url}},
                ],
            }
        ],
        'temperature': 0.0,
    }
    if 'generativelanguage.googleapis.com' not in url:
        # The verbose JSON (visible_numbers + numbers + note) was being cut off
        # at 900 tokens on two photos, which scored as BAD_REPLY.
        payload['max_tokens'] = 1400
    else:
        payload['reasoning_effort'] = 'low'
    started = time.monotonic()
    response = requests.post(
        url,
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
        data=json.dumps(payload),
        # A busy model answers 503 quickly; this cap is for a connection that
        # hangs, and one photo must not hold the whole eval open for minutes.
        timeout=60,
    )
    elapsed = int((time.monotonic() - started) * 1000)
    if response.status_code < 200 or response.status_code >= 300:
        raise ProviderError(response.status_code, response.text[:220])
    body = response.json()
    reply = ((body.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    return reply, elapsed


class ProviderError(RuntimeError):
    """A non-2xx answer, with the status the caller decides on.

    A busy model (503) or an exhausted key (429) is a reason to ask the next
    model, not to score the photo as a model failure.
    """

    def __init__(self, status: int, body: str):
        super().__init__(f'HTTP {status}: {body}')
        self.status = status


# The statuses that mean "this model cannot answer right now".
RETRYABLE = {404, 429, 500, 502, 503, 504}


def _caption_text(value) -> str:
    """One caption field, or '' when the model only echoed the schema back.

    A refusal sometimes comes with the template filled in verbatim —
    "<as printed>", "id as printed", "elevation: as printed" — and printing
    that on the record image states a fact the model never read.
    """
    if not isinstance(value, (str, int, float)):
        return ''
    text = str(value).strip()
    if text.startswith('<') and text.endswith('>'):
        return ''
    if text.lower() in {
        'as printed',
        'id as printed',
        'not printed',
        'not recorded',
        'n/a',
        'none',
        'unknown',
    }:
        return ''
    return text


def _parse_json(reply: str) -> dict | None:
    """The first JSON object in a reply, tolerating fences and trailing prose."""
    text = (reply or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```\s*$', '', text)
    start = text.find('{')
    if start < 0:
        return None
    depth, in_string, escape = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == '\\':
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[start : index + 1])
                except ValueError:
                    return None
                return value if isinstance(value, dict) else None
    return None


def parse(reply: str) -> dict | None:
    parsed = _parse_json(reply)
    if not parsed:
        # A reply that is JSON but slightly broken (an unescaped quote in the
        # note, a trailing sentence) still carries the one field that matters.
        # Salvage it rather than scoring the photo as a model failure.
        match = re.search(r'"measurement_mm"\s*:\s*(-?[0-9]+(?:\.[0-9]+)?)', reply)
        if not match:
            return None
        parsed = {
            'measurement_mm': float(match.group(1)),
            'tape_visible': True,
            'note': 'salvaged from an unparseable reply',
        }
    out: dict = {'tape_visible': parsed.get('tape_visible'), 'note': parsed.get('note')}
    for key in ('span_mm', 'clip_mm', 'measurement_mm', 'confidence'):
        value = parsed.get(key)
        out[key] = float(value) if isinstance(value, (int, float)) else None
    # Which marker and which scale the model says it read by. Not scored -- the
    # number is -- but a readings table is unreadable without them, and a run of
    # refusals is diagnosable from this alone.
    for key in ('marker', 'scale_used', 'unit_test'):
        value = parsed.get(key)
        out[key] = value.strip()[:40] if isinstance(value, str) else None
    # The scored number: v3 answers `measurement_mm` (the pen cap); v1/v2
    # answered `clip_mm`, which is the same reading under another name.
    out['answer_mm'] = (
        out['measurement_mm'] if out.get('measurement_mm') is not None else out.get('clip_mm')
    )
    numbers = parsed.get('numbers') or []
    out['numbers'] = [
        row for row in numbers if isinstance(row, dict) and row.get('value') is not None
    ][:40]
    # The GPS/NoteCam box: where the shot was taken and which span it belongs
    # to. Kept apart from the measurement so a coordinate can never be scored
    # as a tape reading.
    caption = parsed.get('caption')
    if isinstance(caption, dict):
        clean = {}
        for key in ('latitude', 'longitude', 'accuracy_m'):
            value = caption.get(key)
            clean[key] = float(value) if isinstance(value, (int, float)) else None
        for key in ('elevation', 'captured_at', 'span_note', 'span_from', 'span_to'):
            clean[key] = _caption_text(caption.get(key))
        out['caption'] = clean
    return out


# ── run ──────────────────────────────────────────────────────────────────


def verdict(parsed: dict | None, truth_mm: float | None, tolerance_mm: float) -> str:
    if parsed is None:
        return 'BAD_REPLY'
    if truth_mm is None:
        return 'UNSCORED'
    answer = parsed.get('answer_mm')
    if answer is None or parsed.get('tape_visible') is False:
        return 'NO_READ'
    error = abs(answer - truth_mm)
    return 'OK' if error <= tol(truth_mm, tolerance_mm) else 'WRONG'


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', nargs='?', default=DEFAULT_FOLDER)
    # Gemini's OpenAI-compatible route lists ids with the `models/` prefix; a
    # bare `gemini-3.8-flash` answers 404 "model not found".
    # `gemini-3-flash-preview` is the one this key can actually reach right now;
    # 3.8 / 3.5 / flash-latest answer 503 (high demand) and 2.5 is closed to new
    # users, so a busy primary must fall through rather than fail the photo.
    parser.add_argument(
        '--provider',
        choices=('auto', 'gemini', 'qwen', 'openrouter'),
        default=os.getenv('TAPE_EVAL_PROVIDER', 'auto'),
        help='which API to call; auto = AI_MEASURE_LLM_URL if set, else Gemini',
    )
    parser.add_argument('--model', default=os.getenv('TAPE_EVAL_MODEL') or None)
    parser.add_argument(
        '--fallback',
        default=os.getenv('TAPE_EVAL_MODEL_FALLBACK'),
        help='comma-separated models to try when the chosen one is busy',
    )
    parser.add_argument(
        '--dry-run', action='store_true', help='print the resolved provider and exit'
    )
    parser.add_argument(
        '--compare',
        default='',
        help='comma-separated models to run over the same photos, one column each',
    )
    parser.add_argument(
        '--prompt',
        choices=sorted(PROMPTS),
        default=PROMPT_VERSION,
        help='which instruction set to send (v2 is scale-aware)',
    )
    parser.add_argument(
        '--show-prompt', action='store_true', help='print the instruction text and exit'
    )
    parser.add_argument('--only', default='', help='only photos whose name starts with this')
    parser.add_argument('--all', action='store_true', help='also run the unlabelled photos')
    parser.add_argument('--tolerance', type=float, default=DEFAULT_TOLERANCE_MM)
    parser.add_argument('--force', action='store_true', help='ignore the reply cache')
    parser.add_argument('--json', default='tmp/gemini_eval_set.json')
    parser.add_argument(
        '--deliver',
        default=None,
        help='folder to write one uploadable record image per photo into',
    )
    parser.add_argument(
        '--patch-corner',
        choices=('tl', 'tr', 'bl', 'br'),
        default='tl',
        help='corner for the record plate; tl by default, because these photos '
        'carry the NoteCam box bottom-left and a watermark bottom-right',
    )
    args = parser.parse_args(argv)

    if args.show_prompt:
        print(PROMPTS[args.prompt])
        return 0

    cfg = config(args.provider)
    if cfg is None:
        print('no vision provider configured (GEMINI_API_KEY / AI_MEASURE_LLM_*)')
        return 2
    provider, url, key, default_model = cfg
    model = args.model or default_model
    if args.fallback is not None:
        fallback = args.fallback
    elif provider == 'gemini':
        # 3.8 / 3.5 / flash-latest answer 503 while busy, so a busy primary
        # must fall through rather than fail the photo.
        fallback = 'gemini-3.8-flash,gemini-3.7-flash,gemini-3.6-flash'
    else:
        fallback = ''
    candidates = [model] + [name.strip() for name in fallback.split(',') if name.strip()]

    if args.dry_run:
        print(
            f'provider={provider} model={model} '
            f'key={"set (" + str(len(key)) + " chars)" if key else "MISSING"}'
        )
        print(f'url={url}')
        print(f'fallbacks={candidates[1:] or "none"}')
        print(f'prompt={args.prompt} ({len(PROMPTS[args.prompt])} chars)')
        print(f'photos={args.folder}')
        if not key:
            print('\nset the key and run again; nothing was sent')
        return 0 if key else 2

    if args.compare:
        return _compare(args, argv, provider, key, model)

    folder = args.folder
    meta = truth_from_meta(folder)
    names = sorted(
        name for name in os.listdir(folder) if name.lower().endswith(IMAGE_SUFFIXES)
    )
    if args.only:
        names = [name for name in names if name.startswith(args.only)]

    cache_path = args.json + '.jsonl'
    os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
    cache: dict[str, dict] = {}
    if os.path.isfile(cache_path) and not args.force:
        with open(cache_path, encoding='utf-8') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                # A cached failure is not an answer: a 429 or a dropped
                # connection must be retried on the next run, or the photo
                # stays scored as a model failure forever.
                if (
                    row.get('model') == model
                    and row.get('prompt') == args.prompt
                    and row.get('parsed')
                ):
                    cache[row['photo']] = row

    rows: list[dict] = []
    quota_exhausted = False
    for name in names:
        path = os.path.join(folder, name)
        truth_mm, source, dimension = scored(path, folder, meta)
        if truth_mm is None and not args.all:
            continue
        cached = cache.get(name)
        answered_by = None
        if cached is not None:
            parsed, elapsed, error = cached.get('parsed'), cached.get('ms', 0), None
            answered_by = cached.get('answered_by')
        else:
            image_url = data_url(path)
            if image_url is None:
                rows.append(
                    {'photo': name, 'truth_mm': truth_mm, 'verdict': 'BAD_IMAGE'}
                )
                continue
            parsed, elapsed, error, answered_by = None, 0, None, None
            reply = ''
            for candidate in candidates:
                try:
                    reply, elapsed = ask(
                        url, key, candidate, image_url, dimension, PROMPTS[args.prompt]
                    )
                except ProviderError as exc:
                    error = str(exc)
                    if exc.status == 429 and provider == 'gemini':
                        # The key's quota is gone, not the model for this photo.
                        # Every later photo would be a 429 too, so stop here and
                        # say so rather than scoring nine photos as failures.
                        quota_exhausted = True
                        break
                    if exc.status == 429:
                        # OpenRouter's 429 is usually one upstream provider
                        # being busy, not the account: the same request often
                        # succeeds 15 s later. Retry once before giving up.
                        time.sleep(15)
                        try:
                            reply, elapsed = ask(
                                url, key, candidate, image_url, dimension, PROMPTS[args.prompt]
                            )
                            parsed, error, answered_by = parse(reply), None, candidate
                            break
                        except Exception as again:  # noqa: BLE001
                            error = str(again)
                            continue
                    if exc.status in RETRYABLE:
                        continue
                    break
                except Exception as exc:  # noqa: BLE001 — one photo must not stop the run
                    # A dropped TLS connection is not an answer about the photo;
                    # one retry, then the next model.
                    error = str(exc)
                    time.sleep(2)
                    try:
                        reply, elapsed = ask(
                            url, key, candidate, image_url, dimension, PROMPTS[args.prompt]
                        )
                    except Exception as again:  # noqa: BLE001
                        error = str(again)
                        continue
                parsed, error, answered_by = parse(reply), None, candidate
                break
            with open(cache_path, 'a', encoding='utf-8') as handle:
                handle.write(
                    json.dumps(
                        {
                            'photo': name,
                            'model': model,
                            'answered_by': answered_by,
                            'prompt': args.prompt,
                            'ms': elapsed,
                            'parsed': parsed,
                            # Kept for debugging: a BAD_REPLY is unreadable
                            # without the text the model actually sent.
                            'reply': reply[:2000],
                            'error': error,
                        }
                    )
                    + '\n'
                )

        row = {
            'photo': name,
            'truth_mm': truth_mm,
            'truth_source': source,
            'dimension': dimension,
            'answer_mm': (parsed or {}).get('answer_mm'),
            'span_mm': (parsed or {}).get('span_mm'),
            'clip_mm': (parsed or {}).get('clip_mm'),
            'measurement_mm': (parsed or {}).get('measurement_mm'),
            'confidence': (parsed or {}).get('confidence'),
            'caption': (parsed or {}).get('caption') or {},
            'tape_visible': (parsed or {}).get('tape_visible'),
            'note': (parsed or {}).get('note'),
            'numbers': (parsed or {}).get('numbers') or [],
            'answered_by': answered_by,
            'ms': elapsed,
            'error': error,
            'verdict': verdict(parsed, truth_mm, args.tolerance),
        }
        row['error_mm'] = (
            round(abs(row['answer_mm'] - truth_mm), 1)
            if row['answer_mm'] is not None and truth_mm is not None
            else None
        )
        row['clip_error_mm'] = (
            round(abs(row['clip_mm'] - truth_mm), 1)
            if row['clip_mm'] is not None and truth_mm is not None
            else None
        )
        rows.append(row)
        print(_line(row), flush=True)
        if quota_exhausted:
            print(
                'quota exhausted — stopping here; re-run later and the cached '
                'photos are not re-billed',
                flush=True,
            )
            break

    report = _summary(rows, args.tolerance, model)
    report['prompt'] = args.prompt
    if quota_exhausted:
        report['stopped_on_quota'] = True
    print(json.dumps(report, indent=2))
    with open(args.json, 'w', encoding='utf-8') as handle:
        json.dump(
            {'model': model, 'prompt': args.prompt, 'summary': report, 'rows': rows},
            handle,
            indent=2,
        )
    print(f'\nwrote {args.json}')
    if args.deliver:
        where = deliver(
            rows, folder, args.deliver, model, args.prompt, args.patch_corner
        )
        print(f'wrote {len(rows)} record images + records.json + records.csv to {where}')
    return 0 if not any(row['verdict'] == 'WRONG' for row in rows) else 1


def _split_flag(argv: list[str], flag: str) -> tuple[list[str], str | None]:
    """argv without `flag value` / `flag=value`, plus the value that was there."""
    out: list[str] = []
    value: str | None = None
    skip = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == flag:
            skip = True
            continue
        if token.startswith(flag + '='):
            value = token.split('=', 1)[1]
            continue
        out.append(token)
    return out, value


def _compare(args, argv: list[str], provider: str, key: str, primary: str) -> int:
    """Run each model over the same photos and print them side by side.

    Each model is a separate process: its own cache file, so a half-finished
    run never mixes two models' answers, and its own quota state, so a 429
    stops only the model that hit it rather than the comparison.
    """
    import subprocess

    extra = [name.strip() for name in args.compare.split(',') if name.strip()]
    models = [primary] + [name for name in extra if name != primary]
    base, _ = _split_flag(argv, '--compare')
    stem = args.json[:-5] if args.json.endswith('.json') else args.json
    reports: dict[str, dict] = {}
    for model in models:
        slug = ''.join(ch if ch.isalnum() or ch in '._-' else '-' for ch in model)
        path = f'{stem}.{slug}.json'
        print(f'\n=== {model} ===', flush=True)
        status = subprocess.run(
            [
                sys.executable,
                os.path.abspath(__file__),
                *base,
                '--model',
                model,
                '--json',
                path,
            ],
            cwd=os.getcwd(),
        ).returncode
        try:
            with open(path, encoding='utf-8') as handle:
                reports[model] = json.load(handle)
        except (OSError, ValueError):
            reports[model] = {'summary': {}, 'rows': []}
        reports[model]['exit'] = status

    print('\n=== comparison ===', flush=True)
    head = ' '.join(f'{name[-18:]:>19}' for name in models)
    print(f'{"photo":34}  truth {head}')
    for name in {row['photo'] for row in reports[models[0]].get('rows', [])}:
        cells = []
        truth = None
        for model in models:
            row = next(
                (r for r in reports[model].get('rows', []) if r['photo'] == name), {}
            )
            if truth is None:
                truth = row.get('truth_mm')
            value = row.get('answer_mm')
            cells.append(
                f'{value:.0f} {row.get("verdict", "?")}'
                if value is not None
                else str(row.get('verdict', '?'))
            )
        truth_text = '    —' if truth is None else f'{truth:5.0f}'
        print(f'{name[:34]:34} {truth_text} ' + ' '.join(f'{cell:>19}' for cell in cells))

    print(
        f'\n{"model":30} {"ok":>3} {"wrong":>5} {"noread":>6} '
        f'{"med_err":>8} {"worst":>7} {"med_s":>6}'
    )
    for model in models:
        summary = reports[model].get('summary') or {}
        median = summary.get('median_error_mm')
        worst = summary.get('worst_error_mm')
        print(
            f'{model[-30:]:30} {summary.get("ok", 0):3d} {summary.get("wrong", 0):5d} '
            f'{summary.get("no_read", 0):6d} '
            f'{median if median is not None else -1:8.0f} '
            f'{worst if worst is not None else -1:7.0f} '
            f'{(summary.get("median_ms") or 0) / 1000:6.1f}'
        )

    with open(args.json, 'w', encoding='utf-8') as handle:
        json.dump(
            {
                'prompt': args.prompt,
                'provider': provider,
                'tolerance_mm': args.tolerance,
                'models': reports,
            },
            handle,
            indent=2,
        )
    print(f'\nwrote {args.json}')
    return 0 if all(report.get('exit') == 0 for report in reports.values()) else 1


CARD_FONTS = (
    'C:/Windows/Fonts/segoeui.ttf',
    'C:/Windows/Fonts/arial.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
)
CARD_FONTS_BOLD = (
    'C:/Windows/Fonts/segoeuib.ttf',
    'C:/Windows/Fonts/arialbd.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
)


def deliver(
    rows: list[dict],
    folder: str,
    out_dir: str,
    model: str,
    prompt_name: str,
    corner: str = 'tl',
) -> str:
    """One uploadable image per photo: the frame with its record burned in.

    The record is a NoteCam-style plate in one corner — white box, black text,
    thin rule — carrying the pen-cap reading and its verdict against the field
    label, the coordinates, elevation, accuracy, capture time and the two span
    ids. These photos already carry a NoteCam box in the bottom-left and a
    tape-evidence panel in the top-right, so the plate defaults to the top-left:
    it sits on untouched ground instead of over the evidence it describes.
    """
    import csv

    from PIL import Image, ImageDraw, ImageFont, ImageOps

    def face(size: int, bold: bool = False):
        for path in (CARD_FONTS_BOLD if bold else CARD_FONTS):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
        if bold:
            return face(size)
        return ImageFont.load_default()

    # Read on white paper, not on a dark band: the verdict colours have to be
    # dark enough to stay legible at a 900 px frame's plate size.
    ink = {
        'OK': (14, 110, 44),
        'WRONG': (176, 32, 26),
        'NO_READ': (146, 96, 8),
        'BAD_REPLY': (146, 96, 8),
        'UNSCORED': (70, 70, 70),
    }
    dark = (18, 18, 18)
    soft = (96, 96, 96)
    os.makedirs(out_dir, exist_ok=True)
    records: list[dict] = []

    for row in rows:
        if row['verdict'] == 'BAD_IMAGE':
            continue
        path = os.path.join(folder, row['photo'])
        try:
            image = ImageOps.exif_transpose(Image.open(path)).convert('RGB')
        except Exception:  # noqa: BLE001 — an unreadable photo must not stop the rest
            continue

        # Sanitised here as well as in parse(), because the reply cache holds
        # rows parsed before that filter existed.
        cap = {
            key: (_caption_text(value) if isinstance(value, str) else value)
            for key, value in (row.get('caption') or {}).items()
        }
        # Some replies put the whole Note block ("Sub span 1M CL1YY TO CL1BBB
        # wip") in the label; keep only the label itself.
        label = cap.get('span_note') or ''
        for code in (cap.get('span_from'), cap.get('span_to')):
            if code and code in label:
                label = label.split(code)[0]
        cap['span_note'] = re.sub(r'\bwip\b', '', label, flags=re.IGNORECASE).strip(' -,: .')

        error = row.get('error_mm')
        verdict = row['verdict']
        tone = ink.get(verdict, dark)
        lines: list[tuple[str, str, tuple[int, int, int]]] = []

        def shown(value, digits: int | None = None) -> str:
            if value is None:
                return '—'
            return f'{value:.{digits}f}' if digits is not None else f'{value:g}'

        # The NoteCam box's own order, so a crew reading the plate finds the
        # same lines in the same places as the box they took the photo with.
        if cap.get('latitude') is not None:
            lines.append((f"Latitude: {cap['latitude']:.6f}", 'body', dark))
        if cap.get('longitude') is not None:
            lines.append((f"Longitude: {cap['longitude']:.6f}", 'body', dark))
        if cap.get('elevation'):
            lines.append((f"Elevation: {cap['elevation']}", 'body', dark))
        if cap.get('accuracy_m') is not None:
            lines.append((f"Accuracy: {shown(cap['accuracy_m'], 2)} m", 'body', dark))
        if cap.get('captured_at'):
            lines.append((f"Time: {cap['captured_at']}", 'body', dark))
        if cap.get('span_note'):
            lines.append((f"Note: {cap['span_note']}", 'body', dark))
        if cap.get('span_from') and cap.get('span_to'):
            lines.append((f"{cap['span_from']} TO {cap['span_to']}", 'body', dark))

        separator = len(lines)
        answer = row.get('answer_mm')
        if answer is None:
            lines.append(('Measurement: not read', 'bold', tone))
        else:
            lines.append(
                (f"Measurement: {answer:g} mm  ({answer / 10:g} cm)", 'bold', tone)
            )
        # A truth label only exists for the annotated eval photos; the field
        # shots are unscored, so their plate shows the reading alone.
        if row.get('truth_mm') is not None:
            lines.append(
                (
                    f"Label: {row['truth_mm']:g} mm   delta {shown(error)} mm   {verdict}",
                    'body',
                    tone,
                )
            )
        lines.append(
            (
                f"{model.split('/')[-1]}  conf {shown(row.get('confidence'), 2)}  "
                f"{prompt_name}",
                'small',
                soft,
            )
        )

        # The record is a plate in one corner: the frame keeps its own size, so
        # the upload is the photo plus a box in the empty corner rather than a
        # photo with a strip bolted underneath.
        w, h = image.size
        short = min(w, h)
        # Sized on the short edge, so a 3840x2160 frame and a 900x1600 one get a
        # plate of the same visual weight.
        size = max(12, min(64, int(short * 0.0185)))
        pad = max(8, int(size * 0.62))
        while True:
            faces = {
                'body': face(size),
                'bold': face(size, bold=True),
                'small': face(int(size * 0.82)),
            }
            probe = ImageDraw.Draw(image)
            widest = max(
                probe.textbbox((0, 0), text, font=faces[kind])[2]
                for text, kind, _ in lines
            )
            # Half the frame is the most a corner plate may claim; past that it
            # starts covering the blade the plate is reporting on.
            if widest + pad * 2 <= w * 0.52 or size <= 11:
                break
            size = int(size * 0.92)
            pad = max(8, int(size * 0.62))

        rope = {'body': 1.34, 'bold': 1.38, 'small': 1.20}
        heights = [int(size * rope[kind]) for _, kind, _ in lines]
        rule_h = max(2, size // 9)
        gap = int(size * 0.34)
        panel_w = widest + pad * 2
        panel_h = sum(heights) + pad * 2 + rule_h + gap
        margin = max(6, int(short * 0.008))

        left = margin if corner in ('tl', 'bl') else w - margin - panel_w
        top = margin if corner in ('tl', 'tr') else h - margin - panel_h

        # Near-opaque white, the way the camera's own NoteCam box prints, but a
        # little translucent so the patch still reads as an overlay on a photo.
        plate = Image.new('RGBA', (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(plate).rectangle(
            [left, top, left + panel_w, top + panel_h],
            fill=(250, 250, 248, 240),
            outline=(30, 30, 30, 255),
            width=max(1, size // 12),
        )
        canvas = Image.alpha_composite(image.convert('RGBA'), plate).convert('RGB')
        draw = ImageDraw.Draw(canvas)

        y = top + pad
        for index, ((text, kind, colour), line_h) in enumerate(zip(lines, heights)):
            if index == separator:
                # A green rule splits what the camera recorded (GPS, span) from
                # the measurement this run produced.
                draw.rectangle(
                    [left + pad, y + int(size * 0.10),
                     left + panel_w - pad, y + int(size * 0.10) + rule_h],
                    fill=(60, 168, 96),
                )
                y += rule_h + gap
            draw.text(
                (left + pad, y + int(size * 0.06)), text, font=faces[kind], fill=colour
            )
            y += line_h

        out_name = _bare(row['photo']) + '_record.jpg'
        out_path = os.path.join(out_dir, out_name)
        canvas.convert('RGB').save(out_path, format='JPEG', quality=92, optimize=True)

        records.append(
            {
                'photo': row['photo'],
                'output': out_name,
                'verdict': verdict,
                'measurement_mm': row.get('answer_mm'),
                'measurement_cm': round(row['answer_mm'] / 10.0, 2)
                if row.get('answer_mm') is not None
                else None,
                'truth_mm': row.get('truth_mm'),
                'error_mm': error,
                'confidence': row.get('confidence'),
                'caption': cap,
                'note': row.get('note'),
                'corner': corner,
                'model': model,
                'prompt': prompt_name,
            }
        )

    with open(os.path.join(out_dir, 'records.json'), 'w', encoding='utf-8') as handle:
        json.dump(records, handle, indent=2, ensure_ascii=False)

    fields = [
        'photo', 'output', 'verdict', 'measurement_mm', 'measurement_cm', 'truth_mm',
        'error_mm', 'latitude', 'longitude', 'elevation', 'accuracy_m', 'captured_at',
        'span_note', 'span_from', 'span_to', 'confidence', 'corner', 'model', 'prompt',
    ]
    # utf-8-sig so Excel on Windows opens the ± in the elevation column right.
    with open(
        os.path.join(out_dir, 'records.csv'), 'w', encoding='utf-8-sig', newline=''
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for record in records:
            row = dict(record)
            row.update(record['caption'])
            writer.writerow(row)
    return out_dir


def _line(row: dict) -> str:
    def num(value):
        return '—' if value is None else f'{value:.0f}'

    verdict_text = row['verdict']
    if row['verdict'] == 'WRONG' and row.get('clip_error_mm') is not None:
        if row['clip_error_mm'] <= DEFAULT_TOLERANCE_MM:
            verdict_text += '/clip'
    note = (row.get('note') or row.get('error') or '').replace('\n', ' ')[:60]
    return (
        f"{row['photo'][:44]:44} truth={num(row.get('truth_mm')):>6} "
        f"read={num(row.get('answer_mm')):>6} "
        f"err={num(row.get('error_mm')):>5} {verdict_text:12} "
        f"{row.get('ms', 0) / 1000:5.1f}s  {note}"
    )


def _summary(rows: list[dict], tolerance_mm: float, model: str) -> dict:
    scored_rows = [row for row in rows if row['truth_mm'] is not None]
    errors = [row['error_mm'] for row in scored_rows if row['error_mm'] is not None]
    times = sorted(row.get('ms', 0) for row in rows if row.get('ms'))
    summary = {
        'model': model,
        'photos': len(rows),
        'scored': len(scored_rows),
        'ok': sum(row['verdict'] == 'OK' for row in rows),
        'wrong': sum(row['verdict'] == 'WRONG' for row in rows),
        'no_read': sum(row['verdict'] == 'NO_READ' for row in rows),
        'bad_reply': sum(row['verdict'] == 'BAD_REPLY' for row in rows),
        'tolerance_mm': tolerance_mm,
        'clip_would_match': sum(
            1
            for row in scored_rows
            if row['verdict'] == 'WRONG'
            and row.get('clip_error_mm') is not None
            and row['clip_error_mm'] <= tol(row['truth_mm'], tolerance_mm)
        ),
    }
    if errors:
        summary['median_error_mm'] = round(sorted(errors)[len(errors) // 2], 1)
        summary['worst_error_mm'] = round(max(errors), 1)
    if times:
        summary['median_ms'] = times[len(times) // 2]
    used: dict[str, int] = {}
    for row in rows:
        if row.get('answered_by'):
            used[row['answered_by']] = used.get(row['answered_by'], 0) + 1
    summary['answered_by'] = used
    return summary


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
