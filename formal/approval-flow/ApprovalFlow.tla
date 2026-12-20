---------------------------- MODULE ApprovalFlow ----------------------------
(***************************************************************************)
(* Mote's operator approval flow for one job, as the code runs it.         *)
(*                                                                         *)
(* A tool with approval = "always" pauses the run before the call. The     *)
(* worker saves the run state and one approval request per paused call,    *)
(* and the job waits until the operator approves or denies every request.  *)
(* The job then goes back to the queue and a worker resumes it.            *)
(*                                                                         *)
(* Each action names the code it stands for. The Guard* constants are the  *)
(* checks in that code; check.py reads them from the source, so a removed  *)
(* check reaches TLC as FALSE. The assumption constants are not in the     *)
(* code and are set by the run's config.                                   *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,      \* worker processes running `personal-agent worker`
    Calls,        \* tool call ids the model can produce for this job
    Args,         \* distinct argument values (arguments_hash)
    MaxFaults,    \* bound on crashes, run errors and lost DB sessions
    NoWorker,

    \* Checks in the code, read by check.py.
    GuardDecideChecksPending,  \* control.decide_approval: request["decision"] != "pending"
    GuardDecideChecksWaiting,  \* control.decide_approval: status != "waiting_approval"
    GuardDecideLocksJob,       \* control.decide_approval: job row .with_for_update()
    GuardExecChecksApproved,   \* control._decide / _decide_plain: await _approved(...)
    GuardExecChecksRunning,    \* control._decide / _decide_plain: status != "running"
    GuardSdkPausesCall,        \* runtime.build_tools: replace(tool, needs_approval=True)
    GuardWorkerSkipsWaiting,   \* worker.run_once: status.in_(["queued", "running"])
    GuardResumeHonorsDecisions,\* runtime run: if approved: start.approve(call) else: start.reject(call)
    PauseReopensDecided,       \* worker._pause: on conflict sets "decision": "pending"

    \* Assumptions about what is outside Mote's code.
    AssumeFreshCallIds         \* the model never repeats a call id within one job

ASSUME MaxFaults \in Nat
ASSUME NoWorker \notin Workers

Decisions == {"none", "pending", "approved", "denied"}  \* "none" = no agent_approvals row
Statuses  == {"queued", "running", "waiting_approval", "completed", "failed"}
NoArg == "no_arg"

VARIABLES
    status,     \* agent_jobs.status
    decision,   \* agent_approvals.decision, by call_id
    reqArgs,    \* agent_approvals.arguments_hash, by call_id
    saved,      \* agent_paused_runs.state: the call ids the saved run is interrupted on
    hasSaved,   \* an agent_paused_runs row exists for the job
    lock,       \* holder of the workspace advisory lock (WORKSPACE_LOCK)
    conn,       \* the worker's own DB session is alive (it holds the lock)
    phase,      \* "idle" or "running": a runner is executing Runner.run
    toRun,      \* calls the SDK has approved in this run and will invoke
    asked,      \* interruptions this run produced, not yet saved
    callArgs,   \* the arguments the model gave each call id
    issued,     \* call ids the model has used in this job
    opPhase,    \* decide_approval split in two when it holds no job lock
    opCall, opApprove, opOk,
    faults,
    \* History, for the properties only.
    ran,        \* <<call, its request's decision when the tool body ran>>
    decided     \* number of operator decisions recorded per call id

vars == <<status, decision, reqArgs, saved, hasSaved, lock, conn, phase, toRun,
          asked, callArgs, issued, opPhase, opCall, opApprove, opOk, faults, ran, decided>>

TypeOK ==
    /\ status \in Statuses
    /\ decision \in [Calls -> Decisions]
    /\ reqArgs \in [Calls -> Args \cup {NoArg}]
    /\ saved \subseteq Calls /\ hasSaved \in BOOLEAN
    /\ lock \in Workers \cup {NoWorker}
    /\ conn \in [Workers -> BOOLEAN]
    /\ phase \in [Workers -> {"idle", "running"}]
    /\ toRun \in [Workers -> SUBSET Calls]
    /\ asked \in [Workers -> SUBSET Calls]
    /\ callArgs \in [Calls -> Args \cup {NoArg}]
    /\ issued \subseteq Calls
    /\ opPhase \in {"idle", "read"}
    /\ decided \in [Calls -> Nat]

Init ==
    /\ status = "queued"
    /\ decision = [c \in Calls |-> "none"]
    /\ reqArgs = [c \in Calls |-> NoArg]
    /\ saved = {} /\ hasSaved = FALSE
    /\ lock = NoWorker
    /\ conn = [w \in Workers |-> TRUE]
    /\ phase = [w \in Workers |-> "idle"]
    /\ toRun = [w \in Workers |-> {}]
    /\ asked = [w \in Workers |-> {}]
    /\ callArgs = [c \in Calls |-> NoArg]
    /\ issued = {}
    /\ opPhase = "idle" /\ opCall = CHOOSE c \in Calls : TRUE
    /\ opApprove = FALSE /\ opOk = FALSE
    /\ faults = 0
    /\ ran = {}
    /\ decided = [c \in Calls |-> 0]

PickStatuses == IF GuardWorkerSkipsWaiting THEN {"queued", "running"}
                ELSE {"queued", "running", "waiting_approval"}

Unchanged_ops == UNCHANGED <<opPhase, opCall, opApprove, opOk>>

(* worker.run_once takes the lock, marks the job running, and runtime.run  *)
(* starts from the prompt or from agent_paused_runs.                        *)
(* A saved interruption with no decision raises ValueError: job failed.    *)
WorkerStartsJob(w) ==
    /\ lock = NoWorker /\ phase[w] = "idle" /\ conn[w]
    /\ status \in PickStatuses
    /\ IF hasSaved /\ \E c \in saved : decision[c] \notin {"approved", "denied"}
       THEN /\ status' = "failed"
            /\ UNCHANGED <<lock, phase, toRun>>
       ELSE /\ status' = "running"
            /\ lock' = w
            /\ phase' = [phase EXCEPT ![w] = "running"]
            /\ toRun' = [toRun EXCEPT ![w] =
                   IF ~hasSaved THEN {}
                   ELSE IF GuardResumeHonorsDecisions THEN {c \in saved : decision[c] = "approved"}
                   ELSE saved]
    /\ asked' = [asked EXCEPT ![w] = {}]
    /\ UNCHANGED <<decision, reqArgs, saved, hasSaved, conn, callArgs, issued, faults, ran, decided>>
    /\ Unchanged_ops

(* The SDK invokes a tool; the proxy calls control.invoke_tool, which uses  *)
(* a pooled connection, so it works even after the worker lost its session.*)
(* _decide/_decide_plain run the tool body only if the checks pass.         *)
ToolAllowed(c) ==
    /\ (~GuardExecChecksRunning \/ status = "running")
    /\ (~GuardExecChecksApproved \/
          \E d \in Calls : decision[d] = "approved" /\ reqArgs[d] = callArgs[c])

SdkInvokesTool(w, c) ==
    /\ phase[w] = "running" /\ c \in toRun[w]
    /\ toRun' = [toRun EXCEPT ![w] = @ \ {c}]
    /\ ran' = IF ToolAllowed(c) THEN ran \cup {<<c, decision[c]>>} ELSE ran
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, lock, conn, phase, asked,
                   callArgs, issued, faults, decided>>
    /\ Unchanged_ops

(* The model asks for a tool with approval = "always". With needs_approval  *)
(* the SDK stops before the call and reports an interruption.               *)
ModelCallsApprovalTool(w, c, a) ==
    /\ phase[w] = "running"
    /\ c \notin asked[w] /\ c \notin toRun[w]
    /\ AssumeFreshCallIds => c \notin issued
    /\ issued' = issued \cup {c}
    /\ callArgs' = [callArgs EXCEPT ![c] = a]
    /\ IF GuardSdkPausesCall
       THEN /\ asked' = [asked EXCEPT ![w] = @ \cup {c}] /\ UNCHANGED toRun
       ELSE /\ toRun' = [toRun EXCEPT ![w] = @ \cup {c}] /\ UNCHANGED asked
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, lock, conn, phase, faults,
                   ran, decided>>
    /\ Unchanged_ops

(* worker._pause in the worker's own session: job waiting_approval, run     *)
(* state upserted, one agent_approvals row per call upserted on (job, call). *)
WorkerSavesPause(w) ==
    /\ phase[w] = "running" /\ conn[w]
    /\ asked[w] # {} /\ toRun[w] = {}
    /\ status' = "waiting_approval"
    /\ saved' = asked[w] /\ hasSaved' = TRUE
    /\ decision' = [c \in Calls |->
          IF c \in asked[w] /\ (decision[c] = "none" \/ PauseReopensDecided)
          THEN "pending" ELSE decision[c]]
    /\ reqArgs' = [c \in Calls |->
          IF c \in asked[w] /\ (decision[c] = "none" \/ PauseReopensDecided)
          THEN callArgs[c] ELSE reqArgs[c]]
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ asked' = [asked EXCEPT ![w] = {}]
    /\ UNCHANGED <<conn, toRun, callArgs, issued, faults, ran, decided>>
    /\ Unchanged_ops

