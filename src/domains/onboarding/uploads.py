"""Files go straight from the client's phone to storage, through a link that allows one upload of a set type and size."""
import posixpath
from urllib.parse import quote

import boto3
from botocore.config import Config
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils.crypto import get_random_string
from django.utils.text import slugify

MB = 1024 * 1024
IMAGE_LIMIT, HEIC_LIMIT, VIDEO_LIMIT = 10 * MB, 20 * MB, 100 * MB
TYPES = {
    'image/jpeg': ('jpg', IMAGE_LIMIT), 'image/png': ('png', IMAGE_LIMIT),
    # iPhone originals, only from browsers that cannot convert them; Landing Factory's import does
    'image/heic': ('heic', HEIC_LIMIT), 'image/heif': ('heif', HEIC_LIMIT),
    'video/mp4': ('mp4', VIDEO_LIMIT), 'video/quicktime': ('mov', VIDEO_LIMIT), 'video/webm': ('webm', VIDEO_LIMIT),
}
SLOTS = {'logo', 'hero', 'hero_video', 'story_photo', *(f'gallery-{n}' for n in range(1, 9))}
UPLOAD_SALT, FILE_SALT = 'onboarding-upload', 'onboarding-file'
TICKET_SECONDS = 3600


def brand_folder(brand):
    return f"onboarding/{slugify(brand)[:60] or 'website'}"


def is_s3():
    return hasattr(default_storage, 'bucket_name')


def ticket(folder, slot, content_type):
    """{url, fields, token}: POST the fields plus `file` to url, then send token back with the answers."""
    extension, limit = TYPES[content_type]
    name = f'{folder}/{slot}-{get_random_string(8)}.{extension}'  # random, so nothing is ever overwritten
    token = signing.dumps(name, salt=UPLOAD_SALT)
    if not is_s3():  # local development: our own endpoint stands in for the bucket
        return {'url': reverse('onboarding_local_upload', args=[token]), 'fields': {}, 'token': token}

    region = default_storage.region_name
    # the regional address: the global one redirects, which a browser upload cannot follow
    client = boto3.client(
        's3', region_name=region, endpoint_url=f'https://s3.{region}.amazonaws.com',
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID, aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        config=Config(signature_version='s3v4'),
    )
    post = client.generate_presigned_post(
        default_storage.bucket_name, posixpath.join(default_storage.location, name),
        Fields={'Content-Type': content_type},
        Conditions=[{'Content-Type': content_type}, ['content-length-range', 1, limit]],
        ExpiresIn=TICKET_SECONDS,
    )
    return {**post, 'token': token}


def uploaded_name(token):
    """The stored file a ticket token stands for. Only names we issued, and only once they arrived."""
    try:
        name = signing.loads(token, salt=UPLOAD_SALT, max_age=TICKET_SECONDS * 24)
    except (signing.BadSignature, TypeError):
        raise ValidationError('A file did not upload properly. Please try again.')
    if not default_storage.exists(name):
        raise ValidationError('A file did not upload properly. Please try again.')
    return name


def console_link(folder):
    """The folder in the AWS console (needs an AWS sign-in); None when media is on disk."""
    if not is_s3():
        return None
    prefix = quote(f"{posixpath.join(default_storage.location, folder)}/")
    return (f'https://s3.console.aws.amazon.com/s3/buckets/{default_storage.bucket_name}'
            f'?region={default_storage.region_name}&prefix={prefix}')


def file_link(name):
    """A link that lasts: the bucket is private and its own signed URLs expire."""
    return settings.APP_DOMAIN.rstrip('/') + reverse('onboarding_file', args=[signing.dumps(name, salt=FILE_SALT)])
