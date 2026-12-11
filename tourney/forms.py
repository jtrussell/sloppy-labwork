from django import forms
from django.contrib.auth.models import User
from django.db.models import Q
from ghostform.models import Form as GhostformForm
from trade_secrets.models import SessionTemplate
from .models import (
    Tournament, Player, Stage, MatchResult, get_available_ranking_criteria, LOSS_LIMIT_PAIRING_STRATEGY,
    MAXIMUM_PODS_PER_STAGE, MINIMUM_LINEUP_DECK_COUNT, MAXIMUM_LINEUP_DECK_COUNT
)
from pmc.models import Playgroup, EventFormat
from django.utils.translation import gettext_lazy as _


COPY_SOURCE_RESULT_FORM = 'copy'


def get_result_form_choice_label(ghostform):
    return f'{ghostform.title} ({ghostform.get_status_display()})'


class ResultFormChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, ghostform):
        return get_result_form_choice_label(ghostform)


class TradeSecretsTemplateChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, template):
        deck_count = template.deck_count
        return f'{template.name} ({deck_count} deck{"" if deck_count == 1 else "s"})'


class TournamentForm(forms.ModelForm):
    main_pairing_strategy = forms.ChoiceField(
        choices=[],
        initial='swiss',
        label='Main Stage Pairing Strategy'
    )
    main_max_players = forms.IntegerField(
        required=False,
        label='Main Stage Max Players',
        help_text='Leave empty for no limit'
    )
    main_allow_ties = forms.BooleanField(
        required=False,
        initial=False,
        label='Allow Ties in Main Stage',
        widget=forms.Select(choices=[(True, _('Yes')), (False, _('No'))])
    )
    main_score_reporting = forms.ChoiceField(
        choices=Stage.SCORE_REPORTING_CHOICES,
        initial=Stage.SCORE_REPORTING_OPTIONAL,
        label='Score Reporting in Main Stage'
    )
    main_round_length = forms.IntegerField(
        required=False,
        label='Round Length (minutes)',
        help_text='Default length for rounds in minutes (leave empty for no time limit)'
    )
    main_drop_after_losses = forms.IntegerField(
        required=False,
        min_value=1,
        label='Drop Players After Losses',
        help_text='Swiss only. Players with this many losses are dropped when the next round is created (leave empty to keep everyone in)'
    )

    enable_playoffs = forms.BooleanField(
        required=False,
        initial=False,
        label='Enable Playoff Stage'
    )
    playoff_max_players = forms.IntegerField(
        required=False,
        initial=8,
        label='Playoff Stage Max Players',
        help_text='Number of players advancing to playoffs'
    )
    playoff_score_reporting = forms.ChoiceField(
        choices=Stage.SCORE_REPORTING_CHOICES,
        initial=Stage.SCORE_REPORTING_DISABLED,
        label='Score Reporting in Playoffs',
        help_text='Ties are never allowed in playoffs'
    )
    playoff_round_length = forms.IntegerField(
        required=False,
        label='Playoff Round Length (minutes)',
        help_text='Default length for playoff rounds in minutes (leave empty for no time limit)'
    )

    POD_NAME_MAX_LENGTH = 200

    def __init__(self, *args, **kwargs):
        instance = kwargs.get('instance')
        is_edit_mode = kwargs.pop('is_edit_mode', False)
        user = kwargs.pop('user', None)
        copy_source_result_form = kwargs.pop('copy_source_result_form', None)
        copy_source_trade_secrets_template = kwargs.pop('copy_source_trade_secrets_template', None)
        super().__init__(*args, **kwargs)
        self.fields['trade_secrets_template'].queryset = self._get_trade_secrets_template_choices(
            user, getattr(instance, 'trade_secrets_template', None) or copy_source_trade_secrets_template)
        self.fields['trade_secrets_template'].empty_label = 'No template'
        self.fields['result_form'].queryset = self._get_result_form_choices(
            user, getattr(instance, 'result_form', None))
        self.fields['result_form'].empty_label = 'No form'
        self.result_form_queryset = self.fields['result_form'].queryset
        self.copy_source_result_form = copy_source_result_form
        self.should_copy_result_form = False
        if copy_source_result_form is not None:
            self._offer_result_form_copy(copy_source_result_form)

        self.main_stage = None
        if instance and instance.pk:
            self.main_stage = instance.stages.filter(order=1).first()
        self.pod_entries = []
        self.has_rejected_pod_changes = False

        from .pairing_strategies import get_strategy_choices
        self.fields['main_pairing_strategy'].choices = get_strategy_choices()

        self.fields['is_accepting_registrations'].label = (
            'Accept registrations' if is_edit_mode else 'Accept registrations immediately')

        if not is_edit_mode:
            self.fields['is_closed'].disabled = True
            self.fields['is_closed'].help_text = 'Tournament can only be closed after creation'

        if instance and instance.pk:
            main_stage = instance.stages.filter(order=1).first()
            if main_stage:
                self.fields['main_pairing_strategy'].initial = main_stage.pairing_strategy
                self.fields['main_max_players'].initial = main_stage.max_players
                self.fields['main_allow_ties'].initial = main_stage.are_ties_allowed
                self.fields['main_score_reporting'].initial = main_stage.report_full_scores
                self.fields['main_round_length'].initial = main_stage.round_length_in_minutes
                self.fields['main_drop_after_losses'].initial = main_stage.drop_after_losses

            playoff_stage = instance.stages.filter(order=2).first()
            if playoff_stage:
                self.fields['enable_playoffs'].initial = True
                self.fields['playoff_max_players'].initial = playoff_stage.max_players
                self.fields['playoff_score_reporting'].initial = playoff_stage.report_full_scores
                self.fields['playoff_round_length'].initial = playoff_stage.round_length_in_minutes

    class Meta:
        model = Tournament
        fields = ['name', 'description',
                  'is_accepting_registrations', 'is_closed', 'is_public', 'result_form',
                  'trade_secrets_template', 'is_lineup_required', 'lineup_deck_count']
        field_classes = {
            'result_form': ResultFormChoiceField,
            'trade_secrets_template': TradeSecretsTemplateChoiceField,
        }
        labels = {
            'is_closed': 'Close tournament',
            'is_public': 'Public tournament',
            'result_form': 'Result Form',
            'trade_secrets_template': 'Trade Secrets template',
            'is_lineup_required': 'Require decks at registration',
            'lineup_deck_count': 'Decks per player',
        }
        help_texts = {
            'description': "Markdown formatted. Start with h3's (###) for section headers.",
            'is_public': 'Allow anyone to view standings and matches without logging in',
            'result_form': "Players answer this form whenever they report a match result. The form's status only controls its share link.",
            'trade_secrets_template': 'Players get a link from each match to a Trade Secrets session that uses this template.',
            'is_lineup_required': 'Players register their decks when they join and can change them until round 1 is created.',
            'lineup_deck_count': 'Only used when no Trade Secrets template is selected.',
        }
        widgets = {
            'description': forms.Textarea(attrs={'rows': 4, 'style': 'text-wrap: auto'}),
            'trade_secrets_template': forms.Select(attrs={'x-model': 'templateId'}),
            'is_lineup_required': forms.CheckboxInput(attrs={'x-model': 'isRequired'}),
            'lineup_deck_count': forms.NumberInput(attrs={
                'min': MINIMUM_LINEUP_DECK_COUNT,
                'max': MAXIMUM_LINEUP_DECK_COUNT,
                ':disabled': '!needsDeckCount',
            }),
        }

    def _offer_result_form_copy(self, source_result_form):
        model_choice_field = self.fields['result_form']
        self.fields['result_form'] = forms.ChoiceField(
            required=False,
            label=model_choice_field.label,
            help_text=model_choice_field.help_text,
            choices=[
                ('', 'No form'),
                (COPY_SOURCE_RESULT_FORM, f'Copy of {source_result_form.title} (new form)'),
                *[(str(ghostform.pk), get_result_form_choice_label(ghostform))
                  for ghostform in self.result_form_queryset],
            ],
        )

    def clean_result_form(self):
        selected_result_form = self.cleaned_data.get('result_form')
        if not isinstance(selected_result_form, str):
            return selected_result_form
        if selected_result_form == COPY_SOURCE_RESULT_FORM:
            self.should_copy_result_form = True
            return None
        if not selected_result_form:
            return None
        chosen_result_form = self.result_form_queryset.filter(pk=selected_result_form).first()
        if chosen_result_form is None:
            raise forms.ValidationError('That form is no longer available.')
        return chosen_result_form

    @staticmethod
    def _get_result_form_choices(user, linked_result_form):
        available_forms = Q(pk__in=[])
        if user is not None and user.is_authenticated:
            available_forms |= Q(owner=user)
        if linked_result_form is not None:
            available_forms |= Q(pk=linked_result_form.pk)
        return GhostformForm.objects.filter(available_forms).order_by('title')

    @staticmethod
    def _get_trade_secrets_template_choices(user, linked_template):
        available_templates = Q(pk__in=[])
        if user is not None:
            available_templates |= Q(pk__in=SessionTemplate.usable_by(user).values('pk'))
        if linked_template is not None:
            available_templates |= Q(pk=linked_template.pk)
        return SessionTemplate.objects.filter(available_templates).prefetch_related('steps')

    def get_lineup_settings(self):
        selected_template_id = self['trade_secrets_template'].value()
        return {
            'templateId': '' if selected_template_id is None else str(selected_template_id),
            'isRequired': bool(self['is_lineup_required'].value()),
            'templateDeckCounts': {
                str(template.pk): template.deck_count
                for template in self.fields['trade_secrets_template'].queryset
            },
        }

    def clean(self):
        cleaned_data = super().clean()
        self.pod_entries = self._get_pod_entries_from_data()
        if self.pod_entries is not None:
            for error in self._get_pod_entry_errors(self.pod_entries):
                self.add_error(None, error)
        self._clean_lineup_deck_count(cleaned_data)
        if cleaned_data.get('main_pairing_strategy') != LOSS_LIMIT_PAIRING_STRATEGY:
            cleaned_data['main_drop_after_losses'] = None
        return cleaned_data

    def _clean_lineup_deck_count(self, cleaned_data):
        needs_deck_count = (
            cleaned_data.get('is_lineup_required')
            and cleaned_data.get('trade_secrets_template') is None
            and 'trade_secrets_template' not in self.errors)
        if not needs_deck_count:
            cleaned_data['lineup_deck_count'] = None
        elif cleaned_data.get('lineup_deck_count') is None and 'lineup_deck_count' not in self.errors:
            self.add_error('lineup_deck_count', 'Enter how many decks each player registers.')

    def _get_pod_entries_from_data(self):
        if not hasattr(self.data, 'getlist') or 'pods_submitted' not in self.data:
            return None

        pod_ids = self.data.getlist('pod_id')
        pod_names = self.data.getlist('pod_name')
        return [
            {'id': self._parse_pod_id(pod_id), 'name': (pod_name or '').strip()}
            for pod_id, pod_name in zip(pod_ids, pod_names)
        ]

    @staticmethod
    def _parse_pod_id(pod_id):
        try:
            return int(pod_id)
        except (TypeError, ValueError):
            return None

    def _get_pod_entry_errors(self, pod_entries):
        errors = []
        if len(pod_entries) > MAXIMUM_PODS_PER_STAGE:
            errors.append(
                f'A stage can have at most {MAXIMUM_PODS_PER_STAGE} pods.')

        pod_names = [entry['name'] for entry in pod_entries]
        if any(not name for name in pod_names):
            errors.append('Pod names cannot be blank.')
        if any(len(name) > self.POD_NAME_MAX_LENGTH for name in pod_names):
            errors.append(
                f'Pod names must be {self.POD_NAME_MAX_LENGTH} characters or fewer.')

        folded_pod_names = [name.casefold() for name in pod_names if name]
        if len(folded_pod_names) != len(set(folded_pod_names)):
            errors.append('Pod names must be unique.')

        if self.main_stage:
            pod_change_errors = self.main_stage.get_pod_change_errors(pod_entries)
            self.has_rejected_pod_changes = bool(pod_change_errors)
            errors.extend(pod_change_errors)

        return errors

    def get_ranking_criteria_from_post(self, post_data):
        """Extract and validate ranking criteria from POST data"""
        criteria = []
        available_keys = [c.get_key()
                          for c in get_available_ranking_criteria()]

        for key in available_keys:
            enabled = post_data.get(f'criterion_{key}_enabled') == 'on'
            order = post_data.get(f'criterion_{key}_order', '')

            if enabled:
                try:
                    order_int = int(order) if order else 1
                except (ValueError, TypeError):
                    order_int = 1

                criteria.append({
                    'key': key,
                    'enabled': True,
                    'order': order_int
                })
            else:
                criteria.append({
                    'key': key,
                    'enabled': False,
                    'order': 999
                })

        enabled_criteria = [c for c in criteria if c['enabled']]
        enabled_criteria.sort(key=lambda x: x['order'])

        for i, criterion in enumerate(enabled_criteria):
            for orig_criterion in criteria:
                if orig_criterion['key'] == criterion['key'] and orig_criterion['enabled']:
                    orig_criterion['order'] = i + 1
                    break

        return criteria


