import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from domains.apps.spending_tracker.models import (
    Account, Transaction, RecurringTransaction, RecurringTransactionOccurrence,
    RecurringFrequencyChoices, CustomRecurrenceTypeChoices, RecurringOccurrenceStatusChoices,
)
from domains.apps.spending_tracker.services import (
    process_all_due_recurring_transactions,
    process_due_occurrences,
)


def _end_of(day):
    return timezone.make_aware(datetime.combine(day, time(23, 59)))


class RecurringTransactionNextOccurrenceTests(TestCase):
    """Unit tests for RecurringTransaction.next_occurrence() — no DB save needed."""

    def _schedule(self, **kwargs):
        return RecurringTransaction(mode='EXPENSE', amount=Decimal('10.00'), **kwargs)

    def test_daily(self):
        schedule = self._schedule(frequency=RecurringFrequencyChoices.DAILY)
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 10)), date(2026, 1, 11))

    def test_weekly(self):
        schedule = self._schedule(frequency=RecurringFrequencyChoices.WEEKLY)
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 10)), date(2026, 1, 17))

    def test_monthly_clamps_short_month(self):
        schedule = self._schedule(frequency=RecurringFrequencyChoices.MONTHLY)
        # Jan 31 -> Feb has only 28 days in 2026 (not a leap year)
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 31)), date(2026, 2, 28))

    def test_quarterly(self):
        schedule = self._schedule(frequency=RecurringFrequencyChoices.QUARTERLY)
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 31)), date(2026, 4, 30))

    def test_yearly_leap_day_clamps(self):
        schedule = self._schedule(frequency=RecurringFrequencyChoices.YEARLY)
        # Feb 29 2024 (leap) -> 2025 is not a leap year
        self.assertEqual(schedule.next_occurrence(date(2024, 2, 29)), date(2025, 2, 28))

    def test_custom_days_of_week_wraps_to_next_week(self):
        schedule = self._schedule(
            frequency=RecurringFrequencyChoices.CUSTOM,
            custom_type=CustomRecurrenceTypeChoices.DAYS_OF_WEEK,
            custom_weekdays=[0, 3],  # Monday, Thursday
        )
        # 2026-01-10 is a Saturday; next Monday is 2026-01-12
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 10)), date(2026, 1, 12))
        # From that Monday, next hit is Thursday the same week
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 12)), date(2026, 1, 15))

    def test_custom_days_of_month_clamps_and_dedups_short_month(self):
        schedule = self._schedule(
            frequency=RecurringFrequencyChoices.CUSTOM,
            custom_type=CustomRecurrenceTypeChoices.DAYS_OF_MONTH,
            custom_month_days=[1, 30, 31],
        )
        # From Jan 15, next hit within January (31 days, no clamping needed) is Jan 30
        self.assertEqual(schedule.next_occurrence(date(2026, 1, 15)), date(2026, 1, 30))
        # From Feb 1, days 30 and 31 both clamp to Feb 28 (Feb 2026 has 28 days) and dedupe to one hit
        self.assertEqual(schedule.next_occurrence(date(2026, 2, 1)), date(2026, 2, 28))

    def test_advance_next_run_date_deactivates_past_end_date(self):
        schedule = self._schedule(
            frequency=RecurringFrequencyChoices.DAILY,
            next_run_date=date(2026, 1, 10),
            end_date=date(2026, 1, 10),
            is_active=True,
        )
        schedule.advance_next_run_date()
        self.assertFalse(schedule.is_active)


