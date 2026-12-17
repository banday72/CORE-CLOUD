import json
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from employees.audit import log_audit
from employees.models import AuditLog, Department, Employee
from monitoring import services as svc
from monitoring.models import (
    Agent,
    AgentSnapshot,
    AgentToken,
    Alert,
    BrowserMonitoringPreference,
    FaceSnapshotRequest,
    MonitoringConsent,
    StatusEvent,
)


class MonitoringTestBase(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name='Operations')
        self.hr_department = Department.objects.create(name='Human Resources')
        self.management_department = Department.objects.create(name='Management')

    def user(self, username, password='Passw0rd!'):
        return User.objects.create_user(username=username, password=password)

    def employee(self, username, employee_id, department=None, **kwargs):
        defaults = {
            'first_name': username.title(),
            'last_name': 'Employee',
            'email': f'{employee_id.lower()}@example.com',
            'department': department or self.department,
            'date_of_joining': date(2024, 1, 1),
            'salary': Decimal('3000.00'),
            'status': 'active',
            'is_authorized': True,
            'approved_by_manager': True,
        }
        defaults.update(kwargs)
        user = self.user(username)
        return Employee.objects.create(user=user, employee_id=employee_id, **defaults)

    def post_json(self, path, data, token=None):
        headers = {}
        if token:
            headers['HTTP_AUTHORIZATION'] = f'Bearer {token}'
        return self.client.post(
            path,
            data=json.dumps(data),
            content_type='application/json',
            **headers,
        )

    def alert(self, employee, alert_type):
        now = timezone.now()
        return Alert.objects.create(
            employee=employee,
            agent_id='agent-1',
            type=alert_type,
            severity='warning',
            title=alert_type,
            message=alert_type,
            confidence=0.9,
            status='open',
            started_at=now,
            last_seen_at=now,
        )


