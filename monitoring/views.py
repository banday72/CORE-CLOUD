from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from employees.permissions import permissions_for_user

from . import services as svc


@never_cache
@login_required
def monitoring_dashboard(request):
    perms = permissions_for_user(request.user)
    if not (perms & {
        'view_monitoring',
        'view_monitoring_operations',
    }):
        return redirect('dashboard')
    return render(request, 'monitoring/dashboard.html', {
        'can_respond_monitoring': 'respond_monitoring' in perms,
        'can_manage_monitoring_consent': 'manage_monitoring_consent' in perms,
        'can_view_face_snapshot': svc.can_view_snapshot(request.user),
    })
