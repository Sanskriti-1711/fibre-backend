#!/usr/bin/env python3
"""Tape Studio — a local test app for the tape reading pipeline.

One page, three triggers, one reader:

  1. frames from the capture app   POST /api/frame   (raw JPEG body or JSON)
  2. uploads                       the Upload panel (or the same HTTP call)
  3. the app camera                webcam / phone camera in the page

Every trigger lands in the same queue, goes through the same prompt/model as
the eval harness, and comes back as one uploadable image: the frame with its
NoteCam-style plate burned into a corner, carrying the reading and span ids.

Two modes, chosen per frame or by the page's Mode switch:

  accurate  the 235b model on the whole frame — the eval's configuration.
  fast      a small Qwen VL model (30b-a3b by default) on the region the
            camera frames, cropped at native pixels instead of the whole frame
            downscaled. The page sends its guide box as a normalised `roi`;
            a 4K frame downscaled to 2000 px turns a millimetre mark into a
            smear, while the framed strip stays at its own resolution.

            `--auto-roi` locates the blade with the reader's tape_band locator
            instead. It is opt-in because the locator is the weak stage: on the
            field set it graded a sunlit trench lip and a yellow PVC pipe as
            "the blade" (see docs/TAPE_STUDIO.md), so a crop built from it can
            show the model the wrong object with full confidence.

Why a queue: a read is ~10-20 s on the 235b model, so a second frame must not
start a second read (that is how two numbers for different frames end up on
screen). Reads run one at a time; a newer live frame supersedes an older one
still waiting. Stored photos and uploads are never dropped — only live frames.

Nothing here re-implements the reader. `gemini_eval_set` supplies config(),
data_url(), ask(), parse(), verdict() and deliver(), so the number and the
plate in this app are the ones the eval measured.

Run (from fiber-backend, with the QGIS PYTHONPATH cleared):

    PYTHONIOENCODING=utf-8 env -u PYTHONPATH -u PYTHONHOME \
      .venv/Scripts/python.exe tools/tape_studio.py

Then open http://localhost:8765
"""
import argparse
import base64
import io
import json
import os
import random
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gemini_eval_set as tape  # noqa: E402

IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.webp')
MAX_BODY = 40 * 1024 * 1024
LIVE_SOURCES = {'live'}

# Fast mode: small model, blade crop instead of the frame. 8b is the escape
# hatch for a slower connection; 30b-a3b is the default because it answers the
# same tape questions at a fraction of the 235b's time.
FAST_MODEL = os.getenv('TAPE_FAST_MODEL', 'qwen/qwen3-vl-30b-a3b-instruct')
FAST_FALLBACK_MODEL = os.getenv('TAPE_FAST_MODEL_FALLBACK', 'qwen/qwen3-vl-8b-instruct')
# The crop is sent at this longest edge; the blade usually has fewer native
# pixels than this, so the crop is not upscaled past its own resolution.
ROI_EDGE = 1600
# Crop width as a multiple of the blade's width: 1.0 would be the blade alone,
# and the pen cap that marks the reading leans outside its long edges, so the
# crop keeps the blade's width in the middle of a wider strip.
ROI_MARGIN = 3.2
# The locator can return a band that is not the tape — a sunlit trench lip
# grades as a long bright band. A blade strip is bright and printed; on the
# field set a dirt strip came back median 123 with 39% of pixels over 150,
# while real blades were 179-252 and 80-95%. The tick ladder alone is not
# enough evidence: read_strip put 103 marks at 0.89 on that dirt strip.
BLADE_MEDIAN_LUMA = 150.0
BLADE_WHITE_SHARE = 0.5

# A live reading only counts once consecutive frames agree. Until then the
# frame is a draft and is thrown away — that is the storage rule as much as the
# reading rule: the platform gets one image per locked run, not the camera's
# frame rate. Tolerance is the harness's rule: max(10 mm, 2%).
LOCK_FRAMES = 3
LOCK_TOL_MM = 10.0
LOCK_TOL_SHARE = 0.02


def box_crop(image, roi, edge=ROI_EDGE):
    """The region the capture framed, at native pixels.

    `roi` is [x, y, w, h] normalised to the frame — the same box the viewfinder
    draws, so the crop contains the blade and its marker by construction, not
    by a vision guess. Returns (crop, info) or (None, reason).
    """
    try:
        x, y, w, h = (float(value) for value in roi)
    except (TypeError, ValueError):
        return None, {'skipped': 'roi must be [x, y, w, h] in 0-1'}
    width, height = image.size
    left = int(round(max(0.0, min(1.0, x)) * width))
    top = int(round(max(0.0, min(1.0, y)) * height))
    right = int(round(min(1.0, x + max(0.02, w)) * width))
    bottom = int(round(min(1.0, y + max(0.02, h)) * height))
    if right - left < 32 or bottom - top < 32:
        return None, {'skipped': 'the roi box is too small to hold a blade'}
    crop = image.crop((left, top, right, bottom))
    return crop, {
        'source': 'guide box',
        'box': [left, top, right - left, bottom - top],
        'out': list(crop.size),
    }