class ProcessDueOccurrencesTests(TestCase):
    """Tests for the shared spending_tracker.services.process_due_occurrences engine."""

    def setUp(self):
        self.user = User.objects.create_user(username='recurringuser', password='pass')
        self.account = Account.objects.create(name='Main', user=self.user, balance=Decimal('1000.00'))
        self.today = date(2026, 6, 1)

    def _schedule(self, **kwargs):
        defaults = dict(
            user=self.user,
            mode='EXPENSE',
            amount=Decimal('50.00'),
            currency='GHS',
            account=self.account,
            frequency=RecurringFrequencyChoices.DAILY,
            renewal_date=self.today,
        )
        defaults.update(kwargs)
        return RecurringTransaction.objects.create(**defaults)

    def test_auto_renew_creates_transaction_and_updates_balance(self):
        schedule = self._schedule(is_auto_renew=True)
        process_due_occurrences(schedule, now=_end_of(self.today))

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('950.00'))

        occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=schedule, scheduled_date=self.today)
        self.assertEqual(occurrence.status, RecurringOccurrenceStatusChoices.AUTO_CREATED)
        self.assertIsNotNone(occurrence.transaction)
        self.assertEqual(occurrence.transaction.transaction_time.date(), self.today)

        schedule.refresh_from_db()
        self.assertEqual(schedule.next_run_date, self.today + timedelta(days=1))

    def test_backdated_catchup_transactions_use_their_own_scheduled_dates(self):
        # Renewal date is 2 days in the past, so this single run catches up on 3 occurrences
        # (today-2, today-1, today) — each should be dated to when it was due, not to "now".
        schedule = self._schedule(is_auto_renew=True, renewal_date=self.today - timedelta(days=2))
        process_due_occurrences(schedule, now=_end_of(self.today))

        occurrences = RecurringTransactionOccurrence.objects.filter(recurring_transaction=schedule).order_by('scheduled_date')
        self.assertEqual(occurrences.count(), 3)
        for occurrence in occurrences:
            self.assertEqual(occurrence.transaction.transaction_time.date(), occurrence.scheduled_date)

    def test_manual_creates_pending_occurrence_no_transaction(self):
        schedule = self._schedule(is_auto_renew=False)
        process_due_occurrences(schedule, now=_end_of(self.today))

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('1000.00'))

        occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=schedule, scheduled_date=self.today)
        self.assertEqual(occurrence.status, RecurringOccurrenceStatusChoices.PENDING)
        self.assertIsNone(occurrence.transaction)

    def test_idempotent_when_run_twice_same_day(self):
        schedule = self._schedule(is_auto_renew=True)
        process_due_occurrences(schedule, now=_end_of(self.today))
        schedule.refresh_from_db()
        # Simulate the daily command running again after next_run_date already advanced past today
        process_due_occurrences(schedule, now=_end_of(self.today))

        self.assertEqual(RecurringTransactionOccurrence.objects.filter(recurring_transaction=schedule).count(), 1)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('950.00'))

    def test_paused_schedule_is_not_processed(self):
        schedule = self._schedule(is_auto_renew=True, is_active=False)
        process_due_occurrences(schedule, now=_end_of(self.today))
        self.assertEqual(RecurringTransactionOccurrence.objects.filter(recurring_transaction=schedule).count(), 0)

    def test_end_date_deactivates_after_last_occurrence(self):
        schedule = self._schedule(is_auto_renew=True, end_date=self.today)
        process_due_occurrences(schedule, now=_end_of(self.today))

        schedule.refresh_from_db()
        self.assertFalse(schedule.is_active)
        self.assertEqual(RecurringTransactionOccurrence.objects.filter(recurring_transaction=schedule).count(), 1)

    def test_auto_renew_notification_links_to_created_transaction(self):
        from domains.pwa.models import Notification

        schedule = self._schedule(is_auto_renew=True)
        process_due_occurrences(schedule, now=_end_of(self.today))

        occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=schedule, scheduled_date=self.today)
        notification = Notification.objects.get(user=self.user, title='Recurring Transaction Created')
        self.assertEqual(notification.url, f'/spending_tracker/transactions/?highlight={occurrence.transaction_id}')


