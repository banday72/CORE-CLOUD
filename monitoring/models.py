import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from employees.models import Employee


class MonitoringConsent(models.Model):
    employee = models.OneToOneField(
        Employee, on_delete=models.CASCADE, related_name='monitoring_consent')
    consent_given = models.BooleanField(default=False)
    recorded_at = models.DateTimeField(auto_now=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='monitoring_consents_recorded')

    def __str__(self):
        return f'{self.employee.employee_id}: {self.consent_given}'


class AgentToken(models.Model):
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='monitoring_tokens')
    token_hash = models.CharField(max_length=64, unique=True)
    source = models.CharField(max_length=30, default='agent', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='monitoring_tokens_created')

    class Meta:
        indexes = [
            models.Index(fields=['employee', 'revoked_at']),
            models.Index(fields=['expires_at']),
        ]

    def __str__(self):
        return f'{self.employee.employee_id}:{self.token_hash[:8]}'


class Agent(models.Model):
    agent_id = models.CharField(max_length=200, primary_key=True)
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='monitoring_agents')
    computer_name = models.CharField(max_length=255, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    camera_available = models.BooleanField(default=False)
    monitoring_active = models.BooleanField(default=False)
    paused = models.BooleanField(default=False)
    policy = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['employee', 'last_seen_at']),
        ]

    def __str__(self):
        return self.agent_id


class StatusEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='monitoring_events')
    agent_id = models.CharField(max_length=200, db_index=True)
    status = models.CharField(max_length=80)
    confidence = models.FloatField(default=0.0)
    details = models.JSONField(default=dict, blank=True)
    computer_activity = models.CharField(max_length=120, blank=True)
    camera_available = models.BooleanField(default=False)
    monitoring_active = models.BooleanField(default=False)
    observed_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['employee', '-observed_at']),
            models.Index(fields=['status', '-observed_at']),
        ]

    def __str__(self):
        return f'{self.employee.employee_id}:{self.status}'


class Alert(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='monitoring_alerts')
    agent_id = models.CharField(max_length=200, blank=True, db_index=True)
    type = models.CharField(max_length=80, db_index=True)
    severity = models.CharField(max_length=30, default='warning')
    title = models.CharField(max_length=255)
    message = models.TextField(blank=True)
    confidence = models.FloatField(default=0.0)
    status = models.CharField(max_length=30, default='open', db_index=True)
    started_at = models.DateTimeField(db_index=True)
    last_seen_at = models.DateTimeField(db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='monitoring_alerts_acknowledged')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'type'],
                condition=Q(status='open'),
                name='uniq_open_monitoring_alert'),
        ]
        indexes = [
            models.Index(fields=['status', '-last_seen_at']),
            models.Index(fields=['employee', '-last_seen_at']),
        ]

    def __str__(self):
        return f'{self.employee.employee_id}:{self.type}:{self.status}'


class AgentSnapshot(models.Model):
    agent = models.OneToOneField(
        Agent, on_delete=models.CASCADE, primary_key=True,
        related_name='snapshot')
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='monitoring_snapshots')
    image_jpg_base64 = models.TextField()
    captured_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.agent.agent_id}:snapshot'


class BrowserMonitoringPreference(models.Model):
    employee = models.OneToOneField(
        Employee, on_delete=models.CASCADE,
        related_name='browser_monitoring_preference')
    monitoring_enabled = models.BooleanField(default=False)
    camera_enabled = models.BooleanField(default=False)
    policy_version = models.CharField(max_length=50, default='1.0')
    accepted_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.employee.employee_id}:browser:{self.monitoring_enabled}'


class FaceSnapshotRequest(models.Model):
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE,
        related_name='face_snapshot_requests')
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='face_snapshot_requests')
    status = models.CharField(max_length=20, default='pending', db_index=True)
    failure_reason = models.CharField(max_length=120, blank=True)
    image_jpg_base64 = models.TextField(blank=True)
    page_url = models.CharField(max_length=500, blank=True)
    page_title = models.CharField(max_length=255, blank=True)
    face_detected = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['employee', 'status', 'created_at']),
        ]

    def __str__(self):
        return f'{self.employee.employee_id}:face:{self.status}'
