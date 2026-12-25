"""Per-session rules from a family's sport.json, and a GET that tells an outage from a real error."""
import re
import urllib.error
import urllib.request


class Transient(RuntimeError):
    """The other side is busy or down: try again later, never hold the item for a person."""


def fetch(url, limit=30 * 1024 * 1024, agent='Mozilla/5.0 (sport-agent)'):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': agent}), timeout=60) as r:
            return r.read(limit)
    except urllib.error.HTTPError as ex:
        kind = Transient if ex.code == 429 or ex.code >= 500 else RuntimeError
        raise kind(f'{url.split("/")[2]} answered {ex.code}') from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as ex:
        raise Transient(f'{url.split("/")[2]}: {type(ex).__name__}') from None


def session(cfg, title):
    for rule in cfg.get('sessions') or []:
        if re.search(rule['match'], title or '', re.I):
            return rule
    return {}
