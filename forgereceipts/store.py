"""Append-only ForgeReceipts ledger on top of TemporalLock.

TemporalLock v0.1.0 hashes only the core fields ``timestamp``,
``summary``, ``evidence``, ``confidence``, and ``prev_hash``. The
receipt ``hash`` is SHA-256 of that canonical JSON and is not itself
an input. ForgeReceipts does not add fields to that core set.

Supplementary coverage is schema ``forgereceipts.supplement/v1``.
``apply_supplement`` appends one last evidence line,
``SUPPLEMENT_COVERAGE:`` plus canonical JSON. That line is inside
``evidence``, so the core hash covers it. ``coverage_spec`` is the
field-by-field contract.

Covered inputs
--------------
Core hash:
    timestamp, summary, evidence, confidence, prev_hash.
    Excluded: hash.

Evidence coverage block (inside the core hash):
    schema, public_commitment, private_commitment, private_salt,
    unbound_fields.

public_commitment:
    SHA-256 of
    ``forgereceipts.supplement/v1`` NUL ``public`` NUL
    plus the canonical JSON object of every public supplementary key.
    Known product keys: kind, child_impact, file_sha256, file_name,
    imported, imported_hash. Every other public extra key is covered
    the same way. Child impact is still copied into the evidence body
    as well.

private_commitment:
    SHA-256 of
    ``forgereceipts.supplement/v1`` NUL ``private`` NUL
    plus a 32-byte salt plus the canonical JSON object of the private
    fields. The only private field is ``private_note``. The note text
    is not an input to the core hash and not an input to
    ``public_commitment``. A missing note is committed as ``{}``.
    The salt is public (lowercase hex on the row and in the coverage
    block) so a verifier can recompute the commitment. It is not a
    passphrase. The local JSONL still stores the note text.

unbound_fields:
    Names listed here are excluded from ``public_commitment``. The list
    itself sits in the coverage block, so dropping a name changes the
    core hash. This writer stores an empty list. A row with no coverage
    line is legacy: verification reports every supplementary key as
    unbound and does not rewrite the line.

There is no modify and no delete. Corrections are new receipts.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any, Iterable, Mapping

from temporallock.canon import CORE_FIELDS
from temporallock.chain import Chain, VerifyResult
from temporallock.errors import AppendOnlyError
from temporallock.receipt import Receipt, validate_evidence

CORE_KEYS = ("timestamp", "summary", "evidence", "confidence", "prev_hash", "hash")

KIND_INCIDENT = "incident"
KIND_JOURNAL = "journal"
KIND_FORENSICS = "forensics"
KIND_IMPORT = "import"

SUPPLEMENT_SCHEMA = "forgereceipts.supplement/v1"
COVERAGE_PREFIX = "SUPPLEMENT_COVERAGE:"
PRIVATE_SALT_BYTES = 32
PRIVATE_FIELDS = ("private_note",)
# Stored on the row and copied into the evidence coverage block.
# Not inputs to public_commitment (that would be circular).
COVERAGE_FIELDS = (
    "supplement_schema",
    "public_commitment",
    "private_commitment",
    "private_salt",
    "unbound_fields",
)
_BLOCK_KEYS = (
    "schema",
    "public_commitment",
    "private_commitment",
    "private_salt",
    "unbound_fields",
)
_DOMAIN_ROOT = b"forgereceipts.supplement/v1\x00"
PUBLIC_DOMAIN = _DOMAIN_ROOT + b"public\x00"
PRIVATE_DOMAIN = _DOMAIN_ROOT + b"private\x00"
_HEX = frozenset("0123456789abcdef")


def coverage_spec() -> dict[str, Any]:
    """Return the forgereceipts.supplement/v1 coverage contract.

    This is the documentation a verifier should pin. It matches the
    bytes ``public_commitment`` and ``private_commitment`` hash.
    """
    return {
        "schema": SUPPLEMENT_SCHEMA,
        "core_hash_fields": list(CORE_FIELDS),
        "core_hash_excluded": ["hash"],
        "core_hash_algorithm": "SHA-256 of TemporalLock v0.1.0 canonical JSON",
        "coverage_block_prefix": COVERAGE_PREFIX,
        "coverage_block_location": "last line of evidence",
        "coverage_block_fields": list(_BLOCK_KEYS),
        "coverage_block_fields_on_row": list(COVERAGE_FIELDS),
        "public_field_rule": (
            "every other public supplementary key is covered the same way "
            "as the known product keys, except names listed in unbound_fields"
        ),
        "known_public_fields": [
            "kind",
            "child_impact",
            "file_sha256",
            "file_name",
            "imported",
            "imported_hash",
        ],
        "private_fields": list(PRIVATE_FIELDS),
        "private_plaintext_in_core_hash": False,
        "private_preimage": (
            "domain || 32-byte salt || canonical JSON; "
            "domain is forgereceipts.supplement/v1 NUL private NUL; "
            "a missing private_note is {}"
        ),
        "public_preimage": (
            "domain || canonical JSON of the public supplementary object; "
            "domain is forgereceipts.supplement/v1 NUL public NUL"
        ),
        "salt": (
            "32 bytes from secrets.token_bytes, stored as lowercase hex. "
            "Public. Not a passphrase."
        ),
        "legacy": (
            "no coverage line means every supplementary key is unbound; "
            "the row is not rewritten"
        ),
    }


def _canonical_json(obj: Mapping[str, Any]) -> bytes:
    try:
        text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except TypeError as exc:
        raise ValueError("supplementary fields must be JSON values") from exc
    return text.encode("utf-8")


def public_commitment(fields: Mapping[str, Any]) -> str:
    """SHA-256 commitment to the public supplementary object."""
    return hashlib.sha256(PUBLIC_DOMAIN + _canonical_json(fields)).hexdigest()


def private_commitment(fields: Mapping[str, Any], salt: bytes) -> str:
    """Salted SHA-256 commitment to the private supplementary object."""
    if not isinstance(salt, (bytes, bytearray)) or len(salt) != PRIVATE_SALT_BYTES:
        raise ValueError("private salt must be 32 bytes")
    body = bytes(salt) + _canonical_json(fields)
    return hashlib.sha256(PRIVATE_DOMAIN + body).hexdigest()


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEX for c in value)


def _private_object(extra: Mapping[str, Any]) -> dict[str, Any]:
    return {key: extra[key] for key in PRIVATE_FIELDS if key in extra}


def _public_object(extra: Mapping[str, Any], unbound: set[str]) -> dict[str, Any]:
    skip = set(PRIVATE_FIELDS) | set(COVERAGE_FIELDS) | unbound
    return {key: extra[key] for key in extra if key not in skip}


def _coverage_line(block: Mapping[str, Any]) -> str:
    return COVERAGE_PREFIX + json.dumps(
        block, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _append_coverage_line(evidence: str, block: Mapping[str, Any]) -> str:
    line = _coverage_line(block)
    if evidence.endswith("\n"):
        return evidence + line
    return evidence + "\n" + line


def parse_coverage_block(evidence: str) -> dict[str, Any] | None:
    """Return the last-line coverage object, or None when the line is absent.

    Invalid JSON on a coverage line returns ``{"_invalid": True}`` so
    callers can fail the proof instead of treating the row as legacy.
    """
    if not isinstance(evidence, str) or evidence == "":
        return None
    last = evidence.split("\n")[-1]
    if not last.startswith(COVERAGE_PREFIX):
        return None
    raw = last[len(COVERAGE_PREFIX) :]
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return {"_invalid": True}
    if not isinstance(obj, dict):
        return {"_invalid": True}
    return obj


def apply_supplement(evidence: str, extra: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Bind public extras and the private salted commitment into evidence.

    Caller-supplied coverage keys are dropped. This writer covers every
    public key, so ``unbound_fields`` is empty.
    """
    if not isinstance(evidence, str):
        raise ValueError("evidence must be a string")
    cleaned: dict[str, Any] = {}
    for key, value in dict(extra or {}).items():
        if key in COVERAGE_FIELDS or key in CORE_KEYS:
            continue
        cleaned[key] = value
    salt = secrets.token_bytes(PRIVATE_SALT_BYTES)
    public = _public_object(cleaned, set())
    private = _private_object(cleaned)
    block = {
        "schema": SUPPLEMENT_SCHEMA,
        "public_commitment": public_commitment(public),
        "private_commitment": private_commitment(private, salt),
        "private_salt": salt.hex(),
        "unbound_fields": [],
    }
    stored = dict(cleaned)
    stored["supplement_schema"] = block["schema"]
    stored["public_commitment"] = block["public_commitment"]
    stored["private_commitment"] = block["private_commitment"]
    stored["private_salt"] = block["private_salt"]
    stored["unbound_fields"] = []
    return _append_coverage_line(evidence, block), stored


