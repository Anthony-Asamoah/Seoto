from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from domains.apps.jotter.models import todo


class NotesPreviewHtmlTests(TestCase):
    def _todo(self, notes):
        user = get_user_model().objects.create_user(username='jot', password='pw')
        return todo(user=user, title='Note', notes=notes)

    def test_unwraps_links_keeping_text(self):
        preview = self._todo('<p><a href="https://example.com/x">https://example.com/x</a></p>').notes_preview_html
        self.assertNotIn('<a', preview)
        self.assertIn('https://example.com/x', preview)

    def test_keeps_formatting(self):
        preview = self._todo('<ul><li><strong>one</strong></li></ul>').notes_preview_html
        self.assertIn('<li><strong>one</strong></li>', preview)

    def test_strips_scripts_and_handlers(self):
        preview = self._todo('<img src=x onerror=alert(1)><script>alert(1)</script>').notes_preview_html
        self.assertNotIn('onerror', preview)
        self.assertNotIn('<script', preview)

    def test_empty_notes(self):
        self.assertEqual(self._todo(None).notes_preview_html, '')


class JotterListRenderTests(TestCase):
    def test_card_contains_no_nested_anchor(self):
        user = get_user_model().objects.create_user(username='jot', password='pw')
        todo.objects.create(user=user, title='Link note', notes='<p><a href="https://example.com/long">https://example.com/long</a></p>')
        self.client.force_login(user)
        response = self.client.get(reverse('jotter'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'href="https://example.com/long"')
        self.assertContains(response, 'https://example.com/long')
