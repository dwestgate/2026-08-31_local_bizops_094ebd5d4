"""Focused smoke for atomic state, registry, locking, and roll-up."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from solet_manager.errors import (  # noqa: E402
    InstanceUnmanagedError,
    StateConflictError,
    StateError,
)
from solet_manager.models import CheckpointStatus, InstanceRecord, TransactionStatus  # noqa: E402
from solet_manager.registry import InstanceRegistry  # noqa: E402
from solet_manager.release_lock import SeedLock  # noqa: E402
from solet_manager.state_io import atomic_write_json, instance_lock, load_json_object  # noqa: E402
from solet_manager.transaction import (  # noqa: E402
    Transaction,
    assert_resume_identity,
    load_transaction,
    roll_up_transaction,
    write_transaction,
)

_CHECKS = 0


def _check(condition: object, label: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not condition:
        raise AssertionError(label)


def _raises(error: type[BaseException], callback: object, label: str) -> None:
    try:
        callback()  # type: ignore[operator]
    except error:
        _check(True, label)
    else:
        _check(False, label)


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        state = root / "state.json"
        atomic_write_json(state, {"schema_version": 1, "value": "ok"})
        _check(stat.S_IMODE(state.stat().st_mode) == 0o600, "atomic state is 0600")
        _check(load_json_object(state) == {"schema_version": 1, "value": "ok"}, "atomic round trip")
        state.write_text('{"truncated":', encoding="utf-8")
        state.chmod(0o600)
        _raises(StateError, lambda: load_json_object(state), "truncated state refused")
        state.write_text("{}", encoding="utf-8")
        state.chmod(0o644)
        _raises(StateError, lambda: load_json_object(state), "broad mode refused")

        registry = InstanceRegistry(root / "config" / "instances.json")
        record = InstanceRecord(
            name="bizops",
            target=str(root / "Solets" / "bizops"),
            launcher=str(root / "bin" / "bizops"),
            seed_repository="https://github.com/solet-public/macos-bizops.git",
            seed_tag="release-1",
            seed_commit="a" * 40,
            seed_tree_hash="b" * 40,
            profile="macos-bizops",
            flow_id="macos.repository_setup",
            flow_source_revision="a" * 40,
            flow_contract_digest="sha256:" + "d" * 64,
            created_at="2026-08-21T03:30:00Z",
            updated_at="2026-08-21T03:30:00Z",
        )
        registry.add(record)
        _check(registry.get("bizops") == record, "registry round trip")
        _check([item.name for item in registry.list()] == ["bizops"], "registry list stable")
        tagless_record = InstanceRecord(
            **{**record.__dict__, "name": "tagless", "seed_tag": None}
        )
        registry.add(tagless_record)
        _check(registry.get("tagless") == tagless_record, "tagless registry round trip")
        bad_record = InstanceRecord(**{**record.__dict__, "launcher": "/opt/homebrew/Cellar/solet/1/bin/solet"})
        _raises(StateError, lambda: registry.add(bad_record), "formula-keg path rejected")
        unmanaged_target = root / "unmanaged-target"
        unmanaged_target.mkdir()
        try:
            registry.require("unmanaged", candidate_target=unmanaged_target)
        except InstanceUnmanagedError as exc:
            _check(
                exc.repair == (
                    "Resume the same reviewed transaction with 'solet create unmanaged'. "
                    "Do not edit the registry by hand or adopt an arbitrary target."
                ),
                "unmanaged target names only same-fingerprint create continuation",
            )
        else:
            _check(False, "unmanaged target refuses arbitrary directory authority")
        provisional = InstanceRecord(
            **{
                **record.__dict__,
                "name": "incomplete",
                "lifecycle_state": "setup_incomplete",
                "input_fingerprint": "sha256:" + "e" * 64,
                "expected_router_name": "incomplete",
                "expected_router_socket": str(root / "runtime" / "incomplete.router.sock"),
                "expected_router_port_range": "8800-8999",
            }
        )
        registry.add(provisional)
        _check(
            registry.get("incomplete") == provisional,
            "setup-incomplete transaction materialization is retained in the closed registry",
        )
        upgraded = InstanceRecord(
            **{**provisional.__dict__, "lifecycle_state": "verified"}
        )
        registry.add(upgraded)
        _check(
            registry.get("incomplete") == upgraded,
            "same-fingerprint completion atomically upgrades the provisional record",
        )
        pending_mismatch = InstanceRecord(
            **{
                **provisional.__dict__,
                "name": "fingerprint-mismatch",
            }
        )
        registry.add(pending_mismatch)
        fingerprint_mismatch = InstanceRecord(
            **{
                **pending_mismatch.__dict__,
                "lifecycle_state": "verified",
                "input_fingerprint": "sha256:" + "f" * 64,
            }
        )
        _raises(
            StateConflictError,
            lambda: registry.add(fingerprint_mismatch),
            "different transaction fingerprint cannot upgrade provisional authority",
        )

        verified = {"stage": CheckpointStatus.VERIFIED}
        complete = {"probe": CheckpointStatus.VERIFIED}
        _check(
            roll_up_transaction(verified, complete) is TransactionStatus.VERIFIED,
            "roll-up verified",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.FAILED}, complete) is TransactionStatus.FAILED,
            "roll-up failed precedence",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.BLOCKED}, {"p": CheckpointStatus.AWAITING_USER}) is TransactionStatus.BLOCKED,
            "roll-up blocked precedence",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.AWAITING_USER}, complete) is TransactionStatus.AWAITING_USER,
            "roll-up awaiting user",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.APPLYING}, complete) is TransactionStatus.APPLYING,
            "roll-up applying",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.APPLIED}, complete) is TransactionStatus.PENDING,
            "applied is not verified",
        )
        _check(
            roll_up_transaction({"s": CheckpointStatus.DECLINED}, complete) is TransactionStatus.VERIFIED,
            "optional decline permits verified roll-up",
        )

        seed = SeedLock(
            "https://github.com/solet-public/macos-bizops.git",
            "release-1",
            "a" * 40,
            "b" * 40,
            "c" * 64,
            "bizops",
        )
        transaction = Transaction.create(
            name="bizops",
            target=root / "Solets" / "bizops",
            input_fingerprint="sha256:" + "1" * 64,
            answers={
                "schema_version": 1,
                "flow_id": "macos.repository_setup",
                "flow_source_revision": "a" * 40,
                "name": "bizops",
                "target": str(root / "Solets" / "bizops"),
                "public_inputs": {},
                "decisions": {},
                "consents": {},
                "resolution_evidence": [],
            },
            seed=seed,
            flow_id="macos.repository_setup",
            flow_source_revision="a" * 40,
            flow_contract_digest="sha256:" + "d" * 64,
            stage_ids=("preflight",),
            completion_probe_ids=("doctor",),
        )
        transaction_path = root / "state" / "transactions" / "bizops.json"
        projection_dir = Path(transaction.target) / ".solet"
        projection_dir.mkdir(parents=True, mode=0o700)
        write_transaction(transaction_path, transaction)
        assert_resume_identity(
            transaction,
            name=transaction.name,
            target=Path(transaction.target),
            input_fingerprint=transaction.input_fingerprint,
        )
        _check(True, "same transaction fingerprint resumes")
        _raises(
            StateConflictError,
            lambda: assert_resume_identity(
                transaction,
                name=transaction.name,
                target=Path(transaction.target),
                input_fingerprint="sha256:" + "0" * 64,
            ),
            "changed transaction fingerprint refuses resume",
        )
        loaded = load_transaction(transaction_path)
        _check(
            loaded is not None and loaded.seed.release_tag == "release-1",
            "journal retains seed lock",
        )
        _check(loaded is not None and loaded == transaction, "journal round trip")
        projection_path = projection_dir / "install-state.json"
        projection = json.loads(projection_path.read_text(encoding="utf-8"))
        _check(
            projection
            == {
                "name": transaction.name,
                "target": transaction.target,
                "flow_id": transaction.flow_id,
                "flow_source_revision": transaction.flow_source_revision,
                "answers_fingerprint": transaction.answers_fingerprint,
            },
            "manager journal writes the exact non-secret target-side projection",
        )
        tagless_seed = SeedLock(
            "https://github.com/solet-public/tagless-seed.git",
            None,
            "a" * 40,
            "b" * 40,
            None,
            "tagless",
        )
        tagless_transaction = Transaction.create(
            name="tagless",
            target=root / "Solets" / "tagless",
            input_fingerprint="sha256:" + "2" * 64,
            answers=transaction.answers,
            seed=tagless_seed,
            flow_id=transaction.flow_id,
            flow_source_revision=transaction.flow_source_revision,
            flow_contract_digest=transaction.flow_contract_digest,
            stage_ids=("preflight",),
            completion_probe_ids=("doctor",),
        )
        tagless_transaction_path = root / "state" / "transactions" / "tagless.json"
        write_transaction(tagless_transaction_path, tagless_transaction)
        loaded_tagless = load_transaction(tagless_transaction_path)
        _check(
            loaded_tagless is not None and loaded_tagless.seed.release_tag is None,
            "tagless journal round trip",
        )

        bound = transaction.bind_operations({"first": "preflight", "second": "preflight"})
        first_attempt = {
            "operation_id": "first",
            "stage_id": "preflight",
            "phase": "post_probe",
            "attempt": 1,
            "request_id": "8f2f3ed3-03fc-4f58-915e-eb400a172a67",
            "checkpoint_status": "verified",
            "error_kind": None,
            "retry_safe": True,
            "planned_actions": [],
            "evidence": [],
            "repair": None,
            "recorded_at": "2026-08-21T03:30:00Z",
        }
        after_first = bound.with_operation_status(
            "first",
            CheckpointStatus.VERIFIED,
            attempt=first_attempt,
        )
        invalid_request_id = json.loads(json.dumps(after_first.to_dict()))
        invalid_request_id["operation_attempts"][0][  # type: ignore[index]
            "request_id"
        ] = "not-a-uuid"
        _raises(
            StateError,
            lambda: Transaction.from_dict(invalid_request_id),
            "corrupt operation attempt request id refused",
        )
        _check(
            after_first.stages["preflight"] is CheckpointStatus.PENDING,
            "first verified operation cannot verify multi-operation stage",
        )
        after_second = after_first.with_operation_status("second", CheckpointStatus.VERIFIED)
        _check(
            after_second.stages["preflight"] is CheckpointStatus.VERIFIED,
            "stage verifies only after every selected operation",
        )
        write_transaction(transaction_path, after_first)
        refreshed_projection = json.loads(projection_path.read_text(encoding="utf-8"))
        _check(
            refreshed_projection["answers_fingerprint"] == after_first.answers_fingerprint,
            "subsequent manager journal writes keep the target projection synchronized",
        )
        interrupted = load_transaction(transaction_path)
        _check(
            interrupted is not None and interrupted.operation_attempts[0]["operation_id"] == "first" and interrupted.stages["preflight"] == CheckpointStatus.PENDING,
            "interrupted attempt preserves truthful operation and stage state",
        )

        lock_path = root / "locks" / "bizops.lock"
        entered: list[str] = []

        def first() -> None:
            with instance_lock(lock_path):
                entered.append("first")
                time.sleep(0.15)
                entered.append("first_done")

        def second() -> None:
            time.sleep(0.03)
            with instance_lock(lock_path):
                entered.append("second")

        one = threading.Thread(target=first)
        two = threading.Thread(target=second)
        one.start()
        two.start()
        one.join()
        two.join()
        _check(entered == ["first", "first_done", "second"], "same-name mutation serializes")
        absent_lock = root / "locks" / "dry.lock"
        with instance_lock(absent_lock, create=False) as handle:
            _check(handle is None, "dry lock has no handle when absent")
        _check(not absent_lock.exists(), "dry lock creates no file")

        parsed = json.loads(transaction_path.read_text(encoding="utf-8"))
        parsed["status"] = "verified"
        atomic_write_json(transaction_path, parsed)
        _raises(StateError, lambda: load_transaction(transaction_path), "inconsistent roll-up refused")

    print(f"state_transaction_smoke OK: {_CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
