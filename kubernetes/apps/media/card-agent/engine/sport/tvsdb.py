"""tvsportsdb API client (stdlib only): read shows, upload an image the way the web editor does."""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from rules import Transient


class ApiError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f'tvsportsdb answered {status}: {detail[:200]}')
        self.status = status


class QuotaSpent(ApiError, Transient):
    """The account has used its uploads for today."""


class Unreachable(ApiError, Transient):
    """tvsportsdb is down or restarting."""


class TVSportsDB:
    logins = {}
    quota = (0.0, None)

    @classmethod
    def uploads_left(cls):
        """Uploads left today, or None when it is not known (a new day, or nothing uploaded yet)."""
        until, left = cls.quota
        return left if time.time() < until else None

    @staticmethod
    def note_quota(headers, left=None):
        left = headers.get('X-Upload-Daily-Remaining') if left is None else left
        if left is not None:
            TVSportsDB.quota = float(headers.get('X-Upload-Quota-Reset') or time.time() + int(headers.get('Retry-After') or 3600)), int(left)

    def __init__(self, url=None, email=None, password=None):
        self.url = (url or os.environ['TVSPORTSDB_URL']).rstrip('/')
        self.email = email or os.environ.get('TVSPORTSDB_EMAIL')
        self.password = password or os.environ.get('TVSPORTSDB_PASSWORD')

    def call(self, method, path, body=None, headers=None, auth=False, tries=3):
        headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        for n in range(tries):
            if auth:
                headers['Authorization'] = f'Bearer {self.login()}'
            req = urllib.request.Request(self.url + path, data=body, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    raw = r.read()
                    self.note_quota(r.headers)
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as ex:
                if ex.code == 401 and auth and n == 0:
                    self.logins.pop((self.url, self.email), None)
                    continue
                detail = ex.read().decode(errors='replace')
                if ex.code == 429 and 'Daily upload' in detail:
                    self.note_quota(ex.headers, 0)
                    raise QuotaSpent(ex.code, detail) from None
                if ex.code == 429 and n + 1 < tries:
                    time.sleep(min(int(ex.headers.get('Retry-After') or 5), 60))
                    continue
                raise (Unreachable if ex.code in (502, 503, 504) else ApiError)(ex.code, detail) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as ex:
                raise Unreachable(0, str(ex) or type(ex).__name__) from None
        raise ApiError(0, 'no answer')

    def login(self):
        """One login serves every client in the process: tvsportsdb allows five logins a minute."""
        token, at = self.logins.get((self.url, self.email), (None, 0))
        if token and time.time() - at < 1200:
            return token
        if not (self.email and self.password):
            raise ApiError(0, 'no login configured (TVSPORTSDB_EMAIL, TVSPORTSDB_PASSWORD)')
        r = self.call('POST', '/auth/login', {'email': self.email, 'password': self.password}, tries=1)
        if not r.get('access_token'):
            raise ApiError(0, 'login needs a second factor; the agent account must not use 2FA')
        self.logins[(self.url, self.email)] = r['access_token'], time.time()
        return r['access_token']

    def shows(self):
        return self.call('GET', '/shows?limit=500')['items']

    def show(self, slug):
        return self.call('GET', f'/shows/{urllib.parse.quote(slug)}')

    def season(self, slug, number):
        """The season as it is now: show() is answered from a cache that can be five minutes old."""
        try:
            return self.call('GET', f'/shows/{urllib.parse.quote(slug)}/seasons/{number}')
        except ApiError as ex:
            if ex.status != 404:
                raise
            return None

    def episodes(self, slug, season):
        out = []
        while True:
            r = self.call('GET', f'/shows/{slug}/seasons/{season}/episodes?limit=100&skip={len(out)}')
            out += r['items']
            if not r['items'] or len(out) >= r.get('total', 0):
                return out

    def path(self, slug, season, episode=None):
        if season is None:
            return f'/shows/{slug}'
        p = f'/shows/{slug}/seasons/{season}'
        return p if episode is None else f'{p}/episodes/{episode}'

    def set_image(self, kind, row_id, slug, season, episode, data, filename, expect_version):
        """Upload under the numeric id, then PUT url_poster: only the PUT writes a revision and locks the field."""
        if self.uploads_left() == 0:
            raise QuotaSpent(429, 'no uploads left today')
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (('entity_type', kind), ('entity_id', str(row_id)), ('media_type', 'poster')):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                     'Content-Type: image/jpeg\r\n\r\n'.encode() + data + f'\r\n--{boundary}--\r\n'.encode())
        up = self.call('POST', '/media/upload', b''.join(parts),
                       {'Content-Type': f'multipart/form-data; boundary={boundary}'}, auth=True)
        p = self.path(slug, season, episode)
        locked = self.call('GET', p + '/locked-fields', auth=True).get('locked_fields') or [] if kind == 'season' else None
        self.call('PUT', p, {'url_poster': up['url'], 'version': expect_version}, auth=True)
        if kind == 'season' and 'url_poster' not in locked:
            self.call('POST', p + '/unlock-fields', {'fields': ['url_poster']}, auth=True)
        return up['url']
