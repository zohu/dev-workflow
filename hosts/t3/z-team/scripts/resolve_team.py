#!/usr/bin/env python3
"""z-team coordinator gate and target model resolver.

Usage:
  resolve_team.py coordinator [--entrypoint] < t3_thread_read.json
  resolve_team.py models [--profile NAME] [--roles r1,r2,... | --escalate-role ROLE]
                         [--approved-target ROLE PROVIDER_ID MODEL_ID [OPTIONS_JSON]]...
                         [--failed-target ROLE PROVIDER_ID MODEL_ID [OPTIONS_JSON]]...
                         [--extra-capabilities MODEL JSON_FILE]... < capabilities.json
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, Optional, Tuple, Union

DEFAULT_ROLES = ("ui_designer", "plan_reviewer", "dev_l1", "dev_l2", "dev_l3", "reviewer")
SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = SKILL_DIR / "config" / "models.json"
_TIER_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max|ultra|ultrathink|thinking)$", re.IGNORECASE)


def _model_key(model_id: str | None) -> str:
    slug = (model_id or "").strip().lower().rsplit("/", 1)[-1].replace(" ", "-")
    slug = _TIER_SUFFIX_RE.sub("", slug)
    if slug in {"default", "auto"}:
        return ""
    return re.sub(r"(?<=\d)\.(?=\d)", "-", slug)


def _model_family(model_id: str | None) -> str | None:
    prefix = _model_key(model_id).split("-", 1)[0]
    return prefix if prefix in {"gpt", "claude", "gemini"} else None


def check_coordinator(*, entrypoint: bool) -> int:
    env_tid = os.environ.get("T3CODE_THREAD_ID", "").strip()
    if not env_tid:
        print(json.dumps({"isCoordinator": False, "reason": "T3CODE_THREAD_ID unset"}))
        return 1

    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError) as exc:
        print(json.dumps({"isCoordinator": False, "reason": f"invalid JSON: {exc}"}))
        return 1

    thread = payload.get("thread") if isinstance(payload, dict) and isinstance(payload.get("thread"), dict) else payload
    if not isinstance(thread, dict):
        print(json.dumps({"isCoordinator": False, "reason": "missing thread object"}))
        return 1

    if thread.get("threadId") != env_tid:
        print(json.dumps({"isCoordinator": False, "reason": "threadId != T3CODE_THREAD_ID"}))
        return 1

    local_child = thread.get("relationshipToParent") == "subagent" and thread.get("parentThreadId")
    if local_child or thread.get("delegatedFrom"):
        print(
            json.dumps(
                {
                    "isCoordinator": False,
                    "isDelegated": True,
                    "reason": "delegated thread",
                    "threadId": env_tid,
                }
            )
        )
        return 1

    checks = [
        (thread.get("createdBy") == "user", f"createdBy={thread.get('createdBy')!r}"),
        (
            thread.get("creationSource") in ("web", "mobile"),
            f"creationSource={thread.get('creationSource')!r}",
        ),
        ("parentThreadId" in thread and thread["parentThreadId"] is None, "parentThreadId != null"),
        ("relationshipToParent" in thread and thread["relationshipToParent"] is None, "relationshipToParent != null"),
        (thread.get("delegatedFrom") is None, "delegatedFrom present"),
        (thread.get("workflowRun") is None, "workflowRun present"),
    ]
    for ok, reason in checks:
        if not ok:
            print(json.dumps({"isCoordinator": False, "reason": reason, "threadId": env_tid}))
            return 1

    result = {
        "isCoordinator": True,
        "threadId": env_tid,
        "providerInstanceId": thread.get("providerInstanceId"),
        "model": thread.get("model"),
    }
    if entrypoint:
        body = SKILL_DIR / "TEAM.md"
        if not body.is_file():
            print(json.dumps({"isCoordinator": True, "reason": "team instructions missing"}))
            return 1
        result["entrypoint"] = str(body)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _matching_providers(providers: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    needle = key.strip().casefold()
    if not needle:
        return []
    exact = [p for p in providers if p["providerInstanceId"].strip().casefold() == needle]
    same_driver = [p for p in providers if (p.get("driverKind") or "").strip().casefold() == needle]
    # A built-in instance can share its ID with the driver's generic name (e.g. codex).
    # Keep that instance first. A custom instance ID selects only that instance.
    if exact and (exact[0].get("driverKind") or needle).strip().casefold() != needle:
        return exact
    if exact or same_driver:
        return exact + [p for p in same_driver if p not in exact]
    return [p for p in providers if (p.get("displayName") or "").strip().casefold() == needle]


def _match_model(provider: dict[str, Any], name: str) -> dict[str, Any] | None:
    needle = name.casefold()
    for model in provider.get("models") or []:
        if needle in (model["id"].casefold(), (model.get("label") or "").casefold()):
            return model
    return None


def _merge_searches(caps: dict[str, Any], extras: list[list[str]]) -> dict[tuple[str, str], bool]:
    # A positive match is reusable. A negative match is conclusive only for
    # the exact provider/query pair, when the search itself was complete.
    complete: dict[tuple[str, str], bool] = {}
    providers = {p["providerInstanceId"]: p for p in caps["providers"]}
    for query, path in extras:
        result = json.loads(Path(path).read_text(encoding="utf-8"))
        context = ("parentThreadId", "inheritedProviderInstanceId", "inheritedModel")
        if any(result.get(key) != caps.get(key) for key in context):
            raise ValueError(f"{path}: search result belongs to another coordinator")
        for found in result["providers"]:
            pid = found["providerInstanceId"]
            if pid not in providers:
                raise ValueError(f"{path}: provider {pid!r} is absent from the base catalog")
            base = providers[pid]
            models = {model["id"]: model for model in base["models"]}
            models.update((model["id"], model) for model in found["models"])
            base["models"] = list(models.values())
            # The number omitted by this query describes only its filtered results.
            complete[pid, query.casefold()] = not found.get("omittedModels")
    return complete


class IncompleteCatalog(ValueError):
    def __init__(self, provider: str, model: str, searched: bool) -> None:
        self.required_search = None if searched else model
        reason = "exact-model search is still truncated" if searched else "catalog is truncated"
        super().__init__(f"{provider!r} {reason}; cannot verify {model!r}")


# Runtime-evaluated type alias kept Python 3.9+ compatible (PEP 604 `|` fails at runtime on 3.9).
TargetConstraint = Tuple[str, str, Optional[Dict[str, Union[str, bool]]]]


def _constraints_by_role(
    rows: list[list[str]],
    requested: list[str],
) -> dict[str, list[TargetConstraint]]:
    constraints: dict[str, list[TargetConstraint]] = {}
    for row in rows:
        if len(row) not in (3, 4):
            raise ValueError("expected ROLE PROVIDER_ID MODEL_ID [OPTIONS_JSON] for each target constraint")
        role, pid, model = row[:3]
        if role not in requested:
            raise ValueError(f"target constraint for unrequested role {role!r}")
        options = None
        if len(row) == 4:
            options = json.loads(row[3])
            if not isinstance(options, dict) or not all(isinstance(v, (str, bool)) for v in options.values()):
                raise ValueError("target options must be a JSON object with string or boolean values")
        constraints.setdefault(role, []).append((pid, model, options))
    return constraints


def _models_for_options(
    constraints: list[TargetConstraint],
    options: dict[str, Any],
) -> set[tuple[str, str]]:
    return {(pid, model) for pid, model, expected in constraints if expected is None or expected == options}


def _validate_candidate(
    cand: dict[str, Any],
    p_entry: dict[str, Any] | None,
    coord_provider: str | None,
    coord_model: str | None,
    require_different_model: bool,
    searches: dict[tuple[str, str], bool],
    failed: list[TargetConstraint],
    approved: list[TargetConstraint],
) -> tuple[dict[str, Any] | None, str | None]:
    raw_provider = str(cand.get("provider") or "").strip()
    raw_model = str(cand.get("model") or "").strip()
    raw_options = dict(cand.get("options") or {})
    if not raw_provider or not raw_model:
        return None, "missing provider or model"
    if p_entry is None:
        return None, f"provider {raw_provider!r} not found"

    pid = p_entry["providerInstanceId"]
    same_origin = pid == coord_provider
    if not p_entry.get("canRunChildTask", False):
        reasons = "; ".join(p_entry.get("constraints") or ["canRunChildTask=false"])
        return None, f"provider {pid!r} unavailable ({reasons})"
    if not same_origin and not p_entry.get("canRunCrossProviderChildTask", False):
        return None, f"provider {pid!r} disallows cross-provider child tasks"

    matched_model = _match_model(p_entry, raw_model)
    model_id = matched_model["id"] if matched_model else raw_model
    failed_models = _models_for_options(failed, raw_options)
    approved_models = _models_for_options(approved, raw_options)
    if (pid, model_id) in failed_models:
        return None, f"{pid}/{model_id} already failed dispatch for this role"
    if approved and (pid, model_id) not in approved_models:
        # A profile may name a display label. If an approved ID is still hidden,
        # look up that ID to establish which label it has before skipping it.
        if matched_model is None and p_entry.get("omittedModels"):
            for provider_id, approved_id in sorted(approved_models - failed_models):
                if provider_id == pid and not _match_model(p_entry, approved_id):
                    complete = searches.get((pid, approved_id.casefold()))
                    if not complete:
                        raise IncompleteCatalog(pid, approved_id, searched=complete is False)
        return None, f"{pid}/{model_id} is outside the approved targets for this role"
    if matched_model is None:
        if require_different_model and _model_key(raw_model) == _model_key(coord_model):
            return None, f"model {raw_model!r} matches coordinator model {coord_model!r}"
        complete = searches.get((pid, raw_model.casefold()))
        if p_entry.get("omittedModels") and not complete:
            raise IncompleteCatalog(pid, raw_model, searched=complete is False)
        return None, f"model {raw_model!r} not in {pid!r} catalog"

    resolved_model_id = matched_model["id"]
    if require_different_model and not _model_key(resolved_model_id):
        return None, f"model {resolved_model_id!r} does not identify a specific reviewer"
    if require_different_model and _model_key(resolved_model_id) == _model_key(coord_model):
        return None, (
            f"model {resolved_model_id!r} matches coordinator model {coord_model!r} "
            "(requires heterogeneous model)"
        )

    opt_defs = {o["id"]: o for o in (matched_model.get("options") or []) if isinstance(o, dict) and "id" in o}
    for k, v in raw_options.items():
        if k not in opt_defs:
            return None, f"option {k!r} unsupported by {pid}/{resolved_model_id}"
        allowed = opt_defs[k].get("values")
        if isinstance(allowed, list) and allowed and v not in allowed:
            return None, f"option {k}={v!r} not in {allowed}"

    return {
        "providerDisplayName": p_entry.get("displayName") or pid,
        "target": {
            "providerInstanceId": pid,
            "model": resolved_model_id,
            **({"options": raw_options} if raw_options else {}),
        },
        "catalogVerified": True,
    }, None


def _select_target(
    candidates: list[dict[str, Any]],
    providers: list[dict[str, Any]],
    coord_provider: str | None,
    coord_model: str | None,
    require_diff: bool,
    coordinator_family: str | None,
    searches: dict[tuple[str, str], bool],
    failed: list[TargetConstraint],
    approved: list[TargetConstraint],
) -> tuple[dict[str, Any] | None, int, list[str], list[str]]:
    """Try each model's instances in order, across families first when requested."""
    groups: dict[tuple[bool, int], list[dict[str, Any] | None]] = {}
    for index, candidate in enumerate(candidates):
        instances = _matching_providers(providers, candidate.get("provider") or "")
        for instance in instances or [None]:
            lower_priority = False
            if coordinator_family:
                name = candidate.get("model") or ""
                matched = _match_model(instance or {}, name)
                family = _model_family(matched["id"] if matched else name)
                lower_priority = family in (coordinator_family, None)
            groups.setdefault((lower_priority, index), []).append(instance)

    errors: list[str] = []
    for preference in sorted(groups):
        _, index = preference
        incomplete: list[IncompleteCatalog] = []
        for instance in groups[preference]:
            try:
                target, reason = _validate_candidate(
                    candidates[index],
                    instance,
                    coord_provider,
                    coord_model,
                    require_diff,
                    searches,
                    failed,
                    approved,
                )
            except IncompleteCatalog as exc:
                incomplete.append(exc)
                continue
            if target is not None:
                return target, index, errors, []
            if reason is not None:
                errors.append(reason)
        # Another instance of the same configured choice may already know the model.
        # Require searches only when every instance failed and a downgrade is next.
        if incomplete:
            errors.extend(str(exc) for exc in incomplete)
            missing = dict.fromkeys(exc.required_search for exc in incomplete if exc.required_search)
            return None, -1, errors, list(missing)
    return None, -1, errors, []


