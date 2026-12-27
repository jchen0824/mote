------------------------- MODULE TraceApprovalFlow -------------------------
(***************************************************************************)
(* Checks real runs of Mote against ApprovalFlow.                          *)
(*                                                                         *)
(* check_traces.py turns the steps store.log_step wrote into the constant  *)
(* Traces (module TraceData): one sequence of steps per job. A trace       *)
(* passes if some behaviour of ApprovalFlow takes the same steps and is in *)
(* the logged database state after each one.                               *)
(*                                                                         *)
(* The constants here are the intended design, not what check.py reads     *)
(* from the source: every Guard* TRUE and every Pause* FALSE. A check that *)
(* is gone from the code must fail the trace, not relax the model.         *)
(***************************************************************************)
EXTENDS ApprovalFlow, Sequences, TLC, TraceData

VARIABLES
    trace,  \* which trace this behaviour follows
    at,     \* the next step of it to match
    answered  \* the attempt that saved its answer early; 0 is none

Step == Traces[trace][at]

\* The worker's nth attempt at the job is one worker process of the model.
Runner == (Step.attempt % Cardinality(Workers)) + 1

TraceInit ==
    /\ Init
    /\ trace \in DOMAIN Traces
    /\ at = 1
    /\ answered = 0

(* The step's log line shows the state the transaction was about to commit. *)
MatchesLoggedState ==
    /\ status' = Step.status
    /\ saved' = Step.saved
    /\ hasSaved' = Step.hasSaved
    /\ \A i \in Ids :
          IF i <= Len(Step.rows)
          THEN /\ rCall'[i] = Step.rows[i].call
               /\ rArgs'[i] = Step.rows[i].args
               /\ rDec'[i] = Step.rows[i].decision
          ELSE rDec'[i] = "none"

(* A tool call as control.invoke_tool saw it: the approval id it was handed *)
(* and the arguments it was asked to run. Outcomes, grouped by check_traces: *)
(*   "ran"      the call passed every check                                  *)
(*   "refused"  no approval for this call (denied_approval_required)         *)
(*   "inactive" the job was not running (denied_inactive_job)                *)
(*   "other"    refused by a check ApprovalFlow does not model               *)
OwnApproval ==
    /\ Step.row # NoId
    /\ rDec[Step.row] = "approved"
    /\ rArgs[Step.row] = Step.args

SdkInvokesThisCall == \E w \in Workers : SdkInvokesTool(w, <<Step.row, Step.row>>)

ToolCall ==
    CASE Step.outcome = "ran" ->
            /\ status = "running"
            /\ IF Step.needsApproval THEN OwnApproval /\ SdkInvokesThisCall
               ELSE UNCHANGED vars
      [] Step.outcome = "refused" -> Step.needsApproval /\ ~OwnApproval /\ UNCHANGED vars
      [] Step.outcome = "inactive" ->
            /\ status # "running"
            /\ UNCHANGED vars \/ SdkInvokesThisCall
      [] Step.outcome = "other" -> UNCHANGED vars \/ SdkInvokesThisCall

(* store.record_answer completes the job while its worker still updates     *)
(* memory. When that attempt ends, run_once repeats the write or records an  *)
(* error, and the job must stay as the answer left it.                       *)
EndsAfterItsAnswer == answered = Step.attempt /\ UNCHANGED vars

LoggedStep ==
    /\ \/ Step.step = "start" /\ WorkerStartsJob(Runner)
       \/ Step.step = "pause" /\ WorkerSavesPause(Runner)
       \/ Step.step = "answer" /\ WorkerCompletes(Runner)
       \/ Step.step = "complete" /\ (WorkerCompletes(Runner) \/ EndsAfterItsAnswer)
       \/ Step.step = "fail" /\ (RunRaises(Runner) \/ EndsAfterItsAnswer)
       \/ Step.step = "retry" /\ OperatorRetries
       \/ Step.step = "stop" /\ EvaluationStopsJob
       \/ Step.step = "decide" /\ OperatorDecides(Step.row, Step.approve)
       \/ Step.step = "call" /\ ToolCall
    /\ MatchesLoggedState
    /\ at' = at + 1
    /\ answered' = IF Step.step = "answer" THEN Step.attempt ELSE answered
    /\ UNCHANGED trace

(* Steps no log line records, taken only where the next line needs one:     *)
(* - before a pause, the model asked for each call the pause saved;          *)
(* - before a start, an earlier worker had died or lost its session, since   *)
(*   the lock lets only one worker hold the workspace;                       *)
(* - before a stop, the evaluation had cancelled the worker.                 *)
UnloggedStep ==
    /\ \/ /\ Step.step = "pause"
          /\ LET todo == Step.saved \ {i \in Step.saved : Step.rows[i].call \in asked[Runner]}
             IN /\ todo # {}
                /\ LET i == CHOOSE i \in todo : \A j \in todo : i <= j
                   IN ModelCallsApprovalTool(Runner, Step.rows[i].call, Step.rows[i].args)
       \/ /\ Step.step \in {"start", "stop"}
          /\ \E w \in Workers : WorkerDies(w) \/ SessionLost(w) \/ OrphanedRunEnds(w)
    /\ UNCHANGED <<trace, at, answered>>

TraceNext == at <= Len(Traces[trace]) /\ (LoggedStep \/ UnloggedStep)

TraceSpec == TraceInit /\ [][TraceNext]_<<vars, trace, at, answered>>

\* Always true. check_traces.py reads how far each trace got from what this prints.
Progress == PrintT(<<"AT", trace, at>>)

=============================================================================
