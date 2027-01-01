"""Persistent, local proxy authentication settings outside the database."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from .core import ReviewError


@dataclass(frozen=True)
class ConnectionConfig:
    token: str
    require_auth: bool = True

    def validate(self):
        if not isinstance(self.require_auth, bool):
            raise ReviewError("Proxy require_auth must be a boolean.")
        if not isinstance(self.token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", self.token):
            raise ReviewError("Proxy token must be 32–256 URL-safe characters.")


def save_connection(path, config, *, replace=True):
    """Publish a complete private file; never expose a partially written token."""
    config.validate()
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".connection-", delete=False) as output:
            temporary = Path(output.name)
            os.chmod(temporary, 0o600)
            json.dump({"token": config.token, "require_auth": config.require_auth}, output)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            # First startup wins. Another process must reuse its token.
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_connection(path):
    path = Path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        config = ConnectionConfig(secrets.token_urlsafe(32))
        try:
            save_connection(path, config, replace=False)
        except FileExistsError:
            return load_connection(path)
        return config
    try:
        value = json.loads(source)
        if not isinstance(value, dict) or set(value) != {"token", "require_auth"}:
            raise ValueError("Unexpected connection settings")
        config = ConnectionConfig(value["token"], value["require_auth"])
        config.validate()
        return config
    except (ValueError, TypeError, ReviewError) as error:
        # Silently replacing a bad file would break every configured client.
        raise ReviewError("AI Review connection settings are invalid. Repair connection.json instead of regenerating client credentials.") from error


def set_authentication(path, require_auth):
    current = load_connection(path)
    updated = ConnectionConfig(current.token, require_auth)
    save_connection(path, updated)
    return updated
