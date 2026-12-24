"""Authenticated encryption for durable execution request payloads."""

from cryptography.fernet import Fernet, InvalidToken


class PayloadCipher:
    def __init__(self, key: str | None):
        if not key:
            raise ValueError("TRAVEL_EXECUTION_KEY is required for durable execution")
        try:
            self._fernet = Fernet(key.encode())
        except (TypeError, ValueError) as exc:
            raise ValueError("TRAVEL_EXECUTION_KEY must be a Fernet key") from exc

    def encrypt(self, payload: str) -> str:
        return self._fernet.encrypt(payload.encode()).decode()

    def decrypt(self, payload: str) -> str:
        try:
            return self._fernet.decrypt(payload.encode()).decode()
        except (InvalidToken, UnicodeDecodeError) as exc:
            raise ValueError("durable execution payload cannot be decrypted") from exc