class AddRecurringTransactionViewTests(TestCase):
    """Tests for scheduling a recurring transaction via the main Add Transaction form
    (the 'Make this a recurring transaction' checkbox)."""

    def setUp(self):
        self.user = User.objects.create_user(username='modaluser', password='pass')
        self.account = Account.objects.create(name='Main', user=self.user, balance=Decimal('500.00'))
        self.client.force_login(self.user)

    def _add_transaction_url(self):
        return f"{reverse('spending_tracker:add_transaction')}?mode=EXPENSE"

    def _get_idempotency_token(self):
        response = self.client.get(self._add_transaction_url())
        return response.context['idempotency_token']

    def _post_data(self, **overrides):
        today = date.today()
        data = {
            'mode': 'EXPENSE',
            'amount': '25.00',
            'currency': 'GHS',
            'account': str(self.account.pk),
            'category': '',
            'details': 'Netflix',
            'reference': '',
            'tags_input': '',
            'transaction_time': timezone.now().strftime('%Y-%m-%dT%H:%M'),
            'is_recurring': 'true',
            'frequency': 'DAILY',
            'renewal_date': today.isoformat(),
            'run_time': '00:00',
            'end_date': '',
            'idempotency_token': self._get_idempotency_token(),
        }
        data.update(overrides)
        return data

    def test_renewal_date_today_processes_immediately_when_auto_renew(self):
        response = self.client.post(self._add_transaction_url(), self._post_data(is_auto_renew='true'))
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))

        schedule = RecurringTransaction.objects.get(user=self.user)
        self.assertEqual(
            RecurringTransactionOccurrence.objects.filter(
                recurring_transaction=schedule, status=RecurringOccurrenceStatusChoices.AUTO_CREATED
            ).count(),
            1,
        )
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('475.00'))

    def test_renewal_date_today_sends_pending_approval_when_not_auto_renew(self):
        response = self.client.post(self._add_transaction_url(), self._post_data())
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))

        schedule = RecurringTransaction.objects.get(user=self.user)
        self.assertEqual(
            RecurringTransactionOccurrence.objects.filter(
                recurring_transaction=schedule, status=RecurringOccurrenceStatusChoices.PENDING
            ).count(),
            1,
        )
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('500.00'))

    def test_unchecked_is_recurring_creates_one_off_transaction(self):
        data = self._post_data()
        data.pop('is_recurring')
        data.pop('frequency')
        data.pop('renewal_date')
        data.pop('end_date')
        response = self.client.post(self._add_transaction_url(), data)
        self.assertRedirects(response, reverse('spending_tracker:transaction_list'))

        self.assertEqual(RecurringTransaction.objects.filter(user=self.user).count(), 0)
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 1)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('475.00'))

    def test_custom_frequency_with_weekdays(self):
        data = self._post_data(
            frequency='CUSTOM',
            custom_type='DAYS_OF_WEEK',
            is_auto_renew='true',
        )
        response = self.client.post(self._add_transaction_url(), data)
        # No weekday selected -> validation error, redisplays the form
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RecurringTransaction.objects.filter(user=self.user).count(), 0)


