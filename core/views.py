import csv
import secrets
import string
from datetime import date, datetime, timedelta

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.db import transaction
from django.db.models import Case, Count, DateField, F, Max, Min, OuterRef, Prefetch, Q, Subquery, When
from django.db.models.functions import Coalesce, ExtractYear, TruncDate
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from django.contrib.auth.tokens import default_token_generator
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from .emails import (
    notify_admin_welcome,
    notify_invite,
    notify_staff_private_message,
    notify_volunteer_direct_message,
    notify_volunteers_new_notice,
)
from .models import Assignment, AssignmentRequest, Badge, Company, ContactAttempt, InviteCode, Message, Notice, Reply, Resource, UserBadge, UserProfile, VisitNote
from .forms import (RegisterForm, AccountForm, ContactAttemptForm, VisitNoteForm, CompanyContactUpdateForm,
                     MessageForm, ReplyForm, QuickCompanyForm, QuickAssignForm, InviteAdminForm,
                     CompanyCSVUploadForm, CompanyManagementForm, VisitExportForm, NoticeForm,
                     ResourceForm, CompanyContactFormSet)
from .ratelimit import ratelimit
from .company_import import (
    CSVImportError, decode_csv_upload, import_companies_from_csv, report_company_import,
)


def _get_assignment(pk, user):
    """Return assignment by pk; staff see any, volunteers only their own."""
    if user.is_staff:
        return get_object_or_404(Assignment, pk=pk)
    return get_object_or_404(Assignment, pk=pk, volunteer=user)


# ---------------------------------------------------------------------------
# Landing page (public)
# ---------------------------------------------------------------------------

def landing(request):
    return render(request, 'core/landing.html')


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@ratelimit(max_attempts=5, window=300, key_prefix='register')
def register_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, f'Welcome, {user.first_name or user.username}! Your account was created.')
            return redirect('dashboard')
    else:
        initial = {}
        if request.GET.get('invite'):
            initial['invite_code'] = request.GET['invite']
        form = RegisterForm(initial=initial)
    return render(request, 'registration/register.html', {'form': form})


def logout_view(request):
    if request.method == 'POST':
        logout(request)
        return redirect('login')
    # GET requests show a confirmation, but the sidebar form POSTs directly
    return redirect('dashboard')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _leaderboard_qs():
    return (
        User.objects
        .filter(is_staff=False, is_superuser=False)
        .select_related('profile')
        .annotate(completed_count=Count(
            'assignments',
            filter=Q(assignments__status=Assignment.STATUS_COMPLETED)
        ))
        .filter(completed_count__gt=0)
        .order_by('-completed_count')
    )


# ---------------------------------------------------------------------------
# Monthly visit reporting helpers
# ---------------------------------------------------------------------------

def _add_months(month, count):
    index = month.year * 12 + (month.month - 1) + count
    return date(index // 12, index % 12 + 1, 1)


def _month_bounds(month):
    """Return aware [start, end) datetimes for a calendar month in local time."""
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime(month.year, month.month, 1), tz)
    nxt = _add_months(month, 1)
    end = timezone.make_aware(datetime(nxt.year, nxt.month, 1), tz)
    return start, end


def _completed_visits_qs():
    """Completed assignments annotated with the date the visit happened.

    The visit date is the earliest visit report's Date of Visit, so a volunteer
    correcting the date moves the visit to the right month. Assignments that
    staff marked visited without a report fall back to their completed date.
    """
    first_visit = (
        VisitNote.objects
        .filter(assignment=OuterRef('pk'))
        .order_by('visit_date')
        .values('visit_date')[:1]
    )
    return (
        Assignment.objects
        .filter(status=Assignment.STATUS_COMPLETED)
        .annotate(visit_at=Coalesce(Subquery(first_visit), 'completed_date'))
        .filter(visit_at__isnull=False)
    )


def _report_period(request):
    """Resolve the ?period= choice into (key, label, months, options).

    Supported values: "12" (last 12 months, the default) or a calendar year.
    """
    current = date(timezone.localdate().year, timezone.localdate().month, 1)
    earliest = _completed_visits_qs().aggregate(first=Min('visit_at'))['first']
    first_year = timezone.localtime(earliest).year if earliest else current.year
    years = list(range(current.year, first_year - 1, -1))
    options = [('12', 'Last 12 months')] + [(str(y), str(y)) for y in years]

    key = request.GET.get('period', '12')
    if key.isdigit() and len(key) == 4 and int(key) in years:
        year = int(key)
        last = 12 if year < current.year else current.month
        months = [date(year, m, 1) for m in range(1, last + 1)]
        label = str(year)
    else:
        key = '12'
        months = [_add_months(current, offset) for offset in range(-11, 1)]
        label = 'Last 12 months'
    return key, label, months, options


def _visits_in_months(months):
    start, _ = _month_bounds(months[0])
    _, end = _month_bounds(months[-1])
    visits = (
        _completed_visits_qs()
        .filter(visit_at__gte=start, visit_at__lt=end,
                volunteer__is_staff=False, volunteer__is_superuser=False)
        .select_related('company', 'volunteer')
        .order_by('visit_at')
    )
    for visit in visits:
        local = timezone.localtime(visit.visit_at)
        visit.visit_month = date(local.year, local.month, 1)
    return visits


def _person_name(user):
    return user.get_full_name() or user.username


def _csv_response(filename):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _overdue_volunteers_qs(cutoff_45):
    return (
        User.objects
        .filter(
            is_active=True,
            is_staff=False,
            assignments__status=Assignment.STATUS_ACTIVE,
            assignments__company__is_archived=False,
        )
        .annotate(
            last_visit=Max('assignments__visit_notes__visit_date'),
            oldest_active=Min('assignments__assigned_date',
                              filter=Q(assignments__status=Assignment.STATUS_ACTIVE)),
        )
        # oldest_active guard gives newly-assigned volunteers a 45-day grace period
        .filter(
            Q(last_visit__lt=cutoff_45) | Q(last_visit__isnull=True),
            oldest_active__lt=cutoff_45,
        )
        .distinct()
    )


def _attach_overdue_assignments(volunteers, cutoff_45):
    """Attach each volunteer's overdue companies as vol.overdue_assignments.

    A company is overdue when its active assignment is more than 45 days old
    and has no visit report dated within the last 45 days.
    """
    by_volunteer = {vol.pk: [] for vol in volunteers}
    overdue = (
        Assignment.objects
        .filter(
            volunteer_id__in=by_volunteer.keys(),
            status=Assignment.STATUS_ACTIVE,
            company__is_archived=False,
            assigned_date__lt=cutoff_45,
        )
        .annotate(
            last_visit=Max('visit_notes__visit_date'),
            attempt_count=Count('contact_attempts', distinct=True),
        )
        .filter(Q(last_visit__lt=cutoff_45) | Q(last_visit__isnull=True))
        .select_related('company')
        .order_by('assigned_date')
    )
    for assignment in overdue:
        by_volunteer[assignment.volunteer_id].append(assignment)
    for vol in volunteers:
        vol.overdue_assignments = by_volunteer[vol.pk]
    return volunteers


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@login_required
def dashboard(request):
    user = request.user
    active_assignments = (
        Assignment.objects
        .filter(
            volunteer=user,
            status=Assignment.STATUS_ACTIVE,
            company__is_archived=False,
        )
        .select_related('company')
        .order_by('company__name')
    )
    # Recent messages: group messages + private messages the user sent or received (staff see all)
    if user.is_staff:
        recent_messages = Message.objects.all()[:5]
    else:
        recent_messages = Message.objects.filter(
            Q(is_private=False) | Q(sender=user) | Q(recipient=user)
        )[:5]

    my_badges = (
        UserBadge.objects
        .filter(user=user)
        .select_related('badge')
        .order_by('-earned_at')
    )

    context = {
        'active_assignments': active_assignments,
        'my_badges':       my_badges[:6],
        'badge_count':     my_badges.count(),
        'total_badges':    Badge.objects.count(),
        'top_users':       _leaderboard_qs()[:5],
        'recent_messages': recent_messages,
        'total_assigned':  Assignment.objects.filter(volunteer=user, company__is_archived=False).count(),
        'completed_count': Assignment.objects.filter(
            volunteer=user,
            status=Assignment.STATUS_COMPLETED,
            company__is_archived=False,
        ).count(),
        'lost_count': Assignment.objects.filter(
            volunteer=user,
            status=Assignment.STATUS_LOST,
            company__is_archived=False,
        ).count(),
        'open_count':      active_assignments.count(),
    }

    if user.is_staff:
        context['unassigned_count'] = Company.objects.filter(
            status=Company.STATUS_UNASSIGNED,
            is_archived=False,
        ).count()

    profile = getattr(user, 'profile', None)
    if profile and not profile.training_completed and settings.TRAINING_CALENDAR_URL:
        context['training_calendar_url'] = settings.TRAINING_CALENDAR_URL

    context['notices'] = Notice.objects.filter(is_active=True, expires_at__gt=timezone.now())

    return render(request, 'core/dashboard.html', context)


# ---------------------------------------------------------------------------
# Admin Quick Actions (staff only)
# ---------------------------------------------------------------------------

