from uuid import uuid4

from celery import shared_task
from django.utils import timezone

from ml_models.models import MLModel


@shared_task
def run_batch_prediction(
    task_id, model_path, num_classes, pad_to=None, model_size='large',
):
    from .models import PredictionTask
    from .services.predict import predict_batch

    task = PredictionTask.objects.get(id=task_id)
    model = MLModel.visible_to(task.user).filter(pk=task.model_id).first()
    if model is None:
        task.status = 'failed'
        task.save(update_fields=['status'])
        return
    task.status = 'running'
    task.save(update_fields=['status'])
    try:
        results = predict_batch(
            task.input_data['pairs'],
            model_path=model.model_file.path,
            num_classes=num_classes,
            pad_to=pad_to,
            model_size=model_size,
        )
        task.result = results
        all_failed = bool(results) and all(r.get('error') for r in results)
        task.status = 'failed' if all_failed else 'completed'
        task.completed_at = timezone.now()
    except Exception as e:
        task.status = 'failed'
        task.result = {'error': str(e)}
    task.save()


@shared_task
def run_finetune(task_id):
    import os
    from django.conf import settings
    from .models import FinetuneTask
    from .services.finetune import run_finetune as do_finetune

    task = FinetuneTask.objects.get(id=task_id)
    task.status = 'running'
    task.save(update_fields=['status'])
    try:
        base_model = MLModel.visible_to(task.user).get(pk=task.base_model_id)
        output_dir = os.path.join(settings.MEDIA_ROOT, 'models')
        os.makedirs(output_dir, exist_ok=True)
        output_filename = f'ft_{task.id}_{uuid4().hex}.pth'
        output_path = os.path.join(output_dir, output_filename)

        config = {
            **task.config,
            'num_classes': base_model.num_classes,
            'model_size': base_model.inference_config.get(
                'model_size',
                'large',
            ),
            'train_layers': task.config.get('train_layers', 3),
            'weight_decay': task.config.get('weight_decay', 0.3),
        }

        result = do_finetune(
            base_model_path=base_model.model_file.path,
            csv_path=task.training_file.path,
            output_path=output_path,
            config=config,
        )

        new_model = MLModel.objects.create(
            user=task.user,
            name=task.name,
            description=f'Fine-tuned from {base_model.name}. Val BACC: {result["best_val_bacc"]}',
            model_type='finetuned',
            base_model=base_model,
            num_classes=base_model.num_classes,
            inference_config=base_model.inference_config,
            status='draft',
        )
        new_model.model_file.name = f'models/{output_filename}'
        new_model.save(update_fields=['model_file'])

        task.result_model = new_model
        task.status = 'completed'
        task.completed_at = timezone.now()
        task.log = result['log']
    except Exception:
        import traceback
        task.status = 'failed'
        task.log = traceback.format_exc()
    task.save()
