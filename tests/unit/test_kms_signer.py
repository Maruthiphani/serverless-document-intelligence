"""KMS signer — real sign/verify round-trip.

moto's KMS mock returns a dummy signature (it echoes sign/verify through its
own stub but the returned bytes are not a real cryptographic signature over
the given data). That is fine for the ``verify_round_trip`` through moto's
own ``kms.verify`` call, but the signer deliberately verifies with the
*local* public key (so the auditor never needs ``kms:Verify``), which
requires a real RSA signature.

To cover both, these tests build a real RSA keypair locally and attach it to
the KMS client via ``botocore.stub.Stubber``: the ``sign`` response contains
a real ``RSASSA_PSS_SHA_256`` signature produced by the local private key,
and the ``get_public_key`` response contains the matching DER-encoded
public key. The signer code therefore exercises exactly what it does in
prod: call KMS, verify with ``cryptography``.

A second class of tests uses moto directly, just to prove the ``sign`` and
``get_public_key`` call shapes are the ones AWS expects (shape-only).
"""
from __future__ import annotations

import hashlib
import json

import boto3
import pytest
from botocore.stub import Stubber
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from moto import mock_aws

from praj.evidence import (
    HmacSigner,
    PackInput,
    build_pack,
    verify_pack,
)
from praj.evidence.kms_signer import KmsSigner, verify_with_public_key

# ---------- helpers ------------------------------------------------------


def _real_keypair():
    """Return (private_key_obj, public_key_der_bytes)."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_der = priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv, pub_der


def _sign_rsa_pss(priv, data: bytes) -> bytes:
    """Local RSA-PSS SHA-256 signature — mirrors AWS KMS's algorithm."""
    return priv.sign(
        data,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
        hashes.SHA256(),
    )


@pytest.fixture()
def stubbed_kms():
    """A stubbed boto3 kms client backed by a real local RSA keypair."""
    priv, pub_der = _real_keypair()
    client = boto3.client("kms", region_name="us-east-1")
    stub = Stubber(client)
    key_arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"

    def queue_sign(data: bytes) -> None:
        # The signer sends sha256(data) as a DIGEST; KMS signs it without
        # hashing again (Prehashed), exactly as the real service does.
        digest = hashlib.sha256(data).digest()
        sig = priv.sign(
            digest,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
            utils.Prehashed(hashes.SHA256()),
        )
        stub.add_response(
            "sign",
            {
                "KeyId": key_arn,
                "Signature": sig,
                "SigningAlgorithm": "RSASSA_PSS_SHA_256",
            },
            expected_params={
                "KeyId": key_arn,
                "Message": digest,
                "MessageType": "DIGEST",
                "SigningAlgorithm": "RSASSA_PSS_SHA_256",
            },
        )

    def queue_get_public_key() -> None:
        stub.add_response(
            "get_public_key",
            {
                "KeyId": key_arn,
                "PublicKey": pub_der,
                "CustomerMasterKeySpec": "RSA_2048",
                "KeySpec": "RSA_2048",
                "KeyUsage": "SIGN_VERIFY",
                "SigningAlgorithms": ["RSASSA_PSS_SHA_256"],
            },
            expected_params={"KeyId": key_arn},
        )

    stub.activate()
    yield client, key_arn, pub_der, queue_sign, queue_get_public_key, stub
    stub.deactivate()


# ---------- signer unit tests -------------------------------------------


def test_sign_returns_bytes(stubbed_kms):
    client, kid, _pub, queue_sign, _gpk, stub = stubbed_kms
    queue_sign(b"hello world")
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(b"hello world")
    stub.assert_no_pending_responses()
    assert isinstance(sig, bytes)
    assert len(sig) >= 256  # RSA-2048 produces 256-byte signatures


def test_verify_round_trip_via_get_public_key(stubbed_kms):
    client, kid, _pub, queue_sign, queue_gpk, stub = stubbed_kms
    data = b"some payload to sign"
    queue_sign(data)
    queue_gpk()
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    assert signer.verify(data, sig)
    stub.assert_no_pending_responses()