class AgentFlowTests(MonitoringTestBase):
    def test_audit_field_lengths_are_bounded(self):
        log_audit(
            action='x' * 50,
            category='y' * 50,
            model_name='Employee',
            object_id='AUDIT001',
        )
        entry = AuditLog.objects.latest('pk')
        self.assertEqual(len(entry.action), 20)
        self.assertEqual(len(entry.category), 20)

    def test_agent_login_register_and_event_flow(self):
        employee = self.employee('agentuser', 'EMP001')
        MonitoringConsent.objects.create(employee=employee, consent_given=True)

        response = self.post_json('/api/agent/login', {
            'username': 'agentuser',
            'password': 'Passw0rd!',
        })
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['token'])
        token = data['token']

        response = self.post_json('/api/agents/register', {
            'agent_id': 'agent-1',
            'employee_id': 'EMP001',
            'computer_name': 'DESKTOP-1',
            'policy': {'monitoring_enabled': True, 'camera_enabled': True},
        }, token=token)
        self.assertEqual(response.status_code, 200, response.content)

        response = self.post_json('/api/events', {
            'agent_id': 'agent-1',
            'employee_id': 'EMP001',
            'status': 'camera_unavailable',
            'confidence': 0.98,
            'observed_at': timezone.now().isoformat(),
            'camera_available': False,
            'monitoring_active': True,
            'computer_activity': {'idle_seconds': 0, 'is_idle': False},
            'details': {'reason': 'camera_unavailable'},
        }, token=token)
        self.assertEqual(response.status_code, 200, response.content)
        event_data = response.json()
        self.assertIn('camera_unavailable', event_data['alerts_opened'])
        self.assertEqual(StatusEvent.objects.filter(employee=employee).count(), 1)
        self.assertTrue(Alert.objects.filter(
            employee=employee, type='camera_unavailable', status='open').exists())

    def test_agent_login_works_without_consent(self):
        self.employee('noconsent', 'EMP002')
        response = self.post_json('/api/agent/login', {
            'username': 'noconsent',
            'password': 'Passw0rd!',
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['token'])


class RoleScopeTests(MonitoringTestBase):
    def setUp(self):
        super().setUp()
        self.hr_user = self.employee(
            'hruser', 'HR001', department=self.hr_department,
            role='hr', designation='HR Manager').user
        self.manager = self.employee(
            'manageruser', 'MGR001', department=self.management_department,
            role='manager', designation='Operations Manager')
        self.manager_user = self.manager.user
        self.subordinate = self.employee(
            'subuser', 'SUB001', reports_to=self.manager)
        self.outsider = self.employee('outuser', 'OUT001')
        self.network_user = self.employee(
            'netuser', 'NET001', support_team='networks',
            designation='Network Engineer').user

    def test_hr_sees_all_and_manager_sees_team(self):
        client = Client()
        client.force_login(self.hr_user)
        response = client.get('/api/employees')
        self.assertEqual(response.status_code, 200, response.content)
        hr_ids = {item['employee']['id'] for item in response.json()}
        self.assertIn('SUB001', hr_ids)
        self.assertIn('OUT001', hr_ids)

        response = client.get('/api/auth/me')
        data = response.json()
        self.assertEqual(data['admin']['role'], 'hr')
        self.assertIn('view_monitoring', data['admin']['permissions'])

        client = Client()
        client.force_login(self.manager_user)
        response = client.get('/api/employees')
        self.assertEqual(response.status_code, 200, response.content)
        manager_ids = {item['employee']['id'] for item in response.json()}
        self.assertEqual(manager_ids, {'MGR001', 'SUB001'})

    def test_networks_gets_redacted_operational_data(self):
        self.alert(self.subordinate, 'camera_unavailable')
        self.alert(self.outsider, 'possible_phone_usage')

        client = Client()
        client.force_login(self.network_user)
        response = client.get('/api/employees')
        self.assertEqual(response.status_code, 200, response.content)
        for item in response.json():
            self.assertNotIn('email', item['employee'])
            self.assertIsNone(item['snapshot'])

        response = client.get('/api/alerts')
        alerts = response.json()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['type'], 'camera_unavailable')

    def test_ack_and_consent_are_permission_scoped(self):
        alert = self.alert(self.subordinate, 'camera_unavailable')
        outsider_alert = self.alert(self.outsider, 'possible_phone_usage')

        client = Client()
        client.force_login(self.manager_user)
        response = client.post(
            f'/api/alerts/{alert.id}/ack',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        alert.refresh_from_db()
        self.assertEqual(alert.acknowledged_by, self.manager_user)

        response = client.post(
            f'/api/alerts/{outsider_alert.id}/ack',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

        client = Client()
        client.force_login(self.hr_user)
        response = client.post(
            '/api/employees/OUT001/consent',
            data=json.dumps({'consent_given': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(MonitoringConsent.objects.get(employee=self.outsider).consent_given)

        client = Client()
        client.force_login(self.outsider.user)
        response = client.post(
            '/api/employees/OUT001/consent',
            data=json.dumps({'consent_given': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_monitoring_dashboard_url_names_do_not_collide(self):
        self.assertEqual(reverse('monitoring_dashboard'), '/monitoring/')
        self.assertEqual(reverse('api_monitoring_dashboard'), '/api/dashboard')
        self.assertEqual(
            reverse('monitoring_consent_list'), '/api/monitoring/consent')

    def test_monitoring_page_is_visible_only_to_hr_and_networks(self):
        for user in (self.hr_user, self.network_user):
            client = Client()
            client.force_login(user)
            response = client.get('/monitoring/')
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "fetch('/api/dashboard'")
            self.assertNotContains(response, '/api/alerts?status=')

        client = Client()
        client.force_login(self.manager_user)
        response = client.get('/monitoring/')
        self.assertRedirects(response, reverse('dashboard'))

        response = Client().get('/monitoring/')
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_dashboard_uses_bounded_queries(self):
        client = Client()
        client.force_login(self.hr_user)
        with CaptureQueriesContext(connection) as captured:
            response = client.get('/api/dashboard')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertLess(len(captured), 30)

    def test_consent_list_lazily_loads_only_consent_fields(self):
        MonitoringConsent.objects.create(
            employee=self.subordinate, consent_given=True)
        client = Client()
        client.force_login(self.hr_user)
        with CaptureQueriesContext(connection) as captured:
            response = client.get('/api/monitoring/consent')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(set(data), {'ok', 'employees', 'server_time'})
        item = next(
            item for item in data['employees']
            if item['employee']['id'] == 'SUB001')
        self.assertTrue(item['consent_given'])
        self.assertEqual(set(item['employee']), {'id', 'name', 'department'})
        for query in captured.captured_queries:
            sql = query['sql'].lower()
            self.assertNotIn('monitoring_agent', sql)
            self.assertNotIn('monitoring_statusevent', sql)
            self.assertNotIn('monitoring_alert', sql)
            self.assertNotIn('monitoring_agentsnapshot', sql)

        client = Client()
        client.force_login(self.network_user)
        response = client.get('/api/monitoring/consent')
        self.assertEqual(response.status_code, 403)

    def test_monitoring_page_has_no_consent_controls(self):
        client = Client()
        client.force_login(self.hr_user)
        response = client.get('/monitoring/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertContains(response, 'id="monitoringRows"')
        self.assertContains(response, 'const canFaceSnapshot = true;')
        self.assertNotContains(response, 'id="consentTab"')
        self.assertNotContains(response, 'id="cc-consent-card"')
        self.assertNotContains(response, '/api/monitoring/consent')

        employee_client = Client()
        employee_client.force_login(self.subordinate.user)
        response = employee_client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data['eligible'])
        self.assertTrue(data['monitoring_enabled'])
        self.assertFalse(data['requires_employee_consent'])
        self.assertIsNone(data['reason'])

    def test_networks_do_not_see_consent_controls(self):
        client = Client()
        client.force_login(self.network_user)
        response = client.get('/monitoring/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, 'id="consentTab"')
        self.assertNotContains(response, 'id="cc-consent-card"')
        self.assertNotContains(response, 'const canFaceSnapshot = true;')

    def test_snapshot_access_is_limited_to_hr_and_superuser(self):
        agent = Agent.objects.create(
            agent_id='snap-agent', employee=self.subordinate)
        AgentSnapshot.objects.create(
            agent=agent,
            employee=self.subordinate,
            image_jpg_base64='aGVsbG8=',
            captured_at=timezone.now(),
        )
        MonitoringConsent.objects.create(
            employee=self.subordinate, consent_given=True)

        client = Client()
        client.force_login(self.hr_user)
        response = client.get('/api/dashboard')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        item = next(
            item for item in response.json()['employees']
            if item['employee']['id'] == 'SUB001')
        self.assertTrue(item['snapshot']['has_image'])
        self.assertNotIn('image_jpg_base64', item['snapshot'])
        self.assertNotIn(b'aGVsbG8=', response.content)
        employee_response = client.get('/api/employees')
        self.assertEqual(employee_response.status_code, 200, employee_response.content)
        self.assertNotIn(b'aGVsbG8=', employee_response.content)
        response = client.get('/api/snapshots/SUB001')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['image_jpg_base64'], 'aGVsbG8=')

        client = Client()
        client.force_login(self.manager_user)
        response = client.get('/api/dashboard')
        item = next(
            item for item in response.json()['employees']
            if item['employee']['id'] == 'SUB001')
        self.assertIsNone(item['snapshot'])
        response = client.get('/api/snapshots/SUB001')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'snapshot_forbidden')

        superuser = User.objects.create_superuser(
            'snaproot', 'snaproot@example.com', 'Passw0rd!')
        client = Client()
        client.force_login(superuser)
        response = client.get('/api/snapshots/SUB001')
        self.assertEqual(response.status_code, 200, response.content)

    def test_face_snapshot_request_flow(self):
        employee_client = Client()
        employee_client.force_login(self.subordinate.user)
        session = employee_client.post('/api/monitoring/browser/session')
        self.assertEqual(session.status_code, 200, session.content)
        token = session.json()['token']

        hr_client = Client()
        hr_client.force_login(self.hr_user)
        response = hr_client.post(
            '/api/monitoring/browser/face-snapshot-request',
            data=json.dumps({'employee_id': 'SUB001'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201, response.content)
        request_id = response.json()['request']['id']
        self.assertTrue(AuditLog.objects.filter(
            action='face_snap', object_id='SUB001').exists())

        pending = Client().get(
            '/api/monitoring/browser/face-snapshot-pending',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(pending.status_code, 200, pending.content)
        self.assertEqual(pending.json()['request']['id'], request_id)

        upload = self.post_json('/api/monitoring/browser/face-snapshot', {
            'request_id': request_id,
            'image_jpg_base64': 'aGVsbG8=',
            'page_url': 'https://corecloud.vercel.app/dashboard/',
            'page_title': 'Dashboard',
            'face_detected': True,
        }, token=token)
        self.assertEqual(upload.status_code, 200, upload.content)
        self.assertEqual(upload.json()['request']['status'], 'completed')

        result = hr_client.get(
            f'/api/monitoring/browser/face-snapshot-request/{request_id}')
        self.assertEqual(result.status_code, 200, result.content)
        data = result.json()['request']
        self.assertEqual(data['image_jpg_base64'], 'aGVsbG8=')
        self.assertEqual(data['page_title'], 'Dashboard')
        self.assertTrue(data['face_detected'])

        manager_client = Client()
        manager_client.force_login(self.manager_user)
        denied = manager_client.post(
            '/api/monitoring/browser/face-snapshot-request',
            data=json.dumps({'employee_id': 'SUB001'}),
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()['error'], 'snapshot_forbidden')

    def test_face_snapshot_failure_records_reason(self):
        employee_client = Client()
        employee_client.force_login(self.subordinate.user)
        token = employee_client.post(
            '/api/monitoring/browser/session').json()['token']
        snapshot_request = FaceSnapshotRequest.objects.create(
            employee=self.subordinate, status='in_progress')
        upload = self.post_json('/api/monitoring/browser/face-snapshot', {
            'request_id': str(snapshot_request.pk),
            'error': 'camera_permission_denied',
        }, token=token)
        self.assertEqual(upload.status_code, 200, upload.content)
        snapshot_request.refresh_from_db()
        self.assertEqual(snapshot_request.status, 'failed')
        self.assertEqual(snapshot_request.failure_reason, 'camera_permission_denied')


class BrowserMonitoringTests(MonitoringTestBase):
    def test_config_auto_enables_for_linked_employee(self):
        user = User.objects.create_superuser(
            'nolink', 'nolink@example.com', 'Passw0rd!')
        client = Client()
        client.force_login(user)
        response = client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'employee_profile_required')

        employee = self.employee('webemp', 'WEB001')
        client = Client()
        client.force_login(employee.user)
        response = client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data['eligible'])
        self.assertTrue(data['monitoring_enabled'])
        self.assertFalse(data['requires_employee_consent'])
        self.assertIsNone(data['reason'])
        self.assertEqual(data['policy']['idle_seconds'], 300)
        preference = BrowserMonitoringPreference.objects.get(employee=employee)
        self.assertTrue(preference.monitoring_enabled)
        self.assertIsNotNone(preference.accepted_at)

    def test_config_reports_eligibility_reasons(self):
        employee = self.employee(
            'webreason', 'WEB006', status='inactive')
        self.assertEqual(
            svc.browser_eligibility_reason(employee), 'employee_inactive')

        employee.status = 'active'
        employee.is_authorized = False
        employee.save(update_fields=['status', 'is_authorized'])
        self.assertEqual(
            svc.browser_eligibility_reason(employee), 'employee_unauthorized')

        employee.is_authorized = True
        employee.must_change_password = True
        employee.save(update_fields=['is_authorized', 'must_change_password'])
        self.assertEqual(
            svc.browser_eligibility_reason(employee),
            'password_change_required')

    def test_consent_session_and_event_flow(self):
        employee = self.employee('webflow', 'WEB002')
        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        client = Client()
        client.force_login(employee.user)

        response = client.post(
            '/api/monitoring/browser/consent',
            data=json.dumps({'monitoring_enabled': True, 'camera_enabled': False}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        entry = AuditLog.objects.filter(
            action='monitoring_consent', object_id='WEB002'
        ).latest('timestamp')
        self.assertIn('Browser monitoring enabled', entry.description)
        preference = BrowserMonitoringPreference.objects.get(employee=employee)
        self.assertTrue(preference.monitoring_enabled)
        self.assertFalse(preference.camera_enabled)
        self.assertIsNotNone(preference.accepted_at)

        response = client.post('/api/monitoring/browser/session')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        token = data['token']
        self.assertEqual(data['agent_id'], 'browser-WEB002')
        self.assertFalse(data['policy']['camera_enabled'])
        self.assertTrue(AgentToken.objects.filter(
            employee=employee, source='browser').exists())

        response = self.post_json('/api/agents/register', {
            'agent_id': data['agent_id'],
            'employee_id': 'WEB002',
            'computer_name': 'WEB-BROWSER',
            'policy': data['policy'],
        }, token=token)
        self.assertEqual(response.status_code, 200, response.content)

        response = self.post_json('/api/events', {
            'agent_id': data['agent_id'],
            'employee_id': 'WEB002',
            'status': 'camera_unavailable',
            'confidence': 0.8,
            'observed_at': timezone.now().isoformat(),
            'camera_available': False,
            'monitoring_active': True,
            'paused': False,
            'computer_activity': {
                'idle_seconds': 0,
                'is_idle': False,
                'source': 'browser',
                'visibility': 'visible',
                'focused': True,
            },
            'details': {
                'source': 'browser',
                'camera_mode': 'off',
                'reason': 'activity_only',
            },
        }, token=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(StatusEvent.objects.filter(employee=employee).count(), 1)
        self.assertFalse(Alert.objects.filter(
            employee=employee, type='camera_unavailable', status='open').exists())

    def test_browser_session_starts_without_employee_opt_in(self):
        employee = self.employee('webopt', 'WEB003')
        client = Client()
        client.force_login(employee.user)
        response = client.post('/api/monitoring/browser/session')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['ok'])
        preference = BrowserMonitoringPreference.objects.get(employee=employee)
        self.assertTrue(preference.monitoring_enabled)
        self.assertFalse(preference.camera_enabled)

    def test_browser_state_changes_require_csrf(self):
        employee = self.employee('webcsrf', 'WEB004')
        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        client = Client(enforce_csrf_checks=True)
        client.force_login(employee.user)
        response = client.post(
            '/api/monitoring/browser/consent',
            data=json.dumps({'monitoring_enabled': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(BrowserMonitoringPreference.objects.filter(
            employee=employee, monitoring_enabled=True).exists())

    def test_browser_token_does_not_revoke_desktop_token(self):
        employee = self.employee('webtoken', 'WEB005')
        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        desktop = self.post_json('/api/agent/login', {
            'username': 'webtoken',
            'password': 'Passw0rd!',
        }).json()['token']

        client = Client()
        client.force_login(employee.user)
        client.post(
            '/api/monitoring/browser/consent',
            data=json.dumps({'monitoring_enabled': True}),
            content_type='application/json',
        )
        response = client.post('/api/monitoring/browser/session')
        self.assertEqual(response.status_code, 200, response.content)

        self.assertTrue(AgentToken.objects.filter(
            employee=employee, source='agent', revoked_at__isnull=True).exists())
        self.assertTrue(AgentToken.objects.filter(
            employee=employee, source='browser', revoked_at__isnull=True).exists())
        self.assertTrue(desktop)
