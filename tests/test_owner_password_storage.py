"""Owner password checks accept every stored format; Argon2id is written only when switched on."""
from werkzeug.security import generate_password_hash

from app.services import passwords


def test_all_stored_formats_are_accepted(monkeypatch):
    monkeypatch.setenv("PASSWORD_ARGON2_ENABLED", "true")
    argon = passwords.password_for_storage("secret-1")
    assert argon.startswith("$argon2id$")
    for stored in ("secret-1", generate_password_hash("secret-1", method="pbkdf2:sha256"), argon):
        assert passwords.verify_password(stored, "secret-1")
        assert not passwords.verify_password(stored, "secret-2")
    assert not passwords.verify_password(argon, argon)


def test_nothing_changes_until_the_switch_is_on(monkeypatch):
    monkeypatch.delenv("PASSWORD_ARGON2_ENABLED", raising=False)
    assert passwords.password_for_storage("secret-1") == "secret-1"
    assert not passwords.needs_upgrade("secret-1")
