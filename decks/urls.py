from django.urls import path

from . import views

urlpatterns = [
    path('archon-tiers/', views.archon_tiers, name='decks-archon-tiers'),
    path('<id>/', views.deck_details, name='decks-detail'),
]
