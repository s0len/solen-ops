"""Sonarr, Plex and Poster Flow over plain HTTP (stdlib only)."""
import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def _get(url, headers, timeout=60):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class Sonarr:
    def __init__(self, url=None, key=None):
        self.url = (url or os.environ['SONARR_URL']).rstrip('/')
        self.key = key or os.environ['SONARR_API_KEY']

    def get(self, path, **params):
        q = ('?' + urllib.parse.urlencode(params)) if params else ''
        return json.loads(_get(f'{self.url}/api/v3/{path}{q}', {'X-Api-Key': self.key, 'Accept': 'application/json'}))

    def series(self):
        return self.get('series')

    def episodes(self, series_id):
        return self.get('episode', seriesId=series_id, includeEpisodeFile='true')

    def imports_since(self, iso):
        return self.get('history/since', date=iso, eventType='downloadFolderImported', includeSeries='true',
                        includeEpisode='true')


class Plex:
    def __init__(self, url=None, token=None):
        self.url = (url or os.environ['PLEX_URL']).rstrip('/')
        self.token = token or os.environ['PLEX_TOKEN']

    def xml(self, path):
        sep = '&' if '?' in path else '?'
        return ET.fromstring(_get(f'{self.url}{path}{sep}X-Plex-Token={self.token}', {'Accept': 'application/xml'}))

    def show_key_from_episode(self, rk):
        node = self.xml(f'/library/metadata/{rk}').find('Video')
        return node.get('grandparentRatingKey') if node is not None else None

    def episode_titles(self, show_key):
        out = {}
        for v in self.xml(f'/library/metadata/{show_key}/allLeaves?includeGuids=1').findall('Video'):
            tvdb = next((g.get('id')[7:] for g in v.findall('Guid') if (g.get('id') or '').startswith('tvdb://')), None)
            hit = {'title': v.get('title'), 'rk': v.get('ratingKey'), 'tvdb': tvdb}
            if tvdb:
                out[('tvdb', tvdb)] = hit
            try:
                out[(int(v.get('parentIndex')), int(v.get('index')))] = hit
            except (TypeError, ValueError):
                continue
        return out


class PosterFlow:
    def __init__(self, url=None, password=None):
        self.url = (url or os.environ['POSTERFLOW_URL']).rstrip('/')
        self.password = password or os.environ['POSTERFLOW_PASSWORD']

    def post(self, path, body):
        req = urllib.request.Request(f'{self.url}{path}', data=json.dumps(body).encode(), method='POST',
                                     headers={'Authorization': f'Bearer {self.password}',
                                              'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b'{}')

    def get(self, path):
        req = urllib.request.Request(f'{self.url}{path}', headers={'Authorization': f'Bearer {self.password}'})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b'{}')

    def sync_artwork_drive(self, target_index):
        return self.post('/api/jobs/idarr-sync', {'sync_target_index': target_index})

    def idarr_run(self, target_index):
        return self.post('/api/jobs/idarr', {'sync_target_index': target_index, 'sync_after_run': False})

    def ignore_title(self, title, year, kind, target_index):
        return self.post('/api/idarr/ignored-titles/add',
                         {'title': title, 'year': year, 'type': kind, 'sync_target_index': target_index})

    def job(self, job_id):
        return self.get(f'/api/jobs/{job_id}')