def blade_crop(image, edge=ROI_EDGE, margin=ROI_MARGIN):
    """The blade, straightened, with room for the marker beside it.

    Uses the reader's own locator (`tape_band.find_band`) so the crop is the
    blade the pipeline would measure, not a guess, and checks the band is a
    blade before trusting it: bright, and carrying a tick ladder. Returns
    (crop, info) or (None, info-with-skipped-reason) — the caller then sends
    the frame, which is the accurate path's input anyway.
    """
    import numpy as np
    from PIL import Image
    from supervision import tape_band, tape_reader, tape_ticks

    rgb = np.asarray(image)
    found = tape_band.find_band(rgb)
    if not found.get('found'):
        return None, {'skipped': found.get('reason') or 'no blade was located'}

    strip, _ = tape_reader._rectify(rgb, found)
    grey = np.asarray(strip.convert('L'), dtype=float)
    median = float(np.median(grey))
    white = float((grey > 150).mean())
    if median < BLADE_MEDIAN_LUMA or white < BLADE_WHITE_SHARE:
        return None, {
            'skipped': f'the located band is not a blade (luma {median:.0f}, white {white:.0%})'
        }
    if not tape_reader._ladder_evidence(tape_ticks.read_strip(strip)):
        return None, {'skipped': 'the located band carries no tick ladder'}
    centre = np.asarray(found['centre'], dtype=float)
    axis = np.asarray(found['axis'], dtype=float)
    across = np.asarray(found['across'], dtype=float)
    axis = axis / (np.linalg.norm(axis) or 1.0)
    across = across / (np.linalg.norm(across) or 1.0)
    length = float(found['length_px'])
    width = max(1.0, float(found['width_px']))
    if length <= 0.0:
        return None, None

    half_len = length / 2.0
    half_w = width * margin / 2.0
    quad = []
    # PIL's QUAD maps (top-left, bottom-left, bottom-right, top-right) onto the
    # output rectangle, which is what turns an angled blade into a strip.
    for along, off in (
        (-half_len, -half_w),
        (-half_len, half_w),
        (half_len, half_w),
        (half_len, -half_w),
    ):
        point = centre + axis * along + across * off
        quad.extend((float(point[0]), float(point[1])))

    out_w = int(round(min(edge, max(320.0, length))))
    out_h = int(round(out_w * (width * margin) / length))
    out_h = max(96, min(out_w, out_h))
    crop = image.transform(
        (out_w, out_h), Image.Transform.QUAD, tuple(quad), resample=Image.BICUBIC
    )
    return crop, {
        'centre': [round(float(centre[0]), 1), round(float(centre[1]), 1)],
        'length_px': round(length, 1),
        'width_px': round(width, 1),
        'angle_deg': found.get('angle_deg'),
        'confirmed': bool(found.get('confirmed')),
        'out': [out_w, out_h],
    }


def encode(image, edge):
    """A JPEG data URL, downscaled to `edge` only if it is larger."""
    buffer = io.BytesIO()
    copy = image.copy()
    copy.thumbnail((edge, edge))
    copy.save(buffer, format='JPEG', quality=tape.JPEG_QUALITY)
    return 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


# ── queue ────────────────────────────────────────────────────────────────