class EditRecurringTransactionViewTests(TestCase):
    """Tests for editing a recurring transaction schedule — changes should only affect future runs."""

    def setUp(self):
        self.user = User.objects.create_user(username='edituser', password='pass')
        self.other_user = User.objects.create_user(username='editother', password='pass')
        self.account = Account.objects.create(name='Main', user=self.user, balance=Decimal('500.00'))
        self.future_date = date.today() + timedelta(days=30)
        self.schedule = RecurringTransaction.objects.create(
            user=self.user,
            mode='EXPENSE',
            amount=Decimal('40.00'),
            currency='GHS',
            account=self.account,
            frequency=RecurringFrequencyChoices.MONTHLY,
            renewal_date=date.today(),
            next_run_date=self.future_date,
            is_auto_renew=False,
        )
        self.client.force_login(self.user)

    def _post_data(self, **overrides):
        data = {
            'mode': self.schedule.mode,
            'amount': str(self.schedule.amount),
            'currency': self.schedule.currency,
            'account': str(self.account.pk),
            'category': '',
            'details': '',
            'reference': '',
            'tags_input': '',
            'frequency': self.schedule.frequency,
            'renewal_date': self.schedule.renewal_date.isoformat(),
            'run_time': self.schedule.run_time.strftime('%H:%M'),
            'end_date': '',
        }
        data.update(overrides)
        return data

    def test_editing_non_scheduling_field_keeps_next_run_date(self):
        url = reverse('spending_tracker:edit_recurring_transaction', args=[self.schedule.pk])
        response = self.client.post(url, self._post_data(amount='99.00', details='Updated'))
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))

        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.amount, Decimal('99.00'))
        self.assertEqual(self.schedule.details, 'Updated')
        self.assertEqual(self.schedule.next_run_date, self.future_date)

    def test_editing_frequency_reschedules_from_today(self):
        url = reverse('spending_tracker:edit_recurring_transaction', args=[self.schedule.pk])
        response = self.client.post(url, self._post_data(frequency='DAILY'))
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))

        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.frequency, 'DAILY')
        self.assertEqual(self.schedule.next_run_date, date.today())

    def test_editing_does_not_affect_already_created_transaction(self):
        auto_schedule = RecurringTransaction.objects.create(
            user=self.user, mode='EXPENSE', amount=Decimal('40.00'), currency='GHS',
            account=self.account, frequency=RecurringFrequencyChoices.DAILY,
            renewal_date=date.today(), is_auto_renew=True,
        )
        process_due_occurrences(auto_schedule, now=_end_of(date.today()))
        occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=auto_schedule)
        self.assertEqual(occurrence.transaction.amount, Decimal('40.00'))

        url = reverse('spending_tracker:edit_recurring_transaction', args=[auto_schedule.pk])
        data = self._post_data(frequency='DAILY', amount='999.00')
        data['renewal_date'] = auto_schedule.renewal_date.isoformat()
        self.client.post(url, data)

        occurrence.refresh_from_db()
        self.assertEqual(occurrence.transaction.amount, Decimal('40.00'))

    def test_editing_updates_tags(self):
        url = reverse('spending_tracker:edit_recurring_transaction', args=[self.schedule.pk])
        self.client.post(url, self._post_data(tags_input='rent, monthly'))

        self.schedule.refresh_from_db()
        self.assertEqual(sorted(tag.label for tag in self.schedule.tags.all()), ['monthly', 'rent'])

    def test_other_users_schedule_404s(self):
        self.client.force_login(self.other_user)
        url = reverse('spending_tracker:edit_recurring_transaction', args=[self.schedule.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)


class ConfirmRecurringOccurrenceTests(TestCase):
    """Tests for the approval-notification's click-through target."""

    def setUp(self):
        self.user = User.objects.create_user(username='approveuser', password='pass')
        self.other_user = User.objects.create_user(username='otheruser', password='pass')
        self.account = Account.objects.create(name='Main', user=self.user, balance=Decimal('300.00'))
        self.today = date(2026, 6, 1)
        self.schedule = RecurringTransaction.objects.create(
            user=self.user,
            mode='EXPENSE',
            amount=Decimal('40.00'),
            currency='GHS',
            account=self.account,
            frequency=RecurringFrequencyChoices.MONTHLY,
            renewal_date=self.today,
            is_auto_renew=False,
        )
        process_due_occurrences(self.schedule, now=_end_of(self.today))
        self.occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=self.schedule)
        self.url = reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk])
        self.client.force_login(self.user)

    def _approve_data(self, **overrides):
        """A valid approve payload. The confirm form is a real ModelForm, so amount,
        account and transaction_time all have to be present."""
        data = {
            'action': 'approve',
            'amount': '40.00',
            'account': self.account.pk,
            'transaction_time': '2026-06-01T09:00',
            'category': '',
            'details': '',
            'tags_input': '',
        }
        data.update(overrides)
        return data

    def test_approve_creates_transaction_and_updates_balance(self):
        self.client.post(self.url, self._approve_data())

        self.occurrence.refresh_from_db()
        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.CONFIRMED)
        self.assertIsNotNone(self.occurrence.transaction)
        self.assertEqual(self.occurrence.transaction.transaction_time.date(), self.today)

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('260.00'))

    def test_transaction_time_defaults_to_the_scheduled_date(self):
        response = self.client.get(self.url)
        initial = response.context['form'].fields['transaction_time'].initial
        self.assertTrue(initial.startswith('2026-06-01'), initial)

    def test_approve_with_edited_amount_creates_transaction_with_that_amount(self):
        self.client.post(self.url, self._approve_data(amount='63.00'))

        self.occurrence.refresh_from_db()
        self.assertEqual(self.occurrence.transaction.amount, Decimal('63.00'))

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('237.00'))

    def test_approve_with_edited_amount_leaves_schedule_untouched(self):
        self.client.post(self.url, self._approve_data(amount='63.00'))

        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.amount, Decimal('40.00'))

    def test_approve_with_edited_account_uses_selected_account(self):
        other_account = Account.objects.create(name='Cash', user=self.user, balance=Decimal('100.00'))
        self.client.post(self.url, self._approve_data(account=other_account.pk))

        self.occurrence.refresh_from_db()
        self.assertEqual(self.occurrence.transaction.account, other_account)

        other_account.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(other_account.balance, Decimal('60.00'))
        self.assertEqual(self.account.balance, Decimal('300.00'))

    def test_approve_applies_edited_details_and_tags(self):
        self.client.post(self.url, self._approve_data(details='Lunch at the canteen', tags_input='food, Daily'))

        self.occurrence.refresh_from_db()
        transaction = self.occurrence.transaction
        self.assertEqual(transaction.details, 'Lunch at the canteen')
        self.assertCountEqual([tag.label for tag in transaction.tags.all()], ['food', 'daily'])

    def test_approve_with_invalid_amount_rerenders_without_resolving(self):
        response = self.client.post(self.url, self._approve_data(amount='0'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)

        self.occurrence.refresh_from_db()
        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.PENDING)
        self.assertIsNone(self.occurrence.transaction)
        self.assertEqual(Transaction.objects.count(), 0)

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('300.00'))

    def test_approve_transfer_rejects_destination_equal_to_source(self):
        """`mode` is not a field on the confirm form, so this only passes because the form
        stamps it onto the instance for TransactionForm.clean() to find."""
        destination = Account.objects.create(name='Savings', user=self.user, balance=Decimal('0.00'))
        transfer = RecurringTransaction.objects.create(
            user=self.user,
            mode='TRANSFER',
            amount=Decimal('40.00'),
            currency='GHS',
            account=self.account,
            destination_account=destination,
            frequency=RecurringFrequencyChoices.MONTHLY,
            renewal_date=self.today,
            is_auto_renew=False,
        )
        process_due_occurrences(transfer, now=_end_of(self.today))
        occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=transfer)
        url = reverse('spending_tracker:confirm_recurring_occurrence', args=[occurrence.pk])

        response = self.client.post(url, self._approve_data(destination_account=self.account.pk))

        self.assertEqual(response.status_code, 200)
        self.assertIn('destination_account', response.context['form'].errors)

        occurrence.refresh_from_db()
        self.assertEqual(occurrence.status, RecurringOccurrenceStatusChoices.PENDING)

    def test_dismiss_creates_no_transaction(self):
        self.client.post(self.url, {'action': 'dismiss'})

        self.occurrence.refresh_from_db()
        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.DISMISSED)
        self.assertIsNone(self.occurrence.transaction)

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal('300.00'))

    def test_approve_notification_links_to_created_transaction(self):
        from domains.pwa.models import Notification

        self.client.post(self.url, self._approve_data())

        self.occurrence.refresh_from_db()
        notification = Notification.objects.get(user=self.user, title='Transaction Created')
        self.assertEqual(notification.url, f'/spending_tracker/transactions/?highlight={self.occurrence.transaction_id}')

    def test_second_action_on_resolved_occurrence_is_noop(self):
        self.client.post(self.url, self._approve_data())
        self.account.refresh_from_db()
        balance_after_first = self.account.balance

        self.client.post(self.url, self._approve_data())
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, balance_after_first)

    def test_stale_confirmed_link_redirects_to_highlighted_transaction(self):
        self.client.post(self.url, self._approve_data())
        self.occurrence.refresh_from_db()

        response = self.client.get(self.url)
        self.assertRedirects(
            response,
            f"{reverse('spending_tracker:transaction_list')}?highlight={self.occurrence.transaction_id}",
        )

    def test_stale_dismissed_link_redirects_to_recurring_list(self):
        self.client.post(self.url, {'action': 'dismiss'})

        response = self.client.get(self.url)
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))

    def test_other_users_occurrence_404s(self):
        self.client.force_login(self.other_user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)


