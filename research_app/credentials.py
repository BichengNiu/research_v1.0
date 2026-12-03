"""Protect project credentials independently of the browser session."""
from base64 import urlsafe_b64encode
from hmac import digest

from cryptography.fernet import Fernet, InvalidToken

WINDOWS_NO_PROMPT = 1


def project_context(folder):
    return f"jinxuan/deepseek/v1/{folder.parent.name}/{folder.name}".encode("ascii")


def deployment_cipher(folder, secret):
    return Fernet(urlsafe_b64encode(digest(secret.encode("utf-8"), project_context(folder), "sha256")))


def protect(folder, key, secret):
    raw = key.encode("ascii")
    if secret is not None:
        return deployment_cipher(folder, secret).encrypt(raw)

    import win32crypt
    from pywintypes import error

    try:
        return win32crypt.CryptProtectData(raw, "Jinxuan DeepSeek credential", project_context(folder),
                                           None, None, WINDOWS_NO_PROMPT)
    except error:
        raise ValueError("Windows 无法保存此项目的 DeepSeek 密钥。") from None


def unprotect(folder, protected, secret):
    if secret is not None:
        try:
            return deployment_cipher(folder, secret).decrypt(protected).decode("ascii")
        except InvalidToken:
            return None

    import win32crypt
    from pywintypes import error

    try:
        _, raw = win32crypt.CryptUnprotectData(protected, project_context(folder), None, None, WINDOWS_NO_PROMPT)
        return raw.decode("ascii")
    except error:
        return None
