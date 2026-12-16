"""Designation-based permission model.

Every logged-in employee gets a set of permission tokens derived from their
designation, department and role.  These tokens drive the sidebar and the
server-side view decorators, so what you see is exactly what you can do.
Token names double as attribute names on the ``can`` object exposed to
templates (e.g. ``{% if can.manage_employees %}``).
"""

import re

from django.db.models import Q

HR_KEYWORDS = ('hr', 'humanresource', 'talent', 'recruit')
MANAGER_KEYWORDS = ('manager', 'director', 'supervisor', 'coordinator', 'head', 'lead', 'generalmanager')

ALL_PERMISSIONS = {
    'dashboard_hr',
    'view_employees',
    'manage_employees',
    'bulk_import',
    'manage_departments',
    'manage_access',
    'approve_access',
    'manage_employee_status',
    'view_audit',
    'manage_slides',
    'manage_faces',
    'manage_reviews',
    'manage_training',
    'ai_analytics',
    'manage_attendance',
    'manage_leaves',
    'manage_payroll',
    'manage_boutique',
    'view_reports',
    'manage_documents',
    'view_all_travel',
    'view_all_overtime',
    'approve_travel',
    'approve_overtime',
    'resolve_networks',
    'resolve_software',
    'resolve_hardware',
    'manage_it_teams',
    'manage_announcements',
    'manage_mail_settings',
    'view_soc',
    'respond_soc',
    'manage_soc',
    'view_monitoring',
    'view_monitoring_team',
    'view_monitoring_operations',
    'respond_monitoring',
    'manage_monitoring_consent',
}

VIEW_MONITORING = 'view_monitoring'
VIEW_MONITORING_TEAM = 'view_monitoring_team'
VIEW_MONITORING_OPERATIONS = 'view_monitoring_operations'
RESPOND_MONITORING = 'respond_monitoring'
MANAGE_MONITORING_CONSENT = 'manage_monitoring_consent'

MONITORING_PERMISSIONS = {
    VIEW_MONITORING,
    VIEW_MONITORING_TEAM,
    VIEW_MONITORING_OPERATIONS,
    RESPOND_MONITORING,
    MANAGE_MONITORING_CONSENT,
}

IT_RESOLVE_PERMISSIONS = {'resolve_networks', 'resolve_software', 'resolve_hardware'}

SOC_PERMISSIONS = {'view_soc', 'respond_soc', 'manage_soc'}

HR_PERMISSIONS = set(ALL_PERMISSIONS) - IT_RESOLVE_PERMISSIONS - SOC_PERMISSIONS - {'manage_it_teams', 'manage_access'}

# C-level executives are company-wide administrators. Employee lifecycle
# status remains an HR responsibility even for executives.
EXECUTIVE_PERMISSIONS = set(ALL_PERMISSIONS) - {'manage_employee_status'}

MANAGER_PERMISSIONS = {
    'dashboard_hr',
    'manage_reviews',
    'manage_training',
    'ai_analytics',
    'manage_leaves',
    'view_reports',
    'manage_documents',
    'view_all_travel',
    'view_all_overtime',
    'approve_travel',
    'approve_overtime',
    VIEW_MONITORING_TEAM,
    RESPOND_MONITORING,
}

EMPLOYEE_PERMISSIONS = set()

PERMISSION_GROUPS = {
    'executive': EXECUTIVE_PERMISSIONS,
    'hr': HR_PERMISSIONS,
    'manager': MANAGER_PERMISSIONS,
    'employee': EMPLOYEE_PERMISSIONS,
}

HR_DEPARTMENT_NAMES = {'human resources', 'human resource', 'hr'}
EMPLOYEE_MANAGEMENT_DEPARTMENTS = HR_DEPARTMENT_NAMES | {'management', 'managment'}

# Permissions that expose other employees' records. Only members of the
# Management or Human Resources departments may hold these.
EMPLOYEE_RECORD_PERMISSIONS = {
    'view_employees', 'manage_employees', 'bulk_import',
    'approve_access', 'manage_faces',
}


def _department_name(employee):
    return (getattr(getattr(employee, 'department', None), 'name', '') or '').strip().lower()


def in_employee_management_department(employee):
    return _department_name(employee) in EMPLOYEE_MANAGEMENT_DEPARTMENTS


def _words(text):
    return set(re.sub(r'[^a-z0-9]+', ' ', (text or '').lower()).split())


def permission_group(employee):
    if employee is None:
        return 'employee'
    from .models import is_chief_designation
    if employee.role == 'hr' or employee.in_hr_department:
        return 'hr'
    if (getattr(employee, 'support_team', '') or '').strip().lower() in (
            'networks', 'software', 'hardware'):
        return 'employee'
    words = _words(employee.designation)
    if words & set(HR_KEYWORDS):
        return 'hr'
    if {'general', 'manager'} <= words:
        return 'manager'
    if is_chief_designation(employee.designation):
        return 'executive'
    if employee.role == 'manager':
        return 'manager'
    if words & set(MANAGER_KEYWORDS):
        return 'manager'
    return 'employee'


def permissions_for(employee):
    perms = set(PERMISSION_GROUPS[permission_group(employee)])
    # Employee records are company-wide data: gate them on the department,
    # not on a manager designation, so managers of other departments cannot
    # browse, approve or edit employees outside their own record.
    perms.difference_update(EMPLOYEE_RECORD_PERMISSIONS)
    if in_employee_management_department(employee):
        perms.update(EMPLOYEE_RECORD_PERMISSIONS)
    team = (getattr(employee, 'support_team', '') or '').strip().lower()
    if team in ('networks', 'software', 'hardware'):
        perms.add('resolve_' + team)
        # IT support staff run the SOC: view alerts, respond (ack/escalate/lock).
        perms.update({'view_soc', 'respond_soc'})
    if team == 'networks':
        # Account authorization is an IT access-control responsibility.
        # Networks also owns SOC response controls, including IP and user
        # whitelist/blacklist management.
        perms.update({'manage_access', 'manage_soc'})
        perms.update({VIEW_MONITORING_OPERATIONS, RESPOND_MONITORING})
    if getattr(employee, 'is_it_manager', False) or getattr(employee, 'it_role', ''):
        perms.add('manage_it_teams')
        perms.update({'view_soc', 'respond_soc', 'manage_soc'})
        perms.update({VIEW_MONITORING_OPERATIONS, RESPOND_MONITORING})
    if employee is not None:
        from django.utils import timezone
        from .models import AccessGrant
        now = timezone.now()
        grants = set(AccessGrant.objects.filter(
            expires_at__gt=now,
        ).filter(
            Q(employee=employee) | Q(department=employee.department)
        ).values_list('permission', flat=True))
        if not in_employee_management_department(employee):
            grants -= EMPLOYEE_RECORD_PERMISSIONS
        perms.update(grants)
    return perms


def permissions_for_user(user):
    if user is None:
        return set()
    if user.is_superuser:
        return set(ALL_PERMISSIONS)
    from .models import Employee
    try:
        employee = Employee.objects.select_related('department').get(user=user)
    except Employee.DoesNotExist:
        return set()
    return permissions_for(employee)


def can_manage_employee_records(user):
    """Only HR and Management department users may administer employee records."""
    if user is None:
        return False
    if user.is_superuser:
        return True
    from .models import Employee
    try:
        employee = Employee.objects.select_related('department').get(user=user)
    except Employee.DoesNotExist:
        return False
    return in_employee_management_department(employee)


class Perms:
    def __init__(self, permissions):
        self._permissions = set(permissions)

    def __contains__(self, item):
        return item in self._permissions

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return name in self._permissions