class Studio:
    """The job queue, the history, and the one worker that reads frames."""

    def __init__(self, args):
        self.args = args
        self.root = os.path.abspath(args.out)
        self.session = os.path.join(self.root, datetime.now().strftime('%Y%m%d-%H%M%S'))
        self.frames = os.path.join(self.session, 'frames')
        self.images = os.path.join(self.session, 'images')
        self.work = os.path.join(self.session, '.work')
        for path in (self.frames, self.images, self.work):
            os.makedirs(path, exist_ok=True)
        self.records = os.path.join(self.session, 'records.jsonl')

        self.lock = threading.Lock()
        self.pending: deque[str] = deque()
        self.jobs: dict[str, dict] = {}
        self.order: list[str] = []
        self.active: str | None = None
        self.watching = os.path.abspath(args.watch) if args.watch else ''
        if self.watching:
            os.makedirs(self.watching, exist_ok=True)
        self.seen: set[str] = set()
        self.live_vals: list[float] = []
        self.key_configured = bool(self.config()[2])

        threading.Thread(target=self._worker, daemon=True).start()
        if self.watching:
            threading.Thread(target=self._watch, daemon=True).start()

    def config(self):
        return tape.config(self.args.provider)

    # -- intake ----------------------------------------------------------

    def submit(self, source, raw, meta=None):
        """Normalise the bytes, store the frame, queue it. Returns the job."""
        job_id = uuid.uuid4().hex[:12]
        path = os.path.join(self.frames, job_id + '.jpg')
        self._normalise(raw, path)
        job = {
            'id': job_id,
            'source': source,
            'status': 'queued',
            'created': time.time(),
            'photo': job_id + '.jpg',
            'meta': meta or {},
            'ms': None,
            'reading_mm': None,
            'verdict': None,
            'confidence': None,
            'note': None,
            'error': None,
            'image_url': None,
            'frame_url': '/media/frames/' + job_id + '.jpg',
            'elapsed_ms': None,
        }
        with self.lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            # A live frame is a snapshot of a moment; if another one is still
            # waiting, that moment is gone. Keep the newest only.
            if source in LIVE_SOURCES:
                for old in list(self.pending):
                    if self.jobs[old]['status'] == 'queued':
                        self.jobs[old]['status'] = 'dropped'
                        self.jobs[old]['error'] = 'superseded by a newer frame'
                        self.jobs[old]['frame_url'] = None
                        self.pending.remove(old)
                        self._remove(os.path.join(self.frames, self.jobs[old]['photo']))
            self.pending.append(job_id)
        return job

    @staticmethod
    def _normalise(raw, path):
        from PIL import Image, ImageOps

        image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert('RGB')
        image.save(path, format='JPEG', quality=92)

    def _watch(self):
        """Process files that appear in the watched folder.

        This is the capture app that writes to a synced folder: NoteCam-style
        auto-save, an FTP drop, or `adb pull` from the phone. Files present at
        startup are marked seen, so restarting the server does not re-read the
        whole folder.
        """
        for name in os.listdir(self.watching):
            self.seen.add(name)
        while True:
            try:
                names = sorted(os.listdir(self.watching))
            except OSError:
                time.sleep(self.args.watch_interval)
                continue
            for name in names:
                if name in self.seen or not name.lower().endswith(IMAGE_SUFFIXES):
                    continue
                self.seen.add(name)
                path = os.path.join(self.watching, name)
                try:
                    with open(path, 'rb') as handle:
                        raw = handle.read()
                    self.submit('watch', raw, {'file': name})
                except Exception as exc:  # noqa: BLE001 — one bad file must not stop the watch
                    print(f'[watch] skipped {name}: {exc}')
            time.sleep(self.args.watch_interval)

    # -- worker ----------------------------------------------------------

    def _worker(self):
        while True:
            with self.lock:
                job_id = self.pending.popleft() if self.pending else None
                if job_id:
                    self.active = job_id
                    self.jobs[job_id]['status'] = 'reading'
                    self.jobs[job_id]['started'] = time.time()
            if job_id is None:
                time.sleep(0.05)
                continue
            self._read(job_id)
            with self.lock:
                self.active = None

    def _read(self, job_id):
        job = self.jobs[job_id]
        started = time.monotonic()
        mode = str(job['meta'].get('mode') or self.args.mode).lower()
        if mode not in ('fast', 'accurate'):
            mode = 'accurate'
        roi = None
        roi_ms = 0
        staged = None
        try:
            provider, url, key, configured = self.config()
            model = (
                self.args.fast_model if mode == 'fast' else (self.args.model or configured)
            )
            if not key:
                raise RuntimeError(
                    f'no API key for provider {provider}: set OPENROUTER_API_KEY '
                    f'(or AI_MEASURE_LLM_* / DASHSCOPE_API_KEY) in the repo .env'
                )
            path = os.path.join(self.frames, job['photo'])
            if mode == 'fast':
                from PIL import Image

                image = Image.open(path).convert('RGB')
                wanted = job['meta'].get('roi')
                if isinstance(wanted, str):
                    try:
                        wanted = json.loads(wanted)
                    except ValueError:
                        wanted = None
                crop_started = time.monotonic()
                if wanted:
                    crop, roi = box_crop(image, wanted, self.args.roi_edge)
                    roi['source'] = 'guide box'
                elif self.args.auto_roi:
                    crop, roi = blade_crop(
                        image, self.args.roi_edge, self.args.roi_margin
                    )
                    if crop is not None:
                        roi['source'] = 'blade locator'
                else:
                    crop = None
                    roi = {'skipped': 'no roi box sent'}
                roi_ms = int((time.monotonic() - crop_started) * 1000)
                # No crop: the frame is the only honest input, and the fast
                # model can still say "no marker" on it.
                image_url = encode(crop if crop is not None else image, self.args.roi_edge)
            else:
                image_url = tape.data_url(path)
            if not image_url:
                raise RuntimeError('the frame could not be decoded')

            reply, _ = tape.ask(
                url, key, model, image_url, self.args.hint, tape.PROMPTS[self.args.prompt]
            )
            parsed = tape.parse(reply)
            if parsed is None:
                raise RuntimeError('the model reply held no reading: ' + reply[:160])
            parsed = self._with_device_caption(parsed, job['meta'])

            row = {
                'photo': job['photo'],
                'verdict': tape.verdict(parsed, None, tape.DEFAULT_TOLERANCE_MM),
                'answer_mm': parsed.get('answer_mm'),
                'truth_mm': None,
                'error_mm': None,
                'confidence': parsed.get('confidence'),
                'note': parsed.get('note'),
                'caption': parsed.get('caption'),
            }
            plate_dir = os.path.join(self.work, job_id)
            os.makedirs(plate_dir, exist_ok=True)
            staged = os.path.join(self.work, job_id + '_record.jpg')
            try:
                tape.deliver(
                    [row], self.frames, plate_dir, model, self.args.prompt, self.args.corner
                )
                produced = [n for n in os.listdir(plate_dir) if n.endswith('_record.jpg')]
                if not produced:
                    raise RuntimeError('the plate was not written')
                shutil.move(os.path.join(plate_dir, produced[0]), staged)
                with open(os.path.join(plate_dir, 'records.json'), encoding='utf-8') as handle:
                    record = json.load(handle)[0]
            finally:
                shutil.rmtree(plate_dir, ignore_errors=True)

            record.update(
                {
                    'source': job['source'],
                    'id': job_id,
                    'frame': job['photo'],
                    'mode': mode,
                    'model': model,
                    'roi': roi,
                    'roi_ms': roi_ms,
                }
            )
            name = job_id + '_record.jpg'
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if job['source'] in LIVE_SOURCES:
                self._live_step(
                    job, record, staged, name, elapsed_ms, mode, model, roi, roi_ms
                )
            else:
                self._store(
                    job, record, staged, name, 'ready', elapsed_ms, mode, model, roi, roi_ms
                )
            staged = None
        except tape.ProviderError as exc:
            job.update({'status': 'error', 'error': f'model HTTP {exc.status}: {exc}'[:300]})
        except Exception as exc:  # noqa: BLE001 — a failed read is a result, not a crash
            job.update({'status': 'error', 'error': str(exc)[:300]})
        finally:
            job['elapsed_ms'] = int((time.monotonic() - started) * 1000)
            if staged and os.path.exists(staged):
                self._remove(staged)

    @staticmethod
    def _remove(*paths):
        """Delete what a draft or a dropped frame left on disk."""
        for path in paths:
            if not path:
                continue
            try:
                os.remove(path)
            except OSError:
                pass

    def _store(self, job, record, staged, name, status, elapsed_ms, mode, model, roi, roi_ms):
        """Keep this read: its plate in images/, one line in records.jsonl."""
        shutil.move(staged, os.path.join(self.images, name))
        with open(self.records, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        job.update(
            {
                'status': status,
                'reading_mm': record.get('measurement_mm'),
                'verdict': record.get('verdict'),
                'confidence': record.get('confidence'),
                'note': record.get('note'),
                'image_url': '/media/images/' + name,
                'frame_url': '/media/frames/' + job['photo'],
                'ms': elapsed_ms,
                'mode': mode,
                'model': model,
                'roi': roi,
                'roi_ms': roi_ms,
                'agreed_mm': record.get('agreed_mm'),
            }
        )

    def _live_step(self, job, record, staged, name, elapsed_ms, mode, model, roi, roi_ms):
        """A live frame is a draft until its run agrees; drafts cost no disk.

        The frame and its plate are deleted unless three consecutive live
        readings sit within max(10 mm, 2%) of each other. Nothing reaches
        records.jsonl on a draft, so the platform receives one image per locked
        run rather than every frame the camera sent. A refusal breaks the run:
        the next frame starts a new count.

        The last word is kept on the job either way, so the viewfinder can show
        a draft number and its progress without a stored image.
        """
        frame = os.path.join(self.frames, job['photo'])
        reading = record.get('measurement_mm')
        if reading is None:
            self.live_vals.clear()
            self._remove(staged, frame)
            job.update(
                {
                    'status': 'draft',
                    'reading_mm': None,
                    'verdict': record.get('verdict'),
                    'confidence': None,
                    'note': record.get('note'),
                    'image_url': None,
                    'frame_url': None,
                    'ms': elapsed_ms,
                    'mode': mode,
                    'model': model,
                    'roi': roi,
                    'roi_ms': roi_ms,
                    'live_agree': 0,
                    'live_spread_mm': None,
                }
            )
            return
        self.live_vals.append(float(reading))
        del self.live_vals[:-LOCK_FRAMES]
        spread = max(self.live_vals) - min(self.live_vals)
        tolerance = max(LOCK_TOL_MM, LOCK_TOL_SHARE * abs(float(reading)))
        if len(self.live_vals) >= LOCK_FRAMES and spread <= tolerance:
            record['locked'] = True
            record['agreed_mm'] = [round(value, 1) for value in self.live_vals]
            record['spread_mm'] = round(spread, 1)
            self.live_vals.clear()
            self._store(job, record, staged, name, 'locked', elapsed_ms, mode, model, roi, roi_ms)
            return
        self._remove(staged, frame)
        job.update(
            {
                'status': 'draft',
                'reading_mm': reading,
                'verdict': record.get('verdict'),
                'confidence': record.get('confidence'),
                'note': record.get('note'),
                'image_url': None,
                'frame_url': None,
                'ms': elapsed_ms,
                'mode': mode,
                'model': model,
                'roi': roi,
                'roi_ms': roi_ms,
                'live_agree': len(self.live_vals),
                'live_spread_mm': round(spread, 1),
            }
        )

    @staticmethod
    def _with_device_caption(parsed, meta):
        """Device truth beats a guessed caption.

        A frame from the app camera has no NoteCam box to read, and the phone
        knows its own fix. Any field the client sends explicitly overwrites the
        one read off the photo: the span ids and the coordinate come from the
        device, not from OCR of a burned-in box. Nothing is filled in when the
        client sends nothing, so a photo's own box is still used untouched.
        """
        if not meta:
            return parsed
        caption = dict(parsed.get('caption') or {})
        for key in ('latitude', 'longitude', 'accuracy_m'):
            value = meta.get(key)
            if value in (None, '', 'null'):
                continue
            try:
                caption[key] = float(value)
            except (TypeError, ValueError):
                pass
        for key in ('elevation', 'captured_at', 'span_note', 'span_from', 'span_to'):
            value = meta.get(key)
            if value not in (None, '', 'null'):
                caption[key] = str(value)
        if caption:
            parsed['caption'] = caption
        return parsed

    # -- read-out --------------------------------------------------------

    def state(self):
        with self.lock:
            jobs = [dict(self.jobs[j]) for j in reversed(self.order)][:60]
            pending = len(self.pending)
            active = self.active
        for job in jobs:
            if job['status'] != 'ready' and job.get('started'):
                job['live_ms'] = int((time.time() - job['started']) * 1000)
        provider, _, _, model = self.config()
        return {
            'provider': provider,
            'model': self.args.model or model,
            'fast_model': self.args.fast_model,
            'mode': self.args.mode,
            'prompt': self.args.prompt,
            'corner': self.args.corner,
            'key_configured': self.key_configured,
            'watching': self.watching,
            'session': os.path.basename(self.session),
            'pending': pending,
            'active': active,
            'jobs': jobs,
        }

    def sample(self):
        folder = self.args.samples
        names = [
            n for n in os.listdir(folder) if n.lower().endswith(IMAGE_SUFFIXES)
        ] if os.path.isdir(folder) else []
        if not names:
            return None
        name = random.choice(names)
        return {'name': name, 'image': tape.data_url(os.path.join(folder, name))}


# ── HTTP ─────────────────────────────────────────────────────────────────


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows lets a second socket bind the same port when SO_REUSEADDR is on,
    # and requests then go to either process; refusing the rebind turns a stale
    # server into "port in use" instead of two explorers sharing one URL.
    allow_reuse_address = False


class Handler(BaseHTTPRequestHandler):
    studio: Studio

    def log_message(self, fmt, *args):  # quieter than one line per poll
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, content_type='application/octet-stream'):
        with open(path, 'rb') as handle:
            body = handle.read()
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ('/', '/index.html'):
            body = PAGE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == '/api/state':
            self._json(200, self.studio.state())
            return
        if url.path == '/api/sample':
            sample = self.studio.sample()
            if sample is None:
                self._json(404, {'error': 'no sample images in ' + self.studio.args.samples})
            else:
                self._json(200, sample)
            return
        if url.path.startswith('/media/'):
            rel = url.path[len('/media/'):]
            base = self.studio.session
            path = os.path.abspath(os.path.join(base, rel))
            if not path.startswith(base + os.sep) or not os.path.isfile(path):
                self._json(404, {'error': 'not found'})
                return
            self._file(path, 'image/jpeg' if path.lower().endswith(('.jpg', '.jpeg')) else 'image/png')
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != '/api/frame':
            self._json(404, {'error': 'not found'})
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(413, {'error': f'body must be 1 byte .. {MAX_BODY}'})
            return
        raw = self.rfile.read(length)
        meta: dict = {}
        content_type = (self.headers.get('Content-Type') or '').lower()

        try:
            if content_type.startswith('application/json'):
                payload = json.loads(raw.decode('utf-8'))
                image = payload.get('image') or ''
                meta = {k: v for k, v in payload.items() if k != 'image'}
                raw = base64.b64decode(image.split(',', 1)[1] if ',' in image else image)
                source = str(meta.get('source') or 'upload')
            else:
                query = parse_qs(url.query)
                meta = {k: v[0] for k, v in query.items()}
                source = str(meta.get('source') or 'capture-app')
            job = self.studio.submit(source, raw, meta)
        except Exception as exc:  # noqa: BLE001 — bad bytes get a reason, not a traceback
            self._json(400, {'error': f'{type(exc).__name__}: {exc}'})
            return
        self._json(202, {'id': job['id'], 'status': job['status'], 'source': job['source']})