(* worker.run_once: the run finished; drop the saved state, job completed. *)
WorkerCompletes(w) ==
    /\ phase[w] = "running" /\ conn[w]
    /\ asked[w] = {} /\ toRun[w] = {}
    /\ status' = "completed"
    /\ saved' = {} /\ hasSaved' = FALSE
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<decision, reqArgs, conn, toRun, asked, callArgs, issued, faults, ran, decided>>
    /\ Unchanged_ops

(* Runner.run raised: worker.run_once marks the job failed. *)
RunRaises(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ status' = "failed"
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ faults' = faults + 1
    /\ UNCHANGED <<decision, reqArgs, saved, hasSaved, conn, callArgs, issued, ran, decided>>
    /\ Unchanged_ops

(* The worker process dies. The job stays "running" and a later worker     *)
(* picks it up again (owning the lock proves the old worker is gone).       *)
WorkerDies(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ faults' = faults + 1
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, conn, callArgs, issued, ran, decided>>
    /\ Unchanged_ops

(* AGENTS.md: "A database disconnect can release ownership before execution *)
(* stops." The lock goes; the run keeps going and can still invoke tools,   *)
(* but its own session can no longer save a pause or a result.             *)
SessionLost(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ conn' = [conn EXCEPT ![w] = FALSE]
    /\ lock' = NoWorker
    /\ faults' = faults + 1
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, phase, toRun, asked,
                   callArgs, issued, ran, decided>>
    /\ Unchanged_ops

(* The orphaned run ends (its write fails); the process starts over clean. *)
OrphanedRunEnds(w) ==
    /\ phase[w] = "running" /\ ~conn[w]
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ conn' = [conn EXCEPT ![w] = TRUE]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, lock, callArgs, issued,
                   faults, ran, decided>>
    /\ Unchanged_ops

(* `personal-agent retry`: store.retry, failed -> queued. *)
OperatorRetries ==
    /\ status = "failed"
    /\ status' = "queued"
    /\ UNCHANGED <<decision, reqArgs, saved, hasSaved, lock, conn, phase, toRun, asked,
                   callArgs, issued, faults, ran, decided>>
    /\ Unchanged_ops

(* `personal-agent approve|deny ID`: control.decide_approval. *)
DecideAllowed(c) ==
    /\ decision[c] # "none"                                   \* else "Unknown approval"
    /\ (~GuardDecideChecksPending \/ decision[c] = "pending")
    /\ (~GuardDecideChecksWaiting \/ status = "waiting_approval")

DecideWrites(c, approve) ==
    LET d == IF approve THEN "approved" ELSE "denied"
        newDecision == [decision EXCEPT ![c] = d]
    IN /\ decision' = newDecision
       /\ decided' = [decided EXCEPT ![c] = @ + 1]
       /\ status' = IF \E x \in Calls : newDecision[x] = "pending" THEN status ELSE "queued"

(* With the job row lock, the check and the write are one step. *)
OperatorDecides(c, approve) ==
    /\ GuardDecideLocksJob
    /\ DecideAllowed(c)
    /\ DecideWrites(c, approve)
    /\ UNCHANGED <<reqArgs, saved, hasSaved, lock, conn, phase, toRun, asked, callArgs,
                   issued, faults, ran>>
    /\ Unchanged_ops

(* Without it, two CLI calls can both read before either writes. One       *)
(* in-flight call is modelled; a second runs atomically against it.        *)
OperatorReads(c, approve) ==
    /\ ~GuardDecideLocksJob /\ opPhase = "idle"
    /\ opPhase' = "read" /\ opCall' = c /\ opApprove' = approve /\ opOk' = DecideAllowed(c)
    /\ UNCHANGED <<status, decision, reqArgs, saved, hasSaved, lock, conn, phase, toRun,
                   asked, callArgs, issued, faults, ran, decided>>

OperatorWrites ==
    /\ ~GuardDecideLocksJob /\ opPhase = "read"
    /\ opPhase' = "idle"
    /\ IF opOk THEN DecideWrites(opCall, opApprove)
       ELSE UNCHANGED <<status, decision, decided>>
    /\ UNCHANGED <<opCall, opApprove, opOk, reqArgs, saved, hasSaved, lock, conn, phase,
                   toRun, asked, callArgs, issued, faults, ran>>

OperatorDecidesUnlocked(c, approve) ==
    /\ ~GuardDecideLocksJob
    /\ DecideAllowed(c)
    /\ DecideWrites(c, approve)
    /\ UNCHANGED <<reqArgs, saved, hasSaved, lock, conn, phase, toRun, asked, callArgs,
                   issued, faults, ran>>
    /\ Unchanged_ops

Done ==
    /\ status = "completed" /\ \A w \in Workers : phase[w] = "idle"
    /\ UNCHANGED vars

OperatorActs ==
    \/ \E c \in Calls, b \in BOOLEAN : OperatorDecides(c, b) \/ OperatorDecidesUnlocked(c, b)
    \/ OperatorWrites

Next ==
    \/ \E w \in Workers :
          \/ WorkerStartsJob(w) \/ WorkerSavesPause(w) \/ WorkerCompletes(w)
          \/ RunRaises(w) \/ WorkerDies(w) \/ SessionLost(w) \/ OrphanedRunEnds(w)
          \/ \E c \in Calls : SdkInvokesTool(w, c)
          \/ \E c \in Calls, a \in Args : ModelCallsApprovalTool(w, c, a)
    \/ \E c \in Calls, b \in BOOLEAN : OperatorDecides(c, b) \/ OperatorDecidesUnlocked(c, b)
                                        \/ OperatorReads(c, b)
    \/ OperatorWrites
    \/ OperatorRetries
    \/ Done

\* The operator eventually answers what is waiting for them.
Spec == Init /\ [][Next]_vars /\ WF_vars(OperatorActs)

-----------------------------------------------------------------------------
(* Properties *)

\* 1. A paused tool call's body never runs unless that call's own request is approved.
NoToolRunsBeforeItsApproval == \A r \in ran : r[2] = "approved"

\* 2a. The operator decides each request at most once.
AtMostOneDecision == \A c \in Calls : decided[c] <= 1

\* 2b. A decided request stays decided: nothing reopens it to pending.
DecidedStaysDecided == \A c \in Calls : decided[c] >= 1 => decision[c] \in {"approved", "denied"}

\* 2c. While a request is pending the job waits, so `approve`/`deny` can answer it.
PendingCanBeDecided == (\E c \in Calls : decision[c] = "pending") => status = "waiting_approval"

\* 2d. Every pending request ends in a decision (given an operator who answers).
EveryPendingGetsDecided == \A c \in Calls : decision[c] = "pending" ~> decision[c] \in {"approved", "denied"}

\* Witnesses: each must be VIOLATED, or the model never reaches the case it claims to check.
Witness_NoToolEverRuns == ran = {}
Witness_NoDenialEverResumes == ~(\E c \in Calls : decision[c] = "denied" /\ status = "running")

=============================================================================
