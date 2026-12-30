import logging
from pathlib import PurePosixPath

from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from domains.onboarding.forms import OnboardingForm, UploadsForm
from domains.onboarding.services import email_answers
from domains.onboarding.uploads import FILE_SALT, TYPES, UPLOAD_SALT, brand_folder, is_s3, ticket

logger = logging.getLogger(__name__)


@ensure_csrf_cookie
@require_http_methods(['GET', 'POST'])
def onboarding(request):
    """The client questionnaire. Nothing is stored: the answers are emailed to us, the files go straight to media storage."""
    if request.method == 'GET':
        return render(request, 'onboarding/index.html')

    form = OnboardingForm(request.POST, request.FILES, request=request)
    if not form.is_valid():
        return JsonResponse({'error': next(iter(form.errors.values()))[0]}, status=400)
    try:
        email_answers(form.cleaned_data['answers'])
    except ValidationError as error:
        return JsonResponse({'error': error.messages[0]}, status=400)
    except Exception:
        logger.exception('Onboarding answers could not be emailed')
        # django.request would log this 502 a second time without the traceback
        response = JsonResponse({'error': 'We could not send that just now. Please try again.'}, status=502)
        response._has_been_logged = True
        return response
    return JsonResponse({'ok': True})


@require_POST
def onboarding_uploads(request):
    """A temporary upload link for each file the client is about to send."""
    form = UploadsForm(request.POST, request=request)
    if not form.is_valid():
        return JsonResponse({'error': next(iter(form.errors.values()))[0]}, status=400)
    folder = brand_folder(form.cleaned_data['brand'])
    return JsonResponse({'uploads': [ticket(folder, f['slot'], f['type']) for f in form.cleaned_data['files']]})


@csrf_exempt  # the signed token is the permission, as with an S3 upload link
@require_POST
def onboarding_local_upload(request, token):
    """Stands in for the bucket when media is stored on disk (local development)."""
    if is_s3():
        raise Http404
    try:
        name = signing.loads(token, salt=UPLOAD_SALT, max_age=3600)
    except signing.BadSignature:
        raise Http404
    upload = request.FILES.get('file')
    limit = next(limit for extension, limit in TYPES.values() if name.endswith(f'.{extension}'))
    if upload is None or upload.size > limit or default_storage.exists(name):
        return JsonResponse({'error': 'That file could not be saved.'}, status=400)
    default_storage.save(name, upload)
    return JsonResponse({'ok': True})


@require_GET
def onboarding_file(request, token):
    """A file from an onboarding email. Only names we signed ourselves can be read."""
    try:
        name = signing.loads(token, salt=FILE_SALT)
    except signing.BadSignature:
        raise Http404
    filename = PurePosixPath(name).name
    download = filename.endswith('.txt')
    if is_s3():  # a fresh short-lived URL, so big videos do not tie up a web worker
        parameters = {'ResponseContentDisposition': f'attachment; filename="{filename}"'} if download else None
        return redirect(default_storage.url(name, parameters=parameters))
    try:
        return FileResponse(default_storage.open(name), filename=filename, as_attachment=download)
    except FileNotFoundError:
        raise Http404
