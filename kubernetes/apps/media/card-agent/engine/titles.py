"""Episode title rules shared by the worker and its tests (stdlib only)."""
import re
import unicodedata

WORDS = ('one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|'
         'eighteen|nineteen|twenty|ett|en|två|tre|fyra|fem|sex|sju|åtta|nio|tio|elva|tolv|tretton|fjorton|femton|sexton|'
         'sjutton|arton|nitton|tjugo')
GENERIC_RE = re.compile(r'^(avsnitt|episod|episode|ep\.?|afsnit|jakso|folge|del|part|chapter)\s*(\d+|(' + WORDS + r'))$', re.I)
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


def resolve(source, sonarr, plex=None):
    title = clean(plex if source == 'plex' else sonarr)
    st = state(title)
    if source == 'plex' and st == 'generic' and state(sonarr) == 'pending':
        st = 'pending'
    return title, st