@staff_member_required
def quick_add_company(request):
    company = Company()
    if request.method == 'POST':
        form = QuickCompanyForm(request.POST)
        contact_formset = CompanyContactFormSet(
            request.POST,
            instance=company,
            prefix='contacts',
        )
        if form.is_valid() and contact_formset.is_valid():
            with transaction.atomic():
                company = form.save()
                contact_formset.instance = company
                contacts = contact_formset.save()
                if contacts:
                    if not any(contact.is_primary for contact in contacts):
                        contacts[0].is_primary = True
                        contacts[0].save(update_fields=['is_primary'])
                    company.sync_primary_contact()
            messages.success(request, f'Company "{company.name}" added.')
            return redirect('staff_add_company')
    else:
        form = QuickCompanyForm()
        contact_formset = CompanyContactFormSet(instance=company, prefix='contacts')
    recent = Company.objects.filter(is_archived=False).order_by('-created_at')[:5]
    return render(request, 'core/admin_add_company.html', {
        'form': form,
        'contact_formset': contact_formset,
        'recent': recent,
    })


@staff_member_required
def staff_companies(request):
    search = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'all')
    archive_filter = request.GET.get('archive', 'active')
    visibility_filter = request.GET.get('visibility', 'all')
    last_visit_year_filter = request.GET.get('last_visit_year', 'all')

    companies = (
        Company.objects
        .select_related('archived_by')
        .prefetch_related(Prefetch(
            'assignments',
            queryset=Assignment.objects.filter(
                status=Assignment.STATUS_ACTIVE,
            ).select_related('volunteer'),
            to_attr='active_assignments',
        ))
        .annotate(
            assignment_count=Count('assignments', distinct=True),
            visit_count=Count('assignments__visit_notes', distinct=True),
            portal_last_visit_date=TruncDate(Max('assignments__visit_notes__visit_date')),
        )
        .annotate(
            last_visit=Case(
                When(portal_last_visit_date__isnull=True, then=F('imported_last_visit_date')),
                When(imported_last_visit_date__isnull=True, then=F('portal_last_visit_date')),
                When(
                    portal_last_visit_date__gte=F('imported_last_visit_date'),
                    then=F('portal_last_visit_date'),
                ),
                default=F('imported_last_visit_date'),
                output_field=DateField(),
            ),
        )
    )

    if archive_filter == 'archived':
        companies = companies.filter(is_archived=True)
    elif archive_filter != 'all':
        companies = companies.filter(is_archived=False)

    valid_statuses = {value for value, _ in Company.STATUS_CHOICES}
    if status_filter in valid_statuses:
        companies = companies.filter(status=status_filter)

    if visibility_filter == 'visible':
        companies = companies.filter(is_browse_visible=True)
    elif visibility_filter == 'hidden':
        companies = companies.filter(is_browse_visible=False)

    if last_visit_year_filter == 'none':
        companies = companies.filter(last_visit__isnull=True)
    elif last_visit_year_filter.isdigit():
        companies = companies.filter(last_visit__year=int(last_visit_year_filter))

    if search:
        companies = companies.filter(
            Q(name__icontains=search)
            | Q(industry__icontains=search)
            | Q(city__icontains=search)
            | Q(primary_contact_name__icontains=search)
        )

    counts = Company.objects.aggregate(
        active_total=Count('pk', filter=Q(is_archived=False)),
        archived_total=Count('pk', filter=Q(is_archived=True)),
        unassigned_total=Count(
            'pk',
            filter=Q(is_archived=False, status=Company.STATUS_UNASSIGNED),
        ),
        browse_visible_total=Count(
            'pk',
            filter=Q(
                is_archived=False,
                status=Company.STATUS_UNASSIGNED,
                is_browse_visible=True,
            ),
        ),
    )
    last_visit_years = (
        Company.objects
        .annotate(
            portal_last_visit_date=TruncDate(Max('assignments__visit_notes__visit_date')),
        )
        .annotate(
            effective_last_visit=Case(
                When(portal_last_visit_date__isnull=True, then=F('imported_last_visit_date')),
                When(imported_last_visit_date__isnull=True, then=F('portal_last_visit_date')),
                When(
                    portal_last_visit_date__gte=F('imported_last_visit_date'),
                    then=F('portal_last_visit_date'),
                ),
                default=F('imported_last_visit_date'),
                output_field=DateField(),
            ),
        )
        .exclude(effective_last_visit__isnull=True)
        .annotate(year=ExtractYear('effective_last_visit'))
        .values_list('year', flat=True)
        .distinct()
        .order_by('-year')
    )
    return render(request, 'core/staff_companies.html', {
        'companies': companies.order_by('name'),
        'search': search,
        'status_filter': status_filter,
        'archive_filter': archive_filter,
        'visibility_filter': visibility_filter,
        'last_visit_year_filter': last_visit_year_filter,
        'last_visit_years': last_visit_years,
        'return_query': request.GET.urlencode(),
        'status_choices': Company.STATUS_CHOICES,
        **counts,
    })


@staff_member_required
def staff_companies_bulk_visibility(request):
    if request.method != 'POST':
        return redirect('staff_companies')

    return_query = request.POST.get('return_query', '')
    return_url = reverse('staff_companies')
    if return_query:
        return_url = f'{return_url}?{return_query}'

    company_ids = request.POST.getlist('company_ids')
    visibility = request.POST.get('visibility')
    if not company_ids:
        messages.error(request, 'Select at least one company to update.')
        return redirect(return_url)
    if visibility not in {'visible', 'hidden'}:
        messages.error(request, 'Choose whether the selected companies should be visible or hidden.')
        return redirect(return_url)

    make_visible = visibility == 'visible'
    updated = Company.objects.filter(pk__in=company_ids).update(
        is_browse_visible=make_visible,
    )
    label = 'visible in' if make_visible else 'hidden from'
    company_label = 'company' if updated == 1 else 'companies'
    messages.success(
        request,
        f'{updated} {company_label} marked {label} Browse Companies.',
    )
    return redirect(return_url)


@staff_member_required
def staff_companies_hide_all_visible(request):
    visible_companies = Company.objects.filter(
        is_archived=False,
        status=Company.STATUS_UNASSIGNED,
        is_browse_visible=True,
    )
    visible_count = visible_companies.count()

    if request.method == 'POST':
        updated = visible_companies.update(is_browse_visible=False)
        company_label = 'company was' if updated == 1 else 'companies were'
        messages.success(
            request,
            f'{updated} currently visible {company_label} hidden from Browse Companies.',
        )
        return redirect('staff_companies')

    return render(request, 'core/staff_companies_hide_all_confirm.html', {
        'visible_count': visible_count,
    })


@staff_member_required
def staff_company_detail(request, pk):
    company = get_object_or_404(
        Company.objects.select_related('archived_by'),
        pk=pk,
    )
    if request.method == 'POST':
        form = CompanyManagementForm(request.POST, instance=company)
        if form.is_valid():
            form.save()
            messages.success(request, f'Changes to "{company.name}" saved.')
            return redirect('staff_company_detail', pk=company.pk)
    else:
        form = CompanyManagementForm(instance=company)

    assignments = (
        company.assignments
        .select_related('volunteer', 'assigned_by', 'unassigned_by')
        .annotate(
            attempt_count=Count('contact_attempts', distinct=True),
            visit_count=Count('visit_notes', distinct=True),
        )
        .order_by('-assigned_date')
    )
    visit_notes = (
        VisitNote.objects
        .filter(assignment__company=company)
        .select_related('assignment', 'visited_by')
        .order_by('-visit_date')
    )
    contact_attempts = (
        ContactAttempt.objects
        .filter(assignment__company=company)
        .select_related('assignment', 'attempted_by')
        .order_by('-attempt_date')
    )
    pending_requests = (
        company.assignment_requests
        .filter(status=AssignmentRequest.STATUS_PENDING)
        .select_related('volunteer')
        .order_by('created_at')
    )
    return render(request, 'core/staff_company_detail.html', {
        'company': company,
        'form': form,
        'assignments': assignments,
        'visit_notes': visit_notes,
        'contact_attempts': contact_attempts,
        'pending_requests': pending_requests,
        'active_assignment': company.active_assignment,
        'last_completed_assignment': (
            company.assignments
            .filter(status=Assignment.STATUS_COMPLETED)
            .select_related('volunteer')
            .order_by('-completed_date', '-assigned_date')
            .first()
        ),
    })


