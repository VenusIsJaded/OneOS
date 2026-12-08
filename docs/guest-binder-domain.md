# A binder domain of the guest's own

Why: the guest shares One UI's `/dev/binder` and its `servicemanager`. That is
what makes suspending One UI's framework impossible (a frozen system_server is
still alive to servicemanager, so its names block the guest's), and it is the
reason the switch has to tear the host framework down and rebuild it on return.

## What was proven (Galaxy phone, root, private mount namespace; nothing on the phone changed)

- binderfs can be mounted again in a private mount namespace
  (`mount -t binder binder <dir>`), and a second `servicemanager` started on it
  answers `service list` with only itself:
  `0 manager: [android.os.IServiceManager]` - One UI's hundreds of names are
  not visible in that domain.
- Only `/dev/binder` has to be private. With the private binder node bound over
  `/dev/binderfs/binder` (busybox mount; toybox mount tried a loop device for
  the device node), `/dev/hwbinder` and `/dev/vndbinder` stay the host's, so
  vendor HALs remain reachable.
- `mkdir` on binderfs is refused (`Operation not permitted`); a second device
  in an existing binderfs mount is made with the `BINDER_CTL_ADD` ioctl on
  `binder-control` - `switcher/native/binderfs_add.c` (built into
  `switcher/native/bin/` by `build.sh`).

## Next steps

1. Start the private `servicemanager` from the guest session (guest_prepare or
   guest_start) and give the guest's framework `/dev/binder` = the private
   device only; leave hwbinder/vndbinder shared.
2. Decide which host framework services the guest still needs over binder
   (cameraserver, audioserver, media.*, installd...): bridge them by running
   them in the guest or by re-publishing selected names into the private
   domain. This is the part that decides how big the change is.
3. SELinux: guest processes run under the host policy; check what the private
   `servicemanager` and the guest's clients are allowed (`binder_call`,
   `service_manager_type` transitions) before shipping.
4. With two domains, a suspended framework becomes possible: freeze One UI's
   processes in the freezer (`/dev/freezer`, cgroup v1 on this phone) while the
   guest runs, thaw on return - no property restore, no framework rebuild.

The property side is separate and independent: a private `/dev/__properties__`
area in the guest namespace (tmpfs, 192 KB per area, plenty of room in `/dev`)
with the guest's own write path would remove the copy/override/restore
machinery in guest_props.sh.
