import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, Case, OuterRef, Subquery, Value, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from employees.models import Employee
from employees.permissions import permissions_for_user

from .models import (
    Agent,
    AgentSnapshot,
    AgentToken,
    Alert,
    BrowserMonitoringPreference,
    FaceSnapshotRequest,
    MonitoringConsent,
    StatusEvent,
)

VIEW_MONITORING = 'view_monitoring'
VIEW_MONITORING_TEAM = 'view_monitoring_team'
VIEW_MONITORING_OPERATIONS = 'view_monitoring_operations'
RESPOND_MONITORING = 'respond_monitoring'
MANAGE_MONITORING_CONSENT = 'manage_monitoring_consent'

FACE_SNAPSHOT_TTL_SECONDS = 120

OPERATIONAL_ALERT_TYPES = {
    'camera_unavailable',
    'prolonged_inactivity',
}

DEFAULT_ALERT_THRESHOLDS = {
    'away_seconds': 300,
    'idle_seconds': 300,
    'phone_seconds': 180,
    'sleeping_seconds': 180,
    'repeat_window_seconds': 600,
}


def iso(value):
    if value is None:
        return None
    if hasattr(value, 'isoformat'):
        return value.isoformat().replace('+00:00', 'Z')
    return str(value)


def parse_observed_at(value):
    if not value:
        return timezone.now()
    text = str(value).strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    observed_at = parse_datetime(text)
    if observed_at is None:
        return timezone.now()
    if timezone.is_naive(observed_at):
        observed_at = timezone.make_aware(observed_at)
    return observed_at


def linked_employee(user):
    if user is None or not user.is_authenticated:
        return None
    return Employee.objects.select_related('department').filter(user=user).first()


def monitoring_permissions(user):
    return permissions_for_user(user)


def team_employee_ids(user):
    root = linked_employee(user)
    if root is None:
        return set()
    ids = {root.pk}
    frontier = {root.pk}
    while frontier:
        children = set(
            Employee.objects.filter(reports_to_id__in=frontier)
            .values_list('pk', flat=True)
        ) - ids
        if not children:
            break
        ids.update(children)
        frontier = children
    return ids


def monitoring_scope(user):
    perms = monitoring_permissions(user)
    if user.is_superuser or VIEW_MONITORING in perms:
        return Employee.objects.all(), perms, 'all'
    if VIEW_MONITORING_OPERATIONS in perms:
        return Employee.objects.all(), perms, 'operations'
    if VIEW_MONITORING_TEAM in perms:
        return (
            Employee.objects.filter(pk__in=team_employee_ids(user)),
            perms,
            'team',
        )
    return Employee.objects.none(), perms, 'none'


def can_view_employee(user, employee):
    queryset, _, _ = monitoring_scope(user)
    return queryset.filter(pk=employee.pk).exists()


def can_view_snapshot(user):
    return bool(
        getattr(user, 'is_authenticated', False)
        and (getattr(user, 'is_superuser', False) or role_for_user(user) == 'hr')
    )


def has_consent(employee):
    return MonitoringConsent.objects.filter(
        employee=employee, consent_given=True).exists()


def browser_preference(employee):
    preference, created = BrowserMonitoringPreference.objects.get_or_create(
        employee=employee,
        defaults={'monitoring_enabled': True, 'accepted_at': timezone.now()},
    )
    if not created and (
        not preference.monitoring_enabled or preference.withdrawn_at is not None
    ):
        preference.monitoring_enabled = True
        preference.withdrawn_at = None
        preference.camera_enabled = False
        preference.accepted_at = preference.accepted_at or timezone.now()
        preference.save(update_fields=[
            'monitoring_enabled',
            'withdrawn_at',
            'camera_enabled',
            'accepted_at',
            'updated_at',
        ])
    return preference


def browser_eligibility_reason(employee):
    if employee is None:
        return 'employee_profile_required'
    if employee.status != 'active':
        return 'employee_inactive'
    if not employee.is_authorized:
        return 'employee_unauthorized'
    if employee.must_change_password:
        return 'password_change_required'
    return None


def browser_eligible(employee):
    return browser_eligibility_reason(employee) is None


def browser_agent_id(employee):
    return f'browser-{employee.employee_id}'


def browser_policy(preference):
    active = bool(
        preference.monitoring_enabled and preference.withdrawn_at is None)
    return {
        'source': 'browser',
        'monitoring_enabled': active,
        'camera_enabled': bool(active and preference.camera_enabled),
        'snapshot_storage': False,
        'policy_version': preference.policy_version,
    }


