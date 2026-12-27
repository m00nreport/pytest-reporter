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


class Journal:
    """The notes of one worker. Without a folder it can use, it keeps nothing."""

    def __init__(self, folder=None, worker_id=None):
        self._folder = folder
        self._worker_id = worker_id
        self._path = os.path.join(folder, f"{worker_id}.json") if folder else None

    def write(self, note):
        _save(self._path, note)

    def read(self):
        """The last note, or {} when there is none."""
        note = _load(self._path)
        return note if isinstance(note, dict) else {}

    def keep_unsent(self, body):
        _save(self._unsent_path(body["testId"]), body)

    def forget_unsent(self, test_id):
        try:
            os.remove(self._unsent_path(test_id) or "")
        except OSError:
            pass

    def unsent(self):
        prefix = f"unsent-{self._worker_id}-"
        try:
            names = [n for n in os.listdir(self._folder or "") if n.startswith(prefix)]
        except OSError:
            return []
        bodies = [_load(os.path.join(self._folder, name)) for name in names]
        return [body for body in bodies if isinstance(body, dict)]

    def _unsent_path(self, test_id):
        if not self._folder:
            return None
        return os.path.join(self._folder, f"unsent-{self._worker_id}-{test_id}.json")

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
