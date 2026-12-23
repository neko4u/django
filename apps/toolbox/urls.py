# apps/toolbox/urls.py
from django.urls import path

from . import views

urlpatterns = [
    path('register/', views.register, name='toolbox_register'),
    path('token/refresh/', views.token_refresh, name='toolbox_token_refresh'),

    path('sync/state/', views.sync_state, name='toolbox_sync_state'),
    path('sync/pull/', views.sync_pull, name='toolbox_sync_pull'),
    path('sync/push/', views.sync_push, name='toolbox_sync_push'),

    path('memos/', views.memos, name='toolbox_memos'),
    path('memos/upcoming/', views.memos_upcoming, name='toolbox_memos_upcoming'),
    path('memos/calendar/', views.memos_calendar, name='toolbox_memos_calendar'),
    path('memos/<str:client_uuid>/', views.memo_detail, name='toolbox_memo_detail'),

    path('categories/', views.categories, name='toolbox_categories'),
    path('categories/<str:client_uuid>/', views.category_detail, name='toolbox_category_detail'),
]
