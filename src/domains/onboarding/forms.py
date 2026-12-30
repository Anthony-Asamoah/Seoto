import json

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from common.mixins.views import HoneypotMixin, RecaptchaMixin
from domains.onboarding.uploads import MB, SLOTS, TYPES

MAX_ANSWERS_BYTES = MB  # words and upload tokens only; pictures and videos go straight to storage
MAX_VIDEOS = 3


class UploadsForm(RecaptchaMixin, HoneypotMixin, forms.Form):
    recaptcha_action = 'onboarding'

    brand = forms.CharField(max_length=120)
    files = forms.JSONField()

    def clean_files(self):
        files = self.cleaned_data['files']
        if not isinstance(files, list) or not 0 < len(files) <= len(SLOTS):
            raise ValidationError('Too many files.')
        seen, videos = set(), 0
        for item in files:
            slot, kind, size = (item.get(k) for k in ('slot', 'type', 'size')) if isinstance(item, dict) else [None] * 3
            if not isinstance(slot, str) or slot not in SLOTS or slot in seen:
                raise ValidationError('Those files could not be read.')
            if not isinstance(kind, str) or kind not in TYPES:
                raise ValidationError('Use JPEG, PNG or HEIC pictures, or MP4, MOV or WebM videos.')
            limit = TYPES[kind][1]
            if not isinstance(size, int) or not 0 < size <= limit:
                raise ValidationError(f'Each file must be under {limit // MB} MB.')
            seen.add(slot)
            videos += kind.startswith('video/')
        if videos > MAX_VIDEOS:
            raise ValidationError(f'Send up to {MAX_VIDEOS} videos.')
        return files


class OnboardingForm(RecaptchaMixin, HoneypotMixin, forms.Form):
    recaptcha_action = 'onboarding'

    answers = forms.FileField()

    def clean_answers(self):
        upload = self.cleaned_data['answers']
        if upload.size > MAX_ANSWERS_BYTES:
            raise ValidationError('Your answers are too long. Shorten them and try again.')
        try:
            data = json.loads(upload.read().decode('utf-8'))
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or data.get('v') != 1:
            raise ValidationError('Those answers could not be read.')
        name, email = data.get('brand_name'), data.get('email')
        if not isinstance(name, str) or not name.strip():
            raise ValidationError('Please fill in your business name.')
        try:
            validate_email(email if isinstance(email, str) else '')
        except ValidationError:
            raise ValidationError('Please check your email address.')
        return data
