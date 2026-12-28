from rest_framework import serializers
from .models import MLModel


class MLModelSerializer(serializers.ModelSerializer):
    user_display = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = MLModel
        exclude = ['status']
        read_only_fields = ['user', 'is_builtin']
        extra_kwargs = {'model_file': {'write_only': True}}

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get('request')
        fields['base_model'].queryset = (
            MLModel.visible_to(request.user) if request else MLModel.objects.none()
        )
        return fields
