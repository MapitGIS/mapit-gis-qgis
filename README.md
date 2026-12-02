# Mapit GIS for QGIS

A QGIS plugin that connects QGIS to **Mapit GIS Cloud**, the service behind the Mapit GIS field
apps for iOS and Android.

## What it does

- Signs you in with a six-digit code sent to your email address.
- Shows your organisation and its cloud projects.
- Downloads a read-only copy of a project to view in QGIS, and brings that copy up to date with
  your crew's changes and the project's releases (**Get the latest**).
- Lists the web maps and WFS shared with you, and adds them to the map: a WFS as layers, a web
  map as a group of layers styled as on the portal, read with your own sign-in.

It sends none of your project data to Mapit GIS Cloud. A downloaded copy is read-only, and
changes made to it are never sent. Editing and sending changes stay switched off until Mapit
enables them.

## What you need

- **QGIS 3.44 or later**, including QGIS 4.
- **A Mapit GIS account.** The plugin cannot create one: an account comes from accepting your
  organisation's invitation to Mapit GIS Cloud.

## Install

In QGIS: **Plugins > Manage and Install Plugins**, search for **Mapit GIS**, then **Install
Plugin**. The plugin opens the **Mapit GIS Cloud** panel. Until the plugin is listed there,
Mapit GIS Cloud offers it under **Tools, QGIS plugin**, with the steps to install it from the
ZIP.

## What the plugin tells Mapit GIS Cloud

Signing in sends your email address. Each QGIS install is then registered with a random
install id, the plugin's version, and the QGIS version and operating system it runs on, which
your organisation's admin and managers see in its list of devices. Signing out removes the
install from that list.

## Your session

Your session is kept in QGIS's own encrypted credential store, and signing out ends it on the
server. Like every credential in QGIS, other plugins running in the same QGIS can reach it, and
QGIS's Network Logger shows the requests the plugin makes, so leave the logger out of
screenshots.

## Issues and feedback

Please report bugs in this repository's [issues](../../issues), or write to
feedback@mapitgis.com. The plugin is developed in Mapit GIS's own repository and published here
with each release, so this repository holds exactly the code of each released version.

To report a security problem, please do not open an issue: see [SECURITY.md](SECURITY.md).

## Licence

Copyright (c) 2026 Mapit GIS Ltd. Licensed under the GNU General Public License, version 3 or
(at your option) any later version: see [LICENSE](LICENSE).
