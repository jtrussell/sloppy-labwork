import hashlib
import json
import re

from django import forms
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.http import urlencode

from decks.models import Deck
from lineups.deck_suggestions import find_lineup_deck_named, looks_like_deck_link
from .models import (
    Form, Question, MAXIMUM_QUESTIONS_PER_FORM, MAXIMUM_CHOICES_PER_QUESTION,
    MAXIMUM_GROUPS_PER_QUESTION, MAXIMUM_GROUPING_ITEMS_PER_QUESTION, MAXIMUM_GROUPING_ITEMS_PER_FORM,
    QUESTION_LABEL_MAX_LENGTH, QUESTION_DESCRIPTION_MAX_LENGTH, CHOICE_MAX_LENGTH,
    TEXT_ANSWER_MAX_LENGTH, ANSWER_SELECTION_SEPARATOR, CSV_SELECTION_DELIMITER,
    describe_selection_limits
)


UUID_PATTERN = '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
DECK_LINK_PATTERN = (
    r'https?://(www\.)?(keyforgegame\.com/deck-details|decksofkeyforge\.com/decks)/'
    + UUID_PATTERN + r'([\/?#].*)?'
)
DECK_LINK_ERROR_MESSAGE = 'Enter a Master Vault or Decks of KeyForge deck link.'
DECK_NAME_NOT_FOUND_ERROR_MESSAGE = (
    'No deck with that name in your lineups. Paste a Master Vault or Decks of KeyForge deck link instead.')
DECK_LINK_PLACEHOLDER = 'https://www.keyforgegame.com/deck-details/...'
DECK_NAME_OR_LINK_PLACEHOLDER = 'Search your lineup decks or paste a link'
DECK_SUGGESTIONS_URL_NAME = 'ghostform:ghostform-deck-suggestions'
DECK_SUGGESTIONS_FIELD_PARAMETER = 'field'
NUMBER_ANSWER_MAX_DIGITS = 20
NUMBER_ANSWER_DECIMAL_PLACES = 6
FILTERABLE_CHOICE_COUNT = 12
INVALID_SELECTION_LIMIT = 0
FORBIDDEN_CHOICE_CHARACTERS = (CSV_SELECTION_DELIMITER, ANSWER_SELECTION_SEPARATOR, '\r')
UNSORTED_GROUP = ''
GROUPING_ITEM_KEY_LENGTH = 12
GROUPING_UNKNOWN_GROUP_ERROR_MESSAGE = 'Some items were placed in a group that no longer exists. Sort them again.'


class DeckLinkField(forms.CharField):
    def __init__(self, *, deck_owner=None, **kwargs):
        self.deck_owner = deck_owner
        self.suggestions_list_id = None
        super().__init__(max_length=TEXT_ANSWER_MAX_LENGTH, **kwargs)

    @property
    def offers_deck_names(self):
        return self.deck_owner is not None and self.deck_owner.is_authenticated

    def widget_attrs(self, widget):
        attrs = super().widget_attrs(widget)
        attrs['placeholder'] = (
            DECK_NAME_OR_LINK_PLACEHOLDER if self.offers_deck_names else DECK_LINK_PLACEHOLDER)
        return attrs

    def suggest_deck_names(self, suggestions_list_id, suggestions_url):
        self.suggestions_list_id = suggestions_list_id
        self.widget.attrs.update({
            'list': suggestions_list_id,
            'autocomplete': 'off',
            'hx-get': suggestions_url,
            'hx-trigger': 'input changed delay:300ms',
            'hx-target': f'#{suggestions_list_id}',
            'hx-swap': 'innerHTML',
            'hx-disabled-elt': 'unset',
        })

    def clean(self, value):
        deck_input = super().clean(value)
        if not deck_input:
            return None
        if re.fullmatch(DECK_LINK_PATTERN, deck_input, flags=re.IGNORECASE):
            return {
                'url': deck_input,
                'deck_id': Deck.get_id_from_master_vault_url(deck_input).lower(),
            }
        if not self.offers_deck_names or looks_like_deck_link(deck_input):
            raise ValidationError(DECK_LINK_ERROR_MESSAGE)
        named_deck = find_lineup_deck_named(self.deck_owner, deck_input)
        if named_deck is None:
            raise ValidationError(DECK_NAME_NOT_FOUND_ERROR_MESSAGE)
        return {
            'url': named_deck.get_mv_url(),
            'deck_id': str(named_deck.id).lower(),
        }


