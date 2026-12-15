"""OpenSSL CMS prompt transport; no plaintext in Actions outputs or artifacts."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile


def openssl(*args):
    subprocess.run(['openssl', *map(str, args)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def encrypt(prompt, destination, certificate):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / 'certificate.pem').write_text(certificate)
        (root / 'prompt').write_text(prompt)
        openssl('x509', '-in', root / 'certificate.pem', '-checkend', '0', '-noout')
        openssl('cms', '-encrypt', '-aes-256-cbc', '-binary', '-outform', 'DER',
                '-in', root / 'prompt', '-out', destination, root / 'certificate.pem')
    destination.chmod(0o600)
    return hashlib.sha256(destination.read_bytes()).hexdigest()


def decrypt(source, destination, digest, key=Path('/etc/opencode/prompt-transport.pem')):
    if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        raise ValueError('Prompt artifact integrity failure')
    openssl('cms', '-decrypt', '-binary', '-inform', 'DER', '-in', source,
            '-inkey', key, '-out', destination)
    destination.chmod(0o600)


if __name__ == '__main__':
    import sys
    try:
        decrypt(Path(sys.argv[1]), Path(sys.argv[2]), os.environ['PROMPT_DIGEST'])
    except Exception:
        raise SystemExit('Prompt transport validation failed') from None
