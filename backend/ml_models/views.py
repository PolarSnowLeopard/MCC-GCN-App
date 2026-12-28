from rest_framework.exceptions import PermissionDenied
from rest_framework.viewsets import ModelViewSet

from .models import MLModel
from .serializers import MLModelSerializer


class MLModelViewSet(ModelViewSet):
    serializer_class = MLModelSerializer

    def get_queryset(self):
        return MLModel.visible_to(self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user, status='draft')

    def perform_update(self, serializer):
        if serializer.instance.is_builtin:
            raise PermissionDenied('内置模型不可修改')
        serializer.save()

    def perform_destroy(self, instance):
        if instance.is_builtin:
            raise PermissionDenied('内置模型不可删除')
        instance.delete()
