"""Deployment binding for the single personal portfolio."""
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class MobileConfig:
    issuer: str
    jwks_uri: str
    client_id: str
    resource: str
    owner_subject: str
    capture_trade_import: bool = False

    @classmethod
    def load(cls):
        try:
            path = os.environ["FOLIANT_MOBILE_CONFIG_FILE"]
            values = json.loads(Path(path).read_text(encoding="utf-8"))
            config = cls(**values)
            required = (config.issuer, config.jwks_uri, config.client_id, config.resource, config.owner_subject)
            if not all(isinstance(value, str) and value.strip() for value in required) or type(config.capture_trade_import) is not bool:
                raise ValueError("missing setting")
            issuer = urlsplit(config.issuer)
            keys = urlsplit(config.jwks_uri)
            for url in (issuer, keys, urlsplit(config.resource)):
                if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment or url.query:
                    raise ValueError("invalid url")
            if (issuer.hostname, issuer.port or 443) != (keys.hostname, keys.port or 443):
                raise ValueError("invalid key origin")
            return config
        except (KeyError, OSError, ValueError, TypeError):
            raise ValueError("mobile access is not configured") from None

    @property
    def source_scope(self):
        components = ["foliant-ledger-v1", self.issuer, self.resource, self.owner_subject, "primary"]
        return hashlib.sha256(json.dumps(components, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
