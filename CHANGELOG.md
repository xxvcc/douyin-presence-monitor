# Changelog

## 0.2.0

- Open the optional Telegram dashboard with `/menu` in the configured private
  chat. Review collector health, target estimates, recent events and the delivery
  queue. The menu uses outbound long polling and works with a dynamic public IP.
- Browse today's sampling timeline and retained historical days for each target
  in Beijing time. The timeline groups consecutive estimates and shows gaps.
- Confirm changes to sampling intervals, inactivity and timeout thresholds, or
  pause and resume configured targets. Changes survive restarts and are visible
  in the CLI. Expired buttons prompt the user to select the setting again.
- Preserve configuration permissions during restore and notification changes,
  verify sender identity, and keep recovery material under the configuration
  owner's control. Inspect undelivered notifications with `outbox list`.
- Fix proxy routing for Telegram HTTPS requests, respect rate-limit retry times,
  and maintain log rotation and history pruning while targets are paused.

- Add offline `diagnostics` with Chinese text and `--json` output from existing
  schema-2 observations: timestamp advancement, time since an observed advance,
  response freshness, and explicit missing/gapped/truncated-history boundaries.
- Diagnostics themselves do not read credentials or write state/logs.
- Notify once on recovery when the last valid and current classifications differ,
  including a previously silent timeout episode, without inventing gap events.
  Same-classification silent recovery and third-consecutive-timeout alerts remain.
- Preserve the first-success baseline boundary across initial request failures and
  repeated restarts, using transactional metadata rather than new State fields.
- Persist collector phase/deadline separately from the process heartbeat; serialize
  metadata updates so independent workers cannot overwrite each other's fields.
- Add readonly `health` and effective status/doctor views, respecting scheduled
  backoff and paused targets; stale, stopped or stalled data is not current presence.
- Reject stale/clock-invalid responses as unknown, not as a departure. Preserve
  polling/offline defaults, target scope, notification routes and schema 2.

## 0.1.0

Initial self-hosted release. Configuration and SQLite schema use version 2.
Validation scope and reproducible checks are documented in docs/validation-0.1.0.md.

- Modular timestamp-only monitor for one observer and explicit multiple targets.
- CLI-first management; no web UI or HTTP management server.
- Versioned configuration and transactional migration of supported legacy schemas.
- Durable destination-bound Telegram outbox and independent sampling/delivery.
- Dedicated app/error/audit logs with secret redaction and retention controls.
- Initialization, target management, diagnostics, export, backup and restore.
- Single installation root selected by DPM_HOME, with versioned releases, stable
  in-root launcher, config/data/logs/backups/exports, docs and an in-root unit.
- Real offline-wheel native installer with side-effect-free dry-run, nonroot
  --no-systemd mode and explicit OS account/service-link registration; refuses
  existing roots and symlink/traversal destinations, never initializes or starts.
- Static nonroot systemd account; root-only secret source files via LoadCredential,
  ordinary config read from its real 0640 source after the instance lock.
- Non-root Docker /app layout, one host instance root, private bind mounts,
  read-only rootfs, no ports and a maintenance-only writable-config override.
- Documented matched-data migration, interrupted-recovery handling and rollback;
  packaging validation does not imply production or live-notification acceptance.
- Existing timeout-debounce and unknown-state semantics retained.
- Scoped support for systemd read-only 0440 credential mounts; ordinary secret
  files remain 0600.

Do not downgrade the executable over a migrated database. Restore a matched
program/config/database backup as described in docs/operations.md.
