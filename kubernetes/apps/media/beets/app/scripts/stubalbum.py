"""Let an album in when what the library has under its name is not a real copy of it.

beets calls an incoming album a duplicate when the library has any album with
the same artist and name, however few of its tracks that album holds and
whatever their format. With `duplicate_action: skip` a single chart track then
keeps the album it came from out of the library, and an MP3 copy keeps the
lossless one out. This turns that skip into "keep both" in two cases:

- what the library has adds up to at most half of the incoming album;
- the incoming album is lossless and everything the library has is lossy.

Nothing already in the library is touched. Active only when BEETS_STUBALBUM=1.
"""

import os

from beets.importer import DuplicateAction
from beets.plugins import BeetsPlugin
from beets.util import displayable_path

SWITCH = "BEETS_STUBALBUM"
LOSSLESS = {"FLAC", "ALAC", "APE", "WavPack", "AIFF", "WAVE", "DSD Stream File"}


def only_loose_tracks(existing, incoming):
    return incoming > 0 and existing * 2 <= incoming


def lossless_over_lossy(existing, incoming):
    """Both arguments are the sets of formats found on each side."""
    return bool(incoming) and bool(existing) and incoming <= LOSSLESS and not existing & LOSSLESS


class StubAlbumPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        if os.environ.get(SWITCH) == "1":
            self.register_listener("import_begin", self.attach)

    def attach(self, session):
        configured = getattr(session, "get_duplicate_action", None)
        if configured is None:
            self._log.warning("kunde inte kopplas in: beets har ändrat dubbletthanteringen")
            return

        def decide(task, found):
            action = configured(task, found)
            if action is not DuplicateAction.SKIP or not task.is_album:
                return action
            existing = [item for album in found for item in album.items()]
            incoming = task.imported_items()
            where = displayable_path(task.paths[0]) if task.paths else "?"
            had = {item.format for item in existing}
            if only_loose_tracks(len(existing), len(incoming)):
                self._log.info(
                    "hela albumet tas in: {} ({} spår, biblioteket har {})",
                    where, len(incoming), len(existing),
                )
                return DuplicateAction.KEEP
            if lossless_over_lossy(had, {item.format for item in incoming}):
                self._log.info(
                    "förlustfri kopia tas in: {} ({} spår, biblioteket har {} i {})",
                    where, len(incoming), len(existing), "/".join(sorted(had)),
                )
                return DuplicateAction.KEEP
            self._log.info(
                "finns redan: {} ({} spår, biblioteket har {})",
                where, len(incoming), len(existing),
            )
            return action

        session.get_duplicate_action = decide
