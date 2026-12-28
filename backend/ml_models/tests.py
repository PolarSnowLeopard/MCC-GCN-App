
import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from .inference import resolve_inference_config
from .models import MLModel


class ModelIsolationTests(APITestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='owner')
        self.other = get_user_model().objects.create_user(username='other')
        self.client.force_authenticate(self.owner)
        self.builtin = MLModel.objects.create(
            name='Platform', model_type='pretrained', is_builtin=True,
            model_file='models/platform.pth',
        )
        self.personal = MLModel.objects.create(
            name='Legacy', user=self.owner, model_type='finetuned',
            model_file='models/legacy.pth', status='published',
        )
        self.url = f'/api/models/{self.personal.pk}/'

    def visible_ids(self):
        response = self.client.get('/api/models/')
        self.assertEqual(response.status_code, 200)
        return {row['id'] for row in response.data['results']}

    def test_legacy_models_are_private_even_if_previously_published(self):
        draft = MLModel.objects.create(user=self.owner, status='draft')
        self.assertEqual(self.visible_ids(), {self.builtin.pk, self.personal.pk, draft.pk})
        self.assertEqual(self.client.patch(self.url, {'name': 'Mine'}).status_code, 200)
        self.assertEqual(self.client.post(self.url + 'publish/').status_code, 404)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.visible_ids(), {self.builtin.pk})
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.patch(self.url, {'name': 'Other'}).status_code, 404)
        self.assertEqual(self.client.delete(self.url).status_code, 404)
        self.personal.refresh_from_db()
        self.assertEqual(self.personal.name, 'Mine')

    def test_builtin_is_read_only(self):
        url = f'/api/models/{self.builtin.pk}/'
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.patch(url, {'name': 'Changed'}).status_code, 403)
        self.assertEqual(self.client.delete(url).status_code, 403)

    def test_upload_cannot_assign_ownership_or_enable_public_access(self):
        with tempfile.TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            response = self.client.post('/api/models/', {
                'name': 'Upload', 'model_type': 'pretrained',
                'model_file': SimpleUploadedFile('model.pth', b'weights'),
                'is_builtin': True, 'user': self.other.pk, 'status': 'published',
            })
            self.assertEqual(response.status_code, 201, response.data)
            self.assertNotIn('model_file', response.data)
            model = MLModel.objects.get(pk=response.data['id'])
            self.assertEqual(model.user, self.owner)
            self.assertFalse(model.is_builtin)
            self.assertEqual(model.status, 'draft')
            self.client.force_authenticate(self.other)
            self.assertNotIn(model.pk, self.visible_ids())

    def test_updates_cannot_reassign_owner_or_link_another_accounts_model(self):
        other_model = MLModel.objects.create(user=self.other)
        response = self.client.patch(self.url, {'base_model': other_model.pk})
        self.assertEqual(response.status_code, 400)
        response = self.client.patch(self.url, {
            'base_model': self.builtin.pk, 'user': self.other.pk, 'is_builtin': True,
        })
        self.assertEqual(response.status_code, 200)
        self.personal.refresh_from_db()
        self.assertEqual(self.personal.user, self.owner)
        self.assertFalse(self.personal.is_builtin)
        self.assertEqual(self.personal.base_model, self.builtin)


class InferenceConfigTests(TestCase):
    def test_explicit_config_overrides_legacy_builtin_padding(self):
        model = MLModel.objects.create(
            name='Pretrained v2',
            model_type='pretrained',
            model_file='models/pretrained.pth',
            is_builtin=True,
            inference_config={
                'schema_version': 1,
                'model_size': 'large',
                'feature_source': 'rdkit_smiles',
                'adjacency_type': 'OnlyCovalentBond',
                'pad_to': None,
            },
        )

        self.assertIsNone(resolve_inference_config(model)['pad_to'])

    def test_empty_config_retains_legacy_builtin_fallback(self):
        model = MLModel.objects.create(
            name='Legacy fine-tuned',
            model_type='finetuned',
            model_file='models/finetuned.pth',
            is_builtin=True,
        )

        self.assertEqual(resolve_inference_config(model)['pad_to'], 70)


class SeedBuiltinModelTests(TestCase):
    def test_existing_builtin_record_and_fixture_are_updated(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            fixture_dir = root / 'fixtures'
            media_root = root / 'media'
            fixture_dir.mkdir()
            source = fixture_dir / 'candidate.pth'
            source.write_bytes(b'validated checkpoint')
            expected_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
            definition = {
                'name': 'MCC-GCN 4-Class Pretrain v2',
                'description': 'corrected',
                'model_type': 'pretrained',
                'num_classes': 4,
                'is_builtin': True,
                'fixture_file': source.name,
                'inference_config': {
                    'schema_version': 1,
                    'model_size': 'large',
                    'feature_source': 'rdkit_smiles',
                    'adjacency_type': 'OnlyCovalentBond',
                    'pad_to': None,
                    'checkpoint_sha256': expected_sha256,
                },
            }
            existing = MLModel.objects.create(
                name='MCC-GCN Pretrained v1',
                model_type='pretrained',
                model_file='models/old.pth',
                is_builtin=True,
            )

            command_module = (
                'ml_models.management.commands.seed_builtin_model'
            )
            with (
                override_settings(MEDIA_ROOT=media_root),
                patch(f'{command_module}.FIXTURE_DIR', fixture_dir),
                patch(f'{command_module}.BUILTIN_MODELS', [definition]),
            ):
                call_command('seed_builtin_model')

            existing.refresh_from_db()
            self.assertEqual(
                existing.name,
                'MCC-GCN 4-Class Pretrain v2',
            )
            self.assertEqual(
                existing.model_file.name,
                'models/candidate.pth',
            )
            self.assertIsNone(existing.inference_config['pad_to'])
            self.assertEqual(
                (media_root / 'models' / 'candidate.pth').read_bytes(),
                source.read_bytes(),
            )
