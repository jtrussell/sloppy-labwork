import textwrap
from dataclasses import dataclass

from django.templatetags.static import static


@dataclass(frozen=True)
class PostExample:
    title: str
    source: str
    description: str = ''


def _example(title, source, description=''):
    return PostExample(title, textwrap.dedent(source).strip(), description)


def _text_examples():
    return (
        _example('Paragraphs', '''
            Leave a blank line between paragraphs.

            A single line break
            stays in the same paragraph.
        '''),
        _example('Emphasis', '''
            Use *italics*, **bold** or ***both***.

            Cross out <del>old news</del>.
        '''),
        _example('Headings', '''
            ## Section

            ### Subsection

            #### Smaller subsection
        ''', 'The post title is the page heading, so start at ##.'),
        _example('Links', '''
            Read the [lab notes](/posts/) or visit <https://keyforging.com>.
        '''),
        _example('Quotes', '''
            > Call your house, then play to win.
        '''),
        _example('Divider', '''
            Before the break

            ---

            After the break
        '''),
    )


def _list_and_code_examples():
    return (
        _example('Bulleted list', '''
            - Archon
            - Sealed
                - Best of one
                - Best of three
        ''', 'Indent nested items by four spaces. Leave a blank line before the list.'),
        _example('Numbered list', '''
            1. Submit your decks
            2. Ban one
            3. Play
        '''),
        _example('Inline code', '''
            Type `/ladder` in Discord.
        '''),
        _example('Code block', '''
            ```python
            keys_forged = 3
            print(keys_forged)
            ```
        '''),
    )


def _image_examples():
    sample_image = static('design_system/sample-image.svg')
    dark_artwork = static('design_system/dark-artwork.svg')
    light_artwork = static('design_system/light-artwork.svg')
    return (
        _example('Image', f'''
            ![Match flow diagram]({sample_image})
        ''', 'The text in square brackets describes the image for screen readers.'),
        _example('Image with a caption', f'''
            ![Match flow diagram]({sample_image})

            How a match is played
            {{: .caption }}
        '''),
        _example('Dark artwork on a transparent background', f'''
            ![Match flow diagram]({dark_artwork}){{: .img-on-light }}
        ''', 'The backdrop stays the same in every theme.'),
        _example('Artwork that includes white areas', f'''
            ![Match flow diagram]({dark_artwork}){{: .img-on-white }}
        ''', 'Pure white, so white parts of the image blend in.'),
        _example('Light artwork on a transparent background', f'''
            ![Match flow diagram]({light_artwork}){{: .img-on-dark }}
        '''),
    )


def _extra_examples():
    return (
        _example('Callout', '''
            Registration closes on Friday.
            {: .note }
        ''', 'Put the class on the line directly below the paragraph.'),
        _example('Table of contents', '''
            [TOC]

            ## Format

            Best of three.

            ## Prizes

            Bragging rights.
        ''', 'Built from the headings in the post.'),
    )


def post_example_groups():
    return (
        ('Text', _text_examples()),
        ('Lists and code', _list_and_code_examples()),
        ('Images', _image_examples()),
        ('Extras', _extra_examples()),
    )
