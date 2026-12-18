import re

_REF = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+")


def parse_ref(text):
    if not _REF.fullmatch(text):
        raise ValueError("invalid reference")
    store, name = text.split("/")
    return store, name