class PlayerForm(forms.ModelForm):
    username = forms.CharField(
        max_length=150,
        required=False,
        help_text="Leave empty to create a guest player"
    )

    class Meta:
        model = Player
        fields = ['nickname']
        widgets = {
            'nickname': forms.TextInput(attrs={'autocomplete': 'off'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        username = (cleaned_data.get('username', '') or '').strip()
        nickname = (cleaned_data.get('nickname', '') or '').strip()

        if username:
            try:
                user = User.objects.get(username__iexact=username)
                cleaned_data['user_obj'] = user
            except User.DoesNotExist:
                raise forms.ValidationError(
                    f'No user found with username: {username}')
        else:
            if not nickname:
                raise forms.ValidationError(
                    'Nickname is required for guest players')
            cleaned_data['user_obj'] = None

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.user = self.cleaned_data.get('user_obj')
        if commit:
            instance.save()
        return instance


class EditPlayerForm(forms.ModelForm):
    username = forms.CharField(
        max_length=150,
        required=False,
        help_text="Leave empty to remove user association"
    )

    class Meta:
        model = Player
        fields = ['nickname']
        widgets = {
            'nickname': forms.TextInput(attrs={'autocomplete': 'off'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.user:
            self.fields['username'].initial = self.instance.user.username

    def clean_username(self):
        username = self.cleaned_data.get('username', '')
        if username:
            return username.strip()
        return ''

    def clean_nickname(self):
        nickname = self.cleaned_data.get('nickname', '')
        if nickname:
            return nickname.strip()
        return ''

    def clean(self):
        cleaned_data = super().clean()
        username = cleaned_data.get('username', '')
        nickname = cleaned_data.get('nickname', '')

        if username:
            try:
                user = User.objects.get(username__iexact=username)
                cleaned_data['user_obj'] = user
            except User.DoesNotExist:
                raise forms.ValidationError(
                    f'No user found with username: {username}')
        else:
            cleaned_data['user_obj'] = None

        if not username and not nickname:
            raise forms.ValidationError(
                'Player must have either a username or a nickname')

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.user = self.cleaned_data.get('user_obj')
        if commit:
            instance.save()
        return instance


class StageForm(forms.ModelForm):
    pairing_strategy = forms.ChoiceField(
        choices=[])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .pairing_strategies import get_strategy_choices
        self.fields['pairing_strategy'].choices = get_strategy_choices()

    class Meta:
        model = Stage
        fields = ['name', 'description', 'pairing_strategy']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
        }


TIES_NOT_ALLOWED_MESSAGE = 'Ties are not allowed in this stage, so tap the winner.'
MISSING_WINNER_MESSAGE = 'Tap the winner.'
MISSING_WINNER_OR_SCORES_MESSAGE = 'Tap the winner, or enter both scores.'
LEVEL_SCORES_MESSAGE = 'The scores are level, so tap the winner.'
MISSING_BOTH_SCORES_MESSAGE = 'Enter both scores.'


def infer_winner_from_scores(first_player, first_score, second_player, second_score):
    if first_score is None or second_score is None or first_score == second_score:
        return None
    return first_player if first_score > second_score else second_player


def describe_missing_winner(stage, first_score, second_score):
    if stage.report_full_scores == Stage.SCORE_REPORTING_DISABLED:
        return MISSING_WINNER_MESSAGE
    if first_score is not None and second_score is not None:
        return LEVEL_SCORES_MESSAGE
    return MISSING_WINNER_OR_SCORES_MESSAGE


def describe_missing_scores(players_missing_scores):
    if len(players_missing_scores) > 1:
        return MISSING_BOTH_SCORES_MESSAGE
    return f'Enter a score for {players_missing_scores[0].player.get_display_name()}.'


class MatchResultForm(forms.ModelForm):
    class Meta:
        model = MatchResult
        fields = ['winner', 'player_one_score', 'player_two_score']

    def clean_winner(self):
        winner_id = self.cleaned_data.get('winner')
        if winner_id:
            from .models import StagePlayer
            return StagePlayer.objects.get(id=winner_id)
        return None

    def clean_player_one_score(self):
        score = self.cleaned_data.get('player_one_score')
        if score == '' or score is None:
            return None
        return score

    def clean_player_two_score(self):
        score = self.cleaned_data.get('player_two_score')
        if score == '' or score is None:
            return None
        return score

    def is_winner_unpicked(self):
        return 'winner' not in self.data

    def clean(self):
        cleaned_data = super().clean()
        if not hasattr(self, 'match') or not self.match:
            return cleaned_data

        stage = self.match.round.stage
        player_one_score = cleaned_data.get('player_one_score')
        player_two_score = cleaned_data.get('player_two_score')

        if self.is_winner_unpicked():
            cleaned_data['winner'] = infer_winner_from_scores(
                self.match.player_one, player_one_score, self.match.player_two, player_two_score)
            if cleaned_data['winner'] is None:
                self.add_error(None, describe_missing_winner(stage, player_one_score, player_two_score))
        elif cleaned_data.get('winner') is None and 'winner' not in self.errors and not stage.are_ties_allowed:
            self.add_error(None, TIES_NOT_ALLOWED_MESSAGE)

        if stage.report_full_scores == Stage.SCORE_REPORTING_REQUIRED:
            players_missing_scores = [
                stage_player for stage_player, score_field_name in (
                    (self.match.player_one, 'player_one_score'),
                    (self.match.player_two, 'player_two_score'),
                )
                if cleaned_data.get(score_field_name) is None and score_field_name not in self.errors
            ]
            if players_missing_scores:
                self.add_error(None, describe_missing_scores(players_missing_scores))

        return cleaned_data

    def __init__(self, *args, **kwargs):
        match = kwargs.pop('match', None)
        super().__init__(*args, **kwargs)

        self.match = match

        if match:
            stage = match.round.stage

            choices = []
            if stage.are_ties_allowed:
                choices.append(('', 'Tie'))

            if match.player_one:
                choices.append(
                    (match.player_one.id, match.player_one.player.get_display_name()))
            if match.player_two:
                choices.append(
                    (match.player_two.id, match.player_two.player.get_display_name()))

            self.fields['winner'] = forms.ChoiceField(
                choices=choices,
                required=False,
                widget=forms.Select(attrs={'class': 'form-select'})
            )

            if stage.report_full_scores == Stage.SCORE_REPORTING_DISABLED:
                del self.fields['player_one_score']
                del self.fields['player_two_score']


class PlayerRegistrationForm(forms.Form):
    nickname = forms.CharField(max_length=100, required=False)


class AddMatchForm(forms.Form):
    player_one = forms.ChoiceField(
        choices=[],
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Player One'
    )
    player_two = forms.ChoiceField(
        choices=[],
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Player Two',
        required=False
    )

    def __init__(self, *args, **kwargs):
        available_players = kwargs.pop('available_players', [])
        super().__init__(*args, **kwargs)

        choices = [('', 'Select a player...')]
        for stage_player in available_players:
            choices.append(
                (stage_player.id, stage_player.player.get_display_name()))

        self.fields['player_one'].choices = choices
        player_two_choices = [
            ('', 'Select a player or leave empty for bye...')]
        for stage_player in available_players:
            player_two_choices.append(
                (stage_player.id, stage_player.player.get_display_name()))
        self.fields['player_two'].choices = player_two_choices

    def clean(self):
        cleaned_data = super().clean()
        player_one_id = cleaned_data.get('player_one')
        player_two_id = cleaned_data.get('player_two')

        if not player_one_id:
            raise forms.ValidationError('Player One is required.')

        if player_one_id and player_two_id:
            if player_one_id == player_two_id:
                raise forms.ValidationError(
                    'Please select two different players.')

        return cleaned_data

    def get_selected_players(self):
        from .models import StagePlayer
        player_one_id = self.cleaned_data.get('player_one')
        player_two_id = self.cleaned_data.get('player_two')

        player_one = StagePlayer.objects.get(
            id=player_one_id) if player_one_id else None
        player_two = StagePlayer.objects.get(
            id=player_two_id) if player_two_id else None

        return player_one, player_two


class SelectPlaygroupForm(forms.Form):
    playgroup = forms.ModelChoiceField(
        queryset=Playgroup.objects.none(),
        empty_label='Select a playgroup...',
        required=True,
        label='Playgroup'
    )

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)

        if user:
            self.fields['playgroup'].queryset = Playgroup.objects.filter(
                members__user=user,
                members__is_staff=True
            ).distinct()


class TournamentExportForm(forms.Form):
    name = forms.CharField(
        max_length=200,
        required=True,
        label='Event Name'
    )
    start_date = forms.DateField(
        required=True,
        widget=forms.DateInput(attrs={'type': 'date'}),
        label='Event Date'
    )
    is_casual = forms.ChoiceField(
        choices=[(False, 'Tournament'), (True, 'Open Play')],
        required=True,
        initial=False,
        label='Event Type'
    )
    format = forms.ModelChoiceField(
        queryset=EventFormat.objects.all(),
        empty_label='Other',
        required=False,
        label='Format'
    )
    is_digital = forms.ChoiceField(
        choices=[(False, 'In-Person'), (True, 'Online')],
        required=True,
        initial=False,
        label='Event Mode'
    )

    def __init__(self, *args, **kwargs):
        tournament = kwargs.pop('tournament', None)
        playgroup = kwargs.pop('playgroup', None)
        super().__init__(*args, **kwargs)

        if tournament:
            self.fields['name'].initial = tournament.name

        if playgroup:
            self.fields['is_digital'].initial = playgroup.event_default_is_digital
