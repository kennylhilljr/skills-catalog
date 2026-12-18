import re


def slugify(text, max_len=None):
    slug = re.sub(r" +", "-", text.lower())
    if max_len is not None:
        slug = slug[:max_len]
    return slug
