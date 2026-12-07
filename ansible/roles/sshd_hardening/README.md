# sshd_hardening

One sshd drop-in, `/etc/ssh/sshd_config.d/10-homelab-hardening.conf`: keys only,
no password logins, no agent forwarding, verbose auth logging. It is the same
file already live on the Proxmox host, and renders byte-identical to it there.

```text
PermitRootLogin prohibit-password   # `no` where Ansible does not log in as root
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowAgentForwarding no
LogLevel VERBOSE
```

Target: Debian and Ubuntu with OpenSSH reading `sshd_config.d`. The steps, their
order and the rollback are in [the bastion guide](../../docs/fleet/bastion.md#step-6-ssh-hardening);
this page is the variable reference.

## What it does

1. **Preflight** (no change). Fails clearly if `ansible_user` is not set for the
   host: PermitRootLogin depends on whether Ansible logs in as root, and under
   `become` that cannot be read off the host, so there is no guess. Reads
   `/etc/ssh/sshd_config`; fails clearly if the
   `Include /etc/ssh/sshd_config.d/*.conf` line is missing, if `sshd_config` sets
   one of the five keywords before the Include, or if a drop-in that sorts
   before this one sets them. sshd keeps the first value it reads, so any of
   those would make the drop-in silently do nothing.
2. **Validate the candidate first.** The drop-in is rendered to
   `/var/lib/sshd-hardening/`, and a test configuration that includes the
   candidate and then the real `sshd_config` is checked with `sshd -t -f` and
   read with `sshd -T -f`. A candidate sshd rejects is never installed.
3. **Install** it (`0644`, root), then `sshd -t` and `sshd -T` on the real
   configuration: an earlier setting that wins shows here. A failure puts the
   previous drop-in back (or removes the new one) and fails the host.
4. **Reload with a revert.** A `systemd-run` timer is armed that restores the
   previous drop-in (or removes the new one) and reloads sshd after
   `sshd_hardening_revert_minutes`. sshd is reloaded (open sessions stay), Ansible
   opens a NEW connection, and only then is the timer cancelled. If the login
   fails the timer undoes the change by itself.
5. **A skipped reload happens next time.** A marker file records the checksum of
   the drop-in sshd last loaded; a different or missing marker means reload.
   `sshd -T` cannot tell, because it reads the files, not the running daemon.
   The first run on a host where the file was put there by hand therefore
   reloads once.

The run refuses to start while the revert timer is active (an earlier change was
never confirmed and is about to be undone).
The playbook runs `serial: 1`, so the first failure stops the run.

## Variables

Defaults in `defaults/main.yml`; the derived values are in `vars/main.yml`.

| Variable | Default | Notes |
|---|---|---|
| `sshd_hardening_dropin` | `/etc/ssh/sshd_config.d/10-homelab-hardening.conf` | the `10-` sorts it ahead of cloud-init's `50-` file |
| `sshd_hardening_service` | `ssh` | the unit to reload |
| `sshd_hardening_login_is_root` | `ansible_user == root` | `ansible_user` must be set; the role fails without it |
| `sshd_hardening_permit_root_login` | `prohibit-password` for a root login, else `no` | override per host |
| `sshd_hardening_state_dir` | `/var/lib/sshd-hardening` | candidate, test config, saved previous file, revert script and marker |
| `sshd_hardening_revert_minutes` | `3` | the timer that undoes an unconfirmed change |
| `sshd_hardening_confirm_timeout` | `60` | seconds to wait for the new login; keep below the revert time |
