from django.urls import path
from . import views

urlpatterns = [
    # Landing page (public)
    path('about/', views.landing, name='landing'),

    # Auth
    path('register/', views.register_view, name='register'),
    path('logout/',   views.logout_view,   name='logout'),

    # Dashboard
    path('', views.dashboard, name='dashboard'),

    # Account
    path('account/', views.account, name='account'),

    # Staff portal
    path('staff/',             views.staff_dashboard,  name='staff_dashboard'),
    path('staff/volunteers/',  views.staff_volunteers, name='staff_volunteers'),
    path('staff/volunteers/<int:pk>/', views.staff_volunteer_detail, name='staff_volunteer_detail'),
    path('staff/volunteers/monthly/', views.staff_volunteer_monthly, name='staff_volunteer_monthly'),
    path('staff/leaderboard/monthly-export/', views.staff_leaderboard_monthly_export, name='staff_leaderboard_monthly_export'),
    path('staff/import/',                          views.staff_import_csv,         name='staff_import_csv'),
    path('staff/expansion-signals/',               views.staff_expansion_signals,   name='staff_expansion_signals'),
    path('staff/volunteers/<int:pk>/training/',    views.staff_mark_training,       name='staff_mark_training'),
    path('staff/volunteers/<int:pk>/bbv/',          views.staff_mark_bbv,            name='staff_mark_bbv'),
    path('staff/volunteers/<int:pk>/temp-password/', views.staff_set_temp_password,  name='staff_set_temp_password'),
    path('staff/volunteers/<int:pk>/remove/',        views.remove_volunteer,          name='staff_remove_volunteer'),
    path('staff/companies/',                         views.staff_companies,           name='staff_companies'),
    path('staff/companies/bulk-visibility/',         views.staff_companies_bulk_visibility, name='staff_companies_bulk_visibility'),
    path('staff/companies/hide-all-visible/',        views.staff_companies_hide_all_visible, name='staff_companies_hide_all_visible'),
    path('staff/companies/<int:pk>/',                views.staff_company_detail,      name='staff_company_detail'),
    path('staff/companies/<int:pk>/mark-visited/',   views.staff_company_mark_visited, name='staff_company_mark_visited'),
    path('staff/companies/<int:pk>/reopen-visit/',   views.staff_company_reopen_visit, name='staff_company_reopen_visit'),
    path('staff/companies/<int:pk>/archive/',        views.staff_company_archive,     name='staff_company_archive'),
    path('staff/companies/<int:pk>/restore/',        views.staff_company_restore,     name='staff_company_restore'),
    path('staff/add-company/', views.quick_add_company, name='staff_add_company'),
    path('staff/assign/',      views.quick_assign,      name='staff_assign'),
    path('staff/invite/',      views.quick_invite,      name='staff_invite'),
    path('staff/create-admin/', views.create_admin,          name='staff_create_admin'),
    path('staff/admins/<int:pk>/remove/', views.remove_admin, name='staff_remove_admin'),
    path('staff/export/',       views.staff_export_visits,   name='staff_export_visits'),
    path('staff/requests/',     views.staff_requests,        name='staff_requests'),
    path('staff/requests/<int:pk>/approve/', views.staff_approve_request, name='staff_approve_request'),
    path('staff/requests/<int:pk>/deny/',    views.staff_deny_request,    name='staff_deny_request'),
    path('staff/notices/',               views.staff_notices,       name='staff_notices'),
    path('staff/notices/new/',           views.staff_notice_form,   name='staff_notice_create'),
    path('staff/notices/<int:pk>/edit/', views.staff_notice_form,   name='staff_notice_edit'),
    path('staff/notices/<int:pk>/delete/', views.staff_notice_delete, name='staff_notice_delete'),
    path('staff/guide/',                   views.staff_guide,          name='staff_guide'),
    path('staff/assignments/<int:pk>/reopen/', views.staff_reopen_assignment, name='staff_reopen_assignment'),
    path('staff/assignments/<int:pk>/unassign/', views.staff_unassign_assignment, name='staff_unassign_assignment'),
    path('volunteer-guide/',               views.volunteer_guide,      name='volunteer_guide'),

    # Resources
    path('resources/',                   views.resource_list,   name='resource_list'),
    path('resources/new/',               views.resource_form,   name='resource_add'),
    path('resources/<int:pk>/edit/',     views.resource_form,   name='resource_edit'),
    path('resources/<int:pk>/delete/',   views.resource_delete, name='resource_delete'),

    # Companies
    path('companies/browse/',    views.company_browse,           name='company_browse'),
    path('companies/<int:pk>/request/', views.toggle_assignment_request, name='toggle_assignment_request'),
    path('companies/',                                        views.company_list,        name='company_list'),
    path('companies/<int:pk>/',                               views.company_detail,      name='company_detail'),
    path('companies/<int:pk>/contact/',                       views.log_contact_attempt, name='log_contact_attempt'),
    path('companies/<int:pk>/visit/',                         views.log_visit,           name='log_visit'),
    path('companies/<int:pk>/visit/<int:note_pk>/edit/',      views.edit_visit_note,     name='edit_visit_note'),

    # Badges
    path('badges/', views.badge_list, name='badge_list'),

    # Leaderboard
    path('leaderboard/', views.leaderboard, name='leaderboard'),

    # Messages
    path('messages/',              views.message_list,   name='message_list'),
    path('messages/new/',          views.message_create,  name='message_create'),
    path('messages/<int:pk>/',     views.message_detail,  name='message_detail'),
]
