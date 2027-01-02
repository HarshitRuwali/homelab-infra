# Encrypted Matrix for alerts and approvals

Alerts and approval requests go to Matrix rooms. Without encryption, the homeserver, whoever
gets into it, and a proxy in front of it can read them. They could also write a message under
the owner's name, and an `approve <id>` is exactly such a message.

`matrix-seal` is a small service that encrypts for programs that cannot. One instance runs per
Matrix account, as its own user, and alone holds that account's keys. Programs on the same host
send and read through its Unix socket.

| Instance | Account | Used by |
|---|---|---|
| on the bastion, for argus-act only | an account of its own, not the agent's | [argus-act](argus-guard.md): requests, results, approvals |
| on the bastion, for the agent's scripts | the agent's account, a device of its own | the alert triage: reads alerts, answers in threads |
| on the monitoring host | the relay's account | Grafana's alerts, through `matrix-relay` |

argus-act needs its own account so that the agent, which holds its own account's login, can
neither post as argus-act nor sign it out.

## What it guarantees

- **Keys go only to known people.** `matrix_seal_trust` pins each user's identity (their master
  cross-signing key). A device gets keys only when that identity signed it. Another member, a
  new login that nobody verified, or a device that the homeserver made up gets none.
- **An approval needs a verified device.** argus-act runs a request only when the `approve <id>`
  was encrypted by a device of the owner that the pinned identity signed. Any other one runs
  nothing, and the owner is told in the thread.
- **A new phone needs no change here,** as long as the owner verifies it in Element.
- **No silent downgrade.** A room without encryption is refused, and so is a send that no
  verified device of the owner (`matrix_seal_must_reach`) could read.
- **Alerts still arrive when encryption is broken.** The relay then posts one line in the clear:
  that something fired, how many alerts, and to look in Grafana. Nothing else. Approvals have
  no such way: without encryption nothing can be asked or approved.

What it does not hide: who is in a room, when messages are sent, their size, and which message
another one answers. It does not help when a verified phone is stolen unlocked. And the pins are
taken from the homeserver once, so compare the owner's as in step 3.

## Set up an instance

The homeserver account exists first. Steps 2, 3 and 5 are done by hand. The files are in `/etc/matrix-seal/<name>.json` (no secrets) and
`/var/lib/matrix-seal/<name>/` (login and keys, 0700).

1. In `hosts.local.yml`, put the host in `matrix_seal_hosts` and set
   [the variables](../reference/variables.md#matrix-seal). A `socket_group` must exist already.
   Leave `matrix_seal_trust` empty for now. Run the playbook. It installs everything and starts nothing:

    ```bash
    ansible-playbook playbooks/matrix-seal.yml -e @extra-vars/from-bastion.yml --check --diff
    ansible-playbook playbooks/matrix-seal.yml -e @extra-vars/from-bastion.yml
    ```

2. Log the instance in, as its own user. It makes the device, and signs it with the account's
   identity (it makes one if the account has none). The password comes on stdin and is not stored:

    ```bash
    name=gate
    (read -rsp 'Matrix password: ' p; jq -n --arg p "$p" '{password: $p}') \
      | sudo -u matrix-seal-$name matrix-seal setup /etc/matrix-seal/$name.json
    ```

    For an account that already has an identity, such as one that Hermes uses, give its recovery
    key too: `{"password": ..., "recovery_key": ...}`. An `access_token` of a login that has no
    encryption keys yet can take the place of the password.

3. Collect the identities for `matrix_seal_trust`, the owner's and each account's:

    ```bash
    sudo -u matrix-seal-gate matrix-seal identities /etc/matrix-seal/gate.json @owner:matrix.example.org
    ```

    The homeserver gives this answer and could make up an identity, so **compare the owner's**. The
    command says which device confirmed it, with that device's session key. Look up the session key of
    that device in Element on the device itself, and pin the identity only if both are the same. When
    it says `NOT CONFIRMED`, do not pin it. That a device is `signed` proves nothing about the identity.
    For the accounts of step 2, `setup` has checked the identity against their own secret and
    printed it: pin that value. Devices that say `NOT SIGNED` are not verified and get nothing.

    `NOT CONFIRMED` can also be harmless: the homeserver shows others only the signature that went up
    together with the identity, so nothing is left when that first device is signed out. Then reset
    the identity in Element on a device you hold (Settings, Encryption), verify the other devices
    again, and run the command again: the device now confirms the new one.

4. Put the identities into `matrix_seal_trust` and run the playbook again. It now starts the
   instances.

5. Make an encrypted room if there is none yet. Everybody in `matrix_seal_trust` is invited,
   only the owner and the instance's account can change it, and its history is for members only:

    ```bash
    sudo -u matrix-seal-gate matrix-seal create-room /etc/matrix-seal/gate.json "Homelab Urgent"
    ```

6. Put the room's id into `rooms` of each instance that uses it and run the playbook again. It fails
   unless every instance syncs and its rooms are encrypted. An instance joins its rooms when it is
   invited. At any time:

    ```bash
    sudo matrix-seal status /etc/matrix-seal/gate.json
    ```

Then point the programs at it: `argus_guard_seal_socket` with `argus_guard_urgent_room`
(`playbooks/argus-guard.yml`), and `matrix_webhook_seal_socket` (`playbooks/central-alerting.yml`).
The socket is `/run/matrix-seal-<name>/seal.sock`.

## When something is wrong

| You see | Do |
|---|---|
| `FIRING: ... It could not be encrypted` in an alert room | `journalctl -u matrix-seal@<name>` and `matrix-seal status` on the monitoring host |
| `no verified device of @owner could get the key` | the owner's devices are not verified, or the owner reset their identity. After a reset, check the new key (step 3) and change the pin |
| `Nothing ran: the approval ... not verified` | verify that device in Element and approve again. If it was not you, change the account's password and sign the device out |
| `Nothing ran: a message of yours could not be decrypted` | its key never came here. Send the approval from another verified device, or type `/discardsession` in the room in Element on a computer, and send it again |
| `no key went to ...` in the journal | that device could not read that one message. The next message tries again. If it stays, sign the device out when it is not in use |
| Messages on the phone say that they cannot be decrypted | verify the phone. What was sent before that stays unreadable on it |

**Never copy a state directory or run two instances from one.** Two programs with the same keys
break both. If it is lost, delete it and run `setup` again. An identity that `setup` made is in
it (`identity.json`), so the account then needs a new one, and its pin changes.

## Go back

Set `argus_guard_seal_socket` and `matrix_webhook_seal_socket` to `""`, put the old room back, and
run both playbooks: argus-act uses its token file again, and the relay is matrix-webhook again.