class RecurringListPendingRowTests(TestCase):
    """The pending-approval rows carry a review link over the whole card plus a
    skip action twice over — once behind the card for the touch swipe, once as an
    in-row button for pointer devices. CSS picks which is live."""

    def setUp(self):
        self.user = User.objects.create_user(username='pendingrowuser', password='pass')
        self.account = Account.objects.create(name='Main', user=self.user, balance=Decimal('300.00'))
        self.schedule = RecurringTransaction.objects.create(
            user=self.user, mode='EXPENSE', amount=Decimal('40.00'), currency='GHS',
            account=self.account, frequency=RecurringFrequencyChoices.MONTHLY,
            renewal_date=date(2026, 6, 1), is_auto_renew=False,
        )
        process_due_occurrences(self.schedule, now=_end_of(date(2026, 6, 1)))
        self.occurrence = RecurringTransactionOccurrence.objects.get(recurring_transaction=self.schedule)
        self.url = reverse('spending_tracker:recurring_list')
        self.client.force_login(self.user)

    def test_row_is_a_link_to_the_confirm_page(self):
        confirm_url = reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk])
        response = self.client.get(self.url)
        self.assertContains(response, f'href="{confirm_url}"')
        self.assertContains(response, 'class="pending-link"')

    def test_row_offers_a_dismiss_form_in_both_modes(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'name="action" value="dismiss"', count=2)
        self.assertContains(response, 'swipe-btn')   # behind the card, for the swipe
        self.assertContains(response, 'row-skip-btn')  # in the row, for pointer devices

    def test_no_separate_review_button(self):
        """Three places reference the confirm URL per row — the card link plus the two
        skip forms — and each carries an htmx attribute alongside its plain fallback,
        so six in all. Eight would mean the old Review button is back."""
        confirm_url = reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk])
        response = self.client.get(self.url)
        self.assertContains(response, confirm_url, count=6)

    def test_htmx_get_returns_only_the_modal_form(self):
        response = self.client.get(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk]),
            headers={'hx-request': 'true'},
        )
        self.assertNotContains(response, '<!DOCTYPE html>')
        self.assertContains(response, 'aura-modal-close')
        self.assertContains(response, 'hx-target="closest .aura-page"')

    def test_htmx_skip_resolves_and_returns_the_pending_block_out_of_band(self):
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk]),
            {'action': 'dismiss'},
            headers={'hx-request': 'true'},
        )
        self.occurrence.refresh_from_db()

        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.DISMISSED)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertNotContains(response, f'data-occurrence-id="{self.occurrence.pk}"')
        triggers = json.loads(response['HX-Trigger'])
        self.assertTrue(triggers['closeOccurrenceModal'])
        self.assertEqual(triggers['stToast']['level'], 'success')

    def test_htmx_confirm_creates_the_transaction_and_closes_the_modal(self):
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk]),
            {
                'action': 'approve',
                'amount': '25.00',
                'transaction_time': '2026-06-01T09:00',
                'account': self.account.pk,
                'tags_input': '',
                'details': '',
            },
            headers={'hx-request': 'true'},
        )
        self.occurrence.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.CONFIRMED)
        self.assertIsNotNone(self.occurrence.transaction_id)
        self.assertTrue(json.loads(response['HX-Trigger'])['closeOccurrenceModal'])

    def test_htmx_confirm_with_errors_re_renders_the_form_and_leaves_it_pending(self):
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk]),
            {'action': 'approve', 'amount': '', 'account': self.account.pk},
            headers={'hx-request': 'true'},
        )
        self.occurrence.refresh_from_db()

        self.assertEqual(self.occurrence.status, RecurringOccurrenceStatusChoices.PENDING)
        self.assertContains(response, 'aura-error')
        self.assertNotIn('HX-Trigger', response)

    def test_htmx_request_for_an_already_resolved_occurrence_just_refreshes_the_block(self):
        self.occurrence.status = RecurringOccurrenceStatusChoices.DISMISSED
        self.occurrence.save()

        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrence.pk]),
            {'action': 'dismiss'},
            headers={'hx-request': 'true'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertEqual(json.loads(response['HX-Trigger'])['stToast']['level'], 'info')

    def test_resolved_occurrence_drops_out_of_the_pending_list(self):
        self.occurrence.status = RecurringOccurrenceStatusChoices.DISMISSED
        self.occurrence.save()

        response = self.client.get(self.url)
        self.assertNotContains(response, f'data-occurrence-id="{self.occurrence.pk}"')

    def test_schedule_row_carries_swipe_actions_and_a_tap_target(self):
        """The schedule cards below use the same shell: toggle + delete behind the
        card for touch, the full button set in-row for pointer devices."""
        edit_url = reverse('spending_tracker:edit_recurring_transaction', args=[self.schedule.pk])
        response = self.client.get(self.url)

        self.assertContains(response, f'data-recurring-id="{self.schedule.pk}"')
        self.assertContains(response, 'card-tap-target')
        self.assertContains(response, reverse('spending_tracker:toggle_recurring_transaction', args=[self.schedule.pk]), count=2)
        self.assertContains(response, reverse('spending_tracker:delete_recurring_transaction', args=[self.schedule.pk]), count=2)
        self.assertContains(response, edit_url, count=2)

    def test_schedule_row_has_no_full_swipe_commit(self):
        """Two actions and a destructive one: reveal-then-tap only, never a
        gesture that deletes on release."""
        response = self.client.get(self.url)
        self.assertContains(response, 'data-swipe-commit="true"', count=1)  # the pending row only


class PendingOccurrencePaginationTests(TestCase):
    """The recurring list previews three pending rows; the full list scrolls in the rest."""

    def setUp(self):
        self.user = User.objects.create_user(username='pendingpageuser', password='pass')
        account = Account.objects.create(name='Main', user=self.user, balance=Decimal('300.00'))
        schedule = RecurringTransaction.objects.create(
            user=self.user, mode='EXPENSE', amount=Decimal('5.00'), currency='GHS',
            account=account, frequency=RecurringFrequencyChoices.DAILY,
            renewal_date=date(2026, 6, 1), is_auto_renew=False,
        )
        process_due_occurrences(schedule, now=_end_of(date(2026, 6, 12)))
        self.occurrences = list(
            RecurringTransactionOccurrence.objects.filter(recurring_transaction=schedule)
            .order_by('-scheduled_date', '-pk')
        )
        self.pending_url = reverse('spending_tracker:pending_occurrences')
        self.client.force_login(self.user)

    def _row(self, occurrence):
        return f'data-occurrence-id="{occurrence.pk}"'

    def _rendered_ids(self, response):
        return [int(pk) for pk in re.findall(r'data-occurrence-id="(\d+)"', response.content.decode())]

    def test_recurring_list_previews_three_and_links_to_the_rest(self):
        response = self.client.get(reverse('spending_tracker:recurring_list'))
        self.assertEqual(len(self.occurrences), 12)
        self.assertContains(response, 'Pending Approval (12)')
        self.assertContains(response, 'data-occurrence-id=', count=3)
        self.assertContains(response, self._row(self.occurrences[0]))
        self.assertContains(response, f'href="{self.pending_url}"')

    def test_no_see_all_link_when_everything_fits(self):
        RecurringTransactionOccurrence.objects.filter(pk__in=[o.pk for o in self.occurrences[3:]]).delete()
        response = self.client.get(reverse('spending_tracker:recurring_list'))
        self.assertNotContains(response, f'href="{self.pending_url}"')

    def test_pending_page_renders_first_page_with_a_cursor_sentinel(self):
        response = self.client.get(self.pending_url)
        self.assertContains(response, 'data-occurrence-id=', count=10)
        self.assertContains(response, 'data-infinite-scroll-sentinel')
        self.assertContains(response, f'data-cursor="{self.occurrences[9].scheduled_date.isoformat()}_{self.occurrences[9].pk}"')

    def test_partial_continues_after_the_cursor(self):
        first = self.client.get(self.pending_url, {'partial': '1'})
        cursor = first['X-Next-Cursor']
        self.assertEqual(first['X-Has-Next'], '1')

        second = self.client.get(self.pending_url, {'partial': '1', 'cursor': cursor})
        self.assertEqual(second['X-Has-Next'], '0')
        self.assertNotContains(second, '<!DOCTYPE html>')
        self.assertEqual(self._rendered_ids(second), [o.pk for o in self.occurrences[10:]])

    def test_skipping_loaded_rows_does_not_shift_the_next_page(self):
        cursor = self.client.get(self.pending_url, {'partial': '1'})['X-Next-Cursor']
        for occurrence in self.occurrences[:3]:
            occurrence.status = RecurringOccurrenceStatusChoices.DISMISSED
            occurrence.save()

        response = self.client.get(self.pending_url, {'partial': '1', 'cursor': cursor})
        self.assertContains(response, self._row(self.occurrences[10]))
        self.assertContains(response, self._row(self.occurrences[11]))

    def test_skip_from_pending_page_deletes_only_that_row(self):
        occurrence = self.occurrences[0]
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[occurrence.pk]),
            {'action': 'dismiss'},
            headers={'hx-request': 'true', 'hx-current-url': f'http://testserver{self.pending_url}'},
        )
        deleted_ids = re.findall(r'id="pending-occurrence-(\d+)" hx-swap-oob="delete"', response.content.decode())
        self.assertEqual(deleted_ids, [str(occurrence.pk)])
        self.assertContains(response, '11 awaiting approval')
        self.assertNotContains(response, 'id="pending-section"')

    def test_dismiss_after_confirm_does_not_overwrite_it(self):
        occurrence = self.occurrences[0]
        RecurringTransactionOccurrence.objects.filter(pk=occurrence.pk).update(
            status=RecurringOccurrenceStatusChoices.CONFIRMED
        )
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[occurrence.pk]),
            {'action': 'dismiss'},
            headers={'hx-request': 'true'},
        )
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.status, RecurringOccurrenceStatusChoices.CONFIRMED)
        self.assertEqual(json.loads(response['HX-Trigger'])['stToast']['level'], 'info')

    def test_approve_that_loses_the_claim_creates_no_transaction(self):
        occurrence = self.occurrences[0]
        approve = {
            'action': 'approve', 'amount': '5.00', 'transaction_time': '2026-06-12T09:00',
            'account': occurrence.recurring_transaction.account_id, 'tags_input': '', 'details': '',
        }
        with patch('domains.apps.spending_tracker.views._claim_pending_occurrence', return_value=False):
            self.client.post(
                reverse('spending_tracker:confirm_recurring_occurrence', args=[occurrence.pk]),
                approve, headers={'hx-request': 'true'},
            )
        self.assertFalse(Transaction.objects.filter(account=occurrence.recurring_transaction.account).exists())

    def test_skip_from_recurring_list_refreshes_the_preview(self):
        response = self.client.post(
            reverse('spending_tracker:confirm_recurring_occurrence', args=[self.occurrences[0].pk]),
            {'action': 'dismiss'},
            headers={'hx-request': 'true', 'hx-current-url': 'http://testserver' + reverse('spending_tracker:recurring_list')},
        )
        self.assertContains(response, 'id="pending-section" hx-swap-oob="true"')
        self.assertContains(response, 'data-occurrence-id=', count=3)
        self.assertContains(response, self._row(self.occurrences[3]))


