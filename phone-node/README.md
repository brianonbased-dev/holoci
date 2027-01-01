# Phone node: the watcher

A HoloCI mesh node for a phone. It says "I'm alive" every 2 minutes and
cross-checks one project from outside every 5. It grades nothing. The
checker is a later stage with its own login, under the same enrollment.

**State: built and tested on a laptop. UNPROVEN ON A PHONE.** It has not
been installed, enrolled, or connected to a live store.

- `phone_watcher.py`: the watcher. It reuses `baby/baby.py`.
- `phone_role.sql`: its whole reach into the store, two functions.
- `test_phone_watcher.py`: needs `HOLOCI_MESH_TEST_DSN` (throwaway server).
  Without it the store tests skip, and a skip is not a pass.

## Rules it keeps

- When it doubts its own network, it files nothing.
- A round that took over 2 minutes is dropped by the phone and refused by
  the store. Nothing is queued for later.
- Its login can't read a table, change a node, take a lease, or file as
  another node or about another project.
- Reports carry no address, network name or location. The store's own
  server, and the sites it checks, still see the address it connects from,
  as with any connection.

## Before it can go live (each is a separate yes from the owner)

1. Install on the phone: Python, the pure-Python `psycopg`, and Termux's
   `libpq` (the ready-made `psycopg[binary]` has no Android build).
2. Run `phone_role.sql` on the store, enroll the node (`kind` baby, its own
   project name, `ring_target`), add its `watcher_logins` row, and issue its
   login. Leave `nodes.store_role` empty: it is for the checker's login.
3. Point the center's ring setting at it as the target's voice. The ring
   already gives some targets to a baby that isn't built yet. Then the phone
   is a stand-in, and hands the voice back when that baby arrives.

It only makes outgoing connections, so nothing needs to reach the phone.

## Known limits

- When the phone sleeps or loses signal for 10 minutes, the center shows it
  as silent, which is a red. That is the center's rule for every baby.
- A phone and a home server may share one internet connection.
- A fault between the phone's carrier and the target's host, with the
  control address still answering, reads as the target failing.
- A stolen login can still lie about the one project it watches. It is
  advisory, and suspending the node silences it.
