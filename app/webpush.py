import json
import logging
import os
from pathlib import Path
import tempfile

from pywebpush import webpush, WebPushException

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger(__name__)
SUBSCRIPTIONS_FILE = Path("subscriptions.json")

def load_subscriptions(path=SUBSCRIPTIONS_FILE):
    path = Path(path)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return []

def save_subscriptions(subs, path=SUBSCRIPTIONS_FILE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            os.fchmod(temporary_file.fileno(), 0o600)
            json.dump(subs, temporary_file, indent=2)
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()

def add_subscription(sub, path=SUBSCRIPTIONS_FILE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.chmod(lock_path, 0o600)
    with os.fdopen(lock_fd, "r+") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        subs = load_subscriptions(path)
        if not any(
            isinstance(existing, dict) and existing.get("endpoint") == sub["endpoint"]
            for existing in subs
        ):
            subs.append(sub)
            save_subscriptions(subs, path)

def send_notification_to_all(
    payload, vapid_private_key, vapid_claims, subscriptions_path=SUBSCRIPTIONS_FILE
):
    subs = load_subscriptions(subscriptions_path)
    for sub in subs:
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims=vapid_claims,
            )
        except WebPushException as ex:
            logger.warning("Web Push delivery failed: %s", type(ex).__name__)
