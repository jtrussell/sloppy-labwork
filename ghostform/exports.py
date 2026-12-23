import csv
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element, SubElement, tostring

from django.utils import timezone

from .models import ANSWER_SELECTION_SEPARATOR, CSV_SELECTION_DELIMITER, Question, parse_grouping_answer


SPREADSHEET_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')
REMOVED_GROUPING_ITEM_SUFFIX = ' (removed)'


def make_spreadsheet_safe(value):
    if not isinstance(value, str) or not value.startswith(SPREADSHEET_FORMULA_PREFIXES):
        return value
    try:
        Decimal(value)
        return value
    except InvalidOperation:
        return "'" + value


def format_export_timestamp(value):
    return timezone.localtime(value).strftime('%Y-%m-%d %H:%M:%S')


def get_context_labels(responses):
    context_labels = []
    for response in responses:
        for item in response.context:
            label = item.get('label')
            if label and label not in context_labels:
                context_labels.append(label)
    return context_labels


def find_removed_grouping_items(questions, responses):
    grouping_questions_by_id = {
        question.id: question for question in questions
        if question.answer_type == Question.AnswerType.GROUPING
    }
    removed_items_by_question_id = {question_id: set() for question_id in grouping_questions_by_id}
    for response in responses:
        for answer in response.answers.all():
            question = grouping_questions_by_id.get(answer.question_id)
            if question is not None:
                removed_items_by_question_id[question.id].update(
                    set(parse_grouping_answer(answer.value)) - set(question.items))
    return {
        question_id: sorted(removed_items)
        for question_id, removed_items in removed_items_by_question_id.items()
    }


class QuestionColumns:
    def __init__(self, questions, responses):
        self.questions = questions
        self.removed_grouping_items_by_question_id = find_removed_grouping_items(questions, responses)

    def headers(self):
        return [header for question in self.questions for header in self.headers_for(question)]

    def cells_for(self, response):
        answers_by_question_id = get_answers_by_question_id(response)
        return [
            cell
            for question in self.questions
            for cell in self.answer_cells_for(question, answers_by_question_id.get(question.id))
        ]

    def feed_answers_for(self, response):
        answers_by_question_id = get_answers_by_question_id(response)
        return [
            feed_answer
            for question in self.questions
            for feed_answer in self.feed_answers_for_question(
                question, answers_by_question_id.get(question.id))
        ]

    def grouping_columns_for(self, question):
        removed_items = self.removed_grouping_items_by_question_id[question.id]
        return [
            *((item, f'[{item}]') for item in question.items),
            *((item, f'[{item}]{REMOVED_GROUPING_ITEM_SUFFIX}') for item in removed_items),
        ]

    def headers_for(self, question):
        label = f'{question.label} (archived)' if question.is_archived else question.label
        if question.answer_type == Question.AnswerType.DECK_LINK:
            return [label, f'{label} (Deck ID)']
        if question.answer_type == Question.AnswerType.GROUPING:
            return [f'{label} {item_title}' for _, item_title in self.grouping_columns_for(question)]
        return [label]

    def answer_cells_for(self, question, answer):
        value = answer.value if answer else ''
        if question.answer_type == Question.AnswerType.DECK_LINK:
            return [value, get_feed_deck_id(answer)]
        if question.answer_type == Question.AnswerType.MULTIPLE_CHOICE:
            return [CSV_SELECTION_DELIMITER.join(value.split(ANSWER_SELECTION_SEPARATOR))]
        if question.answer_type == Question.AnswerType.GROUPING:
            group_by_item = parse_grouping_answer(value)
            return [group_by_item.get(item, '') for item, _ in self.grouping_columns_for(question)]
        return [value]

    def feed_answers_for_question(self, question, answer):
        if question.answer_type != Question.AnswerType.GROUPING:
            return [build_feed_answer(question, answer)]
        group_by_item = parse_grouping_answer(answer.value if answer else '')
        return [
            {
                'question': f'{question.label} {item_title}',
                'is_archived': question.is_archived,
                'value': group_by_item.get(item, ''),
                'deck_id': '',
            }
            for item, item_title in self.grouping_columns_for(question)
        ]


