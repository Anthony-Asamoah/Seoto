import json
import posixpath

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils.text import slugify

from domains.onboarding.uploads import brand_folder, console_link, file_link, is_s3, uploaded_name
from infrastructure.utils.email import send_branded_email

PARTS = {
    'about': 'Our story', 'menu': 'Menu or price list', 'gallery': 'Photo gallery', 'packages': 'Packages',
    'testimonials': 'Customer reviews', 'locations': 'Locations and hours', 'faq': 'Common questions',
    'enquiries': 'Contact form',
}
# list key -> (heading, component that must be picked, {field: label})
LISTS = {
    'values': ('Promises', 'about', {'title': 'Promise', 'body': 'About it'}),
    'menu': ('Menu or price list', 'menu', {'name': 'Item', 'price': 'Price', 'description': 'Description'}),
    'packages': ('Packages', 'packages', {'name': 'Package', 'price_label': 'Price', 'includes': 'Includes'}),
    'testimonials': ('Customer reviews', 'testimonials',
                     {'name': 'Customer', 'location': 'From', 'comment': 'Said', 'rating': 'Stars'}),
    'locations': ('Locations', 'locations', {'name': 'Branch', 'address': 'Address', 'hours': 'Hours', 'phone': 'Phone'}),
    'faq': ('Common questions', 'faq', {'question': 'Question', 'answer': 'Answer'}),
}
MAX_ROWS, MAX_GALLERY = 30, 8


def _text(value):
    return value.strip()[:3000] if isinstance(value, str) else ''


def _dicts(value, limit):
    return [row for row in value[:limit] if isinstance(row, dict)] if isinstance(value, list) else []


def _sections(data, picked):
    """[(heading, [[(label, value), ...], ...])], answered things only."""
    def block(heading, *rows):
        rows = [[(label, value) for label, value in row if value] for row in rows]
        return (heading, [row for row in rows if row])

    def pairs(*items):
        return [(label, _text(data.get(key))) for label, key in items]

    sections = [
        block('The business', pairs(('Name', 'brand_name'), ('What they do', 'description'), ('Headline', 'hero_title'))),
        block('Contact', pairs(('Phone', 'phone'), ('WhatsApp', 'whatsapp'), ('Email', 'email'), ('City', 'city'),
                               ('Address', 'address'), ('Instagram', 'instagram'), ('Facebook', 'facebook'))),
        block('The site', [('Parts', ', '.join(PARTS[p] for p in picked)), ('Colours', _text(data.get('theme')))]),
    ]
    if 'about' in picked:
        sections.append(block('Their story', pairs(('Story', 'story'), ('Signed', 'signature'))))
    for key, (heading, part, fields) in LISTS.items():
        if part in picked:
            rows = []
            for row in _dicts(data.get(key), MAX_ROWS):
                if any(_text(value) for name, value in row.items() if name != 'rating'):
                    rows.append([(label, _text(row.get(name))) for name, label in fields.items()])
            sections.append(block(heading, *rows))
    if 'enquiries' in picked:
        sections.append(block('Reasons to get in touch', pairs(('Reasons', 'subjects'))))
    sections.append(block('Anything else', pairs(('Notes', 'notes'))))
    return [section for section in sections if section[1]]


def _link_files(data, picked):
    """Swap each upload token in `data` for a lasting link; returns how many there were."""
    places = [(data, 'logo'), (data, 'hero'), (data, 'hero_video')]
    if 'about' in picked:
        places.append((data, 'story_photo'))
    if 'gallery' in picked:
        places += [(item, 'video' if item.get('video') else 'src') for item in _dicts(data.get('gallery'), MAX_GALLERY)]

    count = 0
    for holder, key in places:
        if holder.get(key):
            holder[key] = file_link(uploaded_name(holder[key]))
            count += 1
    return count


def email_answers(data):
    """One readable email pointing at their folder and at the answers `studio.py import` takes."""
    components = data.get('components') if isinstance(data.get('components'), list) else []
    picked = [part for part in PARTS if part in components]
    brand = ' '.join(_text(data['brand_name']).split())[:120]
    file_count = _link_files(data, picked)
    folder = brand_folder(brand)
    answers = default_storage.save(
        f"{folder}/{folder.split('/')[1]}-website-answers.txt", ContentFile(json.dumps(data).encode()))

    send_branded_email(
        f'New website request: {brand}',
        'emails/onboarding_answers.html',
        {
            'brand': brand, 'email': data['email'], 'phone': _text(data.get('phone')),
            'sections': _sections(data, picked), 'file_count': file_count, 'answers_url': file_link(answers),
            'folder': posixpath.join(getattr(default_storage, 'location', '') if is_s3() else '', folder),
            'folder_url': console_link(folder),
        },
        settings.ONBOARDING_EMAIL,
        reply_to=[data['email']],
    )
