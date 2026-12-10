# Quillmark Release Guide

*Quillmark is a fictional small desktop and web app for writing and sharing meeting minutes. This guide is a sample document written for software testing.*

This guide describes how the Quillmark team ships new versions: how versions are numbered, when branches are cut, what has to be checked before a release, how the rollout works, and what to do when something goes wrong. It applies to the desktop app for Windows, macOS and Linux, and to the hosted web app. The command-line exporter has its own short guide in the `tools/` folder.

## 1. Version numbers

Quillmark uses semantic versioning in the form `MAJOR.MINOR.PATCH`.

- A **major** version changes when a saved document can no longer be opened by an older version, or when a public API used by plugins is removed. We aim for at most one major release per year.
- A **minor** version adds features in a backwards-compatible way. Minor releases are shipped every four weeks.
- A **patch** version contains only bug fixes and security fixes. Patch releases have no fixed schedule.

Pre-release builds carry a suffix: `-beta.N` for public beta builds and `-rc.N` for release candidates. Nightly builds are tagged with the date (for example `nightly-20260314`) and are never promoted to a release.

## 2. Release calendar

Minor releases follow a four-week train:

| Week | What happens |
|---|---|
| Week 1, Tuesday | The release branch `release/X.Y` is cut from `main` at 10:00 UTC. |
| Week 1 to 2 | Beta builds go to the beta channel; only fixes for regressions found in beta are merged to the release branch. |
| Week 3, Monday | Code freeze: from this point only changes approved by the release captain may land. |
| Week 3, Thursday | First release candidate. |
| Week 4, Tuesday | Release to the stable channel, starting the staged rollout. |

The **release captain** rotates every train among the five core maintainers. The captain owns the checklist, chairs the go/no-go meeting on the Monday of week 4 and makes the final call when there is disagreement. The captain for the next train is announced in the team channel the day the previous release reaches 100%.

There are no releases between 20 December and 5 January. A train that would land in that window is moved to the second Tuesday of January.

## 3. Changelog and release notes

Every pull request that changes behaviour must add a line to `CHANGELOG.md` under the `Unreleased` heading, in one of the groups *Added*, *Changed*, *Fixed*, *Deprecated*, *Removed* or *Security*. The line is written for users, not for developers: describe the effect, not the implementation, and avoid internal ticket numbers.

When the release branch is cut, the captain moves the `Unreleased` entries under the new version heading. User-facing release notes on the website are a shorter, friendlier version written by the documentation owner; they highlight at most five changes and link to the full changelog.

## 4. Pre-release checklist

Before a release candidate can become a stable release, all of the following must be true:

1. The full automated test suite is green on all three desktop platforms and on the web build.
2. The manual smoke test sheet has been completed on at least one real machine per desktop platform, including opening a document saved by the previous two minor versions.
3. No open issue is labelled `release-blocker` for this version.
4. The translation files have been synced; strings with missing translations fall back to English and are listed in the release notes.
5. The installer packages are signed and notarised (see section 6).
6. The database migration for the web app has been run against a copy of production data and timed. Any migration that takes longer than five minutes needs a written plan approved by the captain.

## 5. Staged rollout

Stable releases are rolled out in stages so that problems are found before every user is affected.

| Stage | Share of users | Minimum time at this stage |
|---|---|---|
| 1 | 5% | 24 hours |
| 2 | 25% | 48 hours |
| 3 | 100% | – |

The web app follows the same percentages using workspace-level feature flags. The desktop updater picks users at random based on a stable hash of the installation ID, so the same installations get early updates within one release.

The captain moves the release to the next stage only if, compared with the previous version at the same stage, the crash-free session rate has not dropped by more than 0.3 percentage points, there is no new crash signature affecting more than 0.5% of sessions, and support tickets mentioning the new version have not doubled.

## 6. Signing keys

Desktop builds are signed with the Quillmark code-signing certificates. The private keys live in a hardware security module; nobody has a copy on a laptop. Signing a release requires approval from two of the five core maintainers in the signing service, and the captain cannot be one of the two approvers for their own release. The certificates are renewed every year in September, and the renewal date is tracked in the shared team calendar.

## 7. Hotfixes

A hotfix is a patch release made outside the normal train because of a serious problem: data loss, a security vulnerability rated high or critical, or a crash affecting more than 2% of sessions.

- The fix is developed on a branch from the latest release tag, not from `main`, and then merged back into `main`.
- A hotfix needs one reviewer instead of the usual two, but the reviewer must be a core maintainer.
- Hotfixes skip the beta channel and go straight to stage 1 of the rollout, but stay there for only 6 hours before moving to 100% if the numbers look healthy.

Security fixes are announced only after the patched version has reached 100% of users, together with a short advisory on the website.

## 8. Rolling back

If a release at any stage breaks the rules in section 5, the captain pauses the rollout immediately; no meeting is required to pause. For the desktop app, a paused rollout simply stops offering the update. Users who already updated keep the new version, and a fixed patch release follows.

For the web app, a rollback means switching the feature flag back to the previous version. Because database migrations cannot always be reversed, every migration must be written so that the previous version of the web app can still run against the migrated schema. This *expand then contract* rule means that columns are removed only in a later release, never in the same release that stops using them.

After any pause or rollback the captain writes a short incident note within three working days: what happened, how users were affected, and what will change.

## 9. Support periods and deprecations

The latest minor version is fully supported. The previous minor version receives security fixes only, until the next minor version is released. Once a year, the minor release shipped in April is marked as a **long-term support** (LTS) version and receives security fixes for 12 months. Organisations that manage Quillmark centrally are encouraged to stay on the LTS line.

A feature or plugin API can be removed only after it has been marked deprecated for at least two minor releases. Deprecated features show a notice in the app with a link to the migration guide. Removal itself counts as a breaking change only if it touches saved documents or the public plugin API; otherwise it may land in a minor release.

## 10. Who to ask

Questions about this guide go to the release captain of the current train. Questions about signing go to the security owner. Proposals to change the process are made as a pull request against this file and need approval from at least three of the five core maintainers.
