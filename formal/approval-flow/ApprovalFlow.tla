---------------------------- MODULE ApprovalFlow ----------------------------
(***************************************************************************)
(* Mote's operator approval flow for one job, as the code runs it.         *)
(*                                                                         *)
(* A tool with approval = "always" pauses the run before the call. The     *)
(* worker saves the run state and one approval request per paused call,    *)
(* and the job waits until the operator approves or denies every request.  *)
(* The job then goes back to the queue and a worker resumes it.            *)
(*                                                                         *)
(* A request is an agent_approvals row. Its identity is the UUID Mote      *)
(* makes for it (here a number in Ids); the provider's call id is only a   *)
(* column of the row, and a provider may repeat it.                        *)
(*                                                                         *)
(* Each action names the code it stands for. The Guard* and Pause*         *)
(* constants are the checks and shapes of that code; check.py reads them   *)
(* from the source, so a removed check reaches TLC as FALSE. The           *)
(* assumption constants are not in the code and are set by the config.     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,      \* worker processes running `personal-agent worker`
    Calls,        \* provider call ids the model can produce for this job (numbers)
    Args,         \* distinct argument values (arguments_hash)
    MaxRequests,  \* bound on agent_approvals rows for the job; Ids == 1..MaxRequests
    MaxFaults,    \* bound on crashes, run errors and lost DB sessions
    NoWorker,

    \* Checks and shapes of the code, read by check.py.
    GuardDecideChecksPending,  \* control.decide_approval: request["decision"] != "pending"
    GuardDecideChecksWaiting,  \* control.decide_approval: status != "waiting_approval"
    GuardDecideLocksJob,       \* control.decide_approval: job row .with_for_update()
    GuardExecChecksApproved,   \* control._decide / _decide_plain: await _approved(...)
    GuardExecChecksOwnApproval,\* control._approved: approvals.c.id == approval_id
    GuardExecChecksRunning,    \* control._decide / _decide_plain: status != "running"
    GuardSdkPausesCall,        \* runtime.build_tools: replace(tool, needs_approval=True)
    GuardWorkerSkipsWaiting,   \* worker.run_once: status.in_(["queued", "running"])
    GuardResumeHonorsDecisions,\* runtime run: approve and pass the id only if approved, else reject
    GuardResumeReadsThisPause, \* store.paused_run: approvals.c.pause_id == saved["pause_id"]
    PauseKeysByCallId,         \* worker._pause: upsert on (job_id, call_id) instead of new rows
    PauseReopensDecided,       \* worker._pause: that upsert sets "decision": "pending"

    \* Assumptions about what is outside Mote's code.
    AssumeFreshCallIds         \* the model never repeats a call id within one job

Ids == 1..MaxRequests
NoId == 0
NoCall == 0
NoArg == "no_arg"

ASSUME MaxFaults \in Nat /\ MaxRequests \in Nat
ASSUME NoWorker \notin Workers
\* With PauseKeysByCallId the row of call c is row c, so every call id must be a row id.
ASSUME Calls \subseteq Ids

Decisions == {"none", "pending", "approved", "denied"}  \* "none" = no agent_approvals row
Statuses  == {"queued", "running", "waiting_approval", "completed", "failed"}

VARIABLES
    status,     \* agent_jobs.status
    rCall,      \* agent_approvals.call_id, by row id
    rArgs,      \* agent_approvals.arguments_hash, by row id
    rDec,       \* agent_approvals.decision, by row id
    nextId,     \* the next fresh row id (stands for uuid4 in worker._pause)
    saved,      \* the row ids of the saved pause (agent_paused_runs.pause_id)
    hasSaved,   \* an agent_paused_runs row exists for the job
    lock,       \* holder of the workspace advisory lock (WORKSPACE_LOCK)
    conn,       \* the worker's own DB session is alive (it holds the lock)
    phase,      \* "idle" or "running": a runner is executing Runner.run
    toRun,      \* <<row of the call, approval id the tool passes>> the SDK will invoke
    asked,      \* call ids this run was interrupted on, not yet saved
    callArgs,   \* the arguments the model gave each call id, latest use
    issued,     \* call ids the model has used in this job
    opPhase,    \* decide_approval split in two when it holds no job lock
    opId, opApprove, opOk,
    faults,
    \* History, for the properties only.
    ran,        \* <<row, that row's decision when the tool body ran>>
    decided     \* number of operator decisions recorded per row

vars == <<status, rCall, rArgs, rDec, nextId, saved, hasSaved, lock, conn, phase, toRun,
          asked, callArgs, issued, opPhase, opId, opApprove, opOk, faults, ran, decided>>

TypeOK ==
    /\ status \in Statuses
    /\ rCall \in [Ids -> Calls \cup {NoCall}]
    /\ rArgs \in [Ids -> Args \cup {NoArg}]
    /\ rDec \in [Ids -> Decisions]
    /\ nextId \in 1..(MaxRequests + 1)
    /\ saved \subseteq Ids /\ hasSaved \in BOOLEAN
    /\ lock \in Workers \cup {NoWorker}
    /\ conn \in [Workers -> BOOLEAN]
    /\ phase \in [Workers -> {"idle", "running"}]
    /\ toRun \in [Workers -> SUBSET (Ids \X (Ids \cup {NoId}))]
    /\ asked \in [Workers -> SUBSET Calls]
    /\ callArgs \in [Calls -> Args \cup {NoArg}]
    /\ issued \subseteq Calls
    /\ opPhase \in {"idle", "read"}
    /\ decided \in [Ids -> Nat]

Init ==
    /\ status = "queued"
    /\ rCall = [i \in Ids |-> NoCall]
    /\ rArgs = [i \in Ids |-> NoArg]
    /\ rDec = [i \in Ids |-> "none"]
    /\ nextId = 1
    /\ saved = {} /\ hasSaved = FALSE
    /\ lock = NoWorker
    /\ conn = [w \in Workers |-> TRUE]
    /\ phase = [w \in Workers |-> "idle"]
    /\ toRun = [w \in Workers |-> {}]
    /\ asked = [w \in Workers |-> {}]
    /\ callArgs = [c \in Calls |-> NoArg]
    /\ issued = {}
    /\ opPhase = "idle" /\ opId = 1
    /\ opApprove = FALSE /\ opOk = FALSE
    /\ faults = 0
    /\ ran = {}
    /\ decided = [i \in Ids |-> 0]

PickStatuses == IF GuardWorkerSkipsWaiting THEN {"queued", "running"}
                ELSE {"queued", "running", "waiting_approval"}

Unchanged_ops == UNCHANGED <<opPhase, opId, opApprove, opOk>>
Unchanged_rows == UNCHANGED <<rCall, rArgs, rDec, nextId>>
IsDecided(i) == rDec[i] \in {"approved", "denied"}

(* store.paused_run: the decided rows a resumed run may use for saved row r. *)
(* It builds a dict keyed by call id, so with rows from other pauses in     *)
(* scope any one of them can be the one the dict keeps.                     *)
Candidates(r) ==
    IF GuardResumeReadsThisPause THEN {d \in {r} : IsDecided(d)}
    ELSE {d \in Ids : rCall[d] = rCall[r] /\ IsDecided(d)}

(* worker.run_once takes the lock, marks the job running, and runtime.run  *)
(* starts from the prompt or from agent_paused_runs. A saved interruption  *)
(* with no decision raises ValueError: the job fails. Resume approves a    *)
(* call and hands its tool the approval id, or rejects it.                 *)
WorkerStartsJob(w) ==
    /\ lock = NoWorker /\ phase[w] = "idle" /\ conn[w]
    /\ status \in PickStatuses
    /\ asked' = [asked EXCEPT ![w] = {}]
    /\ IF hasSaved /\ \E r \in saved : Candidates(r) = {}
       THEN /\ status' = "failed"
            /\ UNCHANGED <<lock, phase, toRun>>
       ELSE /\ status' = "running"
            /\ lock' = w
            /\ phase' = [phase EXCEPT ![w] = "running"]
            /\ \E pick \in [saved -> Ids] :
                  /\ \A r \in saved : pick[r] \in Candidates(r)
                  /\ toRun' = [toRun EXCEPT ![w] =
                        IF ~hasSaved THEN {}
                        ELSE {<<r, IF rDec[pick[r]] = "approved" THEN pick[r] ELSE NoId>> :
                                r \in {x \in saved : ~GuardResumeHonorsDecisions
                                                     \/ rDec[pick[x]] = "approved"}}]
    /\ UNCHANGED <<rCall, rArgs, rDec, nextId, saved, hasSaved, conn, callArgs, issued,
                   faults, ran, decided>>
    /\ Unchanged_ops

(* The SDK invokes a tool; the tool calls control.invoke_tool on a pooled  *)
(* connection, so it works even after the worker lost its session.         *)
(* _decide/_decide_plain run the tool body only if the checks pass.         *)
ToolAllowed(r, a) ==
    /\ (~GuardExecChecksRunning \/ status = "running")
    /\ (~GuardExecChecksApproved \/
          IF GuardExecChecksOwnApproval
          THEN a # NoId /\ rDec[a] = "approved" /\ rArgs[a] = rArgs[r]
          ELSE \E d \in Ids : rDec[d] = "approved" /\ rArgs[d] = rArgs[r])

SdkInvokesTool(w, t) ==
    /\ phase[w] = "running" /\ t \in toRun[w]
    /\ toRun' = [toRun EXCEPT ![w] = @ \ {t}]
    /\ ran' = IF ToolAllowed(t[1], t[2]) THEN ran \cup {<<t[1], rDec[t[1]]>>} ELSE ran
    /\ UNCHANGED <<status, saved, hasSaved, lock, conn, phase, asked, callArgs, issued,
                   faults, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* The model asks for a tool with approval = "always". With needs_approval  *)
(* the SDK stops before the call and reports an interruption. The same id  *)
(* twice in one pause makes models.Paused raise: a failed run (RunRaises).  *)
(* Fresh rows are bounded by MaxRequests.                                   *)
RoomFor(w) == PauseKeysByCallId \/ nextId + Cardinality(asked[w]) <= MaxRequests

ModelCallsApprovalTool(w, c, a) ==
    /\ phase[w] = "running"
    /\ c \notin asked[w] /\ \A t \in toRun[w] : rCall[t[1]] # c
    /\ AssumeFreshCallIds => c \notin issued
    /\ RoomFor(w)
    /\ issued' = issued \cup {c}
    /\ callArgs' = [callArgs EXCEPT ![c] = a]
    /\ IF GuardSdkPausesCall
       THEN /\ asked' = [asked EXCEPT ![w] = @ \cup {c}] /\ UNCHANGED <<toRun, rCall, rArgs, nextId>>
       ELSE \* No pause: the SDK runs the call with no approval row behind it.
            /\ nextId <= MaxRequests
            /\ rCall' = [rCall EXCEPT ![nextId] = c]
            /\ rArgs' = [rArgs EXCEPT ![nextId] = a]
            /\ nextId' = nextId + 1
            /\ toRun' = [toRun EXCEPT ![w] = @ \cup {<<nextId, NoId>>}]
            /\ UNCHANGED asked
    /\ UNCHANGED <<status, rDec, saved, hasSaved, lock, conn, phase, faults, ran, decided>>
    /\ Unchanged_ops

(* worker._pause in the worker's own session: job waiting_approval, run     *)
(* state upserted with a new pause_id, and one new agent_approvals row with *)
(* a new UUID per paused call. The old code instead upserted one row per    *)
(* (job_id, call_id), here row c, resetting it to pending on conflict.      *)
(* Slot numbers a pause's rows in call id order, so a real run, which logs  *)
(* them in no order, maps to one numbering (TraceApprovalFlow.tla).         *)
NewRows(w) == nextId..(nextId + Cardinality(asked[w]) - 1)
Slot(w) == [c \in asked[w] |-> nextId + Cardinality({d \in asked[w] : d < c})]

WorkerSavesPause(w) ==
    /\ phase[w] = "running" /\ conn[w]
    /\ asked[w] # {} /\ toRun[w] = {}
    /\ status' = "waiting_approval"
    /\ hasSaved' = TRUE
    /\ IF PauseKeysByCallId
       THEN LET reset(c) == c \in asked[w] /\ (rDec[c] = "none" \/ PauseReopensDecided)
            IN /\ saved' = asked[w]
               /\ rCall' = [i \in Ids |-> IF i \in asked[w] THEN i ELSE rCall[i]]
               /\ rDec' = [i \in Ids |-> IF reset(i) THEN "pending" ELSE rDec[i]]
               /\ rArgs' = [i \in Ids |-> IF reset(i) THEN callArgs[i] ELSE rArgs[i]]
               /\ UNCHANGED nextId
       ELSE LET f == Slot(w)
                row(i) == CHOOSE c \in asked[w] : f[c] = i
            IN /\ saved' = NewRows(w)
               /\ rCall' = [i \in Ids |-> IF i \in NewRows(w) THEN row(i) ELSE rCall[i]]
               /\ rArgs' = [i \in Ids |-> IF i \in NewRows(w) THEN callArgs[row(i)] ELSE rArgs[i]]
               /\ rDec' = [i \in Ids |-> IF i \in NewRows(w) THEN "pending" ELSE rDec[i]]
               /\ nextId' = nextId + Cardinality(asked[w])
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
    /\ UNCHANGED <<conn, toRun, asked, callArgs, issued, faults, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* Runner.run raised: worker.run_once marks the job failed. *)
RunRaises(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ status' = "failed"
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ faults' = faults + 1
    /\ UNCHANGED <<saved, hasSaved, conn, callArgs, issued, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* The worker process dies. The job stays "running" and a later worker     *)
(* picks it up again (owning the lock proves the old worker is gone).       *)
WorkerDies(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ lock' = NoWorker
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ faults' = faults + 1
    /\ UNCHANGED <<status, saved, hasSaved, conn, callArgs, issued, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* AGENTS.md: "A database disconnect can release ownership before execution *)
(* stops." The lock goes; the run keeps going and can still invoke tools,   *)
(* but its own session can no longer save a pause or a result.             *)
SessionLost(w) ==
    /\ phase[w] = "running" /\ conn[w] /\ faults < MaxFaults
    /\ conn' = [conn EXCEPT ![w] = FALSE]
    /\ lock' = NoWorker
    /\ faults' = faults + 1
    /\ UNCHANGED <<status, saved, hasSaved, phase, toRun, asked, callArgs, issued, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* The orphaned run ends (its write fails); the process starts over clean. *)
OrphanedRunEnds(w) ==
    /\ phase[w] = "running" /\ ~conn[w]
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ conn' = [conn EXCEPT ![w] = TRUE]
    /\ toRun' = [toRun EXCEPT ![w] = {}] /\ asked' = [asked EXCEPT ![w] = {}]
    /\ UNCHANGED <<status, saved, hasSaved, lock, callArgs, issued, faults, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* `personal-agent retry`: store.retry, failed -> queued. *)
OperatorRetries ==
    /\ status = "failed"
    /\ status' = "queued"
    /\ UNCHANGED <<saved, hasSaved, lock, conn, phase, toRun, asked, callArgs, issued,
                   faults, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* evaluation/tools_cli.stop: an evaluation gives up on a job at its timeout, *)
(* after cancelling the worker that may have held it.                       *)
EvaluationStopsJob ==
    /\ status \in {"queued", "running"} /\ lock = NoWorker
    /\ status' = "failed"
    /\ UNCHANGED <<saved, hasSaved, lock, conn, phase, toRun, asked, callArgs, issued,
                   faults, ran, decided>>
    /\ Unchanged_rows
    /\ Unchanged_ops

(* `personal-agent approve|deny APPROVAL_ID`: control.decide_approval, by   *)
(* the row's UUID.                                                          *)
DecideAllowed(i) ==
    /\ rDec[i] # "none"                                       \* else "Unknown approval"
    /\ (~GuardDecideChecksPending \/ rDec[i] = "pending")
    /\ (~GuardDecideChecksWaiting \/ status = "waiting_approval")

DecideWrites(i, approve) ==
    LET d == IF approve THEN "approved" ELSE "denied"
        newDec == [rDec EXCEPT ![i] = d]
    IN /\ rDec' = newDec
       /\ decided' = [decided EXCEPT ![i] = @ + 1]
       /\ status' = IF \E x \in Ids : newDec[x] = "pending" THEN status ELSE "queued"

(* With the job row lock, the check and the write are one step. *)
OperatorDecides(i, approve) ==
    /\ GuardDecideLocksJob
    /\ DecideAllowed(i)
    /\ DecideWrites(i, approve)
    /\ UNCHANGED <<rCall, rArgs, nextId, saved, hasSaved, lock, conn, phase, toRun, asked,
                   callArgs, issued, faults, ran>>
    /\ Unchanged_ops

(* Without it, two CLI calls can both read before either writes. One       *)
(* in-flight call is modelled; a second runs atomically against it.        *)
OperatorReads(i, approve) ==
    /\ ~GuardDecideLocksJob /\ opPhase = "idle"
    /\ opPhase' = "read" /\ opId' = i /\ opApprove' = approve /\ opOk' = DecideAllowed(i)
    /\ UNCHANGED <<status, saved, hasSaved, lock, conn, phase, toRun, asked, callArgs,
                   issued, faults, ran, decided>>
    /\ Unchanged_rows

OperatorWrites ==
    /\ ~GuardDecideLocksJob /\ opPhase = "read"
    /\ opPhase' = "idle"
    /\ IF opOk THEN DecideWrites(opId, opApprove)
       ELSE UNCHANGED <<status, rDec, decided>>
    /\ UNCHANGED <<opId, opApprove, opOk, rCall, rArgs, nextId, saved, hasSaved, lock, conn,
                   phase, toRun, asked, callArgs, issued, faults, ran>>

OperatorDecidesUnlocked(i, approve) ==
    /\ ~GuardDecideLocksJob
    /\ DecideAllowed(i)
    /\ DecideWrites(i, approve)
    /\ UNCHANGED <<rCall, rArgs, nextId, saved, hasSaved, lock, conn, phase, toRun, asked,
                   callArgs, issued, faults, ran>>
    /\ Unchanged_ops

Done ==
    /\ status = "completed" /\ \A w \in Workers : phase[w] = "idle"
    /\ UNCHANGED vars

OperatorActs ==
    \/ \E i \in Ids, b \in BOOLEAN : OperatorDecides(i, b) \/ OperatorDecidesUnlocked(i, b)
    \/ OperatorWrites

Next ==
    \/ \E w \in Workers :
          \/ WorkerStartsJob(w) \/ WorkerSavesPause(w) \/ WorkerCompletes(w)
          \/ RunRaises(w) \/ WorkerDies(w) \/ SessionLost(w) \/ OrphanedRunEnds(w)
          \/ \E t \in toRun[w] : SdkInvokesTool(w, t)
          \/ \E c \in Calls, a \in Args : ModelCallsApprovalTool(w, c, a)
    \/ \E i \in Ids, b \in BOOLEAN : OperatorDecides(i, b) \/ OperatorDecidesUnlocked(i, b)
                                      \/ OperatorReads(i, b)
    \/ OperatorWrites
    \/ OperatorRetries
    \/ EvaluationStopsJob
    \/ Done

\* The operator eventually answers what is waiting for them.
Spec == Init /\ [][Next]_vars /\ WF_vars(OperatorActs)

-----------------------------------------------------------------------------
(* Properties *)

\* 1. A paused tool call's body never runs unless that call's own request is approved.
NoToolRunsBeforeItsApproval == \A r \in ran : r[2] = "approved"

\* 2a. The operator decides each request at most once.
AtMostOneDecision == \A i \in Ids : decided[i] <= 1

\* 2b. A decided request stays decided: nothing reopens it to pending.
DecidedStaysDecided == \A i \in Ids : decided[i] >= 1 => IsDecided(i)

\* 2c. While a request is pending the job waits, so `approve`/`deny` can answer it.
PendingCanBeDecided == (\E i \in Ids : rDec[i] = "pending") => status = "waiting_approval"

\* 2d. Every pending request ends in a decision (given an operator who answers).
EveryPendingGetsDecided == \A i \in Ids : rDec[i] = "pending" ~> IsDecided(i)

\* Witnesses: each must be VIOLATED, or the model never reaches the case it claims to check.
Witness_NoToolEverRuns == ran = {}
Witness_NoDenialEverResumes == ~(\E i \in Ids : rDec[i] = "denied" /\ status = "running")

=============================================================================
