from django.urls import path

from . import views

app_name = 'spending_tracker'

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('transactions/', views.transaction_list, name='transaction_list'),
    path('transactions/add/', views.add_transaction, name='add_transaction'),
    path('transactions/<int:pk>/delete/', views.delete_transaction, name='delete_transaction'),
    path('transactions/<int:pk>/edit/', views.edit_transaction, name='edit_transaction'),
    path('tags/add/', views.add_tag, name='add_tag'),
    path('categories/add/', views.add_category, name='add_category'),
    path('accounts/', views.add_account, name='add_account'),
    path('accounts/list/', views.accounts_list, name='accounts_list'),
    path('accounts/quick-add/', views.add_account_quick, name='add_account_quick'),
    path('accounts/<int:pk>/', views.account_detail, name='account_detail'),
    path('reports/', views.reports, name='reports'),

    # Configuration and Management
    path('config/', views.config, name='config'),
    path('accounts/<int:pk>/edit/', views.edit_account, name='edit_account'),
    path('accounts/<int:pk>/delete/', views.delete_account, name='delete_account'),
    path('categories/<int:pk>/edit/', views.edit_category, name='edit_category'),
    path('categories/<int:pk>/delete/', views.delete_category, name='delete_category'),

    # Background Sync API
    path('api/transaction/create/', views.create_transaction_api, name='create-transaction-api'),

    # Recurring Transactions (scheduling itself happens via add_transaction/transactions/add/)
    path('recurring/', views.recurring_list, name='recurring_list'),
    path('recurring/pending/', views.pending_occurrences, name='pending_occurrences'),
    path('recurring/<int:pk>/edit/', views.edit_recurring_transaction, name='edit_recurring_transaction'),
    path('recurring/<int:pk>/toggle/', views.toggle_recurring_transaction, name='toggle_recurring_transaction'),
    path('recurring/<int:pk>/delete/', views.delete_recurring_transaction, name='delete_recurring_transaction'),
    path('recurring/occurrences/<int:pk>/confirm/', views.confirm_recurring_occurrence, name='confirm_recurring_occurrence'),
    path('recurring/occurrences/options/', views.pending_occurrence_options, name='pending_occurrence_options'),
    path('recurring/occurrences/skip/', views.skip_pending_occurrences_bulk, name='skip_pending_occurrences'),
    path('recurring/occurrences/restore/', views.restore_skipped_occurrences_bulk, name='restore_skipped_occurrences'),
]
