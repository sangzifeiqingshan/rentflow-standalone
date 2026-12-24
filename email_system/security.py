import base64
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from .runtime import current_runtime
from .http_api import abort, request, session
from werkzeug.security import check_password_hash, generate_password_hash


def _credential_key() -> bytes:
    """读取或创建用于加密 SMTP 凭据的 Fernet 密钥。"""
    configured = current_runtime.config.get("CREDENTIAL_KEY", "").strip()
    if configured:
        try:
            raw = base64.urlsafe_b64decode(configured.encode("ascii"))
            if len(raw) != 32:
                raise ValueError
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError("CREDENTIAL_KEY 必须是有效的 Fernet 密钥") from exc
        return configured.encode("ascii")

    key_path = Path(current_runtime.instance_path) / "credential.key"
    if not key_path.exists():
        key_path.write_bytes(Fernet.generate_key())
        try:
            key_path.chmod(0o600)
        except OSError:
            pass
    return key_path.read_bytes().strip()


def encrypt_secret(value: str) -> str:
    """加密邮箱密码或授权码后返回可保存的字符串。"""
    return Fernet(_credential_key()).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    """解密已保存的邮箱凭据。"""
    try:
        return Fernet(_credential_key()).decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("邮箱凭证无法解密，请确认 CREDENTIAL_KEY 未发生变化") from exc


def hash_password(password: str) -> str:
    """使用 scrypt 哈希管理员密码。"""
    return generate_password_hash(password, method="scrypt")


def verify_password(password_hash: str, password: str) -> bool:
    """校验用户输入的管理员密码。"""
    return check_password_hash(password_hash, password)


def csrf_token() -> str:
    """获取当前会话的 CSRF 令牌，没有则创建。"""
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def validate_csrf():
    """验证表单提交的 CSRF 令牌，失败时终止请求。"""
    expected = session.get("csrf_token", "")
    actual = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, actual):
        abort(400, "表单已过期，请刷新页面后重试")
