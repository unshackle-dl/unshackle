import functools
import ssl
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from requests.adapters import HTTPAdapter


def client_identity(certfile: Any, keyfile: Any = None, password: Any = None) -> tuple[str, str]:
    """The PEM certificate chain and the unencrypted PKCS#8 private key of a client certificate, read as ssl reads it:
    the password only for an encrypted private key. Raises OSError, ValueError or TypeError for files it cannot read.
    """
    try:
        chain = x509.load_pem_x509_certificates(Path(certfile).read_bytes())
        data = Path(keyfile or certfile).read_bytes()
        try:
            key = serialization.load_pem_private_key(data, None)
        except TypeError:
            secret = password() if callable(password) else password
            key = serialization.load_pem_private_key(data, secret.encode() if isinstance(secret, str) else secret)
    except UnsupportedAlgorithm as e:
        raise ValueError(str(e)) from None
    pem = serialization.Encoding.PEM
    return (
        b"".join(c.public_bytes(pem) for c in chain).decode(),
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
    )


class CipherContext(ssl.SSLContext):
    """The SSL context of an SSLCiphers adapter. It keeps a client certificate loaded into it in memory, as PEM, because
    ssl cannot give it back. identity is None when the files cannot be read again, or after a second, different
    certificate: OpenSSL can keep both, one per private key type.
    """

    client_cert = False
    identity: tuple[str, str] | None = None

    def load_cert_chain(self, certfile: Any, keyfile: Any = None, password: Any = None) -> None:
        if callable(password):
            password = functools.cache(password)
        super().load_cert_chain(certfile, keyfile, password)
        try:
            loaded: tuple[str, str] | None = client_identity(certfile, keyfile, password)
        except (OSError, ValueError, TypeError):
            loaded = None
        self.identity = loaded if not self.client_cert or self.identity == loaded else None
        self.client_cert = True


class SSLCiphers(HTTPAdapter):
    """
    Custom HTTP Adapter to change the TLS Cipher set and security requirements.

    You can optionally give a Security Level. Always use a level above 0. The list of
    Security Levels and their security is below. Usually the default is 2.
    Do not set the Security level with @SECLEVEL in the cipher list.

    Level 0:
        Everything is permitted. This retains compatibility with previous versions of OpenSSL.

    Level 1:
        The security level corresponds to a minimum of 80 bits of security. Any parameters
        offering below 80 bits of security are excluded. As a result RSA, DSA and DH keys
        shorter than 1024 bits and ECC keys shorter than 160 bits are prohibited. All export
        cipher suites are prohibited since they all offer less than 80 bits of security. SSL
        version 2 is prohibited. Any cipher suite using MD5 for the MAC is also prohibited.

    Level 2:
        Security level set to 112 bits of security. As a result RSA, DSA and DH keys shorter
        than 2048 bits and ECC keys shorter than 224 bits are prohibited. In addition to the
        level 1 exclusions any cipher suite using RC4 is also prohibited. SSL version 3 is
        also not allowed. Compression is disabled.

    Level 3:
        Security level set to 128 bits of security. As a result RSA, DSA and DH keys shorter
        than 3072 bits and ECC keys shorter than 256 bits are prohibited. In addition to the
        level 2 exclusions cipher suites not offering forward secrecy are prohibited. TLS
        versions below 1.1 are not permitted. Session tickets are disabled.

    Level 4:
        Security level set to 192 bits of security. As a result RSA, DSA and DH keys shorter
        than 7680 bits and ECC keys shorter than 384 bits are prohibited. Cipher suites using
        SHA1 for the MAC are prohibited. TLS versions below 1.2 are not permitted.

    Level 5:
        Security level set to 256 bits of security. As a result RSA, DSA and DH keys shorter
        than 15360 bits and ECC keys shorter than 512 bits are prohibited.
    """

    __attrs__ = [*HTTPAdapter.__attrs__, "_ssl_context"]

    def __init__(self, cipher_list: str | None = None, security_level: int = 0, *args: Any, **kwargs: Any) -> None:
        if cipher_list:
            if not isinstance(cipher_list, str):
                raise TypeError(f"Expected cipher_list to be a str, not {cipher_list!r}")
            if "@SECLEVEL" in cipher_list:
                raise ValueError("You must not specify the Security Level manually in the cipher list.")
        if not isinstance(security_level, int):
            raise TypeError(f"Expected security_level to be an int, not {security_level!r}")
        if security_level not in range(6):
            raise ValueError(f"The security_level must be a value between 0 and 5, not {security_level}")

        if not cipher_list:
            # cpython's default cipher list differs to Python-requests cipher list
            cipher_list = "DEFAULT"

        cipher_list += f":@SECLEVEL={security_level}"

        ctx = ssl.create_default_context()
        ctx.__class__ = CipherContext
        ctx.check_hostname = False  # For some reason this is needed to avoid a verification error
        ctx.set_ciphers(cipher_list)

        self._ssl_context = ctx
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)
