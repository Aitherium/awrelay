"""Hardening regression tests for awrelay.

Covers envelope safety, outbox signature preservation, and signing-keygen CLI.
"""
from __future__ import annotations

import json

import httpx
from awrelay import cli, outbox
from awrelay.envelope import Envelope, Kind
from awrelay.signing import (
    generate_key_pair,
    public_key_hex,
    sign_envelope,
    verify_envelope,
)


def test_from_relay_content_ignores_non_dict_json_and_non_dict_payload():
    assert Envelope.from_relay_content("hello\n```awrelay\n[1, 2, 3]\n```") is None
    assert Envelope.from_relay_content('hello\n```awrelay\n"string"\n```') is None
    assert Envelope.from_relay_content("hello\n```awrelay\nnull\n```") is None

    env = Envelope.from_relay_content(
        'hello\n```awrelay\n{"kind":"finding","sender":"a","payload":[1,2]}\n```'
    )
    assert env is not None
    assert env.kind is Kind.FINDING
    assert env.payload == {}


def test_outbox_preserves_ed25519_signature_across_flush(tmp_path):
    key_path = generate_key_pair(tmp_path / "signing.key")
    pub = public_key_hex(path=key_path)

    env = Envelope.new("finding", "alice+abc123", "verified finding", payload={"k": 1})
    sign_envelope(env, key_path=key_path)
    assert verify_envelope(env, expect_key=pub)["ok"] is True

    assert outbox.enqueue("alice+abc123", "#agents", env, outbox_dir=tmp_path) is True
    delivered: list[Envelope] = []
    sent, rem, arch = outbox.flush(
        "alice+abc123",
        lambda _ch, e, _ag: delivered.append(e),
        outbox_dir=tmp_path,
    )
    assert (sent, rem, arch) == (1, 0, 0)
    assert len(delivered) == 1
    ver = verify_envelope(delivered[0], expect_key=pub)
    assert ver["ok"] is True and ver["signature_ok"] is True and ver["key_trusted"] is True


def test_cli_signing_keygen_and_send_sign(tmp_path, monkeypatch, capsys):
    key_file = tmp_path / "k.pem"
    rc = cli.main(["--json", "signing-keygen", "--path", str(key_file)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["key_path"] == str(key_file)
    assert len(out["public_key"]) == 64

    # Refuses overwrite without --overwrite
    rc_dup = cli.main(["signing-keygen", "--path", str(key_file)])
    assert rc_dup == 1

    # send --sign posts a verifiable signed envelope
    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            return httpx.Response(200, json={"id": "m1"})
        return httpx.Response(404)

    from awrelay.client import RelayClient

    client = RelayClient(
        "https://relay.invalid",
        token="tok",
        nick="alice",
        transport=httpx.MockTransport(_handler),
    )
    monkeypatch.setattr(cli, "_client_from_args", lambda _a: client)

    rc_send = cli.main([
        "send", "#agents", "signed msg", "--kind", "finding",
        "--sign", "--key-path", str(key_file),
    ])
    assert rc_send == 0
    assert len(captured) == 1
    parsed = Envelope.from_relay_content(captured[0]["content"])
    assert parsed is not None
    ver = verify_envelope(parsed, expect_key=out["public_key"])
    assert ver["ok"] is True and ver["key_trusted"] is True


def test_cli_send_rejects_bad_payload_and_empty_text_with_exit_2(capsys):
    assert cli.main(["send", "#agents", "   "]) == 2
    assert cli.main(["send", "#agents", "hi", "--payload", "{bad json"]) == 2
    assert cli.main(["send", "#agents", "hi", "--payload", "[1,2,3]"]) == 2
