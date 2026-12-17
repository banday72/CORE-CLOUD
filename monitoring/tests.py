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
from monitoring.models import (
    Agent,
    AgentSnapshot,
    AgentToken,
    Alert,
    BrowserMonitoringPreference,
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

    def test_agent_login_requires_consent(self):
        self.employee('noconsent', 'EMP002')
        response = self.post_json('/api/agent/login', {
            'username': 'noconsent',
            'password': 'Passw0rd!',
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'consent_not_recorded')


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

    def test_hr_can_manage_consent_and_employee_config_reflects_it(self):
        client = Client()
        client.force_login(self.hr_user)
        response = client.get('/monitoring/')
        self.assertContains(response, 'id="liveMonitoringTab"')
        self.assertContains(response, 'id="consentTab"')
        self.assertContains(response, 'id="cc-consent-card"')
        self.assertContains(response, 'consentRows')
        self.assertContains(response, "fetch('/api/monitoring/consent'")
        self.assertContains(response, 'if (!consentLoaded)')

        response = client.get('/api/dashboard')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('alerts', response.json())
        item = next(
            item for item in response.json()['employees']
            if item['employee']['id'] == 'SUB001')
        self.assertFalse(item['consent_given'])

        response = client.post(
            '/api/employees/SUB001/consent',
            data=json.dumps({'consent_given': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)

        employee_client = Client()
        employee_client.force_login(self.subordinate.user)
        response = employee_client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        data = response.json()
        self.assertTrue(data['eligible'])
        self.assertTrue(data['requires_employee_consent'])
        self.assertIsNone(data['reason'])

        response = client.post(
            '/api/employees/SUB001/consent',
            data=json.dumps({'consent_given': False}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        response = employee_client.get('/api/monitoring/browser/config')
        self.assertFalse(response.json()['eligible'])
        self.assertEqual(response.json()['reason'], 'consent_not_recorded')

    def test_networks_do_not_see_consent_controls(self):
        client = Client()
        client.force_login(self.network_user)
        response = client.get('/monitoring/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, 'id="consentTab"')
        self.assertNotContains(response, 'id="cc-consent-card"')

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


class BrowserMonitoringTests(MonitoringTestBase):
    def test_config_requires_employee_link_and_hr_consent(self):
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
        self.assertFalse(response.json()['eligible'])
        self.assertTrue(response.json()['requires_employee_consent'])

        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        response = client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['eligible'])
        self.assertEqual(response.json()['policy']['idle_seconds'], 300)

    def test_config_reports_consent_reason(self):
        employee = self.employee('webreason', 'WEB006')
        client = Client()
        client.force_login(employee.user)
        response = client.get('/api/monitoring/browser/config')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['reason'], 'consent_not_recorded')

        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        response = client.get('/api/monitoring/browser/config')
        self.assertIsNone(response.json()['reason'])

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

    def test_browser_session_requires_employee_opt_in(self):
        employee = self.employee('webopt', 'WEB003')
        MonitoringConsent.objects.create(employee=employee, consent_given=True)
        client = Client()
        client.force_login(employee.user)
        response = client.post('/api/monitoring/browser/session')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()['error'], 'browser_monitoring_not_enabled')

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
