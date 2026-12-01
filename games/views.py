import logging
import hashlib
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.db.models import Prefetch
from django.http import JsonResponse
from rest_framework import filters, serializers, status, viewsets,permissions
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer,extend_schema_view

from .models import Game, Platform,GameNote
from .serializers import GameSerializer, GameNoteSerializer

logger = logging.getLogger(__name__)
CACHE_TTL = 60


def cached_response(request, get_response):
    cache_key = "games-api:" + hashlib.md5(
        request.get_full_path().encode("utf-8")
    ).hexdigest()
    cached_data = cache.get(cache_key)
    if cached_data is not None:
        return Response(cached_data)

    response = get_response()
    if response.status_code == status.HTTP_200_OK:
        cache.set(cache_key, response.data, CACHE_TTL)
    return response


def invalidate_games_cache():
    cache.clear()


def games_plain_django(request):
    data = list(Game.objects.values("id", "title", "genre", "rating", "released"))
    return JsonResponse(data, safe=False)


class HelloAPIView(APIView):
    @extend_schema(
        responses=inline_serializer(
            name="HelloResponse",
            fields={
                "message": serializers.CharField(),
                "status": serializers.CharField(),
            },
        ),
        tags=["Общее"]
    )
    def get(self, request):
        return Response({"message": "Hello, DRF!", "status": "It works on my machine"})


class GameViewSet(viewsets.ModelViewSet):
    serializer_class = GameSerializer
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["title", "genre", "developer__name"]
    ordering_fields = ["title", "rating", "released", "created_at"]
    ordering = ["-created_at", "-id"]

    def get_queryset(self):
        queryset = Game.objects.select_related("developer").prefetch_related(
            Prefetch("platforms", queryset=Platform.objects.order_by("name"))
        )
        genre = self.request.query_params.get("genre")
        developer_id = self.request.query_params.get("developer")
        platform_id = self.request.query_params.get("platform")
        if genre:
            queryset = queryset.filter(genre=genre)
        if developer_id:
            queryset = queryset.filter(developer_id=developer_id)
        if platform_id:
            queryset = queryset.filter(platforms__id=platform_id)

        min_rating = self.request.query_params.get("min_rating")
        max_rating = self.request.query_params.get("max_rating")
        if min_rating is not None or max_rating is not None:
            try:
                min_value = Decimal(min_rating) if min_rating is not None else None
                max_value = Decimal(max_rating) if max_rating is not None else None
            except InvalidOperation:
                raise ValidationError({"rating": "Укажите число от 0 до 10."})

            if any(value is not None and not value.is_finite() for value in (min_value, max_value)):
                raise ValidationError({"rating": "Укажите конечное число от 0 до 10."})
            if any(value is not None and not Decimal("0") <= value <= Decimal("10")
                   for value in (min_value, max_value)):
                raise ValidationError({"rating": "Рейтинг должен быть от 0 до 10."})
            if min_value is not None and max_value is not None and min_value > max_value:
                raise ValidationError({"rating": "min_rating не может быть больше max_rating."})

            if min_value is not None:
                queryset = queryset.filter(rating__gte=min_value) # GTE — Greater Than or Equal
            if max_value is not None:
                queryset = queryset.filter(rating__lte=max_value) # LTE — Less Than or Equal
        return queryset.distinct()


    @extend_schema(
        parameters=[
            OpenApiParameter("genre", OpenApiTypes.STR, description="Фильтр по жанру."),
            OpenApiParameter("developer", OpenApiTypes.INT, description="ID разработчика"),
            OpenApiParameter("platform", OpenApiTypes.INT, description="ID платформы."),
            OpenApiParameter("min_rating", OpenApiTypes.NUMBER, description="Минимальный рейтинг"),
            OpenApiParameter("max_rating", OpenApiTypes.NUMBER, description="Максимальный рейтинг"),
        ],
        tags=["Игры"],
    )

    def list(self, request, *args, **kwargs):
        return cached_response(request, lambda: super(GameViewSet, self).list(request, *args, **kwargs))

    def retrieve(self, request, *args, **kwargs):
        return cached_response(request, lambda: super(GameViewSet, self).retrieve(request, *args, **kwargs))

    def perform_create(self, serializer):
        serializer.save()
        logger.info("Создана игра")
        invalidate_games_cache()

    def perform_update(self, serializer):
        serializer.save()
        invalidate_games_cache()

    def perform_destroy(self, instance):
        instance.delete()
        invalidate_games_cache()


class DeveloperGameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Game.objects.all()
    serializer_class = GameSerializer

    def get_queryset(self):
        queryset = Game.objects.select_related(
            "developer"
        ).prefetch_related(
            Prefetch("platforms", queryset=Platform.objects.order_by("name"))
        )
        developer_id = self.kwargs.get("developer_pk")
        if developer_id is not None:
            queryset = queryset.filter(developer_id=developer_id)
        return queryset

    def list(self, request, *args, **kwargs):
        return cached_response(request, lambda: super(DeveloperGameViewSet, self).list(request, *args, **kwargs))
        

class IsNoteOwner(permissions.BasePermission):
    """Разрешает доступ только владельцу заметки."""

    def has_object_permission(self, request, view, obj):
        return obj.user == request.user


@extend_schema_view(
    list=extend_schema(
        summary="Список своих заметок",
        description="Возвращает только заметки текущего авторизованного пользователя. Поддерживает фильтрацию по ID игры.",
        parameters=[
            OpenApiParameter(
                name="game",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Фильтр заметок по ID игры.",
            ),
        ],
        tags=["Заметки"],
    ),
    retrieve=extend_schema(
        summary="Получить свою заметку",
        description="Возвращает заметку по ID, если она принадлежит текущему пользователю.",
        tags=["Заметки"],
    ),
    create=extend_schema(
        summary="Создать заметку к игре",
        description="Создаёт личную заметку к выбранной игре от имени авторизованного пользователя.",
        tags=["Заметки"],
    ),
    update=extend_schema(
        summary="Полностью обновить свою заметку",
        description="Обновляет игру и текст заметки текущего пользователя.",
        tags=["Заметки"],
    ),
    partial_update=extend_schema(
        summary="Частично обновить свою заметку",
        description="Частично изменяет заметку текущего пользователя.",
        tags=["Заметки"],
    ),
    destroy=extend_schema(
        summary="Удалить свою заметку",
        description="Удаляет заметку текущего пользователя.",
        tags=["Заметки"],
    ),
)
class GameNoteViewSet(viewsets.ModelViewSet):
    serializer_class = GameNoteSerializer
    permission_classes = [permissions.IsAuthenticated, IsNoteOwner]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return GameNote.objects.none()

        queryset = GameNote.objects.select_related("game", "user").filter(
            user=self.request.user
        )
        game_id = self.request.query_params.get("game")
        if game_id:
            queryset = queryset.filter(game_id=game_id)
        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)