class MultipleAnswerField(forms.MultipleChoiceField):
    widget = forms.CheckboxSelectMultiple

    def __init__(self, *, minimum_selections=None, maximum_selections=None, **kwargs):
        super().__init__(**kwargs)
        self.minimum_selections = minimum_selections
        self.maximum_selections = maximum_selections

    @property
    def has_many_choices(self):
        return len(self.choices) > FILTERABLE_CHOICE_COUNT

    @property
    def selection_limits_description(self):
        return describe_selection_limits(self.minimum_selections, self.maximum_selections)

    def validate(self, value):
        super().validate(value)
        if value and not self._is_within_selection_limits(len(value)):
            raise ValidationError(self.selection_limits_description)

    def _is_within_selection_limits(self, selection_count):
        is_above_minimum = not self.minimum_selections or selection_count >= self.minimum_selections
        is_below_maximum = not self.maximum_selections or selection_count <= self.maximum_selections
        return is_above_minimum and is_below_maximum


def get_grouping_item_key(item):
    return hashlib.sha256(item.encode()).hexdigest()[:GROUPING_ITEM_KEY_LENGTH]


def describe_unsorted_items(unsorted_count):
    verb = 'is' if unsorted_count == 1 else 'are'
    return f'Sort every item into a group. {unsorted_count} {verb} still unsorted.'


class GroupingWidget(forms.Widget):
    template_name = 'ghostform/widgets/grouping.html'
    use_fieldset = True

    def __init__(self, attrs=None):
        super().__init__(attrs)
        self.items = []
        self.groups = []

    def get_item_input_name(self, name, item):
        return f'{name}_{get_grouping_item_key(item)}'

    def value_from_datadict(self, data, files, name):
        submitted_groups = {
            item: data.get(self.get_item_input_name(name, item)) for item in self.items}
        return {item: group for item, group in submitted_groups.items() if group}

    def format_value(self, value):
        return value if isinstance(value, dict) else {}

    def use_required_attribute(self, initial):
        return False

    def id_for_label(self, id_):
        return ''

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        widget_context = context['widget']
        field_id = widget_context['attrs'].get('id') or name
        zones = self._build_zones(name, field_id, widget_context['value'])
        unsorted_count = len(zones[0]['entries'])
        widget_context.update({
            'groups': self.groups,
            'zones': zones,
            'item_count': len(self.items),
            'sorted_count': len(self.items) - unsorted_count,
        })
        return context

    def _build_zones(self, name, field_id, group_by_item):
        zones = [
            {
                'group': group,
                'title': group or 'Unsorted',
                'title_id': f'{field_id}_zone_{zone_number}',
                'is_unsorted': group == UNSORTED_GROUP,
                'entries': [],
            }
            for zone_number, group in enumerate([UNSORTED_GROUP, *self.groups])
        ]
        zones_by_group = {zone['group']: zone for zone in zones}
        for position, item in enumerate(self.items):
            zone = zones_by_group.get(group_by_item.get(item), zones_by_group[UNSORTED_GROUP])
            zone['entries'].append({
                'label': item,
                'position': position,
                'name': self.get_item_input_name(name, item),
                'id': self.get_item_input_name(field_id, item),
            })
        return zones


class GroupingField(forms.Field):
    widget = GroupingWidget

    def __init__(self, *, items, groups, **kwargs):
        super().__init__(**kwargs)
        self.items = list(items)
        self.groups = list(groups)
        self.widget.items = self.items
        self.widget.groups = self.groups

    def to_python(self, value):
        return dict(value or {})

    def validate(self, group_by_item):
        if any(group not in self.groups for group in group_by_item.values()):
            raise ValidationError(GROUPING_UNKNOWN_GROUP_ERROR_MESSAGE)
        unsorted_count = len(self.items) - len(group_by_item)
        if self.required and unsorted_count:
            raise ValidationError(describe_unsorted_items(unsorted_count), code='required')

    def clean(self, value):
        return super().clean(value) or None


