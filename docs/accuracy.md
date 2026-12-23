# How well does it work?

StackDoctor finds a small part of real Compose problems. Most of them have a cause it
cannot see, or needs a check it does not have. It is built to say "couldn't check"
rather than guess, but it can still be wrong. Both are measured here.

## Real problems

It was run on 60 problems that people had reported on GitHub and Stack Overflow, each
with a confirmed fix, in two rounds of 30. Each project was run broken and fixed.

| Round | Version | Found | Partly | Missed |
|---|---|---|---|---|
| First 30 | 1.1.0 | 4 | 1 | 25 |
| Second 30, not seen before | 1.1.0 | 2 | 1 | 27 |
| Second 30, not seen before | before 2.0 ([`41c4c45`](https://github.com/13husseinH/stackdoctor/commit/41c4c45)) | 3 | 1 | 26 |

"Partly" means that it pointed at the right service, but not at the cause.

**The second round is the fair one.** After the first round, new checks were added for
what it had missed. The second round then tested them on other projects, with one run
per version. The new checks found one more problem: a host port used twice.

Version 2.0 also fixes what the second round showed. So all 60 cases have now been
seen, and a score of 2.0 on them would not be a fair test. There is none here.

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

- **First 30, fixed versions:** no wrong finding. Three projects still had one: two were
  true but about something else, and one came from an empty file that stood in for a
  private one.
- **Second 30, fixed versions:** one project had three wrong errors, in both versions.
  Its services share one `.env` file, and StackDoctor reported an unknown host for
  services that do not use it. Version 2.0 lists such addresses as "couldn't check".
  One other project had a true warning about something else.
- **39 example projects** from [awesome-compose](corpus-review.md): none. They were also
  used during development.

## Limits of these numbers

- 60 cases are few, so read the numbers as rough.
- One person, who knew the rules, chose, grouped and scored the cases.
- The second round was not perfectly blind. Ten of its cases had been read once, while
  they were picked, and four of the new checks had already been chosen when the other 20
  were picked.
- The cases for `--live` were rebuilt with stand-in apps, and missing files were replaced
  by empty ones.
- The cases contain other people's code, so they are not published here.

A clean result means that StackDoctor's [rules](usage.md#rules) found nothing. It does not
mean that the project works. The report says how many connections were checked, and which
ones couldn't be.
