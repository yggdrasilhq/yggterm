"""Closed-set exception argument audit; runtime values require explicit review.

Four shapes put runtime text into an exception that our code emits (R5: exception
args and default traceback text are sinks), and the lint checks all of them:

1. ``raise E(<dynamic>)``;
2. an exception CONSTRUCTED anywhere else with dynamic args: built before the
   raise (``e = E(f"...")``; ``raise e``), or passed as a value (``f(E(f"..."))``);
3. an explicit cause, ``raise E(...) from <anything but None>``, which prints the
   cause's text in the default traceback;
4. an implicit chain, ``raise E(...)`` inside an ``except`` block without ``from``,
   which prints the handled exception as "During handling ...".

An exception class is any builtin exception or any class in the closed set that
derives from one (transitively, by name: a name collision only over-reports).
A ``Name.CONSTANT`` attribute (an enum member or module constant) is fixed text.
"""
import ast
import builtins
import re
import unittest
from pathlib import Path

from .stage_managed_composer import CLOSED_MODULE_SET

# Entries are (module, function, exact raise expression, reason). Each exemption
# must be narrow enough that a different raise cannot silently inherit it.
ALLOWLIST = (
    ('broker_worker_adapter.py', '_unavailable', "Hold('evidence_unavailable', cause=cause)", 'every caller passes one of the fixed literals capture_read, readback_read, capture_stream_read, capture_seal_read or job_store_read'),
    ('composer_managed_assembly.py', '_cli_runner', 'OSError(refusal)', 'refusal is one of the fixed ExecutableRefused code literals returned by executable_refusal'),
    ('native_auth_observation.py', '_check_executable', 'ExecutableRefused(refusal)', 'refusal is one of the fixed executable_ancestor_* code literals returned by _executable_dir_refusal'),
    ('composer_managed_runner.py', '_verify_and_release', 'ManagedRunnerHold(v_hold, reason=v_reason)', 'v_hold and v_reason are restricted to _VERIFY_HOLD_CODES and _VERIFY_REASON_CODES or fixed composer_managed_runner fallbacks'),
    ('broker_worker_adapter.py', '_dispatch', "Hold('launch_reconciliation_required', broker_code=_public_invocation_code(held.code), native_effect=_public_invocation_effect(held.native_effect))", '_public_invocation_code restricts to _INVOCATION_HOLD_CODES or fixed fallback; _public_invocation_effect selects UNKNOWN, NOT_RELEASED or fixed fallback'),
    ('composer_review.py', '__call__', 'ManagedHold(code, reason=reason)', 'code and reason are restricted to _TYPED_RUNNER_HOLDS and _FIXED_HOLD_REASONS or their fixed composer_review fallbacks'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('ambiguous_launch', dispatcher_code=_public_dispatch_code(broker_cause), native_effect=_public_effect(native_effect), result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('managed_admission_held', result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('pre_effect_refused', dispatcher_code=_public_dispatch_code(broker_cause), native_effect=_public_effect(native_effect), result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('managed_admission_held', result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('child_failed', result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('child_failed', result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(tuple(other_reasons)))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('child_failed', result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons))", '_public_dispatch_code, _public_effect, _public_status and _public_reasons restrict values to their fixed module code sets; _public_exit yields an integer or None'),
    ('composer_managed_runner.py', 'run', "ManagedRunnerHold('pre_effect_refused', dispatcher_code=code)", 'code is restricted by membership to the seven pre-effect dispatcher literals'),
    ('composer_managed_runner.py', 'run', "ManagedRunnerHold('ambiguous_launch', dispatcher_code=public_code)", 'public_code is one of seven fixed ambiguous dispatcher literals or composer_managed_runner:ambiguous_dispatch'),
    ('composer_managed_runner.py', '_verify_and_release', "ManagedRunnerHold('native_binding_mismatch', reason=reason)", 'reason is restricted to the native source, model or effort mismatch literals or composer_managed_runner:native_binding_refused'),
    ('broker_worker_adapter.py', '_child_identity', "Hold('child_identity_unverifiable', pid=pid)", 'pid comes from the integer Popen.pid at both call sites'),
    ('broker_worker_adapter.py', '_retain_released_child', "Hold('released_child_retained', pid=process.pid, cause=cleanup.code)", 'Popen.pid is an integer; cleanup code is wait_ownership_lost or child_identity_unverifiable from local wait helpers'),
    ('broker_worker_adapter.py', '_retain_released_child', "Hold('released_child_unresolved', pid=process.pid, cause='broker_worker_adapter:failure')", 'Popen.pid is an integer and cause is a fixed code'),
    ('broker_worker_adapter.py', '_converge', "Hold('recorded_child_boot_mismatch_pid_present', pid=identity['pid'])", 'pid is a positive integer and pgid a positive integer or None, checked at entry; leader_present is boolean and NONCHILD_HOLD_REASON is a fixed module constant'),
    ('broker_worker_adapter.py', '_converge', "Hold('recorded_child_pid_reused', pid=identity['pid'])", 'pid is a positive integer and pgid a positive integer or None, checked at entry; leader_present is boolean and NONCHILD_HOLD_REASON is a fixed module constant'),
    ('broker_worker_adapter.py', '_converge', "Hold('recorded_child_group_mismatch', pid=identity['pid'])", 'pid is a positive integer and pgid a positive integer or None, checked at entry; leader_present is boolean and NONCHILD_HOLD_REASON is a fixed module constant'),
    ('broker_worker_adapter.py', '_converge', "Hold('recovery_hold', reason=NONCHILD_HOLD_REASON, leader_present=leader_present, pgid=identity['pgid'])", 'pid is a positive integer and pgid a positive integer or None, checked at entry; leader_present is boolean and NONCHILD_HOLD_REASON is a fixed module constant'),
    ('composer_review.py', 'read_managed_artifact', 'OSError(reason)', 'reason is one of the verifier fixed codes'),
    ('composer_review.py', 'read_managed_artifact', 'ValueError(reason)', 'marker and artifact branches of _verify_attempt_evidence_detail return only fixed reason literals'),
    ('session_review.py', 'review_lock', 'hold_cls(io_code)', 'busy_code is review_busy or staging_unresolved; io_code is unsafe_review_lock or staging_unresolved, checked at entry'),
    ('session_review.py', 'review_lock', 'hold_cls(busy_code)', 'busy_code is review_busy or staging_unresolved; io_code is unsafe_review_lock or staging_unresolved, checked at entry'),
    ('composer_managed_runner.py', '_lease_row', "ManagedRunnerHold(code, reason='lease_authority_unavailable')", 'caller hold codes pre_effect_refused, native_binding_mismatch and lease_release_failed'),
    ('composer_managed_runner.py', '_coerce_dispatch_path', "ManagedRunnerHold('pre_effect_refused', reason=f'invalid_{field}')", 'caller field literals cwd and stdin_path'),
    ('composer_managed_runner.py', 'run', "ManagedRunnerHold('pre_effect_refused', reason=exe_reason)", '_executable_refusal returns executable_unobserved, executable_mismatch or executable_unrecorded'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_not_absolute')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_outside_home')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_path_components')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_home_unavailable')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_ancestor_untrusted')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_ancestor_unavailable')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_parent_not_private')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_absent')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_unreadable')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_not_directory' if directory else f'{prefix}_not_regular_file')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('composer_managed_entry.py', '_open_trusted_file', "_Untrusted(f'{prefix}_not_private')", 'prefix is restricted to the seven trusted-file role literals and suffixes are fixed branch codes'),
    ('auth_lease_authority.py', '_load_trusted_json', 'ValueError(refused.reason)', 'prefix is restricted to authority_config or routing and _open_trusted_file supplies fixed branch codes'),
    ('auth_lease_authority.py', '_load_trusted_json', "ValueError(f'{prefix}_unreadable')", 'prefix is restricted to authority_config or routing and _open_trusted_file supplies fixed branch codes'),
    ('auth_lease_authority.py', '_load_trusted_json', "ValueError(f'{prefix}_malformed')", 'prefix is restricted to authority_config or routing and _open_trusted_file supplies fixed branch codes'),
    ('auth_lease_authority.py', '_call', 'LeaseAuthorityUnavailable(last)', 'last is transport, malformed_response, authority_busy, auth_lease_authority:transport_failure or a validated TransportError kind'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('observation_stale', 'brain_route:detail_redacted', reasons=_public_reasons(stale))", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('shared_account_conflict', 'brain_route:detail_redacted', reasons=_public_reasons(reasons))", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('attestation-unproven', 'brain_route:detail_redacted', reasons=_public_reasons(reasons))", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('no_eligible_capacity', 'no fresh admitted brain observation', reasons=_public_reasons(reasons), next_reset_epoch_s=min(resets) if resets else None)", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('attestation-unproven', 'brain_route:detail_redacted', reasons=_public_reasons(reasons))", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('brain_route.py', 'resolve_brain_route', "BrainHold('env_pin_mismatch', 'brain_route:detail_redacted', reasons=_public_reasons(reasons))", '_public_reasons returns the fixed _AUTH_STATES and _candidate_reasons code set; reset is an integer epoch'),
    ('auth_lease_authority.py', 'decode_lease', '_Malformed(key)', 'decode_lease field names in literal string, optional string and integer schema tuples'),
    ('auth_lease_authority.py', '_validate_args', 'ValueError(key)', '_OPS required and optional argument name sets after exact-key validation'),
    ('auth_lease_authority.py', '_route_tuple', 'ValueError(error)', 'sole _route_tuple caller supplies the literal authority_config_route code'),
    ('auth_lease_authority.py', '_call', 'LeaseAuthorityUnavailable(code)', 'ERROR_CODES validated by _parse before use'),
    ('auth_lease_authority.py', '_bool', '_Malformed(key)', '_bool callers use the fixed reply-field literals ok, launch_granted, created, already_started, released'),
    ('auth_pool.py', '_nonempty_str', "ValueError(f'{field} must be a nonempty string without leading or trailing whitespace')", 'literal caller field labels built from _ID_KEYS, fixed schema fields and enumerate indices'),
    ('auth_pool.py', '_strict_int', "ValueError(f'{field} must be an int, not bool')", 'literal caller field labels built from _ID_KEYS, fixed schema fields and enumerate indices'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'candidate[{idx}] must have exact candidate keys')", 'enumerate candidate index is an integer count'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'pool_witness[{idx}] must have exact witness keys')", 'enumerate pool witness index is an integer count'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'observation[{idx}] must have exact observation keys')", 'enumerate observation index is an integer count'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'observation[{idx}].auth invalid')", 'enumerate observation index is an integer count'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'observation[{idx}].capacity invalid')", 'enumerate observation index is an integer count'),
    ('auth_pool.py', 'decide_prelaunch', "ValueError(f'observation[{idx}].reset_at required when capacity is exhausted')", 'enumerate observation index is an integer count'),
    ('auth_pool_antigravity.py', '_validate_binding', "ValueError(f'{label} must be an exact binding dictionary')", 'caller labels binding and native_read.identity are fixed literals'),
    ('auth_pool_antigravity.py', '_validate_binding', "ValueError(f'{label}.{key} must be a nonempty unpadded string')", 'caller labels binding and native_read.identity and _BINDING_KEYS are fixed'),
    ('auth_pool_antigravity.py', '_validate_binding', 'ValueError(f"{label}.harness must be \'antigravity\'")', 'caller labels binding and native_read.identity are fixed literals'),
    ('auth_pool_antigravity.py', '_validate_binding', 'ValueError(f"{label}.provider must be \'google\'")', 'caller labels binding and native_read.identity are fixed literals'),
    ('auth_pool_antigravity.py', '_validate_pos_int', "ValueError(f'{label} must be a positive int')", 'caller labels ttl_s and native_read.observed_at are fixed literals'),
    ('auth_run_admission.py', '_strict_int', "ValueError(f'{name} must be an int >= {minimum}')", 'fixed caller field names policy_revision and stop_generation and literal minimum zero'),
    ('auth_run_admission.py', '_opaque_str', "ValueError(f'{name} must be a valid non-empty string')", 'fixed caller field names current, slots key/value, attempt_id, job_id and binding identifier'),
    ('auth_run_admission.py', '_validate_packet', "ValueError(f'{key} must be a list of at most {_MAX_LIST_LEN}')", 'fixed candidates, observations and pool_witnesses tuple and _MAX_LIST_LEN integer'),
    ('auth_run_admission.py', '_validate_packet', "ValueError(f'slots must be a dict of at most {_MAX_LIST_LEN}')", '_MAX_LIST_LEN module integer constant'),
    ('auth_run_lease.py', '_req_str', "ValueError(f'{name} must be a non-empty, unpadded string')", 'fixed literal caller names for lease schema fields'),
    ('auth_run_lease.py', '_req_sha256', "ValueError(f'{name} must be a canonical 64-char lowercase hex SHA256 digest')", 'fixed caller name evidence_digest'),
    ('auth_run_lease.py', '_req_int', "ValueError(f'{name} must be an int in [{min_val}, {max_val}]')", 'fixed literal caller names and _SQLITE_MAX_INT or literal integer bounds'),
    ('broker_worker_adapter.py', '_confirm_wait_ownership', "Hold('wait_ownership_lost', pid=process.pid)", 'Popen process.pid is an integer process identifier'),
    ('broker_worker_adapter.py', '_reap_child', "Hold('wait_ownership_lost', pid=process.pid)", 'Popen process.pid is an integer process identifier'),
    ('broker_worker_adapter.py', 'repair_trailing_partial', "Hold('journal_unreadable', at=index)", 'journal index is an enumerate integer count'),
    ('broker_worker_adapter.py', '_read_raw', "Hold('journal_unreadable', at=index)", 'journal index is an enumerate integer count'),
    ('broker_worker_adapter.py', '_supervise', "Hold('recorded_child_pid_reused', pid=process.pid)", 'Popen process.pid is an integer process identifier'),
    ('broker_worker_adapter.py', '_supervise', "Hold('child_identity_unverifiable', cause='unkillable' if drained == 'running' else 'group_unreadable')", 'conditional selects the fixed unkillable or group_unreadable code'),
    ('broker_worker_adapter.py', '_supervise', "Hold('exit_receipt_unrecorded', pid=process.pid, exit_code=exit_code)", 'Popen process.pid and child exit status are integer process values'),
    ('broker_worker_adapter.py', '_supervise', "Hold('capture_unreadable', pid=process.pid)", 'Popen process.pid is an integer process identifier'),
    ('composer_review.py', 'load_attempts', "ValueError(f'retry {key} must be text')", 'fixed retry field tuple last_failure_at, last_failure_reason and last_batch'),
    ('composer_review.py', '_private_dir_fd', "OSError(errno.EACCES, 'evidence directory is not private')", 'errno.EACCES is an operating-system integer constant'),
    ('composer_review.py', 'ensure_private_dir', "OSError(errno.EACCES, 'evidence directory not owned by this user')", 'errno.EACCES is an operating-system integer constant'),
    ('composer_review.py', '_replace_marker', '_MarkerWriteFailed(renamed)', 'renamed is a boolean marker publication state'),
    ('composer_review.py', '_read_exact', "OSError(errno.EINVAL, 'not a regular file')", 'errno.EINVAL is an operating-system integer constant'),
    ('composer_review.py', '_read_exact', "_RecordOversize(errno.EFBIG, 'record over cap')", 'errno.EFBIG is an operating-system integer constant'),
    ('composer_review.py', '_publish_intent', "OSError(errno.EIO, 'intent write made no progress')", 'errno.EIO is an operating-system integer constant'),
    ('native_auth_observation.py', '_nonempty_str', "ValueError(f'{label} must be a non-empty unpadded string')", 'fixed caller labels and _BINDING_KEYS schema names'),
    ('native_claude_producer.py', '_call_runner', 'SystemExit(exit_code)', 'exit_code is explicitly restricted to integers 0 through 255'),
    ('native_claude_producer.py', '_call_runner', "ClaudeProducerHold(f'runner_failed:{stage}')", 'stage caller literals pre_status, usage and post_status'),
    ('native_claude_producer.py', '_call_runner', "ClaudeProducerHold(f'runner_invalid_result:{stage}')", 'stage caller literals pre_status, usage and post_status'),
    ('native_claude_producer.py', 'acquire', "ClaudeProducerHold(f'pre-status hold: {pre_state}')", '_parse_auth_status returns only unknown, unavailable or valid'),
    ('review_snapshot.py', '_stage', "Hold('durability_uncertain' if visible else 'storage_failure')", 'conditional selects fixed durability_uncertain or storage_failure codes'),
    ('session_review.py', 'create', "ValueError(f'tier must be one of {TIERS}')", 'TIERS module constant is the fixed review-tier set'),
    ('session_review.py', '_read_rows', "ValueError(f'corrupt review at record {seq}')", 'enumerate seq is an integer record count'),
    ('brain_route.py', 'codex_single_turn_id', "BrainHold('native_attestation_missing' if not turns else 'native_attestation_conflict', 'brain_route:detail_redacted')", 'conditional selects one of two fixed codes; the detail is a fixed redaction literal'),
    ('composer_managed_assembly.py', '_app_server_runner', 'OSError(refusal)', 'refusal is one of the fixed ExecutableRefused code literals returned by executable_refusal'),
    ('composer_review.py', '__post_init__', "ValueError(f'{name} must be a path')", 'name iterates the two fixed attribute names claude_projects_dir and codex_sessions_dir'),
    ('composer_review.py', '__post_init__', "ValueError(f'{name} must be inside the evidence root')", 'name iterates the two fixed attribute names claude_projects_dir and codex_sessions_dir'),
    ('native_codex_producer.py', '_exchange', 'SystemExit(exit_code)', 'exit_code is explicitly restricted to integers 0 through 255'),
    ('native_codex_producer.py', 'acquire', "CodexProducerHold(f'account hold: {pre_state}/{post_state}')", '_parse_account returns only unknown, unavailable or valid as its state'),
    # constructions outside a raise (bypass shape 2), reviewed:
    ('auth_lease_authority.py', '_decode_hold', "Hold(HoldCause(data['cause']), data['detail'])", 'auth_run_lease.Hold is a frozen dataclass result value, not an exception (name collision with the broker Hold); cause is a HoldCause member and detail a bounded validated string'),
    ('auth_lease_authority.py', '_hold_for', 'Hold(AuthorityHoldCause.LEASE_AUTHORITY_UNAVAILABLE, detail)', 'auth_run_lease.Hold dataclass value (not an exception); detail is a TransportError kind or fixed transport code'),
    ('auth_run_lease.py', 'begin', "Hold(HoldCause.INVALID_STATE, f'state_{rec.state.value}')", 'auth_run_lease.Hold dataclass value (not an exception); rec.state is a LeaseState enum member'),
    ('auth_run_lease.py', 'validate_reservation_success', 'Hold(HoldCause.EXPIRED, expired_detail)', 'auth_run_lease.Hold dataclass value (not an exception); expired_detail is a fixed caller deadline reason'),
    ('auth_run_lease.py', 'validate_reservation_success', "Hold(HoldCause.INVALID_STATE, f'state_{rec.state.value}')", 'auth_run_lease.Hold dataclass value (not an exception); rec.state is a LeaseState enum member'),
    ('auth_lease_authority.py', '_validate_nested', '_TerminalSchema(reason)', 'validate_terminal_binding returns only fixed literal refusal codes'),
    ('durable_fs.py', 'promote_noreplace', "OSError(err, 'renameat2 failed')", 'err is an integer errno from ctypes.get_errno(); message is fixed text'),
    ('composer_managed_assembly.py', '_fail', "cr.ManagedHold('managed_dispatch_unavailable', reason=reason)", 'every _fail caller passes a string literal reason'),
    ('composer_review.py', '_verdict_schema_error', "ValueError(f'verdict_schema:{code}')", 'code is checked against _VERDICT_SCHEMA_CODES in the line above, else a fixed fallback'),
    ('review_invocation.py', 'launch', 'Hold(code, _register_pending_child(process), released)', 'Hold passes only code to Exception.__init__; code is in _LAUNCH_HOLD_CODES or invocation_unresolved; token and released are attributes'),
    ('worker_entry.py', 'guarded_spawn', "Held('entry_launch_unresolved', str(stage) if stage else None, process)", 'Held passes only the fixed code to Exception.__init__; the receipt path is an attribute, never args or traceback text'),
    ('auth_run_lease.py', 'qualify_attempt_id', "ValueError(f'invalid {name}')", 'name is restricted to the fixed default attempt_id'),
    ('auth_run_lease.py', 'qualify_job_id', "ValueError(f'invalid {name}')", 'name is restricted to the fixed literals job_id and expect_job_id'),
    ('auth_run_lease.py', '_qualify_slug', "ValueError(f'invalid {name}')", 'name is restricted to fixed slug field literals binding_id, expect_binding_id, pool_id, host_id and slot_id'),
)