def build_question_field(question, is_required, deck_owner=None):
    common_options = {
        'label': question.label,
        'help_text': question.description,
        'required': is_required,
    }
    answer_type = question.answer_type
    if answer_type == Question.AnswerType.NUMBER:
        return forms.DecimalField(
            max_digits=NUMBER_ANSWER_MAX_DIGITS,
            decimal_places=NUMBER_ANSWER_DECIMAL_PLACES,
            widget=forms.NumberInput(attrs={'step': 'any'}),
            **common_options)
    if answer_type == Question.AnswerType.DECK_LINK:
        return DeckLinkField(deck_owner=deck_owner, **common_options)
    if answer_type == Question.AnswerType.MULTIPLE_CHOICE and question.allows_multiple_answers:
        return MultipleAnswerField(
            choices=[(choice, choice) for choice in question.choices],
            minimum_selections=question.minimum_selections,
            maximum_selections=question.maximum_selections,
            **common_options)
    if answer_type == Question.AnswerType.MULTIPLE_CHOICE:
        choices = [('', 'Choose…')] + [(choice, choice)
                                       for choice in question.choices]
        return forms.ChoiceField(choices=choices, **common_options)
    if answer_type == Question.AnswerType.CHECKBOX:
        return forms.BooleanField(**{**common_options, 'required': False})
    if answer_type == Question.AnswerType.GROUPING:
        return GroupingField(items=question.items, groups=question.choices, **common_options)
    return forms.CharField(max_length=TEXT_ANSWER_MAX_LENGTH, **common_options)


class ResponseForm(forms.Form):
    def __init__(self, *args, ghostform, questions=None, all_optional=False, deck_owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ghostform = ghostform
        self.questions = list(
            ghostform.get_active_questions() if questions is None else questions)
        for question in self.questions:
            is_required = question.is_required and not all_optional
            field_name = question.get_field_name()
            question_field = build_question_field(question, is_required, deck_owner)
            self.fields[field_name] = question_field
            if isinstance(question_field, DeckLinkField) and question_field.offers_deck_names:
                self._suggest_deck_names_for(field_name)

    def _suggest_deck_names_for(self, field_name):
        bound_field = self[field_name]
        suggestions_query = urlencode({DECK_SUGGESTIONS_FIELD_PARAMETER: bound_field.html_name})
        bound_field.field.suggest_deck_names(
            suggestions_list_id=f'{bound_field.auto_id}_suggestions',
            suggestions_url=f'{reverse(DECK_SUGGESTIONS_URL_NAME)}?{suggestions_query}',
        )

    def save_response(self, user, context=(), context_key=''):
        return self.ghostform.record_response(self, user, context, context_key)

    def save_answers_to(self, response):
        return self.ghostform.replace_response_answers(response, self)

    def prefill_from(self, response):
        answers_by_question_id = {answer.question_id: answer for answer in response.answers.all()}
        for question in self.questions:
            answer = answers_by_question_id.get(question.id)
            if answer is not None:
                self.initial[question.get_field_name()] = question.get_initial_value(answer)

    def get_answer_fields(self):
        answer_fields = []
        for question in self.questions:
            fields = question.get_answer_fields(
                self.cleaned_data.get(question.get_field_name()))
            if fields is not None:
                answer_fields.append({'question': question, **fields})
        return answer_fields

    def has_any_answer(self):
        for question in self.questions:
            cleaned_value = self.cleaned_data.get(question.get_field_name())
            if cleaned_value is None or cleaned_value == '' or cleaned_value is False or cleaned_value == []:
                continue
            return True
        return False

    def get_error_summary(self):
        return '; '.join(
            f'{self.fields[field_name].label}: {" ".join(errors)}'
            for field_name, errors in self.errors.items()
            if field_name in self.fields
        )


class FormDetailsForm(forms.ModelForm):
    class Meta:
        model = Form
        fields = ['title', 'description']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
        }
        help_texts = {'description': 'Optional. Shown above the questions.'}


