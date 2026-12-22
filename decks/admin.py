from django.contrib import admin
from .models import ArchonTier, Deck, Set, House


class DeckAdmin(admin.ModelAdmin):
    list_display = ('name', 'added_on')
    search_fields = ['id', 'name']


class SetAdmin(admin.ModelAdmin):
    list_display = ('name', 'short_name', 'archon_tier')
    list_editable = ('archon_tier',)
    list_filter = ('archon_tier',)
    search_fields = ['id', 'name', 'short_name']


class ArchonTierSetInline(admin.TabularInline):
    model = Set
    fields = ('name',)
    readonly_fields = ('name',)
    extra = 0
    can_delete = False
    show_change_link = True
    verbose_name = 'assigned set'
    verbose_name_plural = 'assigned sets'

    def has_add_permission(self, request, obj=None):
        return False


class ArchonTierAdmin(admin.ModelAdmin):
    list_display = ('name', 'position')
    list_editable = ('position',)
    search_fields = ['name']
    inlines = [ArchonTierSetInline]


class HouseAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ['name']


admin.site.register(Deck, DeckAdmin)
admin.site.register(Set, SetAdmin)
admin.site.register(ArchonTier, ArchonTierAdmin)
admin.site.register(House, HouseAdmin)
