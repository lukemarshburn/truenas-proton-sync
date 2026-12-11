#!/bin/sh
# Prepares the headless credential store for the Proton Drive CLI, then starts the app.
set -eu

CONFIG_DIR="${CONFIG_DIR:-/config}"
export HOME="${HOME:-$CONFIG_DIR}"
export GNUPGHOME="${GNUPGHOME:-$CONFIG_DIR/gnupg}"
export PASSWORD_STORE_DIR="${PASSWORD_STORE_DIR:-$CONFIG_DIR/password-store}"
export PROTON_DRIVE_CREDENTIALS_STORE="${PROTON_DRIVE_CREDENTIALS_STORE:-pass}"
export PROTON_DRIVE_CACHE_DIR="${PROTON_DRIVE_CACHE_DIR:-$CONFIG_DIR/proton-drive}"

mkdir -p "$CONFIG_DIR" "$PROTON_DRIVE_CACHE_DIR"
if ! touch "$CONFIG_DIR/.write-test" 2>/dev/null; then
  echo "FATAL: $CONFIG_DIR is not writable by uid $(id -u). Fix the dataset permissions or the app's user setting." >&2
  exit 1
fi
rm -f "$CONFIG_DIR/.write-test"

if [ "$PROTON_DRIVE_CREDENTIALS_STORE" = "pass" ]; then
  mkdir -p "$GNUPGHOME"
  chmod 700 "$GNUPGHOME"
  if [ ! -f "$PASSWORD_STORE_DIR/.gpg-id" ]; then
    echo "First start: creating a local GPG key for the Proton session store..."
    gpg --batch --pinentry-mode loopback --passphrase '' \
        --quick-gen-key "ProtonSync <protonsync@localhost>" ed25519 sign never >/dev/null 2>&1
    FPR=$(gpg --batch --with-colons --list-secret-keys "protonsync@localhost" | awk -F: '/^fpr:/ {print $10; exit}')
    gpg --batch --pinentry-mode loopback --passphrase '' --quick-add-key "$FPR" cv25519 encr never >/dev/null 2>&1
    pass init "$FPR" >/dev/null
    echo "Credential store ready (key $FPR)."
  fi
fi

rc=0
proton-drive version >/dev/null 2>&1 || rc=$?
if [ "$rc" = "132" ]; then
  echo "FATAL: proton-drive crashed with 'Illegal instruction': this CPU lacks AVX2, which Proton's" >&2
  echo "prebuilt Linux binary needs. See 'CPU without AVX2' in the README." >&2
elif [ "$rc" != "0" ]; then
  echo "WARNING: 'proton-drive version' failed (exit $rc)." >&2
fi

exec "$@"