class QuestionsPayloadForm(forms.Form):
    questions_payload = forms.CharField(widget=forms.HiddenInput)

    def clean_questions_payload(self):
        try:
            raw_entries = json.loads(self.cleaned_data['questions_payload'])
        except (TypeError, ValueError):
            raise ValidationError('The question list could not be read.')

        if not isinstance(raw_entries, list):
            raise ValidationError('The question list could not be read.')
        if len(raw_entries) > MAXIMUM_QUESTIONS_PER_FORM:
            raise ValidationError(
                f'A form can have at most {MAXIMUM_QUESTIONS_PER_FORM} questions.')

        question_entries = []
        errors = []
        for position, raw_entry in enumerate(raw_entries, start=1):
            entry, entry_errors = self._clean_question_entry(raw_entry)
            errors.extend(f'Question {position}: {error}' for error in entry_errors)
            question_entries.append(entry)

        submitted_question_ids = [
            entry['id'] for entry in question_entries if entry and entry['id'] is not None]
        if len(submitted_question_ids) != len(set(submitted_question_ids)):
            errors.append('The question list could not be read.')

        grouping_item_count = sum(
            len(entry['items']) for entry in question_entries
            if entry and entry['answer_type'] == Question.AnswerType.GROUPING)
        if grouping_item_count > MAXIMUM_GROUPING_ITEMS_PER_FORM:
            errors.append(
                f'A form can have at most {MAXIMUM_GROUPING_ITEMS_PER_FORM} grouping items in total.')

        if errors:
            raise ValidationError(errors)
        return question_entries

    def _clean_question_entry(self, raw_entry):
        if not isinstance(raw_entry, dict):
            return None, ['could not be read.']

        entry = {
            'id': self._parse_question_id(raw_entry.get('id')),
            'label': str(raw_entry.get('label') or '').strip(),
            'description': str(raw_entry.get('description') or '').strip(),
            'answer_type': raw_entry.get('answer_type'),
            'is_required': bool(raw_entry.get('is_required')),
            'choices': self._parse_choices(raw_entry.get('choices')),
            'items': self._parse_choices(raw_entry.get('items')),
            'allows_multiple_answers': bool(raw_entry.get('allows_multiple_answers')),
            'minimum_selections': self._parse_selection_limit(raw_entry.get('minimum_selections')),
            'maximum_selections': self._parse_selection_limit(raw_entry.get('maximum_selections')),
        }

        errors = []
        if not entry['label']:
            errors.append('enter the question text.')
        elif len(entry['label']) > QUESTION_LABEL_MAX_LENGTH:
            errors.append(
                f'question text must be {QUESTION_LABEL_MAX_LENGTH} characters or fewer.')
        if len(entry['description']) > QUESTION_DESCRIPTION_MAX_LENGTH:
            errors.append(
                f'description must be {QUESTION_DESCRIPTION_MAX_LENGTH} characters or fewer.')
        if entry['answer_type'] not in Question.AnswerType.values:
            errors.append('choose an answer type.')
        if entry['answer_type'] == Question.AnswerType.MULTIPLE_CHOICE:
            errors.extend(self._get_choice_errors(entry['choices']))
            if entry['allows_multiple_answers']:
                errors.extend(self._get_selection_limit_errors(entry))
        if entry['answer_type'] == Question.AnswerType.GROUPING:
            errors.extend(self._get_choice_errors(
                entry['items'], noun='item', maximum_count=MAXIMUM_GROUPING_ITEMS_PER_QUESTION))
            errors.extend(self._get_choice_errors(
                entry['choices'], noun='group', maximum_count=MAXIMUM_GROUPS_PER_QUESTION))
        return entry, errors

    @staticmethod
    def _parse_question_id(question_id):
        try:
            return int(question_id)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_selection_limit(raw_limit):
        if raw_limit is None or str(raw_limit).strip() == '':
            return None
        try:
            return int(str(raw_limit).strip())
        except ValueError:
            return INVALID_SELECTION_LIMIT

    @staticmethod
    def _get_selection_limit_errors(entry):
        selection_limits = [
            limit for limit in (entry['minimum_selections'], entry['maximum_selections']) if limit is not None]
        if any(limit < 1 for limit in selection_limits):
            return ['selection limits must be whole numbers of 1 or more.']
        errors = []
        if any(limit > len(entry['choices']) for limit in selection_limits):
            errors.append("selection limits can't be more than the number of options.")
        if len(selection_limits) == 2 and entry['minimum_selections'] > entry['maximum_selections']:
            errors.append("the minimum can't be more than the maximum.")
        return errors

    @staticmethod
    def _parse_choices(raw_choices):
        if not isinstance(raw_choices, list):
            return []
        stripped_choices = (str(choice).strip() for choice in raw_choices)
        return [choice for choice in stripped_choices if choice]

    @staticmethod
    def _get_choice_errors(choices, noun='option', maximum_count=MAXIMUM_CHOICES_PER_QUESTION):
        errors = []
        if not choices:
            errors.append(f'add at least one {noun}.')
        if len(choices) > maximum_count:
            errors.append(
                f'a question can have at most {maximum_count} {noun}s.')
        if any(len(choice) > CHOICE_MAX_LENGTH for choice in choices):
            errors.append(
                f'{noun}s must be {CHOICE_MAX_LENGTH} characters or fewer.')
        if any(character in choice for choice in choices for character in FORBIDDEN_CHOICE_CHARACTERS):
            errors.append(f'{noun}s can\'t contain semicolons or line breaks.')
        folded_choices = [choice.casefold() for choice in choices]
        if len(folded_choices) != len(set(folded_choices)):
            errors.append(f'{noun}s must be unique.')
        return errors