_CONSTANT = re.compile(r"^[A-Z][A-Z0-9_]*$")
_BUILTIN_EXCEPTIONS = frozenset(
    name for name in dir(builtins)
    if isinstance(getattr(builtins, name), type)
    and issubclass(getattr(builtins, name), BaseException))


def exception_names(sources):
    """Builtin exception names plus every class in ``sources`` deriving from one."""
    names = set(_BUILTIN_EXCEPTIONS)
    trees = [ast.parse(text) for text in sources]
    changed = True
    while changed:
        changed = False
        for tree in trees:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name not in names:
                    bases = {b.attr if isinstance(b, ast.Attribute) else getattr(b, 'id', '')
                             for b in node.bases}
                    if bases & names:
                        names.add(node.name)
                        changed = True
    return frozenset(names)


def _dynamic(arg):
    for n in ast.walk(arg):
        if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                and _CONSTANT.match(n.attr)):
            continue                     # Name.CONSTANT: an enum member / constant
        if isinstance(n, ast.Name) and any(
                isinstance(a, ast.Attribute) and a.value is n and _CONSTANT.match(a.attr)
                for a in ast.walk(arg)):
            continue                     # the Name of such an attribute
        if isinstance(n, (ast.JoinedStr, ast.BinOp, ast.Name, ast.Attribute,
                          ast.Subscript, ast.Call)):
            return True
    return False


