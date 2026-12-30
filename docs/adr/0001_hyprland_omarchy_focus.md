# ADR 0001: Strategic Focus on Arch Linux, Hyprland, and Omarchy

**Status:** Accepted  
**Date:** 2026-09-14  
**Deciders:** OpenDictate Architecture Team  

---

## Context & Problem Statement
OpenDictate initially supported both X11 and Wayland environments, including GNOME Shell extension packaging and Ubuntu/Debian `.deb` builds. As desktop Linux evolves toward pure Wayland workflows (specifically Hyprland and wlroots compositors) and modern modular desktop shells like Quickshell in Omarchy, maintaining feature parity across legacy GNOME Shell APIs (GJS) and Debian tooling introduced substantial development drag.

Key challenges encountered:
1. GNOME Shell extension review cycles and breaking API changes between GNOME versions.
2. Wayland security boundaries restricting arbitrary keystroke injection and global hotkey listeners on standard desktop shells without compositor-native protocols.
3. High maintenance overhead of dual-packaging for Arch Linux (`PKGBUILD`) and Debian (`debhelper`).

## Decision Drivers
- Modern Wayland desktop dominance among power users and developers.
- Seamless composability with Hyprland IPC sockets for window focus tracking and workspace awareness.
- Rapid UI prototyping and hardware-accelerated animations using QML/Quickshell on Omarchy.
- Clean system packaging and bleeding-edge dependency availability on Arch Linux.

## Considered Options
1. Equal dual-tier maintenance across GNOME Shell / Debian and Hyprland / Arch.
2. Complete immediate removal and purge of GNOME Shell and Debian assets.
3. Designate Arch Linux, Hyprland, and Omarchy as the Tier-1 primary development targets, placing GNOME Shell extensions and Debian packaging into frozen maintenance mode.

## Decision Outcome
Chosen Option: **Option 3 (Tier-1 Arch/Hyprland/Omarchy, Frozen Legacy Maintenance)**.

### Positive Consequences
- Development velocity accelerates on Wayland-native features (Hyprland focus restoration, Quickshell bar widgets, Cairo floating overlays).
- Packaging workflows focus on Arch Linux `.pkg.tar.zst` with AUR compatibility.
- New integrations target D-Bus IPC (`org.kirulab.OpenDictate`), enabling any desktop environment to integrate without deep shell-specific monkey-patching.

### Negative Consequences / Trade-offs
- Debian and Ubuntu users must rely on maintenance-mode `.deb` releases or install from source.
- GNOME Shell extension is frozen to existing functionality; future UI enhancements appear in the Omarchy Quickshell widget or standalone GTK/TUI tools.