# ── page ─────────────────────────────────────────────────────────────────

PAGE = r"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tape Studio</title>
<style>
  :root{--ink:#141414;--soft:#6b6b6b;--line:#dcdcd8;--bg:#f5f5f2;--card:#fff;--ok:#0e6e2c;--warn:#926008;--bad:#b0201a}
  *{box-sizing:border-box}
  body{margin:0;font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg)}
  header{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;padding:12px 18px;border-bottom:1px solid var(--line);background:var(--card)}
  h1{font-size:16px;margin:0 10px 0 0;letter-spacing:.02em}
  .chip{font-size:12px;background:#eee;border:1px solid var(--line);border-radius:999px;padding:2px 9px;color:var(--soft)}
  .chip.on{color:var(--ok);border-color:#bfe0c8;background:#effaf2}
  .chip.off{color:var(--bad);border-color:#f0c8c5;background:#fdf1f0}
  .chip select{border:0;background:transparent;font:inherit;color:var(--ink);padding:0 2px}
  main{display:grid;grid-template-columns:minmax(320px,420px) 1fr;gap:18px;padding:18px;align-items:start}
  @media(max-width:900px){main{grid-template-columns:1fr}}
  section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
  h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--soft);margin:0 0 10px}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  button{font:inherit;padding:8px 12px;border-radius:8px;border:1px solid var(--line);background:#fbfbfa;cursor:pointer}
  button:hover{background:#f1f1ee}
  button.primary{background:var(--ink);color:#fff;border-color:var(--ink)}
  button.primary:hover{background:#2b2b2b}
  button.mini{padding:5px 9px;font-size:12px}
  .tabs{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
  .tabs button.active{background:var(--ink);color:#fff;border-color:var(--ink)}
  .panel{display:none}
  .panel.active{display:block}
  .drop{border:1.5px dashed #bdbdb6;border-radius:9px;padding:22px;text-align:center;color:var(--soft);background:#fcfcfa}
  .drop.over{border-color:var(--ink);color:var(--ink);background:#f2f2ee}
  code,pre{font:12px/1.5 ui-monospace,Consolas,monospace}
  pre{background:#161616;color:#e9e9e4;padding:11px;border-radius:8px;overflow:auto;margin:8px 0 0}
  .stage{position:relative;border-radius:8px;overflow:hidden;background:#000}
  video{width:100%;display:block;aspect-ratio:4/3;object-fit:cover}
  .guide{position:absolute;left:8%;top:22%;width:84%;height:56%;border:2px dashed rgba(255,255,255,.9);
    border-radius:8px;pointer-events:none;box-shadow:0 0 0 999px rgba(0,0,0,.30)}
  .guide.hidden{display:none}
  .muted{color:var(--soft);font-size:12px}
  #result img{width:100%;border:1px solid var(--line);border-radius:8px;background:#fff}
  .reading{display:flex;align-items:baseline;gap:10px;margin:2px 0 6px}
  .reading b{font-size:34px;letter-spacing:-.02em}
  .reading span{font-size:15px;color:var(--soft)}
  .verdict{font-size:12px;font-weight:600;padding:2px 8px;border-radius:6px;border:1px solid}
  .v-OK{color:var(--ok);border-color:#bfe0c8;background:#effaf2}
  .v-NO_READ,.v-BAD_REPLY{color:var(--warn);border-color:#ecd9ac;background:#fdf8ea}
  .v-UNSCORED{color:#4a4a4a;border-color:#ddd;background:#f4f4f2}
  .v-error{color:var(--bad);border-color:#f0c8c5;background:#fdf1f0}
  .note{color:var(--soft);font-size:13px;margin:8px 0 0;white-space:pre-wrap}
  .history{display:grid;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:8px;margin-top:10px}
  .history figure{margin:0;cursor:pointer;border:1px solid var(--line);border-radius:7px;overflow:hidden;background:#fafaf7}
  .history img{width:100%;aspect-ratio:4/3;object-fit:cover;display:block}
  .history figcaption{font-size:10.5px;color:var(--soft);padding:3px 5px;display:flex;justify-content:space-between;gap:4px}
  .empty{color:var(--soft);font-size:13px;padding:18px 0}
  #toast{position:fixed;right:16px;bottom:16px;background:#1d1d1d;color:#fff;padding:9px 13px;border-radius:8px;font-size:13px;opacity:0;transition:opacity .25s}
  #toast.show{opacity:1}
  label.file{display:inline-block}
  input[type=file]{display:none}
</style>
<header>
  <h1>Tape Studio</h1>
  <span class="chip" id="c-provider">…</span>
  <span class="chip" id="c-model">…</span>
  <span class="chip" id="c-fast">…</span>
  <span class="chip" id="c-prompt">…</span>
  <label class="chip" for="mode">Mode
    <select id="mode">
      <option value="accurate">Accurate</option>
      <option value="fast">Fast</option>
    </select>
  </label>
  <span class="chip" id="c-queue">idle</span>
  <span class="chip" id="c-watch">watch off</span>
  <span class="chip" id="started"></span>
</header>

<main>
  <section>
    <h2>Trigger</h2>
    <div class="tabs">
      <button data-tab="up" class="active">Upload</button>
      <button data-tab="phone">Phone camera</button>
      <button data-tab="web">Webcam</button>
      <button data-tab="cap">Capture app</button>
    </div>

    <div class="panel active" id="p-up">
      <div class="drop" id="drop">Drop a photo here, or
        <label class="file"><button type="button" onclick="document.getElementById('f-up').click()">choose files</button>
        <input id="f-up" type="file" accept="image/*" multiple></label>
      </div>
      <p class="muted">Any number of photos — they queue and are read one at a time.</p>
    </div>

    <div class="panel" id="p-phone">
      <label class="file"><button type="button" class="primary" onclick="document.getElementById('f-phone').click()">Open phone camera</button>
        <input id="f-phone" type="file" accept="image/*" capture="environment"></label>
      <p class="muted">Opens the device camera straight into the reader. Works over plain http
        on the LAN, unlike the webcam panel.</p>
    </div>

    <div class="panel" id="p-web">
      <div class="stage"><video id="video" playsinline muted></video><div class="guide hidden" id="guide"></div></div>
      <div class="row" style="margin-top:9px">
        <button id="b-cam">Start camera</button>
        <button class="primary" id="b-grab" disabled>Grab &amp; read</button>
        <button id="b-live" disabled>Live: off</button>
      </div>
      <p class="muted" id="live-status"></p>
      <p class="muted" id="cam-note">Webcam needs <code>localhost</code> or https.</p>
      <p class="muted">Live sends one frame every 2 s and never stacks them: a newer frame replaces
        one still waiting, and the queue keeps a single read in flight.</p>
      <p class="muted">Frame the blade inside the dashed box. <b>Fast</b> mode sends only that box,
        at its own pixels, to the 30b model — a draft number, so check it against the blade.</p>
    </div>

    <div class="panel" id="p-cap">
      <div class="row">
        <button class="primary" id="b-sample">Send a sample frame</button>
        <button id="b-watchhint">Show the HTTP call</button>
      </div>
      <p class="muted">This is the capture app's route: the app POSTs each finished frame to
        <code>/api/frame</code>. The button posts a real photo through that same endpoint.</p>
      <pre id="curl">curl -s -X POST http://localhost:8765/api/frame \
  -H "Content-Type: image/jpeg" \
  --data-binary @frame.jpg

# with device metadata (form fields become the plate's NoteCam lines)
curl -s -X POST "http://localhost:8765/api/frame?source=capture-app&span_note=Sub%20span%201E&span_from=CL1YY&span_to=CL1BBB&latitude=18.5204&longitude=73.8567" \
  -H "Content-Type: image/jpeg" \
  --data-binary @frame.jpg</pre>
    </div>
  </section>

  <section id="result">
    <h2>Last read</h2>
    <div id="latest" class="empty">No frame read yet.</div>
    <h2 style="margin-top:16px">Session</h2>
    <div class="history" id="history"></div>
    <p class="muted" id="session-path"></p>
  </section>
</main>
<div id="toast"></div>

<script>
const $ = s => document.querySelector(s);
let liveTimer = null, stream = null, latestShown = null;

document.querySelectorAll('.tabs button').forEach(b => b.onclick = () => {
  document.querySelectorAll('.tabs button').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x => x.classList.remove('active'));
  b.classList.add('active');
  $('#p-' + b.dataset.tab).classList.add('active');
});

function toast(text){
  const t = $('#toast'); t.textContent = text; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2600);
}

// The box drawn over the viewfinder; fast mode crops exactly this.
const GUIDE = [0.08, 0.22, 0.84, 0.56];

const modeSel = $('#mode');
modeSel.value = localStorage.getItem('tapeMode') || modeSel.value;
modeSel.onchange = () => localStorage.setItem('tapeMode', modeSel.value);

async function postFrame(body, meta){
  const payload = Object.assign({image: body, mode: modeSel.value}, meta || {});
  const res = await fetch('/api/frame', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  const out = await res.json();
  if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
  return out;
}

function fileToDataURL(file){
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

// uploads -------------------------------------------------------------
async function sendFiles(files, source){
  for (const file of files) {
    try { await postFrame(await fileToDataURL(file), {source: source, file: file.name}); }
    catch (e) { toast(e.message); }
  }
}
$('#f-up').onchange = e => sendFiles(e.target.files, 'upload');
$('#f-phone').onchange = e => sendFiles(e.target.files, 'phone');
const drop = $('#drop');
['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => {e.preventDefault(); drop.classList.add('over');}));
['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => {e.preventDefault(); drop.classList.remove('over');}));
drop.addEventListener('drop', e => sendFiles(e.dataTransfer.files, 'upload'));

// webcam ---------------------------------------------------------------
async function startCam(){
  try {
    stream = await navigator.mediaDevices.getUserMedia(
      {video: {facingMode: {ideal: 'environment'}, width: {ideal: 1920}}, audio: false});
    $('#video').srcObject = stream;
    $('#b-grab').disabled = false; $('#b-live').disabled = false;
    $('#guide').classList.remove('hidden');
    $('#b-cam').textContent = 'Stop camera';
    $('#b-cam').onclick = stopCam;
  } catch (e) {
    $('#cam-note').textContent = 'Camera blocked: ' + e.message + ' — use the Phone camera tab instead.';
  }
}
function stopCam(){
  if (stream) stream.getTracks().forEach(t => t.stop());
  stream = null;
  $('#guide').classList.add('hidden');
  $('#b-grab').disabled = true; $('#b-live').disabled = true;
  $('#b-cam').textContent = 'Start camera'; $('#b-cam').onclick = startCam;
  stopLive();
}
$('#b-cam').onclick = startCam;

function grab(){
  const v = $('#video');
  if (!v.videoWidth) return null;
  const c = document.createElement('canvas');
  c.width = v.videoWidth; c.height = v.videoHeight;
  c.getContext('2d').drawImage(v, 0, 0);
  return c.toDataURL('image/jpeg', 0.9);
}
// The phone knows its own fix; a camera frame has no NoteCam box to read.
function fix(){
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  const meta = {captured_at: pad(d.getDate()) + '-' + pad(d.getMonth() + 1) + '-' +
    d.getFullYear() + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes())};
  return new Promise(resolve => {
    if (!navigator.geolocation || !navigator.geolocation.getCurrentPosition) return resolve(meta);
    navigator.geolocation.getCurrentPosition(
      p => {
        meta.latitude = p.coords.latitude;
        meta.longitude = p.coords.longitude;
        meta.accuracy_m = p.coords.accuracy;
        resolve(meta);
      },
      () => resolve(meta),
      {enableHighAccuracy: true, timeout: 3000, maximumAge: 15000}
    );
  });
}
$('#b-grab').onclick = async () => {
  const shot = grab(); if (!shot) return;
  try { await postFrame(shot, Object.assign({source: 'webcam', roi: GUIDE}, await fix())); }
  catch (e) { toast(e.message); }
};
$('#b-live').onclick = () => liveTimer ? stopLive() : startLive();
function startLive(){
  $('#b-live').textContent = 'Live: on';
  const tick = async () => {
    const shot = grab();
    if (shot) { try { await postFrame(shot, Object.assign({source: 'live', roi: GUIDE}, await fix())); } catch (e) {} }
  };
  tick(); liveTimer = setInterval(tick, 2000);
}
function stopLive(){
  if (liveTimer) clearInterval(liveTimer);
  liveTimer = null; $('#b-live').textContent = 'Live: off';
}

// capture app ----------------------------------------------------------
$('#b-sample').onclick = async () => {
  try {
    const res = await fetch('/api/sample');
    const sample = await res.json();
    if (!res.ok) throw new Error(sample.error);
    await postFrame(sample.image, {source: 'capture-app', file: sample.name});
    toast('frame sent: ' + sample.name);
  } catch (e) { toast(e.message); }
};
$('#b-watchhint').onclick = () => $('#p-cap').querySelector('pre').scrollIntoView({behavior: 'smooth'});

// state ----------------------------------------------------------------
function paint(state){
  $('#c-provider').textContent = state.provider;
  $('#c-model').textContent = state.model.split('/').pop();
  $('#c-fast').textContent = 'fast ' + state.fast_model.split('/').pop();
  $('#c-prompt').textContent = state.prompt + ' · ' + state.corner;
  $('#c-prompt').className = 'chip';
  $('#c-watch').textContent = state.watching ? ('watch: ' + state.watching.split(/[\\/]/).pop()) : 'watch off';
  $('#c-watch').className = 'chip ' + (state.watching ? 'on' : 'off');
  const keyChip = $('#c-provider'); keyChip.className = 'chip ' + (state.key_configured ? 'on' : 'off');
  if (!state.key_configured) $('#c-queue').textContent = 'no API key';
  const busy = state.active ? 1 : 0;
  $('#c-queue').textContent = state.active
    ? 'reading · ' + state.pending + ' waiting'
    : (state.pending ? state.pending + ' waiting' : 'idle');
  $('#c-queue').className = 'chip ' + (busy || state.pending ? 'on' : '');

  const jobs = state.jobs || [];
  const newest = jobs.find(j => j.status === 'ready' || j.status === 'locked' || j.status === 'error' || j.status === 'draft');
  const reading = jobs.find(j => j.status === 'reading');
  const lastLive = jobs.find(j => j.source === 'live' && j.status !== 'dropped' && j.status !== 'queued' && j.status !== 'reading');
  const liveLine = $('#live-status');
  if (liveLine) {
    if (lastLive && lastLive.status === 'locked') {
      liveLine.innerHTML = '<b style="color:var(--ok)">Locked ' + Math.round(lastLive.reading_mm) +
        ' mm</b> · three frames agreed — this one is stored';
    } else if (lastLive && lastLive.status === 'draft') {
      liveLine.innerHTML = lastLive.reading_mm == null
        ? '<b style="color:var(--warn)">draft</b> · nothing to read, run reset'
        : '<b style="color:var(--warn)">draft ' + Math.round(lastLive.reading_mm) + ' mm</b> · ' +
          (lastLive.live_agree || 0) + '/3 frames agree — not stored';
    } else if (lastLive) {
      liveLine.innerHTML = '<b style="color:var(--bad)">error</b> · ' + esc(lastLive.error || '');
    } else {
      liveLine.textContent = '';
    }
  }
  if (reading && (!newest || reading.created > newest.created)) {
    $('#latest').className = 'empty';
    $('#latest').textContent = 'Reading frame from ' + reading.source + ' … ' +
      Math.round((reading.live_ms || 0) / 100) / 10 + ' s';
    latestShown = null;
  } else if (newest && newest.id !== latestShown) {
    latestShown = newest.id; renderLatest(newest);
  }

  const box = $('#history');
  const ready = jobs.filter(j => j.status === 'ready' || j.status === 'locked');
  if (!ready.length) { box.innerHTML = '<p class="muted">Nothing read yet.</p>'; }
  else {
    box.innerHTML = ready.slice(0, 24).map(j =>
      '<figure data-id="' + j.id + '"><img src="' + j.image_url + '" loading="lazy">' +
      '<figcaption><span>' + j.source + '</span><span>' +
      (j.reading_mm == null ? '—' : Math.round(j.reading_mm) + ' mm') + '</span></figcaption></figure>'
    ).join('');
    box.querySelectorAll('figure').forEach(f => f.onclick = () =>
      renderLatest(jobs.find(j => j.id === f.dataset.id), jobs));
  }
  const last = jobs[0];
  if (last) $('#session-path').textContent = state.jobs.length + ' frame(s) this session · ' +
    'plates saved under tmp/tape_studio/' + (state.session || '');
}

function renderLatest(job, jobs){
  if (!job) return;
  const el = $('#latest');
  if (job.status === 'draft') {
    el.className = '';
    el.innerHTML =
      '<div class="reading"><b>' + (job.reading_mm == null ? 'not read' : Math.round(job.reading_mm) + ' mm') +
        '</b><span class="verdict v-NO_READ">draft ' + (job.live_agree || 0) + '/3</span></div>' +
      '<p class="muted">' + esc(job.source) + ' · ' + esc(job.mode || '') +
        (job.ms ? ' · ' + (job.ms / 1000).toFixed(1) + ' s' : '') + '</p>' +
      (job.note ? '<p class="note">' + esc(job.note) + '</p>' : '') +
      '<p class="muted">Draft: the frame was deleted. A live frame is kept only when three consecutive reads agree.</p>';
    return;
  }
  if (job.status === 'error') {
    el.className = '';
    el.innerHTML = '<div class="reading"><b>—</b><span class="verdict v-error">' +
      esc(job.source) + '</span></div><p class="note">' + esc(job.error || '') + '</p>' +
      (job.frame_url ? '<img src="' + job.frame_url + '" style="margin-top:10px">' : '');
    return;
  }
  const mm = job.reading_mm;
  el.className = '';
  el.innerHTML =
    '<img src="' + job.image_url + '">' +
    '<div class="reading" style="margin-top:12px">' +
      '<b>' + (mm == null ? 'not read' : Math.round(mm) + ' mm') + '</b>' +
      (mm == null ? '' : '<span>' + (mm / 10).toFixed(1) + ' cm</span>') +
      '<span class="verdict v-' + job.verdict + '">' + job.verdict + '</span>' +
      (job.status === 'locked'
        ? '<span class="verdict v-OK">LOCKED 3/3</span>'
        : '') +
    '</div>' +
    '<p class="muted">' + esc(job.source) + ' · ' + esc(job.mode || '') +
      (job.ms ? ' · ' + (job.ms / 1000).toFixed(1) + ' s' : '') +
      (job.roi ? (job.roi.out
        ? ' · ROI ' + job.roi.out[0] + '×' + job.roi.out[1] + ' (crop ' + (job.roi_ms || 0) + ' ms)'
        : ' · ROI skipped') : '') +
      (job.confidence != null ? ' · conf ' + Number(job.confidence).toFixed(2) : '') + '</p>' +
    (job.note ? '<p class="note">' + esc(job.note) + '</p>' : '') +
    (job.frame_url ? '<p class="muted" style="margin-top:8px"><a href="' + job.frame_url +
      '" target="_blank">frame that was read</a></p>' : '');
}

function esc(s){ return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

async function poll(){
  try {
    const state = await (await fetch('/api/state')).json();
    paint(state);
  } catch (e) { $('#c-queue').textContent = 'server unreachable'; }
}
poll(); setInterval(poll, 900);
</script>
"""


# ── entry ────────────────────────────────────────────────────────────────


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--host', default='0.0.0.0', help='0.0.0.0 so a phone on the LAN can reach it')
    parser.add_argument('--provider', default='openrouter', choices=('auto', 'gemini', 'qwen', 'openrouter'))
    parser.add_argument('--model', default=os.getenv('TAPE_EVAL_MODEL') or None)
    parser.add_argument(
        '--mode',
        default=os.getenv('TAPE_STUDIO_MODE', 'accurate'),
        choices=('accurate', 'fast'),
        help='default read mode; each frame may override it',
    )
    parser.add_argument('--fast-model', default=FAST_MODEL)
    parser.add_argument('--roi-edge', type=int, default=ROI_EDGE)
    parser.add_argument('--roi-margin', type=float, default=ROI_MARGIN)
    parser.add_argument(
        '--auto-roi',
        action='store_true',
        help='fast mode crops the located blade when no roi box is sent (locator is weak)',
    )
    parser.add_argument('--prompt', default='tape-v9', choices=sorted(tape.PROMPTS))
    parser.add_argument('--corner', default='tl', choices=('tl', 'tr', 'bl', 'br'))
    parser.add_argument('--hint', default='', help='element being measured, appended to the prompt')
    parser.add_argument('--samples', default=tape.DEFAULT_FOLDER, help='folder the capture-app sample is drawn from')
    parser.add_argument('--watch', default=os.path.join(tape.BACKEND, 'tmp', 'tape_inbox'),
                        help='photos arriving here are read automatically; empty string disables')
    parser.add_argument('--watch-interval', type=float, default=1.5)
    parser.add_argument('--out', default=os.path.join(tape.BACKEND, 'tmp', 'tape_studio'))
    args = parser.parse_args(argv)

    if args.model:
        # config() reads the model from the environment; an explicit flag wins.
        os.environ['AI_MEASURE_LLM_MODEL'] = args.model
        if args.provider == 'openrouter':
            os.environ['OPENROUTER_BASE_URL'] = tape.OPENROUTER_URL
    if args.provider == 'openrouter' and not (os.getenv('AI_MEASURE_LLM_MODEL') or '').strip():
        os.environ['AI_MEASURE_LLM_MODEL'] = tape.OPENROUTER_MODEL

    studio = Studio(args)
    Handler.studio = studio
    provider, url, key, model = studio.config()
    print(
        f'[tape-studio] {provider} · {args.prompt} · corner {args.corner} · default mode {args.mode}'
    )
    print(
        f'[tape-studio] accurate {args.model or model} · fast {args.fast_model}'
        + (' · auto ROI' if args.auto_roi else ' · ROI = guide box')
    )
    print(f'[tape-studio] key: {"set" if key else "MISSING"} · session {studio.session}')
    if studio.watching:
        print(f'[tape-studio] watching {studio.watching} every {args.watch_interval}s')
    print(f'[tape-studio] http://localhost:{args.port}  (POST /api/frame for the capture app)')

    try:
        server = Server((args.host, args.port), Handler)
    except OSError as exc:
        print(f'[tape-studio] cannot listen on {args.host}:{args.port}: {exc}', file=sys.stderr)
        print('[tape-studio] another copy is still running; stop it or use --port', file=sys.stderr)
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n[tape-studio] stopped', flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
