import json
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from employees.models import Department, Employee
from monitoring.models import Alert, MonitoringConsent, StatusEvent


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

    def test_monitoring_page_is_visible_only_to_hr_and_networks(self):
        for user in (self.hr_user, self.network_user):
            client = Client()
            client.force_login(user)
            response = client.get('/monitoring/')
            self.assertEqual(response.status_code, 200)

        client = Client()
        client.force_login(self.manager_user)
        response = client.get('/monitoring/')
        self.assertRedirects(response, reverse('dashboard'))

        response = Client().get('/monitoring/')
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)