@staff_member_required
@require_POST
def staff_company_mark_visited(request, pk):
    """Complete an active assignment and mark its company visited without a report."""
    completed_assignment = None
    reason = ' '.join(request.POST.get('reason', '').split())
    if not reason:
        messages.error(request, 'Enter a reason before marking a company visited without a visit report.')
        return redirect('staff_company_detail', pk=pk)

    with transaction.atomic():
        company = get_object_or_404(
            Company.objects.select_for_update(),
            pk=pk,
        )
        if company.is_archived:
            messages.error(request, f'Archived company "{company.name}" cannot be marked visited.')
            return redirect('staff_company_detail', pk=company.pk)

        active_assignment = (
            company.assignments
            .select_for_update()
            .filter(status=Assignment.STATUS_ACTIVE)
            .select_related('volunteer')
            .first()
        )

        if company.status == Company.STATUS_VISITED and active_assignment is None:
            messages.info(request, f'"{company.name}" is already marked visited.')
            return redirect('staff_company_detail', pk=company.pk)

        if active_assignment is not None:
            active_assignment.status = Assignment.STATUS_COMPLETED
            active_assignment.completed_date = timezone.now()
            active_assignment.save(update_fields=['status', 'completed_date'])
            completed_assignment = active_assignment

        admin_name = request.user.get_full_name() or request.user.username
        stamp = timezone.localtime().strftime('%b %-d, %Y %-I:%M %p')
        entry = f'[{stamp}] {admin_name} marked visited without a visit report: {reason}'
        company.notes = f'{company.notes.rstrip()}\n\n{entry}' if company.notes.strip() else entry
        company.status = Company.STATUS_VISITED
        company.save(update_fields=['status', 'notes', 'updated_at'])
        company.assignment_requests.filter(
            status=AssignmentRequest.STATUS_PENDING,
        ).update(status=AssignmentRequest.STATUS_DENIED)

    if completed_assignment is not None:
        from .badges import check_and_award_badges
        check_and_award_badges(completed_assignment.volunteer)

    detail = ''
    if completed_assignment is not None:
        volunteer_name = (
            completed_assignment.volunteer.get_full_name()
            or completed_assignment.volunteer.username
        )
        detail = f' {volunteer_name}\'s assignment was completed.'
    messages.success(
        request,
        f'"{company.name}" was marked visited without a visit report.{detail} '
        'The reason was saved to Internal Admin Notes.',
    )
    return redirect('staff_company_detail', pk=company.pk)


@staff_member_required
@require_POST
def staff_company_reopen_visit(request, pk):
    """Undo a visited status, optionally sending the company back to its last visitor."""
    send_back = request.POST.get('send_back') == '1'

    with transaction.atomic():
        company = get_object_or_404(Company.objects.select_for_update(), pk=pk)
        if company.is_archived:
            messages.error(request, f'Archived company "{company.name}" cannot be reopened.')
            return redirect('staff_company_detail', pk=company.pk)
        if company.status != Company.STATUS_VISITED:
            messages.error(request, f'"{company.name}" is not marked visited.')
            return redirect('staff_company_detail', pk=company.pk)
        if company.assignments.filter(status=Assignment.STATUS_ACTIVE).exists():
            messages.error(request, f'"{company.name}" already has an active assignment.')
            return redirect('staff_company_detail', pk=company.pk)

        completed = (
            company.assignments
            .select_for_update()
            .filter(status=Assignment.STATUS_COMPLETED)
            .select_related('volunteer')
            .order_by('-completed_date', '-assigned_date')
            .first()
        )
        if send_back and (completed is None or not completed.volunteer.is_active):
            messages.error(request, 'There is no active volunteer to send this company back to.')
            return redirect('staff_company_detail', pk=company.pk)

        # The completed assignment stops counting as a visit, but it and any
        # visit report stay in the company history.
        if completed is not None:
            completed.status = Assignment.STATUS_UNASSIGNED
            completed.unassigned_at = timezone.now()
            completed.unassigned_by = request.user
            completed.save(update_fields=['status', 'unassigned_at', 'unassigned_by'])

        if send_back:
            Assignment.objects.create(
                company=company,
                volunteer=completed.volunteer,
                assigned_by=request.user,
            )
            company.status = Company.STATUS_ASSIGNED
        else:
            company.status = Company.STATUS_UNASSIGNED
        company.save(update_fields=['status', 'updated_at'])

    if send_back:
        volunteer_name = completed.volunteer.get_full_name() or completed.volunteer.username
        detail = f'assigned back to {volunteer_name} so they can submit a visit report'
    else:
        detail = 'returned to the unassigned pool'
    messages.success(
        request,
        f'"{company.name}" was reopened and {detail}. Previous visit notes were preserved.',
    )
    return redirect('staff_company_detail', pk=company.pk)


@staff_member_required
def staff_company_archive(request, pk):
    company = get_object_or_404(Company, pk=pk)
    active_assignment = company.active_assignment

    if request.method == 'POST':
        if company.is_archived:
            messages.info(request, f'"{company.name}" is already archived.')
            return redirect('staff_company_detail', pk=company.pk)
        if active_assignment:
            messages.error(
                request,
                'This company has an active assignment and cannot be archived. '
                'Resolve the assignment first.',
            )
            return redirect('staff_company_detail', pk=company.pk)

        with transaction.atomic():
            denied_requests = company.assignment_requests.filter(
                status=AssignmentRequest.STATUS_PENDING,
            ).update(status=AssignmentRequest.STATUS_DENIED)
            company.is_archived = True
            company.archived_at = timezone.now()
            company.archived_by = request.user
            company.save(update_fields=['is_archived', 'archived_at', 'archived_by', 'updated_at'])

        detail = ''
        if denied_requests:
            detail = f' {denied_requests} pending request(s) were denied.'
        messages.success(
            request,
            f'"{company.name}" was removed from active company lists and archived.{detail}',
        )
        return redirect('staff_companies')

    return render(request, 'core/staff_company_archive_confirm.html', {
        'company': company,
        'active_assignment': active_assignment,
        'assignment_count': company.assignments.count(),
        'visit_count': VisitNote.objects.filter(assignment__company=company).count(),
        'attempt_count': ContactAttempt.objects.filter(assignment__company=company).count(),
        'pending_request_count': company.assignment_requests.filter(
            status=AssignmentRequest.STATUS_PENDING,
        ).count(),
    })


@staff_member_required
def staff_company_restore(request, pk):
    if request.method != 'POST':
        return redirect('staff_company_detail', pk=pk)
    company = get_object_or_404(Company, pk=pk, is_archived=True)
    company.is_archived = False
    company.archived_at = None
    company.archived_by = None
    company.save(update_fields=['is_archived', 'archived_at', 'archived_by', 'updated_at'])
    messages.success(request, f'"{company.name}" was restored to active company lists.')
    return redirect('staff_company_detail', pk=company.pk)


@staff_member_required
def quick_assign(request):
    if request.method == 'POST':
        form = QuickAssignForm(request.POST)
        if form.is_valid():
            company   = form.cleaned_data['company']
            volunteer = form.cleaned_data['volunteer']

            if not volunteer.is_staff:
                profile, _ = UserProfile.objects.get_or_create(user=volunteer)
            else:
                profile = None
            if profile is not None and not profile.bbv_certified:
                active_count = Assignment.objects.filter(
                    volunteer=volunteer, status=Assignment.STATUS_ACTIVE
                ).count()
                if active_count >= 1:
                    vol_name = volunteer.get_full_name() or volunteer.username
                    messages.error(
                        request,
                        f"{vol_name} already has an active assignment. "
                        f"Volunteers are limited to 1 active company until they earn "
                        f"BBV certification."
                    )
                    return redirect('staff_assign')

            Assignment.objects.create(
                company=company,
                volunteer=volunteer,
                assigned_by=request.user,
            )
            company.status = Company.STATUS_ASSIGNED
            company.save(update_fields=['status'])
            vol_name = volunteer.get_full_name() or volunteer.username
            messages.success(request, f'"{company.name}" assigned to {vol_name}.')
            return redirect('staff_assign')
    else:
        initial = {}
        company_pk = request.GET.get('company')
        if company_pk and company_pk.isdigit():
            initial['company'] = company_pk
        form = QuickAssignForm(initial=initial)
    recent = Assignment.objects.select_related('company', 'volunteer').order_by('-assigned_date')[:5]
    return render(request, 'core/admin_assign.html', {'form': form, 'recent': recent})


@staff_member_required
def create_admin(request):
    if request.method == 'POST':
        form = InviteAdminForm(request.POST)
        if form.is_valid():
            email      = form.cleaned_data['email']
            first_name = form.cleaned_data.get('first_name', '')
            last_name  = form.cleaned_data.get('last_name', '')

            # Auto-generate a unique username from the email local part
            base = email.split('@')[0].lower()
            base = ''.join(c for c in base if c.isalnum() or c in '._-')[:30]
            username = base
            suffix = 1
            while User.objects.filter(username=username).exists():
                username = f"{base}{suffix}"
                suffix += 1

            user = User.objects.create_user(
                username=username,
                email=email,
                first_name=first_name,
                last_name=last_name,
                password=secrets.token_urlsafe(20),
                is_staff=True,
                is_superuser=form.cleaned_data['is_superuser'],
            )

            uid        = urlsafe_base64_encode(force_bytes(user.pk))
            token      = default_token_generator.make_token(user)
            reset_link = request.build_absolute_uri(f'/password-reset/{uid}/{token}/')
            label = user.get_full_name() or user.username
            role  = 'Superuser' if user.is_superuser else 'Admin'

            try:
                notify_admin_welcome(user, reset_link)
                messages.success(request, f'{role} account created — invite email sent to {email}.')
            except Exception:
                messages.warning(request, f'{role} account created for {label} but email failed. '
                                          f'Use Staff → Volunteers to set a temporary password.')
            return redirect('staff_create_admin')
    else:
        form = InviteAdminForm()
    admins = list(User.objects.filter(is_staff=True).order_by('username'))
    return render(request, 'core/admin_create_admin.html', {'form': form, 'admins': admins})


