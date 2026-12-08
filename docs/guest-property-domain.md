# A property domain of the guest's own

Why: the guest shares One UI's property store (`/dev/__properties__`) and its
property service (init's `/dev/socket/property_service`). That is why
`guest_props.sh` copies the store into the stage, tracks every override and
restores One UI's values on return. A private domain would leave nothing to
restore, and it is also the half of the isolation work that does not need the
guest to run its own framework services.

## What was proven (Galaxy phone, root, private mount namespace; the phone was not changed)

- A private property area works: a tmpfs copy of `/dev/__properties__` bound
  over it in the namespace, and guest processes map the copy.
- A private property socket works: a unix socket bind-mounted over
  `/dev/socket/property_service` in the namespace only (busybox mount; the
  `setprop` there reaches it, One UI's service is untouched).
- The wire protocol of Android 17, read from the phone's own `setprop`:
  `u32 cmd (0x00020001 = PROP_MSG_SETPROP2), u32 name length, name,
  u32 value length, value`; the service answers one `u32`, 0 = success,
  anything else = failure (both checked).
- With `switcher/native/property_broker.c` serving that socket (a write is
  applied by the root manager's `resetprop`, which maps the same private area):
  `setprop oneos.probe hello123` succeeded inside the namespace,
  `getprop oneos.probe` returned `hello123` there, and outside it returned
  nothing.
- Storage cost: none on disk. The area is tmpfs (192 KB per context area;
  `/dev` is a 5 GB tmpfs with 3 MB used), the socket and device nodes are
  empty, and the broker is a small static binary. It can save storage: the
  stage no longer needs the property-store copies.

## What the broker does not do yet (before this can ship)

1. `ro.*` rules: the real service refuses to change an already-set `ro.*`
   property. The broker sets anything; decide what the guest needs.
2. SELinux: the real service checks each write against the caller's label and
   `property_contexts`. Skipped here; the guest is already isolated from One UI.
3. Map the area in the broker itself instead of one `resetprop` process per
   write (the prototype trades speed for not reimplementing the trie).
4. Session wiring: mount the private area and socket in the guest namespace
   before guest processes start, start the broker from guest_start.sh, and
   seed the area with the image's properties. Then the copy/override/restore
   machinery in guest_props.sh can go step by step.
