----------------------------- MODULE MCPayment -----------------------------
(* What must hold for Payment. People own this file. *)
EXTENDS Payment

ChargedAtMostOnce == charges <= 1

PaidMeansCharged == client = "paid" => charges = 1

\* The client does not wait for ever.
Settles == <>(client # "waiting")
=============================================================================
