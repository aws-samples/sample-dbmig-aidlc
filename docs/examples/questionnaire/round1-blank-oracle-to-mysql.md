<!-- dbmig questionnaire round=1 pair=oracle-to-mysql -->
# Migration questionnaire — round 1

Answer each question on its `[Answer]:` line: the option letter (for example `A`), or
`X) <your own answer>` for something else. Blank answers on questions marked *(optional)*
take the recommended option. Several people can fill in different sections; put your name
on the section's `[Answered by]:` line.

**Never write a password in this file.** Give the name of the environment variable or the
AWS Secrets Manager secret that holds it.

When you are done, tell the assistant ("the questionnaire is answered"), or run
`./dbmig questionnaire check`. Questions that are still missing or unclear are listed
back to you; nothing is applied until you confirm.

---

## Section 1 — Project and starting point

[Answered by]:

### Q1.1 Project name (the workspace folder under migrations/)

_Letters, digits, dot, dash and underscore. Example: billing-ora2pg-2026q4_

[Answer]:

### Q1.2 Where does this migration start?

- A) Fresh conversion from the source database (dbmig-aidlc converts the schema and code) **(recommended)**
- B) AWS DMS Schema Conversion (DMS SC) has already converted the schema and it is applied to the target
- X) Other (describe)

[Answer]:

---

## Section 2 — Engines

[Answered by]:

### Q2.1 Source engine

- A) Oracle (11.2 or later)
- B) SQL Server (2008 or later)
- X) Other (describe)

[Answer]: A

### Q2.2 Source version (blank = detect from the server) *(optional)*

_Example: 19c, 12.2, 2019. Oracle 11.2 needs Oracle Instant Client (thick mode)._

[Answer]:

### Q2.3 Target engine

- A) Amazon Aurora PostgreSQL / Amazon RDS for PostgreSQL **(recommended)**
- B) Amazon Aurora MySQL / Amazon RDS for MySQL
- X) Other (describe)

[Answer]: B

### Q2.4 Target engine version

_Example: 17.7 (PostgreSQL) or 8.0 (Aurora MySQL 3). Version-specific defaults depend on it._

[Answer]:

### Q2.5 Time zone of the source database server's operating system (IANA name; blank = compare the detected offset only) *(optional)*

_Example: Australia/Sydney. SYSDATE / GETDATE() return this zone's local time; the name lets dbmig check daylight-saving changes._

[Answer]:

### Q2.6 Time zone the application sessions use (IANA name; blank = not known yet) *(optional)*

_Example: the JVM's user.timezone. PostgreSQL JDBC sets the session zone to it; run-tests tests in it._

[Answer]:

### Q2.7 If the source server, target and client time zones differ *(optional)*

- A) Align them: set the target's time zone parameter to the source server's zone and pin the application sessions **(recommended)**
- B) Move to UTC on purpose (stored date/time values are shifted in the load and application)
- C) Keep the zones; name the source zone explicitly at every server-time call site
- D) Decide when a difference is found
- X) Other (describe)

[Answer]:

---

## Section 3 — Connections (no passwords in this file)

Never write a password here. Give the NAME of the environment variable that will hold it, and optionally the AWS Secrets Manager secret it comes from. The assistant reads the secret at run time and never writes the value to disk.

[Answered by]:

### Q3.1 Source host name or IP

[Answer]:

### Q3.2 Source port *(optional)*

[Answer]:

<!-- only when source_engine == oracle -->
### Q3.3 Oracle service name (or SID, prefixed with "sid:")

_Example: ORCLPDB1, or sid:ORCL_

[Answer]:

### Q3.5 Source user (read-only is enough)

_See guides/database-users-and-permissions.md_

[Answer]:

### Q3.6 Environment variable NAME that holds the source password *(optional)*

[Answer]:

### Q3.7 AWS Secrets Manager secret for the source (name or ARN; blank = none) *(optional)*

[Answer]:

### Q3.8 Target endpoint (writer)

[Answer]:

### Q3.9 Target port *(optional)*

[Answer]:

### Q3.10 Target database name

[Answer]:

### Q3.11 Target user (read-write on the target schemas)

[Answer]:

### Q3.12 Environment variable NAME that holds the target password *(optional)*

[Answer]:

### Q3.13 AWS Secrets Manager secret for the target (name or ARN; blank = none) *(optional)*

[Answer]:

### Q3.14 AWS CLI profile and Region for those secrets (example: myprofile us-east-1; blank = no secrets) *(optional)*

[Answer]:

### Q3.15 Target TLS *(optional)*