def get_answers_by_question_id(response):
    if response is None:
        return {}
    return {answer.question_id: answer for answer in response.answers.all()}


def write_responses_csv(form, output):
    questions = form.get_questions_for_export()
    responses = list(
        form.responses.select_related('user').prefetch_related('answers').order_by('submitted_on', 'id'))
    context_labels = get_context_labels(responses)
    has_linked_responses = any(response.context_key for response in responses)

    header = ['Submitted at', 'User', *context_labels]
    if has_linked_responses:
        header.append('Linked record removed')
    question_columns = QuestionColumns(questions, responses)
    header.extend(question_columns.headers())

    writer = csv.writer(output)
    writer.writerow([make_spreadsheet_safe(cell) for cell in header])

    for response in responses:
        context_values = {item.get('label'): item.get('value') for item in response.context}

        row = [
            format_export_timestamp(response.submitted_on),
            response.user.username if response.user else '',
        ]
        row.extend(context_values.get(label, '') for label in context_labels)
        if has_linked_responses:
            row.append('Yes' if response.is_context_removed else '')
        row.extend(question_columns.cells_for(response))

        writer.writerow([make_spreadsheet_safe('' if cell is None else cell) for cell in row])


def get_feed_answer_value(question, answer):
    value = answer.value if answer else ''
    if question.answer_type == Question.AnswerType.MULTIPLE_CHOICE:
        return CSV_SELECTION_DELIMITER.join(value.split(ANSWER_SELECTION_SEPARATOR))
    return value


def get_feed_deck_id(answer):
    return str(answer.deck_id) if answer and answer.deck_id else ''


def build_feed_answer(question, answer):
    return {
        'question': question.label,
        'is_archived': question.is_archived,
        'value': get_feed_answer_value(question, answer),
        'deck_id': get_feed_deck_id(answer),
    }


def build_feed_context_item(item):
    value = item.get('value')
    return {
        'label': item.get('label') or '',
        'value': '' if value is None else value,
    }


def build_responses_feed(form):
    questions = form.get_questions_for_export()
    responses = list(form.responses.select_related('user').prefetch_related(
        'answers').order_by('submitted_on', 'id'))
    question_columns = QuestionColumns(questions, responses)

    feed_responses = []
    for response in responses:
        feed_responses.append({
            'submitted_on': response.submitted_on.isoformat(),
            'user': response.user.username if response.user else '',
            'is_context_removed': response.is_context_removed,
            'context': [build_feed_context_item(item) for item in response.context],
            'answers': question_columns.feed_answers_for(response),
        })

    return {
        'code': form.code,
        'title': form.title,
        'responses': feed_responses,
    }


def render_responses_feed_xml(feed):
    root = Element('form')
    SubElement(root, 'code').text = feed['code']
    SubElement(root, 'title').text = feed['title']

    responses_elem = SubElement(root, 'responses')
    for feed_response in feed['responses']:
        response_elem = SubElement(responses_elem, 'response')
        SubElement(response_elem, 'submitted_on').text = feed_response['submitted_on']
        SubElement(response_elem, 'user').text = feed_response['user']
        SubElement(response_elem, 'is_context_removed').text = str(
            feed_response['is_context_removed']).lower()

        context_elem = SubElement(response_elem, 'context')
        for item in feed_response['context']:
            item_elem = SubElement(context_elem, 'item')
            SubElement(item_elem, 'label').text = str(item['label'])
            SubElement(item_elem, 'value').text = str(item['value'])

        answers_elem = SubElement(response_elem, 'answers')
        for answer in feed_response['answers']:
            answer_elem = SubElement(answers_elem, 'answer')
            SubElement(answer_elem, 'question').text = answer['question']
            SubElement(answer_elem, 'is_archived').text = str(answer['is_archived']).lower()
            SubElement(answer_elem, 'value').text = answer['value']
            SubElement(answer_elem, 'deck_id').text = answer['deck_id']

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(root, encoding='unicode')