def test_verify_fails_on_tamper(stubbed_kms):
    client, kid, _pub, queue_sign, queue_gpk, stub = stubbed_kms
    data = b"some payload to sign"
    queue_sign(data)
    queue_gpk()
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    tampered = bytearray(sig)
    tampered[0] ^= 0xFF
    # The verifier pulls get_public_key once — then caches. The tampered
    # verify re-uses the cached key so does NOT consume another gpk call.
    assert not signer.verify(bytes(data), bytes(tampered))
    # A second verify with a modified payload also uses the cache.
    assert not signer.verify(data + b"x", sig)
    stub.assert_no_pending_responses()


def test_offline_pubkey_short_circuits_kms(stubbed_kms):
    """When ``offline_pubkey`` is set, verify must not call KMS."""
    client, kid, pub, queue_sign, _gpk, stub = stubbed_kms
    data = b"offline verify"
    queue_sign(data)
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)

    class Boom:
        def get_public_key(self, **_):  # pragma: no cover
            raise AssertionError("must not call KMS when offline_pubkey is set")

        def sign(self, **_):  # pragma: no cover
            raise AssertionError("not called in this path")

    offline = KmsSigner(client=Boom(), key_id=kid, offline_pubkey=pub)
    assert offline.verify(data, sig)
    stub.assert_no_pending_responses()


def test_verify_with_public_key_direct(stubbed_kms):
    client, kid, pub, queue_sign, _gpk, stub = stubbed_kms
    data = b"direct function call"
    queue_sign(data)
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    assert verify_with_public_key(pub, data, sig, algorithm="RSASSA_PSS_SHA_256")
    stub.assert_no_pending_responses()


def test_unsupported_algorithm_rejected():
    with pytest.raises(ValueError):
        KmsSigner(client=object(), key_id="k", algorithm="MADE_UP")


def test_build_pack_with_kms_signer_round_trip(stubbed_kms):
    """End-to-end: build a pack with the KMS signer, verify offline via pubkey."""
    client, kid, pub, queue_sign, _queue_gpk, _stub = stubbed_kms

    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )

    # build_pack calls signer.sign(body) once — body isn't known until we
    # build. So we patch the signer's sign method to capture body + queue.
    # Simpler: build the pack body manually so we know what gets signed.
    # Easier still: we can queue the sign response lazily by intercepting.
    signer = KmsSigner(client=client, key_id=kid)

    captured: dict[str, bytes] = {}
    orig_sign = signer.sign

    def intercept(body: bytes) -> bytes:
        captured["body"] = body
        queue_sign(body)
        return orig_sign(body)

    signer.sign = intercept  # type: ignore[method-assign]
    pack = build_pack(data, signer)

    # Now verify using an offline signer with the known pubkey.
    offline = KmsSigner(client=client, key_id=kid, offline_pubkey=pub)
    result = verify_pack(pack, offline)
    assert result.hash_chain_ok, result.reasons
    assert result.signature_ok, result.reasons


def test_cli_verify_kms_pack(stubbed_kms, tmp_path):
    """``praj-verify --pubkey ... pack.zip`` passes for a KMS-signed pack."""
    from typer.testing import CliRunner

    from praj.evidence.verifier_cli import app

    client, kid, pub, queue_sign, _gpk, _stub = stubbed_kms

    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    signer = KmsSigner(client=client, key_id=kid)
    orig_sign = signer.sign

    def intercept(body: bytes) -> bytes:
        queue_sign(body)
        return orig_sign(body)

    signer.sign = intercept  # type: ignore[method-assign]
    pack = build_pack(data, signer)

    pack_path = tmp_path / "pack.zip"
    pack_path.write_bytes(pack)
    pub_path = tmp_path / "pub.der"
    pub_path.write_bytes(pub)

    runner = CliRunner()
    result = runner.invoke(app, [str(pack_path), "--pubkey", str(pub_path)])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output


def test_cli_verify_hmac_still_works(tmp_path, monkeypatch):
    """HMAC path remains the dev default."""
    from typer.testing import CliRunner

    from praj.evidence.verifier_cli import app

    signer = HmacSigner(secret=b"dev-secret")
    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    pack = build_pack(data, signer)
    pack_path = tmp_path / "pack.zip"
    pack_path.write_bytes(pack)

    monkeypatch.setenv("PRAJ_EVIDENCE_HMAC_KEY", "dev-secret")
    runner = CliRunner()
    # P1-6 — HMAC packs now require explicit --allow-hmac.
    result = runner.invoke(app, [str(pack_path), "--allow-hmac"])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output


