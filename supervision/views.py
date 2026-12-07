import logging
import time

from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from projects.api.access import engineer_can_access
from projects.api.layers import editable_feature_ids
from projects.models import Feature, Project
from projects.photo_gallery import attach_photos
from supervision import (
    ai_measure,
    evidence_stamp,
    tape_framing,
    tape_lock,
    tape_measure,
    tape_qwen,
    tape_reader,
)
from supervision.design_change import (
    REQUEST_PENDING,
    project_requests,
    request_design_revision,
    requests_for,
)
from supervision.models import FeatureDecisionRecord, FeaturePhoto
from supervision.serializers import FeatureDecisionRecordSerializer, FeaturePhotoSerializer


logger = logging.getLogger(__name__)

# What the clip reading adds to the tape-measurement response, and none of the
# detector's working detail: the app shows the number, the face it was taken at
# and, when there is no number, why.
CLIP_FIELDS = (
    'usable',
    'reason',
    'stage',
    'reading_mm',
    'unit',
    'reference_face',
    'label',
    'divisions_to_face',
    # A reading the numbers earned while a check stayed weak goes out anyway,
    # marked low-confidence with the reason: the crew asked for the number even
    # when the blade could not be fully confirmed.
    'confidence',
    'low_confidence',
    'confidence_note',
)


def _clip_reading(photo, hint: str = '') -> dict:
    """The tape reading on this photo, from the engine in use.

    Qwen (``tape_qwen``) reads the whole frame and answers the number at the
    measurement point; the local reader measures the blade and its clip. Both
    return the same verdict shape, so everything downstream is one path. A
    photo either engine trips on must not turn a working endpoint into a 500:
    the verdict, the reason and the stage that stopped it all travel in the
    response.
    """
    try:
        photo.image.open('rb')
        data = photo.image.read()
        photo.image.close()
    except Exception:
        return {'usable': False, 'reason': 'the photo could not be opened', 'stage': 'photo'}
    if not data:
        return {'usable': False, 'reason': 'the photo could not be opened', 'stage': 'photo'}
    try:
        if tape_qwen.engine() == 'qwen':
            # The app's viewfinder does not trust one frame: it locks on three
            # readings that agree within 15 mm. A stored photo is one frame, so
            # the same rule runs over three independent looks at it -- one
            # model answer is one frame's worth of evidence, and the number
            # saved here should pass the test the overlay applies.
            reading, _lock = tape_lock.read_locked(
                lambda look: tape_qwen.read_bytes(data, hint=hint, look=look),
                budget_s=tape_lock.BUDGET_S,
            )
            return reading
        return tape_reader.read_bytes(data)
    except Exception:
        logger.exception('Tape reading failed for photo %s', photo.id)
        return {
            'usable': False,
            'reason': 'the tape reader failed on this photo',
            'stage': 'reader',
        }


def _clip_summary(result: dict) -> dict:
    """The clip reading, trimmed for the response."""
    summary = {key: result.get(key) for key in CLIP_FIELDS}
    blade = result.get('clip') or {}
    summary['blade_confirmed'] = bool(blade.get('blade_confirmed'))
    summary['tape_angle_deg'] = blade.get('tape_angle_deg')
    return summary


def _clip_readings(clip: dict) -> list[dict]:
    """The clip reading as the one mark on the blade that it is.

    A clip reading is a point, not a span between two printed numbers, so this
    is a single entry and it is in millimetres whatever unit the blade prints.
    It exists so the response and the stamped panel can say what number the span
    was taken from, and where.
    """
    if not clip.get('usable') or clip.get('reading_mm') is None:
        return []
    return [
        {
            'value': round(float(clip['reading_mm']), 1),
            'unit': 'mm',
            'x': 1.0,
            'confidence': 0.5 if clip.get('low_confidence') else 0.9,
        }
    ]


