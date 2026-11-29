#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( EUID == 0 )) || (( $# )); then
  printf 'Run bash install.sh --twingate as your normal node login user.\n' >&2
  exit 2
fi
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
data_dir="${XDG_DATA_HOME:-$HOME/.local/share}/crusader-comm-link"
if [[ ! -f "$data_dir/current/VERSION" ]] || ! cmp -s "$source_dir/VERSION" "$data_dir/current/VERSION" ||
    ! systemctl --user is-active --quiet crusader.service; then
  printf 'Install this Crusader release and start crusader.service first.\n' >&2
  exit 1
fi

printf '%s\n' 'This sets up a dedicated Crusader HTTPS listener for one Twingate Connector.' \
  'First deploy a Connector on your LAN using the Twingate Admin Console.' \
  'Have a DNS hostname and a matching, browser-trusted PEM certificate and key readable by your Crusader service account.'
read -r -p 'HTTPS hostname: ' hostname
read -r -p 'Static LAN IPv4 address of this ASL node: ' bind
read -r -p 'LAN IPv4 address the Connector uses to reach this node: ' connector
read -r -p 'Full path to the PEM certificate chain: ' certificate
read -r -p 'Full path to the PEM private key: ' key

cd "$source_dir"
python3 - "$data_dir" "$hostname" "$bind" "$connector" "$certificate" "$key" <<'PY'
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from local_console import TwingateServer

data_dir, hostname, bind, connector, certificate, key = sys.argv[1:]
settings = dict(hostname=hostname, bind=bind, connector=connector,
                certificate=str(Path(certificate).expanduser()), key=str(Path(key).expanduser()))
if not all(Path(settings[field]).is_absolute() for field in ("certificate", "key")):
    sys.exit("Certificate and key paths must be absolute.")
previous = Path(data_dir) / "twingate.json"
# On reconfiguration the old service still owns its listener. Validate the
# new inputs and TLS files without binding until the restart.
try:
    TwingateServer(settings, None, listen=False).server_close()
except (OSError, ValueError) as error:
    sys.exit(f"Invalid Twingate listener settings: {error}")
with NamedTemporaryFile("w", dir=data_dir, delete=False) as stream:
    json.dump(settings, stream)
    pending = Path(stream.name)
pending.replace(previous)
PY

systemctl --user restart crusader.service
printf '\n%s\n' \
  "In Twingate, create a Resource for $bind in the Connector's Remote Network." \
  "Set its alias to ${hostname,,}, restrict it to TCP 8444, and grant access to the intended users." \
  "From a signed-in Twingate client, open https://${hostname,,}:8444/crusader/?live=1" \
  'If the page is unreachable, check the Connector source IP and journalctl --user -u crusader.service -n 30.'
