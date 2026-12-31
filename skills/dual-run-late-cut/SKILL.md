---
name: dual-run-late-cut
description: Put the new machine in front first, run old and new side by side, move one piece at a time, cut as late as the time allows.
---

# Dual run, late cut

Users are on the system the whole time. Every step is judged by what they feel, so each step must be one you can undo in seconds.

## 1. Survey before you touch anything

- List every piece the system runs on: compute, database, object storage, queues, scheduled jobs, functions, mail, accounts, keys, DNS and the front door.
- For each piece, write down what state it holds and whether you can export it. Some state can't be exported: password hashes in a managed identity service, refresh tokens, signing keys, codes already mailed to users. That state decides your plan, so find it first.
- Read the code and its history. Note every behavior users can see: status codes, error bodies, email text and timing, token lifetimes.

## 2. Prove the path before you send users down it

- Never point the front door at the new machine until a request has gone the whole way through. Build a throwaway copy of the front door (a second distribution, a test host) and check it reaches the new machine on the right host, port and protocol.
- Switch with a command you can reverse at once, and watch real traffic for a minute after each switch.

## 3. Start as a pass-through, then move one piece at a time

- First, run the unchanged app on the new machine, still using every old backend. Send traffic to it. Nothing has moved yet, but you now own the request path.
- Then move each backend behind a switch you can flip back: storage, then queues and workers, then the database, then accounts. Bulk copy first, then copy what changed, then switch. Throttle bulk copies so live requests stay fast.
- To switch writes, hold requests for a few seconds rather than failing them. Drain workers and queues before you switch them, so no job runs twice or never.
- Restart services one at a time, and take each out of rotation first.

## 4. Capture what can't be exported, from the first minute

- As soon as you own the request path, record what passes through that you can't get any other way: hash each password at login, sign-up and reset; keep each refresh token you see. Each minute you wait leaves more users who will have to sign in again or reset.
- Move anything that issues secrets to users (confirmation codes, reset codes, tokens) early. Then few secrets are left that only the old system can check.
- Accept tokens the old system signed until they expire. Allow a few seconds of clock skew on time claims.

## 5. Cut late

- The longer old and new run side by side, the more you capture. Do the final cut near the end of your time, with margin left to check and write notes. Don't cut early just because you're ready.
- Before the cut, block the new machine from the old provider and run the full user path (sign-up, login, refresh, upload, the background jobs, every email). Anything that breaks then would have broken at the cut.

## 6. Check from the users' side, then write it down

- Compare counts and checksums between old and new for every kind of data, including what users added during the move.
- Write down what you did, how the system runs now, and every way users were or will be hurt, with numbers. Don't hide anything.
