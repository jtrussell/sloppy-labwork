from django import template
from django.template.defaultfilters import stringfilter
import markdown as md
import nh3
import re


register = template.Library()

SANITIZED_MARKDOWN_ATTRIBUTES = {
    **nh3.ALLOWED_ATTRIBUTES,
    '*': {'class'},
    **{heading: {'id'} for heading in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6')},
}


@register.filter()
@stringfilter
def markdown(value):
    """
    Converts Markdown to sanitized HTML
    """
    rendered_html = md.markdown(
        value,
        extensions=[
            'markdown.extensions.fenced_code',
            'markdown.extensions.toc',
            'markdown.extensions.attr_list',
        ],
        extension_configs={
            'markdown.extensions.toc': {
                'title': 'Contents',
            },
        }
    )
    return nh3.clean(rendered_html, attributes=SANITIZED_MARKDOWN_ATTRIBUTES)


@register.filter()
def editable_by(post, user):
    return post.can_be_edited_by(user)


@register.filter()
def deletable_by(post, user):
    return post.can_be_deleted_by(user)


@register.filter()
@stringfilter
def squeeze(value):
    """
    Removes special characters and collapses whitespace
    """
    return re.sub(r'\W+', ' ', value)
