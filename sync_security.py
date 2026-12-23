import os
import subprocess
from typing import Optional


KEYCHAIN_SERVICE = "fahsai-fuxian-sync-secret"


def load_sync_secret() -> Optional[str]:
    value = os.environ.get("SYNC_SECRET")
    if not value and os.uname().sysname == "Darwin":
        try:
            value = subprocess.check_output(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            value = None
    # Accept the existing 20+ character Keychain value during the coordinated
    # rollout. The API itself requires 32+ characters for every new deployment.
    return value if value and len(value) >= 20 else None


def facebook_snapshot_request(base_url="https://fuxian-dashboard-delta.vercel.app"):
    """Authenticated machine read; never fall back to the session-only page API."""
    from urllib.request import Request
    secret = load_sync_secret()
    if not secret:
        raise RuntimeError("SYNC_SECRET is not configured for snapshot reads")
    return Request(base_url.rstrip('/') + '/api/sync/push/facebook',
                   headers={'x-sync-secret': secret})
