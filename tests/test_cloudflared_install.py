"""Exercise the cloudflared install block without touching real services."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which('bash')
VERSION = '2026.12.0'
DIGEST = '55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef'


@unittest.skipUnless(BASH, 'requires bash')
class CloudflaredInstallTests(unittest.TestCase):
    def run_install(self, corrupt=False, existing=False, arch='amd64'):
        source = (ROOT / 'install/install-nosystemd.sh').read_text(encoding='utf-8')
        block = source[source.index('if [ -s "$STATE/tunnel.token" ]'):source.index('if [ -n "${SSH_AUTHORIZED_KEY:-}" ]')]
        with tempfile.TemporaryDirectory(prefix='scanner-cloudflared-') as temp:
            base = Path(temp)
            (base / 'bin').mkdir()
            (base / 'tunnel.token').write_text('test-only')
            target = base / 'bin/cloudflared'
            if existing:
                target.write_text('existing')
                target.chmod(0o755)
            path = str(base)
            if os.name == 'nt':
                path = subprocess.check_output(['cygpath', '-u', path], text=True).strip()
            assert BASH is not None
            script = '''set -u
DIR="$1"; STATE="$DIR"; WORK="$DIR"; ARCH="$2"
# Windows ACLs do not carry the executable bit into Git Bash reliably.
[() {
    if test "${1:-}" = '!'; then shift; if test "$1" = -x; then ! test -f "$2"; else ! builtin [ "$@"; fi
    elif test "${1:-}" = -x; then test -f "$2"
    else builtin [ "$@"; fi
}
fetch() { printf '%s' "$2" > "$DIR/url"; printf '#!/bin/bash\\nexit 0\\n' > "$1"; }
# Keep the real checksum invocation and capture its expected release digest.
sha256sum() {
    builtin read -r expected filename
    printf '%s' "$expected" > "$DIR/digest"
    test "$CORRUPT" = 0
}
die() { echo "$*" >&2; exit 1; }
'''
            result = subprocess.run([BASH, '-c', script + block, 'cloudflared-test', path, arch],
                                    env=dict(os.environ, CORRUPT=str(int(corrupt))),
                                    capture_output=True, text=True, timeout=30)
            return result, target.read_bytes() if target.exists() else None, {
                name: (base / name).read_text() if (base / name).exists() else None
                for name in ['url', 'digest']}

    def test_new_install_uses_verified_pinned_release(self):
        result, binary, seen = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('/' + VERSION + '/cloudflared-linux-amd64', seen['url'])
        self.assertEqual(seen['digest'], DIGEST)
        self.assertIsNotNone(binary)

    def test_arm64_uses_its_release_digest(self):
        result, binary, seen = self.run_install(arch='arm64')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('/' + VERSION + '/cloudflared-linux-arm64', seen['url'])
        self.assertEqual(seen['digest'], '113022beb797eb4bb1fa4a32f451aac7ea013dbfad1a55ee22b59c424bf2d373')
        self.assertIsNotNone(binary)

    def test_checksum_failure_never_promotes_binary(self):
        result, binary, _ = self.run_install(corrupt=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(binary)

    def test_existing_binary_is_preserved(self):
        result, binary, seen = self.run_install(existing=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(binary, b'existing')
        self.assertIsNone(seen['url'])


if __name__ == '__main__':
    unittest.main()
