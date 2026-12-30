from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .emails import notify_invite
from .models import Assignment, AssignmentRequest, Company, CompanyContact, ContactAttempt, Message, Notice, VisitNote
from .salesforce import sync_visit_to_salesforce


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    SECURE_SSL_REDIRECT=False,
)
class BrandingTests(TestCase):
    def test_password_reset_flow_uses_northern_nv_now_branding(self):
        User.objects.create_user(
            username='reset-user',
            email='reset@example.com',
            password='test-pass',
        )

        form_response = self.client.get(reverse('password_reset'))
        self.assertContains(form_response, 'northern-nv-now-primary.svg')
        self.assertContains(form_response, 'Reset Password – Northern NV Now')
        self.assertNotContains(form_response, 'edawn-logo.svg')

        response = self.client.post(reverse('password_reset'), {
            'email': 'reset@example.com',
        })

        self.assertRedirects(response, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            'Reset your Northern NV Now Business Builders Portal password',
        )
        self.assertIn(
            'Northern NV Now Business Builders Portal account',
            mail.outbox[0].body,
        )

    def test_invite_email_uses_northern_nv_now_branding(self):
        notify_invite('volunteer@example.com', 'https://portal.example.test/register/')

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            "You've been invited to Northern NV Now Business Builders",
        )
        self.assertIn('kim@northernnvnow.com', mail.outbox[0].body)
        self.assertNotIn('EDAWN', mail.outbox[0].body)


