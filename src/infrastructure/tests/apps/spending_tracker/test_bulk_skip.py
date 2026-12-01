import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from domains.apps.spending_tracker.models import (
    Account, RecurringFrequencyChoices, RecurringOccurrenceStatusChoices,
    RecurringTransaction, RecurringTransactionOccurrence,
)
from domains.apps.spending_tracker.services import (
    BULK_SKIP_UNDO_WINDOW, restore_skipped_occurrences, skip_pending_occurrences,
)

PENDING = RecurringOccurrenceStatusChoices.PENDING
DISMISSED = RecurringOccurrenceStatusChoices.DISMISSED
CONFIRMED = RecurringOccurrenceStatusChoices.CONFIRMED


class BulkSkipFixtureMixin:
    def setUp(self):
        self.user = User.objects.create_user(username='bulkskip', password='pass')
        self.schedule = self._schedule(self.user, 'Rent')
        self.occurrences = [self._occurrence(self.schedule, days_ago) for days_ago in (0, 3, 10)]

    def _schedule(self, user, details):
        account = Account.objects.create(name=f'{details} account', user=user, balance=Decimal('500.00'))
        return RecurringTransaction.objects.create(
            user=user, mode='EXPENSE', amount=Decimal('40.00'), currency='GHS', details=details,
            account=account, frequency=RecurringFrequencyChoices.DAILY,
            renewal_date=date(2026, 1, 1), next_run_date=date(2027, 1, 1), is_auto_renew=False,
        )

    def _occurrence(self, schedule, days_ago, status=PENDING):
        return RecurringTransactionOccurrence.objects.create(
            recurring_transaction=schedule,
            scheduled_date=timezone.localdate() - timedelta(days=days_ago),
            status=status,
        )

    def _ids(self, occurrences):
        return [occurrence.pk for occurrence in occurrences]

    def _statuses(self):
        return [RecurringTransactionOccurrence.objects.get(pk=o.pk).status for o in self.occurrences]


class SkipPendingOccurrencesServiceTests(BulkSkipFixtureMixin, TestCase):
    def test_skips_only_the_given_ids(self):
        skipped = skip_pending_occurrences(self.user, self._ids(self.occurrences[:2]))
        self.assertCountEqual(skipped, self._ids(self.occurrences[:2]))
        self.assertEqual(self._statuses(), [DISMISSED, DISMISSED, PENDING])

    def test_ignores_other_users_occurrences(self):
        intruder = User.objects.create_user(username='intruder', password='pass')
        self.assertEqual(skip_pending_occurrences(intruder, self._ids(self.occurrences)), [])
        self.assertEqual(self._statuses(), [PENDING] * 3)

    def test_leaves_already_resolved_occurrences_alone(self):
        handled = self.occurrences[0]
        handled.status = CONFIRMED
        handled.save()
        skipped = skip_pending_occurrences(self.user, self._ids(self.occurrences))
        self.assertNotIn(handled.pk, skipped)
        self.assertEqual(self._statuses(), [CONFIRMED, DISMISSED, DISMISSED])

    def test_sets_resolved_at(self):
        now = timezone.now()
        skip_pending_occurrences(self.user, self._ids(self.occurrences[:1]), now=now)
        self.assertEqual(RecurringTransactionOccurrence.objects.get(pk=self.occurrences[0].pk).resolved_at, now)


class RestoreSkippedOccurrencesServiceTests(BulkSkipFixtureMixin, TestCase):
    def test_restores_only_the_batch(self):
        batch = skip_pending_occurrences(self.user, self._ids(self.occurrences[:2]))
        self.occurrences[2].status = DISMISSED
        self.occurrences[2].resolved_at = timezone.now()
        self.occurrences[2].save()

        self.assertEqual(restore_skipped_occurrences(self.user, batch), 2)
        self.assertEqual(self._statuses(), [PENDING, PENDING, DISMISSED])
        self.assertIsNone(RecurringTransactionOccurrence.objects.get(pk=batch[0]).resolved_at)

    def test_refuses_after_the_undo_window(self):
        skipped_at = timezone.now() - BULK_SKIP_UNDO_WINDOW - timedelta(seconds=1)
        batch = skip_pending_occurrences(self.user, self._ids(self.occurrences), now=skipped_at)
        self.assertEqual(restore_skipped_occurrences(self.user, batch), 0)
        self.assertEqual(self._statuses(), [DISMISSED] * 3)

    def test_ignores_other_users(self):
        batch = skip_pending_occurrences(self.user, self._ids(self.occurrences))
        intruder = User.objects.create_user(username='intruder', password='pass')
        self.assertEqual(restore_skipped_occurrences(intruder, batch), 0)

    def test_never_restores_confirmed_occurrences(self):
        confirmed = self.occurrences[0]
        confirmed.status = CONFIRMED
        confirmed.resolved_at = timezone.now()
        confirmed.save()
        self.assertEqual(restore_skipped_occurrences(self.user, [confirmed.pk]), 0)


class BulkSkipViewTests(BulkSkipFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.skip_url = reverse('spending_tracker:skip_pending_occurrences')
        self.restore_url = reverse('spending_tracker:restore_skipped_occurrences')

    def _post(self, url, ids, htmx=True):
        headers = {'hx-request': 'true'} if htmx else {}
        return self.client.post(url, {'occurrence_ids': ids}, headers=headers)

    def test_htmx_skip_returns_pending_block_and_undo_toast(self):
        ids = self._ids(self.occurrences[:2])
        response = self._post(self.skip_url, ids)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertContains(response, f'data-occurrence-id="{self.occurrences[2].pk}"')
        self.assertNotContains(response, f'data-occurrence-id="{ids[0]}"')
        toast = json.loads(response['HX-Trigger'])['stToast']
        self.assertEqual(toast['text'], 'Skipped 2 pending approvals.')
        self.assertEqual(toast['undo'], {'url': self.restore_url, 'ids': ids})

    def test_skipping_nothing_offers_no_undo(self):
        response = self._post(self.skip_url, [])
        toast = json.loads(response['HX-Trigger'])['stToast']
        self.assertNotIn('undo', toast)

    def test_garbage_ids_are_ignored(self):
        response = self.client.post(self.skip_url, {'occurrence_ids': ['abc', '']}, headers={'hx-request': 'true'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._statuses(), [PENDING] * 3)

    def test_non_htmx_skip_redirects(self):
        response = self._post(self.skip_url, self._ids(self.occurrences), htmx=False)
        self.assertRedirects(response, reverse('spending_tracker:recurring_list'))
        self.assertEqual(self._statuses(), [DISMISSED] * 3)

    def test_undo_round_trip(self):
        ids = self._ids(self.occurrences)
        self._post(self.skip_url, ids)
        response = self._post(self.restore_url, ids)

        self.assertEqual(self._statuses(), [PENDING] * 3)
        self.assertEqual(json.loads(response['HX-Trigger'])['stToast']['text'], 'Restored 3 pending approvals.')

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(self.skip_url).status_code, 405)
        self.assertEqual(self.client.get(self.restore_url).status_code, 405)


class ClearAllTriggerTests(BulkSkipFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.url = reverse('spending_tracker:recurring_list')

    def test_shown_with_several_pending(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'class="clear-pending-btn"')
        self.assertContains(response, 'data-schedule-label="Rent"')
        self.assertContains(response, 'data-due-label="Today"')

    def test_hidden_with_a_single_pending(self):
        skip_pending_occurrences(self.user, self._ids(self.occurrences[1:]))
        self.assertNotContains(self.client.get(self.url), 'class="clear-pending-btn"')
