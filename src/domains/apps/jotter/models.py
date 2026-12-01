import re

import nh3
from django.db import models
from django import forms
from django.contrib.auth.models import User
from django.utils import timezone

priority_choices = (
	('High', 'High'),
	('Medium', 'Medium'),
	('Low', 'Low')
)

_NOTES_ATTRIBUTES = {**nh3.ALLOWED_ATTRIBUTES, '*': {'class'}}


def clean_notes_html(html: str | None, *, allow_links: bool = True) -> str:
	tags = nh3.ALLOWED_TAGS if allow_links else nh3.ALLOWED_TAGS - {'a'}
	return nh3.clean(html or '', tags=tags, attributes=_NOTES_ATTRIBUTES)


tracker_category_choices = (
	('Anime', 'Anime'),
	('Movie', 'Movie'),
	('Series', 'Series'),
	('Book', 'Book'),
	('Manga', 'Manga'),
	('Webtoon', 'Webtoon'),
	('Other', 'Other')
)


class tracker(models.Model):
	user = models.ForeignKey(User, on_delete=models.CASCADE, blank=False)
	category = models.CharField(choices=tracker_category_choices, default='Other', max_length=10)
	title = models.CharField(max_length=100, blank=False)
	episode = models.IntegerField(blank=True, null=True)
	chapter = models.IntegerField(blank=True, null=True)
	timestamp = models.CharField(null=True, blank=True, max_length=20)
	link = models.URLField(null=True, blank=True)
	added_on = models.DateTimeField(default=timezone.now)
	isCompleted = models.BooleanField(default=False)
	completed_on = models.DateTimeField(null=True, blank=True)

	@property
	def ellipses_link(self):
		if not self.link: return
		return f"{self.link[:30]}{'...' if len(self.link) > 30 else ''}"

	class Meta:
		permissions = [('view_all_tracker', 'Can view all tracker records')]
		verbose_name_plural = "tracker"

	def __str__(self):
		return f'{self.user.username} | {self.title}'


class tracker_form(forms.ModelForm):
	class Meta:
		model = tracker
		fields = ['category', 'title', 'episode', 'chapter', 'timestamp', 'link']

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		for field in self.fields.values():
			field.widget.attrs['class'] = 'form-control'


class todo(models.Model):
	user = models.ForeignKey(User, on_delete=models.CASCADE, blank=False)
	title = models.CharField(max_length=200, blank=False)
	priority = models.CharField(
		choices=priority_choices,
		default='Low',
		max_length=10
	)
	notes = models.TextField(null=True, blank=True)
	reminder = models.DateTimeField(null=True, blank=True)
	reminded_for = models.DateTimeField(null=True, blank=True)
	isCompleted = models.BooleanField(default=False)
	completed_on = models.DateTimeField(null=True, blank=True)
	added_on = models.DateTimeField(default=timezone.now)
	updated_at = models.DateTimeField(auto_now=True)

	@property
	def ellipses_notes(self) -> str:
		if not self.notes: return ''
		plain = re.sub(r'<[^>]+>', '', self.notes).strip()
		return f"{plain[:30]}{'...' if len(plain) > 30 else ''}"

	@property
	def notes_preview_html(self) -> str:
		return clean_notes_html(self.notes, allow_links=False)

	@property
	def notes_editor_html(self) -> str:
		return clean_notes_html(self.notes)

	class Meta:
		permissions = [('view_all_todo', 'Can view all todo records')]
		verbose_name_plural = "todo"

	def __str__(self):
		return f'{self.user.username} | {self.title}'


class todo_form(forms.ModelForm):
	class Meta:
		model = todo
		fields = ['title', 'priority', 'notes']

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		for field in self.fields.values():
			field.widget.attrs['class'] = 'form-control'