def issue_agent_token(user, employee, ttl_seconds=None, source='agent'):
    raw = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    now = timezone.now()
    if ttl_seconds is None:
        ttl_seconds = getattr(
            settings, 'MONITORING_AGENT_TOKEN_TTL_SECONDS', 12 * 60 * 60)
    ttl = int(ttl_seconds)
    with transaction.atomic():
        AgentToken.objects.filter(
            employee=employee, source=source, revoked_at__isnull=True
        ).update(revoked_at=now)
        AgentToken.objects.create(
            employee=employee,
            source=source,
            token_hash=token_hash,
            expires_at=now + timedelta(seconds=ttl),
            created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
    return raw


def authenticate_agent_token(raw):
    if not raw:
        return None
    token_hash = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    now = timezone.now()
    token = AgentToken.objects.select_related(
        'employee', 'employee__department'
    ).filter(
        token_hash=token_hash,
        revoked_at__isnull=True,
        expires_at__gt=now,
    ).first()
    if token is None:
        return None
    employee = token.employee
    if employee.status != 'active' or not employee.is_authorized:
        return None
    if employee.must_change_password:
        return None
    token.last_used_at = now
    token.save(update_fields=['last_used_at'])
    return employee


def alert_thresholds(agent):
    values = dict(DEFAULT_ALERT_THRESHOLDS)
    values.update(getattr(settings, 'MONITORING_ALERT_THRESHOLDS', {}))
    policy = agent.policy or {}
    values.update(policy.get('alert_thresholds') or {})
    result = {}
    for key, default in DEFAULT_ALERT_THRESHOLDS.items():
        try:
            result[key] = int(values.get(key, default))
        except (TypeError, ValueError):
            result[key] = default
    return result


def upsert_open_alert(employee, agent_id, alert_type, severity, message,
                      confidence, observed_at, metadata=None):
    now = timezone.now()
    metadata = metadata or {}
    with transaction.atomic():
        alert = Alert.objects.select_for_update().filter(
            employee=employee, type=alert_type, status='open').first()
        if alert is None:
            try:
                alert = Alert.objects.create(
                    employee=employee,
                    agent_id=agent_id,
                    type=alert_type,
                    severity=severity,
                    title=message,
                    message=message,
                    confidence=confidence,
                    status='open',
                    started_at=observed_at,
                    last_seen_at=observed_at,
                    metadata=metadata,
                )
            except IntegrityError:
                alert = Alert.objects.filter(
                    employee=employee, type=alert_type, status='open').first()
                if alert is None:
                    raise
        if alert is not None:
            alert.agent_id = agent_id
            alert.severity = severity
            alert.title = message
            alert.message = message
            alert.confidence = confidence
            alert.last_seen_at = observed_at
            alert.metadata = metadata
            alert.save()
    return alert


def resolve_open_alert(employee, alert_type):
    return Alert.objects.filter(
        employee=employee, type=alert_type, status='open'
    ).update(
        status='resolved',
        resolved_at=timezone.now(),
        updated_at=timezone.now(),
    )


def evaluate_alerts(employee, agent, payload, observed_at, confidence):
    thresholds = alert_thresholds(agent)
    since = observed_at - timedelta(seconds=thresholds['repeat_window_seconds'])
    recent = list(
        StatusEvent.objects.filter(employee=employee, observed_at__gte=since)
        .order_by('-observed_at')
        .values_list('status', 'observed_at')
    )
    details = payload.get('details') or {}
    activity = payload.get('computer_activity') or {}
    if not isinstance(activity, dict):
        activity = {}

    def count_consecutive(predicate):
        count = 0
        for status, _ in recent:
            if predicate(status):
                count += 1
            else:
                break
        return count

    def duration_for(predicate):
        count = 0
        first = None
        for status, observed in recent:
            if predicate(status):
                count += 1
                first = observed
            else:
                break
        if count < 2 or first is None:
            return 0
        return max(0, int((recent[0][1] - first).total_seconds()))

    opened = []
    resolved = []
    camera_off = details.get('camera_mode') == 'off'
    if not camera_off and (
            not payload.get('camera_available', False)
            or payload.get('status') == 'camera_unavailable'):
        opened.append(upsert_open_alert(
            employee, payload['agent_id'], 'camera_unavailable', 'warning',
            'Webcam unavailable or permission missing', confidence, observed_at,
            {'observed_at': iso(observed_at)}))
    elif not camera_off and resolve_open_alert(employee, 'camera_unavailable'):
        resolved.append('camera_unavailable')

    away_duration = duration_for(
        lambda status: status in ('away_from_desk', 'no_person_detected'))
    if away_duration >= thresholds['away_seconds']:
        opened.append(upsert_open_alert(
            employee, payload['agent_id'], 'extended_absence', 'warning',
            f'Away from desk for ~{away_duration}s', confidence, observed_at,
            {'duration_seconds': away_duration}))
    elif resolve_open_alert(employee, 'extended_absence'):
        resolved.append('extended_absence')

    try:
        idle_seconds = int(float(
            details.get('idle_seconds', activity.get('idle_seconds', 0)) or 0))
    except (TypeError, ValueError):
        idle_seconds = 0
    if (payload.get('status') == 'computer_idle'
            or idle_seconds >= thresholds['idle_seconds']):
        idle_duration = max(
            idle_seconds,
            duration_for(lambda status: status == 'computer_idle'),
        )
        opened.append(upsert_open_alert(
            employee, payload['agent_id'], 'prolonged_inactivity', 'info',
            f'Computer inactive for ~{idle_duration}s', confidence, observed_at,
            {'idle_seconds': idle_seconds}))
    elif resolve_open_alert(employee, 'prolonged_inactivity'):
        resolved.append('prolonged_inactivity')

    phone_duration = duration_for(
        lambda status: status == 'possibly_using_mobile_phone')
    phone_consecutive = count_consecutive(
        lambda status: status == 'possibly_using_mobile_phone')
    if (phone_duration >= thresholds['phone_seconds']
            and phone_consecutive >= 2):
        opened.append(upsert_open_alert(
            employee, payload['agent_id'], 'possible_phone_usage', 'warning',
            f'Possible phone usage observed for ~{phone_duration}s '
            f'(consecutive observations: {phone_consecutive})',
            confidence, observed_at,
            {
                'duration_seconds': phone_duration,
                'consecutive_observations': phone_consecutive,
            }))
    elif resolve_open_alert(employee, 'possible_phone_usage'):
        resolved.append('possible_phone_usage')

    sleep_duration = duration_for(
        lambda status: status == 'possibly_sleeping')
    sleep_consecutive = count_consecutive(
        lambda status: status == 'possibly_sleeping')
    if (sleep_consecutive >= 2
            and sleep_duration >= thresholds['sleeping_seconds']):
        opened.append(upsert_open_alert(
            employee, payload['agent_id'], 'possible_sleeping', 'critical',
            f'Possible sleeping/eyes-closed pattern observed '
            f'({sleep_consecutive} consecutive checks, ~{sleep_duration}s)',
            confidence, observed_at,
            {
                'consecutive_observations': sleep_consecutive,
                'duration_seconds': sleep_duration,
            }))
    elif resolve_open_alert(employee, 'possible_sleeping'):
        resolved.append('possible_sleeping')

    if payload.get('status') == 'working_present' and resolve_open_alert(
            employee, 'extended_absence'):
        resolved.append('extended_absence')

    return opened, resolved


def serialize_event(event):
    return {
        'id': str(event.id),
        'employee_id': event.employee.employee_id,
        'agent_id': event.agent_id,
        'status': event.status,
        'confidence': float(event.confidence),
        'details': event.details or {},
        'computer_activity': event.computer_activity,
        'camera_available': bool(event.camera_available),
        'monitoring_active': bool(event.monitoring_active),
        'observed_at': iso(event.observed_at),
        'created_at': iso(event.created_at),
    }


def serialize_alert(alert, redacted=False):
    if redacted and alert.type not in OPERATIONAL_ALERT_TYPES:
        return None
    metadata = alert.metadata or {}
    if redacted:
        metadata = {
            key: value for key, value in metadata.items()
            if key in ('duration_seconds', 'idle_seconds', 'observed_at')
        }
    return {
        'id': str(alert.id),
        'employee_id': alert.employee.employee_id,
        'employee_name': alert.employee.full_name,
        'agent_id': '' if redacted else alert.agent_id,
        'type': alert.type,
        'severity': alert.severity,
        'message': alert.message,
        'confidence': float(alert.confidence),
        'status': alert.status,
        'started_at': iso(alert.started_at),
        'last_seen_at': iso(alert.last_seen_at),
        'resolved_at': iso(alert.resolved_at),
        'acknowledged_at': iso(alert.acknowledged_at),
        'acknowledged_by': (
            None if redacted or alert.acknowledged_by is None
            else alert.acknowledged_by.username
        ),
        'metadata': metadata,
    }


def _serialize_employee_state(
    employee, agent, last_event, alerts, snapshot, has_snapshot_image=False,
    redacted=False, snapshot_allowed=True, consent_given=False,
):
    department = getattr(employee, 'department', None)
    public_employee = {
        'id': employee.employee_id,
        'name': employee.full_name,
        'role': employee.designation,
        'department': department.name if department else '',
    }
    if not redacted:
        public_employee.update({
            'status': employee.status,
            'email': employee.email,
            'phone': employee.phone,
            'employee_id': employee.employee_id,
        })
    public_agent = None
    if agent is not None:
        public_agent = {
            'last_seen_at': iso(agent.last_seen_at),
            'camera_available': bool(agent.camera_available),
            'monitoring_active': bool(agent.monitoring_active),
            'paused': bool(agent.paused),
            'source': (
                'browser' if str(agent.agent_id).startswith('browser-')
                else 'agent'
            ),
        }
        if not redacted:
            public_agent.update({
                'agent_id': agent.agent_id,
                'computer_name': agent.computer_name,
                'policy': agent.policy or {},
            })
    public_event = None
    if last_event is not None:
        public_event = {
            'status': last_event.status,
            'confidence': float(last_event.confidence),
            'observed_at': iso(last_event.observed_at),
            'camera_available': bool(last_event.camera_available),
            'monitoring_active': bool(last_event.monitoring_active),
        }
        if not redacted:
            public_event.update({
                'id': str(last_event.id),
                'details': last_event.details or {},
                'computer_activity': last_event.computer_activity,
                'agent_id': last_event.agent_id,
            })
    public_alerts = []
    for alert in alerts:
        serialized = serialize_alert(alert, redacted=redacted)
        if serialized is not None:
            public_alerts.append(serialized)
    public_snapshot = None
    if snapshot is not None and snapshot_allowed:
        public_snapshot = {
            'employee_id': employee.employee_id,
            'captured_at': iso(snapshot['captured_at']),
            'updated_at': iso(snapshot['updated_at']),
            'has_image': bool(has_snapshot_image),
        }
    return {
        'employee': public_employee,
        'agent': public_agent,
        'lastEvent': public_event,
        'openAlerts': public_alerts,
        'snapshot': public_snapshot,
        'consent_given': bool(consent_given),
    }


def employee_state(
    employee, redacted=False, snapshot_allowed=None, consent_given=None
):
    if snapshot_allowed is None:
        snapshot_allowed = not redacted
    agent = Agent.objects.filter(employee=employee).order_by('-last_seen_at').first()
    last_event = StatusEvent.objects.filter(employee=employee).order_by(
        '-observed_at').first()
    alerts = Alert.objects.filter(employee=employee, status='open').order_by(
        '-last_seen_at')[:20]
    snapshot = AgentSnapshot.objects.filter(employee=employee).values(
        'captured_at', 'updated_at').first()
    has_snapshot_image = False
    if snapshot is not None and snapshot_allowed:
        has_snapshot_image = AgentSnapshot.objects.filter(employee=employee).exclude(
            image_jpg_base64='').exists()
    return _serialize_employee_state(
        employee,
        agent,
        last_event,
        alerts,
        snapshot,
        has_snapshot_image=has_snapshot_image,
        redacted=redacted,
        snapshot_allowed=snapshot_allowed,
        consent_given=(
            has_consent(employee) if consent_given is None else bool(consent_given)
        ),
    )


def employee_states_bulk(
    employees, redacted=False, snapshot_allowed=False, consent_ids=None
):
    employees = list(employees)
    if not employees:
        return []
    employee_ids = [employee.pk for employee in employees]
    if consent_ids is None:
        consent_ids = set(MonitoringConsent.objects.filter(
            consent_given=True, employee_id__in=employee_ids
        ).values_list('employee_id', flat=True))
    agents = {}
    for agent in Agent.objects.filter(employee_id__in=employee_ids).order_by(
        'employee_id', '-last_seen_at'
    ):
        agents.setdefault(agent.employee_id, agent)
    latest_event_ids = StatusEvent.objects.filter(
        employee_id=OuterRef('employee_id')
    ).order_by('-observed_at').values('pk')[:1]
    events = {
        event.employee_id: event for event in StatusEvent.objects.filter(
            employee_id__in=employee_ids, pk__in=Subquery(latest_event_ids)
        )
    }
    alerts = {}
    for alert in Alert.objects.filter(
        employee_id__in=employee_ids, status='open'
    ).select_related('employee', 'acknowledged_by').order_by(
        'employee_id', '-last_seen_at'
    ):
        bucket = alerts.setdefault(alert.employee_id, [])
        if len(bucket) < 20:
            bucket.append(alert)
    snapshots = {}
    if snapshot_allowed:
        snapshots = {
            row['employee_id']: row for row in AgentSnapshot.objects.filter(
                employee_id__in=employee_ids
            ).annotate(
                has_image=Case(
                    When(image_jpg_base64='', then=Value(False)),
                    default=Value(True),
                    output_field=BooleanField(),
                )
            ).values('employee_id', 'captured_at', 'updated_at', 'has_image')
        }
    return [
        _serialize_employee_state(
            employee,
            agents.get(employee.pk),
            events.get(employee.pk),
            alerts.get(employee.pk, []),
            snapshots.get(employee.pk),
            has_snapshot_image=bool(
                snapshots.get(employee.pk, {}).get('has_image')
            ),
            redacted=redacted,
            snapshot_allowed=snapshot_allowed,
            consent_given=employee.pk in consent_ids,
        )
        for employee in employees
    ]


def consent_states_bulk(employees):
    employees = list(employees)
    consent_ids = set(
        MonitoringConsent.objects.filter(
            consent_given=True,
            employee_id__in=[employee.pk for employee in employees],
        ).values_list('employee_id', flat=True)
    )
    items = []
    for employee in employees:
        department = getattr(employee, 'department', None)
        items.append({
            'employee': {
                'id': employee.employee_id,
                'name': employee.full_name,
                'department': department.name if department else '',
            },
            'consent_given': employee.pk in consent_ids,
        })
    return items


def visible_alerts(user):
    queryset, _, scope = monitoring_scope(user)
    alerts = Alert.objects.select_related('employee', 'acknowledged_by').filter(
        employee__in=queryset.values('pk'))
    if scope == 'operations':
        alerts = alerts.filter(type__in=OPERATIONAL_ALERT_TYPES)
    return alerts.order_by('-last_seen_at')


def visible_events(user):
    queryset, _, scope = monitoring_scope(user)
    events = StatusEvent.objects.select_related('employee').filter(
        employee__in=queryset.values('pk'))
    return events.order_by('-observed_at')


def face_snapshot_cutoff():
    return timezone.now() - timedelta(seconds=FACE_SNAPSHOT_TTL_SECONDS)


def expire_face_snapshot_requests():
    FaceSnapshotRequest.objects.filter(
        status__in=['pending', 'in_progress'],
        created_at__lt=face_snapshot_cutoff(),
    ).update(
        status='expired',
        failure_reason='request_expired',
        completed_at=timezone.now(),
    )


def claim_face_snapshot_request(employee):
    expire_face_snapshot_requests()
    request = FaceSnapshotRequest.objects.filter(
        employee=employee,
        status='pending',
        created_at__gte=face_snapshot_cutoff(),
    ).order_by('created_at').first()
    if request is None:
        return None
    request.status = 'in_progress'
    request.save(update_fields=['status'])
    return request


def serialize_face_snapshot_request(request, include_image=False):
    data = {
        'id': str(request.pk),
        'employee_id': request.employee.employee_id,
        'status': request.status,
        'failure_reason': request.failure_reason,
        'page_url': request.page_url,
        'page_title': request.page_title,
        'face_detected': request.face_detected,
        'created_at': iso(request.created_at),
        'completed_at': iso(request.completed_at),
    }
    if include_image:
        data['image_jpg_base64'] = request.image_jpg_base64
    return data


def role_for_user(user):
    if user.is_superuser:
        return 'superuser'
    employee = linked_employee(user)
    if employee is None:
        return 'employee'
    team = (getattr(employee, 'support_team', '') or '').strip().lower()
    if team == 'networks':
        return 'networks'
    from employees.permissions import permission_group
    return permission_group(employee)
