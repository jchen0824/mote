# Security principles

Four rules for what Mote accepts from a model provider and how it uses the operator's
approvals. Under each rule is what the code does today and where it falls short. Changes
to approvals or grants need the maintainer's yes before they merge; see
[AGENTS.md](../AGENTS.md#merging-your-own-pull-request).

## 1. Never trust an id, status or permission that comes from a model provider

Mote creates its own.

- **Ids:** each approval's id is a UUID made in `_pause` in
  [worker.py](../src/personal_agent/worker.py). Job, goal and effect ids, and the key that
  stops a repeated effect, are also made on the host.
- **Status:** a job's status comes from the `agent_jobs` table. `_decide` and
  `_decide_plain` in [control.py](../src/personal_agent/control.py) refuse an effect unless
  the job is `running`.
- **Permission:** grants come from `agent_grants`, and a tool's approval rule comes from the
  registry. The model supplies neither.

The provider's call id is still used for one thing: matching a paused call to its decision
when the run resumes. It counts only within that pause, and one pause cannot hold it twice.

Tests: `test_a_repeated_call_id_gets_a_new_approval_and_the_denial_stands` and
`test_one_pause_cannot_hold_a_call_id_twice` in
[test_approvals.py](../tests/test_approvals.py), and
`test_typed_sdk_tools_bind_identity_and_use_trusted_gateway` in
[test_control.py](../tests/test_control.py).

## 2. A tool that needs approval never runs before the approval is recorded

This covers tools whose registry entry sets `approval = "always"`. The run pauses before the
call, and `decide_approval` in [control.py](../src/personal_agent/control.py) saves the
decision. When the run resumes, `_approved` reads that saved decision before the tool's
effect, read or host call.

The sandbox's own shell and file tools are not registry tools, so they never ask. Neither do
`load_skill`, which copies a skill the operator enabled into the sandbox, and `find_skills`,
which searches the enabled ones.

`propose_skill`, which saves a skill the agent wrote, needs a grant but no approval, because
saving it changes no job. A new skill is turned off until `personal-agent plugin enable`, and a new
version of a saved skill is not in use until `personal-agent plugin use`; enabling the plugin does
not switch to it. The operator's decision is that command. Neither can be changed afterwards, and a
job started with a version that was then removed never gets another text under its number. Tests:
`test_a_skill_the_agent_writes_waits_for_the_operator` and
`test_a_saved_version_never_changes_and_a_new_one_waits` in
[test_written_skills.py](../tests/test_written_skills.py).

Tests: `test_approval_binds_to_job_tool_and_arguments` and
`test_a_host_cli_tool_waits_for_the_operator_before_it_runs` in
[test_approvals.py](../tests/test_approvals.py), and
`test_a_plain_task_pauses_for_the_operator_like_any_other_job` in
[test_plain_tasks.py](../tests/test_plain_tasks.py). `make check-formal` checks the same rule
in the TLA+ model.

## 3. Each approval covers one call, once

**One call holds.** `_approved` matches the approval's own id, job, tool and arguments, so an
approval never lets through another call, even an identical one.

**What the operator sees is what runs.** PostgreSQL cannot store a NUL character or half of a
surrogate pair, so Mote replaces them with U+FFFD, and NaN or infinity with null. It does this
before saving the request and again before checking and running the call, so the arguments
approved, run and recorded are the same.

**Once holds only within one run.** `take_approval` in
[runtime.py](../src/personal_agent/runtime.py) hands each approval out once per resumed run,
but nothing in the database marks it as used. If the run fails or its worker dies after the
call, the next attempt resumes from the same pause with the same approval:

- A call that recorded an effect is not made again. The stored result is returned.
- A read, a call that failed or timed out, and a call that was cut off before its effect was
  saved can all run again without a new approval.

Tests: `test_identical_calls_are_approved_and_denied_one_by_one` and
`test_a_resumed_tool_uses_its_approval_once` in
[test_approvals.py](../tests/test_approvals.py), and
`test_the_operator_approves_the_arguments_that_run` in
[test_unstorable_text.py](../tests/test_unstorable_text.py). No test covers a second attempt.

## 4. A denied call stays denied, even if the same request comes back

`decide_approval` changes only a pending request, so a denial cannot be reopened, and a retry
of the job reads the same denial. If the model asks for the same call again, Mote makes a new
request that waits for its own decision. The call runs only if the operator approves that new
request; Mote does not refuse it on the strength of the earlier denial.

Tests: `test_a_repeated_call_id_gets_a_new_approval_and_the_denial_stands` and
`test_identical_calls_are_approved_and_denied_one_by_one` in
[test_approvals.py](../tests/test_approvals.py).
