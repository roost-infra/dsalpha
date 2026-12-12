# Cloud computer acceptance

Keep `multi_os_cloud_computers_enabled: false` in the production `config.yaml` while hosted Linux, assigned Daytona Mac, Daytona Windows and customer-owned Windows still need end-to-end acceptance. The flag gates the additional cloud operating systems and Windows over SSH. Linux and existing SSH machines retain their own provider settings. Use a staging deployment and a disposable workspace for the checks below.

## Prepare the providers

In staging, set the top-level `multi_os_cloud_computers_enabled` to `true` in `config.yaml`. Supply `DAYTONA_API_KEY` to the backend using its existing environment configuration. Merge the following fields into the existing `sandbox` section in `agent_config.yaml`. Preserve the provider's existing interval and image settings. Replace the example values with the actual staging assignment and an offset-aware expiry from the reservation.

```yaml
sandbox:
  provider: daytona
  offered_providers: [ssh]
  daytona:
    windows_wsl_snapshot: operator-windows-wsl-snapshot
    windows_wsl_distro: Ubuntu
    macos_bindings:
      example-staging-user-id:
        computer_id: 00000000-0000-4000-8000-000000000049
        reservation_id: example-reservation
        sandbox_id: example-mac
        region: example-region
        expires_at: "2030-01-01T00:00:00Z"
```

- **Hosted Linux.** Use a configured provider with desktop support and its prepared Linux desktop image. Record the selected provider, tier, image and region. Repeat the timing checks against that provider.
- **Daytona Mac.** Assign one persistent macOS VM to one Pro-or-higher staging user. In Daytona verify the VM and reservation IDs, region, active period, and the VM labels `dsalpha-computer` and `dsalpha-reservation`. The labels must match the configured computer and reservation IDs. Turn off auto-renew and verify that no renewal is pending. Confirm the create dialog shows the assigned region and expiry, then check that an unassigned account cannot select a Mac. The application attaches the assigned VM and pauses it on removal. The operator owns the reservation and must separately check billing, disposal of test data and the end of the billed period in Daytona.
- **Daytona Windows.** Prepare a Windows snapshot with the named WSL2 distribution, `python3`, `bash`, the configured working directory, and `/dev/fuse` available. Verify the provider can start the Windows desktop and can read the distro through `\\wsl.localhost\<distro>`. The agent runs inside WSL2, and the browser's **Remote control** opens the native Windows screenshot and input surface. Check both against the same computer.
- **Customer-owned Windows.** Offer the `ssh` provider and configure its existing `BYOK_ENCRYPTION_KEY`. Build the Linux backend with `docker compose build --build-arg INSTALL_RDP_BRIDGE=true backend` for Compose development, or pass `--build-arg INSTALL_RDP_BRIDGE=true` when building `deploy/Dockerfile.backend`. Recreate the backend using that image. The bridge requires `xfreerdp3`, `Xvfb`, `x11vnc` and `xwininfo`. Add the machine through SSH into WSL2. The SSH host must be able to reach the native RDP listener on **its own** `127.0.0.1:3389` and use SSH forwarding. The probe checks the WSL2 kernel and secure RDP negotiation. A helper-only connection cannot provide this desktop. Confirm the SSH host key using your regular trusted channel.

For customer-owned Windows, obtain the SHA-256 of the **actual RDP listener certificate** from the machine administrator. On the Windows machine, the following PowerShell commands resolve the listener's configured thumbprint against the LocalMachine certificate stores and calculate the SHA-256 of its DER bytes. Supply the resulting 64 hex characters in the RDP dialog. Colon-separated byte pairs also work. A changed certificate requires a new verified fingerprint.

```powershell
$listener = Get-CimInstance -Namespace root/CIMV2/TerminalServices -ClassName Win32_TSGeneralSetting -Filter "TerminalName='RDP-tcp'"
$cert = Get-ChildItem Cert:\LocalMachine -Recurse -ErrorAction SilentlyContinue |
    Where-Object { $_.Thumbprint -and $_.Thumbprint -eq $listener.SSLCertificateSHA1Hash } |
    Select-Object -First 1
if (-not $cert) { throw 'Could not resolve the configured RDP listener certificate.' }
$sha = [System.Security.Cryptography.SHA256]::Create()
try { [BitConverter]::ToString($sha.ComputeHash($cert.RawData)).Replace('-', '') } finally { $sha.Dispose() }
```

