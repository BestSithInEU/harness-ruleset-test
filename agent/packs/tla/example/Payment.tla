------------------------------ MODULE Payment ------------------------------
(* A client pays over a network that loses messages. It sends the same request
   again if no answer comes. The server must not charge twice.

   Every variable a step does not mention is listed under UNCHANGED. *)
EXTENDS Naturals

CONSTANT MaxAttempts

VARIABLES
    client,    \* "waiting", "paid" or "unknown"
    attempts,  \* requests sent so far
    requests,  \* requests on their way to the server
    replies,   \* answers on their way back
    seen,      \* the server has stored the payment's id
    charges    \* times the card was charged

vars == <<client, attempts, requests, replies, seen, charges>>

Init ==
    /\ client = "waiting"
    /\ attempts = 0 /\ requests = 0 /\ replies = 0
    /\ seen = FALSE
    /\ charges = 0

Send ==
    /\ client = "waiting" /\ attempts < MaxAttempts
    /\ attempts' = attempts + 1
    /\ requests' = requests + 1
    /\ UNCHANGED <<client, replies, seen, charges>>

LoseRequest ==
    /\ requests > 0
    /\ requests' = requests - 1
    /\ UNCHANGED <<client, attempts, replies, seen, charges>>

LoseReply ==
    /\ replies > 0
    /\ replies' = replies - 1
    /\ UNCHANGED <<client, attempts, requests, seen, charges>>

\* Storing the id and charging is one step: in code, one transaction.
Handle ==
    /\ requests > 0
    /\ requests' = requests - 1
    /\ replies' = replies + 1
    /\ seen' = TRUE
    /\ charges' = IF seen THEN charges ELSE charges + 1
    /\ UNCHANGED <<client, attempts>>

Confirm ==
    /\ client = "waiting" /\ replies > 0
    /\ client' = "paid"
    /\ replies' = replies - 1
    /\ UNCHANGED <<attempts, requests, seen, charges>>

GiveUp ==
    /\ client = "waiting" /\ attempts = MaxAttempts
    /\ requests = 0 /\ replies = 0
    /\ client' = "unknown"
    /\ UNCHANGED <<attempts, requests, replies, seen, charges>>

\* The end is not a deadlock.
Finished == client # "waiting" /\ UNCHANGED vars

Next == Send \/ LoseRequest \/ LoseReply \/ Handle \/ Confirm \/ GiveUp \/ Finished

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)
=============================================================================
