
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from ml_models.models import MLModel
from .celery_tasks import run_batch_prediction, run_finetune
from .models import FinetuneTask, PredictionTask
from .serializers import BatchPredictionCreateSerializer


class TaskModelAccessTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='owner')
        self.other = get_user_model().objects.create_user(username='other')
        self.model = MLModel.objects.create(
            name='Personal', user=self.owner, status='published',
            model_type='pretrained', model_file='models/owner.pth',
        )
        self.client = APIClient()
        self.client.force_authenticate(self.other)
        self.pair = {'api_smiles': 'CCO', 'coformer_smiles': 'O'}

    def finetune(self):
        return self.client.post('/api/tasks/finetune/', {
            'base_model_id': self.model.pk,
            'name': 'Personal FT',
            'training_file': SimpleUploadedFile('train.csv', b'api_smiles,coformer_smiles,label'),
        })

    def test_other_account_cannot_use_model_by_id(self):
        with (
            patch('tasks.views.run_predict') as predict,
            patch('tasks.views.run_batch_prediction.delay') as batch,
            patch('tasks.views.run_finetune.delay') as finetune,
        ):
            single = self.client.post('/api/tasks/predict/', {
                'model_id': self.model.pk, **self.pair,
            }, format='json')
            multiple = self.client.post('/api/tasks/batch/', {
                'model_id': self.model.pk, 'pairs': [self.pair],
            }, format='json')
            for response in (single, multiple, self.finetune()):
                self.assertEqual(response.status_code, 404)
            predict.assert_not_called()
            batch.assert_not_called()
            finetune.assert_not_called()
        self.assertFalse(PredictionTask.objects.exists())
        self.assertFalse(FinetuneTask.objects.exists())

    def test_workers_reject_legacy_cross_account_tasks(self):
        batch = PredictionTask.objects.create(
            user=self.other, model=self.model, task_type='batch', input_data={'pairs': [self.pair]},
        )
        ft = FinetuneTask.objects.create(user=self.other, base_model=self.model, training_file='in.csv')
        with (
            patch('tasks.services.predict.predict_batch') as predict,
            patch('tasks.services.finetune.run_finetune') as train,
        ):
            run_batch_prediction(batch.pk, self.model.model_file.path, 4)
            run_finetune(ft.pk)
            predict.assert_not_called()
            train.assert_not_called()
        for task in (batch, ft):
            task.refresh_from_db()
            self.assertEqual(task.status, 'failed')

    def test_finetuned_result_is_usable_only_by_its_owner(self):
        self.client.force_authenticate(self.owner)
        with (
            tempfile.TemporaryDirectory() as root,
            override_settings(MEDIA_ROOT=root),
            patch('tasks.views.run_finetune.delay') as enqueue,
            patch('tasks.services.finetune.run_finetune', return_value={'log': '', 'best_val_bacc': 1}),
        ):
            enqueue.return_value.id = 'test'
            response = self.finetune()
            self.assertEqual(response.status_code, 201)
            run_finetune(response.data['task_id'])
            task = FinetuneTask.objects.get(pk=response.data['task_id'])
            self.assertEqual(task.status, 'completed', task.log)
            self.assertEqual(task.result_model.user, self.owner)
            with patch('tasks.views.run_predict', return_value={'prediction': 1}):
                payload = {'model_id': task.result_model_id, **self.pair}
                self.assertEqual(self.client.post('/api/tasks/predict/', payload).status_code, 201)
                self.client.force_authenticate(self.other)
                self.assertEqual(self.client.post('/api/tasks/predict/', payload).status_code, 404)


class BatchPredictionCreateSerializerTests(SimpleTestCase):
    def test_accepts_valid_molecule_pairs(self):
        serializer = BatchPredictionCreateSerializer(data={
            'model_id': 1,
            'pairs': [
                {
                    'api_smiles': 'CCO',
                    'coformer_smiles': 'O=C(O)c1ccccc1O',
                },
                {
                    'api_smiles': 'Nc1ccnc(N)[n+]1[O-]',
                    'coformer_smiles': 'O=C(O)CCC(=O)O',
                },
            ],
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(serializer.validated_data['pairs']), 2)

    def test_reports_the_invalid_row_and_field(self):
        serializer = BatchPredictionCreateSerializer(data={
            'model_id': 1,
            'pairs': [
                {
                    'api_smiles': 'CCOC(=O)c1ccnc(c1)C(=O)OCC',
                    'coformer_smiles': 'O=C(O)CCC(=O)O',
                },
                {
                    'api_smiles': 'CCOC(=O)c1ccnc(c2)C(=O)OCC',
                    'coformer_smiles': 'O=C(O)CCC(=O)O',
                },
            ],
        })

        self.assertFalse(serializer.is_valid())
        self.assertEqual(serializer.errors['pairs'][0], {})
        self.assertEqual(
            str(serializer.errors['pairs'][1]['api_smiles'][0]),
            'Invalid SMILES.',
        )

    def test_rejects_an_empty_batch(self):
        serializer = BatchPredictionCreateSerializer(data={
            'model_id': 1,
            'pairs': [],
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('pairs', serializer.errors)


class PredictionInferenceConfigTests(TestCase):
    def test_single_prediction_uses_model_specific_no_padding_config(self):
        user = get_user_model().objects.create_user(
            username='tester',
            password='secret',
        )
        model = MLModel.objects.create(
            name='Pretrained v2',
            model_type='pretrained',
            model_file='models/pretrained-v2.pth',
            is_builtin=True,
            inference_config={
                'schema_version': 1,
                'model_size': 'large',
                'feature_source': 'rdkit_smiles',
                'adjacency_type': 'OnlyCovalentBond',
                'pad_to': None,
            },
        )
        client = APIClient()
        client.force_authenticate(user=user)
        result = {
            'prediction': 1,
            'label': 'Salt',
            'probabilities': [0.1, 0.7, 0.1, 0.1],
            'api_smiles': 'CCO',
            'coformer_smiles': 'O',
        }

        with patch('tasks.views.run_predict', return_value=result) as predict:
            response = client.post(
                '/api/tasks/predict/',
                {
                    'model_id': model.id,
                    'api_smiles': 'CCO',
                    'coformer_smiles': 'O',
                },
                format='json',
            )

        self.assertEqual(response.status_code, 201)
        self.assertIsNone(predict.call_args.kwargs['pad_to'])
        self.assertEqual(
            predict.call_args.kwargs['model_size'],
            'large',
        )
