from django.urls import path

from domains.onboarding.views import onboarding, onboarding_file, onboarding_local_upload, onboarding_uploads

urlpatterns = [
    path('', onboarding, name='onboarding'),
    path('uploads/', onboarding_uploads, name='onboarding_uploads'),
    path('upload/<str:token>/', onboarding_local_upload, name='onboarding_local_upload'),
    path('file/<str:token>/', onboarding_file, name='onboarding_file'),
]
