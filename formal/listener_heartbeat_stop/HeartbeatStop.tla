---- MODULE HeartbeatStop ----
\* Model of message-intel listener heartbeat stop vs in-flight touch (#1704).
\*
\* Maps to internal/message_intel/listener_service.py:
\*   _touch_listener_heartbeat, _clear_listener_heartbeat, _heartbeat_file_lock
\*
\* Bug (Broken*): stop check ran outside the file lock, so a touch that passed
\* the check could still os.replace after Stop cleared the file.
\* Fix (Fixed*): stop check and replace share one critical section under the
\* heartbeat file lock.
\*
\* INVARIANT AfterStopClearedNoHeartbeat: once Clear has run, heartbeat_exists
\* stays FALSE.

EXTENDS Naturals, TLC

VARIABLES
  stop_set,
  cleared,
  heartbeat_exists,
  touch_pc,
  lock_held

vars == <<stop_set, cleared, heartbeat_exists, touch_pc, lock_held>>

TypeOK ==
  /\ stop_set \in BOOLEAN
  /\ cleared \in BOOLEAN
  /\ heartbeat_exists \in BOOLEAN
  /\ touch_pc \in 0..2
  /\ lock_held \in BOOLEAN

Init ==
  /\ stop_set = FALSE
  /\ cleared = FALSE
  /\ heartbeat_exists = TRUE
  /\ touch_pc = 0
  /\ lock_held = FALSE

Stop ==
  /\ ~stop_set
  /\ stop_set' = TRUE
  /\ UNCHANGED <<cleared, heartbeat_exists, touch_pc, lock_held>>

Clear ==
  /\ stop_set
  /\ ~cleared
  /\ ~lock_held
  /\ cleared' = TRUE
  /\ heartbeat_exists' = FALSE
  /\ UNCHANGED <<stop_set, touch_pc, lock_held>>

\* Broken touch: check stop outside the lock (pre-#1704).
BrokenBeginTouch ==
  /\ touch_pc = 0
  /\ ~stop_set
  /\ touch_pc' = 1
  /\ UNCHANGED <<stop_set, cleared, heartbeat_exists, lock_held>>

BrokenEnterLock ==
  /\ touch_pc = 1
  /\ ~lock_held
  /\ lock_held' = TRUE
  /\ touch_pc' = 2
  /\ UNCHANGED <<stop_set, cleared, heartbeat_exists>>

BrokenReplace ==
  /\ touch_pc = 2
  /\ lock_held
  /\ heartbeat_exists' = TRUE
  /\ lock_held' = FALSE
  /\ touch_pc' = 0
  /\ UNCHANGED <<stop_set, cleared>>

\* Fixed touch: check stop inside the lock (post-#1704).
FixedEnterLock ==
  /\ touch_pc = 0
  /\ ~lock_held
  /\ lock_held' = TRUE
  /\ touch_pc' = 2
  /\ UNCHANGED <<stop_set, cleared, heartbeat_exists>>

FixedReplaceOrSkip ==
  /\ touch_pc = 2
  /\ lock_held
  /\ heartbeat_exists' = IF stop_set THEN heartbeat_exists ELSE TRUE
  /\ lock_held' = FALSE
  /\ touch_pc' = 0
  /\ UNCHANGED <<stop_set, cleared>>

Done ==
  /\ stop_set
  /\ cleared
  /\ touch_pc = 0
  /\ ~lock_held
  /\ UNCHANGED vars

NextBroken ==
  Stop \/ Clear \/ BrokenBeginTouch \/ BrokenEnterLock \/ BrokenReplace \/ Done

NextFixed ==
  Stop \/ Clear \/ FixedEnterLock \/ FixedReplaceOrSkip \/ Done

SpecBroken == Init /\ [][NextBroken]_vars
SpecFixed == Init /\ [][NextFixed]_vars

AfterStopClearedNoHeartbeat ==
  cleared => ~heartbeat_exists

====