## Exercise the normal user journey

1. Sign in to staging, open **Computers**, create a non-primary computer for the target provider and OS, and attach a disposable workspace. Measure from creation until the desktop is ready. Check the OS and available actions on the card before connecting.
2. Open workspace files and create or upload a small text file with a unique string. Enter the desktop from that workspace. In the remote terminal or file manager, open the same file, append a second string, then return to workspace files and verify both. Repeat in the reverse direction. On Windows use the named distro's workspace path. On a managed Mac the workspace root is `/Users/lume/workspace`.
3. Measure from **Take control** to the first nonblank frame. Exercise mouse, right-click, text and keyboard chords, full screen and disconnect. On transports offering **View only**, release control, open a viewer session and verify typing or clicking cannot change the file. For Windows over SSH, enter the RDP account, password, optional domain and verified fingerprint over HTTPS. Disconnect, reconnect with a fresh login and confirm the controller is released. This transport offers control mode only.
4. Open **SSH** where offered and run the displayed command in a terminal. Inspect the target OS and the workspace file. For cloud access, respect the displayed credential lifetime. For a customer-owned SSH machine, use its existing authorized account. A private tunnel can serve the backend while preventing direct SSH access from the operator's workstation. Record that topology with the result.
5. Use sleep and wake where offered. Wait for the computer to reach its stopped state, confirm the prior session ended, then wake the same computer and confirm the edited file and workspace assignment survived. Record UTC start/end, provider, region and each action's result. In session history check that ended sessions have end times. Keep credentials, SSH access commands and WebSocket tokens out of evidence.
6. Delete the disposable workspace and computer. Confirm the workspace and computer have gone from the test user's list. For a managed Mac confirm the original VM is paused, verify the remaining reservation term and clean up the assignment in the provider console. For a customer-owned host verify SSH connectivity and the underlying machine's continued availability.

## Timings and release evidence

| Check | Acceptance target | How to measure |
| --- | --- | --- |
| Prepared Linux desktop creation | Ready within 45 s | Start when create is submitted, finish when the same computer first reports `desktop_state=ready`. Record cold image preparation separately. |
| Linux first frame | Under 3 s | Time from opening control to the first nonblank canvas. |
| Linux input echo | P95 under 150 ms | Record at least 20 input-to-visible-pixel changes and calculate the nearest-rank 95th percentile. |
| Linux connection continuity | At least 30 min | Keep one browser WebSocket open. Confirm input still changes the display throughout, and check the session ID and reconnect count. |
| Windows input echo | Under 800 ms | Repeat visible input changes with screenshot control on hosted Windows and with NLA/RDP on the customer-owned machine. Record each result and its transport. |

For a repeatable **local** Linux measurement, build the images below in the repository root. Set `sandbox.provider: docker`, `sandbox.docker.image: langalpha-sandbox-desktop:local` and `sandbox.docker.desktop_enabled: true` in the isolated app's `agent_config.yaml`. Start the local OSS backend and initialize its primary computer. The smoke test owns one additional disposable computer and requires access to the same Docker daemon as the backend.

```sh
docker build -f Dockerfile.sandbox -t langalpha-sandbox:latest .
docker build -f Dockerfile.sandbox-desktop -t langalpha-sandbox-desktop:local .
cd web
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
pnpm build
node scripts/docker-desktop-smoke.mjs --api http://127.0.0.1:8000 --minutes 30
```

The script reports ready time, first frame, 20 pixel-echo samples, elapsed seconds, socket count and removal. Separately, the fixture in `tests/integration/sandbox/rdp_fixture/check.py` exercises Chromium, RFB, FreeRDP, SSH and a Linux xrdp server with generated credentials. Use a real Windows machine for native NLA, certificate, input-latency and file-persistence acceptance.