@login_required
def remove_admin(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Only superusers can remove admin accounts.")
        return redirect('staff_create_admin')

    target = get_object_or_404(User, pk=pk, is_staff=True)

    if target == request.user:
        messages.error(request, "You cannot remove your own admin account.")
        return redirect('staff_create_admin')

    if request.method == 'POST':
        name = target.get_full_name() or target.username
        target.is_staff = False
        target.is_superuser = False
        target.save(update_fields=['is_staff', 'is_superuser'])
        messages.success(request, f"Admin account for {name} has been removed.")
        return redirect('staff_create_admin')

    return render(request, 'core/admin_remove_confirm.html', {'target': target})


@staff_member_required
def quick_invite(request):
    invite_link = None
    emailed_to = None
    email_error = None
    if request.method == 'POST':
        invite = InviteCode.objects.create(created_by=request.user)
        invite_link = request.build_absolute_uri(f'/register/?invite={invite.code}')
        email = request.POST.get('email', '').strip()
        if email:
            try:
                notify_invite(email, invite_link)
                emailed_to = email
                invite_link = None  # hide link — it was sent by email
            except Exception:
                email_error = f'Invite created but email to {email} failed. Copy the link below instead.'
    available = InviteCode.objects.filter(used_by__isnull=True).select_related('created_by')[:10]
    return render(request, 'core/admin_invite.html', {
        'invite_link':           invite_link,
        'emailed_to':            emailed_to,
        'email_error':           email_error,
        'available':             available,
        'training_calendar_url': settings.TRAINING_CALENDAR_URL,
    })


# ---------------------------------------------------------------------------
# Companies / Assignments
# ---------------------------------------------------------------------------

@login_required
def company_list(request):
    status_filter    = request.GET.get('status', 'active')
    industry_filter  = request.GET.get('industry', '')
    volunteer_filter = request.GET.get('volunteer', '') if request.user.is_staff else ''

    if request.user.is_staff:
        base_qs = (Assignment.objects.filter(company__is_archived=False)
                   .exclude(status=Assignment.STATUS_UNASSIGNED)
                   .select_related('company', 'volunteer')
                   .prefetch_related('contact_attempts'))
    else:
        base_qs = (Assignment.objects.filter(
                       volunteer=request.user,
                       company__is_archived=False,
                   )
                   .exclude(status=Assignment.STATUS_UNASSIGNED)
                   .select_related('company')
                   .prefetch_related('contact_attempts'))

    # Filter out unassigned-only view before applying status filter
    if status_filter == 'unassigned':
        assignments = Assignment.objects.none()
    else:
        assignments = base_qs
        if status_filter == 'active':
            assignments = assignments.filter(status=Assignment.STATUS_ACTIVE)
        elif status_filter == 'completed':
            assignments = assignments.filter(status=Assignment.STATUS_COMPLETED)
        elif status_filter == 'lost':
            assignments = assignments.filter(status=Assignment.STATUS_LOST)

    if industry_filter:
        assignments = assignments.filter(company__industry=industry_filter)

    if volunteer_filter:
        assignments = assignments.filter(volunteer__id=volunteer_filter)

    # Unassigned companies — staff only, shown for 'all' and 'unassigned' filters
    unassigned_companies = None
    if request.user.is_staff and status_filter in ('all', 'unassigned'):
        uq = Company.objects.filter(
            status=Company.STATUS_UNASSIGNED,
            is_archived=False,
        )
        if industry_filter:
            uq = uq.filter(industry=industry_filter)
        unassigned_companies = uq.order_by('name')

    # Industry options
    if request.user.is_staff:
        industries = (
            Company.objects.filter(is_archived=False).exclude(industry='')
            .values_list('industry', flat=True)
            .distinct().order_by('industry')
        )
        assignees = User.objects.filter(is_active=True).order_by('first_name', 'last_name', 'username')
    else:
        industries = (
            Assignment.objects.filter(volunteer=request.user)
            .exclude(company__industry='')
            .values_list('company__industry', flat=True)
            .distinct().order_by('company__industry')
        )
        assignees = None

    context = {
        'assignments':          assignments.order_by('company__name'),
        'unassigned_companies': unassigned_companies,
        'status_filter':        status_filter,
        'industry_filter':      industry_filter,
        'volunteer_filter':     volunteer_filter,
        'industries':           industries,
        'assignees':            assignees,
    }
    return render(request, 'core/company_list.html', context)


@login_required
def company_detail(request, pk):
    assignment = _get_assignment(pk, request.user)
    current_contact_attempts = assignment.contact_attempts.count()

    # Carry company history forward when a company is reassigned.  Limiting
    # non-staff users to assignments created no later than their own prevents a
    # former assignee from seeing activity added after they were removed.
    company_history = Assignment.objects.filter(company=assignment.company)
    if not request.user.is_staff:
        company_history = company_history.filter(
            assigned_date__lte=assignment.assigned_date,
        )
    contact_attempts = (
        ContactAttempt.objects
        .filter(assignment__in=company_history)
        .select_related('assignment', 'attempted_by')
        .order_by('-attempt_date')
    )
    visit_notes = (
        VisitNote.objects
        .filter(assignment__in=company_history)
        .select_related('assignment', 'visited_by')
        .order_by('-visit_date')
    )

    context = {
        'assignment':         assignment,
        'company':            assignment.company,
        'contact_attempts':   contact_attempts,
        'visit_notes':        visit_notes,
        'contact_form':       ContactAttemptForm(),
        'attempts_remaining': max(0, 3 - current_contact_attempts),
        'contact_attempts_count': current_contact_attempts,
        'is_owner':           request.user == assignment.volunteer,
    }
    return render(request, 'core/company_detail.html', context)


@login_required
def log_contact_attempt(request, pk):
    assignment = get_object_or_404(Assignment, pk=pk, volunteer=request.user)

    if not assignment.is_active:
        messages.error(request, "This assignment is no longer active.")
        return redirect('company_detail', pk=pk)

    if request.method == 'POST':
        form = ContactAttemptForm(request.POST)
        if form.is_valid():
            attempt              = form.save(commit=False)
            attempt.assignment   = assignment
            attempt.attempted_by = request.user
            attempt.save()

            assignment.refresh_from_db()
            count = assignment.contact_attempts.count()
            if assignment.status == Assignment.STATUS_LOST:
                messages.warning(
                    request,
                    f"3 contact attempts reached — {assignment.company.name} has been marked as Lost."
                )
            else:
                messages.success(request, f"Contact attempt logged ({count}/3).")

    return redirect('company_detail', pk=pk)


@login_required
def log_visit(request, pk):
    assignment = get_object_or_404(Assignment, pk=pk, volunteer=request.user)
    company    = assignment.company

    if not assignment.is_active:
        messages.error(request, "This assignment is no longer active.")
        return redirect('company_detail', pk=pk)

    if request.method == 'POST':
        form         = VisitNoteForm(request.POST)
        contact_form = CompanyContactUpdateForm(request.POST, instance=company, prefix='contact')
        if form.is_valid() and contact_form.is_valid():
            contact_form.save()
            note            = form.save(commit=False)
            note.assignment = assignment
            note.visited_by = request.user
            note.save()
            messages.success(request, f"Visit to {company.name} recorded!")
            return redirect('company_detail', pk=pk)
    else:
        form         = VisitNoteForm()
        contact_form = CompanyContactUpdateForm(instance=company, prefix='contact')

    return render(request, 'core/log_visit.html', {
        'assignment':   assignment,
        'company':      company,
        'form':         form,
        'contact_form': contact_form,
    })


@login_required
def edit_visit_note(request, pk, note_pk):
    assignment = _get_assignment(pk, request.user)

    note = get_object_or_404(VisitNote, pk=note_pk, assignment=assignment)

    if not request.user.is_staff and note.visited_by != request.user:
        messages.error(request, "You can only edit your own visit notes.")
        return redirect('company_detail', pk=pk)

    company = assignment.company

    if request.method == 'POST':
        form         = VisitNoteForm(request.POST, instance=note)
        contact_form = CompanyContactUpdateForm(request.POST, instance=company, prefix='contact')
        if form.is_valid() and contact_form.is_valid():
            contact_form.save()
            form.save()
            messages.success(request, "Visit note updated.")
            return redirect('company_detail', pk=pk)
    else:
        form         = VisitNoteForm(instance=note)
        contact_form = CompanyContactUpdateForm(instance=company, prefix='contact')

    return render(request, 'core/log_visit.html', {
        'assignment':   assignment,
        'company':      company,
        'form':         form,
        'contact_form': contact_form,
        'editing':      True,
        'note':         note,
    })


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------

@login_required
def account(request):
    profile = request.user.profile
    if request.method == 'POST':
        form = AccountForm(request.POST, instance=request.user, profile=profile)
        if form.is_valid():
            form.save()
            profile.phone_number         = form.cleaned_data['phone_number'].strip()
            profile.sms_reminders_enabled = form.cleaned_data['sms_reminders_enabled']
            profile.save(update_fields=['phone_number', 'sms_reminders_enabled'])
            messages.success(request, 'Your account has been updated.')
            return redirect('account')
    else:
        form = AccountForm(instance=request.user, profile=profile)
    return render(request, 'core/account.html', {'form': form})


# ---------------------------------------------------------------------------
# Badges
# ---------------------------------------------------------------------------

@login_required
def badge_list(request):
    all_badges = Badge.objects.all()
    earned_map = {
        ub.badge_id: ub.earned_at
        for ub in UserBadge.objects.filter(user=request.user)
    }
    badges = []
    for badge in all_badges:
        badges.append({
            'badge': badge,
            'earned': badge.pk in earned_map,
            'earned_at': earned_map.get(badge.pk),
        })
    context = {
        'badges': badges,
        'earned_count': len(earned_map),
        'total_count': len(all_badges),
    }
    return render(request, 'core/badge_list.html', context)


# ---------------------------------------------------------------------------
# Leaderboard
# ---------------------------------------------------------------------------

def _leaderboard_monthly(months):
    """Companies visited per month (newest first) for the leaderboard."""
    visits = _visits_in_months(months)
    rows = {month: {'month': month, 'visits': [], 'counts': {}} for month in months}
    for visit in visits:
        row = rows[visit.visit_month]
        row['visits'].append(visit)
        row['counts'][visit.volunteer] = row['counts'].get(visit.volunteer, 0) + 1
    result = []
    for month in reversed(months):
        row = rows[month]
        row['total'] = len(row['visits'])
        row['volunteer_count'] = len(row['counts'])
        top = max(row['counts'].values(), default=0)
        row['top_count'] = top
        row['top_volunteers'] = sorted(
            (_person_name(user) for user, count in row['counts'].items() if count == top and top),
        )
        result.append(row)
    return result


@login_required
def leaderboard(request):
    period, period_label, months, period_options = _report_period(request)
    monthly = _leaderboard_monthly(months)
    return render(request, 'core/leaderboard.html', {
        'users': _leaderboard_qs(),
        'monthly': monthly,
        'monthly_total': sum(row['total'] for row in monthly),
        'period': period,
        'period_label': period_label,
        'period_options': period_options,
    })


@staff_member_required
def staff_leaderboard_monthly_export(request):
    period, period_label, months, _ = _report_period(request)
    monthly = _leaderboard_monthly(months)
    response = _csv_response(f'companies_visited_by_month_{period_label.lower().replace(" ", "_")}.csv')
    writer = csv.writer(response)
    writer.writerow(['Companies Visited by Month', period_label])
    writer.writerow([])
    writer.writerow(['Month', 'Companies Visited', 'Volunteers Visiting', 'Top Volunteer(s)'])
    for row in monthly:
        writer.writerow([
            row['month'].strftime('%b %Y'),
            row['total'],
            row['volunteer_count'],
            '; '.join(row['top_volunteers']),
        ])
    writer.writerow(['Total', sum(row['total'] for row in monthly), '', ''])
    writer.writerow([])
    writer.writerow(['Month', 'Visit Date', 'Company', 'City', 'Industry', 'Volunteer'])
    for row in monthly:
        for visit in sorted(row['visits'], key=lambda v: v.visit_at):
            writer.writerow([
                row['month'].strftime('%b %Y'),
                timezone.localtime(visit.visit_at).strftime('%Y-%m-%d'),
                visit.company.name,
                visit.company.city,
                visit.company.industry,
                _person_name(visit.volunteer),
            ])
    return response


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

@login_required
def message_list(request):
    filter_type = request.GET.get('filter', 'group')
    user = request.user

    if filter_type == 'private':
        if user.is_staff:
            qs = Message.objects.filter(is_private=True)
        else:
            qs = Message.objects.filter(
                Q(is_private=True) & (Q(sender=user) | Q(recipient=user))
            )
    else:
        qs = Message.objects.filter(is_private=False, recipient__isnull=True)

    context = {
        'messages_list': qs.select_related('sender', 'recipient'),
        'filter_type':   filter_type,
    }
    return render(request, 'core/message_list.html', context)


@login_required
def message_detail(request, pk):
    message = get_object_or_404(Message, pk=pk)

    # Access control: private messages visible to sender, recipient, and staff
    if (message.is_private
            and not request.user.is_staff
            and message.sender != request.user
            and message.recipient != request.user):
        messages.error(request, "You don't have access to this message.")
        return redirect('message_list')

    if request.method == 'POST':
        form = ReplyForm(request.POST)
        if form.is_valid():
            reply         = form.save(commit=False)
            reply.message = message
            reply.sender  = request.user
            reply.save()
            messages.success(request, 'Reply posted.')
            return redirect('message_detail', pk=pk)
    else:
        form = ReplyForm()

    context = {
        'message': message,
        'replies': message.replies.select_related('sender'),
        'form':    form,
    }
    return render(request, 'core/message_detail.html', context)


@login_required
@ratelimit(max_attempts=10, window=300, key_prefix='msg_create')
def message_create(request):
    industries = (
        Company.objects.exclude(industry='')
        .values_list('industry', flat=True)
        .distinct().order_by('industry')
    )
    volunteers = User.objects.filter(is_active=True, is_staff=False).order_by('first_name', 'last_name')

    if request.method == 'POST':
        form = MessageForm(request.POST)
        if form.is_valid():
            subject = form.cleaned_data['subject']
            body    = form.cleaned_data['body']

            if request.user.is_staff:
                group = request.POST.get('recipient_group', 'board')
                if group == 'all_volunteers':
                    recipients = list(User.objects.filter(is_active=True, is_staff=False))
                elif group == 'by_industry':
                    industry = request.POST.get('recipient_industry', '')
                    recipients = list(
                        User.objects.filter(
                            is_active=True, is_staff=False,
                            assignments__company__industry=industry,
                            assignments__status=Assignment.STATUS_ACTIVE,
                        ).distinct()
                    )
                elif group == 'specific_volunteer':
                    vol_pk = request.POST.get('recipient_user', '')
                    recipients = list(User.objects.filter(pk=vol_pk, is_active=True, is_staff=False))
                else:
                    recipients = None

                if recipients is not None:
                    for vol in recipients:
                        msg = Message.objects.create(
                            sender=request.user, recipient=vol,
                            subject=subject, body=body, is_private=True,
                        )
                        notify_volunteer_direct_message(msg)
                    count = len(recipients)
                    messages.success(request, f'Message sent to {count} volunteer{"s" if count != 1 else ""}.')
                    return redirect('message_list')

            msg        = form.save(commit=False)
            msg.sender = request.user
            msg.save()
            if msg.is_private:
                if not request.user.is_staff:
                    notify_staff_private_message(msg)
                messages.success(request, 'Private message sent to admin.')
            else:
                messages.success(request, 'Message posted to the group.')
            return redirect('message_detail', pk=msg.pk)
    else:
        form = MessageForm()

    return render(request, 'core/message_create.html', {
        'form':       form,
        'industries': industries,
        'volunteers': volunteers,
    })


# ---------------------------------------------------------------------------
# Staff Portal
# ---------------------------------------------------------------------------

def _bbv_overdue_count(cutoff_90):
    return (
        User.objects
        .filter(is_active=True, is_staff=False, profile__bbv_certified=False)
        .annotate(
            first_assignment=Min('assignments__assigned_date'),
            completed_count=Count(
                'assignments',
                filter=Q(assignments__status=Assignment.STATUS_COMPLETED),
                distinct=True,
            ),
        )
        .filter(first_assignment__lt=cutoff_90, completed_count__gt=0)
        .count()
    )


@staff_member_required
def staff_dashboard(request):
    cutoff_60 = timezone.now() - timedelta(days=60)
    cutoff_45 = timezone.now() - timedelta(days=45)
    cutoff_90 = timezone.now() - timedelta(days=90)

    not_visited_60d = (
        Assignment.objects
        .filter(status=Assignment.STATUS_ACTIVE, company__is_archived=False)
        .annotate(last_visit=Max('visit_notes__visit_date'))
        .filter(Q(last_visit__lt=cutoff_60) | Q(last_visit__isnull=True))
        .count()
    )

    overdue_qs = _overdue_volunteers_qs(cutoff_45)
    overdue_volunteers = _attach_overdue_assignments(
        list(overdue_qs.order_by('first_name', 'last_name')[:8]),
        cutoff_45,
    )

    context = {
        'total_companies':    Company.objects.filter(is_archived=False).count(),
        'unassigned_count':   Company.objects.filter(
            status=Company.STATUS_UNASSIGNED,
            is_archived=False,
        ).count(),
        'active_count': Assignment.objects.filter(
            status=Assignment.STATUS_ACTIVE,
            company__is_archived=False,
        ).count(),
        'visited_count': Company.objects.filter(
            status=Company.STATUS_VISITED,
            is_archived=False,
        ).count(),
        'total_volunteers':   User.objects.filter(is_active=True, is_staff=False).count(),
        'not_visited_60d':    not_visited_60d,
        'overdue_count':      overdue_qs.count(),
        'overdue_volunteers': overdue_volunteers,
        'bbv_overdue_count':    _bbv_overdue_count(cutoff_90),
        'pending_requests_count': AssignmentRequest.objects.filter(status=AssignmentRequest.STATUS_PENDING).count(),
        'recent_assignments': (
            Assignment.objects
            .filter(company__is_archived=False)
            .exclude(status=Assignment.STATUS_UNASSIGNED)
            .select_related('company', 'volunteer')
            .order_by('-assigned_date')[:10]
        ),
    }
    return render(request, 'core/staff_dashboard.html', context)


@staff_member_required
def staff_volunteers(request):
    status_filter = request.GET.get('status', 'all')
    cutoff_45 = timezone.now() - timedelta(days=45)
    cutoff_90 = timezone.now() - timedelta(days=90)

    volunteers = (
        User.objects
        .filter(is_active=True, is_staff=False)
        .select_related('profile')
        .annotate(
            last_visit=Max('assignments__visit_notes__visit_date'),
            first_assignment=Min('assignments__assigned_date'),
            oldest_active=Min('assignments__assigned_date',
                              filter=Q(assignments__status=Assignment.STATUS_ACTIVE)),
            active_count=Count(
                'assignments',
                filter=Q(assignments__status=Assignment.STATUS_ACTIVE),
                distinct=True,
            ),
            completed_count=Count(
                'assignments',
                filter=Q(assignments__status=Assignment.STATUS_COMPLETED),
                distinct=True,
            ),
            lost_count=Count(
                'assignments',
                filter=Q(assignments__status=Assignment.STATUS_LOST),
                distinct=True,
            ),
        )
        .order_by('first_name', 'last_name', 'username')
    )

    if status_filter == 'overdue':
        volunteers = volunteers.filter(
            active_count__gt=0,
            oldest_active__lt=cutoff_45,
        ).filter(Q(last_visit__lt=cutoff_45) | Q(last_visit__isnull=True))
    elif status_filter == 'active':
        volunteers = volunteers.filter(active_count__gt=0)
    elif status_filter == 'unassigned':
        volunteers = volunteers.filter(active_count=0, completed_count=0, lost_count=0)
    elif status_filter == 'bbv_overdue':
        volunteers = volunteers.filter(
            profile__bbv_certified=False,
            first_assignment__lt=cutoff_90,
            completed_count__gt=0,
        )

    volunteers = list(volunteers)
    for vol in volunteers:
        vol.is_overdue = (
            bool(vol.active_count)
            and vol.oldest_active is not None
            and vol.oldest_active < cutoff_45
            and (vol.last_visit is None or vol.last_visit < cutoff_45)
        )

    context = {
        'volunteers':        volunteers,
        'status_filter':     status_filter,
        'cutoff_45':         cutoff_45,
        'cutoff_90':         cutoff_90,
        'total_count':       User.objects.filter(is_active=True, is_staff=False).count(),
        'bbv_overdue_count': _bbv_overdue_count(cutoff_90),
    }
    return render(request, 'core/staff_volunteers.html', context)


@staff_member_required
def staff_volunteer_detail(request, pk):
    volunteer = get_object_or_404(
        User.objects.select_related('profile'),
        pk=pk,
        is_staff=False,
    )
    assignments = (
        volunteer.assignments
        .select_related('company')
        .annotate(
            attempt_count=Count('contact_attempts', distinct=True),
            visit_report_count=Count('visit_notes', distinct=True),
        )
        .order_by('-assigned_date')
    )
    visit_notes = (
        VisitNote.objects
        .filter(visited_by=volunteer)
        .select_related('assignment__company')
        .order_by('-visit_date')
    )
    contact_attempts = (
        ContactAttempt.objects
        .filter(attempted_by=volunteer)
        .select_related('assignment__company')
        .order_by('-attempt_date')
    )
    status_filter = request.GET.get('status', 'all')
    status_choices = [
        ('all', 'All'),
        (Assignment.STATUS_ACTIVE, 'Active'),
        (Assignment.STATUS_COMPLETED, 'Completed'),
        (Assignment.STATUS_LOST, 'Lost'),
    ]
    if status_filter not in dict(status_choices):
        status_filter = 'all'
    first_visit = (
        VisitNote.objects
        .filter(assignment=OuterRef('pk'))
        .order_by('visit_date')
        .values('visit_date')[:1]
    )
    shown_assignments = assignments.annotate(
        visit_at=Coalesce(Subquery(first_visit), 'completed_date'),
    )
    if status_filter != 'all':
        shown_assignments = shown_assignments.filter(status=status_filter)
    return render(request, 'core/staff_volunteer_detail.html', {
        'volunteer': volunteer,
        'assignments': shown_assignments,
        'status_filter': status_filter,
        'status_choices': status_choices,
        'all_assignment_count': assignments.count(),
        'visit_notes': visit_notes,
        'contact_attempts': contact_attempts,
        'visit_count': assignments.filter(status=Assignment.STATUS_COMPLETED).count(),
        'visit_report_count': visit_notes.count(),
        'active_count': assignments.filter(status=Assignment.STATUS_ACTIVE).count(),
        'lost_count': assignments.filter(status=Assignment.STATUS_LOST).count(),
    })


@staff_member_required
def staff_volunteer_monthly(request):
    """Completed visits per volunteer per month, with CSV export."""
    period, period_label, months, period_options = _report_period(request)
    visits = _visits_in_months(months)
    month_index = {month: i for i, month in enumerate(months)}

    volunteers = {
        vol.pk: vol
        for vol in User.objects.filter(is_active=True, is_staff=False)
    }
    counts = {}
    for visit in visits:
        volunteers.setdefault(visit.volunteer_id, visit.volunteer)
        row = counts.setdefault(visit.volunteer_id, [0] * len(months))
        row[month_index[visit.visit_month]] += 1

    rows = []
    for pk, vol in volunteers.items():
        row_counts = counts.get(pk, [0] * len(months))
        rows.append({'volunteer': vol, 'counts': row_counts, 'total': sum(row_counts)})
    rows.sort(key=lambda r: (r['volunteer'].first_name.lower(), r['volunteer'].last_name.lower(),
                             r['volunteer'].username.lower()))
    month_totals = [sum(r['counts'][i] for r in rows) for i in range(len(months))]
    grand_total = sum(month_totals)

    if request.GET.get('export') == 'csv':
        response = _csv_response(f'completed_visits_by_volunteer_{period_label.lower().replace(" ", "_")}.csv')
        writer = csv.writer(response)
        writer.writerow(['Volunteer', 'Email', 'Status'] + [m.strftime('%b %Y') for m in months] + ['Total'])
        for row in rows:
            vol = row['volunteer']
            writer.writerow(
                [_person_name(vol), vol.email, 'Active' if vol.is_active else 'Removed']
                + row['counts'] + [row['total']]
            )
        writer.writerow(['Total', '', ''] + month_totals + [grand_total])
        return response

    return render(request, 'core/staff_volunteer_monthly.html', {
        'rows': rows,
        'months': months,
        'month_totals': month_totals,
        'grand_total': grand_total,
        'period': period,
        'period_label': period_label,
        'period_options': period_options,
    })


@staff_member_required
def staff_import_csv(request):
    if request.method == 'POST':
        form = CompanyCSVUploadForm(request.POST, request.FILES)
        if form.is_valid():
            overwrite = form.cleaned_data.get('overwrite_existing', False)
            try:
                decoded = decode_csv_upload(request.FILES['csv_file'])
                result = import_companies_from_csv(decoded, overwrite)
            except CSVImportError as exc:
                messages.error(request, str(exc))
            except Exception as exc:
                messages.error(request, f"Import failed: {exc}")
            else:
                report_company_import(request, result)
                return redirect('staff_import_csv')
    else:
        form = CompanyCSVUploadForm()

    recent = Company.objects.filter(is_archived=False).order_by('-created_at')[:10]
    return render(request, 'core/staff_import.html', {'form': form, 'recent': recent})


@staff_member_required
def staff_expansion_signals(request):
    date_from = request.GET.get('date_from', '')
    date_to   = request.GET.get('date_to', '')
    industry  = request.GET.get('industry', '')

    qs = (
        VisitNote.objects
        .filter(
            Q(expansion_adding_sq_footage=True) |
            Q(expansion_new_building=True) |
            Q(expansion_adding_equipment=True) |
            Q(expansion_capex_planned=True)
        )
        .select_related('assignment__company', 'visited_by')
        .order_by('-visit_date')
    )

    if date_from:
        qs = qs.filter(visit_date__date__gte=date_from)
    if date_to:
        qs = qs.filter(visit_date__date__lte=date_to)
    if industry:
        qs = qs.filter(assignment__company__industry=industry)

    industries = (
        Company.objects.exclude(industry='')
        .values_list('industry', flat=True)
        .distinct().order_by('industry')
    )

    context = {
        'signals':    qs,
        'count':      qs.count(),
        'date_from':  date_from,
        'date_to':    date_to,
        'industry':   industry,
        'industries': industries,
    }
    return render(request, 'core/staff_expansion_signals.html', context)


@staff_member_required
def staff_mark_training(request, pk):
    if request.method != 'POST':
        return redirect('staff_volunteers')
    volunteer = get_object_or_404(User, pk=pk, is_staff=False)
    profile, _ = UserProfile.objects.get_or_create(user=volunteer)
    name = volunteer.get_full_name() or volunteer.username
    if profile.training_completed:
        profile.training_completed      = False
        profile.training_completed_date = None
        messages.success(request, f"Training marked incomplete for {name}.")
    else:
        profile.training_completed      = True
        profile.training_completed_date = timezone.now().date()
        messages.success(request, f"Training marked complete for {name}.")
    profile.save(update_fields=['training_completed', 'training_completed_date'])
    return redirect('staff_volunteers')


@staff_member_required
def staff_mark_bbv(request, pk):
    if request.method != 'POST':
        return redirect('staff_volunteers')
    volunteer = get_object_or_404(User, pk=pk, is_staff=False)
    profile, _ = UserProfile.objects.get_or_create(user=volunteer)
    name = volunteer.get_full_name() or volunteer.username
    if profile.bbv_certified:
        profile.bbv_certified      = False
        profile.bbv_certified_date = None
        messages.success(request, f"BBV certification removed for {name}.")
    else:
        profile.bbv_certified      = True
        profile.bbv_certified_date = timezone.now()
        # Also award the badge if not already earned
        bbv_badge = Badge.objects.filter(name='Certified Business Builder Volunteer').first()
        if bbv_badge:
            UserBadge.objects.get_or_create(user=volunteer, badge=bbv_badge)
        messages.success(request, f"BBV certification granted to {name}.")
    profile.save(update_fields=['bbv_certified', 'bbv_certified_date'])
    return redirect('staff_volunteers')


@staff_member_required
def staff_set_temp_password(request, pk):
    if request.method != 'POST':
        return redirect('staff_volunteers')
    volunteer = get_object_or_404(User, pk=pk, is_staff=False)
    alphabet = string.ascii_letters + string.digits
    temp_pw = ''.join(secrets.choice(alphabet) for _ in range(10))
    volunteer.set_password(temp_pw)
    volunteer.save(update_fields=['password'])
    name = volunteer.get_full_name() or volunteer.username
    messages.success(request, format_html(
        'Temporary password for {}: <strong class="font-monospace fs-5 ms-1">{}</strong>'
        ' — share this with them and ask them to change it after signing in.',
        name, temp_pw,
    ))
    return redirect('staff_volunteers')


@staff_member_required
def remove_volunteer(request, pk):
    volunteer = get_object_or_404(User, pk=pk, is_staff=False, is_active=True)

    if request.method == 'POST':
        name = volunteer.get_full_name() or volunteer.username
        volunteer.is_active = False
        volunteer.save(update_fields=['is_active'])
        messages.success(request, f"{name}'s account has been deactivated.")
        return redirect('staff_volunteers')

    active_assignments = Assignment.objects.filter(
        volunteer=volunteer, status=Assignment.STATUS_ACTIVE
    ).select_related('company')
    return render(request, 'core/staff_remove_volunteer_confirm.html', {
        'volunteer': volunteer,
        'active_assignments': active_assignments,
    })


# ---------------------------------------------------------------------------
# Resource library
# ---------------------------------------------------------------------------

@login_required
def resource_list(request):
    qs = Resource.objects.all() if request.user.is_staff else Resource.objects.filter(is_active=True)
    grouped = {}
    for res in qs:
        label = res.get_category_display()
        grouped.setdefault(label, []).append(res)
    return render(request, 'core/resource_list.html', {'grouped': grouped})


@staff_member_required
def resource_form(request, pk=None):
    resource = get_object_or_404(Resource, pk=pk) if pk else None
    if request.method == 'POST':
        form = ResourceForm(request.POST, instance=resource)
        if form.is_valid():
            form.save()
            messages.success(request, 'Resource saved.')
            return redirect('resource_list')
    else:
        form = ResourceForm(instance=resource)
    action_label = 'Edit Resource' if resource else 'Add Resource'
    return render(request, 'core/resource_form.html', {'form': form, 'resource': resource, 'action_label': action_label})


@staff_member_required
def resource_delete(request, pk):
    resource = get_object_or_404(Resource, pk=pk)
    if request.method == 'POST':
        resource.delete()
        messages.success(request, 'Resource deleted.')
    return redirect('resource_list')


# ---------------------------------------------------------------------------
# Visit data export
# ---------------------------------------------------------------------------

@staff_member_required
def staff_export_visits(request):
    form = VisitExportForm(request.GET or None)
    if request.GET and form.is_valid():
        qs = (
            VisitNote.objects
            .select_related('assignment__company', 'visited_by')
            .order_by('-visit_date')
        )
        if form.cleaned_data['date_from']:
            qs = qs.filter(visit_date__date__gte=form.cleaned_data['date_from'])
        if form.cleaned_data['date_to']:
            qs = qs.filter(visit_date__date__lte=form.cleaned_data['date_to'])
        if form.cleaned_data['industry']:
            qs = qs.filter(assignment__company__industry=form.cleaned_data['industry'])
        if form.cleaned_data['volunteer']:
            qs = qs.filter(visited_by=form.cleaned_data['volunteer'])

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="visit_export.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Visit Date', 'Company', 'Industry', 'City', 'State',
            'Volunteer', 'Contact Spoken To',
            'Employee Count', 'Hiring Status',
            'Jobs Added Last Year', 'Jobs Lost Last Year', 'Jobs Expected to Add',
            'Building Sq Ft', 'At Capacity',
            'Adding Sq Footage', 'New Building', 'Adding Equipment', 'CapEx Planned',
            'Expansion Notes',
            'Volunteer Helped', 'Volunteer Help Notes',
            'Business Lead Received',
            'Follow-up Needed', 'Follow-up Notes',
            'Visit Notes',
        ])
        for note in qs:
            company = note.assignment.company
            writer.writerow([
                note.visit_date.strftime('%Y-%m-%d'),
                company.name,
                company.industry,
                company.city,
                company.state,
                note.visited_by.get_full_name() or note.visited_by.username,
                note.contact_name,
                note.employee_count or '',
                note.get_hiring_status_display() if note.hiring_status else '',
                note.jobs_added_last_year or '',
                note.jobs_lost_last_year or '',
                note.jobs_added_expected or '',
                note.building_size_sqft or '',
                note.get_at_capacity_display() if note.at_capacity else '',
                'Yes' if note.expansion_adding_sq_footage else '',
                'Yes' if note.expansion_new_building else '',
                'Yes' if note.expansion_adding_equipment else '',
                'Yes' if note.expansion_capex_planned else '',
                note.expansion_notes,
                'Yes' if note.volunteer_helped else '',
                note.volunteer_helped_notes,
                'Yes' if note.received_business_lead else '',
                'Yes' if note.follow_up_needed else '',
                note.follow_up_notes,
                note.notes,
            ])
        return response

    columns = [
        'Visit Date', 'Company', 'Industry', 'City', 'State',
        'Volunteer', 'Contact Spoken To',
        'Employee Count', 'Hiring Status',
        'Jobs Added Last Year', 'Jobs Lost Last Year', 'Jobs Expected to Add',
        'Building Sq Ft', 'At Capacity',
        'Adding Sq Footage', 'New Building', 'Adding Equipment', 'CapEx Planned',
        'Expansion Notes',
        'Volunteer Helped', 'Volunteer Help Notes',
        'Business Lead Received',
        'Follow-up Needed', 'Follow-up Notes',
        'Visit Notes',
    ]
    return render(request, 'core/staff_export.html', {'form': form, 'columns': columns})