def resolve_models(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        caps = json.load(sys.stdin)
        searches = _merge_searches(caps, args.extra_capabilities)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    profiles = cfg.get("profiles") or {}
    profile_name = args.profile or cfg.get("activeProfile") or "default"
    profile = profiles.get(profile_name)
    if not isinstance(profile, dict):
        print(json.dumps({"ok": False, "error": f"unknown profile {profile_name!r}"}), file=sys.stderr)
        return 1

    providers = caps.get("providers") or []
    coord_provider = caps.get("inheritedProviderInstanceId")
    coord_model = caps.get("inheritedModel")
    if args.escalate_role:
        requested = [args.escalate_role]
    elif args.roles is None:
        requested = list(DEFAULT_ROLES)
    else:
        requested = [r.strip() for r in args.roles.split(",") if r.strip()]
    if not requested:
        print(json.dumps({"ok": False, "error": "specify at least one required role"}), file=sys.stderr)
        return 1
    if len(requested) != len(set(requested)):
        print(
            json.dumps({"ok": False, "error": "duplicate role: resolve separate tasks individually"}),
            file=sys.stderr,
        )
        return 1
    try:
        failures_by_role = _constraints_by_role(args.failed_target, requested)
        approvals_by_role = _constraints_by_role(args.approved_target, requested)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1

    resolved_roles: dict[str, Any] = {}
    required_searches: list[str] = []
    coordinator_family = _model_family(coord_model)

    for role in requested:
        spec = profile.get(role)
        if not isinstance(spec, dict) or "primary" not in spec:
            resolved_roles[role] = {"status": "unconfigured"}
            continue
        failed = failures_by_role.get(role, [])
        approved = approvals_by_role.get(role, [])
        if failed and not approved:
            resolved_roles[role] = {"status": "unavailable", "errors": ["no approved retry target for this role"]}
            continue

        require_diff = bool(spec.get("differentFromCoordinator")) or role == "plan_reviewer"
        if require_diff and not _model_key(coord_model):
            resolved_roles[role] = {
                "status": "unavailable",
                "errors": ["coordinator model is unknown; cannot verify a different model"],
            }
            continue
        if args.escalate_role:
            if not isinstance(spec.get("escalate"), dict):
                resolved_roles[role] = {"status": "unconfigured", "errors": ["no escalation target configured"]}
                continue
            candidates = [spec["escalate"]]
        else:
            candidates = [spec["primary"], *(spec.get("fallbacks") or [])]
        rank_by_family = coordinator_family if role == "plan_reviewer" else None
        chosen, used_idx, errors, missing = _select_target(
            candidates,
            providers,
            coord_provider,
            coord_model,
            require_diff,
            rank_by_family,
            searches,
            failed,
            approved,
        )
        required_searches.extend(query for query in missing if query not in required_searches)

        if chosen is None:
            resolved_roles[role] = {"status": "unavailable", "errors": errors}
            continue

        role_out: dict[str, Any] = {
            "status": "ok" if used_idx == 0 else "fallback",
            "fallbackUsed": used_idx > 0,
            **chosen,
        }
        if errors:
            role_out["skippedReasons"] = errors
        if role == "plan_reviewer":
            family = _model_family(chosen["target"]["model"])
            if coordinator_family and family:
                role_out["crossFamily"] = coordinator_family != family
        if not args.escalate_role and isinstance(spec.get("escalate"), dict):
            esc_res, _, esc_errors, _ = _select_target(
                [spec["escalate"]],
                providers,
                coord_provider,
                coord_model,
                require_diff,
                rank_by_family,
                searches,
                failed,
                approved,
            )
            role_out["escalate"] = (
                esc_res
                if esc_res is not None
                else {"status": "unavailable", "reason": "; ".join(esc_errors)}
            )
        resolved_roles[role] = role_out

    unresolved = [role for role, result in resolved_roles.items() if "target" not in result]
    print(
        json.dumps(
            {
                "ok": not unresolved,
                "unresolvedRoles": unresolved,
                "requiredSearches": required_searches,
                "profile": profile_name,
                "coordinator": {
                    "providerInstanceId": coord_provider,
                    "model": coord_model,
                },
                "roles": resolved_roles,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if unresolved else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="z-team coordinator gate and target model resolver")
    sub = parser.add_subparsers(dest="cmd", required=True)
    coordinator = sub.add_parser("coordinator")
    coordinator.add_argument("--entrypoint", action="store_true",
                             help="Return the private instructions path only for a verified coordinator.")
    p_m = sub.add_parser("models")
    p_m.add_argument("--profile")
    selection = p_m.add_mutually_exclusive_group()
    selection.add_argument("--roles")
    selection.add_argument("--escalate-role", help="resolve only the configured escalation for one role")
    for flag, help_text in (
        ("--approved-target", "allow this configured target for the role"),
        ("--failed-target", "exclude a failed dispatch; retry requires an approved target"),
    ):
        p_m.add_argument(
            flag,
            nargs="+",
            action="append",
            default=[],
            metavar="ARG",
            help=(
                f"{help_text}: ROLE PROVIDER_ID MODEL_ID [OPTIONS_JSON]. "
                "Supply the complete options object to match one setting, omit for all settings (repeatable)."
            ),
        )
    p_m.add_argument(
        "--extra-capabilities",
        nargs=2,
        action="append",
        default=[],
        metavar=("MODEL", "JSON_FILE"),
        help="structured capabilities from an exact-model search",
    )
    p_m.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = parser.parse_args()
    if args.cmd == "coordinator":
        return check_coordinator(entrypoint=args.entrypoint)
    return resolve_models(args)


if __name__ == "__main__":
    sys.exit(main())
