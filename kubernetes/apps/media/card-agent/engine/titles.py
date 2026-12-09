"""Episode title rules shared by the worker and its tests (stdlib only)."""
import re
import unicodedata

GENERIC_RE = re.compile(r'^(avsnitt|episod|episode|ep\.?|afsnit|jakso|folge|del|part|chapter)\s*\d+$', re.I)
PENDING_RE = re.compile(r'^(tba|tbd|tbc|to be announced|n/?a)$', re.I)


def clean(title):
    return unicodedata.normalize('NFC', (title or '').strip())


def state(title):
    t = clean(title)
    if not t or PENDING_RE.match(t):
        return 'pending'
    if GENERIC_RE.match(t):
        return 'generic'
    return 'ok'