def _qwen_measurement(spec: dict | None, reading: dict) -> dict | None:
    """The form value a model reading becomes, in the tape endpoint's shape.

    ``tape_measure.measure_clip`` writes a note about the clip's reference
    face; a model has no clip detector, so the value is converted here and the
    endpoint says which engine answered instead of claiming a face.
    """
    if spec is None or not reading.get('usable'):
        return None
    try:
        millimetres = float(reading.get('reading_mm'))
    except (TypeError, ValueError):
        return None
    if millimetres <= 0:
        return None
    value = round(millimetres / 1000.0, 2) if spec['unit'] == 'm' else int(round(millimetres))
    confidence = reading.get('model_confidence')
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 0.6
    return {
        'key': spec['key'],
        'label': spec['label'],
        'value': value,
        'unit': spec['unit'],
        'confidence': round(confidence, 2),
    }


def _can_edit_feature_photos(request, feature) -> bool:
    """The engineer assigned to this feature's scope, or a planner/admin.

    Reading the gallery stays open to any signed-in user (the review pages show
    the same evidence); writing follows the same assignment scopes as the map's
    edit lock. Checking only project membership would let a feature- or
    layer-scoped engineer write evidence onto every feature in the project.
    """
    if not engineer_can_access(request, feature.project):
        return False

    editable_ids = editable_feature_ids(request, feature.project)
    return editable_ids is None or str(feature.id) in editable_ids


def _attach_photos(feature, uploads, user):
    """Append uploads to a feature's gallery (projects.photo_gallery owns the rules)."""
    return attach_photos(
        photos=feature.photos,
        model=FeaturePhoto,
        owner_field='feature',
        owner=feature,
        uploads=uploads,
        user=user,
        allowed_content_types=FeaturePhoto.ALLOWED_CONTENT_TYPES,
        max_bytes=FeaturePhoto.MAX_BYTES,
        max_per_feature=FeaturePhoto.MAX_PER_FEATURE,
    )


