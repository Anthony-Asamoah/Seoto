import base64
import json
import re
from unittest import mock

from django.core import mail, signing
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from domains.onboarding import uploads



MEMORY_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


@override_settings(RECAPTCHA_ENABLED=False, ONBOARDING_EMAIL='team@example.com', APP_DOMAIN='https://apps.test',
                   STORAGES=MEMORY_STORAGES)
class OnboardingTest(TestCase):
    def setUp(self):
        cache.delete_many([f'rate_limit:{path}:127.0.0.1' for path in ('/onboarding/', '/onboarding/uploads/')])

    def tickets(self, *files, **extra):
        files = [{'slot': slot, 'type': kind, 'size': size} for slot, kind, size in files]
        return self.client.post(reverse('onboarding_uploads'), {'brand': 'Ama Bakes', 'files': json.dumps(files), **extra})

    def upload(self, slot, kind, content=b'bytes'):
        ticket, = self.tickets((slot, kind, len(content))).json()['uploads']
        response = self.client.post(ticket['url'], {'file': SimpleUploadedFile('f', content)})
        self.assertEqual(response.status_code, 200)
        return ticket['token']

    def post(self, data=None, raw=None, **extra):
        answers = {'v': 1, 'brand_name': 'Ama\nBakes', 'email': 'ama@example.com', 'components': ['menu', 'gallery'],
                   'menu': [{'name': '<b>Sugar bread</b>', 'price': 'GHS 20'}], **(data or {})}
        upload = SimpleUploadedFile('a.txt', raw if raw is not None else json.dumps(answers).encode())
        return self.client.post(reverse('onboarding'), {'answers': upload, **extra})

    def test_page_renders(self):
        response = self.client.get(reverse('onboarding'))
        self.assertContains(response, 'build your website')
        self.assertIn('csrftoken', response.cookies)

    def test_uploaded_files_are_linked_in_the_email(self):
        data = {'logo': self.upload('logo', 'image/png'),
                'gallery': [{'video': self.upload('gallery-1', 'video/quicktime', b'clip'), 'caption': 'Oven'}]}
        self.assertEqual(self.post(data).json(), {'ok': True})
        message, = mail.outbox
        self.assertEqual(message.to, ['team@example.com'])
        self.assertEqual(message.reply_to, ['ama@example.com'])
        self.assertEqual(message.subject, 'New website request: Ama Bakes')
        self.assertEqual([a for a in message.attachments if isinstance(a, tuple)], [])
        message.message()  # builds without header errors
        html = message.alternatives[0][0]
        self.assertIn('&lt;b&gt;Sugar bread&lt;/b&gt;', html)
        self.assertIn('2 files in <code>onboarding/ama-bakes/</code>', html)

        link, = re.findall(r'href="https://apps\.test(/onboarding/file/[^"]+)"', html)  # only the answers file
        response = self.client.get(link)
        self.assertTrue(response['Content-Disposition'].startswith('attachment'))
        answers = json.loads(b''.join(response.streaming_content))
        for url, body in ((answers['logo'], b'bytes'), (answers['gallery'][0]['video'], b'clip')):
            self.assertEqual(b''.join(self.client.get(url.removeprefix('https://apps.test')).streaming_content), body)

    def test_console_link_opens_the_business_folder(self):
        s3 = mock.Mock(bucket_name='bucket', region_name='eu-north-1', location='seoto/prod')
        with mock.patch('domains.onboarding.uploads.default_storage', s3):
            self.assertEqual(uploads.console_link('onboarding/ama'), 'https://s3.console.aws.amazon.com/s3/buckets/'
                             'bucket?region=eu-north-1&prefix=seoto/prod/onboarding/ama/')

    def test_iphone_files_are_accepted(self):
        data = {'logo': self.upload('logo', 'image/heic'), 'hero_video': self.upload('hero_video', 'video/quicktime')}
        self.assertEqual(self.post(data).json(), {'ok': True})
        self.assertIn('2 files in', mail.outbox[0].alternatives[0][0])

    def test_upload_links_are_limited(self):
        for files in ([('logo', 'image/svg+xml', 10)], [('logo', 'image/png', 11 * 1024 * 1024)],
                      [('evil', 'image/png', 10)], [(f'gallery-{n}', 'video/mp4', 10) for n in range(1, 5)]):
            self.assertEqual(self.tickets(*files).status_code, 400, files)
        cache.delete('rate_limit:/onboarding/uploads/:127.0.0.1')
        self.assertEqual(self.tickets(('logo', 'image/png', 10), website='spam').status_code, 400)

    def test_an_upload_link_is_single_use(self):
        ticket, = self.tickets(('logo', 'image/png', 3)).json()['uploads']
        codes = [self.client.post(ticket['url'], {'file': SimpleUploadedFile('f', b'abc')}).status_code for _ in range(2)]
        self.assertEqual(codes, [200, 400])

    def test_made_up_files_send_nothing(self):
        never_sent = self.tickets(('logo', 'image/png', 3)).json()['uploads'][0]['token']
        for token in ('nope', never_sent, signing.dumps('accounts/private.jpg', salt='other')):
            self.assertEqual(self.post({'logo': token}).status_code, 400)
        self.assertEqual(mail.outbox, [])

    def test_only_signed_names_can_be_read(self):
        for token in ('nope', signing.dumps('onboarding/x.jpg', salt='other')):
            self.assertEqual(self.client.get(reverse('onboarding_file', args=[token])).status_code, 404)

    def test_s3_upload_link_is_capped_and_regional(self):
        s3 = mock.Mock(bucket_name='bucket', region_name='eu-north-1', location='seoto/prod')
        with mock.patch('domains.onboarding.uploads.default_storage', s3), \
                override_settings(AWS_ACCESS_KEY_ID='key', AWS_SECRET_ACCESS_KEY='secret'):
            made = uploads.ticket('onboarding/ama', 'logo', 'image/png')
        self.assertEqual(made['url'], 'https://s3.eu-north-1.amazonaws.com/bucket')
        self.assertTrue(made['fields']['key'].startswith('seoto/prod/onboarding/ama/logo-'))
        policy = base64.b64decode(made['fields']['policy']).decode()
        self.assertIn('["content-length-range", 1, 10485760]', policy)

    def test_bad_input_sends_nothing(self):
        for response in (self.post(raw=b'nope'), self.post({'email': 'x'}), self.post({'brand_name': ' '}),
                         self.post(website='http://spam.example')):
            self.assertEqual(response.status_code, 400)
        self.assertEqual(mail.outbox, [])

    @override_settings(RECAPTCHA_ENABLED=True)
    def test_recaptcha_failure_sends_nothing(self):
        with mock.patch('common.mixins.views.is_human', return_value=(False, 0.1)):
            self.assertEqual(self.post().status_code, 400)
        self.assertEqual(mail.outbox, [])

    def test_mail_failure_is_reported(self):
        with mock.patch('domains.onboarding.services.send_branded_email', side_effect=OSError), \
                self.assertLogs('domains.onboarding.views', 'ERROR'):
            self.assertEqual(self.post().status_code, 502)

    def test_rate_limited(self):
        for _ in range(5):
            self.post()
        self.assertEqual(self.post().status_code, 429)
