"""Each xdist worker notes the attempt it is on and the results it could not send
yet, so that the master can still report them when the worker dies."""
import hashlib
import json
import os
import shutil
import tempfile


def create_folder():
    try:
        return tempfile.mkdtemp(prefix="m00nreport-")
    except OSError:
        return None


def remove_folder(folder):
    if folder:
        shutil.rmtree(folder, ignore_errors=True)


def unsent_results(folder):
    """What the workers could not send, each worker's in the order it came."""
    try:
        names = sorted(n for n in os.listdir(folder) if n.startswith("unsent-")) if folder else []
    except OSError:
        return []
    bodies = [_load(os.path.join(folder, name)) for name in names]
    return [body for body in bodies if isinstance(body, dict)]


class Journal:
    """The notes of one worker. Without a folder it can use, it keeps nothing."""

    def __init__(self, folder=None, worker_id=None):
        self._folder = folder
        self._worker_id = worker_id
        self._kept = 0
        self._path = os.path.join(folder, f"{worker_id}.json") if folder else None

    def write(self, note):
        _save(self._path, note)

    def read(self):
        """The last note, or {} when there is none."""
        note = _load(self._path)
        return note if isinstance(note, dict) else {}

    def keep_unsent(self, body):
        """Keeps a result until it is sent. Returns what forget_unsent() takes."""
        if not self._folder:
            return None
        self._kept += 1
        path = os.path.join(self._folder, f"unsent-{self._worker_id}-{self._kept:07d}.json")
        _save(path, body)
        return path

    def forget_unsent(self, path):
        try:
            if path:
                os.remove(path)
        except OSError:
            pass

    def mark_crashed(self, nodeid, next_retry):
        """Shared by all workers: any of them may be given the test again."""
        _save(self._crash_path(nodeid), next_retry)

    def next_retry(self, nodeid):
        retry = _load(self._crash_path(nodeid))
        return retry if isinstance(retry, int) else 0

    def _crash_path(self, nodeid):
        if not self._folder:
            return None
        digest = hashlib.sha1(nodeid.encode("utf-8", "replace"), usedforsecurity=False)
        return os.path.join(self._folder, f"crashed-{digest.hexdigest()}.json")


def _save(path, value):
    try:
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(value, fh)
    except (OSError, TypeError, ValueError):
        pass


def _load(path):
    try:
        if path:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
    except (OSError, ValueError):
        pass
    return None