- A) Encrypt (require); no certificate setup **(recommended)**
- B) Encrypt and verify the server certificate and host name (needs the RDS CA bundle)
- X) Other (describe)

[Answer]:

---

## Section 4 — Scope

[Answered by]:

### Q4.1 Source schemas to migrate (comma-separated)

_Oracle owners or SQL Server schemas, e.g. APP, BILLING_

[Answer]:

### Q4.2 Only these objects (LIKE patterns, comma-separated; blank = all) *(optional)*

[Answer]:

### Q4.3 Exclude these objects (LIKE patterns, e.g. %_TMP, %_BAK; blank = none) *(optional)*

[Answer]:

### Q4.5 Target schema per source schema (SOURCE=target, comma-separated; blank = the source name in lower case) *(optional)*

_e.g. APP=app_v2. On a MySQL target this is the target database._

[Answer]:

---

## Section 5 — Strategy and testing

[Answered by]:

### Q5.1 What should be migrated? *(optional)*

- A) Schema, code and data **(recommended)**
- B) Schema and code only (no data)
- C) Data only (the target schema exists)
- X) Other (describe)

[Answer]:

### Q5.2 How does test data reach the target? *(optional)*

- A) dbmig loads every row (dev/test loader) **(recommended)**
- B) We load it with AWS DMS (or another tool); dbmig tests what is loaded
- X) Other (describe)

[Answer]:

### Q5.5 When a conversion or test fails during a run *(optional)*

- A) Log it to follow-up.yaml and continue; review at the gate **(recommended)**
- B) Stop and ask me each time
- X) Other (describe)

[Answer]:

---

## Section 6 — Governance

[Answered by]:

### Q6.1 Who approves the phase gates? (names; blank = whoever runs the migration) *(optional)*

[Answer]:

### Q6.2 Should dbmig refuse later-phase commands until the previous gate is approved? *(optional)*

- A) No, warn only **(recommended)**
- B) Yes, refuse (run.enforce_gates: true)
- X) Other (describe)

[Answer]:

---

## Section 7 — Conversion policies — Oracle to MySQL

These answers set conversion defaults so fewer questions come up later. Leave a question blank to take the recommended option. Anything not covered here is still asked when it is found.

[Answered by]:

### Q7.1 Oracle stores '' as NULL. How should empty strings behave on MySQL? *(optional)*

- A) Keep Oracle behaviour: treat '' as NULL **(recommended)**
- B) Use MySQL behaviour: '' and NULL are different
- X) Other (describe)

[Answer]:

### Q7.2 Columns declared NUMBER without precision *(optional)*

- A) DECIMAL(38,10) (exact; bounded scale) **(recommended)**
- B) BIGINT when the column only holds integers (keys, counters); DECIMAL(38,10) otherwise
- X) Other (describe)

[Answer]:

### Q7.3 Oracle DATE (always carries a time part) *(optional)*

- A) DATETIME — keeps the time part **(recommended)**
- B) DATE — the application never stores a time part
- X) Other (describe)

[Answer]:

### Q7.4 PL/SQL packages (MySQL has no packages) *(optional)*

- A) Flatten to pkg_routine in the target database **(recommended)**
- B) Flatten with a distinct separator (pkg$routine) to avoid name collisions
- X) Other (describe)

[Answer]:

### Q7.5 PRAGMA AUTONOMOUS_TRANSACTION (e.g. error logging) *(optional)*

- A) Redesign: the application logs through a separate connection **(recommended)**
- B) Log to a non-transactional table (MyISAM) inside the routine
- X) Other (describe)

[Answer]:

### Q7.6 DBMS_SCHEDULER / DBMS_JOB jobs *(optional)*

- A) MySQL Event Scheduler (event_scheduler=ON in the parameter group) **(recommended)**
- B) External scheduler (for example Amazon EventBridge Scheduler)
- X) Other (describe)

[Answer]:

### Q7.7 Oracle Text (CONTEXT / CTXCAT indexes), if any *(optional)*

- A) MySQL FULLTEXT index (MATCH ... AGAINST) **(recommended)**
- B) Move search to an external engine (for example Amazon OpenSearch Service)
- C) Not used, or decide when it is found
- X) Other (describe)

[Answer]:

### Q7.8 Sequences filled by BEFORE INSERT triggers *(optional)*

- A) AUTO_INCREMENT where the sequence serves one table **(recommended)**
- B) Emulate every sequence with a sequence table and a function
- X) Other (describe)

[Answer]:

### Q7.9 CHAR(n) columns (MySQL strips trailing blanks from CHAR on read) *(optional)*

- A) Keep CHAR(n) **(recommended)**
- B) VARCHAR(n)
- X) Other (describe)

[Answer]:
