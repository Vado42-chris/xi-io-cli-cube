from __future__ import annotations

import argparse
import os
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .discovery import discover_host
from .manifest import load_manifest, verify_payload
from .dependency_binding import bind_dependency_manifest, adopt_existing_dependency_binding
from .dependency_receipt_verification import verify_dependency_binding_receipt
from .diagnostics import diagnostic_bundle, evidence_status
from .observability import OperationJournal, inspect_operation, list_operations
from .redaction import redact_text
from .transaction import apply_install, plan_install, rollback
from .consent import SCOPES, authorize, compile_policy, read_receipt, replace_receipt, write_receipt
from .service_profile import compile_service_activation, load_service_profile
from .update_request import authorize_update, load_update_request
from .runtime_profile import load_runtime_profile, qualify_update_request
from .runtime_activation import activate_runtime_profile, revoke_runtime_consent, verify_runtime_activation_receipt
from .runtime_config import materialize_runtime_config


def _native_windows_predecessor_args(args):
    inputs=(args.windows_predecessor_manifest,args.windows_predecessor_receipt,args.windows_predecessor_sha256)
    if not any(part is not None for part in inputs):
        return None
    if not all(part is not None for part in inputs) or not args.verified_upgrade or args.application_root is not None:
        raise RuntimeError("WINDOWS_NATIVE_UPGRADE_EXACT_PREDECESSOR_REQUIRED")
    if os.name!="nt":
        raise RuntimeError("WINDOWS_NATIVE_ORIGIN_HOST_REQUIRED")
    return load_manifest(inputs[0]),inputs[1],inputs[2]


def _refs_from_items(items: list[Any]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for item in items:
        data = item if isinstance(item, dict) else getattr(item, "__dict__", {})
        if not isinstance(data, dict):
            continue
        scope = data.get("destination_scope")
        destination = data.get("destination")
        if isinstance(scope, str) and isinstance(destination, str):
            ref = {"destination_scope": scope, "destination": destination}
            action = data.get("action")
            if isinstance(action, str):
                ref["action"] = action
            refs.append(ref)
    return refs


def _receipt_refs(receipt_path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return _refs_from_items(entries if isinstance(entries, list) else [])


def _expected_action(cmd: str) -> str:
    return {
        "discover": "discover local host capabilities without mutation",
        "verify-payload": "verify immutable product payload custody",
        "adopt-installed-dependency": "bind existing installed receipt and fresh readback without another apply",
        "verify-dependency-binding": "reopen and verify installed dependency binding custody without mutation",
        "verify-runtime-activation": "reopen runtime activation custody and re-probe live service generations without mutation",
        "plan": "compile an installation plan without mutation",
        "inspect-native-windows-upgrade": "read exact native rollback intent and custody without mutation",
        "apply": "apply an explicitly approved installation transaction",
        "rollback": "rollback an explicitly approved installation transaction",
        "consent-write": "store explicit local install/update permissions",
        "consent-update": "replace local install/update permissions with compare-and-swap",
        "consent-status": "read the local install/update permission receipt",
        "consent-check": "evaluate one requested operation against local permission",
        "service-activation": "compile a consent-bound local service activation packet",
        "update-authorize": "authorize a central update request against local consent",
        "activate-runtime": "activate explicitly opted-in runtime services and persist consent/readback",
        "materialize-runtime-config": "materialize explicitly approved runtime configuration and verify readback",
        "revoke-runtime-consent": "revoke future managed-update consent without silently stopping services",
        "qualify-update": "qualify a central update request against local runtime consent without executing it",
        "diagnostic-bundle": "export a redacted diagnostic bundle to an explicitly approved external path",
    }.get(cmd, cmd)


def _meta_command(args: argparse.Namespace) -> int | None:
    if args.cmd == "operations":
        print(json.dumps(list_operations(), indent=2))
        return 0
    if args.cmd == "inspect-operation":
        print(json.dumps(inspect_operation(args.target_operation_id), indent=2))
        return 0
    if args.cmd == "diagnostic-bundle" and args.output is None:
        result = diagnostic_bundle(args.source_operation_id)
        print(json.dumps(result, indent=2))
        return 0
    if args.cmd == "evidence-status":
        print(json.dumps(evidence_status(), indent=2))
        return 0
    return None


def _print_meta_failure(exc: Exception) -> int:
    print(
        json.dumps(
            {
                "error": redact_text(str(exc)) or exc.__class__.__name__,
                "failure_category": exc.__class__.__name__,
                "operation_id": None,
                "observability_meta_command": True,
            },
            indent=2,
        ),
        file=sys.stderr,
    )
    return 1


def _finish_terminal_or_report_unknown(
    journal: OperationJournal,
    outcome: str,
    observed_result: str,
    *,
    expected_action: str,
    execution_result: str,
    do_not_retry_before_reconcile: bool = False,
    **kwargs: Any,
) -> bool:
    try:
        journal.finish(
            outcome,
            observed_result,
            expected_action=expected_action,
            **kwargs,
        )
        return True
    except Exception as exc:
        payload = {
            "error": "operation result was observed but terminal evidence could not be finalized; evidence state is unknown",
            "failure_category": "observability_finalization_failed",
            "observed_result": redact_text(str(exc)) or exc.__class__.__name__,
            "operation_id": journal.operation_id,
            "correlation_id": journal.correlation_id,
            "execution_result": execution_result,
            "evidence_state": "unknown",
            "do_not_retry_before_reconcile": do_not_retry_before_reconcile,
            "recommended_next_action": (
                "reconcile the receipt and current installed state before any retry"
                if do_not_retry_before_reconcile
                else f"inspect-operation {journal.operation_id}; retry only if the underlying operation itself must be repeated"
            ),
        }
        print(json.dumps(payload, indent=2), file=sys.stderr)
        return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="xi-io-installer")
    p.add_argument("--operation-id", help="optional caller-supplied operation identifier")
    p.add_argument("--correlation-id", help="optional caller-supplied correlation identifier")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    vp = sub.add_parser("verify-payload")
    vp.add_argument("manifest", type=Path)
    vp.add_argument("payload_root", type=Path)
    pp = sub.add_parser("plan")
    pp.add_argument("manifest", type=Path)
    pp.add_argument("payload_root", type=Path)
    pp.add_argument("--application-root", type=Path, default=None, help="explicit root for the application destination scope; no default")
    pp.add_argument("--verified-upgrade", action="store_true", help="plan a digest-checked backup replacement of same_hash_ok destinations that hold a predecessor")
    ap = sub.add_parser("apply")
    ap.add_argument("manifest", type=Path)
    ap.add_argument("payload_root", type=Path)
    ap.add_argument("receipt", type=Path)
    ap.add_argument("--approve", action="store_true", help="required for mutation")
    ap.add_argument("--application-root", type=Path, default=None, help="explicit root for the application destination scope; no default")
    ap.add_argument("--verified-upgrade", action="store_true", help="replace same_hash_ok destinations that hold a predecessor, only after a digest-checked backup; rollback restores it")
    for selected in (pp,ap):
        selected.add_argument("--windows-predecessor-manifest",type=Path)
        selected.add_argument("--windows-predecessor-receipt",type=Path)
        selected.add_argument("--windows-predecessor-sha256")
    for selected in (pp, ap):
        selected.add_argument("--executable-migration-destination", help="one existing xdg_data executable destination; all other manifest rows remain unapplied")
        selected.add_argument("--expected-executable-manifest-sha256", help="exact approved immutable source manifest SHA-256")
        selected.add_argument("--executable-parent-mode", type=lambda v:int(v,8), help="explicit reviewed 0700/0755 parent permission removal")
    pp.add_argument("--executable-migration-receipt", type=Path, help="exact private receipt coordinate for reviewed executable migration")
    ap.add_argument("--approved-executable-plan-sha256", help="exact native guarded executable migration plan digest")
    pp.add_argument("--windows-upgrade-receipt",type=Path,help="receipt coordinate bound into the reviewed Windows plan")
    ap.add_argument("--approved-windows-plan-sha256",help="digest of the exact native Windows upgrade plan")
    ap.add_argument("--native-windows-fresh-origin",action="store_true",
                    help="create-only install in an existing private NTFS root and issue a native preimage receipt")
    vd = sub.add_parser("verify-dependency-binding")
    vd.add_argument("binding_receipt", type=Path)
    vd.add_argument("expected_dependency_id")
    vd.add_argument("expected_owner_repo")
    vd.add_argument("expected_generation")
    vd.add_argument("--require-install-receipt-custody",action="store_true",help="refuse historical bindings without exact fresh install-receipt digest and classification custody")
    vd.add_argument("--expect-full-windows-content-count",type=int,
                    help="require an independently reopened Windows adoption covering this many files")
    va = sub.add_parser("verify-runtime-activation")
    va.add_argument("activation_receipt", type=Path)
    va.add_argument("expected_profile_id")
    va.add_argument("expected_product_id")
    va.add_argument("expected_profile_generation")
    bp = sub.add_parser("bind-dependency-manifest")
    bp.add_argument("manifest", type=Path)
    bp.add_argument("payload_root", type=Path)
    bp.add_argument("install_receipt", type=Path)
    bp.add_argument("binding_receipt", type=Path)
    bp.add_argument("expected_dependency_id")
    bp.add_argument("expected_owner_repo")
    bp.add_argument("expected_generation")
    bp.add_argument("--descriptor", type=Path, help="separate dependency/runtime descriptor for strict product manifests")
    bp.add_argument("--application-root", type=Path, default=None, help="explicit root for application-scoped dependency exports; no XDG fallback")
    bp.add_argument("--approve", action="store_true", help="required for dependency installation")
    ae = sub.add_parser("adopt-installed-dependency")
    ae.add_argument("manifest", type=Path)
    ae.add_argument("existing_install_receipt", type=Path)
    ae.add_argument("binding_receipt", type=Path)
    ae.add_argument("expected_dependency_id")
    ae.add_argument("expected_owner_repo")
    ae.add_argument("expected_generation")
    ae.add_argument("--descriptor", type=Path)
    ae.add_argument("--application-root", type=Path)
    ae.add_argument("--expected-install-receipt-sha256",
                    help="exact digest of the existing private install receipt; required on Windows")
    ae.add_argument("--approve", action="store_true", help="required to create only the verified binding receipt")
    ni = sub.add_parser("inspect-native-windows-upgrade")
    ni.add_argument("receipt",type=Path)
    ni.add_argument("expected_plan_sha256")
    rp = sub.add_parser("rollback")
    rp.add_argument("receipt", type=Path)
    rp.add_argument("--application-root", type=Path, default=None, help="explicit root for the application destination scope; must match the applied transaction")
    rp.add_argument("--approve", action="store_true", help="required for mutation")
    rp.add_argument("--approved-executable-plan-sha256", help="exact reviewed guarded executable migration plan digest")
    rp.add_argument("--expected-executable-intent-sha256", help="exact durable guarded executable migration intent digest")
    rp.add_argument("--windows-plan-sha256",help="expected reviewed Windows upgrade plan digest")
    rp.add_argument("--windows-intent-sha256",help="independently verified private native upgrade intent digest")

    cp = sub.add_parser("consent-write")
    cp.add_argument("policy", type=Path)
    cp.add_argument("receipt", type=Path)
    cp.add_argument("--approve", action="store_true", help="required to persist permission choices")
    cu = sub.add_parser("consent-update")
    cu.add_argument("policy", type=Path)
    cu.add_argument("receipt", type=Path)
    cu.add_argument("expected_consent_sha256")
    cu.add_argument("--approve", action="store_true", help="required to replace permission choices")
    cs = sub.add_parser("consent-status")
    cs.add_argument("receipt", type=Path)
    cc = sub.add_parser("consent-check")
    cc.add_argument("receipt", type=Path)
    cc.add_argument("scope", choices=SCOPES)
    cc.add_argument("principal_ref")
    cc.add_argument("device_ref")
    cc.add_argument("--product-id")
    cc.add_argument("--service-id")
    sa = sub.add_parser("service-activation")
    sa.add_argument("profile", type=Path)
    sa.add_argument("consent_receipt", type=Path)
    sa.add_argument("principal_ref")
    sa.add_argument("device_ref")
    ua = sub.add_parser("update-authorize")
    ua.add_argument("request", type=Path)
    ua.add_argument("consent_receipt", type=Path)
    ua.add_argument("principal_ref")
    ua.add_argument("device_ref")
    ar = sub.add_parser("activate-runtime")
    ar.add_argument("runtime_profile", type=Path)
    ar.add_argument("consent_receipt", type=Path)
    ar.add_argument("activation_receipt", type=Path)
    ar.add_argument("--grant", action="append", default=[])
    ar.add_argument("--update-policy", choices=["MANUAL","SECURITY_AUTO","MANAGED"])
    ar.add_argument("--principal-ref", default="local-user")
    ar.add_argument("--release-generation", help="exact accepted release generation for RESOLVE_FROM_RELEASE_LOCK profiles")
    ar.add_argument("--approve", action="store_true", help="required for runtime activation")
    mc = sub.add_parser("materialize-runtime-config")
    mc.add_argument("runtime_profile", type=Path)
    mc.add_argument("bindings", type=Path, help="JSON object of explicit runtime environment bindings")
    mc.add_argument("destination", help="relative XDG config destination, e.g. xi-io/sam-law/runtime.env")
    mc.add_argument("--xdg-config-home", type=Path, required=True, help="explicit XDG configuration root; no HOME fallback")
    mc.add_argument("--grant", action="append", default=[])
    mc.add_argument("--principal-ref", default="local-user")
    mc.add_argument("--release-generation", help="exact accepted release generation for RESOLVE_FROM_RELEASE_LOCK profiles")
    mc.add_argument("--approve", action="store_true", help="required to materialize runtime configuration")
    rr = sub.add_parser("revoke-runtime-consent")
    rr.add_argument("consent_receipt", type=Path)
    rr.add_argument("--approve", action="store_true", help="required for consent revocation")
    qu = sub.add_parser("qualify-update")
    qu.add_argument("runtime_profile", type=Path)
    qu.add_argument("consent_receipt", type=Path)
    qu.add_argument("update_request", type=Path)
    qu.add_argument("--release-generation", help="exact accepted release generation for RESOLVE_FROM_RELEASE_LOCK profiles")
    sub.add_parser("operations")
    sub.add_parser("evidence-status")
    ip = sub.add_parser("inspect-operation")
    ip.add_argument("target_operation_id")
    db = sub.add_parser("diagnostic-bundle")
    db.add_argument("source_operation_id")
    db.add_argument("--output", type=Path)
    db.add_argument("--approve", action="store_true", help="required when exporting outside installer-owned evidence state")
    args = p.parse_args(argv)

    try:
        meta = _meta_command(args)
    except Exception as exc:
        return _print_meta_failure(exc)
    if meta is not None:
        return meta

    expected = _expected_action(args.cmd)
    try:
        journal = OperationJournal(
            "installer-kernel",
            args.cmd,
            operation_id=args.operation_id,
            correlation_id=args.correlation_id,
        )
        journal.start(expected, details={"kernel_version": __version__})
    except Exception as exc:
        print(
            json.dumps(
                {
                    "error": "observability unavailable; operation blocked before execution",
                    "failure_category": exc.__class__.__name__,
                    "observed_result": redact_text(str(exc)),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 70

    approval_required = args.cmd in {"apply", "bind-dependency-manifest", "adopt-installed-dependency", "rollback", "consent-write", "consent-update", "activate-runtime", "materialize-runtime-config", "revoke-runtime-consent"} or (
        args.cmd == "diagnostic-bundle" and args.output is not None
    )
    if approval_required and not args.approve:
        finalized = _finish_terminal_or_report_unknown(
            journal,
            "blocked",
            "explicit mutation approval missing",
            expected_action=expected,
            execution_result="not_attempted",
            exit_code=2,
            failure_category="approval_required",
            rollback_eligible=False,
            recommended_next_action="review the requested mutation and retry only with explicit approval",
            details={"kernel_version": __version__},
        )
        if not finalized:
            return 70
        print(
            json.dumps(
                {
                    "error": "explicit approval required; no mutation attempted",
                    "failure_category": "approval_required",
                    "operation_id": journal.operation_id,
                    "correlation_id": journal.correlation_id,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    try:
        if args.cmd == "consent-write":
            policy_raw = json.loads(args.policy.read_text(encoding="utf-8"))
            policy = compile_policy(policy_raw)
            receipt = write_receipt(policy, args.receipt)
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "local permission receipt stored",
                expected_action=expected, execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=[{"kind":"consent_receipt","path":redact_text(str(args.receipt))}],
                rollback_eligible=False,
                details={"kernel_version":__version__,"scopes":receipt["scopes"]},
            )
            if not finalized: return 70
            print(json.dumps(receipt, indent=2))
            return 0
        if args.cmd == "consent-update":
            policy_raw = json.loads(args.policy.read_text(encoding="utf-8"))
            receipt = replace_receipt(
                policy_raw, args.receipt, args.expected_consent_sha256
            )
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "local permission receipt replaced with currentness check",
                expected_action=expected, execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=[{"kind":"consent_receipt","path":redact_text(str(args.receipt))}],
                rollback_eligible=True,
                details={"kernel_version":__version__,"consent_sha256":receipt["consent_sha256"]},
            )
            if not finalized: return 70
            print(json.dumps(receipt, indent=2))
            return 0
        if args.cmd == "consent-status":
            receipt = read_receipt(args.receipt)
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "local permission receipt read and verified",
                expected_action=expected, execution_result="succeeded",
                details={"kernel_version":__version__},
            )
            if not finalized: return 70
            print(json.dumps(receipt, indent=2))
            return 0
        if args.cmd == "consent-check":
            receipt = read_receipt(args.receipt)
            result = authorize(
                receipt, scope=args.scope, principal_ref=args.principal_ref,
                device_ref=args.device_ref, product_id=args.product_id, service_id=args.service_id,
            )
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed" if result["state"]=="CONSENTED" else "blocked",
                "permission evaluation completed",
                expected_action=expected, execution_result="succeeded",
                details={"kernel_version":__version__,"scope":args.scope,"state":result["state"]},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0 if result["state"]=="CONSENTED" else 3
        if args.cmd == "service-activation":
            profile = load_service_profile(args.profile)
            consent = read_receipt(args.consent_receipt)
            result = compile_service_activation(
                profile, consent, principal_ref=args.principal_ref, device_ref=args.device_ref
            )
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "service activation packet compiled",
                expected_action=expected, execution_result="succeeded",
                details={"kernel_version":__version__,"product_id":result.get("product_id")},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "update-authorize":
            request = load_update_request(args.request)
            consent = read_receipt(args.consent_receipt)
            result = authorize_update(
                request, consent, principal_ref=args.principal_ref, device_ref=args.device_ref
            )
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed" if result["state"]=="AUTHORIZED_FOR_WARD_ADMISSION" else "blocked",
                "central update request evaluated against local permission",
                expected_action=expected, execution_result="succeeded",
                details={"kernel_version":__version__,"request_id":result["request_id"],"state":result["state"]},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0 if result["state"]=="AUTHORIZED_FOR_WARD_ADMISSION" else 3
        if args.cmd == "activate-runtime":
            profile = load_runtime_profile(args.runtime_profile, release_generation=args.release_generation)
            result = activate_runtime_profile(
                profile,
                grants=args.grant,
                update_policy=args.update_policy,
                consent_receipt_path=args.consent_receipt,
                activation_receipt_path=args.activation_receipt,
                principal_ref=args.principal_ref,
            )
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "runtime profile activated with local consent and service readback",
                expected_action=expected, execution_result="succeeded",
                do_not_retry_before_reconcile=True, rollback_eligible=True,
                details={"kernel_version":__version__,"consent_ref":result.get("consent_ref")},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "materialize-runtime-config":
            if not args.xdg_config_home.is_absolute():
                raise RuntimeError("RUNTIME_CONFIG_XDG_ROOT_ABSOLUTE_REQUIRED")
            profile = load_runtime_profile(args.runtime_profile, release_generation=args.release_generation)
            bindings = json.loads(args.bindings.read_text(encoding="utf-8"))
            if not isinstance(bindings, dict):
                raise RuntimeError("RUNTIME_CONFIG_BINDINGS_OBJECT_REQUIRED")
            result = materialize_runtime_config(
                profile,
                bindings=bindings,
                destination=args.destination,
                grants=args.grant,
                xdg_config_home=args.xdg_config_home,
                principal_ref=args.principal_ref,
            )
            target = args.xdg_config_home / result["destination"]
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "approved runtime configuration materialized and independently read back",
                expected_action=expected, execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=[{"kind":"runtime_config","path":redact_text(str(target))}],
                rollback_eligible=False,
                details={
                    "kernel_version":__version__,
                    "profile_id":result["profile_id"],
                    "profile_generation":result["profile_generation"],
                    "product_id":result["product_id"],
                    "binding_keys":result["binding_keys"],
                    "sha256":result["sha256"],
                },
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "revoke-runtime-consent":
            result = revoke_runtime_consent(args.consent_receipt)
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed", "runtime managed-update consent revoked",
                expected_action=expected, execution_result="succeeded",
                do_not_retry_before_reconcile=True, rollback_eligible=False,
                details={"kernel_version":__version__},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "qualify-update":
            profile = load_runtime_profile(args.runtime_profile, release_generation=args.release_generation)
            consent = json.loads(args.consent_receipt.read_text(encoding="utf-8"))
            request = json.loads(args.update_request.read_text(encoding="utf-8"))
            result = qualify_update_request(profile, consent, request)
            finalized = _finish_terminal_or_report_unknown(
                journal, "passed" if result.get("state") != "DENIED" else "blocked",
                "central update request qualified against local runtime consent; no effect attempted",
                expected_action=expected, execution_result="not_attempted",
                rollback_eligible=False,
                details={"kernel_version":__version__,"update_state":result.get("state")},
            )
            if not finalized: return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "discover":
            result = discover_host()
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "host discovery completed",
                expected_action=expected,
                execution_result="succeeded",
                details={"kernel_version": __version__},
            )
            if not finalized:
                return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "verify-payload":
            m = load_manifest(args.manifest)
            result = verify_payload(m, args.payload_root)
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "payload custody verified",
                expected_action=expected,
                execution_result="succeeded",
                details={"kernel_version": __version__},
            )
            if not finalized:
                return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "verify-dependency-binding":
            result = verify_dependency_binding_receipt(
                args.binding_receipt,
                expected_dependency_id=args.expected_dependency_id,
                expected_owner_repo=args.expected_owner_repo,
                expected_generation=args.expected_generation,
                require_install_receipt_custody=args.require_install_receipt_custody,
            )
            if (args.expect_full_windows_content_count is not None
                and (args.expect_full_windows_content_count <= 0
                     or result.get("installed_content_files_verified") != args.expect_full_windows_content_count)):
                raise RuntimeError("DEPENDENCY_ADOPTION_FULL_WINDOWS_CONTENT_PROOF_REQUIRED")
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "installed dependency binding custody reopened and verified",
                expected_action=expected,
                execution_result="succeeded",
                rollback_eligible=False,
                details={
                    "kernel_version": __version__,
                    "dependency_id": result["dependency_id"],
                    "accepted_generation": result["accepted_generation"],
                    "custody_verified": result["custody_verified"],
                },
            )
            if not finalized:
                return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "verify-runtime-activation":
            result = verify_runtime_activation_receipt(
                args.activation_receipt,
                expected_profile_id=args.expected_profile_id,
                expected_product_id=args.expected_product_id,
                expected_profile_generation=args.expected_profile_generation,
            )
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "runtime activation receipt and live service generations reopened and verified",
                expected_action=expected,
                execution_result="succeeded",
                rollback_eligible=False,
                details={
                    "kernel_version": __version__,
                    "profile_id": result["profile_id"],
                    "product_id": result["product_id"],
                    "profile_generation": result["profile_generation"],
                    "custody_verified": result["custody_verified"],
                },
            )
            if not finalized:
                return 70
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "plan":
            m = load_manifest(args.manifest)
            native_predecessor=_native_windows_predecessor_args(args)
            executable_args = (args.executable_migration_destination,args.expected_executable_manifest_sha256,
                               args.executable_parent_mode,args.executable_migration_receipt)
            if any(value is not None for value in executable_args):
                if any(value is None for value in executable_args) or native_predecessor is not None or args.application_root is not None or args.verified_upgrade or args.windows_upgrade_receipt is not None:
                    raise RuntimeError("EXECUTABLE_MIGRATION_EXACT_REVIEW_ARGUMENTS_REQUIRED")
                from .executable_migration import plan_executable_migration
                plan=plan_executable_migration(args.manifest,args.payload_root,args.executable_migration_destination,
                     args.expected_executable_manifest_sha256,receipt_path=args.executable_migration_receipt,
                     requested_parent_mode=args.executable_parent_mode)
            elif native_predecessor is not None:
                from .windows_transaction import plan_native_windows_upgrade_receipt
                if args.windows_upgrade_receipt is None:
                    raise RuntimeError("WINDOWS_NATIVE_UPGRADE_RECEIPT_COORDINATE_REQUIRED")
                plan=plan_native_windows_upgrade_receipt(
                    m,args.payload_root,args.windows_upgrade_receipt,verified_predecessor=native_predecessor)
            else:
                if args.windows_upgrade_receipt is not None:
                    raise RuntimeError("WINDOWS_NATIVE_UPGRADE_EXACT_PREDECESSOR_REQUIRED")
                plan=plan_install(m,args.payload_root,application_root=args.application_root,
                                  verified_upgrade=args.verified_upgrade)
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "installation plan compiled",
                expected_action=expected,
                execution_result="succeeded",
                changed_resources=_refs_from_items(plan.get("rows",[]) if isinstance(plan,dict) else plan),
                details={"kernel_version": __version__},
            )
            if not finalized:
                return 70
            print(json.dumps(plan if isinstance(plan,dict) else [x.__dict__ for x in plan], indent=2))
            return 0
        if args.cmd == "apply":
            m = load_manifest(args.manifest)
            native_predecessor=_native_windows_predecessor_args(args)
            executable_args=(args.executable_migration_destination,args.expected_executable_manifest_sha256,
                             args.executable_parent_mode,args.approved_executable_plan_sha256)
            if any(value is not None for value in executable_args):
                if any(value is None for value in executable_args) or native_predecessor is not None or args.application_root is not None or args.verified_upgrade or args.native_windows_fresh_origin or args.approved_windows_plan_sha256 is not None:
                    raise RuntimeError("EXECUTABLE_MIGRATION_EXACT_REVIEW_ARGUMENTS_REQUIRED")
                from .executable_migration import apply_executable_migration
                receipt=apply_executable_migration(args.manifest,args.payload_root,args.executable_migration_destination,
                      args.expected_executable_manifest_sha256,receipt_path=args.receipt,
                      requested_parent_mode=args.executable_parent_mode,approved_plan_sha256=args.approved_executable_plan_sha256)
            elif args.native_windows_fresh_origin:
                if (os.name!="nt" or args.application_root is not None or args.verified_upgrade
                    or native_predecessor is not None or args.approved_windows_plan_sha256 is not None):
                    raise RuntimeError("WINDOWS_NATIVE_ORIGIN_REQUEST_CONFLICT")
                from .windows_transaction import apply_install_windows
                receipt=apply_install_windows(m,args.payload_root,args.receipt,native_fresh_predecessor=True)
            elif native_predecessor is not None:
                from .windows_transaction import apply_install_windows
                receipt=apply_install_windows(
                    m,args.payload_root,args.receipt,verified_predecessor=native_predecessor,
                    approved_windows_plan_sha256=args.approved_windows_plan_sha256)
            else:
                if args.approved_windows_plan_sha256 is not None or (os.name=="nt" and args.verified_upgrade):
                    raise RuntimeError("WINDOWS_NATIVE_UPGRADE_EXACT_PREDECESSOR_REQUIRED")
                receipt=apply_install(m,args.payload_root,args.receipt,application_root=args.application_root,
                                      verified_upgrade=args.verified_upgrade)
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "approved installation transaction applied and receipted",
                expected_action=expected,
                execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=_refs_from_items(receipt.get("entries", [])),
                rollback_eligible=not args.native_windows_fresh_origin,
                details={"kernel_version": __version__},
            )
            if not finalized:
                return 70
            print(json.dumps(receipt, indent=2))
            return 0
        if args.cmd == "bind-dependency-manifest":
            m = load_manifest(args.manifest)
            descriptor = json.loads(args.descriptor.read_text(encoding="utf-8")) if args.descriptor is not None else None
            receipt = bind_dependency_manifest(m,args.payload_root,args.install_receipt,args.binding_receipt,
                expected_dependency_id=args.expected_dependency_id,expected_owner_repo=args.expected_owner_repo,expected_generation=args.expected_generation,
                descriptor=descriptor,application_root=args.application_root)
            finalized = _finish_terminal_or_report_unknown(journal,"passed","dependency manifest installed and runtime exports independently rebound",
                expected_action=expected,execution_result="succeeded",do_not_retry_before_reconcile=True,
                changed_resources=[{"kind":"dependency_binding_receipt","path":redact_text(str(args.binding_receipt))}],rollback_eligible=True,
                details={"kernel_version":__version__,"dependency_id":receipt["dependency_id"],"accepted_generation":receipt["accepted_generation"]})
            if not finalized:return 70
            print(json.dumps(receipt,indent=2));return 0
        if args.cmd == "adopt-installed-dependency":
            m = load_manifest(args.manifest)
            descriptor = json.loads(args.descriptor.read_text(encoding="utf-8")) if args.descriptor is not None else None
            receipt = adopt_existing_dependency_binding(m,args.existing_install_receipt,args.binding_receipt,
                expected_dependency_id=args.expected_dependency_id,expected_owner_repo=args.expected_owner_repo,expected_generation=args.expected_generation,
                descriptor=descriptor,application_root=args.application_root,
                expected_install_receipt_sha256=args.expected_install_receipt_sha256)
            finalized = _finish_terminal_or_report_unknown(journal,"passed","existing install receipt reopened; binding exports verified without applying product again",
                expected_action=expected,execution_result="succeeded",do_not_retry_before_reconcile=True,
                changed_resources=[{"kind":"dependency_binding_receipt","path":redact_text(str(args.binding_receipt))}],rollback_eligible=False,
                details={"kernel_version":__version__,"dependency_id":receipt["dependency_id"],"accepted_generation":receipt["accepted_generation"],"custody_verified":True})
            if not finalized:return 70
            print(json.dumps(receipt,indent=2));return 0
        if args.cmd == "inspect-native-windows-upgrade":
            from .windows_transaction import inspect_native_windows_upgrade
            result=inspect_native_windows_upgrade(args.receipt,args.expected_plan_sha256)
            ready=result["intent_sha256"] is not None
            finalized=_finish_terminal_or_report_unknown(
                journal,"passed" if ready else "blocked","native Windows upgrade recovery custody inspected without payload effects",
                expected_action=expected,execution_result="not_attempted",
                rollback_eligible=result["rollback_eligible"],details={"state":result["state"]})
            if not finalized:return 70
            print(json.dumps(result,indent=2))
            return 0 if ready else 3
        if args.cmd == "rollback":
            native_result=None
            if args.approved_executable_plan_sha256 is not None or args.expected_executable_intent_sha256 is not None:
                if args.application_root is not None or args.windows_plan_sha256 is not None or args.windows_intent_sha256 is not None or not args.approved_executable_plan_sha256 or not args.expected_executable_intent_sha256:
                    raise RuntimeError("EXECUTABLE_MIGRATION_ROLLBACK_EXACT_SCOPE_REQUIRED")
                from .executable_migration import rollback_executable_migration
                native_result=rollback_executable_migration(args.receipt,args.approved_executable_plan_sha256,args.expected_executable_intent_sha256)
                changed=[]
            elif args.windows_plan_sha256 is not None or args.windows_intent_sha256 is not None:
                if os.name!="nt" or args.application_root is not None or not args.windows_plan_sha256 or not args.windows_intent_sha256:
                    raise RuntimeError("WINDOWS_NATIVE_UPGRADE_ROLLBACK_EXACT_SCOPE_REQUIRED")
                from .windows_transaction import recover_native_windows_upgrade
                native_result=recover_native_windows_upgrade(
                    args.receipt,args.windows_plan_sha256,expected_intent_sha256=args.windows_intent_sha256)
                changed=[]
            else:
                changed=_receipt_refs(args.receipt)
                rollback(args.receipt,application_root=args.application_root)
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "rolled_back",
                "approved rollback completed and verified",
                expected_action=expected,
                execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=changed,
                rollback_eligible=False,
                rollback_result="completed",
                details={"kernel_version": __version__},
            )
            if not finalized:
                return 70
            result = native_result if native_result is not None else {"rolled_back": True, "receipt": redact_text(str(args.receipt))}
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "diagnostic-bundle" and args.output is not None:
            result = diagnostic_bundle(
                args.source_operation_id,
                output_dir=args.output,
                external_output_approved=True,
            )
            finalized = _finish_terminal_or_report_unknown(
                journal,
                "passed",
                "approved external diagnostic bundle export completed",
                expected_action=expected,
                execution_result="succeeded",
                do_not_retry_before_reconcile=True,
                changed_resources=[{"kind": "diagnostic_bundle_export", "path": redact_text(str(args.output))}],
                rollback_eligible=False,
                details={"kernel_version": __version__, "source_operation_id": args.source_operation_id},
            )
            if not finalized:
                return 70
            print(json.dumps(result, indent=2))
            return 0
        raise RuntimeError(f"unsupported command: {args.cmd}")
    except Exception as exc:
        safe = redact_text(str(exc))
        try:
            journal.finish(
                "failed",
                safe or exc.__class__.__name__,
                expected_action=expected,
                exit_code=1,
                failure_category=exc.__class__.__name__,
                rollback_eligible=args.cmd in {"apply", "rollback", "activate-runtime"},
                recommended_next_action=f"inspect-operation {journal.operation_id}; export diagnostic bundle before retry",
                details={"kernel_version": __version__},
            )
            journal_error = None
        except Exception as journal_exc:
            journal_error = redact_text(str(journal_exc))
        payload = {
            "error": safe or exc.__class__.__name__,
            "failure_category": exc.__class__.__name__,
            "operation_id": journal.operation_id,
            "correlation_id": journal.correlation_id,
            "diagnostic_command": f"xi-io-installer diagnostic-bundle {journal.operation_id}",
        }
        if journal_error:
            payload["observability_finalization_error"] = journal_error
            payload["evidence_state"] = "unknown"
        print(json.dumps(payload, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())