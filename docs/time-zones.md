# Time zones

Oracle `SYSDATE`/`SYSTIMESTAMP` and SQL Server `GETDATE()`/`SYSDATETIME()` return the
**source server's** local time, whatever the client's session zone is. dbmig converts them to
native target functions, which return the **session's** local time once cast to `timestamp`:

| Source | PostgreSQL target | MySQL target |
|---|---|---|
| Oracle `SYSDATE` | `statement_timestamp()::timestamp(0)` | `NOW()` |
| Oracle `SYSTIMESTAMP` | `statement_timestamp()` | `NOW(6)` |
| SQL Server `GETDATE()` | `statement_timestamp()::timestamp(3)` | `NOW(3)` |
| SQL Server `SYSDATETIME()` | `statement_timestamp()::timestamp` | `NOW(6)` |
| SQL Server `GETUTCDATE()` | `statement_timestamp() AT TIME ZONE 'UTC'` | `UTC_TIMESTAMP(3)` |

Stored DATE/datetime values were also written in the source server's local time. The
converted code therefore matches the source only when three zones agree:

1. **Source server**: the operating-system zone behind `SYSDATE`/`GETDATE()`. dbmig detects
   it as an offset. Give its region name in `time_zone.source` (for example
   `Australia/Sydney`) so dbmig can also compare daylight-saving changes.
2. **Target default**: PostgreSQL `timezone` or MySQL `time_zone`, both UTC on Aurora by
   default. dbmig detects it.
3. **Client session**: the zone the application connects with, set in `time_zone.client`.
   dbmig can't detect it. PostgreSQL JDBC sends the JVM's zone (`user.timezone`) when it
   connects, and that overrides the server setting. MySQL Connector/J keeps the server's zone
   unless `forceConnectionTimeZoneToSession=true`.

Rather than putting time zone logic or wrapper functions into converted code, dbmig checks
the zones at Inception:

```bash
./dbmig test-connection --side both --project <P>
```

When the zones differ, this records decision `time_zone_alignment` with four options:

| Option | Meaning |
|---|---|
| `align` (recommended) | Set the target's zone parameter to the source server's zone and pin the application sessions to it. Converted code keeps native functions. |
| `utc` | Move to UTC on purpose. The data load and the application must shift stored values; dbmig doesn't. |
| `explicit` | Keep the zones different and convert every call site with an explicit zone, for example `(statement_timestamp() AT TIME ZONE '<zone>')::timestamp(0)` or `CONVERT_TZ(UTC_TIMESTAMP(), '+00:00', '<zone>')`. |
| `accept` | The application doesn't rely on server-local time. |

The decision blocks the Inception gate until it is answered. Questionnaire question Q2.7 can
answer it in advance. Re-run the command after fixing a setting: an open decision is withdrawn
once the zones agree. With `time_zone.client` set, `run-tests` runs both sessions in that
zone, so a remaining difference shows up as a failing equivalence test.

## Timing

Converted functions also differ in **when** the time is read:

- **Source:** `SYSDATE` and `GETDATE()` are evaluated once per statement, so they advance
  inside a transaction.
- **PostgreSQL:** `statement_timestamp()` is the start time of the current statement, which
  matches the source for SQL the application sends and for column defaults. (`now()` and
  `LOCALTIMESTAMP` would stay fixed for the whole transaction.) Inside one `CALL` it does not
  change. Where code needs the time to advance, for example in loops, elapsed-time measurement
  or step logging, the conversion puts `clock_timestamp()::timestamp(0)` into a variable. It is
  never used directly in a `WHERE` clause: it is volatile, so PostgreSQL can't use an index for
  it. The cast to `timestamp(0)` rounds fractional seconds, while the source truncates.
- **MySQL:** `NOW()` is the start time of each statement, also inside a stored procedure,
  which matches the source. MySQL `SYSDATE()` is never used: it changes during a statement,
  prevents an index range scan, and is unsafe for statement-based binary logging.
