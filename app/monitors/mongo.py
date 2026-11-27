import socket

from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pymongo.uri_parser import parse_uri

from app.core.logger import log


def build_mongo_client_kwargs(
    uri: str,
    timeout_ms: int,
    username: str | None = None,
    password: str | None = None,
    auth_source: str | None = None,
) -> dict[str, object]:
    """Build PyMongo MongoClient keyword args with single-host directConnection."""
    kwargs: dict[str, object] = {
        "serverSelectionTimeoutMS": timeout_ms,
        "connectTimeoutMS": timeout_ms,
        "socketTimeoutMS": timeout_ms,
    }
    try:
        parsed = parse_uri(uri)
    except Exception:
        parsed = None

    if parsed is not None:
        option_keys = {k.lower() for k in parsed["options"]}
        if (
            len(parsed["nodelist"]) == 1
            and parsed["fqdn"] is None
            and "directconnection" not in option_keys
        ):
            kwargs["directConnection"] = True

    has_uri_creds = parsed is not None and parsed["username"] is not None
    if not has_uri_creds and username:
        kwargs["username"] = username
        if password is not None:
            kwargs["password"] = password
        if auth_source:
            kwargs["authSource"] = auth_source

    return kwargs


def is_mongo_uri_reachable(uri: str, timeout_ms: int = 1000) -> bool:
    """Fail fast on closed ports instead of waiting on PyMongo's retry loop."""
    try:
        parsed = parse_uri(uri)
    except Exception:
        return True

    if parsed["fqdn"] is not None or not parsed["nodelist"]:
        return True

    timeout_s = max(timeout_ms / 1000.0, 0.1)
    for host, port in parsed["nodelist"]:
        try:
            with socket.create_connection((host, port), timeout=timeout_s):
                return True
        except OSError:
            continue
    return False


class MongoMonitor:
    """Monitors whether the configured MongoDB instance is a writable primary."""

    def __init__(self, uri: str, timeout_ms: int = 1000):
        self.uri = uri
        self.timeout_ms = timeout_ms
        self._client: MongoClient | None = None
        self._is_primary: bool | None = None

    def _parse_uri(self) -> dict | None:
        try:
            return parse_uri(self.uri)
        except Exception:
            return None

    def _is_tcp_reachable(self) -> bool:
        """Fail fast on closed ports instead of waiting on PyMongo's retry loop."""
        return is_mongo_uri_reachable(self.uri, self.timeout_ms)

    def _get_client(self) -> MongoClient:
        if self._client is None:
            kwargs = build_mongo_client_kwargs(self.uri, self.timeout_ms)
            self._client = MongoClient(self.uri, **kwargs)
        return self._client

    def _mark_unreachable(self, reason: object) -> None:
        if self._is_primary is not False:
            self._is_primary = False
            log.warning(f"MongoDB health check failed: {reason}")

    def is_healthy(self) -> bool:
        """Return True if the target MongoDB node responds with ok=1 to hello."""
        if not self._is_tcp_reachable():
            return False

        try:
            hello = self._get_client().admin.command("hello")
            return bool(hello.get("ok", 0) == 1)
        except PyMongoError:
            return False

    def is_primary(self) -> bool:
        """Return True if the target MongoDB node reports isWritablePrimary."""
        if not self._is_tcp_reachable():
            self._mark_unreachable(f"TCP connection failed for {self.uri}")
            return False

        try:
            hello = self._get_client().admin.command("hello")
            primary = bool(hello.get("isWritablePrimary", False))
            if self._is_primary != primary:
                self._is_primary = primary
                log.info(f"MongoDB primary status changed: {primary}")
            return primary
        except PyMongoError as exc:
            self._mark_unreachable(exc)
            return False

    def close(self) -> None:
        """Close the underlying MongoDB client if initialized."""
        if self._client is not None:
            self._client.close()
            self._client = None
