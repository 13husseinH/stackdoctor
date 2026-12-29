# How well does it work?

There are two kinds of tests here: for `validate` and `--live`, and for the experimental
[`why`](#what-broke-first). They used different problems and rules, so their numbers cannot be
compared.

`validate` finds a small part of real Compose problems. Most of them have a cause it
cannot see, or need a check it does not have. It is built to say "couldn't check"
rather than guess, but it can still be wrong. Both are measured here.

## Real problems, with `validate`

It was run on 60 problems that people had reported on GitHub and Stack Overflow, each
with a confirmed fix, in two rounds of 30. StackDoctor checked each project twice: broken and fixed.

| Round | Version | Found | Partly | Missed |
|---|---|---|---|---|
| First 30 | 1.1.0 | 4 | 1 | 25 |
| Second 30, not run before | 1.1.0 | 2 | 1 | 27 |
| Second 30, not run before | before 2.0 ([`41c4c45`](https://github.com/13husseinH/stackdoctor/commit/41c4c45)) | 3 | 1 | 26 |

"Partly" means that it pointed at the right place, but gave another cause or only said
"couldn't check".

**The second round is the fairer one.** After the first round, new checks were added for
what it had missed. The second round then tested them on other projects, with one run
per version. The new checks found one more problem: a host port used twice.

Because of the second round, version 2.0 also fixes the false alarm below and reads more
kinds of addresses. Most of the missed problems are still missed. All 60 cases have now
been seen, so a score of 2.0 on them would not be a fair test. There is none here.

### Where the cause was

| Cause can be seen in | First 30, 1.1.0 | Second 30, 1.1.0 | Second 30, before 2.0 |
|---|---|---|---|
| The Compose files or `.env` | 2 of 13 | 1 of 15 | 2 of 15 |
| Only the running containers (`--live`) | 2 of 5 | 1 of 3 | 1 of 3 |
| Only the app's code, its configuration or a Dockerfile | 0 of 10 | 0 of 11 | 0 of 11 |
| None of these | 0 of 2 | 0 of 1 | 0 of 1 |

Common causes it missed: an app that uses `localhost` in its own code, a service that
does not wait until another one is ready, nginx configuration, restart settings, and
settings of one product, such as Kafka's advertised address. In 18 of the first 30 cases
it found no connection to check, and said so.

## False alarms

- **First 30, fixed versions:** no wrong finding. Three projects still had a finding: two were
  true but about something else, and one came from an empty file that stood in for a
  private one.
- **Second 30, fixed versions:** one project had three wrong errors, in both versions.
  Its services share one `.env` file, and StackDoctor reported an unknown host for
  services that do not use it. Version 2.0 lists such addresses as "couldn't check".
  One other project had a true warning about something else.
- **39 example projects** from [awesome-compose](corpus-review.md): none. They were also
  used during development.

## Limits of these numbers

- They are only about `validate` and `--live`. 60 cases are few, so read the numbers as rough.
- The cases were found by searching for 20 common error messages, mostly about
  connections and logins. Other kinds of Compose problems were not tested.
- One person, who knew the rules, chose, grouped and scored the cases.
- The second round was not perfectly blind. StackDoctor had not been run on its cases,
  but the author had read all 30 and written down their causes before building the new
  checks. What the checks cover was fixed at that point.
- The cases for `--live` were rebuilt with stand-in apps, and missing files were replaced
  by empty ones.
- The cases contain other people's code, so they are not published here.

## What broke first

[`stackdoctor why`](usage.md#what-broke-first) is experimental. It was tested twice on other
problems from GitHub and Stack Overflow with a known fix, rebuilt as small projects. The right
service and log line were written down before any tool ran, and the code was frozen before the
cases were chosen. Each tool ran once per case.

| Test | `why` | Last 40 lines of `docker compose logs` | compose-pulse 0.5.0 | False alarms of `why` |
|---|---|---|---|---|
| First, [`e434e51`](https://github.com/13husseinH/stackdoctor/commit/e434e51) | 12 of 15 | 6 of 15 | 4 of 15 | 0 of 15 fixed versions |
| Second, [`5d3d019`](https://github.com/13husseinH/stackdoctor/commit/5d3d019), as in 2.1.0 | 5 of 7 | 5 of 7 | 2 of 7 | 0 of 7 fixed versions |

`why` and compose-pulse had to show the right log line and name the right service. `why` could also
say "Not clear" and list the right one among at most three, as in two of its five passes in the
second test. The logs only had to contain the right line: they don't say which one it is.

**In the second test `why` only tied with the logs.** It passed the rule for that test, at least
5 of 7 and no false alarm, with nothing to spare.

**Version 2.2.0 was not tested again.** It changes how `why` reads failed setup scripts, data from
another database version and refused logins, so these numbers describe the code before it.

**Missed in the first test:** a setup script that failed inside the database container, a missing
database, and a host port in use. The code was then changed for these, so the first 15 cases are no
fair test of 2.1.0.

**Missed in the second test:**

- The setup scripts of a database did not exist. `why` blamed the app that later missed a table
  ([#97](https://github.com/13husseinH/stackdoctor/issues/97), fixed in 2.2.0).
- php-fpm listened only on 127.0.0.1. `why` showed the right line, but named nginx
  ([#98](https://github.com/13husseinH/stackdoctor/issues/98), changed after 2.2.0).

**Dropped from the second test:** it was planned with 10 cases, 7 of them to pass, and shortened to 7
before any tool ran on a new case. The first 7 working ones in a fixed order were used. A PHP
database error was dropped because no container logs it, and no usable case was found for running
out of memory.

**Limits:** the samples are small. The cases are rebuilt, with stand-ins for the apps, not the original
projects. The same author wrote the command, chose and rebuilt the cases, and scored them. Problems
that no container logs were left out, and `why` cannot see them.

## A clean result

A clean result means that StackDoctor's [rules](usage.md#rules) found nothing. It does not
mean that the project works. The report says how many connections were checked, and which
ones couldn't be.
