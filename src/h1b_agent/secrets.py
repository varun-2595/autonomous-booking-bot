"""Secrets provider abstraction with AWS Secrets Manager support."""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod

from h1b_agent.config import Settings


class SecretsProvider(ABC):
    @abstractmethod
    def get_secret(self, key: str, default: str | None = None) -> str | None:
        """Retrieve a secret value without logging or exposing plaintext externally."""


class EnvSecretsProvider(SecretsProvider):
    """Reads runtime secrets from environment variables."""

    def get_secret(self, key: str, default: str | None = None) -> str | None:
        return os.environ.get(key, default)


class AwsSecretsManagerProvider(SecretsProvider):
    """Reads runtime secrets from AWS Secrets Manager (JSON object payload)."""

    def __init__(self, secret_name: str, region_name: str) -> None:
        self._secret_name = secret_name
        self._region_name = region_name
        self._cache: dict[str, str] | None = None

    def _load(self) -> dict[str, str]:
        if self._cache is not None:
            return self._cache
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "boto3 is required when H1B_AGENT_SECRETS_PROVIDER=aws"
            ) from exc

        client = boto3.client("secretsmanager", region_name=self._region_name)
        response = client.get_secret_value(SecretId=self._secret_name)
        payload = response.get("SecretString", "{}")
        data = json.loads(payload)
        self._cache = {str(k): str(v) for k, v in data.items()}
        return self._cache

    def get_secret(self, key: str, default: str | None = None) -> str | None:
        return self._load().get(key, default)


def build_secrets_provider(settings: Settings) -> SecretsProvider:
    if settings.secrets_provider == "aws":
        return AwsSecretsManagerProvider(
            secret_name=settings.aws_secret_name,
            region_name=settings.aws_region,
        )
    return EnvSecretsProvider()