@override_settings(
    SF_CLIENT_ID='salesforce-client',
    SF_CLIENT_SECRET='salesforce-secret',
    SF_BUSINESS_BUILDERS_ACCOUNT_ID='001-business-builders',
    SF_BUSINESS_BUILDERS_OWNER_ID='005-business-builders-owner',
)
class SalesforceVisitSyncTests(TestCase):
    def setUp(self):
        self.volunteer = User.objects.create_user(
            username='visit-volunteer',
            first_name='Val',
            last_name='Volunteer',
        )
        self.company = Company.objects.create(
            name='Acme Manufacturing',
            industry='Manufacturing',
        )
        self.assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
        )

    def test_visit_case_uses_business_builders_account_and_snapshot_conventions(self):
        visit = VisitNote(
            assignment=self.assignment,
            visited_by=self.volunteer,
            notes='Discussed workforce needs.',
            contact_name='Alex Contact',
            employee_count=42,
            at_capacity='yes',
            expansion_new_building=True,
            follow_up_needed=True,
            follow_up_notes='Connect Alex with the expansion team.',
        )
        visit.visit_date = timezone.now()

        with (
            patch(
                'core.salesforce._get_access_token',
                return_value=('salesforce-token', 'https://salesforce.example.test'),
            ),
            patch('core.salesforce._create_case_stripping_fls_blocks') as create_case,
        ):
            sync_visit_to_salesforce(visit)

        case_url, token, payload = create_case.call_args.args
        self.assertEqual(
            case_url,
            'https://salesforce.example.test/services/data/v60.0/sobjects/Case/',
        )
        self.assertEqual(token, 'salesforce-token')
        self.assertEqual(payload['AccountId'], '001-business-builders')
        self.assertEqual(payload['OwnerId'], '005-business-builders-owner')
        self.assertEqual(payload['Company_In__c'], 'Acme Manufacturing')
        self.assertEqual(payload['Subject'], 'Business Builder Visit - Acme Manufacturing')
        self.assertEqual(payload['Status'], 'Open')
        self.assertEqual(payload['Priority'], 'Medium')
        self.assertEqual(payload['Business_Builders_Volunteer_Name__c'], 'Val Volunteer')
        self.assertEqual(payload['Company_Contact_Name__c'], 'Alex Contact')
        self.assertEqual(payload['Current_Number_of_Employees__c'], 42)
        self.assertTrue(payload['At_Capacity__c'])
        self.assertTrue(payload['Expanding__c'])
        self.assertTrue(payload['Looking_For_A_New_Location__c'])
        self.assertNotIn('SuppliedCompany', payload)

    def test_business_builders_account_link_cannot_be_stripped_on_retry(self):
        from .salesforce import _create_case_stripping_fls_blocks

        error = RuntimeError(
            'INVALID_FIELD_FOR_INSERT_UPDATE: '
            '[{"message":"blocked","errorCode":"INVALID_FIELD_FOR_INSERT_UPDATE",'
            '"fields":["AccountId"]}]'
        )
        with patch('core.salesforce._api_request', side_effect=error):
            with self.assertRaisesMessage(
                RuntimeError,
                'required Business Builders AccountId',
            ):
                _create_case_stripping_fls_blocks(
                    'https://salesforce.example.test/case',
                    'salesforce-token',
                    {'AccountId': '001-business-builders'},
                )


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_HOST_PASSWORD='',
    SECURE_SSL_REDIRECT=False,
    SF_CLIENT_ID='',
    SF_CLIENT_SECRET='',
    SF_LOGIN_URL='',
)
class CompanyManagementTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='company-admin',
            password='test-pass',
            is_staff=True,
            first_name='Casey',
        )
        self.volunteer = User.objects.create_user(
            username='company-volunteer',
            password='test-pass',
            first_name='Val',
        )
        self.company = Company.objects.create(
            name='Acme Manufacturing',
            industry='Manufacturing',
            city='Reno',
            notes='Call the operations director before visiting.',
            is_browse_visible=True,
        )

    def _company_payload(self, **overrides):
        payload = {
            'name': self.company.name,
            'status': self.company.status,
            'industry': self.company.industry,
            'address': self.company.address,
            'city': self.company.city,
            'state': self.company.state,
            'zip_code': self.company.zip_code,
            'phone': self.company.phone,
            'email': self.company.email,
            'website': self.company.website,
            'primary_contact_name': self.company.primary_contact_name,
            'primary_contact_title': self.company.primary_contact_title,
            'notes': self.company.notes,
            'imported_last_visit_date': (
                self.company.imported_last_visit_date.isoformat()
                if self.company.imported_last_visit_date else ''
            ),
            'is_browse_visible': 'on',
        }
        payload.update(overrides)
        return payload

    def test_company_management_is_staff_only(self):
        self.client.force_login(self.volunteer)

        response = self.client.get(reverse('staff_companies'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response.url)

    def test_staff_can_list_search_and_open_company_history(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        self.company.status = Company.STATUS_ASSIGNED
        self.company.save(update_fields=['status'])
        Company.objects.create(name='Different Company', city='Sparks')
        self.client.force_login(self.staff)

        list_response = self.client.get(reverse('staff_companies'), {'q': 'Acme'})
        detail_response = self.client.get(
            reverse('staff_company_detail', args=[self.company.pk]),
        )

        self.assertContains(list_response, 'Acme Manufacturing')
        self.assertNotContains(list_response, 'Different Company')
        self.assertContains(detail_response, 'Call the operations director before visiting.')
        self.assertContains(detail_response, 'Assignment History')
        self.assertContains(detail_response, self.volunteer.get_full_name())
        self.assertContains(detail_response, reverse('company_detail', args=[assignment.pk]))

    def test_staff_can_edit_company_details_and_notes(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(
                name='Acme Advanced Manufacturing',
                status=Company.STATUS_VISITED,
                notes='Updated internal context.',
            ),
        )

        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertEqual(self.company.name, 'Acme Advanced Manufacturing')
        self.assertEqual(self.company.status, Company.STATUS_VISITED)
        self.assertEqual(self.company.notes, 'Updated internal context.')

    def test_staff_can_mark_assigned_company_visited_without_report(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        self.company.status = Company.STATUS_ASSIGNED
        self.company.save(update_fields=['status'])
        pending_request = AssignmentRequest.objects.create(
            company=self.company,
            volunteer=User.objects.create_user(
                username='requesting-volunteer',
                password='test-pass',
            ),
        )
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_mark_visited', args=[self.company.pk]),
            {'reason': 'Visited by staff at a chamber event'},
        )

        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        assignment.refresh_from_db()
        pending_request.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_VISITED)
        self.assertEqual(assignment.status, Assignment.STATUS_COMPLETED)
        self.assertIsNotNone(assignment.completed_date)
        self.assertEqual(pending_request.status, AssignmentRequest.STATUS_DENIED)
        self.assertFalse(VisitNote.objects.filter(assignment=assignment).exists())

    def test_staff_can_mark_unassigned_company_visited_without_report(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_mark_visited', args=[self.company.pk]),
            {'reason': 'Visited by staff at a chamber event'},
        )

        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_VISITED)
        self.assertFalse(self.company.assignments.exists())
        self.assertFalse(VisitNote.objects.filter(assignment__company=self.company).exists())

    def test_mark_visited_requires_reason(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_mark_visited', args=[self.company.pk]), {'reason': '   '}, follow=True,
        )

        self.assertContains(response, 'Enter a reason before marking a company visited')
        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_UNASSIGNED)

    def test_mark_visited_saves_reason_and_admin_to_notes(self):
        self.client.force_login(self.staff)

        self.client.post(
            reverse('staff_company_mark_visited', args=[self.company.pk]),
            {'reason': 'Met them at the Sparks open house'},
        )

        self.company.refresh_from_db()
        self.assertTrue(self.company.notes.startswith('Call the operations director before visiting.'))
        self.assertIn(
            'Casey marked visited without a visit report: Met them at the Sparks open house',
            self.company.notes,
        )

    def _post_visit(self, **data):
        assignment = Assignment.objects.create(
            company=self.company, volunteer=self.volunteer, assigned_by=self.staff,
        )
        self.client.force_login(self.volunteer)
        payload = {
            'contact_name': 'Pat Lee',
            'notes': 'Met with Pat, the plant manager. They are hiring 10 machinists this spring.',
            'hiring_status': 'hiring',
            'contact-primary_contact_name': '',
            'visit_day': timezone.localdate().isoformat(),
        }
        payload.update(data)
        payload = {k: v for k, v in payload.items() if v is not None}
        response = self.client.post(reverse('log_visit', args=[assignment.pk]), payload)
        return assignment, response

    def test_visit_report_requires_contact_spoken_to(self):
        assignment, response = self._post_visit(contact_name='')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(VisitNote.objects.filter(assignment=assignment).exists())
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, Assignment.STATUS_ACTIVE)

    def test_visit_report_requires_fifty_character_notes(self):
        assignment, response = self._post_visit(notes='n/a')

        self.assertContains(response, 'at least 50 characters (3 entered)')
        self.assertFalse(VisitNote.objects.filter(assignment=assignment).exists())

    def test_complete_visit_report_marks_company_visited(self):
        assignment, response = self._post_visit()

        self.assertEqual(response.status_code, 302)
        assignment.refresh_from_db()
        self.company.refresh_from_db()
        self.assertEqual(assignment.status, Assignment.STATUS_COMPLETED)
        self.assertEqual(self.company.status, Company.STATUS_VISITED)

    def test_existing_short_visit_note_can_still_be_edited(self):
        assignment = Assignment.objects.create(
            company=self.company, volunteer=self.volunteer, assigned_by=self.staff,
        )
        note = VisitNote.objects.create(
            assignment=assignment, visited_by=self.volunteer, notes='Short', hiring_status='unknown',
        )
        self.client.force_login(self.volunteer)

        response = self.client.post(
            reverse('edit_visit_note', args=[assignment.pk, note.pk]),
            {'notes': 'Short note', 'hiring_status': 'stable'},
        )

        self.assertEqual(response.status_code, 302)
        note.refresh_from_db()
        self.assertEqual(note.hiring_status, 'stable')

    def test_visit_report_records_past_visit_date(self):
        visit_day = timezone.localdate() - timedelta(days=5)
        assignment, response = self._post_visit(visit_day=visit_day.isoformat())

        self.assertEqual(response.status_code, 302)
        note = VisitNote.objects.get(assignment=assignment)
        self.assertEqual(timezone.localtime(note.visit_date).date(), visit_day)
        assignment.refresh_from_db()
        self.assertEqual(timezone.localtime(assignment.completed_date).date(), visit_day)

    def test_visit_report_rejects_future_or_missing_date(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        assignment, response = self._post_visit(visit_day=tomorrow.isoformat())
        self.assertContains(response, "The visit date can&#x27;t be in the future.")
        self.assertFalse(VisitNote.objects.filter(assignment=assignment).exists())

        response = self.client.post(reverse('log_visit', args=[assignment.pk]), {
            'contact_name': 'Pat Lee',
            'notes': 'Met with Pat, the plant manager. They are hiring 10 machinists this spring.',
            'hiring_status': 'hiring',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(VisitNote.objects.filter(assignment=assignment).exists())

    def test_visit_form_defaults_to_today(self):
        assignment = Assignment.objects.create(
            company=self.company, volunteer=self.volunteer, assigned_by=self.staff,
        )
        self.client.force_login(self.volunteer)
        response = self.client.get(reverse('log_visit', args=[assignment.pk]))
        self.assertContains(response, 'Date of Visit')
        self.assertContains(response, f'value="{timezone.localdate().isoformat()}"')

    def test_editing_visit_can_correct_date_and_blank_keeps_it(self):
        assignment = Assignment.objects.create(
            company=self.company, volunteer=self.volunteer, assigned_by=self.staff,
        )
        note = VisitNote.objects.create(
            assignment=assignment, visited_by=self.volunteer, notes='Short', hiring_status='unknown',
        )
        self.client.force_login(self.volunteer)
        url = reverse('edit_visit_note', args=[assignment.pk, note.pk])
        corrected = timezone.localdate() - timedelta(days=10)

        self.client.post(url, {'notes': 'Short', 'hiring_status': 'stable', 'visit_day': corrected.isoformat()})
        note.refresh_from_db()
        self.assertEqual(timezone.localtime(note.visit_date).date(), corrected)

        self.client.post(url, {'notes': 'Short', 'hiring_status': 'stable', 'visit_day': ''})
        note.refresh_from_db()
        self.assertEqual(timezone.localtime(note.visit_date).date(), corrected)

    def test_leaderboard_excludes_admins(self):
        admin_assignment = Assignment.objects.create(
            company=self.company, volunteer=self.staff, assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED,
        )
        other = Company.objects.create(name='Volunteer Visit Co')
        Assignment.objects.create(
            company=other, volunteer=self.volunteer, assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED,
        )
        self.client.force_login(self.volunteer)

        response = self.client.get(reverse('leaderboard'))
        users = list(response.context['users'])
        self.assertIn(self.volunteer, users)
        self.assertNotIn(self.staff, users)
        self.assertNotIn(admin_assignment.volunteer, list(self.client.get(reverse('dashboard')).context['top_users']))

    def test_mark_visited_requires_staff_post_and_active_company(self):
        url = reverse('staff_company_mark_visited', args=[self.company.pk])
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 405)

        self.client.force_login(self.volunteer)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response.url)

        self.company.is_archived = True
        self.company.save(update_fields=['is_archived'])
        self.client.force_login(self.staff)
        response = self.client.post(url, {'reason': 'Test'})
        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_UNASSIGNED)

    def test_active_assignment_prevents_inconsistent_status_and_archiving(self):
        Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        self.company.status = Company.STATUS_ASSIGNED
        self.company.save(update_fields=['status'])
        self.client.force_login(self.staff)

        edit_response = self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(status=Company.STATUS_UNASSIGNED),
        )
        confirm_response = self.client.get(
            reverse('staff_company_archive', args=[self.company.pk]),
        )
        archive_response = self.client.post(
            reverse('staff_company_archive', args=[self.company.pk]),
        )

        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, 'status must remain Assigned')
        self.assertContains(confirm_response, 'This company cannot be removed yet.')
        self.assertRedirects(
            archive_response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_ASSIGNED)
        self.assertFalse(self.company.is_archived)

    def test_archiving_preserves_company_and_denies_pending_requests(self):
        request = AssignmentRequest.objects.create(
            company=self.company,
            volunteer=self.volunteer,
        )
        self.client.force_login(self.staff)

        confirm_response = self.client.get(
            reverse('staff_company_archive', args=[self.company.pk]),
        )
        response = self.client.post(
            reverse('staff_company_archive', args=[self.company.pk]),
        )

        self.assertContains(confirm_response, 'Remove and Archive')
        self.assertContains(confirm_response, 'pending request')
        self.assertRedirects(response, reverse('staff_companies'))
        self.company.refresh_from_db()
        request.refresh_from_db()
        self.assertTrue(self.company.is_archived)
        self.assertEqual(self.company.archived_by, self.staff)
        self.assertIsNotNone(self.company.archived_at)
        self.assertEqual(request.status, AssignmentRequest.STATUS_DENIED)
        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())

        active_list = self.client.get(reverse('staff_companies'))
        archived_list = self.client.get(reverse('staff_companies'), {'archive': 'archived'})
        self.assertNotContains(active_list, self.company.name)
        self.assertContains(archived_list, self.company.name)

        self.client.force_login(self.volunteer)
        browse_response = self.client.get(reverse('company_browse'))
        self.assertNotContains(browse_response, self.company.name)

    def test_staff_can_restore_archived_company(self):
        self.company.is_archived = True
        self.company.archived_by = self.staff
        self.company.save(update_fields=['is_archived', 'archived_by'])
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_restore', args=[self.company.pk]),
        )

        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_archived)
        self.assertIsNone(self.company.archived_at)
        self.assertIsNone(self.company.archived_by)

    def test_edit_page_shows_primary_contact_phone_and_email(self):
        self.company.contacts.create(
            name='Theresa Auld', phone='(775) 353-8338', email='theresa@example.com', is_primary=True,
        )
        self.company.sync_primary_contact()
        self.client.force_login(self.staff)

        response = self.client.get(reverse('staff_company_detail', args=[self.company.pk]))

        self.assertContains(response, 'Contact Phone')
        self.assertContains(response, 'name="primary_contact_phone" value="(775) 353-8338"')
        self.assertContains(response, 'name="primary_contact_email" value="theresa@example.com"')

    def test_staff_can_edit_primary_contact_phone_and_email(self):
        contact = self.company.contacts.create(name='Theresa Auld', phone='(775) 353-8338', is_primary=True)
        self.company.sync_primary_contact()
        self.company.refresh_from_db()
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(
                primary_contact_phone='(775) 555-0100',
                primary_contact_email='theresa@example.com',
            ),
        )

        self.assertRedirects(response, reverse('staff_company_detail', args=[self.company.pk]))
        contact.refresh_from_db()
        self.assertEqual(contact.phone, '(775) 555-0100')
        self.assertEqual(contact.email, 'theresa@example.com')

    def test_new_primary_contact_from_edit_page_keeps_phone_and_email(self):
        self.client.force_login(self.staff)

        self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(
                primary_contact_name='Pat Lee',
                primary_contact_phone='(775) 555-0101',
                primary_contact_email='pat@example.com',
            ),
        )

        contact = self.company.contacts.get(is_primary=True)
        self.assertEqual(
            (contact.name, contact.phone, contact.email),
            ('Pat Lee', '(775) 555-0101', 'pat@example.com'),
        )

    def test_contact_phone_without_name_is_rejected(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(primary_contact_phone='(775) 555-0102'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the contact name for this phone or email')
        self.assertFalse(self.company.contacts.exists())

    def _visited_assignment(self, notes='n/a'):
        assignment = Assignment.objects.create(
            company=self.company, volunteer=self.volunteer, assigned_by=self.staff,
        )
        VisitNote.objects.create(
            assignment=assignment, visited_by=self.volunteer, notes=notes, hiring_status='unknown',
        )
        self.company.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_VISITED)
        return assignment

    def test_staff_can_send_visited_company_back_to_volunteer(self):
        old_assignment = self._visited_assignment()
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_reopen_visit', args=[self.company.pk]), {'send_back': '1'},
        )

        self.assertRedirects(response, reverse('staff_company_detail', args=[self.company.pk]))
        self.company.refresh_from_db()
        old_assignment.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_ASSIGNED)
        self.assertEqual(old_assignment.status, Assignment.STATUS_UNASSIGNED)
        self.assertEqual(old_assignment.unassigned_by, self.staff)
        new_assignment = self.company.assignments.get(status=Assignment.STATUS_ACTIVE)
        self.assertEqual(new_assignment.volunteer, self.volunteer)
        self.assertEqual(VisitNote.objects.filter(assignment=old_assignment).count(), 1)

    def test_staff_can_return_visited_company_to_unassigned_pool(self):
        old_assignment = self._visited_assignment()
        self.client.force_login(self.staff)

        self.client.post(reverse('staff_company_reopen_visit', args=[self.company.pk]))

        self.company.refresh_from_db()
        old_assignment.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_UNASSIGNED)
        self.assertEqual(old_assignment.status, Assignment.STATUS_UNASSIGNED)
        self.assertFalse(self.company.assignments.filter(status=Assignment.STATUS_ACTIVE).exists())
        self.assertTrue(VisitNote.objects.filter(assignment=old_assignment).exists())

    def test_staff_can_reopen_company_marked_visited_without_assignment(self):
        self.company.status = Company.STATUS_VISITED
        self.company.save(update_fields=['status'])
        self.client.force_login(self.staff)

        page = self.client.get(reverse('staff_company_detail', args=[self.company.pk]))
        self.assertContains(page, 'Return to Unassigned')
        self.assertNotContains(page, 'Send Back to')
        self.client.post(reverse('staff_company_reopen_visit', args=[self.company.pk]))

        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_UNASSIGNED)

    def test_visited_company_page_shows_reopen_options(self):
        self._visited_assignment()
        self.client.force_login(self.staff)

        response = self.client.get(reverse('staff_company_detail', args=[self.company.pk]))

        self.assertContains(response, 'Send Back to Val')
        self.assertContains(response, 'Return to Unassigned')

    def test_volunteer_cannot_reopen_visit(self):
        self._visited_assignment()
        self.client.force_login(self.volunteer)

        self.client.post(reverse('staff_company_reopen_visit', args=[self.company.pk]), {'send_back': '1'})

        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_VISITED)

    def test_staff_can_control_individual_browse_visibility(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_company_detail', args=[self.company.pk]),
            self._company_payload(is_browse_visible=False),
        )

        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_browse_visible)

        self.client.force_login(self.volunteer)
        browse_response = self.client.get(reverse('company_browse'))
        self.assertNotContains(browse_response, self.company.name)
        request_response = self.client.post(
            reverse('toggle_assignment_request', args=[self.company.pk]),
        )
        self.assertEqual(request_response.status_code, 404)

    def test_new_manual_and_csv_companies_start_hidden(self):
        self.client.force_login(self.staff)

        manual_response = self.client.post(reverse('staff_add_company'), {
            'name': 'New Manual Company',
            'contacts-TOTAL_FORMS': '1',
            'contacts-INITIAL_FORMS': '0',
            'contacts-MIN_NUM_FORMS': '0',
            'contacts-MAX_NUM_FORMS': '20',
        })
        csv_response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name\nNew CSV Company\n',
                content_type='text/csv',
            ),
        })

        self.assertRedirects(manual_response, reverse('staff_add_company'))
        self.assertRedirects(csv_response, reverse('staff_import_csv'))
        self.assertFalse(
            Company.objects.get(name='New Manual Company').is_browse_visible,
        )
        self.assertFalse(
            Company.objects.get(name='New CSV Company').is_browse_visible,
        )

    def test_manual_add_accepts_multiple_company_contacts(self):
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_add_company'), {
            'name': 'Multi Contact Company',
            'contacts-TOTAL_FORMS': '2',
            'contacts-INITIAL_FORMS': '0',
            'contacts-MIN_NUM_FORMS': '0',
            'contacts-MAX_NUM_FORMS': '20',
            'contacts-0-name': 'Jordan Primary',
            'contacts-0-title': 'President',
            'contacts-0-email': 'jordan@example.com',
            'contacts-0-phone': '775-555-0101',
            'contacts-1-name': 'Alex Operations',
            'contacts-1-title': 'Operations Manager',
            'contacts-1-email': 'alex@example.com',
            'contacts-1-phone': '775-555-0102',
        })

        self.assertRedirects(response, reverse('staff_add_company'))
        company = Company.objects.get(name='Multi Contact Company')
        self.assertEqual(company.contacts.count(), 2)
        primary = company.contacts.get(is_primary=True)
        self.assertEqual(primary.name, 'Jordan Primary')
        self.assertEqual(company.primary_contact_name, 'Jordan Primary')

        assignment = Assignment.objects.create(
            company=company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        volunteer_response = self.client.get(
            reverse('company_detail', args=[assignment.pk]),
        )
        self.assertContains(volunteer_response, 'Jordan Primary')
        self.assertContains(volunteer_response, 'Alex Operations')

    def test_csv_import_accepts_numbered_company_contacts(self):
        self.client.force_login(self.staff)
        csv_content = (
            b'name,contact_1_name,contact_1_title,contact_1_email,contact_1_phone,'
            b'contact_2_name,contact_2_title,contact_2_email,contact_2_phone\n'
            b'CSV Contacts Co,Pat Primary,Owner,pat@example.com,775-555-0201,'
            b'Sam Sales,Sales Manager,sam@example.com,775-555-0202\n'
        )

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                csv_content,
                content_type='text/csv',
            ),
        })

        self.assertRedirects(response, reverse('staff_import_csv'))
        company = Company.objects.get(name='CSV Contacts Co')
        self.assertEqual(company.contacts.count(), 2)
        self.assertEqual(company.contacts.get(is_primary=True).name, 'Pat Primary')
        self.assertEqual(company.primary_contact_name, 'Pat Primary')
        self.assertTrue(
            CompanyContact.objects.filter(
                company=company,
                name='Sam Sales',
                email='sam@example.com',
            ).exists(),
        )

    def test_legacy_csv_contact_columns_create_structured_contact(self):
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name,contact_name,contact_title\nLegacy Contact Co,Taylor Owner,Owner\n',
                content_type='text/csv',
            ),
        })

        self.assertRedirects(response, reverse('staff_import_csv'))
        company = Company.objects.get(name='Legacy Contact Co')
        contact = company.contacts.get()
        self.assertEqual(contact.name, 'Taylor Owner')
        self.assertEqual(contact.title, 'Owner')
        self.assertTrue(contact.is_primary)

    def test_csv_overwrite_without_contact_columns_preserves_contacts(self):
        CompanyContact.objects.create(
            company=self.company,
            name='Existing Contact',
            is_primary=True,
        )
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                f'name,industry\n{self.company.name},Technology\n'.encode(),
                content_type='text/csv',
            ),
            'overwrite_existing': 'on',
        })

        self.assertRedirects(response, reverse('staff_import_csv'))
        self.assertTrue(
            self.company.contacts.filter(name='Existing Contact', is_primary=True).exists(),
        )

    def test_csv_import_accepts_last_visit_dates_and_updates_existing_company(self):
        self.client.force_login(self.staff)

        create_response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name,last_visit_date\nISO Company,2023-11-15\nUS Date Company,4/9/2022\n',
                content_type='text/csv',
            ),
        })
        update_response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                f'name,last_visit_date\n{self.company.name},2024-06-30\n'.encode(),
                content_type='text/csv',
            ),
            'overwrite_existing': 'on',
        })

        self.assertRedirects(create_response, reverse('staff_import_csv'))
        self.assertRedirects(update_response, reverse('staff_import_csv'))
        self.assertEqual(
            Company.objects.get(name='ISO Company').imported_last_visit_date,
            date(2023, 11, 15),
        )
        self.assertEqual(
            Company.objects.get(name='US Date Company').imported_last_visit_date,
            date(2022, 4, 9),
        )
        self.company.refresh_from_db()
        self.assertEqual(self.company.imported_last_visit_date, date(2024, 6, 30))

    def test_csv_import_skips_invalid_last_visit_date_without_stopping_import(self):
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                (
                    b'name,last_visit\n'
                    b'Invalid Date Company,not-a-date\n'
                    b'Valid Date Company,7/18/2023\n'
                ),
                content_type='text/csv',
            ),
        }, follow=True)

        self.assertContains(response, '1 created')
        self.assertContains(response, '1 skipped')
        self.assertFalse(Company.objects.filter(name='Invalid Date Company').exists())
        self.assertEqual(
            Company.objects.get(name='Valid Date Company').imported_last_visit_date,
            date(2023, 7, 18),
        )

    def _post_import_csv(self, content, **extra):
        self.client.force_login(self.staff)
        return self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile('companies.csv', content, content_type='text/csv'),
            **extra,
        }, follow=True)

    def test_csv_import_without_name_column_explains_header_problem(self):
        response = self._post_import_csv(
            b'Company Name,Street Address,Most Recent Visit Date\n'
            b'Header Problem Co,1 Main St,1/2/2025\n'
        )

        self.assertContains(response, 'this file has no &quot;name&quot; column')
        self.assertContains(response, '&quot;Company Name&quot; (rename to name)')
        self.assertContains(response, '&quot;Street Address&quot; (rename to address)')
        self.assertContains(response, '(rename to last_visit_date)')
        self.assertNotContains(response, 'Import complete')
        self.assertFalse(Company.objects.filter(name='Header Problem Co').exists())

    def test_csv_import_ignores_spaces_around_header_names(self):
        response = self._post_import_csv(
            b'name , industry,state,last visit\n'
            b'Trailing Space Co,Logistics/Distribution,NV ,4/17/2024\n'
        )

        self.assertContains(response, 'Import complete: 1 created')
        self.assertNotContains(response, 'not recognized')
        company = Company.objects.get(name='Trailing Space Co')
        self.assertEqual(company.industry, 'Logistics/Distribution')
        self.assertEqual(company.state, 'NV')
        self.assertEqual(company.imported_last_visit_date, date(2024, 4, 17))

    def test_csv_import_suggests_lowercase_for_miscased_headers(self):
        response = self._post_import_csv(b'Name\nMiscased Co\n')

        self.assertContains(response, '&quot;Name&quot; (rename to name)')

    def test_csv_import_lists_every_skipped_row_with_company_and_reason(self):
        response = self._post_import_csv(
            b'name,last_visit_date,contact_1_name,contact_1_email,contact_1_phone\n'
            b'Good Row Co,1/2/2025,Pat Lee,pat@example.com,\n'
            b'Bad Date Co,7/23/205,,,\n'
            b'No Contact Name Co,,,,775-555-0100\n'
            b'Bad Email Co,,Sam Ray,not-an-email,\n'
            b',,,,775-555-0199\n'
            b',,,,\n'
        )

        self.assertContains(response, 'Import complete: 1 created, 0 updated, 0 restored, 4 skipped.')
        self.assertContains(response, '4 rows skipped because of problems')
        self.assertContains(response, 'Row 3 (Bad Date Co): last visit date &quot;7/23/205&quot; is not a valid date')
        self.assertContains(response, 'Row 4 (No Contact Name Co): contact 1 has a title, email, or phone but no name')
        self.assertContains(response, 'Row 5 (Bad Email Co): contact 1 email &quot;not-an-email&quot; is not a valid email address')
        self.assertContains(response, 'Row 6: company name is blank')
        self.assertNotContains(response, 'Row 7')
        self.assertContains(response, '<li>', count=4)
        self.assertTrue(Company.objects.filter(name='Good Row Co').exists())

    def test_csv_import_explains_existing_companies_and_ignored_columns(self):
        response = self._post_import_csv(
            f'name,Primary Contact,favorite_color\n{self.company.name},Pat Lee,blue\n'.encode()
        )

        self.assertContains(response, '1 company was already in the portal and left unchanged')
        self.assertContains(response, 'Overwrite existing')
        self.assertContains(response, 'not recognized and were ignored')
        self.assertContains(response, '&quot;Primary Contact&quot; (rename to contact_1_name')
        self.assertContains(response, '&quot;favorite_color&quot;.')

    def test_csv_import_rejects_non_utf8_file_with_instructions(self):
        response = self._post_import_csv('name\nCafé Résumé\n'.encode('cp1252'))

        self.assertContains(response, 'could not be read as a UTF-8 CSV')
        self.assertFalse(Company.objects.filter(name__startswith='Caf').exists())

    def test_csv_import_with_headers_only_reports_no_rows(self):
        response = self._post_import_csv(b'name,industry\n')

        self.assertContains(response, 'has column headers but no company rows')

    def test_admin_csv_import_uses_same_error_messages(self):
        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_superuser'])
        self.client.force_login(self.staff)

        response = self.client.post(reverse('admin:company-import-csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv', b'Company Name\nAdmin Header Co\n', content_type='text/csv',
            ),
        })

        self.assertContains(response, 'this file has no &quot;name&quot; column')
        self.assertFalse(Company.objects.filter(name='Admin Header Co').exists())

    def test_staff_can_filter_by_effective_last_visit_year(self):
        self.company.imported_last_visit_date = date(2022, 5, 1)
        self.company.save(update_fields=['imported_last_visit_date'])
        imported_company = Company.objects.create(
            name='Imported 2023 Company',
            imported_last_visit_date=date(2023, 7, 4),
        )
        no_visit_company = Company.objects.create(name='No Visit Company')
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        visit = VisitNote.objects.create(
            assignment=assignment,
            visited_by=self.volunteer,
            notes='Portal visit after the imported historical date.',
        )
        VisitNote.objects.filter(pk=visit.pk).update(
            visit_date=timezone.make_aware(datetime(2024, 8, 12, 10, 0)),
        )
        self.client.force_login(self.staff)

        response_2024 = self.client.get(
            reverse('staff_companies'),
            {'last_visit_year': '2024'},
        )
        response_2023 = self.client.get(
            reverse('staff_companies'),
            {'last_visit_year': '2023'},
        )
        response_2022 = self.client.get(
            reverse('staff_companies'),
            {'last_visit_year': '2022'},
        )
        response_none = self.client.get(
            reverse('staff_companies'),
            {'last_visit_year': 'none'},
        )

        self.assertContains(response_2024, self.company.name)
        self.assertNotContains(response_2022, self.company.name)
        self.assertContains(response_2023, imported_company.name)
        self.assertContains(response_none, no_visit_company.name)
        self.assertNotContains(response_none, imported_company.name)

    def test_hidden_company_request_remains_cancellable(self):
        self.company.is_browse_visible = False
        self.company.save(update_fields=['is_browse_visible'])
        pending = AssignmentRequest.objects.create(
            company=self.company,
            volunteer=self.volunteer,
        )
        self.client.force_login(self.volunteer)

        browse_response = self.client.get(reverse('company_browse'))
        cancel_response = self.client.post(
            reverse('toggle_assignment_request', args=[self.company.pk]),
        )

        self.assertContains(browse_response, 'Hidden pending request')
        self.assertContains(browse_response, self.company.name)
        self.assertRedirects(cancel_response, reverse('company_browse'))
        self.assertFalse(AssignmentRequest.objects.filter(pk=pending.pk).exists())

    def test_staff_can_filter_and_bulk_update_browse_visibility(self):
        hidden_company = Company.objects.create(
            name='Hidden Company',
            is_browse_visible=False,
        )
        untouched_company = Company.objects.create(
            name='Untouched Company',
            is_browse_visible=True,
        )
        self.client.force_login(self.staff)

        visible_response = self.client.get(
            reverse('staff_companies'),
            {'visibility': 'visible'},
        )
        hidden_response = self.client.get(
            reverse('staff_companies'),
            {'visibility': 'hidden'},
        )
        bulk_response = self.client.post(
            reverse('staff_companies_bulk_visibility'),
            {
                'company_ids': [self.company.pk, hidden_company.pk],
                'visibility': 'hidden',
                'return_query': 'visibility=visible',
            },
        )

        self.assertContains(visible_response, self.company.name)
        self.assertNotContains(visible_response, hidden_company.name)
        self.assertContains(hidden_response, hidden_company.name)
        self.assertNotContains(hidden_response, self.company.name)
        self.assertRedirects(
            bulk_response,
            f"{reverse('staff_companies')}?visibility=visible",
        )
        self.company.refresh_from_db()
        hidden_company.refresh_from_db()
        untouched_company.refresh_from_db()
        self.assertFalse(self.company.is_browse_visible)
        self.assertFalse(hidden_company.is_browse_visible)
        self.assertTrue(untouched_company.is_browse_visible)

        self.client.force_login(self.volunteer)
        denied_response = self.client.post(
            reverse('staff_companies_bulk_visibility'),
            {
                'company_ids': [self.company.pk],
                'visibility': 'visible',
            },
        )
        self.assertEqual(denied_response.status_code, 302)
        self.assertIn('/admin/login/', denied_response.url)
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_browse_visible)

    def test_hide_all_visible_only_hides_companies_currently_in_browse(self):
        hidden_company = Company.objects.create(
            name='Already Hidden',
            is_browse_visible=False,
        )
        assigned_company = Company.objects.create(
            name='Assigned but Visibility On',
            status=Company.STATUS_ASSIGNED,
            is_browse_visible=True,
        )
        archived_company = Company.objects.create(
            name='Archived but Visibility On',
            is_archived=True,
            is_browse_visible=True,
        )
        self.client.force_login(self.staff)

        confirm_response = self.client.get(reverse('staff_companies_hide_all_visible'))
        response = self.client.post(reverse('staff_companies_hide_all_visible'))

        self.assertContains(confirm_response, 'Hide All 1')
        self.assertRedirects(response, reverse('staff_companies'))
        self.company.refresh_from_db()
        hidden_company.refresh_from_db()
        assigned_company.refresh_from_db()
        archived_company.refresh_from_db()
        self.assertFalse(self.company.is_browse_visible)
        self.assertFalse(hidden_company.is_browse_visible)
        self.assertTrue(assigned_company.is_browse_visible)
        self.assertTrue(archived_company.is_browse_visible)

    def test_csv_import_restores_archived_company_without_overwriting_details(self):
        self.company.is_archived = True
        self.company.archived_at = timezone.now()
        self.company.archived_by = self.staff
        self.company.save(update_fields=['is_archived', 'archived_at', 'archived_by'])
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name,industry\nAcme Manufacturing,Technology\n',
                content_type='text/csv',
            ),
        })

        self.assertRedirects(response, reverse('staff_import_csv'))
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_archived)
        self.assertIsNone(self.company.archived_at)
        self.assertIsNone(self.company.archived_by)
        self.assertEqual(self.company.industry, 'Manufacturing')

    def test_csv_import_restores_and_updates_archived_company_when_requested(self):
        self.company.is_archived = True
        self.company.archived_at = timezone.now()
        self.company.archived_by = self.staff
        self.company.save(update_fields=['is_archived', 'archived_at', 'archived_by'])
        self.client.force_login(self.staff)

        response = self.client.post(reverse('staff_import_csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name,industry\nAcme Manufacturing,Technology\n',
                content_type='text/csv',
            ),
            'overwrite_existing': 'on',
        })

        self.assertRedirects(response, reverse('staff_import_csv'))
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_archived)
        self.assertEqual(self.company.industry, 'Technology')

    def test_django_admin_csv_import_also_restores_archived_company(self):
        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_superuser'])
        self.company.is_archived = True
        self.company.archived_at = timezone.now()
        self.company.archived_by = self.staff
        self.company.save(update_fields=['is_archived', 'archived_at', 'archived_by'])
        self.client.force_login(self.staff)

        response = self.client.post(reverse('admin:company-import-csv'), {
            'csv_file': SimpleUploadedFile(
                'companies.csv',
                b'name\nAcme Manufacturing\n',
                content_type='text/csv',
            ),
        })

        self.assertRedirects(response, reverse('admin:core_company_changelist'))
        self.company.refresh_from_db()
        self.assertFalse(self.company.is_archived)
        self.assertIsNone(self.company.archived_at)
        self.assertIsNone(self.company.archived_by)

    def test_staff_can_unassign_company_without_deleting_history(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        self.company.status = Company.STATUS_ASSIGNED
        self.company.save(update_fields=['status'])
        attempt = ContactAttempt.objects.create(
            assignment=assignment,
            attempted_by=self.volunteer,
            method='phone',
            notes='Left a voicemail.',
        )
        self.client.force_login(self.staff)

        confirm_response = self.client.get(
            reverse('staff_unassign_assignment', args=[assignment.pk]),
        )
        response = self.client.post(
            reverse('staff_unassign_assignment', args=[assignment.pk]),
        )

        self.assertContains(confirm_response, 'Unassign Acme Manufacturing?')
        self.assertContains(confirm_response, 'Nothing will be deleted.')
        self.assertRedirects(
            response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        assignment.refresh_from_db()
        self.company.refresh_from_db()
        self.assertEqual(assignment.status, Assignment.STATUS_UNASSIGNED)
        self.assertEqual(assignment.unassigned_by, self.staff)
        self.assertIsNotNone(assignment.unassigned_at)
        self.assertEqual(self.company.status, Company.STATUS_UNASSIGNED)
        self.assertTrue(ContactAttempt.objects.filter(pk=attempt.pk).exists())

        self.client.force_login(self.volunteer)
        active_list = self.client.get(reverse('company_list'))
        browse_list = self.client.get(reverse('company_browse'))
        history_detail = self.client.get(reverse('company_detail', args=[assignment.pk]))
        self.assertNotContains(active_list, self.company.name)
        self.assertContains(browse_list, self.company.name)
        self.assertContains(history_detail, 'Assignment Ended')

    def test_staff_can_assign_company_to_an_admin_without_volunteer_cap(self):
        assignee = User.objects.create_user(
            username='assigned-admin',
            password='test-pass',
            is_staff=True,
            first_name='Alex',
        )
        assignee.profile.bbv_certified = False
        assignee.profile.save(update_fields=['bbv_certified'])
        other_company = Company.objects.create(name='Already Assigned Company')
        Assignment.objects.create(
            company=other_company,
            volunteer=assignee,
            assigned_by=self.staff,
        )
        other_company.status = Company.STATUS_ASSIGNED
        other_company.save(update_fields=['status'])
        self.client.force_login(self.staff)

        form_response = self.client.get(reverse('staff_assign'))
        response = self.client.post(reverse('staff_assign'), {
            'company': self.company.pk,
            'volunteer': assignee.pk,
        })

        self.assertContains(form_response, 'Alex (Admin)')
        self.assertRedirects(response, reverse('staff_assign'))
        assignment = Assignment.objects.get(company=self.company)
        self.assertEqual(assignment.volunteer, assignee)
        self.assertEqual(assignment.status, Assignment.STATUS_ACTIVE)
        self.company.refresh_from_db()
        self.assertEqual(self.company.status, Company.STATUS_ASSIGNED)
        company_list = self.client.get(reverse('company_list'))
        self.assertContains(company_list, 'Acme Manufacturing')
        self.assertContains(company_list, 'Alex (Admin)')

    def test_only_staff_can_unassign_and_only_when_assignment_is_active(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED,
        )
        self.company.status = Company.STATUS_VISITED
        self.company.save(update_fields=['status'])

        self.client.force_login(self.volunteer)
        denied_response = self.client.post(
            reverse('staff_unassign_assignment', args=[assignment.pk]),
        )
        self.assertEqual(denied_response.status_code, 302)
        self.assertIn('/admin/login/', denied_response.url)

        self.client.force_login(self.staff)
        inactive_response = self.client.post(
            reverse('staff_unassign_assignment', args=[assignment.pk]),
        )
        self.assertRedirects(
            inactive_response,
            reverse('staff_company_detail', args=[self.company.pk]),
        )
        assignment.refresh_from_db()
        self.company.refresh_from_db()
        self.assertEqual(assignment.status, Assignment.STATUS_COMPLETED)
        self.assertEqual(self.company.status, Company.STATUS_VISITED)

    def test_reopening_lost_assignment_preserves_contact_attempt_history(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        for number in range(1, 4):
            ContactAttempt.objects.create(
                assignment=assignment,
                attempted_by=self.volunteer,
                method='phone',
                notes=f'Historical contact note {number}.',
            )
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, Assignment.STATUS_LOST)
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('staff_reopen_assignment', args=[assignment.pk]),
        )

        assignment.refresh_from_db()
        reopened_assignment = Assignment.objects.get(
            company=self.company,
            status=Assignment.STATUS_ACTIVE,
        )
        self.assertRedirects(
            response,
            reverse('company_detail', args=[reopened_assignment.pk]),
        )
        self.assertEqual(assignment.status, Assignment.STATUS_LOST)
        self.assertEqual(assignment.contact_attempts.count(), 3)
        self.assertContains(
            self.client.get(reverse('company_detail', args=[reopened_assignment.pk])),
            'Historical contact note 1.',
        )

        ContactAttempt.objects.create(
            assignment=reopened_assignment,
            attempted_by=self.volunteer,
            method='email',
            notes='First attempt in the new cycle.',
        )
        reopened_assignment.refresh_from_db()
        self.assertEqual(reopened_assignment.status, Assignment.STATUS_ACTIVE)
        self.assertEqual(reopened_assignment.contact_attempts.count(), 1)

    def test_django_admin_cannot_delete_history_owners(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_superuser'])
        self.client.force_login(self.staff)

        user_delete = self.client.get(
            reverse('admin:auth_user_delete', args=[self.volunteer.pk]),
        )
        company_delete = self.client.get(
            reverse('admin:core_company_delete', args=[self.company.pk]),
        )
        assignment_delete = self.client.get(
            reverse('admin:core_assignment_delete', args=[assignment.pk]),
        )

        self.assertEqual(user_delete.status_code, 403)
        self.assertEqual(company_delete.status_code, 403)
        self.assertEqual(assignment_delete.status_code, 403)

    def test_staff_can_click_a_volunteer_and_see_visit_totals(self):
        self.volunteer.last_login = timezone.now() - timedelta(days=2)
        self.volunteer.save(update_fields=['last_login'])
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED,
            completed_date=timezone.now(),
        )
        VisitNote.objects.create(
            assignment=assignment,
            visited_by=self.volunteer,
            notes='Completed a workforce visit.',
        )
        self.client.force_login(self.staff)

        roster_response = self.client.get(reverse('staff_volunteers'))
        detail_response = self.client.get(
            reverse('staff_volunteer_detail', args=[self.volunteer.pk]),
        )

        self.assertContains(
            roster_response,
            reverse('staff_volunteer_detail', args=[self.volunteer.pk]),
        )
        self.assertEqual(detail_response.context['visit_count'], 1)
        self.assertEqual(detail_response.context['visit_report_count'], 1)
        self.assertContains(detail_response, 'Visit Completed')
        self.assertContains(detail_response, 'Visit Report')
        self.assertContains(detail_response, 'Acme Manufacturing')
        self.assertContains(detail_response, 'Last login:')
        self.assertNotContains(detail_response, 'Never signed in')

        self.volunteer.last_login = None
        self.volunteer.save(update_fields=['last_login'])
        never_signed_in_response = self.client.get(
            reverse('staff_volunteer_detail', args=[self.volunteer.pk]),
        )
        self.assertContains(never_signed_in_response, 'Never signed in')

        self.client.force_login(self.volunteer)
        denied_response = self.client.get(
            reverse('staff_volunteer_detail', args=[self.volunteer.pk]),
        )
        self.assertEqual(denied_response.status_code, 302)
        self.assertIn('/admin/login/', denied_response.url)

    def test_reassigned_company_notes_are_visible_to_staff_and_new_volunteer(self):
        old_assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        ContactAttempt.objects.create(
            assignment=old_assignment,
            attempted_by=self.volunteer,
            method='phone',
            notes='Prior volunteer left a detailed voicemail.',
        )
        self.client.force_login(self.staff)
        self.client.post(reverse('staff_unassign_assignment', args=[old_assignment.pk]))

        new_volunteer = User.objects.create_user(
            username='new-volunteer',
            password='test-pass',
            first_name='New',
            last_name='Volunteer',
        )
        new_assignment = Assignment.objects.create(
            company=self.company,
            volunteer=new_volunteer,
            assigned_by=self.staff,
        )
        self.company.status = Company.STATUS_ASSIGNED
        self.company.save(update_fields=['status'])
        ContactAttempt.objects.create(
            assignment=new_assignment,
            attempted_by=new_volunteer,
            method='email',
            notes='New volunteer sent an introduction.',
        )

        staff_response = self.client.get(
            reverse('company_detail', args=[new_assignment.pk]),
        )
        self.assertContains(staff_response, 'Prior volunteer left a detailed voicemail.')

        self.client.force_login(new_volunteer)
        new_volunteer_response = self.client.get(
            reverse('company_detail', args=[new_assignment.pk]),
        )
        self.assertContains(new_volunteer_response, 'Prior volunteer left a detailed voicemail.')
        self.assertContains(new_volunteer_response, 'New volunteer sent an introduction.')
        self.assertContains(new_volunteer_response, '1 / 3')

        self.client.force_login(self.volunteer)
        former_volunteer_response = self.client.get(
            reverse('company_detail', args=[old_assignment.pk]),
        )
        self.assertContains(former_volunteer_response, 'Prior volunteer left a detailed voicemail.')
        self.assertNotContains(former_volunteer_response, 'New volunteer sent an introduction.')

    def test_removed_volunteer_remains_available_on_export_page(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED,
            completed_date=timezone.now(),
        )
        VisitNote.objects.create(
            assignment=assignment,
            visited_by=self.volunteer,
            notes='Visit by a volunteer who was later removed.',
        )
        self.volunteer.is_active = False
        self.volunteer.save(update_fields=['is_active'])
        self.client.force_login(self.staff)

        page_response = self.client.get(reverse('staff_export_visits'))
        export_response = self.client.get(reverse('staff_export_visits'), {
            'volunteer': self.volunteer.pk,
        })

        self.assertContains(page_response, self.volunteer.username)
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(export_response['Content-Type'], 'text/csv')
        self.assertContains(export_response, 'Visit by a volunteer who was later removed.')

    def test_removed_volunteer_contact_attempt_notes_remain_visible_to_staff(self):
        assignment = Assignment.objects.create(
            company=self.company,
            volunteer=self.volunteer,
            assigned_by=self.staff,
        )
        ContactAttempt.objects.create(
            assignment=assignment,
            attempted_by=self.volunteer,
            method='phone',
            notes='Spoke with Pat about scheduling a November visit.',
        )
        self.client.force_login(self.staff)

        remove_response = self.client.post(
            reverse('staff_remove_volunteer', args=[self.volunteer.pk]),
        )
        profile_response = self.client.get(
            reverse('staff_volunteer_detail', args=[self.volunteer.pk]),
        )
        company_response = self.client.get(
            reverse('staff_company_detail', args=[self.company.pk]),
        )

        self.assertRedirects(remove_response, reverse('staff_volunteers'))
        self.volunteer.refresh_from_db()
        self.assertFalse(self.volunteer.is_active)
        self.assertContains(profile_response, 'Contact Attempt History')
        self.assertContains(
            profile_response,
            'Spoke with Pat about scheduling a November visit.',
        )
        self.assertContains(
            company_response,
            'Spoke with Pat about scheduling a November visit.',
        )
        self.assertContains(company_response, self.volunteer.get_full_name())


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_HOST_PASSWORD='test-resend-key',
    SECURE_SSL_REDIRECT=False,
    SITE_URL='https://portal.example.test',
)
class MessageNotificationTests(TestCase):
    def test_volunteer_private_message_emails_all_active_staff(self):
        volunteer = User.objects.create_user(
            username='volunteer',
            email='volunteer@example.com',
            password='test-pass',
            first_name='Val',
        )
        staff = User.objects.create_user(
            username='staff',
            email='staff@example.com',
            password='test-pass',
            is_staff=True,
        )
        second_staff = User.objects.create_user(
            username='second-staff',
            email='second-staff@example.com',
            password='test-pass',
            is_staff=True,
        )
        User.objects.create_user(
            username='inactive-staff',
            email='inactive-staff@example.com',
            password='test-pass',
            is_staff=True,
            is_active=False,
        )

        self.client.force_login(volunteer)
        response = self.client.post(reverse('message_create'), {
            'subject': 'Need help',
            'body': 'Can an admin take a look?',
            'is_private': 'on',
        })

        self.assertRedirects(response, reverse('message_detail', args=[Message.objects.get().pk]))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {staff.email, second_staff.email})
        self.assertIn('New portal message from Val', mail.outbox[0].subject)
        self.assertIn('https://portal.example.test/messages/', mail.outbox[0].body)

    def test_staff_direct_message_emails_volunteer_recipient(self):
        staff = User.objects.create_user(
            username='staff',
            email='staff@example.com',
            password='test-pass',
            is_staff=True,
            first_name='Kim',
        )
        volunteer = User.objects.create_user(
            username='volunteer',
            email='volunteer@example.com',
            password='test-pass',
            first_name='Val',
        )

        self.client.force_login(staff)
        response = self.client.post(reverse('message_create'), {
            'subject': 'Schedule check-in',
            'body': 'Please log in when you can.',
            'recipient_group': 'specific_volunteer',
            'recipient_user': str(volunteer.pk),
        })

        self.assertRedirects(response, reverse('message_list'))
        msg = Message.objects.get()
        self.assertEqual(msg.recipient, volunteer)
        self.assertTrue(msg.is_private)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [volunteer.email])
        self.assertEqual(mail.outbox[0].subject, 'New message in the Business Builders portal')
        self.assertIn('Kim sent you a direct message', mail.outbox[0].body)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_HOST_PASSWORD='test-resend-key',
    SECURE_SSL_REDIRECT=False,
    SITE_URL='https://portal.example.test',
)
class NoticeEmailTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='staff', email='staff@example.com', password='test-pass', is_staff=True,
        )
        self.volunteer = User.objects.create_user(
            username='val', email='val@example.com', password='test-pass',
        )
        self.second_volunteer = User.objects.create_user(
            username='sam', email='sam@example.com', password='test-pass',
        )
        User.objects.create_user(
            username='removed', email='removed@example.com', password='test-pass', is_active=False,
        )
        User.objects.create_user(username='no-email', email='', password='test-pass')
        self.client.force_login(self.staff)

    def _notice_data(self, **overrides):
        data = {
            'title': 'Volunteer Appreciation Night',
            'body': 'Join us June 15 at the Sparks office.\nFood provided.',
            'link_url': 'https://example.com/rsvp',
            'link_text': 'RSVP here',
            'is_active': 'on',
            'expires_at': (timezone.now() + timedelta(days=7)).strftime('%Y-%m-%dT%H:%M'),
            'email_volunteers': 'on',
        }
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def test_new_notice_emails_active_volunteers_with_body(self):
        response = self.client.post(reverse('staff_notice_create'), self._notice_data(), follow=True)

        self.assertRedirects(response, reverse('staff_notices'))
        self.assertContains(response, 'Notice saved and emailed to 2 volunteers.')
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(set(email.bcc), {'val@example.com', 'sam@example.com'})
        self.assertNotIn('staff@example.com', email.recipients())
        self.assertEqual(email.subject, 'Portal update: Volunteer Appreciation Night')
        self.assertIn("There's a new update on the Business Builders portal.", email.body)
        self.assertIn('Join us June 15 at the Sparks office.\nFood provided.', email.body)
        self.assertIn('RSVP here: https://example.com/rsvp', email.body)
        self.assertIn('https://portal.example.test/', email.body)

    def test_large_roster_is_batched(self):
        for i in range(60):
            User.objects.create_user(username=f'vol{i}', email=f'vol{i}@example.com', password='test-pass')

        self.client.post(reverse('staff_notice_create'), self._notice_data())

        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual([len(m.bcc) for m in mail.outbox], [50, 12])

    def test_unchecked_or_inactive_notice_sends_no_email(self):
        self.client.post(reverse('staff_notice_create'), self._notice_data(email_volunteers=None))
        self.client.post(reverse('staff_notice_create'), self._notice_data(is_active=None))

        self.assertEqual(Notice.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 0)

    def test_editing_notice_does_not_resend(self):
        self.client.post(reverse('staff_notice_create'), self._notice_data())
        notice = Notice.objects.get()
        mail.outbox.clear()

        self.client.post(reverse('staff_notice_edit', args=[notice.pk]), self._notice_data(title='Updated'))

        notice.refresh_from_db()
        self.assertEqual(notice.title, 'Updated')
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EMAIL_HOST_PASSWORD='')
    def test_unconfigured_email_warns_staff(self):
        response = self.client.post(reverse('staff_notice_create'), self._notice_data(), follow=True)

        self.assertContains(response, 'Email is not configured, so volunteers were not emailed.')
        self.assertEqual(Notice.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_email_checkbox_only_on_new_notice_form(self):
        response = self.client.get(reverse('staff_notice_create'))
        self.assertContains(response, 'Email this notice to all volunteers')

        notice = Notice.objects.create(
            title='Existing', expires_at=timezone.now() + timedelta(days=1), created_by=self.staff,
        )
        response = self.client.get(reverse('staff_notice_edit', args=[notice.pk]))
        self.assertNotContains(response, 'Email this notice to all volunteers')


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    SECURE_SSL_REDIRECT=False,
)
class StaffReportingTests(TestCase):
    """Monthly reports, per-volunteer status views and overdue drill-down."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='report-admin', password='test-pass', is_staff=True, first_name='Kim',
        )
        self.alice = User.objects.create_user(
            username='alice', password='test-pass', first_name='Alice', last_name='Able',
        )
        self.bob = User.objects.create_user(
            username='bob', password='test-pass', first_name='Bob', last_name='Baker',
        )
        self.idle = User.objects.create_user(
            username='idle', password='test-pass', first_name='Ida', last_name='Idle',
        )
        today = timezone.localdate()
        self.this_month = date(today.year, today.month, 1)
        last = self.this_month - timedelta(days=1)
        self.last_month = date(last.year, last.month, 1)

    def _aware(self, day, hour=12):
        return timezone.make_aware(datetime(day.year, day.month, day.day, hour))

    def _completed(self, volunteer, name, visit_day, with_report=True):
        company = Company.objects.create(name=name, city='Reno', industry='Logistics',
                                         status=Company.STATUS_VISITED)
        assignment = Assignment.objects.create(
            company=company, volunteer=volunteer, assigned_by=self.staff,
            status=Assignment.STATUS_COMPLETED, completed_date=self._aware(visit_day),
        )
        if with_report:
            VisitNote.objects.create(
                assignment=assignment, visited_by=volunteer,
                visit_date=self._aware(visit_day), notes='Visit notes ' * 10,
            )
        return assignment

    def _active(self, volunteer, name, days_ago):
        company = Company.objects.create(name=name, status=Company.STATUS_ASSIGNED)
        assignment = Assignment.objects.create(company=company, volunteer=volunteer,
                                               assigned_by=self.staff)
        Assignment.objects.filter(pk=assignment.pk).update(
            assigned_date=timezone.now() - timedelta(days=days_ago),
        )
        return assignment

    def test_volunteer_monthly_report_counts_by_visit_month_and_exports(self):
        self._completed(self.alice, 'Alpha Co', self.this_month)
        self._completed(self.alice, 'Beta Co', self.last_month)
        self._completed(self.alice, 'Gamma Co', self.last_month + timedelta(days=1))
        self._completed(self.bob, 'Delta Co', self.this_month, with_report=False)
        # A staff member's visit is not part of the volunteer report.
        self._completed(self.staff, 'Staff Co', self.this_month)
        self.client.force_login(self.staff)

        response = self.client.get(reverse('staff_volunteer_monthly'))
        self.assertEqual(response.status_code, 200)
        rows = {row['volunteer'].username: row for row in response.context['rows']}
        self.assertEqual(rows['alice']['counts'][-1], 1)
        self.assertEqual(rows['alice']['counts'][-2], 2)
        self.assertEqual(rows['alice']['total'], 3)
        self.assertEqual(rows['bob']['counts'][-1], 1)
        self.assertEqual(rows['idle']['total'], 0)
        self.assertNotIn('report-admin', rows)
        self.assertEqual(response.context['grand_total'], 4)
        self.assertEqual(len(response.context['months']), 12)

        export = self.client.get(reverse('staff_volunteer_monthly'), {'export': 'csv'})
        self.assertEqual(export['Content-Type'], 'text/csv')
        body = export.content.decode()
        self.assertIn('Alice Able,', body)
        self.assertIn(self.this_month.strftime('%b %Y'), body)
        self.assertTrue(body.strip().splitlines()[-1].startswith('Total,'))
        self.assertTrue(body.strip().splitlines()[-1].endswith(',4'))

    def test_monthly_report_uses_corrected_visit_date(self):
        assignment = self._completed(self.alice, 'Moved Co', self.this_month)
        note = assignment.visit_notes.get()
        note.visit_date = self._aware(self.last_month)
        note.save()
        self.client.force_login(self.staff)

        rows = {
            row['volunteer'].username: row
            for row in self.client.get(reverse('staff_volunteer_monthly')).context['rows']
        }
        self.assertEqual(rows['alice']['counts'][-1], 0)
        self.assertEqual(rows['alice']['counts'][-2], 1)

    def test_monthly_report_year_period(self):
        self._completed(self.alice, 'Alpha Co', self.this_month)
        self.client.force_login(self.staff)
        response = self.client.get(reverse('staff_volunteer_monthly'),
                                   {'period': str(self.this_month.year)})
        months = response.context['months']
        self.assertEqual(months[0], date(self.this_month.year, 1, 1))
        self.assertEqual(months[-1], self.this_month)
        # Unknown periods fall back to the last 12 months.
        fallback = self.client.get(reverse('staff_volunteer_monthly'), {'period': '1999'})
        self.assertEqual(fallback.context['period'], '12')

    def test_monthly_reports_are_staff_only(self):
        self.client.force_login(self.alice)
        for url in (reverse('staff_volunteer_monthly'),
                    reverse('staff_leaderboard_monthly_export')):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/admin/login/', response['Location'])

    def test_leaderboard_monthly_summary_and_staff_export(self):
        self._completed(self.alice, 'Alpha Co', self.this_month)
        self._completed(self.alice, 'Beta Co', self.this_month)
        self._completed(self.bob, 'Delta Co', self.this_month)
        self._completed(self.bob, 'Echo Co', self.last_month)
        self._completed(self.staff, 'Staff Co', self.this_month)

        self.client.force_login(self.alice)
        response = self.client.get(reverse('leaderboard'))
        current = response.context['monthly'][0]
        self.assertEqual(current['month'], self.this_month)
        self.assertEqual(current['total'], 3)
        self.assertEqual(current['volunteer_count'], 2)
        self.assertEqual(current['top_volunteers'], ['Alice Able'])
        self.assertEqual(response.context['monthly'][1]['total'], 1)
        self.assertEqual(response.context['monthly_total'], 4)
        self.assertContains(response, 'Companies Visited by Month')
        # Volunteers see the counts, not the export or the company list.
        self.assertNotContains(response, reverse('staff_leaderboard_monthly_export'))
        self.assertNotContains(response, 'Alpha Co')

        self.client.force_login(self.staff)
        staff_view = self.client.get(reverse('leaderboard'))
        self.assertContains(staff_view, reverse('staff_leaderboard_monthly_export'))
        self.assertContains(staff_view, 'Alpha Co')
        self.assertNotContains(staff_view, 'Staff Co')

        export = self.client.get(reverse('staff_leaderboard_monthly_export'))
        body = export.content.decode()
        self.assertEqual(export['Content-Type'], 'text/csv')
        self.assertIn(f'{self.this_month.strftime("%b %Y")},3,2,Alice Able', body)
        self.assertIn('Total,4', body)
        self.assertIn('Echo Co', body)
        self.assertNotIn('Staff Co', body)

    def test_volunteer_detail_filters_companies_by_status(self):
        self._completed(self.alice, 'Done Co', self.this_month)
        self._active(self.alice, 'Working Co', 5)
        lost = self._active(self.alice, 'Gone Co', 20)
        Assignment.objects.filter(pk=lost.pk).update(status=Assignment.STATUS_LOST)
        self.client.force_login(self.staff)
        url = reverse('staff_volunteer_detail', args=[self.alice.pk])

        expected = {
            'all': {'Done Co', 'Working Co', 'Gone Co'},
            'active': {'Working Co'},
            'completed': {'Done Co'},
            'lost': {'Gone Co'},
            'bogus': {'Done Co', 'Working Co', 'Gone Co'},
        }
        for status, names in expected.items():
            response = self.client.get(url, {'status': status})
            shown = {a.company.name for a in response.context['assignments']}
            self.assertEqual(shown, names, status)

        roster = self.client.get(reverse('staff_volunteers'))
        self.assertContains(roster, f'{url}?status=completed#assignments')
        self.assertContains(roster, f'{url}?status=lost#assignments')
        self.assertContains(roster, reverse('staff_volunteer_monthly'))

    def test_dashboard_overdue_drilldown_lists_overdue_companies(self):
        self._active(self.alice, 'Stale Co', 60)
        self._active(self.alice, 'Fresh Co', 10)
        self._active(self.bob, 'Bob Stale Co', 50)
        self._active(self.idle, 'New Co', 5)
        self.client.force_login(self.staff)

        response = self.client.get(reverse('staff_dashboard'))
        self.assertEqual(response.context['overdue_count'], 2)
        overdue = {v.username: v for v in response.context['overdue_volunteers']}
        self.assertEqual(set(overdue), {'alice', 'bob'})
        self.assertEqual([a.company.name for a in overdue['alice'].overdue_assignments], ['Stale Co'])
        self.assertEqual([a.company.name for a in overdue['bob'].overdue_assignments], ['Bob Stale Co'])
        self.assertContains(response, f'id="overdue-{self.alice.pk}"')
        self.assertContains(response, reverse('staff_company_detail', args=[
            overdue['alice'].overdue_assignments[0].company.pk]))
        self.assertNotContains(response, f'id="overdue-{self.idle.pk}"')

    def test_dashboard_overdue_count_is_not_capped_at_list_size(self):
        for i in range(10):
            vol = User.objects.create_user(username=f'late{i}', password='x', first_name=f'Late{i}')
            self._active(vol, f'Late Co {i}', 60)
        self.client.force_login(self.staff)
        response = self.client.get(reverse('staff_dashboard'))
        self.assertEqual(response.context['overdue_count'], 10)
        self.assertEqual(len(response.context['overdue_volunteers']), 8)
