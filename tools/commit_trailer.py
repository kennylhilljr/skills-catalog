"""The co-author trailer on every automated commit (FRS-12, FRS-24, BMP-1, BMP-3).

Python 3.9+, standard library only. Importing has no side effects.
"""

TRAILER = 'Co-authored-by: Kenny <29928292+kennylhilljr@users.noreply.github.com>'


def with_trailer(message):
    """`message` ending in a blank line and exactly one `TRAILER`.

    The first line is never changed. Copies of the trailer already at the end
    are replaced, so applying this twice gives the same result.
    """
    lines = message.rstrip('\r\n').split('\n')
    while len(lines) > 1 and lines[-1].strip() in ('', TRAILER):
        lines.pop()
    return '\n'.join(lines) + '\n\n' + TRAILER
