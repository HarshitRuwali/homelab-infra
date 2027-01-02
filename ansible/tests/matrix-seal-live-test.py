#!/usr/bin/env python3
"""matrix-seal against a real Synapse: two services, the owner's phone, and a homeserver that lies.

    SEAL_HOMESERVER=http://localhost:18008 SEAL_SHARED_SECRET=... <venv>/bin/python matrix-seal-live-test.py

Needs a throwaway Synapse: it registers users there. Without SEAL_HOMESERVER it starts one
in docker (image in SYNAPSE_IMAGE) and removes it after. Without matrix-nio it installs the
role's own package list in a temporary venv, which tests that list too.
"""
import asyncio
import contextlib
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROGRAM = os.path.join(HERE, "../roles/matrix_seal/files/matrix-seal")
loader = importlib.machinery.SourceFileLoader("matrix_seal", PROGRAM)
sys.dont_write_bytecode = True
ms = importlib.util.module_from_spec(importlib.util.spec_from_loader("matrix_seal", loader))
loader.exec_module(ms)

HS = os.environ.get("SEAL_HOMESERVER", "")
SECRET = os.environ.get("SEAL_SHARED_SECRET", "")
RUN = secrets.token_hex(3)
done = []


def ok(name, cond, detail=""):
    done.append(bool(cond))
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""), flush=True)