def _where(index: int | None) -> str:
    return f"index {index}: " if index is not None else ""


def _coverage_shell(index: int | None) -> dict[str, Any]:
    shell: dict[str, Any] = {
        "schema": None,
        "coverage_status": "unbound",
        "covered_public": [],
        "covered_private": [],
        "private_fields": [],
        "unbound_fields": [],
    }
    if index is not None:
        shell["index"] = index
    return shell


def supplement_issues(obj: Mapping[str, Any], *, index: int | None = None) -> dict[str, Any]:
    """Check one receipt object. Legacy rows are unbound, not failures.

    ``errors`` is empty when the core row is legacy or the commitments
    match. A commitment mismatch, a broken coverage line, or a field
    that is neither covered nor listed unbound is an error.
    """
    extra = {key: value for key, value in obj.items() if key not in CORE_KEYS}
    coverage = _coverage_shell(index)
    errors: list[str] = []
    where = _where(index)
    evidence = obj.get("evidence")
    block = parse_coverage_block(evidence) if isinstance(evidence, str) else None
    if block is None:
        coverage["unbound_fields"] = sorted(extra)
        return {"errors": errors, "coverage": coverage}
    if block.get("_invalid"):
        coverage["coverage_status"] = "fail"
        errors.append(f"{where}supplement coverage line is not valid JSON")
        return {"errors": errors, "coverage": coverage}

    unexpected = sorted(set(block) - set(_BLOCK_KEYS))
    missing = [key for key in _BLOCK_KEYS if key not in block]
    if unexpected or missing or block.get("schema") != SUPPLEMENT_SCHEMA:
        coverage["coverage_status"] = "fail"
        errors.append(f"{where}supplement coverage block does not match {SUPPLEMENT_SCHEMA}")
        return {"errors": errors, "coverage": coverage}

    unbound, unbound_error = _parse_unbound(block.get("unbound_fields"))
    if unbound_error or unbound is None:
        coverage["coverage_status"] = "fail"
        errors.append(f"{where}{unbound_error or 'unbound_fields is invalid'}")
        return {"errors": errors, "coverage": coverage}

    reserved = set(PRIVATE_FIELDS) | set(COVERAGE_FIELDS) | set(CORE_KEYS)
    for name in unbound:
        if name in reserved:
            errors.append(f"{where}unbound_fields cannot name {name}")
        elif name not in extra:
            errors.append(f"{where}unbound_fields names missing field {name}")
    if errors:
        coverage["coverage_status"] = "fail"
        coverage["unbound_fields"] = list(unbound)
        return {"errors": errors, "coverage": coverage}

    salt = bytes.fromhex(block["private_salt"]) if _is_hex64(block.get("private_salt")) else None
    if salt is None or not _is_hex64(block.get("public_commitment")) or not _is_hex64(
        block.get("private_commitment")
    ):
        coverage["coverage_status"] = "fail"
        errors.append(f"{where}supplement commitment fields are not 64 lowercase hex characters")
        return {"errors": errors, "coverage": coverage}

    public = _public_object(extra, set(unbound))
    private = _private_object(extra)
    try:
        expect_public = public_commitment(public)
        expect_private = private_commitment(private, salt)
    except ValueError as exc:
        coverage["coverage_status"] = "fail"
        coverage["unbound_fields"] = list(unbound)
        errors.append(f"{where}{exc}")
        return {"errors": errors, "coverage": coverage}
    if expect_public != block["public_commitment"]:
        errors.append(f"{where}public supplementary commitment does not match")
    if expect_private != block["private_commitment"]:
        errors.append(f"{where}private supplementary commitment does not match")

    row_checks = {
        "supplement_schema": block["schema"],
        "public_commitment": block["public_commitment"],
        "private_commitment": block["private_commitment"],
        "private_salt": block["private_salt"],
        "unbound_fields": unbound,
    }
    for key, expect in row_checks.items():
        if extra.get(key) != expect:
            errors.append(f"{where}stored {key} does not match the coverage block")

    coverage["schema"] = SUPPLEMENT_SCHEMA
    coverage["covered_public"] = sorted(public)
    coverage["covered_private"] = sorted(private)
    coverage["private_fields"] = list(PRIVATE_FIELDS)
    coverage["unbound_fields"] = list(unbound)
    coverage["coverage_status"] = "fail" if errors else "bound"
    return {"errors": errors, "coverage": coverage}