# ---------------------------------------------------------------------------
# Company browse & assignment requests
# ---------------------------------------------------------------------------

# Cap enforced at both request time and approval time to prevent race conditions
REQUEST_LIMIT = 3

@login_required
def company_browse(request):
    companies = (
        Company.objects.filter(
            status=Company.STATUS_UNASSIGNED,
            is_archived=False,
            is_browse_visible=True,
        )
        .annotate(pending_requests=Count(
            'assignment_requests',
            filter=Q(assignment_requests__status=AssignmentRequest.STATUS_PENDING),
        ))
        .order_by('industry', 'name')
    )

    # Filter by industry
    industry_filter = request.GET.get('industry', '')
    if industry_filter:
        companies = companies.filter(industry=industry_filter)

    industries = (
        Company.objects.filter(
            status=Company.STATUS_UNASSIGNED,
            is_archived=False,
            is_browse_visible=True,
        )
        .exclude(industry='').values_list('industry', flat=True)
        .distinct().order_by('industry')
    )

    # Current user's pending requests. Hidden requests remain cancellable so a
    # visibility change never traps one of the volunteer's request slots.
    my_pending_requests = list(
        AssignmentRequest.objects.filter(
            volunteer=request.user,
            status=AssignmentRequest.STATUS_PENDING,
        ).select_related('company')
    )
    my_request_ids = {item.company_id for item in my_pending_requests}
    hidden_pending_requests = [
        item for item in my_pending_requests
        if not item.company.is_browse_visible
    ]

    profile = getattr(request.user, 'profile', None)
    at_cap = (
        not getattr(profile, 'bbv_certified', False)
        and Assignment.objects.filter(volunteer=request.user, status=Assignment.STATUS_ACTIVE).exists()
    )

    context = {
        'companies':       companies,
        'industries':      industries,
        'industry_filter': industry_filter,
        'my_request_ids':  my_request_ids,
        'hidden_pending_requests': hidden_pending_requests,
        'pending_count':   len(my_request_ids),
        'request_limit':   REQUEST_LIMIT,
        'at_cap':          at_cap,
    }
    return render(request, 'core/company_browse.html', context)