# ---------- moto shape sanity check --------------------------------------


def test_moto_kms_sign_shape_is_as_expected():
    """Prove the boto3 call shapes match what moto accepts — guards against
    adapter drift if boto3 renames fields."""
    with mock_aws():
        client = boto3.client("kms", region_name="us-east-1")
        key = client.create_key(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY")
        kid = key["KeyMetadata"]["KeyId"]
        resp = client.sign(
            KeyId=kid,
            Message=b"hello",
            MessageType="RAW",
            SigningAlgorithm="RSASSA_PSS_SHA_256",
        )
        assert isinstance(resp["Signature"], bytes)
        pub = client.get_public_key(KeyId=kid)["PublicKey"]
        assert isinstance(pub, bytes) and len(pub) > 0


# ---------- digest signing: payloads above the 4096-byte KMS RAW limit ----


class _LocalKms:
    """Stand-in KMS that enforces the real Sign contract: RAW messages of at
    most 4096 bytes, DIGEST messages exactly the algorithm's hash length;
    RAW hashes then signs, DIGEST signs the given hash as-is."""

    def __init__(self, priv) -> None:
        self.priv = priv
        self.calls: list[dict] = []
        self.public = priv.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        self.calls.append({"Message": Message, "MessageType": MessageType,
                           "SigningAlgorithm": SigningAlgorithm})
        h = {"256": hashes.SHA256(), "384": hashes.SHA384(), "512": hashes.SHA512()}[
            SigningAlgorithm[-3:]]
        if MessageType == "RAW":
            if len(Message) > 4096:
                raise ValueError("ValidationException: Message exceeds 4096 bytes")
            algo = h
        else:
            assert MessageType == "DIGEST" and len(Message) == h.digest_size
            algo = utils.Prehashed(h)
        if SigningAlgorithm.startswith("ECDSA_"):
            sig = self.priv.sign(Message, ec.ECDSA(algo))
        elif SigningAlgorithm.startswith("RSASSA_PSS_"):
            sig = self.priv.sign(Message, padding.PSS(mgf=padding.MGF1(h), salt_length=h.digest_size), algo)
        else:
            sig = self.priv.sign(Message, padding.PKCS1v15(), algo)
        return {"KeyId": KeyId, "Signature": sig, "SigningAlgorithm": SigningAlgorithm}

    def get_public_key(self, *, KeyId):
        return {"KeyId": KeyId, "PublicKey": self.public}


_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _large_body(n_items: int = 400) -> bytes:
    pack = {"values": {f"line_items[{i}].description": f"ITEM {i} " * 4 for i in range(n_items)}}
    return json.dumps(pack, sort_keys=True).encode()


def test_large_payload_is_signed_as_a_digest_and_verifies():
    kms = _LocalKms(_RSA)
    body = _large_body()
    assert len(body) > 4096
    signer = KmsSigner(client=kms, key_id="k")
    sig = signer.sign(body)
    assert kms.calls[-1]["MessageType"] == "DIGEST"
    assert kms.calls[-1]["Message"] == hashlib.sha256(body).digest()
    assert signer.verify(body, sig)
    assert verify_with_public_key(kms.public, body, sig)


def test_small_payload_also_signs_as_a_digest():
    kms = _LocalKms(_RSA)
    signer = KmsSigner(client=kms, key_id="k")
    sig = signer.sign(b"{}")
    assert kms.calls[-1]["Message"] == hashlib.sha256(b"{}").digest()
    assert signer.verify(b"{}", sig)


def test_tampered_large_payload_is_rejected():
    kms = _LocalKms(_RSA)
    body = _large_body()
    signer = KmsSigner(client=kms, key_id="k")
    sig = signer.sign(body)
    assert not signer.verify(body.replace(b"ITEM 7 ", b"ITEM 8 ", 1), sig)
    assert not signer.verify(body + b" ", sig)


@pytest.mark.parametrize(("algorithm", "key", "hash_name"), [
    ("RSASSA_PSS_SHA_256", _RSA, "sha256"),
    ("RSASSA_PSS_SHA_384", _RSA, "sha384"),
    ("RSASSA_PSS_SHA_512", _RSA, "sha512"),
    ("RSASSA_PKCS1_V1_5_SHA_256", _RSA, "sha256"),
    ("ECDSA_SHA_256", ec.generate_private_key(ec.SECP256R1()), "sha256"),
    ("ECDSA_SHA_384", ec.generate_private_key(ec.SECP384R1()), "sha384"),
])
def test_digest_uses_the_signing_algorithms_hash(algorithm, key, hash_name):
    kms = _LocalKms(key)
    body = _large_body()
    signer = KmsSigner(client=kms, key_id="k", algorithm=algorithm)
    sig = signer.sign(body)
    assert kms.calls[-1]["Message"] == hashlib.new(hash_name, body).digest()
    assert verify_with_public_key(kms.public, body, sig, algorithm=algorithm)


def test_raw_signed_evidence_from_before_the_fix_still_verifies():
    """Packs exported before the fix were signed with MessageType=RAW (KMS
    hashed the message). The same verification path accepts them."""
    kms = _LocalKms(_RSA)
    body = b'{"values":{"invoice_number":"INV-1"}}'
    old_sig = kms.sign(KeyId="k", Message=body, MessageType="RAW",
                       SigningAlgorithm="RSASSA_PSS_SHA_256")["Signature"]
    assert KmsSigner(client=kms, key_id="k").verify(body, old_sig)
    assert verify_with_public_key(kms.public, body, old_sig)


def test_digest_and_raw_give_the_same_signature():
    """PKCS#1 v1.5 is deterministic, so this pins RAW == DIGEST byte-for-byte."""
    kms = _LocalKms(_RSA)
    body = b"same message"
    raw = kms.sign(KeyId="k", Message=body, MessageType="RAW",
                   SigningAlgorithm="RSASSA_PKCS1_V1_5_SHA_256")["Signature"]
    new = KmsSigner(client=kms, key_id="k", algorithm="RSASSA_PKCS1_V1_5_SHA_256").sign(body)
    assert new == raw


def test_export_evidence_signs_a_large_pack_without_truncation(session):
    """Staging failure (grocery receipt): the canonical evidence JSON was
    over 4096 bytes and KMS Sign rejected the RAW message."""
    from praj.data.models import Document
    from praj.evidence import canonical_json, sha256_hex
    from praj.workflow.stage_dispatcher import dispatch, register_stage
    from praj.workflow.stages import export_evidence
    from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri
    register_stage("export_evidence", export_evidence._handler)

    session.add(Document(id="d-big", tenant_id="t1", file_hash="h", source_uri="s",
                         mime_type="text/plain", schema_version=1, status="done",
                         kind="invoice"))
    session.commit()
    values = {f"line_items[{i}].description": f"ITEM {i} " * 4 for i in range(200)}
    pointers = {k: {"block_ids": [f"b{i}"], "join": None} for i, k in enumerate(values)}
    store = InMemoryCheckpointStore()
    store.put(checkpoint_uri("b", "t1", "d-big", "extract"),
              {"values": values, "pointers": pointers}, tenant_id="t1")
    kms = _LocalKms(_RSA)
    out = dispatch(
        "export_evidence",
        {"document_id": "d-big", "tenant_id": "t1", "schema_version": 1, "kind": "invoice",
         "attempt_no": 1, "recovery_attempted": [], "non_human_attempts": 0},
        deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b",
              "signer": KmsSigner(client=kms, key_id="k")},
    )
    assert out["stage_result"]["detail"] == "exported (signed)"
    bundle = store.get(checkpoint_uri("b", "t1", "d-big", "export_evidence"))
    sig = bundle.pop("signature")
    body = canonical_json(bundle)
    assert len(body) > 4096
    assert bundle["values"] == values and bundle["pointers"] == pointers  # not truncated
    assert sig["body_sha256"] == sha256_hex(body)
    signer = KmsSigner(client=kms, key_id="k")
    assert signer.verify(body, bytes.fromhex(sig["signature_hex"]))
    bundle["values"]["line_items[3].description"] = "TAMPERED"
    assert not signer.verify(canonical_json(bundle), bytes.fromhex(sig["signature_hex"]))