def violations(source, module, exc_names=None):
    tree = ast.parse(source, filename=module)
    if exc_names is None:
        exc_names = exception_names([source])
    found = []

    def allowed(name, expression):
        return any((module, name, expression) == entry[:3] and entry[3]
                   for entry in ALLOWLIST)

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.scope = []
            self.handlers = 0

        def visit_FunctionDef(self, node):
            self.scope.append(node.name)
            saved, self.handlers = self.handlers, 0
            self.generic_visit(node)
            self.handlers = saved
            self.scope.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ExceptHandler(self, node):
            self.handlers += 1
            self.generic_visit(node)
            self.handlers -= 1

        def name(self):
            return self.scope[-1] if self.scope else '<module>'

        def visit_Call(self, node):
            f = node.func
            callee = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')
            if callee in exc_names:
                args = list(node.args) + [k.value for k in node.keywords]
                if any(_dynamic(arg) for arg in args):
                    expression = ast.unparse(node)
                    if not allowed(self.name(), expression):
                        found.append((module, self.name(), node.lineno, expression))
            self.generic_visit(node)

        def visit_Raise(self, node):
            if node.cause is not None and not (isinstance(node.cause, ast.Constant)
                                               and node.cause.value is None):
                expression = 'cause: ' + ast.unparse(node)
                if not allowed(self.name(), expression):
                    found.append((module, self.name(), node.lineno, expression))
            elif node.exc is not None and node.cause is None and self.handlers:
                expression = 'implicit: ' + ast.unparse(node)
                if not allowed(self.name(), expression):
                    found.append((module, self.name(), node.lineno, expression))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


class ExceptionTextLint(unittest.TestCase):
    def test_planted_dynamic_arguments_are_rejected(self):
        samples = ['f"{secret}"', '"%s" % secret', '"{}".format(secret)',
                   '"x" + secret', 'secret', 'obj.value', 'obj[0]', 'str(secret)']
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(violations('def f(secret):\n raise ValueError(' + sample + ')\n', 'sample.py'))
        self.assertFalse(violations('def f():\n raise ValueError("fixed")\n', 'sample.py'))

    def test_every_bypass_shape_is_caught(self):
        # each shape the gate found escaping the raise-only lint (invented sources)
        shapes = {
            'constructed_before_raise':
                'def f(secret):\n    e = ValueError(f"{secret}")\n    raise e\n',
            'passed_as_value':
                'def f(secret, h):\n    return h(KeyError(secret))\n',
            'local_exception_class_as_value':
                'class Hold(Exception):\n    pass\n'
                'def f(host, h):\n    return h(Hold("code", f"on {host!r}"))\n',
            'explicit_cause':
                'def f(p):\n    try:\n        open(p)\n    except OSError as exc:\n'
                '        raise ValueError("fixed") from exc\n',
            'explicit_cause_constructed':
                'def f(s):\n    raise ValueError("fixed") from KeyError(s)\n',
            'implicit_chain':
                'def f(p):\n    try:\n        open(p)\n    except OSError:\n'
                '        raise ValueError("fixed")\n',
        }
        for label, source in shapes.items():
            with self.subTest(shape=label):
                self.assertTrue(violations(source, 'sample.py'), label)
        clean = ('def f(p):\n    try:\n        open(p)\n    except OSError:\n'
                 '        raise ValueError("fixed") from None\n'
                 'def g():\n    try:\n        pass\n    except OSError:\n        raise\n'
                 'def h():\n    return KeyError(Cause.EXPIRED, "fixed")\n')
        self.assertEqual(violations(clean, 'sample.py'), [])

    def test_closed_set(self):
        root = Path(__file__).resolve().parent
        sources = {name: (root / name).read_text() for name in sorted(CLOSED_MODULE_SET)}
        names = exception_names(sources.values())
        errors = [v for name, text in sources.items()
                  for v in violations(text, name, names)]
        self.assertEqual([], errors, '\n'.join(map(str, errors)))



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == '__main__':
    unittest.main()