@login_required
def toggle_assignment_request(request, pk):
    if request.method != 'POST':
        return redirect('company_browse')

    company = get_object_or_404(
        Company,
        pk=pk,
        status=Company.STATUS_UNASSIGNED,
        is_archived=False,
    )
    existing = AssignmentRequest.objects.filter(
        volunteer=request.user, company=company
    ).first()

    if existing and existing.status == AssignmentRequest.STATUS_PENDING:
        existing.delete()
        messages.success(request, f'Request for "{company.name}" cancelled.')
        return redirect('company_browse')

    if not company.is_browse_visible:
        get_object_or_404(Company, pk=company.pk, is_browse_visible=True)

    # Check cap
    pending_count = AssignmentRequest.objects.filter(
        volunteer=request.user, status=AssignmentRequest.STATUS_PENDING
    ).count()
    if pending_count >= REQUEST_LIMIT:
        messages.error(request, f'You can have at most {REQUEST_LIMIT} pending requests at a time.')
        return redirect('company_browse')

    # Check BBV cap
    profile = getattr(request.user, 'profile', None)
    if not getattr(profile, 'bbv_certified', False):
        if Assignment.objects.filter(volunteer=request.user, status=Assignment.STATUS_ACTIVE).exists():
            messages.error(request, 'You already have an active assignment. Complete it before requesting another company.')
            return redirect('company_browse')

    AssignmentRequest.objects.create(volunteer=request.user, company=company)
    messages.success(request, f'Request submitted for "{company.name}".')
    return redirect('company_browse')


