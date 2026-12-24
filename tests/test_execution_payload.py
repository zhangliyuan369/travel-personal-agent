import pytest
from cryptography.fernet import Fernet
from travel.execution_payload import PayloadCipher


def test_payload_cipher_round_trip_and_ciphertext_is_not_plaintext():
    key = Fernet.generate_key().decode()
    cipher = PayloadCipher(key)
    plaintext = '{"message":"预算 2300 元"}'

    encrypted = cipher.encrypt(plaintext)

    assert encrypted != plaintext
    assert cipher.decrypt(encrypted) == plaintext


def test_payload_cipher_rejects_wrong_key_and_malformed_key():
    key = Fernet.generate_key().decode()
    encrypted = PayloadCipher(key).encrypt("secret")

    with pytest.raises(ValueError, match="cannot be decrypted"):
        PayloadCipher(Fernet.generate_key().decode()).decrypt(encrypted)
    with pytest.raises(ValueError, match="must be a Fernet key"):
        PayloadCipher("invalid-key")
