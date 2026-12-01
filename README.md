# Crusader Comm/Link Dashboard

> [!WARNING]
> **Public beta — proceed with caution.** Features and behavior may change. Test on a non-critical ASL3 node first and back up your Asterisk configuration before using the editor or station controls. Service stop, restart, and reboot can interrupt an active station.

Crusader is an AllStarLink 3 dashboard for monitoring and operating a local station. It includes a link map and receive indicators, a Live Caller pop-out, SkywarnPlus, weather radar, a news ticker, favorites, and configurable layouts and themes.

## Install the beta

Run these commands in a terminal **on the ASL3 node** as your normal login user. A new install uses the node’s existing Apache HTTPS site for browser access.

```sh
sudo apt install git curl python3 python3-yaml &&
git clone --branch v0.1.0-beta.36 https://github.com/KD5FMU/Crusader-Comm-Link-Dashboard.git &&
cd Crusader-Comm-Link-Dashboard &&
bash install.sh
```

If you already cloned the repository, use the update commands below.

1. Confirm your AllStarLink node number. The installer suggests it when it finds one. Press Enter at the advanced settings prompt to use port 8877 and automatic SkywarnPlus detection.
2. Enter an existing Asterisk Manager Interface (AMI) username if you want radio activity indicators and dashboard link control. You can leave it blank for basic monitoring. If you enable link control, you can allow specific nodes or all nodes.
3. Accept **Start Crusader automatically at boot** and create your Crusader administrator account when prompted. The installer asks for your AMI secret if you entered an AMI username.
4. Accept **Make Crusader available in browsers on your local network**. Confirm the suggested hostname and network range if they match your setup. Enter your sudo password if prompted.

## Open Crusader

Copy the address printed at the end of setup into a browser on another computer on the same network. For example, use `https://node576332.local/crusader/?live=1`. Sign in with the Crusader administrator account you created. If your browser warns about the HTTPS certificate, verify and trust the node’s certificate before signing in.

Crusader runs as a background service and starts again after a node reboot. You can close the installation terminal and bookmark the dashboard address.

The live Link Map shows incoming linked audio and animates local RF activity toward established transceive links when Asterisk reports local receiver keying. The map labels this outbound indication **Local TX toward**. It indicates local activity and link mode, with remote reception confirmed separately.

The live dashboard footer links to the control node’s ASL Cockpit and ASL Web UI, plus Supermon and DVSwitch when their dashboards are installed in standard locations. These links use the node’s LAN address, including when Crusader itself is opened through Tailscale. The footer also shows the installed Crusader version and links to Buy Me a Coffee to support the Ham Radio Crusader YouTube channel.

### Manage multiple local nodes

During first installation or `bash install.sh --reconfigure`, choose a default node. Enter each additional local node you want to manage, even if it was missing from the detected list, and mark private nodes when prompted. Press Enter to finish. Setup verifies link status for each additional node and checks node telemetry when an AMI account is configured. The same Crusader roles and link-control policy apply to all configured local nodes.

The **Control Node** selector switches the dashboard, Live Caller, and node-specific tools to that node. Node Control shows the source beside the command form. Each browser tab has its own selection. For a private node, enter its coordinates in the Link Map’s station location overrides if you want it plotted. Crusader skips directory matches for nodes marked private.

### Optional remote access with Tailscale

At the end of a first install, choose **Yes** at the Tailscale prompt to set up private remote browser access. Press Enter to skip. If Tailscale is missing, the wizard asks before downloading and running its official installer. Open the Tailscale sign-in link to create an account or use an existing one. Follow its prompts for MagicDNS and HTTPS if needed.

For an existing installation, update Crusader first, then run this from the repository on the node:

```sh
bash install.sh --tailscale
```

The wizard uses Tailscale Serve on HTTPS port 8443 and prints your remote bookmark. On the remote computer, sign into Tailscale on the same private network, open the bookmark, and sign into Crusader. Your Tailscale access rules must allow the remote device to reach this node on TCP 8443.

Under **Station tools → Private remote access**, a Crusader Administrator can turn dashboard access over Tailscale off or back on. This blocks Crusader at its remote address while keeping the private Serve listener and the node’s Tailscale connection running. If you turn it off remotely, use the LAN dashboard to re-enable it. To remove the Serve route itself, if port 8443 is still reserved for Crusader, run `sudo tailscale serve --https=8443 off` on the node.

### Optional remote access with Twingate

