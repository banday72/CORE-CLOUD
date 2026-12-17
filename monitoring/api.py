import json
from functools import wraps

from django.conf import settings
from django.contrib.auth import authenticate
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from employees.audit import log_audit
from employees.models import Employee

from . import services as svc
from .models import (
    Agent,
    AgentSnapshot,
    Alert,
    FaceSnapshotRequest,
    MonitoringConsent,
    StatusEvent,
)
from .services import (
    MANAGE_MONITORING_CONSENT,
    RESPOND_MONITORING,
    VIEW_MONITORING,
    VIEW_MONITORING_OPERATIONS,
    VIEW_MONITORING_TEAM,
)


def _consent_ids():
    return set(MonitoringConsent.objects.filter(
        consent_given=True).values_list('employee_id', flat=True))


STATUSES = {
    'working_present',
    'temporarily_looking_away',
    'possibly_using_mobile_phone',
    'possibly_sleeping',
    'away_from_desk',
    'no_person_detected',
    'computer_idle',
    'camera_unavailable',
}


def _error(message, status, **extra):
    payload = {'ok': False, 'error': message}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _body(request):
    try:
        data = json.loads((request.body or b'{}').decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _bearer(request):
    value = request.META.get('HTTP_AUTHORIZATION', '').split()
    if len(value) == 2 and value[0].lower() == 'bearer':
        return value[1]
    return ''


def json_login_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _error('authentication_required', 401)
        employee = svc.linked_employee(request.user)
        if employee is not None and employee.must_change_password:
            return _error('password_change_required', 403)
        return view(request, *args, **kwargs)
    return wrapped


def permission_required(*allowed):
    allowed = set(allowed)

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            permissions = svc.monitoring_permissions(request.user)
            if not permissions & allowed:
                return _error('forbidden', 403, required=sorted(allowed))
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


def agent_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        employee = svc.authenticate_agent_token(_bearer(request))
        if employee is None:
            return _error('invalid_or_expired_agent_token', 401)
        request.monitoring_employee = employee
        return view(request, *args, **kwargs)
    return wrapped


@csrf_exempt
@require_GET
def api_health(request):
    return JsonResponse({'ok': True, 'time': svc.iso(timezone.now())})


@never_cache
@require_GET
@json_login_required
def browser_config(request):
    employee = svc.linked_employee(request.user)
    if employee is None:
        return _error('employee_profile_required', 403)
    preference = svc.browser_preference(employee)
    reason = svc.browser_eligibility_reason(employee)
    eligible = reason is None
    enabled = bool(
        preference.monitoring_enabled
        and preference.withdrawn_at is None
        and eligible)
    return JsonResponse({
        'ok': True,
        'employee': {
            'id': employee.employee_id,
            'name': employee.full_name,
        },
        'eligible': eligible,
        'reason': reason,
        'monitoring_enabled': enabled,
        'camera_enabled': bool(enabled and preference.camera_enabled),
        'requires_employee_consent': False,
        'policy_version': preference.policy_version,
        'accepted_at': svc.iso(preference.accepted_at),
        'heartbeat_seconds': int(getattr(
            settings, 'MONITORING_BROWSER_HEARTBEAT_SECONDS', 15)),
        'policy': {
            'idle_seconds': int(
                getattr(settings, 'MONITORING_ALERT_THRESHOLDS', {})
                .get('idle_seconds', 300)),
        },
        'server_time': svc.iso(timezone.now()),
    })


@require_POST
@json_login_required
def browser_consent(request):
    employee = svc.linked_employee(request.user)
    if employee is None:
        return _error('employee_profile_required', 403)
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    monitoring_enabled = bool(data.get('monitoring_enabled', False))
    camera_enabled = bool(data.get('camera_enabled', False))
    preference = svc.browser_preference(employee)
    if monitoring_enabled and not svc.browser_eligible(employee):
        return _error('monitoring_not_available', 403)
    now = timezone.now()
    preference.monitoring_enabled = monitoring_enabled
    preference.camera_enabled = bool(monitoring_enabled and camera_enabled)
    if monitoring_enabled:
        preference.accepted_at = preference.accepted_at or now
        preference.withdrawn_at = None
    else:
        preference.withdrawn_at = now
        preference.camera_enabled = False
    preference.policy_version = str(
        data.get('policy_version') or preference.policy_version or '1.0')[:50]
    preference.save()
    log_audit(
        user=request.user,
        action='monitoring_consent',
        model_name='Employee',
        object_id=employee.employee_id,
        description=(
            'Browser monitoring enabled' if monitoring_enabled
            else 'Browser monitoring withdrawn'),
        request=request,
        category='config',
        outcome='success',
    )
    return JsonResponse({
        'ok': True,
        'monitoring_enabled': preference.monitoring_enabled,
        'camera_enabled': preference.camera_enabled,
        'policy_version': preference.policy_version,
        'accepted_at': svc.iso(preference.accepted_at),
        'withdrawn_at': svc.iso(preference.withdrawn_at),
    })


@require_POST
@json_login_required
def browser_session(request):
    employee = svc.linked_employee(request.user)
    if employee is None:
        return _error('employee_profile_required', 403)
    preference = svc.browser_preference(employee)
    reason = svc.browser_eligibility_reason(employee)
    if reason is not None:
        return _error(reason, 403)
    ttl = int(getattr(
        settings, 'MONITORING_BROWSER_TOKEN_TTL_SECONDS', 15 * 60))
    token = svc.issue_agent_token(
        request.user, employee, ttl_seconds=ttl, source='browser')
    return JsonResponse({
        'ok': True,
        'token': token,
        'token_type': 'Bearer',
        'expires_in': ttl,
        'agent_id': svc.browser_agent_id(employee),
        'employee_id': employee.employee_id,
        'policy': svc.browser_policy(preference),
        'server_time': svc.iso(timezone.now()),
    })


@never_cache
@csrf_exempt
@require_POST
@json_login_required
@permission_required(VIEW_MONITORING, VIEW_MONITORING_TEAM)
def face_snapshot_request(request):
    if not svc.can_view_snapshot(request.user):
        return _error('snapshot_forbidden', 403)
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    employee = Employee.objects.filter(
        employee_id=str(data.get('employee_id') or '').strip()).first()
    if employee is None:
        return _error('employee_not_found', 404)
    if not svc.can_view_employee(request.user, employee):
        return _error('forbidden', 403)
    svc.expire_face_snapshot_requests()
    existing = FaceSnapshotRequest.objects.filter(
        employee=employee,
        status__in=['pending', 'in_progress'],
        created_at__gte=svc.face_snapshot_cutoff(),
    ).order_by('-created_at').first()
    if existing is not None:
        return JsonResponse({
            'ok': True,
            'request': svc.serialize_face_snapshot_request(existing),
        })
    snapshot_request = FaceSnapshotRequest.objects.create(
        employee=employee, requested_by=request.user)
    log_audit(
        user=request.user,
        action='face_snap',
        model_name='Employee',
        object_id=employee.employee_id,
        description='Face snapshot requested',
        request=request,
        category='monitoring',
        outcome='success',
    )
    return JsonResponse({
        'ok': True,
        'request': svc.serialize_face_snapshot_request(snapshot_request),
    }, status=201)


@never_cache
@csrf_exempt
@require_GET
@agent_required
def browser_face_snapshot_request(request):
    snapshot_request = svc.claim_face_snapshot_request(request.monitoring_employee)
    if snapshot_request is None:
        return JsonResponse({'ok': True, 'request': None})
    return JsonResponse({
        'ok': True,
        'request': svc.serialize_face_snapshot_request(snapshot_request),
    })


@csrf_exempt
@require_POST
@agent_required
def browser_face_snapshot_upload(request):
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    snapshot_request = FaceSnapshotRequest.objects.filter(
        pk=data.get('request_id'),
        employee=request.monitoring_employee,
        status='in_progress',
        created_at__gte=svc.face_snapshot_cutoff(),
    ).first()
    if snapshot_request is None:
        return _error('snapshot_request_not_found', 404)
    limit = int(getattr(settings, 'MONITORING_SNAPSHOT_MAX_BYTES', 300000))
    image = data.get('image_jpg_base64')
    error = str(data.get('error') or '').strip()[:120]
    if not error:
        if not isinstance(image, str) or not image:
            error = 'image_missing'
        elif len(image) > limit:
            error = 'snapshot_too_large'
    snapshot_request.failure_reason = '' if not error else error
    snapshot_request.status = 'failed' if error else 'completed'
    snapshot_request.image_jpg_base64 = '' if error else image
    snapshot_request.page_url = str(data.get('page_url') or '')[:500]
    snapshot_request.page_title = str(data.get('page_title') or '')[:255]
    face_detected = data.get('face_detected')
    snapshot_request.face_detected = (
        face_detected if isinstance(face_detected, bool) else None)
    snapshot_request.completed_at = timezone.now()
    snapshot_request.save()
    return JsonResponse({
        'ok': True,
        'request': svc.serialize_face_snapshot_request(snapshot_request),
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(VIEW_MONITORING, VIEW_MONITORING_TEAM)
def face_snapshot_result(request, pk):
    if not svc.can_view_snapshot(request.user):
        return _error('snapshot_forbidden', 403)
    svc.expire_face_snapshot_requests()
    snapshot_request = FaceSnapshotRequest.objects.filter(pk=pk).select_related(
        'employee').first()
    if snapshot_request is None:
        return _error('snapshot_request_not_found', 404)
    if not svc.can_view_employee(request.user, snapshot_request.employee):
        return _error('forbidden', 403)
    snapshot_request.refresh_from_db()
    return JsonResponse({
        'ok': True,
        'request': svc.serialize_face_snapshot_request(
            snapshot_request, include_image=True),
    })


@csrf_exempt
@require_POST
def agent_login(request):
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    username = str(data.get('username') or data.get('employee_id') or '').strip()
    password = data.get('password') or ''
    if not username or not password:
        return _error('username_and_password_required', 400)
    try:
        user = authenticate(request, username=username, password=password)
    except PermissionDenied as exc:
        return _error(str(exc), 403)
    if user is None:
        return _error('invalid_credentials', 401)
    try:
        employee = user.employee
    except Employee.DoesNotExist:
        return _error('employee_profile_required', 403)
    if employee.status != 'active' or not employee.is_authorized:
        return _error('employee_not_active', 403)
    if employee.must_change_password:
        return _error('password_change_required', 403)
    token = svc.issue_agent_token(user, employee)
    ttl = int(getattr(
        settings, 'MONITORING_AGENT_TOKEN_TTL_SECONDS', 12 * 60 * 60))
    log_audit(
        user=user, action='login', model_name='MonitoringAgent',
        object_id=employee.employee_id,
        description='Monitoring agent token issued',
        request=request, category='auth', outcome='success',
    )
    return JsonResponse({
        'ok': True,
        'token': token,
        'token_type': 'Bearer',
        'expires_in': ttl,
        'employee': {
            'id': employee.employee_id,
            'name': employee.full_name,
        },
        'server_time': svc.iso(timezone.now()),
    })


@csrf_exempt
@require_POST
@agent_required
def agents_register(request):
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    employee = request.monitoring_employee
    agent_id = str(data.get('agent_id') or '').strip()
    employee_id = str(data.get('employee_id') or '').strip()
    if not agent_id or not employee_id:
        return _error('agent_id_and_employee_id_required', 400)
    if employee_id != employee.employee_id:
        return _error('agent_employee_mismatch', 403)
    policy = data.get('policy')
    if policy is not None and not isinstance(policy, dict):
        return _error('invalid_policy', 400)
    agent, _ = Agent.objects.update_or_create(
        agent_id=agent_id,
        defaults={
            'employee': employee,
            'computer_name': str(data.get('computer_name') or '')[:255],
            'last_seen_at': timezone.now(),
            'policy': policy or {},
        },
    )
    return JsonResponse({
        'ok': True,
        'agent_id': agent.agent_id,
        'employee_id': employee.employee_id,
        'consent_confirmed': True,
        'policy_thresholds': svc.alert_thresholds(agent),
        'server_time': svc.iso(timezone.now()),
    })


@csrf_exempt
@require_POST
@agent_required
def events(request):
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    employee = request.monitoring_employee
    agent_id = str(data.get('agent_id') or '').strip()
    employee_id = str(data.get('employee_id') or '').strip()
    status = str(data.get('status') or '')
    if not agent_id or employee_id != employee.employee_id:
        return _error('agent_employee_mismatch', 403)
    if status not in STATUSES:
        return _error('invalid_status', 400)
    try:
        confidence = float(data.get('confidence', 0))
    except (TypeError, ValueError):
        return _error('invalid_confidence', 400)
    confidence = min(1.0, max(0.0, confidence))
    observed_at = svc.parse_observed_at(data.get('observed_at'))
    agent = Agent.objects.filter(agent_id=agent_id).first()
    if agent is None or agent.employee_id != employee.pk:
        return _error('agent_not_registered', 403)
    activity = data.get('computer_activity')
    if not isinstance(activity, dict):
        activity = {}
    details = data.get('details')
    if not isinstance(details, dict):
        details = {}
    snapshot = data.get('snapshot_jpg_base64')
    if snapshot:
        limit = int(getattr(settings, 'MONITORING_SNAPSHOT_MAX_BYTES', 300000))
        if not isinstance(snapshot, str) or len(snapshot) > limit:
            return _error('snapshot_too_large', 413)
    agent.camera_available = bool(data.get('camera_available', True))
    agent.monitoring_active = bool(data.get('monitoring_active', True))
    agent.paused = bool(data.get('paused', False))
    agent.last_seen_at = observed_at
    policy = data.get('policy')
    if isinstance(policy, dict):
        agent.policy = policy
    agent.save()
    event = StatusEvent.objects.create(
        employee=employee,
        agent_id=agent_id,
        status=status,
        confidence=confidence,
        details=details,
        computer_activity='idle' if (
            activity.get('is_idle') or status == 'computer_idle') else 'active',
        camera_available=bool(data.get('camera_available', True)),
        monitoring_active=bool(data.get('monitoring_active', True)),
        observed_at=observed_at,
    )
    if snapshot:
        AgentSnapshot.objects.update_or_create(
            agent=agent,
            defaults={
                'employee': employee,
                'image_jpg_base64': snapshot,
                'captured_at': observed_at,
            },
        )
    opened, resolved = svc.evaluate_alerts(
        employee, agent, data, observed_at, confidence)
    return JsonResponse({
        'ok': True,
        'event_id': str(event.id),
        'alerts_opened': [alert.type for alert in opened],
        'alerts_resolved': resolved,
        'server_time': svc.iso(timezone.now()),
    })


@csrf_exempt
@require_GET
@json_login_required
def api_me(request):
    permissions = sorted(svc.monitoring_permissions(request.user))
    employee = svc.linked_employee(request.user)
    return JsonResponse({
        'ok': True,
        'admin': {
            'username': request.user.username,
            'role': svc.role_for_user(request.user),
            'permissions': permissions,
            'employee_id': employee.employee_id if employee else '',
            'name': employee.full_name if employee else '',
        },
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(
    VIEW_MONITORING, VIEW_MONITORING_TEAM, VIEW_MONITORING_OPERATIONS)
def api_employees(request):
    queryset, _, scope = svc.monitoring_scope(request.user)
    snapshot_allowed = svc.can_view_snapshot(request.user)
    items = svc.employee_states_bulk(
        queryset.select_related('department'),
        redacted=scope == 'operations',
        snapshot_allowed=snapshot_allowed,
        consent_ids=_consent_ids(),
    )
    return JsonResponse(items, safe=False)


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(MANAGE_MONITORING_CONSENT)
def api_consent_list(request):
    queryset, _, _ = svc.monitoring_scope(request.user)
    return JsonResponse({
        'ok': True,
        'employees': svc.consent_states_bulk(
            queryset.select_related('department')
        ),
        'server_time': svc.iso(timezone.now()),
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(
    VIEW_MONITORING, VIEW_MONITORING_TEAM, VIEW_MONITORING_OPERATIONS)
def api_alerts(request):
    status = request.GET.get('status', 'open')
    alerts = svc.visible_alerts(request.user).filter(status=status)[:200]
    items = [
        svc.serialize_alert(
            alert,
            redacted=svc.role_for_user(request.user) == 'networks',
        )
        for alert in alerts
    ]
    return JsonResponse([item for item in items if item], safe=False)


@csrf_exempt
@require_POST
@json_login_required
@permission_required(RESPOND_MONITORING)
@permission_required(
    VIEW_MONITORING, VIEW_MONITORING_TEAM, VIEW_MONITORING_OPERATIONS)
def api_alert_ack(request, pk):
    alert = svc.visible_alerts(request.user).filter(pk=pk).first()
    if alert is None:
        return _error('alert_not_found', 404)
    if alert.acknowledged_at is None:
        alert.acknowledged_at = timezone.now()
        alert.acknowledged_by = request.user
        alert.save(update_fields=['acknowledged_at', 'acknowledged_by', 'updated_at'])
    return JsonResponse({
        'ok': True,
        'alert': svc.serialize_alert(
            alert,
            redacted=svc.role_for_user(request.user) == 'networks',
        ),
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(VIEW_MONITORING, VIEW_MONITORING_TEAM)
def api_employee_events(request, employee_id):
    employee = Employee.objects.filter(employee_id=employee_id).first()
    if employee is None:
        return _error('employee_not_found', 404)
    if not svc.can_view_employee(request.user, employee):
        return _error('forbidden', 403)
    events = StatusEvent.objects.filter(employee=employee).order_by(
        '-observed_at')[:100]
    return JsonResponse([svc.serialize_event(event) for event in events], safe=False)


@csrf_exempt
@require_POST
@json_login_required
@permission_required(MANAGE_MONITORING_CONSENT)
def api_employee_consent(request, employee_id):
    employee = Employee.objects.filter(employee_id=employee_id).first()
    if employee is None:
        return _error('employee_not_found', 404)
    data = _body(request)
    if data is None:
        return _error('invalid_json', 400)
    consent_given = bool(data.get('consent_given', False))
    consent, _ = MonitoringConsent.objects.update_or_create(
        employee=employee,
        defaults={
            'consent_given': consent_given,
            'recorded_by': request.user,
        },
    )
    log_audit(
        user=request.user, action='monitoring_consent', model_name='Employee',
        object_id=employee.employee_id,
        description=(
            'Monitoring consent granted' if consent_given
            else 'Monitoring consent revoked'),
        request=request, category='config',
        outcome='success',
    )
    return JsonResponse({
        'ok': True,
        'employee_id': employee.employee_id,
        'consent_given': consent.consent_given,
        'recorded_at': svc.iso(consent.recorded_at),
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(VIEW_MONITORING, VIEW_MONITORING_TEAM)
def api_snapshot(request, employee_id):
    if not svc.can_view_snapshot(request.user):
        return _error('snapshot_forbidden', 403)
    employee = Employee.objects.filter(employee_id=employee_id).first()
    if employee is None:
        return _error('employee_not_found', 404)
    if not svc.can_view_employee(request.user, employee):
        return _error('forbidden', 403)
    snapshot = AgentSnapshot.objects.filter(employee=employee).first()
    if snapshot is None:
        return _error('snapshot_not_found', 404)
    return JsonResponse({
        'ok': True,
        'employee_id': employee.employee_id,
        'captured_at': svc.iso(snapshot.captured_at),
        'image_jpg_base64': snapshot.image_jpg_base64,
    })


@never_cache
@csrf_exempt
@require_GET
@json_login_required
@permission_required(
    VIEW_MONITORING, VIEW_MONITORING_TEAM, VIEW_MONITORING_OPERATIONS)
def api_dashboard(request):
    queryset, _, scope = svc.monitoring_scope(request.user)
    redacted = scope == 'operations'
    snapshot_allowed = svc.can_view_snapshot(request.user)
    alerts = svc.visible_alerts(request.user)[:200]
    return JsonResponse({
        'ok': True,
        'employees': svc.employee_states_bulk(
            queryset.select_related('department'),
            redacted=redacted,
            snapshot_allowed=snapshot_allowed,
            consent_ids=_consent_ids(),
        ),
        'alerts': [
            item for item in (
                svc.serialize_alert(alert, redacted=redacted)
                for alert in alerts
            ) if item
        ],
        'server_time': svc.iso(timezone.now()),
    })