def register(name):
    url = HS + "/_synapse/admin/v1/register"
    nonce = json.load(urllib.request.urlopen(url))["nonce"]
    user, password = f"{name}-{RUN}", secrets.token_hex(8)
    mac = hmac.new(SECRET.encode(), f"{nonce}\0{user}\0{password}\0notadmin".encode(), hashlib.sha1).hexdigest()
    body = json.dumps({"nonce": nonce, "username": user, "password": password, "admin": False, "mac": mac}).encode()
    return json.load(urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"})))["user_id"], password


def config(tmp, name, user, **more):
    state = os.path.join(tmp, name)
    os.makedirs(state, exist_ok=True)
    return {"homeserver": HS, "insecure_homeserver": True, "user_id": user, "state_dir": state,
            "socket": os.path.join(tmp, name + ".sock"), "rooms": [], "trust": {}, "must_reach": "", **more}


class Running:
    """One Seal with its sync loop, as `serve` runs it, without the socket."""

    def __init__(self, cfg):
        self.seal = ms.Seal(cfg)

    async def __aenter__(self):
        self.task = asyncio.create_task(self.seal.sync_loop())
        await asyncio.wait_for(self.seal.first_sync.wait(), 30)
        return self.seal

    async def __aexit__(self, *_):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        await self.seal.client.close()


async def until(check, seconds=15):
    end = time.monotonic() + seconds
    while True:
        value = await check()
        if value or time.monotonic() > end:
            return value
        await asyncio.sleep(0.5)


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        owner, owner_pw = register("owner")
        gate, gate_pw = register("gate")
        argus, argus_pw = register("argus")
        mallory, mallory_pw = register("mallory")
        who = {"owner": (owner, owner_pw), "gate": (gate, gate_pw), "argus": (argus, argus_pw), "mallory": (mallory, mallory_pw)}
        cfgs, pins = {}, {}
        for name, (user, pw) in who.items():
            cfgs[name] = config(tmp, name, user)
            await ms.setup(cfgs[name], {"password": pw})
            pins[user] = ms.SigningKey(ms.unb64(json.load(open(os.path.join(tmp, name, "identity.json")))["master"])).public
        mode = os.stat(os.path.join(tmp, "gate/credentials.json")).st_mode & 0o777
        ok("credentials are private", mode == 0o600, oct(mode))
        await ms.setup(cfgs["gate"], {})
        ok("setup can run again without a password", True)

        trust = {u: pins[u] for u in (owner, gate, argus)}
        for c in cfgs.values():
            c.update(trust=trust, must_reach=owner)
        cfgs["owner"]["must_reach"] = ""  # the phone itself
        out = []
        ms.print = lambda *a, **k: out.append(a[0])
        await ms.create_room(cfgs["gate"], "Urgent")
        room = out[-1]
        del ms.print
        for c in cfgs.values():
            c["rooms"] = [room]
        api = {n: ms.Api(HS, json.load(open(ms.credentials_path(c)))["access_token"]) for n, c in cfgs.items()}
        for n in ("owner", "argus"):
            await api[n].call("POST", ms.room_path(room) + "/join", {})
        try:
            await api["argus"].call("POST", ms.room_path(room) + "/invite", {"user_id": mallory})
            ok("a bot cannot invite", False)
        except ms.SealError as e:
            ok("a bot cannot invite", "403" in str(e), str(e))

        async with Running(cfgs["owner"]) as phone, Running(cfgs["gate"]) as gate_s, Running(cfgs["argus"]) as argus_s:
            since = int(time.time() * 1000) - 60000
            sent = await gate_s.send(room, {"msgtype": "m.text", "body": "approve? 11112222"})
            raw = await api["owner"].call("GET", ms.room_path(room) + "/event/" + ms.urllib.parse.quote(sent["event_id"]))
            ok("the homeserver only has ciphertext", raw["type"] == "m.room.encrypted" and "11112222" not in json.dumps(raw))

            async def read(seal, body):
                for e in await seal.messages(room, since):
                    if (e.get("content") or {}).get("body") == body:
                        return e
            e = await until(lambda: read(phone, "approve? 11112222"))
            ok("the phone reads it, and it is from the gate's device", e and e["trusted"] and e["sender"] == gate)
            e = await until(lambda: read(argus_s, "approve? 11112222"))
            ok("the agent's device reads it", bool(e))

            await phone.send(room, {"msgtype": "m.text", "body": "approve 11112222"})
            e = await until(lambda: read(gate_s, "approve 11112222"))
            ok("the gate trusts the phone's approval", e and e["trusted"] and e["encrypted"] and e["sender"] == owner)
            ok("reading the same message twice works", bool(await read(gate_s, "approve 11112222")))

            # In the clear, from the owner's account: what somebody with the homeserver can write.
            await api["owner"].call("PUT", ms.room_path(room) + "/send/m.room.message/" + secrets.token_hex(4),
                                    {"msgtype": "m.text", "body": "approve plain"})
            e = await until(lambda: read(gate_s, "approve plain"))
            ok("an unencrypted message of the owner is not trusted", e and not e["trusted"] and not e["encrypted"])

            # A new login of the owner's account that no verified device signed.
            rogue = config(tmp, "rogue", owner, trust=trust, must_reach="", rooms=[room])
            sign, ms.sign_own_device = ms.sign_own_device, (lambda *a: asyncio.sleep(0))
            await ms.setup(rogue, {"password": owner_pw})
            ms.sign_own_device = sign
            async with Running(rogue) as rogue_s:
                await rogue_s.send(room, {"msgtype": "m.text", "body": "approve rogue"})
                e = await until(lambda: read(gate_s, "approve rogue"))
                ok("a message from an unverified login of the owner is not trusted", e and e["encrypted"] and not e["trusted"])
                gate_s.trust_at = 0
                s2 = await gate_s.send(room, {"msgtype": "m.text", "body": "after rogue"})
                await until(lambda: read(phone, "after rogue"))
                ok("the phone still reads", bool(await read(phone, "after rogue")))
                await asyncio.sleep(2)
                seen = [x for x in await rogue_s.messages(room, since) if x["event_id"] == s2["event_id"]]
                ok("the unverified login gets no key", seen and seen[0].get("unreadable") == "no key", str(seen))

                # The owner verifies it: nothing has to change here.
                cfg_rogue_keys = os.path.join(tmp, "rogue", "identity.json")
                os.link(os.path.join(tmp, "owner", "identity.json"), cfg_rogue_keys)
                await ms.setup(rogue, {})
                gate_s.trust_at = 0
                await gate_s.send(room, {"msgtype": "m.text", "body": "to the new phone"})
                ok("a verified new phone reads without a config change", bool(await until(lambda: read(rogue_s, "to the new phone"))))

            # Somebody gets into the room, with the homeserver's help.
            await api["gate"].call("POST", ms.room_path(room) + "/invite", {"user_id": mallory})
            await api["mallory"].call("POST", ms.room_path(room) + "/join", {})
            async with Running(cfgs["mallory"]) as mal_s:
                await until(lambda: asyncio.sleep(0, mallory in gate_s.client.rooms[room].users))
                s3 = await gate_s.send(room, {"msgtype": "m.text", "body": "secret from mallory"})
                await until(lambda: read(phone, "secret from mallory"))
                await asyncio.sleep(2)
                seen = [x for x in await mal_s.messages(room, since) if x["event_id"] == s3["event_id"]]
                ok("a member who is not in the configuration gets no key", seen and "unreadable" in seen[0], str(seen))

            with contextlib.suppress(ms.SealError):
                await gate_s.send("!other:test", {"msgtype": "m.text", "body": "x"})
                ok("another room is refused", False)
            ok("another room is refused", True)

            async def reads(seal, body):
                return bool(await until(lambda: read(seal, body)))

            # One call for one-time keys fails: a dropped connection.
            claim, gate_s.client.keys_claim = gate_s.client.keys_claim, None  # raises when it is called
            await api["owner"].call("POST", "/keys/query", {"device_keys": {}})
            gate_s.client.invalidate_outbound_session(room)
            missing, gate_s.client.get_missing_sessions = gate_s.client.get_missing_sessions, lambda *_: {owner: ["X"]}
            try:
                await gate_s.send(room, {"msgtype": "m.text", "body": "claim fails"})
                ok("a failed key claim is an error", False)
            except ms.SealError as e:
                ok("a failed key claim is an error", "could not share" in str(e), str(e))
            gate_s.client.keys_claim, gate_s.client.get_missing_sessions = claim, missing
            await gate_s.send(room, {"msgtype": "m.text", "body": "after the failed claim"})
            ok("and the next message goes out", await reads(phone, "after the failed claim"))

            # Somebody outside the room sends the service garbage, in the same sync as the phone's key.
            bad = {"algorithm": "m.olm.v1.curve25519-aes-sha2", "sender_key": gate_s.client.olm.account.identity_keys["curve25519"],
                   "ciphertext": {gate_s.client.olm.account.identity_keys["curve25519"]: {"type": 0, "body": "AAAA"}}}
            for n in range(3):
                await api["mallory"].call("PUT", "/sendToDevice/m.room.encrypted/" + secrets.token_hex(4),
                                          {"messages": {gate: {gate_s.cred["device_id"]: bad}}})
                phone.client.invalidate_outbound_session(room)
                await phone.send(room, {"msgtype": "m.text", "body": f"approve garbage{n}"})
            got = [await reads(gate_s, f"approve garbage{n}") for n in range(3)]
            ok("garbage from a stranger loses no key", all(got), str(got))

            # Another device of the service's own account asks for keys.
            from nio import RoomKeyRequest
            second = config(tmp, "second", gate, trust=trust, must_reach="", rooms=[room])
            os.makedirs(second["state_dir"], exist_ok=True)
            os.link(os.path.join(tmp, "gate", "identity.json"), os.path.join(tmp, "second", "identity.json"))
            await ms.setup(second, {"password": gate_pw})
            gate_s.trust_at = 0
            await gate_s.send(room, {"msgtype": "m.text", "body": "second device"})
            olm, dev = gate_s.client.olm, json.load(open(ms.credentials_path(second)))["device_id"]
            session = next(iter(olm.inbound_group_store[room].values()))
            session = next(iter(session.values())) if isinstance(session, dict) else session
            stored = gate_s.client.device_store[gate][dev]
            key = olm.account.identity_keys["curve25519"]
            sid = olm.outbound_group_sessions[room].id
            before = len(olm.outgoing_to_device_messages)
            olm.handle_to_device_event(RoomKeyRequest({}, gate, dev, "r1", olm._megolm_algorithm, room, key, sid))
            olm.collect_key_requests()
            ok("a key request is never answered", stored.verified and len(olm.outgoing_to_device_messages) == before)

            # One device gets no key: the next message must try again.
            share = gate_s.client.share_group_session

            async def without_phone(*a, **k):
                r = await share(*a, **k)
                olm.outbound_group_sessions[room].users_shared_with.discard((owner, phone.cred["device_id"]))
                return r
            gate_s.client.share_group_session = without_phone
            gate_s.client.invalidate_outbound_session(room)
            gate_s.cfg["must_reach"] = ""
            r = await gate_s.send(room, {"msgtype": "m.text", "body": "one missed"})
            gate_s.client.share_group_session, gate_s.cfg["must_reach"] = share, owner
            ok("a device that got no key is counted", r["missed"] == 1, str(r))
            ok("and the next message makes a new session", olm.should_share_group_session(room))

            # The homeserver left the phone out of one answer, so the library wrote it off.
            dead = gate_s.client.device_store[owner][phone.cred["device_id"]]
            dead.deleted = True
            olm.store.save_device_keys({owner: {dead.id: dead}})
            gate_s.trust_at = 0
            await gate_s.send(room, {"msgtype": "m.text", "body": "back from the dead"})
            ok("a device that comes back gets keys again", await reads(phone, "back from the dead"))

            # The last device of the owner signs out, and the trust here is a little old.
            extra = config(tmp, "tablet", owner, trust=trust, must_reach="", rooms=[room])
            os.link(os.path.join(tmp, "owner", "identity.json"), os.path.join(tmp, "tablet", "identity.json"))
            await ms.setup(extra, {"password": owner_pw})
            tablet = json.load(open(ms.credentials_path(extra)))
            gate_s.trust_at = 0
            await gate_s.send(room, {"msgtype": "m.text", "body": "to the tablet"})
            await ms.Api(HS, tablet["access_token"]).call("POST", "/logout", {})
            await until(lambda: asyncio.sleep(0, owner in gate_s.client.olm.users_for_key_query), 10)
            await gate_s.send(room, {"msgtype": "m.text", "body": "without the tablet"})
            ok("a device that signed out counts no more at once", gate_s.client.device_store[owner][tablet["device_id"]].deleted
               and tablet["device_id"] not in gate_s.trust[owner])

            # A member's unverified device offers a broken key.
            vandal = config(tmp, "vandal", argus, trust=trust, must_reach="", rooms=[room])
            sign, ms.sign_own_device = ms.sign_own_device, (lambda *a: asyncio.sleep(0))
            await ms.setup(vandal, {"password": argus_pw})
            ms.sign_own_device = sign
            v = ms.Seal(vandal)
            bad_key = {"key": "AAAA", "fallback": True}
            bad_key["signatures"] = {argus: {"ed25519:" + v.cred["device_id"]: v.client.olm.sign_json(dict(bad_key))}}
            await v.api.call("POST", "/keys/claim", {"one_time_keys": {argus: {v.cred["device_id"]: "signed_curve25519"}}})
            await v.api.call("POST", "/keys/upload", {"fallback_keys": {"signed_curve25519:AAAA": bad_key}})
            for _ in range(60):  # use up its good keys
                left = await v.api.call("POST", "/keys/claim", {"one_time_keys": {argus: {v.cred["device_id"]: "signed_curve25519"}}})
                if "AAAA" in json.dumps(left):
                    break
            await v.client.close()
            sent = []
            for n in range(2):
                gate_s.client.invalidate_outbound_session(room)
                with contextlib.suppress(ms.SealError):
                    sent.append(await gate_s.send(room, {"msgtype": "m.text", "body": f"vandal{n}"}))
            ok("a member's broken device cannot silence the room", len(sent) == 2 and await reads(phone, "vandal1"), str(sent))
            # The same from a signed device, in every form, and a login with a broken device key.
            vandal2 = config(tmp, "vandal2", argus, trust=trust, must_reach="", rooms=[room])
            os.link(os.path.join(tmp, "argus", "identity.json"), os.path.join(tmp, "vandal2", "identity.json"))
            await ms.setup(vandal2, {"password": argus_pw})
            v2 = json.load(open(ms.credentials_path(vandal2)))["device_id"]
            login = await ms.Api(HS).call("POST", "/login", {"type": "m.login.password", "password": argus_pw,
                                                             "identifier": {"type": "m.id.user", "user": argus}})
            did3 = login["device_id"]
            await ms.Api(HS, login["access_token"]).call("POST", "/keys/upload", {"device_keys": {
                "user_id": argus, "device_id": did3, "algorithms": [], "keys": {"ed25519:" + did3: "AAAA", "curve25519:" + did3: "AAAA"},
                "signatures": {argus: {"ed25519:" + did3: "AAAA"}}}})
            real_call = gate_s.api.call
            for what, broken in (("no key", {}), ("a string", {"signed_curve25519:A": "AAAA"}), ("nothing", None),
                                 ("a key that is no key", {"signed_curve25519:A": {"key": "AAAA", "signatures": {argus: {"ed25519:" + v2: "AAAA"}}}})):
                async def claims(method, path, body=None, ok=(200,)):
                    res = await real_call(method, path, body, ok)
                    if path == "/keys/claim" and argus in res.get("one_time_keys", {}):
                        res["one_time_keys"][argus][v2] = broken
                    return res
                gate_s.api.call, gate_s.trust_at = claims, 0
                dev2 = gate_s.client.device_store[argus].get(v2)
                if dev2 is not None:
                    gate_s.client.olm.wedged_devices.append(dev2)
                gate_s.client.invalidate_outbound_session(room)
                try:
                    res = await gate_s.send(room, {"msgtype": "m.text", "body": "signed vandal: " + what})
                    ok(f"a signed device that offers {what} stops only itself", res["missed"] == 1 and await reads(phone, "signed vandal: " + what), str(res))
                except Exception as e:
                    ok(f"a signed device that offers {what} stops only itself", False, repr(e))
            gate_s.api.call = real_call
            ok("the library never hears of a login that nobody signed", did3 not in gate_s.client.device_store[argus])

            # A message of a trusted bot that is nested too deep, in the sync and in the history.
            failed_syncs, vroom = [], argus_s
            watch = ms.logging.Handler()
            watch.emit = lambda record: failed_syncs.append(record.getMessage()) if "next try" in record.getMessage() else None
            ms.LOG.addHandler(watch)
            nested = '{"content": {"msgtype": "m.text", "body": "deep", "x": ' + "[" * 20000 + "]" * 20000 + '}, "type": "m.room.message", "room_id": "' + room + '"}'
            await vroom.send(room, {"msgtype": "m.text", "body": "before the nested one"})
            crypted = vroom.client.olm.outbound_group_sessions[room]
            content = {"algorithm": "m.megolm.v1.aes-sha2", "sender_key": vroom.client.olm.account.identity_keys["curve25519"],
                       "session_id": crypted.id, "device_id": vroom.cred["device_id"], "ciphertext": crypted.encrypt(nested)}
            await vroom.api.call("PUT", ms.room_path(room) + "/send/m.room.encrypted/" + secrets.token_hex(4), content)
            await phone.send(room, {"msgtype": "m.text", "body": "approve after nested"})
            ok("a message that cannot be parsed stops nothing", await reads(gate_s, "approve after nested"))
            await asyncio.sleep(1)
            ok("nor the sync", not failed_syncs, str(failed_syncs))

            # A signed device that publishes the phone's key as its own.
            true_call = gate_s.api.call

            async def borrowed(method, path, body=None, ok=(200,)):
                res = await true_call(method, path, body, ok)
                if path == "/keys/query":
                    thief, sk = res["device_keys"][argus][v2], ms.SigningKey(ms.unb64(json.load(open(os.path.join(tmp, "argus", "identity.json")))["self_signing"]))
                    thief.pop("signatures")
                    thief["keys"]["curve25519:" + v2] = phone.client.olm.account.identity_keys["curve25519"]
                    vs = ms.Seal(vandal2)
                    thief["signatures"] = {argus: {"ed25519:" + v2: vs.client.olm.sign_json({k: v for k, v in thief.items() if k not in ("signatures", "unsigned")})}}
                    await vs.client.close()
                    sk.sign(thief, argus)
                    assert v2 in ms.trusted_devices(res, argus, pins[argus])
                return res
            gate_s.api.call = borrowed
            await gate_s.refresh_trust(force=True)
            ok("a device with the phone's key is dropped, and the phone stays", v2 not in gate_s.trust[argus] and phone.cred["device_id"] in gate_s.trust[owner])
            gate_s.api.call = true_call
            await gate_s.refresh_trust(force=True)

            # Setup asks a homeserver that shows a made-up identity for this account.
            fresh = config(tmp, "fresh", argus, trust=trust, must_reach="", rooms=[room])
            call = ms.Api.call
            top2, ssk2 = ms.SigningKey(secrets.token_bytes(32)), ms.SigningKey(secrets.token_bytes(32))

            async def made_up(self, method, path, body=None, ok=(200,)):
                r = await call(self, method, path, body, ok)
                if path == "/keys/query" and argus in r.get("device_keys", {}):
                    m = {"user_id": argus, "usage": ["master"], "keys": {"ed25519:" + top2.public: top2.public}}
                    sub = {"user_id": argus, "usage": ["self_signing"], "keys": {"ed25519:" + ssk2.public: ssk2.public}}
                    top2.sign(sub, argus)
                    for d in r["device_keys"][argus].values():
                        ssk2.sign(d, argus)
                    r.setdefault("master_keys", {})[argus], r.setdefault("self_signing_keys", {})[argus] = m, sub
                return r
            ms.Api.call = made_up
            for how, given in (("without a secret to check it", {"password": argus_pw}), ("against the stored secret", {})):
                if not given:
                    os.link(os.path.join(tmp, "argus", "identity.json"), os.path.join(tmp, "fresh", "identity.json"))
                try:
                    await ms.setup(fresh, given)
                    ok("setup refuses a made-up identity " + how, False)
                except ms.SealError as e:
                    ok("setup refuses a made-up identity " + how, "recovery_key" in str(e) or "another identity" in str(e), str(e))
            ms.Api.call = call

            # While the identities are collected, the homeserver makes one up and signs the real phone with it.
            answer = await api["gate"].call("POST", "/keys/query", {"device_keys": {owner: []}})
            did = phone.cred["device_id"]
            ok("the phone vouches for the real identity", ms.vouching_devices(answer, owner).get(did) == phone.client.olm.account.identity_keys["ed25519"])
            top, ssk = ms.SigningKey(secrets.token_bytes(32)), ms.SigningKey(secrets.token_bytes(32))
            old = answer["master_keys"][owner]["signatures"]
            fake = {"user_id": owner, "usage": ["master"], "keys": {"ed25519:" + top.public: top.public}, "signatures": old}
            sub = {"user_id": owner, "usage": ["self_signing"], "keys": {"ed25519:" + ssk.public: ssk.public}}
            top.sign(sub, owner)
            ssk.sign(answer["device_keys"][owner][did], owner)
            answer["master_keys"][owner], answer["self_signing_keys"][owner] = fake, sub
            ok("a made-up identity can sign the real phone", did in ms.trusted_devices(answer, owner, top.public))
            ok("but the phone does not vouch for it", ms.vouching_devices(answer, owner) == {})

            # The homeserver swaps the owner's identity: an account reset, or an attack.
            real = gate_s.api.call

            async def lying(method, path, body=None, ok=(200,)):
                r = await real(method, path, body, ok)
                if path == "/keys/query":
                    fake = ms.SigningKey(secrets.token_bytes(32))
                    r["master_keys"][owner] = {"user_id": owner, "usage": ["master"], "keys": {"ed25519:" + fake.public: fake.public}}
                return r
            gate_s.api.call = lying
            gate_s.trust_at = 0
            try:
                await gate_s.send(room, {"msgtype": "m.text", "body": "to the impostor"})
                ok("a replaced identity stops sending", False)
            except ms.SealError as e:
                ok("a replaced identity stops sending", "no verified device" in str(e), str(e))
            e = [x for x in await gate_s.messages(room, since) if (x.get("content") or {}).get("body") == "approve 11112222"]
            ok("and its approvals stop counting", e and not e[0]["trusted"])
            gate_s.api.call = real
            gate_s.trust_at = 0
            await gate_s.send(room, {"msgtype": "m.text", "body": "back"})
            ok("the real identity works again", bool(await until(lambda: read(phone, "back"))))

        # A restart, and messages that came meanwhile.
        async with Running(cfgs["owner"]) as phone:
            await phone.send(room, {"msgtype": "m.text", "body": "approve offline"})
        async with Running(cfgs["gate"]) as gate_s:
            e = await until(lambda: read(gate_s, "approve offline"))
            ok("what came while the service was down is read and trusted", e and e["trusted"])
            e = await read(gate_s, "approve 11112222")
            ok("older messages are still readable after a restart", e and e["trusted"])

        # An invitation that came while the room was not in the configuration yet.
        early = (await api["gate"].call("POST", "/createRoom", {"preset": "private_chat", "invite": [argus]}))["room_id"]
        cfgs["argus"]["rooms"] = []
        async with Running(cfgs["argus"]) as argus_s:
            await until(lambda: asyncio.sleep(0, early in argus_s.client.invited_rooms))
        cfgs["argus"]["rooms"] = [early]
        async with Running(cfgs["argus"]) as argus_s:
            ok("a room that was added after the invitation is joined", bool(await until(lambda: asyncio.sleep(0, early in argus_s.client.rooms))))

        # A plain room in the list: never written to.
        plain = (await api["gate"].call("POST", "/createRoom", {"preset": "private_chat", "invite": [owner]}))["room_id"]
        cfgs["gate"]["rooms"] = [plain]
        async with Running(cfgs["gate"]) as gate_s:
            try:
                await gate_s.send(plain, {"msgtype": "m.text", "body": "x"})
                ok("a room without encryption is refused", False)
            except ms.SealError as e:
                ok("a room without encryption is refused", "not encrypted" in str(e), str(e))


def with_docker():
    global HS, SECRET
    image = os.environ.get("SYNAPSE_IMAGE", "matrixdotorg/synapse:latest")
    name, port = "matrix-seal-test-" + RUN, 18000 + secrets.randbelow(900)
    SECRET = secrets.token_hex(16)
    extra = f"registration_shared_secret: '{SECRET}'\n" + "".join(
        f"{k}: {{per_second: 1000, burst_count: 1000}}\n" for k in ("rc_message", "rc_registration")) + \
        "rc_login: {address: {per_second: 1000, burst_count: 1000}, account: {per_second: 1000, burst_count: 1000}}\n"
    script = ("python -m synapse.app.homeserver --server-name test.local --config-path /tmp/h.yaml --generate-config --report-stats=no "
              "--data-directory /tmp/hs >/dev/null && sed -i -e '/^registration_shared_secret/d' -e '/bind_addresses:/{s/$/ [0.0.0.0]/;n;N;d}' /tmp/h.yaml && "
              'printf "\\n%s" "$EXTRA" >>/tmp/h.yaml && exec python -m synapse.app.homeserver --config-path /tmp/h.yaml')
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:8008", "-e", "EXTRA=" + extra, "-w", "/tmp",
                    "--entrypoint", "bash", image, "-c", script], check=True, stdout=subprocess.DEVNULL)
    HS = f"http://127.0.0.1:{port}"
    return name


def in_venv():
    """Run this file again in a venv with the role's packages."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, "-m", "venv", tmp], check=True)
        for f in ("requirements-build.txt", "requirements.txt"):
            subprocess.run([tmp + "/bin/pip", "install", "-q", "--require-hashes", "--no-deps", "--no-build-isolation",
                            "-r", os.path.join(os.path.dirname(PROGRAM), f)], check=True)
        return subprocess.run([tmp + "/bin/python", os.path.abspath(__file__)]).returncode


if __name__ == "__main__":
    if not importlib.util.find_spec("nio"):
        sys.exit(in_venv())
    container = None if HS else with_docker()
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(HS + "/_matrix/client/versions", timeout=2)
                break
            except OSError:
                time.sleep(1)
        else:
            sys.exit(f"no homeserver at {HS}")
        asyncio.run(asyncio.wait_for(main(), 240))
    finally:
        if container:
            subprocess.run(["docker", "stop", "-t", "2", container], stdout=subprocess.DEVNULL)
    print(f"{sum(done)} of {len(done)} passed")
    sys.exit(0 if done and all(done) else 1)
