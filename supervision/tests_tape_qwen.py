"""Qwen tape reading: engine selection and the endpoint contract.

The tape endpoints answer from one of two readers. ``supervision.tape_qwen``
runs the reference harness (``tools/qwen_tape.py``, prompt ``tape-v13``) against
the configured provider; ``supervision.tape_reader`` stays the fallback. These
tests pin three things that must not drift:

* ``TAPE_ENGINE`` decides the reader, and ``auto`` follows the key -- a host
  with a key cannot silently keep measuring with the CV reader;
* a model reading fills the form through the same response shape as a CV
  reading, tagged ``engine: tape_qwen``;
* the AI-measurement route is gone, because tape measurement is the only
  reading path now.
"""

import os
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from assignments.models import AssignmentJob
from supervision.models import FeaturePhoto
from supervision.tests_ai_measure import LocalEvidenceMixin, png_bytes
from testutils.factories import make_feature, make_ftth_project, make_survey_copy, make_user
from users.models import User


class TapeEngineTests(SimpleTestCase):
    def engine(self, choice=None, key=True):
        env = {'TAPE_ENGINE': choice} if choice is not None else {}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch(
            'supervision.tape_qwen.key_available', return_value=key
        ):
            if choice is None:
                os.environ.pop('TAPE_ENGINE', None)
            from supervision import tape_qwen

            return tape_qwen.engine()

    def test_auto_uses_the_model_when_a_key_is_configured(self):
        self.assertEqual(self.engine('auto', key=True), 'qwen')

    def test_auto_keeps_the_local_reader_without_a_key(self):
        self.assertEqual(self.engine('auto', key=False), 'local')

    def test_an_explicit_engine_is_never_second_guessed(self):
        self.assertEqual(self.engine('qwen', key=False), 'qwen')
        self.assertEqual(self.engine('local', key=True), 'local')

    def test_the_provider_prefers_a_qwen_key_then_openrouter(self):
        from supervision import tape_qwen

        with mock.patch(
            'supervision.tape_qwen._env_or_file',
            side_effect=lambda name: 'k' if name == 'DASHSCOPE_API_KEY' else '',
        ):
            self.assertEqual(tape_qwen.provider(), 'qwen')
        with mock.patch(
            'supervision.tape_qwen._env_or_file',
            side_effect=lambda name: 'k' if name == 'OPENROUTER_API_KEY' else '',
        ), mock.patch.dict(os.environ, {'TAPE_PROVIDER': ''}, clear=False):
            self.assertEqual(tape_qwen.provider(), 'openrouter')


@override_settings(EVIDENCE_S3_BUCKET='', EVIDENCE_PUBLIC_BASE_URL='')
class TapeQwenEndpointTests(LocalEvidenceMixin, TestCase):
    def setUp(self):
        self.pin_local_evidence()
        self.engineer = make_user('tape-qwen@example.com', role=User.Role.ENGINEER)
        self.project = make_survey_copy(make_ftth_project())
        self.feature = make_feature(
            self.project,
            layer_id='final_trenches',
            layer_name='final_trenches',
            properties={'DEPTH_MM': 1200},
        )
        AssignmentJob.objects.create(
            project=self.project,
            scope=AssignmentJob.SCOPE_PROJECT,
            assignee=self.engineer,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.engineer)
        self.url = f'/api/features/{self.feature.id}/tape-measurements/'
        self.photo = FeaturePhoto.objects.create(
            feature=self.feature,
            project=self.project,
            image=SimpleUploadedFile('tape.png', png_bytes(), content_type='image/png'),
            uploaded_by=self.engineer,
        )
        self.addCleanup(
            FeaturePhoto.objects.get(pk=self.photo.pk).image.delete, save=False
        )

    def verdict(self, millimetres=1041.0, usable=True, stage=None, reason=None):
        return {
            'usable': usable,
            'stage': stage,
            'reason': reason,
            'reading_mm': millimetres if usable else None,
            'unit': 'mm',
            'reference_face': None,
            'label': None,
            'divisions_to_face': None,
            'blade_confirmed': True,
            'confidence': 'high' if usable else None,
            'low_confidence': False,
            'confidence_note': None,
            'model_confidence': 0.95 if usable else None,
            'notes': 'read at the pen cap' if usable else (reason or ''),
            'model': 'qwen/qwen3-vl-235b-a22b-instruct',
            'prompt': 'tape-v13',
            'provider': 'openrouter',
            'clip': {'blade_confirmed': True, 'tape_angle_deg': None},
        }

    def post(self):
        return self.client.post(
            self.url,
            {
                'photo_id': str(self.photo.id),
                'element_type': 'trench',
                'dimension': 'depth',
            },
            format='json',
        )

    def test_a_qwen_reading_fills_the_form_and_names_the_engine(self):
        with mock.patch(
            'supervision.views.tape_qwen.engine', return_value='qwen'
        ), mock.patch(
            'supervision.views.tape_qwen.key_available', return_value=True
        ), mock.patch(
            'supervision.views.tape_qwen.read_bytes', return_value=self.verdict()
        ):
            response = self.post()

        body = response.json()
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(body['engine'], 'tape_qwen')
        self.assertEqual(body['prompt'], 'tape-v13')
        self.assertEqual(body['measurement']['key'], 'actual_depth_mm')
        self.assertEqual(body['measurement']['value'], 1041)
        self.assertIn('Qwen reads 1041 mm', body['notes'])
        self.feature.refresh_from_db()
        self.assertEqual(
            list(self.feature.field_measurements.values())[-1]['value'], 1041
        )

    def test_a_model_refusal_is_an_answer_with_its_reason(self):
        reason = 'no measurement point is visible beside the blade'
        with mock.patch(
            'supervision.views.tape_qwen.engine', return_value='qwen'
        ), mock.patch(
            'supervision.views.tape_qwen.key_available', return_value=True
        ), mock.patch(
            'supervision.views.tape_qwen.read_bytes',
            return_value=self.verdict(usable=False, stage='vision', reason=reason),
        ):
            response = self.post()

        body = response.json()
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIsNone(body['measurement'])
        self.assertEqual(body['engine'], 'tape_qwen')
        self.assertIn(reason, body['notes'])

    def test_forcing_qwen_without_a_key_says_what_to_set(self):
        with mock.patch(
            'supervision.views.tape_qwen.engine', return_value='qwen'
        ), mock.patch(
            'supervision.views.tape_qwen.key_available', return_value=False
        ):
            response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertIn('QWEN_API_KEY', response.json()['detail'])

    def test_the_ai_measurement_route_is_gone(self):
        response = self.client.post(f'/api/features/{self.feature.id}/ai-measurements/')

        self.assertEqual(response.status_code, 404)
