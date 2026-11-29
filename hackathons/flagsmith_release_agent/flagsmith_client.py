"""
Flagsmith API Client - Full integration with Flagsmith Cloud/Self-Hosted APIs
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import httpx
from dotenv import load_dotenv

load_dotenv()


@dataclass
class FlagsmithConfig:
    api_key: str = field(default_factory=lambda: os.getenv("FLAGSMITH_API_KEY", ""))
    environment_id: str = field(default_factory=lambda: os.getenv("FLAGSMITH_ENVIRONMENT_ID", ""))
    base_url: str = field(default_factory=lambda: os.getenv("FLAGSMITH_BASE_URL", "https://api.flagsmith.com/api/v1"))
    timeout: float = 10.0
    max_retries: int = 3
    retry_backoff: float = 1.0


@dataclass
class FeatureFlag:
    id: str
    name: str
    type: str
    enabled: bool
    default_value: Any
    multivariate_options: List[Dict[str, Any]] = field(default_factory=list)
    segment_overrides: List[Dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


class FlagsmithClient:
    def __init__(self, config: Optional[FlagsmithConfig] = None):
        self.config = config or FlagsmithConfig()
        self._client: Optional[httpx.AsyncClient] = None
        self._validate_config()

    def _validate_config(self) -> None:
        if not self.config.api_key:
            raise ValueError(
                "FLAGSMITH_API_KEY environment variable is required. "
                "Please set this in your .env file."
            )

    async def __aenter__(self) -> "FlagsmithClient":
        self._client = httpx.AsyncClient(
            base_url=self.config.base_url,
            headers={"X-Environment-Key": self.config.api_key},
            timeout=self.config.timeout
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._client:
            await self._client.aclose()

    async def _request_with_retry(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        if not self._client:
            raise RuntimeError("Client not initialized. Use async with context manager.")

        last_exception = None
        for attempt in range(self.config.max_retries):
            try:
                response = await self._client.request(method, path, **kwargs)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                if e.response.status_code in [429, 500, 502, 503, 504] and attempt < self.config.max_retries - 1:
                    backoff = self.config.retry_backoff * (2 ** attempt)
                    await asyncio.sleep(backoff)
                    last_exception = e
                    continue
                raise
            except httpx.HTTPError as e:
                if attempt < self.config.max_retries - 1:
                    backoff = self.config.retry_backoff * (2 ** attempt)
                    await asyncio.sleep(backoff)
                    last_exception = e
                    continue
                raise

        raise last_exception or RuntimeError("Request failed after retries")

    async def list_flags(self) -> List[FeatureFlag]:
        data = await self._request_with_retry("GET", "/flags/")
        return [
            FeatureFlag(
                id=str(flag.get("id", "")),
                name=flag.get("feature", {}).get("name", ""),
                type=flag.get("feature", {}).get("type", ""),
                enabled=flag.get("enabled", False),
                default_value=flag.get("feature_state_value"),
                multivariate_options=flag.get("feature", {}).get("multivariate_options", []),
                created_at=flag.get("feature", {}).get("created_date", ""),
                updated_at=flag.get("feature", {}).get("last_modified", "")
            )
            for flag in data
        ]

    async def create_flag(
        self,
        name: str,
        type: str = "boolean",
        default_value: Any = False,
        description: str = "",
        multivariate_options: Optional[List[Dict[str, Any]]] = None
    ) -> FeatureFlag:
        payload = {
            "name": name,
            "type": type,
            "description": description,
            "initial_value": default_value
        }
        if multivariate_options:
            payload["multivariate_options"] = multivariate_options

        data = await self._request_with_retry("POST", "/features/", json=payload)
        return FeatureFlag(
            id=str(data.get("id", "")),
            name=data.get("name", ""),
            type=data.get("type", ""),
            enabled=True,
            default_value=data.get("initial_value"),
            multivariate_options=data.get("multivariate_options", [])
        )

    async def update_flag_state(self, flag_id: str, enabled: bool, value: Optional[Any] = None) -> Dict[str, Any]:
        payload = {"enabled": enabled}
        if value is not None:
            payload["feature_state_value"] = value

        return await self._request_with_retry(
            "PATCH",
            f"/features/{flag_id}/",
            json=payload
        )

    async def get_flag_evaluation(self, flag_name: str, identity: Optional[str] = None) -> Dict[str, Any]:
        params = {}
        if identity:
            params["identity"] = identity

        data = await self._request_with_retry("GET", "/flags/", params=params)
        for flag in data:
            if flag.get("feature", {}).get("name") == flag_name:
                return {
                    "flag_name": flag_name,
                    "enabled": flag.get("enabled", False),
                    "value": flag.get("feature_state_value"),
                    "variation": flag.get("feature_state_value"),
                    "segment": flag.get("segment", {}).get("name") if flag.get("segment") else None
                }
        return {"flag_name": flag_name, "enabled": False, "value": False, "fallback": True}

    async def set_traffic_allocation(self, flag_id: str, percentage: int) -> Dict[str, Any]:
        return await self._request_with_retry(
            "POST",
            f"/features/{flag_id}/segments/",
            json={
                "segment": {"name": "All Users", "rules": []},
                "percentage": percentage
            }
        )
