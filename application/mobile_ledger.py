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
    life_capture_resource: str | None = None
    life_capture_client_id: str | None = None
    shadow_portfolio_read: bool = False
    fund_occurrence_write: bool = False
    native_fund_occurrence_write: bool = False

    @classmethod
    def load(cls):
        try:
            path = os.environ["FOLIANT_MOBILE_CONFIG_FILE"]
            values = json.loads(Path(path).read_text(encoding="utf-8"))
            config = cls(**values)
            required = (config.issuer, config.jwks_uri, config.client_id, config.resource, config.owner_subject)
            if not all(isinstance(value, str) and value.strip() for value in required) or any(
                type(flag) is not bool for flag in (config.capture_trade_import, config.shadow_portfolio_read,
                                                     config.fund_occurrence_write, config.native_fund_occurrence_write)
            ):
                raise ValueError("missing setting")
            if bool(config.life_capture_resource) != bool(config.life_capture_client_id):
                raise ValueError("incomplete Life capture binding")
            if config.life_capture_client_id is not None and not isinstance(config.life_capture_client_id, str):
                raise ValueError("invalid Life client")
            issuer = urlsplit(config.issuer)
            keys = urlsplit(config.jwks_uri)
            life = urlsplit(config.life_capture_resource) if config.life_capture_resource else None
            if config.shadow_portfolio_read and life is None:
                raise ValueError("Shadow read requires an owner and resource binding")
            for url in (issuer, keys, urlsplit(config.resource), *([life] if life else [])):
                if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment or url.query:
                    raise ValueError("invalid url")
            if life and (life.path or config.life_capture_resource == config.resource or
                         config.life_capture_client_id == config.client_id):
                raise ValueError("Life capture requires a distinct resource and client")
            if (issuer.hostname, issuer.port or 443) != (keys.hostname, keys.port or 443):
                raise ValueError("invalid key origin")
            return config
        except (KeyError, OSError, ValueError, TypeError):
            raise ValueError("mobile access is not configured") from None

    @property
    def source_scope(self):
        components = ["foliant-ledger-v1", self.issuer, self.resource, self.owner_subject, "primary"]
        return hashlib.sha256(json.dumps(components, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
