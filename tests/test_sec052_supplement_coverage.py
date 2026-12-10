"""SEC-052: supplementary fields are covered, and private notes are salted.

Acceptance: changing protected metadata invalidates the proof, and fields
that are not covered are visibly marked unbound.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

import pytest

from temporallock.errors import ReceiptError
from temporallock.hashing import canonical_bytes
from temporallock.receipt import Receipt

from forgereceipts.doctor import run_doctor
from forgereceipts.exchange import verify_one
from forgereceipts.store import ForgeStore, verify_jsonl


_NOTE = "SEC052-PRIVATE-NOTE-7c1e"
_TS = "2026-12-10T00:00:00Z"


def _journal(tmp_path: Path) -> tuple[ForgeStore, dict]:
    store = ForgeStore(tmp_path)
    row = store.append_journal(
        summary="park afternoon",
        evidence="walked the long way around the pond",
        child_impact="Child spent the afternoon outside.",
        file_sha256="ab" * 32,
        file_name="pond.jpg",
        private_note=_NOTE,
        timestamp=_TS,
    )
    return store, row


def _tamper(store: ForgeStore, **changes: object) -> str:
    obj = json.loads(store.path.read_text(encoding="utf-8").splitlines()[0])
    obj.update(changes)
    return json.dumps(obj) + "\n"


def test_changing_public_supplement_invalidates_proof(tmp_path: Path) -> None:
    store, row = _journal(tmp_path)
    intact = verify_jsonl(store.path.read_text(encoding="utf-8"))
    assert intact["verdict"] == "PASS"
    assert intact["coverage"][0]["coverage_status"] == "bound"
    for key in ("kind", "child_impact", "file_sha256", "file_name"):
        assert key in intact["coverage"][0]["covered_public"]

    failed = verify_jsonl(_tamper(store, child_impact="replaced impact"))
    assert failed["verdict"] == "FAIL"
    assert failed["ok"] is False

    failed_name = verify_jsonl(_tamper(store, file_name="other.jpg"))
    assert failed_name["verdict"] == "FAIL"

    exported = verify_one(dict(row))
    assert exported["ok"] is True
    tampered = dict(row)
    tampered["file_sha256"] = "cd" * 32
    assert verify_one(tampered)["ok"] is False


def test_private_note_is_salted_and_not_in_the_core_preimage(tmp_path: Path) -> None:
    store, row = _journal(tmp_path)
    from forgereceipts.store import PRIVATE_DOMAIN, PRIVATE_FIELDS, private_commitment

    assert PRIVATE_FIELDS == ("private_note",)
    evidence = row["evidence"]
    core = canonical_bytes(
        row["timestamp"],
        row["summary"],
        evidence,
        row["confidence"],
        row["prev_hash"],
    )
    assert _NOTE.encode("utf-8") not in core
    assert _NOTE not in evidence
    assert _NOTE not in row["public_commitment"]
    assert _NOTE not in row["private_commitment"]

    salt = bytes.fromhex(row["private_salt"])
    assert len(salt) == 32
    private_obj = {"private_note": _NOTE}
    payload = json.dumps(
        private_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    preimage = PRIVATE_DOMAIN + salt + payload
    assert hashlib.sha256(preimage).hexdigest() == row["private_commitment"]
    assert private_commitment(private_obj, salt) == row["private_commitment"]
    assert hashlib.sha256(payload).hexdigest() != row["private_commitment"]
    assert salt.hex() in evidence

    failed = verify_jsonl(_tamper(store, private_note="different note"))
    assert failed["verdict"] == "FAIL"
    assert any("private" in err for err in failed["errors"])


def test_other_public_keys_are_covered(tmp_path: Path) -> None:
    store = ForgeStore(tmp_path)
    row = store.append(
        summary="exhibit",
        evidence="local label only",
        timestamp=_TS,
        extra={"exhibit_label": "A"},
    )
    report = verify_jsonl(store.path.read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS"
    assert "exhibit_label" in report["coverage"][0]["covered_public"]
    assert report["coverage"][0]["unbound_fields"] == []
    obj = json.loads(store.path.read_text(encoding="utf-8").splitlines()[0])
    obj["exhibit_label"] = "B"
    failed = verify_jsonl(json.dumps(obj) + "\n")
    assert failed["verdict"] == "FAIL"
    assert row["public_commitment"] in row["evidence"]


def test_legacy_rows_mark_unbound_fields_without_rewriting(tmp_path: Path) -> None:
    rec = Receipt.create(
        summary="older row",
        evidence="core text only",
        confidence=1.0,
        timestamp="2026-01-01T00:00:00Z",
    )
    obj = rec.to_dict()
    obj["legacy_note"] = "not in the core hash"
    text = json.dumps(obj, sort_keys=True) + "\n"
    path = tmp_path / "chain.jsonl"
    path.write_text(text, encoding="utf-8")

    report = verify_jsonl(text)
    assert report["verdict"] == "PASS"
    coverage = report["coverage"][0]
    assert coverage["coverage_status"] == "unbound"
    assert coverage["unbound_fields"] == ["legacy_note"]
    assert coverage["covered_public"] == []

    checked = verify_one(obj)
    assert checked["ok"] is True
    assert checked["coverage"]["unbound_fields"] == ["legacy_note"]
    assert "Unbound fields" in checked["plain"]
    assert "legacy_note" in checked["plain"]

    obj["legacy_note"] = "edited"
    still = verify_jsonl(json.dumps(obj) + "\n")
    assert still["verdict"] == "PASS"
    assert still["coverage"][0]["unbound_fields"] == ["legacy_note"]
    assert path.read_text(encoding="utf-8") == text


def test_blank_evidence_is_still_rejected(tmp_path: Path) -> None:
    store = ForgeStore(tmp_path)
    with pytest.raises(ReceiptError):
        store.append(summary="blank", evidence="   ", timestamp=_TS)
    assert not store.path.exists()


def test_doctor_names_legacy_unbound_fields(tmp_path: Path) -> None:
    rec = Receipt.create(
        summary="older row",
        evidence="core text only",
        confidence=1.0,
        timestamp="2026-01-01T00:00:00Z",
    )
    obj = rec.to_dict()
    obj["legacy_note"] = "not in the core hash"
    (tmp_path / "chain.jsonl").write_text(json.dumps(obj) + "\n", encoding="utf-8")
    report = run_doctor(tmp_path)
    chain = next(item for item in report["checks"] if item["id"] == "chain")
    assert chain["ok"] is True
    assert "Unbound fields" in chain["plain"]
    assert "legacy_note" in chain["plain"]


def test_journal_label_states_salted_coverage(base_url: str) -> None:
    with urlopen(base_url + "/journal", timeout=5) as resp:
        status = resp.status
        body = resp.read().decode("utf-8")
    assert status == 200
    assert "covered by a salted hash" in body
    assert "not part of the fingerprint" not in body


def test_coverage_spec_names_every_covered_input(tmp_path: Path) -> None:
    from forgereceipts.store import (
        COVERAGE_FIELDS,
        PUBLIC_DOMAIN,
        coverage_spec,
        public_commitment,
    )

    spec = coverage_spec()
    assert spec["schema"] == "forgereceipts.supplement/v1"
    assert spec["core_hash_fields"] == [
        "timestamp",
        "summary",
        "evidence",
        "confidence",
        "prev_hash",
    ]
    assert "hash" in spec["core_hash_excluded"]
    assert spec["private_fields"] == ["private_note"]
    assert spec["private_plaintext_in_core_hash"] is False
    assert spec["known_public_fields"] == [
        "kind",
        "child_impact",
        "file_sha256",
        "file_name",
        "imported",
        "imported_hash",
    ]
    assert "every other public supplementary key" in spec["public_field_rule"]
    assert set(COVERAGE_FIELDS) == set(spec["coverage_block_fields_on_row"])

    store, row = _journal(tmp_path)
    public = {
        key: row[key]
        for key in (
            "kind",
            "child_impact",
            "file_sha256",
            "file_name",
        )
    }
    payload = json.dumps(
        public, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert hashlib.sha256(PUBLIC_DOMAIN + payload).hexdigest() == row["public_commitment"]
    assert public_commitment(public) == row["public_commitment"]
    assert _NOTE.encode("utf-8") not in payload
    report = verify_jsonl(store.path.read_text(encoding="utf-8"))
    assert report["coverage"][0]["private_fields"] == ["private_note"]
