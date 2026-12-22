from django.shortcuts import render, get_object_or_404
from .models import ArchonTier, Deck


def deck_details(request, id):
    deck = get_object_or_404(Deck, id=id)
    return render(request, 'decks/detail.html', {})


def archon_tiers(request):
    return render(request, 'decks/archon-tiers.html', {
        'tiers': ArchonTier.objects.with_sets(),
    })