def _parse_unbound(value: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(value, list):
        return None, "unbound_fields must be a list"
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or item == "":
            return None, "unbound_fields entries must be non-empty strings"
        names.append(item)
    if len(names) != len(set(names)):
        return None, "unbound_fields has duplicates"
    return names, None


def compose_evidence(
    body: str,
    *,
    kind: str,
    child_impact: str,
    file_sha256: str | None = None,
    file_name: str | None = None,
) -> str:
    """Put required child-impact (and optional file hash) into hashed evidence."""
    lines = [
        f"KIND: {kind}",
        f"CHILD_IMPACT: {child_impact.strip()}",
    ]
    if file_sha256:
        lines.append(f"FILE_SHA256: {file_sha256}")
    if file_name:
        lines.append(f"FILE_NAME: {file_name}")
    lines.append("")
    lines.append(body.rstrip() if body else "(no additional body)")
    return "\n".join(lines)


class ForgeStore:
    """JSONL-backed store. Chain is in-memory; this class writes extras."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "chain.jsonl"
        self._load()

    def _load(self) -> None:
        receipts: list[Receipt] = []
        extras: list[dict[str, Any]] = []
        if self.path.is_file():
            text = self.path.read_text(encoding="utf-8")
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                receipts.append(Receipt.from_dict(obj))
                extras.append({k: v for k, v in obj.items() if k not in CORE_KEYS})
        self.chain = Chain(receipts)
        self._extras = extras

    def reload(self) -> None:
        self._load()

    def __len__(self) -> int:
        return len(self.chain)

    def records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for rec, extra in zip(self.chain, self._extras, strict=True):
            row = rec.to_dict()
            row.update(extra)
            out.append(row)
        return out

    def records_of(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.records() if r.get("kind") == kind]

    def get_by_hash(self, digest: str) -> dict[str, Any] | None:
        want = (digest or "").strip().lower()
        if not want:
            return None
        for row in self.records():
            if str(row.get("hash") or "").lower() == want:
                return row
        return None

    def save_import_file(self, receipt: dict[str, Any]) -> Path:
        from forgereceipts.exchange import dump_receipt

        digest = str(receipt.get("hash") or "").strip().lower()
        if len(digest) != 64:
            raise ValueError("imported receipt needs a 64-character hash")
        dest_dir = self.data_dir / "imports"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{digest}.json"
        dest.write_text(dump_receipt(receipt), encoding="utf-8")
        return dest

    def append_import(
        self,
        source: dict[str, Any],
        *,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        from forgereceipts.exchange import verify_one
        from forgereceipts.plain import PlainError

        checked = verify_one(source)
        if not checked.get("ok"):
            raise PlainError(str(checked.get("plain") or "This receipt does not match its hash."))
        digest = str(source.get("hash") or checked.get("hash") or "")
        self.save_import_file(source)
        name = str(source.get("file_name") or source.get("summary") or "receipt.json")
        child_impact = (
            "Imported a local copy of a receipt. A receipt is not legal proof."
        )
        composed = compose_evidence(
            f"Imported receipt hash {digest}",
            kind=KIND_IMPORT,
            child_impact=child_impact,
            file_sha256=digest,
            file_name=name,
        )
        extra: dict[str, Any] = {
            "kind": KIND_IMPORT,
            "child_impact": child_impact,
            "imported": True,
            "imported_hash": digest,
            "file_sha256": digest,
            "file_name": name,
        }
        return self.append(
            summary=str(source.get("summary") or f"Imported receipt {digest[:12]}"),
            evidence=composed,
            confidence=1.0,
            timestamp=timestamp,
            extra=extra,
        )

    def append(
        self,
        *,
        summary: str,
        evidence: str,
        confidence: float = 1.0,
        timestamp: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Reject a blank body before the coverage line is appended, so that
        # line cannot by itself satisfy TemporalLock's non-empty evidence rule.
        validate_evidence(evidence)
        evidence, extra = apply_supplement(evidence, extra)
        rec = self.chain.append(
            summary=summary,
            evidence=evidence,
            confidence=confidence,
            timestamp=timestamp,
        )
        self._extras.append(extra)
        row = rec.to_dict()
        row.update(extra)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
            fh.write("\n")
            fh.flush()
        return row

    def append_incident(
        self,
        *,
        summary: str,
        evidence: str,
        child_impact: str,
        confidence: float = 1.0,
        timestamp: str | None = None,
        file_sha256: str | None = None,
        file_name: str | None = None,
    ) -> dict[str, Any]:
        child_impact = (child_impact or "").strip()
        if not child_impact:
            raise ValueError("child_impact is required")
        composed = compose_evidence(
            evidence,
            kind=KIND_INCIDENT,
            child_impact=child_impact,
            file_sha256=file_sha256,
            file_name=file_name,
        )
        extra: dict[str, Any] = {
            "kind": KIND_INCIDENT,
            "child_impact": child_impact,
        }
        if file_sha256:
            extra["file_sha256"] = file_sha256
        if file_name:
            extra["file_name"] = file_name
        return self.append(
            summary=summary,
            evidence=composed,
            confidence=confidence,
            timestamp=timestamp,
            extra=extra,
        )

    def append_journal(
        self,
        *,
        summary: str,
        evidence: str,
        child_impact: str,
        confidence: float = 1.0,
        timestamp: str | None = None,
        file_sha256: str | None = None,
        file_name: str | None = None,
        private_note: str | None = None,
    ) -> dict[str, Any]:
        child_impact = (child_impact or "").strip()
        if not child_impact:
            raise ValueError("child_impact is required")
        composed = compose_evidence(
            evidence,
            kind=KIND_JOURNAL,
            child_impact=child_impact,
            file_sha256=file_sha256,
            file_name=file_name,
        )
        extra: dict[str, Any] = {
            "kind": KIND_JOURNAL,
            "child_impact": child_impact,
        }
        if file_sha256:
            extra["file_sha256"] = file_sha256
        if file_name:
            extra["file_name"] = file_name
        if private_note:
            # Plaintext stays off the core-hash preimage. apply_supplement
            # commits it with a salted hash inside the evidence coverage block.
            extra["private_note"] = private_note
        return self.append(
            summary=summary,
            evidence=composed,
            confidence=confidence,
            timestamp=timestamp,
            extra=extra,
        )

    def append_forensics(
        self,
        *,
        summary: str,
        file_sha256: str,
        file_name: str,
        child_impact: str = "Hash of a local file retained for later re-verification.",
        confidence: float = 1.0,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        if not file_sha256:
            raise ValueError("file_sha256 is required")
        composed = compose_evidence(
            f"SHA-256 of local file {file_name!r} stored for chain-of-custody.",
            kind=KIND_FORENSICS,
            child_impact=child_impact,
            file_sha256=file_sha256,
            file_name=file_name,
        )
        extra = {
            "kind": KIND_FORENSICS,
            "child_impact": child_impact,
            "file_sha256": file_sha256,
            "file_name": file_name,
        }
        return self.append(
            summary=summary,
            evidence=composed,
            confidence=confidence,
            timestamp=timestamp,
            extra=extra,
        )

    def verify(self) -> VerifyResult:
        result = self.chain.verify()
        errors = list(result.errors)
        for index, row in enumerate(self.records()):
            errors.extend(supplement_issues(row, index=index)["errors"])
        if errors == list(result.errors):
            return result
        return VerifyResult(
            ok=not errors,
            length=result.length,
            first_hash=result.first_hash,
            last_hash=result.last_hash,
            errors=errors,
        )

    def refuse_mutate(self) -> None:
        raise AppendOnlyError(
            "cannot mutate: ForgeReceipts/TemporalLock is append-only; "
            "record a correction as a new receipt"
        )


def verify_jsonl(text: str) -> dict[str, Any]:
    """Load a chain JSONL string and return PASS/FAIL plus coverage.

    Core hash and links come from TemporalLock. Supplementary commitments
    are checked here. Legacy rows with no coverage line stay valid for
    the core hash and list every extra key under ``unbound_fields``.
    """
    receipts: list[Receipt] = []
    parsed: list[tuple[int, dict[str, Any]]] = []
    errors: list[str] = []
    for i, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("line is not a JSON object")
            receipts.append(Receipt.from_dict(obj))
            parsed.append((i, obj))
        except Exception as exc:  # noqa: BLE001 — surface parse errors to the UI
            errors.append(f"line {i}: {exc}")
    if errors and not receipts:
        return {
            "ok": False,
            "verdict": "FAIL",
            "length": 0,
            "errors": errors,
            "first_hash": None,
            "last_hash": None,
            "coverage": [],
        }
    result = Chain(receipts).verify()
    coverage: list[dict[str, Any]] = []
    supplement_errors: list[str] = []
    for index, obj in parsed:
        issues = supplement_issues(obj, index=index)
        coverage.append(issues["coverage"])
        supplement_errors.extend(issues["errors"])
    all_errors = errors + list(result.errors) + supplement_errors
    ok = result.ok and not errors and not supplement_errors
    return {
        "ok": ok,
        "verdict": "PASS" if ok else "FAIL",
        "length": result.length,
        "errors": all_errors,
        "first_hash": result.first_hash,
        "last_hash": result.last_hash,
        "coverage": coverage,
    }


def hashed_file_count(records: Iterable[dict[str, Any]]) -> int:
    n = 0
    seen: set[str] = set()
    for rec in records:
        digest = rec.get("file_sha256")
        if isinstance(digest, str) and digest and digest not in seen:
            seen.add(digest)
            n += 1
    return n
