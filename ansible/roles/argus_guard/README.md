# argus_guard

Argus's action limits, on the admin jump host. The infra agent (Argus) runs as
its own user `argus`, without sudo and without the fleet keys, and acts on the
fleet only through `/usr/local/sbin/argus-act` (`files/argus-act`), the one
command its sudoers entry allows. argus-act holds the access, checks every
action against a root-only policy (`/etc/argus-act/config.json`, rendered from
this role's variables), logs it to the journal, and runs an ask-first action
only after the owner's own `approve <id>` in Homelab Urgent. With
`argus_guard_seal_socket` both are encrypted, and the approval must come from a device that
the owner has verified ([Encrypted Matrix](../../docs/fleet/matrix-encryption.md)).

What argus-act allows, the approval flow, the files and modes, how to apply it
and the cutover runbook for moving the Hermes gateway to `argus` are in
[the guide](../../docs/fleet/argus-guard.md). The variables are in
[Variables](../../docs/reference/variables.md#argus-guard).

Applied to the `bastions` group only, from `playbooks/argus-guard.yml`, not
from `site.yml`.

| Tag | Does |
|---|---|
| `user` | the system user `argus` with its own home (0750) and no supplementary group; a sudo or adm membership fails the run |
| `program` | `/usr/local/sbin/argus-act` (root:root 0755), `/etc/argus-act/config.json` (root 0600, checked as JSON), the config and state directories (root 0700), and owner and mode of the hand-placed Matrix and Tailscale token files when they exist |
| `sudoers` | `/etc/sudoers.d/argus-act`: `argus ALL=(root) NOPASSWD: /usr/local/sbin/argus-act`, checked with `visudo -cf` |
| `watch` | the service `argus-act-watch.service`, which runs a request once the owner approves it; enabled and started when `argus_guard_watch` is true (default) and `argus_guard_seal_socket` is set or the Matrix token file exists |
| `gateway` | the system unit `hermes-gateway-argus.service`, only when `argus_guard_gateway_unit` is true; never enabled or started |

A preflight (tag `always`) stops on a missing or malformed owner, room or
homeserver, overlapping host classes, an unknown hypervisor or monitoring
container, limits outside the policy, and the agent's user being the fleet user.

Tests: `tests/argus-act-test.py` (the program, with a fake executor and Matrix
client) and `tests/argus-guard-test.py` (the role, the playbook and the docs).