Twingate Starter can provide private remote browser access for up to five users. Deploy a [Twingate Connector](https://www.twingate.com/docs/connectors) on the node’s LAN and install the Twingate client on each remote device. Create and manage the account and Connector in the Twingate Admin Console.

During first installation, press **Enter** at the Twingate prompt to skip it. Crusader works without Twingate. If you already have a Connector, choose **Yes** to set it up, or run this later on the ASL node:

```bash
bash install.sh --twingate
```

Supply the node’s fixed LAN IPv4 address, the Connector’s source IPv4 address as seen by the node, and a DNS hostname with a browser-trusted certificate for that name. The Crusader service account must be able to read the PEM certificate chain and private key. Keep the key private and restart Crusader after renewing the certificate.

In Twingate, create a Resource for the node’s LAN IP and use the certificate hostname as its [Resource alias](https://www.twingate.com/docs/resource-aliases). [Restrict access](https://www.twingate.com/docs/resources) to TCP 8444 and grant it to the intended users. On a remote device with Twingate connected, open the HTTPS bookmark printed by the installer and sign in to Crusader. The listener serves only Crusader and accepts connections from the configured Connector IP. A node firewall, if configured, must allow that source to reach TCP 8444. Leave router port forwarding off.

To revoke remote access, remove the access grant in Twingate. To remove the listener, delete `twingate.json` from the Crusader data directory and restart `crusader.service`. The existing LAN and Tailscale routes use separate listeners.

### Manual network setup

The browser setup uses an existing Apache HTTPS site and its certificate. If the node lacks an HTTPS site, configure one with a certificate valid for the node’s hostname, then rerun `bash install.sh`. For a custom HTTPS hostname or network range, you can also run the helper directly on the node.

```sh
bash install-apache.sh https://node.example.local 192.168.1.0/24
```

Apache HSTS is off by default. Once browsers trust the certificate for the dashboard hostname, repeat the command with `--hsts` to send `Strict-Transport-Security: max-age=86400` on the Crusader route. HSTS applies to the entire hostname in the browser, including other apps on that hostname. Leave it off if the browser shows a certificate warning.

A normal rerun preserves the selected mode. Repeat the command with `--no-hsts` to stop sending the header. Browsers that already cached the policy may continue enforcing it for up to 24 hours after the last HSTS response.

If you choose to keep Crusader on loopback only, you can still use an SSH tunnel from your workstation. Adjust both ports if you chose a different dashboard port.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 8877:127.0.0.1:8877 YOUR_NODE_USER@YOUR_NODE_HOST
```

Then open `http://127.0.0.1:8877/?live=1`. To start Crusader manually on the node, run `"${XDG_DATA_HOME:-$HOME/.local/share}/crusader-comm-link/crusader"`. To refresh service credentials, run `bash install-service.sh`.

## Weather provider

To use [WeatherAPI.com](https://www.weatherapi.com/) for local conditions and the watch-location weather ticker, enter your API key during initial setup or run `bash install.sh --weather` after updating an existing installation. The key is stored in a private file on the node. When no key is configured, Crusader tries Open-Meteo first and automatically falls back to recent National Weather Service station observations where available. The dashboard identifies the source of the reading. Radar and NWS alerts use their existing feeds.

In live mode, the tile and ticker share the node’s current-weather cache across browser tabs. They check it every five minutes. For Open-Meteo, the first request for a location fetches immediately. After that the node rechecks on demand once a randomized 12–18 minute cache interval has elapsed. If a refresh fails, the dashboard marks the last successful reading as cached and can display it for up to one hour.

## Update, reconfigure, or roll back

Run this from your normal login account on the node.

```sh
cd "$HOME/Crusader-Comm-Link-Dashboard" &&
git fetch --tags &&
git checkout v0.1.0-beta.36 &&
bash install.sh
```

The installer reuses your saved settings and restarts the enabled service. Stop a manually launched dashboard before updating. Run `bash install.sh --reconfigure` to choose new settings. Use the launcher with `--previous` for a manual rollback after stopping the running dashboard.

Use `systemctl --user status crusader.service` to check the service and `journalctl --user -u crusader.service -n 50` to see recent logs. To turn off automatic startup, run `systemctl --user disable --now crusader.service`.

Accounts and branding are stored in the Crusader data directory. Layouts, themes, and favorites are saved in the browser.

## Uninstall Crusader

Run these steps on the node as the account that installed Crusader.

1. If you enabled automatic startup, stop and disable the service. Remove its unit only after the first command succeeds.

   ```sh
   systemctl --user disable --now crusader.service &&
     rm -- "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/crusader.service" &&
     systemctl --user daemon-reload
   ```

   If you started Crusader manually, press **Ctrl+C** in the terminal running it instead. Skip the service commands if you never installed the service.

2. To remove the installed program and keep your data for a later reinstall, run:

   ```sh
   crusader_dir="${XDG_DATA_HOME:-$HOME/.local/share}/crusader-comm-link"
   rm -f -- "$crusader_dir/crusader" "$crusader_dir/current" "$crusader_dir/previous"
   rm -rf -- "$crusader_dir/releases"
   ```

   The remaining directory contains launch settings, accounts, branding, and any stored AMI credential. For a **complete removal**, back up anything you want to keep and delete the `crusader-comm-link` directory instead. The repository checkout can be deleted separately.

3. If you enabled LAN access, remove the Crusader Apache route with `sudo a2disconf crusader-lan && sudo apache2ctl configtest && sudo systemctl reload apache2 && sudo rm /etc/apache2/conf-available/crusader-lan.conf`.

4. If you set up Tailscale, remove the Crusader Serve route with `sudo tailscale serve --https=8443 off` if that port still serves Crusader.

5. Close any SSH tunnel you opened for Crusader. If you want to remove browser-only preferences, clear site data for the dashboard address.

These steps are limited to Crusader. User lingering is an account-wide systemd setting, so leave it enabled if other user services rely on it.

## Security model

Crusader is a private station dashboard. Use HTTPS on a trusted LAN or through a private Tailscale or Twingate connection. Keep the dashboard and Asterisk Manager Interface (AMI) off the public internet. Remote access through Tailscale or Twingate still requires a Crusader sign-in.

- **Observer** can monitor the dashboard.
- **Sysop** can operate links permitted by setup and use available operator tools, including DTMF and station announcements. Use this role for routine station operation.
- **Administrator** can manage users and access administrative tools. Depending on the Crusader service account’s OS and AMI permissions, an Administrator can edit the Asterisk dialplan, apply configuration changes, or reboot the host. Taken together, those permissions can amount to shell-level access. Give this role only to people you trust to administer the node.

Failed sign-ins are throttled by client address across usernames. The managed Apache route uses the address Apache appends to the forwarded chain. Direct connections and private remote routes use the address of the connection to Crusader, so clients behind the same connector or proxy can share a throttle. Failed password checks log the username and the address used for throttling.

The systemd user service sets a private default file mask (`UMask=0077`) and a zero core-file size limit (`LimitCORE=0`). Explicit file modes, such as permissions preserved by the Asterisk configuration editor, still apply. The unit leaves the system temporary directories visible for SkywarnPlus and permits the existing optional sudo route for Asterisk status.

Limit the service account’s OS and AMI permissions to the functions you use. See the [security policy](SECURITY.md) to report a vulnerability privately.

## Accounts and local integrations

Administrators manage users, branding, and local station tools. Sysops can operate links permitted by setup. Observers can monitor the dashboard. Station tools depend on the permissions of the existing OS and AMI accounts. Manage those separately from Crusader.

The default header logo ships with the dashboard. Administrators can upload a replacement under **Administration** or restore the bundled artwork. Configure map locations, layouts, and ticker preferences from **Configuration**.

SkywarnPlus uses the standard config at `/usr/local/bin/SkywarnPlus/config.yaml` unless overridden during setup. It reads the saved alert state or the legacy report at `/tmp/AUTOSKY/warnings.txt`. Enable weather alerts in ticker settings to include local warnings. Open a SkywarnPlus ticker alert or use the SkywarnPlus tile’s **Pop out** button to read the full active National Weather Service bulletins for the counties or zones in `Alerting.CountyCodes`. The pop-out shows the original NWS description and instructions, which may also mention other areas covered by the bulletin.

## Live Caller country flags

Flags indicate the location published for the linked AllStarLink node. Crusader matches the directory coordinates against its bundled Natural Earth country boundaries (via PublicaMundi). Missing or unmatched locations omit the flag. The linked node may be a hub or relay. Flag artwork is from [flag-icons](https://github.com/lipis/flag-icons) 7.6.0 under the MIT license in `dist/flags/LICENSE`. The Live Caller flag display was inspired by WPSD's Live Caller.


## Station tools

In live mode, use **Station tools** for public node lookup and bubble charts, local repeater reports, and host diagnostics. Administrators and Sysops can send local DTMF and request station announcements. Configuration, Asterisk service operations, reboot, logs, and database output require the Administrator role. Asterisk CLI actions require the existing local AMI account with command permission. Start, stop, restart, and reboot use systemd with the Crusader account's existing operating-system authorization. Configuration edits require read access, file ownership, and permission to replace files within the Asterisk config directory. Saving creates a private backup in that directory and requires a separate reload to apply changes. Log availability depends on the host's journald, Asterisk and Apache configuration.

## Live map weather and ticker news

The Link map offers U.S. radar from the Iowa Environmental Mesonet and global radar where RainViewer has coverage. Select a source for the latest available still, or play the recent frame loop. The dashboard checks for new frames every minute. Frame age and coverage depend on the source. County boundaries use U.S. Census geometry distributed by [us-atlas](https://github.com/topojson/us-atlas). The NWS watches and warnings overlay uses the National Weather Service's active watch, warning and advisory map service.

On a signed-in live dashboard, turn on **Aircraft** in the Link map to see nearby aircraft from [adsb.lol](https://www.adsb.lol/). The overlay starts off and refreshes about once a minute while visible, within up to 250 nautical miles of the map center. Select a marker for its callsign and reported altitude when available. Crusader uses the provider's keyless feed, whose daily allowance is shared by devices using the same public IP. Aircraft data is available under [ODbL 1.0](https://www.adsb.lol/docs/open-data/api).

In **Configuration → Status ticker**, select separate sources for national, local, and breaking headlines. The default national and breaking source is ABC News. KJRH Tulsa is the default local source. The locally installed dashboard reads the selected publishers' RSS feeds through its signed-in news endpoint. A headline gets red styling when its publisher tags it as breaking or explicitly labels it as breaking at the start of the headline.