class FeaturePhotosView(APIView):
    """GET/POST /api/features/<feature_id>/photos/

    POST accepts one or more files under the ``photos`` key (repeat the key for
    multiple files); ``photo`` is also accepted for convenience.
    """

    def get(self, request, feature_id):
        try:
            feature = Feature.objects.get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                'count': feature.photos.count(),
                'max_photos': FeaturePhoto.MAX_PER_FEATURE,
                'results': FeaturePhotoSerializer(
                    feature.photos.all(), many=True, context={'request': request}
                ).data,
            }
        )

    def post(self, request, feature_id):
        try:
            feature = Feature.objects.get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not _can_edit_feature_photos(request, feature):
            return Response(
                {'detail': 'Not allowed to add photos to this feature'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not feature.is_inspection_editable:
            return Response(
                {
                    'detail': (
                        'This inspection has been submitted and its evidence is locked for review.'
                    ),
                    'status': feature.status,
                },
                status=status.HTTP_409_CONFLICT,
            )

        uploads = request.FILES.getlist('photos') or request.FILES.getlist('photo')
        if not uploads:
            return Response(
                {'detail': 'No photos provided'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        created, error = _attach_photos(feature, uploads, request.user)
        if error:
            return error

        # Stamp before responding: the gallery renders `url`, which is the
        # stamped copy, and a URL that answers only after a second request is
        # how an upload looks broken on a slow field connection.
        for photo in created:
            evidence_stamp.stamp_and_record(photo)

        return Response(
            {
                'count': feature.photos.count(),
                'max_photos': FeaturePhoto.MAX_PER_FEATURE,
                'uploaded': FeaturePhotoSerializer(
                    created, many=True, context={'request': request}
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


class FeaturePhotoDetailView(APIView):
    """DELETE /api/features/<feature_id>/photos/<photo_id>/"""

    def delete(self, request, feature_id, photo_id):
        try:
            photo = FeaturePhoto.objects.select_related('feature').get(
                id=photo_id, feature_id=feature_id
            )
        except FeaturePhoto.DoesNotExist:
            return Response(
                {'detail': 'Photo not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not _can_edit_feature_photos(request, photo.feature):
            return Response(
                {'detail': 'Not allowed to remove photos from this feature'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not photo.feature.is_inspection_editable:
            return Response(
                {
                    'detail': (
                        'This inspection has been submitted and its evidence is locked for review.'
                    ),
                    'status': photo.feature.status,
                },
                status=status.HTTP_409_CONFLICT,
            )

        if photo.annotated_image:
            photo.image.storage.delete(photo.annotated_image)
        photo.image.delete(save=False)
        photo.delete()

        return Response(
            {
                'detail': 'Photo deleted',
                'count': FeaturePhoto.objects.filter(feature_id=feature_id).count(),
            },
            status=status.HTTP_200_OK,
        )


class ProjectFeatureStatusesAPIView(APIView):
    """GET /api/projects/<project_id>/feature-statuses/

    Every feature's id and status across all layers, in one small payload. The
    project map only needs these to colour features; the per-layer detail
    endpoint repeats the full field schema per feature (MBs per layer).
    """

    def get(self, request, project_id):
        if not Project.objects.filter(id=project_id).exists():
            return Response(
                {'detail': 'Project not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        features = Feature.objects.filter(project_id=project_id).values('id', 'layer_id', 'status')

        return Response(
            {
                'project_id': str(project_id),
                'features': list(features),
            }
        )


class FeatureDecisionListView(APIView):
    """GET /api/features/<feature_id>/decisions/

    The append-only decision history of one feature: every time a reviewer
    accepted work outside the design tolerance, with the comparison as it stood
    at that moment. Read-only by design — a decision record is evidence, so
    there is deliberately no write, edit or delete route (INTEGRATION_PLAN.md
    §3 Stage 6)."""

    def get(self, request, feature_id):
        try:
            feature = Feature.objects.get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        records = FeatureDecisionRecord.objects.filter(feature_id=feature_id).select_related(
            'project', 'feature', 'reviewer'
        )

        return Response(
            {
                'feature_id': str(feature_id),
                'count': records.count(),
                'results': FeatureDecisionRecordSerializer(records, many=True).data,
                # The design-change loop's side of the history: which records
                # have already been taken to the LLD stage, and when. Read here
                # rather than in a second request so the audit page can label
                # each entry on first paint.
                'revision_requests': requests_for(feature),
            }
        )


class FeatureDesignRevisionView(APIView):
    """POST /api/features/<feature_id>/request-design-revision/

    The design-change loop's only write (INTEGRATION_PLAN.md §3 Stage 6.3): the
    reviewer of an accepted deviation asks for the next LLD version. It records
    the request on the LLD timeline and notifies the planners, then points at
    the LLD review page; it never creates or edits a design version itself.

    ``409`` when the feature has no approved-with-deviation record — there is
    nothing for the design stage to act on, and a request without a deviation
    would be an unexplained timeline entry. Repeating the call for the same
    record returns the first request with ``duplicate: true`` rather than
    writing a second one.
    """

    def post(self, request, feature_id):
        try:
            feature = Feature.objects.select_related('project').get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        note = (request.data.get('note') or '').strip()[:2000]
        payload = request_design_revision(feature, actor=request.user, note=note)
        if payload is None:
            return Response(
                {
                    'detail': (
                        'This feature has no approved deviation to revise. A design revision '
                        'is only meaningful after work was accepted outside the design.'
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {**payload, 'requests': requests_for(feature)},
            status=status.HTTP_200_OK if payload['duplicate'] else status.HTTP_201_CREATED,
        )


class ProjectDesignRevisionRequestsView(APIView):
    """GET /api/ftth/lld/projects/<project_id>/revision-requests/

    The design-change loop read from the design side: every request raised
    against this project's designs, with the ones still waiting on a new LLD run
    first. Registered on the LLD URL space because the reader is the LLD review
    page, which is keyed by ``FtthProject.pk`` (see
    ``design_change.project_requests``).
    """

    def get(self, request, project_id):
        rows = project_requests(project_id)
        return Response(
            {
                'project_id': str(project_id),
                'count': len(rows),
                'pending_count': sum(1 for row in rows if row['status'] == REQUEST_PENDING),
                'results': rows,
            }
        )


class ProjectDecisionListView(APIView):
    """GET /api/projects/<project_id>/decisions/

    Every deviation recorded on a supervision project, newest first, so the
    project page can show what was accepted without walking the features.
    Optional ``layer`` narrows it to one layer.
    """

    def get(self, request, project_id):
        if not Project.objects.filter(id=project_id).exists():
            return Response(
                {'detail': 'Project not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        records = FeatureDecisionRecord.objects.filter(project_id=project_id).select_related(
            'project', 'feature', 'reviewer'
        )

        layer_id = (request.GET.get('layer') or '').strip()
        if layer_id:
            records = records.filter(feature__layer_id=layer_id)

        total = records.count()
        try:
            limit = max(1, min(int(request.GET.get('limit') or 100), 500))
        except ValueError:
            return Response(
                {'detail': 'limit must be an integer'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                'project_id': str(project_id),
                'count': total,
                'results': FeatureDecisionRecordSerializer(records[:limit], many=True).data,
            }
        )


class FeatureAiMeasurementView(APIView):
    """POST /api/features/<feature_id>/ai-measurements/

    Proposes dimensions from one stored photo and says where each number came
    from. Nothing is written here: the client applies the values it accepts as
    `estimated_*` readings, so a proposal can never overwrite a tape reading.
    """

    def post(self, request, feature_id):
        try:
            feature = Feature.objects.select_related('project').get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Estimating reads the photo and spends a model call, but it is still
        # evidence for this span: the same scopes that may add a photo may ask
        # for an estimate.
        if not _can_edit_feature_photos(request, feature):
            return Response(
                {'detail': 'Not allowed to estimate this feature'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not feature.is_inspection_editable:
            return Response(
                {
                    'detail': (
                        'This inspection has been submitted and its evidence is locked for '
                        'review.'
                    ),
                    'status': feature.status,
                },
                status=status.HTTP_409_CONFLICT,
            )

        element_type = str(request.data.get('element_type') or '').strip().lower()
        if element_type not in ai_measure.ELEMENT_SPECS:
            return Response(
                {'detail': 'Unknown element type'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The photo must already be in this feature's gallery: an estimate is
        # tied to the bytes it was made from, and `FeaturePhoto` keeps the hash.
        try:
            photo = feature.photos.get(id=str(request.data.get('photo_id') or ''))
        except (FeaturePhoto.DoesNotExist, ValidationError, ValueError):
            return Response(
                {'detail': 'Photo not found on this feature'},
                status=status.HTTP_404_NOT_FOUND,
            )

        observation = ai_measure.observe(photo, element_type)
        basis, rows, note = ai_measure.estimate(feature, element_type, observation)
        return Response(
            {
                'basis': basis,
                'estimates': rows,
                'notes': note,
                'photo_id': str(photo.id),
            }
        )


def _form_key_for(feature, key):
    """The engineer form's key for a tape dimension.

    A tape measures ``actual_depth_mm`` while a trench layer's form field is
    ``DEPTH_MM``; writing the tape's own key left the input empty. Match the
    schema field by name once the ``actual_``/``measured_`` prefix is removed,
    and fall back to the tape key when the layer has no such field.
    """

    def bare(name):
        name = str(name or '').lower()
        for prefix in ('actual_', 'measured_'):
            if name.startswith(prefix):
                name = name[len(prefix) :]
        return name

    wanted = bare(key)
    for field in feature.field_schema or []:
        if not isinstance(field, dict) or field.get('editable') is False:
            continue
        candidate = str(field.get('key') or '')
        if bare(candidate) == wanted:
            return candidate
    return key


class FeatureTapeMeasurementView(APIView):
    """POST /api/features/<feature_id>/tape-measurements/

    Reads the printed blade at the measurement point in one stored photo.
    Qwen VL (``supervision.tape_qwen``, prompt ``tape-v10``) answers when a key
    is configured; the deterministic blade/clip reader is the fallback. A model
    answer is locked the way the app's viewfinder locks a frame: three looks at
    the photo must agree within 15 mm (``supervision.tape_lock``), or the best
    supported look is returned marked low-confidence. Nothing is written by the
    reader: the app fills the inspection form with the value as `actual_*`, and
    the engineer confirms it against the tape before saving.

    The tape is the scale — no known-size object and no camera calibration are
    involved — so this route is the as-built counterpart to the estimator.
    """

    def post(self, request, feature_id):
        try:
            feature = Feature.objects.select_related('project').get(id=feature_id)
        except Feature.DoesNotExist:
            return Response(
                {'detail': 'Feature not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Reading a tape spends no model call, but it is still evidence for this
        # span: the same scopes that may add a photo may ask for a reading.
        if not _can_edit_feature_photos(request, feature):
            return Response(
                {'detail': 'Not allowed to measure this feature'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not feature.is_inspection_editable:
            return Response(
                {
                    'detail': (
                        'This inspection has been submitted and its evidence is locked for '
                        'review.'
                    ),
                    'status': feature.status,
                },
                status=status.HTTP_409_CONFLICT,
            )

        element_type = str(request.data.get('element_type') or '').strip().lower()
        if element_type not in tape_measure.DIMENSION_SPECS:
            return Response(
                {'detail': 'Unknown element type'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        dimension = str(request.data.get('dimension') or '').strip().lower()
        if tape_measure.dimension_spec(element_type, dimension) is None:
            return Response(
                {'detail': 'Unknown dimension for this element'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # As with an estimate, the photo must already be in this span's gallery
        # so the reading stays tied to the bytes it was made from.
        try:
            photo = feature.photos.get(id=str(request.data.get('photo_id') or ''))
        except (FeaturePhoto.DoesNotExist, ValidationError, ValueError):
            return Response(
                {'detail': 'Photo not found on this feature'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Which reader answers. ``tape_qwen`` is the model (the reference
        # backend's tools/qwen_tape.py + tape-v13 prompt), ``tape_reader`` the
        # local blade/clip detector. With TAPE_ENGINE unset the model is used
        # whenever a key is configured, so a host can no longer have a key and
        # still measure with the CV reader by accident.
        engine = tape_qwen.engine()
        engine_name = 'tape_qwen' if engine == 'qwen' else 'tape_reader'
        if engine == 'qwen' and not tape_qwen.key_available():
            return Response(
                {
                    'detail': (
                        'TAPE_ENGINE=qwen is set but no Qwen key is configured. Set '
                        'QWEN_API_KEY or DASHSCOPE_API_KEY (or OPENROUTER_API_KEY for '
                        'OpenRouter), or unset TAPE_ENGINE to use the local reader.'
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if engine == 'local' and not tape_measure.ocr_available():
            return Response(
                {
                    'detail': (
                        'No tape reader is available on this server (tesseract is not '
                        'installed and no Qwen key is configured). Read the tape into '
                        'the form by hand.'
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        diagnostics: dict = {}
        dimension_spec = tape_measure.dimension_spec(element_type, dimension)
        subject = (
            dimension_spec['label'].lower().removeprefix('actual ')
            if dimension_spec
            else 'measurement'
        )
        # The clip decides where the reading sits; the tape's own ladder supplies
        # the millimetres. Both are asked for on every measurement, and a clip
        # that cannot be read is reported as a refusal rather than omitted.
        reading = _clip_reading(photo, subject)
        clip = _clip_summary(reading)
        # Whether the blade itself is legible and whole is a separate question
        # from what it reads, and the one the engineer can fix by moving. It is
        # a check on the local blade detector; a model reads the whole frame, so
        # the verdict does not apply to its answer.
        framing = tape_framing.check_photo(photo, subject) if engine == 'local' else None
        # Policy, changed with the crew 2026-11-25: the capture path takes its
        # number from the same reader the live overlay shows, so what the
        # shutter saves and what the viewfinder displayed cannot disagree. The
        # span-between-printed-numbers reader and the old paid fallbacks are no
        # longer consulted for this value: measured on the six field photos with
        # a recorded span, that path returned confident numbers on three and all
        # three were wrong (22/23 cm for a 200 mm span, 2/9 cm for 110 mm, 9/10 cm
        # for 240 mm), with nothing in the response marking them.
        if engine == 'qwen':
            measurement = _qwen_measurement(dimension_spec, reading)
            reported = str(reading.get('notes') or '').strip()
            if measurement is None:
                note = reading.get('reason') or (
                    'Qwen could not read a number on the tape in this photo.'
                )
            else:
                note = (
                    f'Qwen reads {measurement["value"]} {measurement["unit"]} at the '
                    'measurement point.'
                )
                if reported:
                    note += f' {reported}'
                # The lock is the viewfinder's rule, applied here to one photo:
                # say whether this number earned it, or what the looks did.
                lock = reading.get('lock')
                if lock:
                    note += (
                        f' Locked on {lock["frames"]} agreeing looks within '
                        f'{tape_lock.LOCK_TOLERANCE_MM:g} mm.'
                    )
                elif reading.get('confidence_note'):
                    note += f' {reading["confidence_note"]}'
                note += ' Check it against the blade before saving.'
        else:
            measurement, note = tape_measure.measure_clip(element_type, dimension, clip)
        if measurement is None:
            if engine == 'qwen':
                pass
            elif framing and not framing['ok']:
                # The framing verdict is the one instruction the engineer can act
                # on with the camera in hand, so it replaces the generic note.
                note = framing['message']
            else:
                note = (
                    'No tape numbers could be read. Lay the blade along the dimension, '
                    'keep two printed numbers in the frame and avoid glare.'
                )
            if engine == 'local' and clip.get('reason'):
                # A second, independent diagnosis of the same photo: the blade
                # may be there and the numbers missing, or the clip missing with
                # the ladder fine. The app can show it next to the reshoot hint.
                note = f"{note} The clip could not be read: {clip['reason']}"
            return Response(
                {
                    'measurement': None,
                    'readings': [],
                    'unit': 'mm',
                    'notes': note,
                    'clip': clip,
                    'photo_id': str(photo.id),
                    'engine': engine_name,
                    'model': reading.get('model'),
                    'prompt': reading.get('prompt'),
                    'span': diagnostics.get('span'),
                    'framing': framing,
                    'diagnostics': diagnostics,
                }
            )

        # One point on the blade, in millimetres: a clip reading is not a span
        # between two printed numbers, so `bounds` and `span` have no meaning on
        # this path and are reported empty rather than left over from another
        # reader's diagnostics.
        readings = _clip_readings(clip)
        span = None
        if framing and not framing['ok']:
            # The framing pass is a heuristic on the picture; the read is
            # evidence from the blade itself. When numbers were actually read, a
            # framing miss must not turn the answer into a reshoot instruction:
            # the app blocks on framing.ok, which is how a clean blade that read
            # 10..110 cm came back to the engineer as "No even row of printed
            # numbers was found" (measured 2026-11-23). Keep the verdict as a
            # caveat on the note instead of a veto.
            note = f'{note} Framing check: {framing["message"]}'
            framing = {
                **framing,
                'ok': True,
                'verdict': 'readable',
                'caveat': framing.get('message'),
            }
        # The clip's own note is already in `note` above: `measure_clip` writes
        # the face the number was taken at, so there is no second sentence here.
        # Keep the reading as an editable draft in the form's own storage: the
        # app fills the field from the response, but a dropped response or a
        # reopened span must still show what the blade said. Merge the one key
        # so other dimensions already measured are untouched.
        if measurement:
            stored = (
                feature.field_measurements
                if isinstance(feature.field_measurements, dict)
                else {}
            )
            feature.field_measurements = {
                **stored,
                _form_key_for(feature, measurement['key']): {
                    'value': measurement['value'],
                    'unit': measurement['unit'],
                },
            }
            feature.save(update_fields=['field_measurements', 'updated_at'])
            # The photo now carries a reading: rewrite its panel so the copy the
            # gallery shows and the form the engineer sees agree.
            evidence_stamp.stamp_and_record(
                photo,
                {
                    'measurement': measurement,
                    'readings': readings,
                    'unit': 'mm',
                },
            )
        return Response(
            {
                'measurement': measurement,
                'readings': readings,
                'unit': 'mm',
                'notes': note,
                'clip': clip,
                'photo_id': str(photo.id),
                'engine': engine_name,
                'model': reading.get('model'),
                'prompt': reading.get('prompt'),
                'bounds': None,
                'span': span,
                'framing': framing,
                'diagnostics': diagnostics,
            }
        )


# A live viewfinder sends one frame per refresh, so the frame is bounded: the
# detector resamples the blade's own strip anyway, and a downscaled frame costs
# nothing in accuracy that the guide cares about while keeping a field
# connection's upload short.
MAX_LIVE_FRAME_BYTES = 4 * 1024 * 1024


class TapeFrameView(APIView):
    """POST /api/tape/frame/ — what the reader says about one viewfinder frame.

    The live overlay must not become a second opinion. It runs the same
    ``tape_reader`` the stored-photo route runs, on the same confirmation
    policy, so the number on the viewfinder and the number on the record come
    from one implementation: an unconfirmed blade is refused in the preview
    exactly as it is refused on capture.

    Nothing is stored and no feature is involved — a frame every couple of
    seconds costs a read, not a row. The photo the engineer keeps still goes
    through ``tape-measurements``, so a saved value stays tied to the bytes it
    was read from rather than to whichever frame happened to be on screen.
    """

    def post(self, request):
        upload = request.FILES.get('frame')
        if upload is None:
            return Response(
                {'detail': 'frame is required (multipart field "frame")'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size and upload.size > MAX_LIVE_FRAME_BYTES:
            return Response(
                {'detail': 'frame is too large; send a downscaled JPEG'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = upload.read()
        if not data:
            return Response(
                {'detail': 'frame is empty'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        element_type = str(request.data.get('element_type') or 'trench').strip().lower()
        dimension = str(request.data.get('dimension') or 'depth').strip().lower()
        spec = tape_measure.dimension_spec(element_type, dimension)
        subject = spec['label'].lower().removeprefix('actual ') if spec else 'measurement'

        # The live overlay and the shutter must not be two opinions: the same
        # engine reads the frame that will read the saved photo.
        engine = tape_qwen.engine()
        started = time.monotonic()
        try:
            if engine == 'qwen':
                reading = tape_qwen.read_bytes(data, hint=subject)
            else:
                reading = tape_reader.read_bytes(data)
        except Exception:
            # A frame the reader trips on is a refusal with a stage, never a 500:
            # the viewfinder polls, and one bad frame must not end the session.
            logger.exception('Live tape reading failed')
            reading = {
                'usable': False,
                'reason': 'the tape reader failed on this frame',
                'stage': 'reader',
            }
        try:
            framing = tape_framing.check_bytes(data, subject) if engine == 'local' else None
        except Exception:
            logger.exception('Live framing check failed')
            framing = None

        return Response(
            {
                'clip': _clip_summary(reading),
                'framing': framing,
                'engine': 'tape_qwen' if engine == 'qwen' else 'tape_reader',
                'model': reading.get('model'),
                'elapsed_ms': int((time.monotonic() - started) * 1000),
            }
        )
