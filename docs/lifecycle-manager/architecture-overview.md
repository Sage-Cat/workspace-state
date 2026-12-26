# Workspace Lifecycle Manager — architecture overview

This page shows the whole system on a few general diagrams and nothing more.
[SPEC.md](SPEC.md) describes the target behaviour and, in its section 7, every
part in detail. [architecture.md](architecture.md) records the design of the
current version.

Every diagram is a PlantUML source in [`diagrams/`](diagrams/), rendered to an
SVG with a white background. After editing one, render the pictures again with
`plantuml -tsvg -nometadata docs/lifecycle-manager/diagrams/*.puml`.

## 1. The system and its surroundings

The lifecycle manager sits between you, the GNOME desktop and the session's
start and end. It keeps a save of every workspace and reopens it.

![The lifecycle manager takes your choices and the session's login, timer and power-off events; it starts, reads and closes apps, moves windows in GNOME Shell and keeps its saves and settings in files.](diagrams/context.svg)

## 2. Components and how they talk

Short `wsctl` commands do all the work. systemd and the Workspaces dialog start
them; providers handle each kind of app, and the window mover places windows.

![The whole system: systemd units and the Workspaces dialog start wsctl; wsctl keeps the data, drives the providers and the window mover, and reports to the HUD; providers talk to the apps and their companions.](diagrams/system-overview.svg)

## 3. Repositories

The parent repository pins every component and runs their checks together.
workspace-state holds the release manifest, the installer and the joint tests.

![How the repositories work together: the parent pins every component and runs the joint tests and the installer of workspace-state; at run time login-hud uses workspace-state and gc-profiled, and workspace-state uses gnome-winctl and Activity Workspaces; the installer packs every pinned component into one desktop release.](diagrams/repositories.svg)

## 4. Where the data goes

You edit the configuration; wsctl keeps everything else. The HUD only reads.

![You edit the configuration; wsctl reads it and writes the workspace states, saves, current profile and HUD status file, which the HUD reads.](diagrams/data-flow.svg)

## 5. From power-on to power-off

![After login wsctl reopens the workspaces and reports to the HUD; while you work it saves every five minutes; at power-off it makes one final save.](diagrams/day.svg)

## 6. Workspace states

Every change between states finishes; a workspace never stays half open.

![A workspace moves between Parked, Active and Background; every change finishes.](diagrams/workspace-states.svg)

## 7. From a change to the desktop

![Release path: a component change is tested and released by CI, pinned in the parent repository, checked together, staged as a desktop release and switched on at the next login.](diagrams/release-path.svg)
