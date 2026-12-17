from django.contrib import admin

from .models import (
    Agent,
    AgentSnapshot,
    AgentToken,
    Alert,
    BrowserMonitoringPreference,
    MonitoringConsent,
    StatusEvent,
)


@admin.register(MonitoringConsent)
class MonitoringConsentAdmin(admin.ModelAdmin):
    list_display = ('employee', 'consent_given', 'recorded_at', 'recorded_by')
    list_filter = ('consent_given',)
    search_fields = ('employee__employee_id', 'employee__first_name', 'employee__last_name')


@admin.register(AgentToken)
class AgentTokenAdmin(admin.ModelAdmin):
    list_display = ('employee', 'source', 'created_at', 'expires_at', 'revoked_at', 'last_used_at')
    list_filter = ('source', 'revoked_at')
    search_fields = ('employee__employee_id',)


@admin.register(BrowserMonitoringPreference)
class BrowserMonitoringPreferenceAdmin(admin.ModelAdmin):
    list_display = (
        'employee', 'monitoring_enabled', 'camera_enabled',
        'accepted_at', 'withdrawn_at', 'updated_at')
    list_filter = ('monitoring_enabled', 'camera_enabled')
    search_fields = ('employee__employee_id',)


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display = (
        'agent_id', 'employee', 'computer_name', 'last_seen_at',
        'camera_available', 'monitoring_active', 'paused')
    search_fields = ('agent_id', 'employee__employee_id', 'computer_name')


@admin.register(StatusEvent)
class StatusEventAdmin(admin.ModelAdmin):
    list_display = (
        'observed_at', 'employee', 'status', 'confidence',
        'computer_activity', 'camera_available')
    list_filter = ('status', 'camera_available')
    search_fields = ('employee__employee_id', 'agent_id')


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = (
        'type', 'employee', 'severity', 'status', 'started_at',
        'last_seen_at', 'acknowledged_at')
    list_filter = ('type', 'severity', 'status')
    search_fields = ('employee__employee_id', 'agent_id', 'title')


@admin.register(AgentSnapshot)
class AgentSnapshotAdmin(admin.ModelAdmin):
    list_display = ('agent', 'employee', 'captured_at', 'updated_at')
    search_fields = ('agent__agent_id', 'employee__employee_id')
