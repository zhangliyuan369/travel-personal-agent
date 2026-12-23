"""Explicit opt-in. Offline app instances never inherit the host's provider keys."""

import os
from dataclasses import dataclass


@dataclass(frozen=True, repr=False)
class External:
    siliconflow: str = ""
    amap: str = ""
    qweather: str = ""
    host: str = ""
    tavily: str = ""
    profile: str = "bge"
    weather_provider: str = "auto"

    def __post_init__(self):
        keys = [k for k in (self.siliconflow, self.amap, self.qweather, self.tavily) if k]
        if len(set(keys)) != len(keys) or any(
            not k.isascii() or not k.isprintable() or " " in k for k in keys
        ):
            raise ValueError("Invalid or duplicate provider credentials")
        if self.weather_provider not in {"auto", "amap"}:
            raise ValueError("Invalid TRAVEL_WEATHER_PROVIDER")
        if self.weather_provider == "amap" and not self.amap:
            raise ValueError("Amap weather requires AMAP_WEB_KEY")
        if bool(self.qweather) != bool(self.host):
            raise ValueError("Set both QWEATHER_HOST and QWEATHER_API_KEY")

    @classmethod
    def from_env(cls):
        return cls(
            *(
                os.getenv(k, "").strip()
                for k in (
                    "SILICONFLOW_API_KEY",
                    "AMAP_WEB_KEY",
                    "QWEATHER_API_KEY",
                    "QWEATHER_HOST",
                    "TAVILY_API_KEY",
                )
            ),
            weather_provider=os.getenv("TRAVEL_WEATHER_PROVIDER") or "auto",
            profile=os.getenv("TRAVEL_RAG_PROFILE") or "bge",
        )