# ---------------------------------------------------------------------------
# Staff — manage requests
# ---------------------------------------------------------------------------

@staff_member_required
def staff_requests(request):
    pending = (
        AssignmentRequest.objects
        .filter(status=AssignmentRequest.STATUS_PENDING)
        .select_related('volunteer', 'company')
        .order_by('company__name', 'created_at')
    )
    recent_actioned = (
        AssignmentRequest.objects
        .exclude(status=AssignmentRequest.STATUS_PENDING)
        .select_related('volunteer', 'company')
        .order_by('-created_at')[:20]
    )
    return render(request, 'core/staff_requests.html', {
        'pending':        pending,
        'recent_actioned': recent_actioned,
    })


@staff_member_required
def staff_approve_request(request, pk):
    if request.method != 'POST':
        return redirect('staff_requests')
    req = get_object_or_404(
        AssignmentRequest,
        pk=pk,
        status=AssignmentRequest.STATUS_PENDING,
        company__is_archived=False,
    )

    # Enforce BBV cap
    profile, _ = UserProfile.objects.get_or_create(user=req.volunteer)
    if not profile.bbv_certified:
        active_count = Assignment.objects.filter(
            volunteer=req.volunteer, status=Assignment.STATUS_ACTIVE
        ).count()
        if active_count >= 1:
            vol_name = req.volunteer.get_full_name() or req.volunteer.username
            messages.error(request, f'{vol_name} already has an active assignment and is not BBV certified.')
            return redirect('staff_requests')

    Assignment.objects.create(
        company=req.company,
        volunteer=req.volunteer,
        assigned_by=request.user,
    )
    req.company.status = Company.STATUS_ASSIGNED
    req.company.save(update_fields=['status'])

    req.status = AssignmentRequest.STATUS_APPROVED
    req.save(update_fields=['status'])

    # Deny all other pending requests for this company — once assigned there is nothing left to approve
    AssignmentRequest.objects.filter(
        company=req.company, status=AssignmentRequest.STATUS_PENDING
    ).update(status=AssignmentRequest.STATUS_DENIED)

    vol_name = req.volunteer.get_full_name() or req.volunteer.username
    messages.success(request, f'"{req.company.name}" assigned to {vol_name}.')
    return redirect('staff_requests')