class ProcessAllDueRecurringTransactionsTests(TestCase):
    """The batch entrypoint the scheduled job calls."""

    def setUp(self):
        self.user = User.objects.create_user(username='batchuser', password='pass')
        self.account = Account.objects.create(name='Batch', user=self.user, balance=Decimal('1000.00'))
        self.today = date(2026, 6, 1)

    def _schedule(self, **kwargs):
        defaults = dict(
            user=self.user,
            mode='EXPENSE',
            amount=Decimal('50.00'),
            currency='GHS',
            account=self.account,
            frequency=RecurringFrequencyChoices.DAILY,
            renewal_date=self.today,
            is_auto_renew=True,
        )
        defaults.update(kwargs)
        return RecurringTransaction.objects.create(**defaults)

    def test_processes_only_active_schedules_due_today(self):
        due = self._schedule(next_run_date=self.today)
        self._schedule(next_run_date=self.today + timedelta(days=5))
        self._schedule(next_run_date=self.today, is_active=False)

        processed = process_all_due_recurring_transactions(now=_end_of(self.today))

        self.assertEqual(processed, 1)
        self.assertTrue(
            RecurringTransactionOccurrence.objects.filter(
                recurring_transaction=due, scheduled_date=self.today
            ).exists()
        )
        self.assertEqual(RecurringTransactionOccurrence.objects.count(), 1)

    def test_returns_zero_when_nothing_is_due(self):
        self._schedule(next_run_date=self.today + timedelta(days=1))
        self.assertEqual(process_all_due_recurring_transactions(now=_end_of(self.today)), 0)

    def test_is_idempotent_for_the_same_day(self):
        self._schedule(next_run_date=self.today)

        process_all_due_recurring_transactions(now=_end_of(self.today))
        before = Transaction.objects.count()
        process_all_due_recurring_transactions(now=_end_of(self.today))

        self.assertEqual(Transaction.objects.count(), before)

    def test_scheduled_job_runs_the_batch(self):
        self._schedule(next_run_date=timezone.localdate() - timedelta(days=1))

        from domains.apps.spending_tracker.tasks import process_recurring_transactions
        self.assertEqual(process_recurring_transactions.apply().get(), 1)


class RunTimeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='runtimeuser', password='pass')
        account = Account.objects.create(name='Main', user=self.user, balance=Decimal('100.00'))
        self.day = date(2026, 6, 1)
        self.schedule = RecurringTransaction.objects.create(
            user=self.user, mode='EXPENSE', amount=Decimal('5.00'), account=account,
            frequency=RecurringFrequencyChoices.DAILY, renewal_date=self.day, run_time=time(9, 30),
        )

    def _at(self, hour, minute):
        return timezone.make_aware(datetime.combine(self.day, time(hour, minute)))

    def test_not_due_before_run_time(self):
        self.assertEqual(process_all_due_recurring_transactions(now=self._at(9, 29)), 0)
        self.assertFalse(RecurringTransactionOccurrence.objects.exists())

    def test_due_at_run_time_and_fires_once(self):
        self.assertEqual(process_all_due_recurring_transactions(now=self._at(9, 30)), 1)
        self.assertEqual(process_all_due_recurring_transactions(now=self._at(9, 31)), 0)
        self.assertEqual(RecurringTransactionOccurrence.objects.count(), 1)

    def test_auto_created_transaction_uses_run_time(self):
        self.schedule.is_auto_renew = True
        self.schedule.save()
        process_all_due_recurring_transactions(now=self._at(10, 0))
        created = Transaction.objects.get()
        self.assertEqual(timezone.localtime(created.transaction_time).time(), time(9, 30))
