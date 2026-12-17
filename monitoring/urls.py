from django.urls import path

from . import api
from . import views

urlpatterns = [
    path(
        'monitoring/',
        views.monitoring_dashboard,
        name='monitoring_dashboard',
    ),
    path('api/health', api.api_health, name='monitoring_health'),
    path(
        'api/monitoring/browser/config',
        api.browser_config,
        name='monitoring_browser_config',
    ),
    path(
        'api/monitoring/browser/consent',
        api.browser_consent,
        name='monitoring_browser_consent',
    ),
    path(
        'api/monitoring/browser/session',
        api.browser_session,
        name='monitoring_browser_session',
    ),
    path(
        'api/monitoring/browser/face-snapshot-request',
        api.face_snapshot_request,
        name='monitoring_face_snapshot_request',
    ),
    path(
        'api/monitoring/browser/face-snapshot-request/<int:pk>',
        api.face_snapshot_result,
        name='monitoring_face_snapshot_result',
    ),
    path(
        'api/monitoring/browser/face-snapshot-pending',
        api.browser_face_snapshot_request,
        name='monitoring_face_snapshot_pending',
    ),
    path(
        'api/monitoring/browser/face-snapshot',
        api.browser_face_snapshot_upload,
        name='monitoring_face_snapshot_upload',
    ),
    path('api/agent/login', api.agent_login, name='monitoring_agent_login'),
    path('api/agents/register', api.agents_register, name='monitoring_agents_register'),
    path('api/events', api.events, name='monitoring_events'),
    path('api/auth/me', api.api_me, name='monitoring_auth_me'),
    path('api/dashboard', api.api_dashboard, name='api_monitoring_dashboard'),
    path('api/employees', api.api_employees, name='monitoring_employees'),
    path(
        'api/monitoring/consent',
        api.api_consent_list,
        name='monitoring_consent_list',
    ),
    path('api/alerts', api.api_alerts, name='monitoring_alerts'),
    path(
        'api/alerts/<uuid:pk>/ack',
        api.api_alert_ack,
        name='monitoring_alert_ack',
    ),
    path(
        'api/employees/<str:employee_id>/events',
        api.api_employee_events,
        name='monitoring_employee_events',
    ),
    path(
        'api/employees/<str:employee_id>/consent',
        api.api_employee_consent,
        name='monitoring_employee_consent',
    ),
    path(
        'api/snapshots/<str:employee_id>',
        api.api_snapshot,
        name='monitoring_snapshot',
    ),
]