@staff_member_required
def staff_deny_request(request, pk):
    if request.method != 'POST':
        return redirect('staff_requests')
    req = get_object_or_404(AssignmentRequest, pk=pk, status=AssignmentRequest.STATUS_PENDING)
    req.status = AssignmentRequest.STATUS_DENIED
    req.save(update_fields=['status'])
    vol_name = req.volunteer.get_full_name() or req.volunteer.username
    messages.success(request, f'Request from {vol_name} for "{req.company.name}" denied.')
    return redirect('staff_requests')


# ---------------------------------------------------------------------------
# Staff — notices
# ---------------------------------------------------------------------------

@staff_member_required
def staff_notices(request):
    notices = Notice.objects.select_related('created_by').order_by('-created_at')
    return render(request, 'core/staff_notices.html', {
        'notices': notices,
        'now':     timezone.now(),
    })


@staff_member_required
def staff_notice_form(request, pk=None):
    notice = get_object_or_404(Notice, pk=pk) if pk else None
    if request.method == 'POST':
        form = NoticeForm(request.POST, instance=notice)
        if form.is_valid():
            obj = form.save(commit=False)
            if not pk:
                obj.created_by = request.user
            obj.save()
            if not pk and obj.is_active and form.cleaned_data.get('email_volunteers'):
                try:
                    sent = notify_volunteers_new_notice(obj)
                except Exception:
                    messages.warning(request, 'Notice saved, but the volunteer email failed to send.')
                else:
                    if sent is None:
                        messages.warning(request, 'Notice saved. Email is not configured, so volunteers were not emailed.')
                    else:
                        messages.success(request, f'Notice saved and emailed to {sent} volunteer{"s" if sent != 1 else ""}.')
            else:
                messages.success(request, 'Notice saved.')
            return redirect('staff_notices')
    else:
        form = NoticeForm(instance=notice)
    return render(request, 'core/staff_notice_form.html', {'form': form, 'notice': notice})


@staff_member_required
def staff_notice_delete(request, pk):
    if request.method != 'POST':
        return redirect('staff_notices')
    notice = get_object_or_404(Notice, pk=pk)
    notice.delete()
    messages.success(request, 'Notice deleted.')
    return redirect('staff_notices')


@staff_member_required
def staff_guide(request):
    return render(request, 'core/staff_guide.html')


@staff_member_required
def staff_reopen_assignment(request, pk):
    if request.method != 'POST':
        return redirect('company_detail', pk=pk)
    with transaction.atomic():
        assignment = get_object_or_404(
            Assignment.objects.select_for_update().select_related('company', 'volunteer'),
            pk=pk,
        )
        if assignment.status != Assignment.STATUS_LOST:
            messages.error(request, "Only lost assignments can be reopened.")
            return redirect('company_detail', pk=pk)
        if Assignment.objects.filter(
            company=assignment.company,
            status=Assignment.STATUS_ACTIVE,
        ).exists():
            messages.error(request, "This company already has an active assignment.")
            return redirect('company_detail', pk=pk)

        # Start a fresh attempt cycle without erasing the prior assignment's
        # contact history. The lost assignment remains as an immutable record.
        reopened_assignment = Assignment.objects.create(
            company=assignment.company,
            volunteer=assignment.volunteer,
            assigned_by=request.user,
        )
        assignment.company.status = Company.STATUS_ASSIGNED
        assignment.company.save(update_fields=['status'])

    volunteer_name = assignment.volunteer.get_full_name() or assignment.volunteer.username
    messages.success(
        request,
        f'"{assignment.company.name}" has been reopened and assigned back to '
        f'{volunteer_name}. Previous contact attempts were preserved.',
    )
    return redirect('company_detail', pk=reopened_assignment.pk)


@staff_member_required
def staff_unassign_assignment(request, pk):
    assignment = get_object_or_404(
        Assignment.objects.select_related('company', 'volunteer'),
        pk=pk,
    )

    if request.method == 'POST':
        with transaction.atomic():
            assignment = get_object_or_404(
                Assignment.objects.select_for_update().select_related('company', 'volunteer'),
                pk=pk,
            )
            if assignment.status != Assignment.STATUS_ACTIVE:
                messages.error(request, 'Only active assignments can be unassigned.')
                return redirect('staff_company_detail', pk=assignment.company_id)

            company = Company.objects.select_for_update().get(pk=assignment.company_id)
            assignment.status = Assignment.STATUS_UNASSIGNED
            assignment.unassigned_at = timezone.now()
            assignment.unassigned_by = request.user
            assignment.save(update_fields=['status', 'unassigned_at', 'unassigned_by'])

            has_other_active_assignment = Assignment.objects.filter(
                company=company,
                status=Assignment.STATUS_ACTIVE,
            ).exclude(pk=assignment.pk).exists()
            if not has_other_active_assignment:
                company.status = Company.STATUS_UNASSIGNED
                company.save(update_fields=['status', 'updated_at'])

        assignee_name = assignment.volunteer.get_full_name() or assignment.volunteer.username
        messages.success(
            request,
            f'"{assignment.company.name}" was unassigned from {assignee_name}. '
            'The assignment history and notes were preserved.',
        )
        return redirect('staff_company_detail', pk=assignment.company_id)

    return render(request, 'core/staff_assignment_unassign_confirm.html', {
        'assignment': assignment,
        'company': assignment.company,
        'assignee_name': assignment.volunteer.get_full_name() or assignment.volunteer.username,
        'attempt_count': assignment.contact_attempts.count(),
        'visit_count': assignment.visit_notes.count(),
    })


@login_required
def volunteer_guide(request):
    return render(request, 'core/volunteer_guide.html')
